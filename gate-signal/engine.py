"""Escalation engine for the gate-signal relay (draft section 4).

tick(now) scans the durable next_action_due of every open incident and
emits each due stage through a sender callable, in order; a late tick
executes every already-due step at once. Deadlines count from red_at:
send at once, resend at +30s, escalate at +60s, takeover offer at
+120s, backup on-call at +300s repeating every 300s. After an ACK, one
remind fires at owner_ack_at + 600s if the check is still red (the due
time is set by Store.record_ack).

The default sender appends JSON lines to an outbox file next to the
store; momo's bridge plugs in later by replacing the callable. This
build sends nothing to any chat.
"""

import json
import logging
from datetime import timedelta
from pathlib import Path

import store as store_mod

log = logging.getLogger("gate-signal.engine")

# Stage -> seconds after red_at at which the NEXT stage falls due.
NEXT_DUE = {"send": 30, "resend": 60, "escalate": 120, "takeover": 300}
NEXT_STAGE = {"send": "resend", "resend": "escalate",
              "escalate": "takeover", "takeover": "backup", "backup": "backup"}
BACKUP_EVERY = 300


def chat_message(inc):
    """The exact 4-line bridge message from draft section 2."""
    repo_short = (inc.get("repo") or "").split("/")[-1]
    return "\n".join([
        "GATE RED " + inc["id"],
        "%s#%s %s failed on %s" % (repo_short, inc["pr_number"],
                                   inc["check_name"], inc["head_sha"][:7]),
        inc.get("url") or "",
        "Reply exactly: ACK " + inc["id"],
    ])


def outbox_sender(db_path):
    outbox = Path(db_path).parent / "outbox.jsonl"

    def send(action):
        with open(outbox, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(action) + "\n")

    return send


class Engine:
    def __init__(self, store, sender=None):
        self.store = store
        self.sender = sender if sender is not None \
            else outbox_sender(store.path)

    def tick(self, now=None):
        now = store_mod.coerce_ts(now or store_mod.now_ts())
        actions = []
        for inc in self.store.due_incidents(now):
            # Fix B9: per-incident isolation — one poisoned row must
            # never abort the tick and starve every other incident.
            try:
                actions.extend(self._run_due(inc, now))
            except Exception:
                log.exception("tick: incident %s failed, continuing",
                              inc.get("id"))
        return actions

    def _run_due(self, inc, now):
        out = []
        while inc is not None and inc["next_action_due"] \
                and inc["next_action_due"] <= now \
                and inc["status"] in ("open", "acked"):
            stage = inc["stage"]
            if inc["status"] == "acked" and stage != "remind":
                break
            action = {
                "incident_id": inc["id"], "kind": stage,
                "author": inc["author"], "target_chat": inc["target_chat"],
                "repo": inc["repo"], "pr": inc["pr_number"],
                "check": inc["check_name"], "at": now,
            }
            if stage in ("send", "resend"):
                action["message"] = chat_message(inc)
            self.sender(action)
            self.store.record_delivery(inc["id"], stage, now)
            out.append(action)
            self._advance(inc, stage, now)
            inc = self.store.get_incident(inc["id"])
        return out

    def _advance(self, inc, stage, now):
        red_at = store_mod.parse_ts(inc["red_at"])
        if stage == "send":
            self.store.update_incident(
                inc["id"], sent_at=now, stage="resend",
                next_action_due=store_mod.fmt_ts(
                    red_at + timedelta(seconds=NEXT_DUE["send"])))
        elif stage in ("resend", "escalate"):
            self.store.update_incident(
                inc["id"], stage=NEXT_STAGE[stage],
                next_action_due=store_mod.fmt_ts(
                    red_at + timedelta(seconds=NEXT_DUE[stage])))
        elif stage == "takeover":
            self.store.update_incident(
                inc["id"], takeover_at=now, stage="backup",
                next_action_due=store_mod.fmt_ts(
                    red_at + timedelta(seconds=NEXT_DUE["takeover"])))
        elif stage == "backup":
            previous = store_mod.parse_ts(inc["next_action_due"])
            self.store.update_incident(
                inc["id"], stage="backup",
                next_action_due=store_mod.fmt_ts(
                    previous + timedelta(seconds=BACKUP_EVERY)))
        elif stage == "remind":
            self.store.update_incident(
                inc["id"], stage="done", next_action_due=None)
