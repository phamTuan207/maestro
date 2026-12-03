"""Tests for the capability router (step 1, pure functions).

Derived from astra-routing-impl-spec-20261203.md, Tests section groups 1-17.
Fake data only. Fixed clock: 2026-12-03T12:00:00Z.
Run: python3 -m unittest tests.test_router -v
"""

import hashlib
import inspect
import unittest
from datetime import datetime, timedelta, timezone

try:
    import yaml  # noqa: F401
    HAS_YAML = True
except ImportError:
    HAS_YAML = False

try:
    from router import router as R
    HAS_ROUTER = True
except ImportError:
    R = None
    HAS_ROUTER = False

NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)


def ts(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def make_policy(**over):
    policy = {
        "current_epoch": "epoch-1",
        "scope_registry": ["session", "target/demo", "target/other"],
        "machine_access_allowed": ["shell", "ssh"],
        "model_tiers": {
            "model-high": "high",
            "model-mid": "mid",
            "model-weak": "weak",
        },
        "model_prices": {
            "model-high": 0.01,
            "model-mid": 0.002,
            "model-weak": 0.0005,
        },
        "caps": {"effort_points_per_24h": 48, "max_inflight": 1},
        "soft_threshold": 0.8,
        "max_inline_files": 4,
        "max_inline_total_bytes": 1024,
        "max_inline_encoded_bytes": 2048,
        "acceptance_reserve_fraction": 0.2,
    }
    policy.update(over)
    return policy


def make_contract(**over):
    contract = {
        "schema_version": 1,
        "task_id": "task-1",
        "revision": 1,
        "phase": "implement",
        "objective": "demo objective",
        "plan_ref": "plan-1",
        "depends_on": [],
        "inputs": ["in-1"],
        "output": {"kind": "patch", "base": "main"},
        "requires": [],
        "routes": [
            {"id": "inline", "delivery": "inline_full",
             "requires": ["inline_receive"]},
            {"id": "ws", "delivery": "workspace_read",
             "requires": ["machine_access@target/demo",
                          "can_read@target/demo"]},
        ],
        "difficulty": 2,
        "estimated_minutes": 30,
        "budget": {},
        "deadline": ts(NOW + timedelta(hours=2)),
        "acceptance": ["check-1"],
        "on_no_match": "queue_until_deadline",
    }
    contract.update(over)
    return contract


def make_card(agent_id="agent-a", model_ref="model-mid", family="fam-a",
              capabilities=None):
    return {
        "schema_version": 1,
        "agent_id": agent_id,
        "family": family,
        "adapter_ref": "adapter-1",
        "model_ref": model_ref,
        "capabilities": capabilities or [],
        "limits": {"max_inflight": 1, "effort_points_per_24h": 48},
    }


_probe_seq = [0]


def make_receipt(agent_id="agent-a", name="inline_receive", scope="session",
                 value=True, epoch="epoch-1", verified_at=None, result=True,
                 model_ref="model-mid"):
    _probe_seq[0] += 1
    if verified_at is None:
        verified_at = ts(NOW - timedelta(hours=1))
    return {
        "agent_id": agent_id,
        "model_ref": model_ref,
        "adapter_ref": "adapter-1",
        "name": name,
        "scope": scope,
        "value": value,
        "epoch": epoch,
        "probe_type": "probe",
        "probe_id": "probe-%d" % _probe_seq[0],
        "verifier_id": "verifier-1",
        "verified_at": verified_at,
        "result": result,
    }


def workspace_receipts(agent_id="agent-a", model_ref="model-mid", **kw):
    return [
        make_receipt(agent_id, "machine_access", "target/demo", "shell",
                     model_ref=model_ref, **kw),
        make_receipt(agent_id, "can_read", "target/demo", True,
                     model_ref=model_ref, **kw),
    ]


def make_ledger(spent=None, inflight=None, version=1):
    spent = spent or {}
    inflight = inflight or {}
    agents = {}
    for aid in set(spent) | set(inflight):
        agents[aid] = {
            "spent": [{"points": spent.get(aid, 0),
                       "ts": ts(NOW - timedelta(hours=1))}]
            if spent.get(aid) else [],
            "reserved": [],
            "inflight": inflight.get(aid, 0),
            "last_assigned": None,
        }
    return {"version": version, "agents": agents}


def decision_for(result, agent_id):
    for d in result.get("decisions", []):
        if d.get("agent_id") == agent_id:
            return d
    return None


def reason_codes(decision):
    codes = []
    for r in (decision or {}).get("reasons", []) or []:
        if isinstance(r, dict):
            codes.append(r.get("code") or r.get("reason") or str(r))
        else:
            codes.append(str(r))
    return codes


def all_reason_codes(result):
    codes = []
    for d in result.get("decisions", []):
        codes.extend(reason_codes(d))
    return codes


def contract_errors(contract):
    """Accept either a returned error list or a raised error."""
    try:
        try:
            out = R.validate_contract(contract, NOW)
        except TypeError:
            out = R.validate_contract(contract)
    except Exception as exc:  # raised validation error counts as errors
        return [str(exc)]
    if out is None:
        return []
    if isinstance(out, dict):
        return list(out.get("errors") or [])
    return list(out)


def run_eligible(contract=None, cards=None, receipts=None, policy=None,
                 ledger=None):
    return R.eligible(
        contract if contract is not None else make_contract(),
        cards if cards is not None else [make_card()],
        receipts if receipts is not None else [make_receipt()],
        policy if policy is not None else make_policy(),
        ledger if ledger is not None else make_ledger(),
        NOW,
    )


@unittest.skipUnless(HAS_YAML, "PyYAML is required to run router tests")
@unittest.skipUnless(HAS_ROUTER, "router/router.py not present yet")
class RouterTestBase(unittest.TestCase):
    pass


class TestGroup01DeliveryModes(RouterTestBase):
    """Group 1: chat-only card, inline yes, workspace no."""

    def test_01_chat_only_rejected_for_workspace_route(self):
        contract = make_contract(routes=[
            {"id": "ws", "delivery": "workspace_read",
             "requires": ["machine_access@target/demo",
                          "can_read@target/demo"]}])
        result = run_eligible(contract=contract,
                              receipts=[make_receipt()])
        d = decision_for(result, "agent-a")
        self.assertIsNotNone(d)
        self.assertFalse(d["eligible"])
        self.assertIsNone(result.get("chosen_agent_id"))

    def test_01_chat_only_eligible_for_inline_route(self):
        contract = make_contract(routes=[
            {"id": "inline", "delivery": "inline_full",
             "requires": ["inline_receive"]}])
        result = run_eligible(contract=contract,
                              receipts=[make_receipt()])
        d = decision_for(result, "agent-a")
        self.assertTrue(d["eligible"])
        self.assertEqual(d["route_id"], "inline")
        self.assertEqual(result.get("chosen_agent_id"), "agent-a")


class TestGroup02ScopeMismatch(RouterTestBase):
    """Group 2: shell on the wrong machine scope is rejected."""

    def test_02_wrong_scope_rejected(self):
        receipts = [
            make_receipt(name="machine_access", scope="target/other",
                         value="shell"),
            make_receipt(name="can_read", scope="target/other", value=True),
        ]
        contract = make_contract(routes=[
            {"id": "ws", "delivery": "workspace_read",
             "requires": ["machine_access@target/demo",
                          "can_read@target/demo"]}])
        result = run_eligible(contract=contract, receipts=receipts)
        d = decision_for(result, "agent-a")
        self.assertFalse(d["eligible"])
        self.assertIsNone(result.get("chosen_agent_id"))


class TestGroup03FullCapsChosen(RouterTestBase):
    """Group 3: full caps on the right scope, chosen_agent_id correct."""

    def test_03_full_caps_selected(self):
        cards = [make_card("agent-a"), make_card("agent-b")]
        receipts = workspace_receipts("agent-a") + [make_receipt("agent-b")]
        result = run_eligible(cards=cards, receipts=receipts)
        da = decision_for(result, "agent-a")
        self.assertTrue(da["eligible"])
        self.assertEqual(da["route_id"], "ws")
        self.assertEqual(result.get("chosen_agent_id"), "agent-a")
        self.assertEqual(result.get("task_id"), "task-1")
        self.assertEqual(result.get("revision"), 1)
        self.assertEqual(result.get("errors") or [], [])


class TestGroup04TtlBoundary(RouterTestBase):
    """Group 4: 24h TTL boundary."""

    def test_04_exactly_24h_rejected(self):
        receipts = [make_receipt(verified_at=ts(NOW - timedelta(hours=24)))]
        result = run_eligible(receipts=receipts)
        self.assertFalse(decision_for(result, "agent-a")["eligible"])

    def test_04_24h_minus_1s_valid(self):
        receipts = [make_receipt(
            verified_at=ts(NOW - timedelta(hours=24) + timedelta(seconds=1)))]
        result = run_eligible(receipts=receipts)
        self.assertTrue(decision_for(result, "agent-a")["eligible"])


class TestGroup05FutureAndNaive(RouterTestBase):
    """Group 5: future beyond 60s skew rejected, naive timestamp invalid."""

    def test_05_future_beyond_skew_rejected(self):
        receipts = [make_receipt(verified_at=ts(NOW + timedelta(seconds=120)))]
        result = run_eligible(receipts=receipts)
        self.assertFalse(decision_for(result, "agent-a")["eligible"])

    def test_05_future_within_skew_valid(self):
        receipts = [make_receipt(verified_at=ts(NOW + timedelta(seconds=30)))]
        result = run_eligible(receipts=receipts)
        self.assertTrue(decision_for(result, "agent-a")["eligible"])

    def test_05_naive_timestamp_invalid(self):
        receipts = [make_receipt(verified_at="2026-12-03T11:00:00")]
        result = run_eligible(receipts=receipts)
        self.assertFalse(decision_for(result, "agent-a")["eligible"])


class TestGroup06NoReceipt(RouterTestBase):
    """Group 6: card claims capability, no receipt -> needs_verification."""

    def test_06_claim_without_receipt_needs_verification(self):
        card = make_card(capabilities=[{
            "name": "inline_receive", "scope": "session", "value": True,
            "verified_at": ts(NOW), "evidence_ref": "ev-1",
            "epoch": "epoch-1"}])
        result = run_eligible(cards=[card], receipts=[])
        d = decision_for(result, "agent-a")
        self.assertFalse(d["eligible"])
        self.assertIn("inline_receive", d.get("needs_verification") or [])


class TestGroup07Revocation(RouterTestBase):
    """Group 7: newest false receipt revokes older true."""

    def test_07_newest_false_revokes(self):
        receipts = [
            make_receipt(verified_at=ts(NOW - timedelta(hours=2)),
                         result=True),
            make_receipt(verified_at=ts(NOW - timedelta(hours=1)),
                         result=False),
        ]
        result = run_eligible(receipts=receipts)
        d = decision_for(result, "agent-a")
        self.assertFalse(d["eligible"])
        self.assertIn("capability_false", reason_codes(d))

    def test_07_newer_true_reverifies(self):
        receipts = [
            make_receipt(verified_at=ts(NOW - timedelta(hours=3)),
                         result=True),
            make_receipt(verified_at=ts(NOW - timedelta(hours=2)),
                         result=False),
            make_receipt(verified_at=ts(NOW - timedelta(hours=1)),
                         result=True),
        ]
        result = run_eligible(receipts=receipts)
        self.assertTrue(decision_for(result, "agent-a")["eligible"])


class TestGroup08Epoch(RouterTestBase):
    """Group 8: mixed-epoch route rejected."""

    def test_08_old_epoch_receipt_rejected(self):
        receipts = [
            make_receipt(name="machine_access", scope="target/demo",
                         value="shell", epoch="epoch-1"),
            make_receipt(name="can_read", scope="target/demo", value=True,
                         epoch="epoch-0"),
        ]
        contract = make_contract(routes=[
            {"id": "ws", "delivery": "workspace_read",
             "requires": ["machine_access@target/demo",
                          "can_read@target/demo"]}])
        result = run_eligible(contract=contract, receipts=receipts)
        self.assertFalse(decision_for(result, "agent-a")["eligible"])


class TestGroup09ContractErrors(RouterTestBase):
    """Group 9: strict contract schema errors."""

    def assert_contract_bad(self, contract):
        self.assertTrue(contract_errors(contract),
                        "expected contract errors, got none")

    def test_09_valid_contract_has_no_errors(self):
        self.assertEqual(contract_errors(make_contract()), [])

    def test_09_unknown_field(self):
        c = make_contract()
        c["bogus_field"] = 1
        self.assert_contract_bad(c)

    def test_09_missing_acceptance(self):
        c = make_contract()
        del c["acceptance"]
        self.assert_contract_bad(c)

    def test_09_empty_acceptance(self):
        self.assert_contract_bad(make_contract(acceptance=[]))

    def test_09_difficulty_6(self):
        self.assert_contract_bad(make_contract(difficulty=6))

    def test_09_estimated_minutes_0(self):
        self.assert_contract_bad(make_contract(estimated_minutes=0))

    def test_09_empty_effective_route(self):
        c = make_contract(routes=[
            {"id": "r1", "delivery": "inline_full", "requires": []}])
        self.assert_contract_bad(c)

    def test_09_duplicate_route_id(self):
        c = make_contract(routes=[
            {"id": "r1", "delivery": "inline_full",
             "requires": ["inline_receive"]},
            {"id": "r1", "delivery": "inline_full",
             "requires": ["inline_receive"]}])
        self.assert_contract_bad(c)

    def test_09_inline_full_without_inline_receive(self):
        c = make_contract(routes=[
            {"id": "r1", "delivery": "inline_full",
             "requires": ["can_read"]}])
        self.assert_contract_bad(c)

    def test_09_workspace_without_machine_access(self):
        c = make_contract(routes=[
            {"id": "r1", "delivery": "workspace_read",
             "requires": ["can_read@target/demo"]}])
        self.assert_contract_bad(c)

    def test_09_grade_without_exclusions(self):
        self.assert_contract_bad(make_contract(phase="grade"))

    def test_09_grade_with_exclusion_ok(self):
        c = make_contract(phase="grade", exclude_agent_ids=["agent-z"])
        self.assertEqual(contract_errors(c), [])

    def test_09_schema_version_2(self):
        self.assert_contract_bad(make_contract(schema_version=2))

    def test_09_unknown_phase(self):
        self.assert_contract_bad(make_contract(phase="deploy"))

    def test_09_deadline_in_past(self):
        c = make_contract(deadline=ts(NOW - timedelta(hours=1)))
        self.assert_contract_bad(c)

    def test_09_eligible_short_circuits_on_contract_error(self):
        result = run_eligible(contract=make_contract(difficulty=6))
        self.assertEqual(result.get("decisions") or [], [])
        self.assertTrue(result.get("errors"))


class TestGroup10EffortAndLoad(RouterTestBase):
    """Group 10: effort points, load pick, capacity, soft threshold."""

    def test_10_effort_points_formula(self):
        self.assertEqual(R.effort_points(4, 45), 12)

    def test_10_effort_points_rounds_up(self):
        self.assertEqual(R.effort_points(1, 16), 2)
        self.assertEqual(R.effort_points(2, 30), 4)
        self.assertEqual(R.effort_points(3, 15), 3)

    def test_10_load_pick_prefers_least_loaded(self):
        cards = [make_card("agent-a"), make_card("agent-b")]
        receipts = [make_receipt("agent-a"), make_receipt("agent-b")]
        ledger = make_ledger(spent={"agent-a": 20, "agent-b": 5})
        result = run_eligible(cards=cards, receipts=receipts, ledger=ledger)
        self.assertEqual(result.get("chosen_agent_id"), "agent-b")
        db = decision_for(result, "agent-b")
        self.assertAlmostEqual(db["load_ratio"], (5 + 4) / 48)

    def test_10_effort_exceeds_capacity(self):
        contract = make_contract(difficulty=5, estimated_minutes=240)
        result = run_eligible(contract=contract)
        d = decision_for(result, "agent-a")
        self.assertFalse(d["eligible"])
        self.assertIn("effort_exceeds_capacity", reason_codes(d))
        self.assertIsNone(result.get("chosen_agent_id"))

    def test_10_soft_threshold_allows_least_loaded(self):
        cards = [make_card("agent-a"), make_card("agent-b")]
        receipts = [make_receipt("agent-a"), make_receipt("agent-b")]
        ledger = make_ledger(spent={"agent-a": 42, "agent-b": 40})
        result = run_eligible(cards=cards, receipts=receipts, ledger=ledger)
        self.assertEqual(result.get("chosen_agent_id"), "agent-b")
        self.assertIn("soft_exceeded", all_reason_codes(result))

    def test_10_over_cap_rejected(self):
        ledger = make_ledger(spent={"agent-a": 46})
        result = run_eligible(ledger=ledger)
        d = decision_for(result, "agent-a")
        self.assertFalse(d["eligible"])
        self.assertIn("over_cap", reason_codes(d))

    def test_10_at_capacity_rejected(self):
        ledger = make_ledger(inflight={"agent-a": 1})
        result = run_eligible(ledger=ledger)
        d = decision_for(result, "agent-a")
        self.assertFalse(d["eligible"])
        self.assertIn("at_capacity", reason_codes(d))

    def test_10_tie_break_agent_id(self):
        cards = [make_card("agent-b"), make_card("agent-a")]
        receipts = [make_receipt("agent-a"), make_receipt("agent-b")]
        result = run_eligible(cards=cards, receipts=receipts)
        self.assertEqual(result.get("chosen_agent_id"), "agent-a")


class TestGroup11QualityTiers(RouterTestBase):
    """Group 11: tier bars by phase and fallback group."""

    def test_11_weak_rejected_for_difficulty_4_implement(self):
        contract = make_contract(difficulty=4, estimated_minutes=30)
        card = make_card(model_ref="model-weak")
        receipts = [make_receipt(model_ref="model-weak")]
        result = run_eligible(contract=contract, cards=[card],
                              receipts=receipts)
        self.assertFalse(decision_for(result, "agent-a")["eligible"])

    def test_11_weak_allowed_for_difficulty_2_implement(self):
        contract = make_contract(difficulty=2, estimated_minutes=30)
        card = make_card(model_ref="model-weak")
        receipts = [make_receipt(model_ref="model-weak")]
        result = run_eligible(contract=contract, cards=[card],
                              receipts=receipts)
        self.assertTrue(decision_for(result, "agent-a")["eligible"])

    def test_11_mid_rejected_for_plan_phase(self):
        contract = make_contract(phase="plan")
        result = run_eligible(contract=contract)
        self.assertFalse(decision_for(result, "agent-a")["eligible"])

    def test_11_high_allowed_for_plan_phase(self):
        contract = make_contract(phase="plan")
        card = make_card(model_ref="model-high")
        receipts = [make_receipt(model_ref="model-high")]
        result = run_eligible(contract=contract, cards=[card],
                              receipts=receipts)
        self.assertTrue(decision_for(result, "agent-a")["eligible"])

    def test_11_fallback_group_when_cheaper_full(self):
        cards = [make_card("agent-mid", model_ref="model-mid"),
                 make_card("agent-high", model_ref="model-high")]
        receipts = [make_receipt("agent-mid", model_ref="model-mid"),
                    make_receipt("agent-high", model_ref="model-high")]
        ledger = make_ledger(inflight={"agent-mid": 1})
        result = run_eligible(cards=cards, receipts=receipts, ledger=ledger)
        self.assertEqual(result.get("chosen_agent_id"), "agent-high")
        d = decision_for(result, "agent-high")
        if "group" in d:
            self.assertEqual(d["group"], "fallback")


class TestGroup12Exclusions(RouterTestBase):
    """Group 12: excluded author not chosen for grade."""

    def test_12_excluded_agent_not_chosen(self):
        contract = make_contract(phase="grade",
                                 exclude_agent_ids=["agent-a"])
        cards = [make_card("agent-a", model_ref="model-high"),
                 make_card("agent-b", model_ref="model-high")]
        receipts = [make_receipt("agent-a", model_ref="model-high"),
                    make_receipt("agent-b", model_ref="model-high")]
        result = run_eligible(contract=contract, cards=cards,
                              receipts=receipts)
        da = decision_for(result, "agent-a")
        self.assertFalse(da["eligible"])
        self.assertIn("excluded", reason_codes(da))
        self.assertEqual(result.get("chosen_agent_id"), "agent-b")

    def test_12_excluded_family_not_chosen(self):
        contract = make_contract(phase="grade", exclude_families=["fam-a"])
        cards = [make_card("agent-a", model_ref="model-high",
                           family="fam-a")]
        receipts = [make_receipt("agent-a", model_ref="model-high")]
        result = run_eligible(contract=contract, cards=cards,
                              receipts=receipts)
        self.assertFalse(decision_for(result, "agent-a")["eligible"])


class TestGroup13Budget(RouterTestBase):
    """Group 13: budget filter."""

    def test_13_missing_price_budget_unknown(self):
        policy = make_policy(model_prices={})
        contract = make_contract(
            budget={"max_tokens": 1000, "max_cost_usd": 5.0})
        result = run_eligible(contract=contract, policy=policy)
        d = decision_for(result, "agent-a")
        self.assertFalse(d["eligible"])
        self.assertIn("budget_unknown", reason_codes(d))

    def test_13_estimate_over_cap_over_budget(self):
        # 1000 tokens * 0.002 * 1.2 = 2.4 > 1.0 * 0.8
        contract = make_contract(
            budget={"max_tokens": 1000, "max_cost_usd": 1.0})
        result = run_eligible(contract=contract)
        d = decision_for(result, "agent-a")
        self.assertFalse(d["eligible"])
        self.assertIn("over_budget", reason_codes(d))

    def test_13_within_budget_eligible(self):
        contract = make_contract(
            budget={"max_tokens": 1000, "max_cost_usd": 100.0})
        result = run_eligible(contract=contract)
        self.assertTrue(decision_for(result, "agent-a")["eligible"])

    def test_13_no_max_tokens_skips_cost_check(self):
        contract = make_contract(budget={"max_cost_usd": 0.01})
        result = run_eligible(contract=contract)
        self.assertTrue(decision_for(result, "agent-a")["eligible"])

    def test_13_huge_max_tokens_over_budget(self):
        # Regression: _is_number raised OverflowError on an int beyond
        # float max, so validation rejected the budget before the
        # estimate block in eligible() could ever run.
        policy = make_policy(model_prices={"model-mid": 2})
        contract = make_contract(
            budget={"max_tokens": 10 ** 400, "max_cost_usd": 1.0})
        result = run_eligible(contract=contract, policy=policy)
        self.assertFalse(result.get("errors"))
        d = decision_for(result, "agent-a")
        self.assertIsNotNone(d)
        self.assertFalse(d["eligible"])
        self.assertIn("over_budget", reason_codes(d))

    def test_13_huge_max_tokens_no_cap_eligible(self):
        policy = make_policy(model_prices={"model-mid": 2})
        contract = make_contract(budget={"max_tokens": 10 ** 400})
        result = run_eligible(contract=contract, policy=policy)
        self.assertFalse(result.get("errors"))
        d = decision_for(result, "agent-a")
        self.assertIsNotNone(d)
        self.assertTrue(d["eligible"])
        self.assertNotIn("over_budget", reason_codes(d))


class TestGroup14Inline(RouterTestBase):
    """Group 14: inline package pack and verify."""

    def pack(self, files, **policy_over):
        return R.pack_inline(files, make_policy(**policy_over))

    def test_14_utf8_round_trip(self):
        pkg = self.pack([("a.txt", b"hello world")])
        f = pkg["files"][0]
        self.assertEqual(f["encoding"], "utf-8")
        self.assertEqual(f["byte_size"], 11)
        self.assertEqual(f["sha256"],
                         hashlib.sha256(b"hello world").hexdigest())
        self.assertEqual(pkg["total_bytes"], 11)
        verdict = R.verify_inline(pkg)
        self.assertTrue(verdict["ok"], verdict)

    def test_14_crlf_forced_base64(self):
        pkg = self.pack([("a.txt", b"line1\r\nline2")])
        self.assertEqual(pkg["files"][0]["encoding"], "base64")
        self.assertTrue(R.verify_inline(pkg)["ok"])

    def test_14_binary_base64(self):
        pkg = self.pack([("bin.dat", b"\x00\xff\x01\xfe")])
        self.assertEqual(pkg["files"][0]["encoding"], "base64")
        self.assertTrue(R.verify_inline(pkg)["ok"])

    def test_14_empty_file(self):
        pkg = self.pack([("empty.txt", b"")])
        f = pkg["files"][0]
        self.assertEqual(f["byte_size"], 0)
        self.assertEqual(f["sha256"], hashlib.sha256(b"").hexdigest())
        self.assertTrue(R.verify_inline(pkg)["ok"])

    def test_14_bom_file_round_trip(self):
        pkg = self.pack([("bom.txt", b"\xef\xbb\xbfhello")])
        self.assertTrue(R.verify_inline(pkg)["ok"])

    def test_14_hash_mismatch_detected(self):
        pkg = self.pack([("a.txt", b"hello")])
        pkg["files"][0]["content"] = "tampered"
        verdict = R.verify_inline(pkg)
        self.assertFalse(verdict["ok"])
        self.assertTrue(verdict["errors"])

    def test_14_duplicate_name_rejected(self):
        with self.assertRaises(Exception):
            self.pack([("a.txt", b"one"), ("a.txt", b"two")])

    def test_14_traversal_name_rejected(self):
        for bad in ("../secret", "a/b.txt", "a\\b.txt", "/abs.txt"):
            with self.assertRaises(Exception, msg=bad):
                self.pack([(bad, b"x")])

    def test_14_too_many_files(self):
        files = [("f%d.txt" % i, b"x") for i in range(5)]
        with self.assertRaises(R.InlineTooLarge):
            self.pack(files, max_inline_files=4)

    def test_14_too_large(self):
        with self.assertRaises(R.InlineTooLarge):
            self.pack([("big.txt", b"x" * 2048)],
                      max_inline_total_bytes=1024)

    def test_14_verify_duplicate_names_in_package(self):
        pkg = self.pack([("a.txt", b"one")])
        pkg["files"].append(dict(pkg["files"][0]))
        self.assertFalse(R.verify_inline(pkg)["ok"])

    def test_14_inputs_meta_inline_too_large_route_dropped(self):
        contract = make_contract(
            routes=[{"id": "inline", "delivery": "inline_full",
                     "requires": ["inline_receive"]}],
            inputs_meta=[{"id": "in-1", "byte_size": 900,
                          "encoded_bytes": 3000}])
        result = run_eligible(contract=contract)
        d = decision_for(result, "agent-a")
        self.assertFalse(d["eligible"])
        self.assertIn("inline_too_large", reason_codes(d))

    def test_14_verify_mixed_huge_byte_size_no_crash(self):
        # Regression: a float byte_size summed with a huge int
        # byte_size raised OverflowError out of verify_inline once
        # _is_number stopped rejecting the huge int; the accumulation
        # now records an error and the package fails closed.
        pkg = {"files": [
            {"logical_name": "a.txt", "byte_size": 1.5,
             "sha256": "x", "encoding": "utf-8", "content": "hi"},
            {"logical_name": "b.txt", "byte_size": 10 ** 400,
             "sha256": "y", "encoding": "utf-8", "content": "yo"}]}
        result = R.verify_inline(pkg)
        self.assertFalse(result["ok"])
        self.assertTrue(result["errors"])

    def test_14_inputs_meta_mixed_huge_int_no_crash(self):
        # Regression: a float encoded_bytes summed with a huge int
        # encoded_bytes raised OverflowError out of eligible() once
        # _is_number stopped rejecting the huge int; the precompute
        # now fails closed as inline_too_large.
        contract = make_contract(
            routes=[{"id": "inline", "delivery": "inline_full",
                     "requires": ["inline_receive"]}],
            inputs_meta=[{"id": "in-1", "byte_size": 0,
                          "encoded_bytes": 1.5},
                         {"id": "in-2", "byte_size": 0,
                          "encoded_bytes": 10 ** 400}])
        result = run_eligible(contract=contract)
        self.assertFalse(result.get("errors"))
        d = decision_for(result, "agent-a")
        self.assertIsNotNone(d)
        self.assertFalse(d["eligible"])
        self.assertIn("inline_too_large", reason_codes(d))


class TestGroup15LegacyCard(RouterTestBase):
    """Group 15: legacy card parses with zero capabilities."""

    def test_15_legacy_frontmatter_no_capabilities(self):
        text = ("---\nname: legacy-worker\nrole: builder\n---\n"
                "# Legacy worker\naccess: shell on demo box\n")
        card = R.parse_role_card(text)
        self.assertEqual(card.get("agent_id"), "legacy-worker")
        self.assertEqual(card.get("capabilities") or [], [])

    def test_15_no_frontmatter_zero_caps(self):
        card = R.parse_role_card("# Just prose, no frontmatter\n")
        self.assertEqual(card.get("capabilities") or [], [])

    def test_15_prose_access_not_reinterpreted(self):
        text = ("---\nname: prose-worker\n---\n"
                "access: full shell, can_read everything\n")
        card = R.parse_role_card(text)
        self.assertEqual(card.get("capabilities") or [], [])

    def test_15_bom_and_crlf_card(self):
        text = ("\ufeff---\r\nagent_id: bom-worker\r\n"
                "schema_version: 1\r\n---\r\nbody\r\n")
        card = R.parse_role_card(text)
        self.assertEqual(card.get("agent_id"), "bom-worker")


class TestGroup16ScopeRules(RouterTestBase):
    """Group 16: scope canonicalization."""

    def test_16_trailing_slash_requirement_matches(self):
        contract = make_contract(routes=[
            {"id": "ws", "delivery": "workspace_read",
             "requires": ["machine_access@target/demo/",
                          "can_read@target/demo/"]}])
        result = run_eligible(contract=contract,
                              receipts=workspace_receipts())
        self.assertTrue(decision_for(result, "agent-a")["eligible"])

    def test_16_trailing_slash_receipt_matches(self):
        receipts = [
            make_receipt(name="machine_access", scope="target/demo/",
                         value="shell"),
            make_receipt(name="can_read", scope="target/demo/", value=True),
        ]
        contract = make_contract(routes=[
            {"id": "ws", "delivery": "workspace_read",
             "requires": ["machine_access@target/demo",
                          "can_read@target/demo"]}])
        result = run_eligible(contract=contract, receipts=receipts)
        self.assertTrue(decision_for(result, "agent-a")["eligible"])

    def test_16_dotdot_scope_unsupported(self):
        contract = make_contract(routes=[
            {"id": "ws", "delivery": "workspace_read",
             "requires": ["machine_access@target/demo",
                          "can_read@target/../etc"]}])
        result = run_eligible(contract=contract,
                              receipts=workspace_receipts())
        d = decision_for(result, "agent-a")
        self.assertFalse(d["eligible"])
        self.assertIn("unsupported_requirement", reason_codes(d))

    def test_16_unregistered_scope_unsupported(self):
        contract = make_contract(routes=[
            {"id": "ws", "delivery": "workspace_read",
             "requires": ["machine_access@target/demo",
                          "can_read@target/nowhere"]}])
        result = run_eligible(contract=contract,
                              receipts=workspace_receipts())
        d = decision_for(result, "agent-a")
        self.assertFalse(d["eligible"])
        self.assertIn("unsupported_requirement", reason_codes(d))

    def test_16_default_scope_session_exact_only(self):
        # Receipt scoped to target/demo must not satisfy bare name (session).
        receipts = [make_receipt(name="inline_receive",
                                 scope="target/demo", value=True)]
        contract = make_contract(routes=[
            {"id": "inline", "delivery": "inline_full",
             "requires": ["inline_receive"]}])
        result = run_eligible(contract=contract, receipts=receipts)
        self.assertFalse(decision_for(result, "agent-a")["eligible"])

    def test_16_machine_access_wrong_value(self):
        receipts = [
            make_receipt(name="machine_access", scope="target/demo",
                         value="carrier-pigeon"),
            make_receipt(name="can_read", scope="target/demo", value=True),
        ]
        contract = make_contract(routes=[
            {"id": "ws", "delivery": "workspace_read",
             "requires": ["machine_access@target/demo",
                          "can_read@target/demo"]}])
        result = run_eligible(contract=contract, receipts=receipts)
        d = decision_for(result, "agent-a")
        self.assertFalse(d["eligible"])
        self.assertIn("value_mismatch", reason_codes(d))


def call_would_reserve(decision, ledger, expected_version, now):
    """Call would_reserve tolerating the two plausible arg orders."""
    params = inspect.signature(R.would_reserve).parameters
    kwargs = {}
    if "expected_version" in params:
        kwargs["expected_version"] = expected_version
    elif "version" in params:
        kwargs["version"] = expected_version
    try:
        return R.would_reserve(decision, ledger, now, **kwargs)
    except TypeError:
        return R.would_reserve(decision, ledger, expected_version, now)


class TestGroup17ReserveSettle(RouterTestBase):
    """Group 17: would_reserve versioning, idempotency, settle."""

    def chosen_decision(self):
        result = run_eligible()
        self.assertEqual(result.get("chosen_agent_id"), "agent-a")
        return decision_for(result, "agent-a"), result

    def test_17_reserve_records_idempotency_key(self):
        decision, _ = self.chosen_decision()
        ledger = make_ledger(version=7)
        out = call_would_reserve(decision, ledger, 7, NOW)
        new_ledger = out.get("ledger", out) if isinstance(out, dict) else out
        self.assertEqual(new_ledger["version"], 8)
        reserved = new_ledger["agents"]["agent-a"]["reserved"]
        self.assertEqual(len(reserved), 1)
        rec = reserved[0]
        self.assertTrue(rec.get("idempotency_key"))
        self.assertEqual(rec.get("task_id"), "task-1")
        self.assertEqual(rec.get("route_id"), "inline")

    def test_17_version_mismatch_errors(self):
        decision, _ = self.chosen_decision()
        ledger = make_ledger(version=7)
        try:
            out = call_would_reserve(decision, ledger, 3, NOW)
        except Exception:
            return  # raising on mismatch is acceptable
        # Non-raising form must surface an error, not a new ledger.
        self.assertIsInstance(out, dict)
        self.assertTrue(out.get("error") or out.get("errors"),
                        "version mismatch must error, got %r" % (out,))

    def test_17_settle_spends_points(self):
        decision, _ = self.chosen_decision()
        ledger = make_ledger(version=1)
        out = call_would_reserve(decision, ledger, 1, NOW)
        new_ledger = out.get("ledger", out) if isinstance(out, dict) else out
        rec = new_ledger["agents"]["agent-a"]["reserved"][0]
        key = rec.get("idempotency_key")
        settled = R.settle(new_ledger, key, 4, NOW)
        settled_ledger = (settled.get("ledger", settled)
                          if isinstance(settled, dict) else settled)
        agent = settled_ledger["agents"]["agent-a"]
        self.assertEqual(agent["reserved"], [])
        spent_points = sum(e["points"] for e in agent["spent"])
        self.assertEqual(spent_points, 4)


class TestParsers(RouterTestBase):
    """Parser rules from the spec: load_yaml, parse_contract, receipts."""

    def test_load_yaml_basic(self):
        self.assertEqual(R.load_yaml("a: 1\nb: two\n"), {"a": 1, "b": "two"})

    def test_load_yaml_duplicate_keys_rejected(self):
        with self.assertRaises(Exception):
            R.load_yaml("a: 1\na: 2\n")

    def test_load_yaml_custom_tag_rejected(self):
        with self.assertRaises(Exception):
            R.load_yaml("a: !custom value\n")

    def test_parse_contract_yaml_document(self):
        text = (
            "schema_version: 1\n"
            "task_id: task-9\n"
            "revision: 1\n"
            "phase: implement\n"
            "objective: demo\n"
            "plan_ref: plan-1\n"
            "depends_on: []\n"
            "inputs: [in-1]\n"
            "output: {kind: patch, base: main}\n"
            "requires: []\n"
            "routes:\n"
            "  - id: inline\n"
            "    delivery: inline_full\n"
            "    requires: [inline_receive]\n"
            "difficulty: 2\n"
            "estimated_minutes: 30\n"
            "budget: {}\n"
            "deadline: 2026-12-03T14:00:00Z\n"
            "acceptance: [check-1]\n"
            "on_no_match: queue_until_deadline\n")
        contract = R.parse_contract(text)
        self.assertEqual(contract.get("task_id"), "task-9")
        self.assertEqual(contract_errors(contract), [])

    def test_parse_contract_fenced_block(self):
        text = ("# Contract\n\nSome prose.\n\n```yaml\n"
                "schema_version: 1\ntask_id: task-10\n```\n")
        contract = R.parse_contract(text)
        self.assertEqual(contract.get("task_id"), "task-10")

    def test_parse_receipts_yaml(self):
        text = (
            "- agent_id: agent-a\n"
            "  model_ref: model-mid\n"
            "  adapter_ref: adapter-1\n"
            "  name: inline_receive\n"
            "  scope: session\n"
            "  value: true\n"
            "  epoch: epoch-1\n"
            "  probe_type: probe\n"
            "  probe_id: probe-x\n"
            "  verifier_id: verifier-1\n"
            "  verified_at: 2026-12-03T11:00:00Z\n"
            "  result: true\n")
        receipts = R.parse_receipts(text)
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0].get("agent_id"), "agent-a")


class TestDataPolicy(RouterTestBase):
    """Data recipients policy drops inline routes only."""

    def test_data_not_allowed_drops_inline_keeps_workspace(self):
        policy = make_policy(data_recipients={"standard": ["agent-z"]})
        receipts = [make_receipt()] + workspace_receipts()
        result = run_eligible(policy=policy, receipts=receipts)
        d = decision_for(result, "agent-a")
        self.assertTrue(d["eligible"])
        self.assertEqual(d["route_id"], "ws")
        self.assertIn("data_not_allowed", reason_codes(d))

    def test_data_allowed_agent_gets_inline(self):
        policy = make_policy(data_recipients={"standard": ["agent-a"]})
        contract = make_contract(routes=[
            {"id": "inline", "delivery": "inline_full",
             "requires": ["inline_receive"]}])
        result = run_eligible(contract=contract, policy=policy)
        d = decision_for(result, "agent-a")
        self.assertTrue(d["eligible"])
        self.assertEqual(d["route_id"], "inline")


class TestGroup18Hardening(RouterTestBase):
    """Group 18: fail-closed hardening from the independent review."""

    def test_18_malformed_newest_false_blocks(self):
        older_true = make_receipt(verified_at=ts(NOW - timedelta(hours=2)),
                                  result=True)
        newer_false = make_receipt(verified_at=ts(NOW - timedelta(hours=1)),
                                   result=False)
        del newer_false["probe_id"]
        result = run_eligible(receipts=[older_true, newer_false])
        self.assertFalse(decision_for(result, "agent-a")["eligible"])

    def test_18_false_with_naive_timestamp_blocks(self):
        older_true = make_receipt(verified_at=ts(NOW - timedelta(hours=2)),
                                  result=True)
        newer_false = make_receipt(verified_at="2026-12-03T11:30:00",
                                   result=False)
        result = run_eligible(receipts=[older_true, newer_false])
        self.assertFalse(decision_for(result, "agent-a")["eligible"])

    def test_18_receipt_without_model_ref_not_verified(self):
        receipt = make_receipt()
        del receipt["model_ref"]
        result = run_eligible(receipts=[receipt])
        self.assertFalse(decision_for(result, "agent-a")["eligible"])

    def test_18_card_without_agent_id_reports_error(self):
        result = run_eligible(cards=[{"family": "x",
                                      "model_ref": "model-mid"}])
        self.assertEqual(result.get("decisions") or [], [])
        self.assertTrue(result.get("errors"))

    def test_18_negative_spent_points_ignored(self):
        ledger = {"version": 1, "agents": {"agent-a": {
            "spent": [{"points": -1000,
                       "ts": ts(NOW - timedelta(hours=1))}],
            "reserved": [], "inflight": 0, "last_assigned": None}}}
        result = run_eligible(ledger=ledger)
        d = decision_for(result, "agent-a")
        self.assertTrue(d["eligible"])
        self.assertGreaterEqual(d["load_ratio"], 0)

    def test_18_negative_price_budget_unknown(self):
        policy = make_policy(model_prices={"model-mid": -5})
        contract = make_contract(
            budget={"max_tokens": 1000, "max_cost_usd": 0.01})
        result = run_eligible(contract=contract, policy=policy)
        d = decision_for(result, "agent-a")
        self.assertFalse(d["eligible"])
        self.assertIn("budget_unknown", reason_codes(d))

    def test_18_same_ts_true_value_disagreement_blocks(self):
        stamp = ts(NOW - timedelta(hours=1))
        good = make_receipt(verified_at=stamp, value=True)
        bogus = make_receipt(verified_at=stamp, value="bogus")
        for receipts in ([good, bogus], [bogus, good]):
            result = run_eligible(receipts=receipts)
            self.assertFalse(
                decision_for(result, "agent-a")["eligible"])

    def test_18_grade_empty_exclusion_rejected(self):
        c = make_contract(phase="grade", exclude_agent_ids=[""])
        self.assertTrue(contract_errors(c))

    def test_18_bad_now_returns_errors_not_raise(self):
        result = R.eligible(make_contract(), [make_card()],
                            [make_receipt()], make_policy(),
                            make_ledger(),
                            datetime(2026, 12, 3, 12, 0, 0))
        self.assertEqual(result.get("decisions") or [], [])
        self.assertTrue(result.get("errors"))

    def test_18_pack_dict_without_content_raises(self):
        with self.assertRaises(Exception):
            R.pack_inline([{"logical_name": "a.txt"}], make_policy())

    def test_18_dot_name_rejected(self):
        with self.assertRaises(Exception):
            R.pack_inline([(".", b"x")], make_policy())

    def test_18_nfc_duplicate_names_rejected(self):
        composed = "caf\u00e9.txt"
        decomposed = "cafe\u0301.txt"
        with self.assertRaises(Exception):
            R.pack_inline([(composed, b"one"), (decomposed, b"two")],
                          make_policy())


if __name__ == "__main__":
    unittest.main()
