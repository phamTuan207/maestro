"""Capability router, step 1: pure functions only.

The router matches task contracts to agents by verified capability
receipts, never by claims written on role cards. Card fields named
verified_at, evidence_ref and epoch are documentation only and are
ignored here. Only receipts passed in by the caller count as evidence.

Receipt trust rule: a capability is verified for an agent iff the
newest receipt matching (agent_id, name, scope) has result true, a
matching value, epoch equal to policy current_epoch, non-empty
verifier_id and probe_id, and a timestamp that is valid at the given
time (verified_at <= now + 60s skew and now < verified_at + 24h).
The model binding applies only when the receipt carries a model_ref:
a present model_ref must equal the card model_ref, an absent one
binds nothing. Any newest receipt whose result is not bool True
blocks the capability (it reads as a revocation) until a newer true
receipt re-verifies it, whatever encoding the producer used. The
newest receipt is selected before validation, so a malformed newest
receipt never falls back to an older one, and a blocking receipt
with an unparseable timestamp still blocks. No receipt means
unknown. Timestamps must be timezone-aware; naive timestamps are
invalid.

would_reserve is a simulation with a ledger version compare-and-swap.
It is not atomic across coordinators and is not enforcement.
Transactional reserve storage is a later step.

Requires PyYAML (safe_load only). No network, no agent calls.
"""

import base64
import binascii
import copy
import hashlib
import json
import math
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from fractions import Fraction

try:
    import yaml
except ImportError:  # pragma: no cover - exercised only without PyYAML
    yaml = None


class InlineTooLarge(Exception):
    """Raised when an inline package exceeds policy size limits."""


PHASES = ("plan", "spec", "implement", "review", "grade")
DELIVERIES = ("inline_full", "workspace_read")
BOOL_CAPS = frozenset([
    "can_read", "can_write", "can_execute", "inline_receive",
    "return_patch",
])
DEFAULT_SCOPE = "session"
SKEW = timedelta(seconds=60)
TTL = timedelta(hours=24)
LEASE = timedelta(hours=1)

CONTRACT_FIELDS = frozenset([
    "schema_version", "task_id", "revision", "phase", "objective",
    "plan_ref", "depends_on", "inputs", "output", "requires", "routes",
    "difficulty", "estimated_minutes", "budget", "deadline", "acceptance",
    "on_no_match", "data_class", "exclude_agent_ids", "exclude_families",
    "parent_task_id", "inputs_meta",
])
REQUIRED_FIELDS = (
    "schema_version", "task_id", "revision", "phase", "objective",
    "requires", "routes", "difficulty", "estimated_minutes", "deadline",
    "acceptance", "on_no_match",
)
ROUTE_FIELDS = frozenset(["id", "delivery", "requires"])
OUTPUT_FIELDS = frozenset(["kind", "base"])
BUDGET_FIELDS = frozenset(["max_tokens", "max_cost_usd", "max_attempts"])
INPUTS_META_FIELDS = frozenset(["id", "byte_size", "encoded_bytes"])


def _require_yaml():
    if yaml is None:
        raise ImportError(
            "PyYAML is required by router.router (dependency: pyyaml)")


if yaml is not None:
    class _UniqueKeyLoader(yaml.SafeLoader):
        pass

    def _construct_mapping_unique(loader, node, deep=False):
        seen = []
        for key_node, _value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            try:
                duplicate = key in seen
            except TypeError:
                duplicate = False
            if duplicate:
                raise ValueError("duplicate mapping key: %r" % (key,))
            seen.append(key)
        return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)

    _UniqueKeyLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
        _construct_mapping_unique)


def load_yaml(text):
    """Parse YAML text with safe_load semantics and duplicate checks."""
    _require_yaml()
    if isinstance(text, bytes):
        text = text.decode("utf-8")
    if not isinstance(text, str):
        raise ValueError("load_yaml requires YAML text")
    return yaml.load(text, Loader=_UniqueKeyLoader)


def _parse_ts(value):
    """Return an aware UTC datetime, or None when invalid or naive."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return None
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc)
    return None


def _require_now(now):
    parsed = _parse_ts(now)
    if parsed is None:
        raise ValueError("now must be a timezone-aware UTC timestamp")
    return parsed


def _format_ts(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, int):
        # Ints are always finite; math.isfinite raises OverflowError
        # on an int beyond float range.
        return True
    return math.isfinite(value)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _canonical_scope(scope):
    """Canonicalize a scope, or return None when the scope is invalid."""
    if not isinstance(scope, str):
        return None
    text = unicodedata.normalize("NFC", scope)
    if text.endswith("/"):
        text = text[:-1]
    if not text:
        return None
    if ".." in text or "//" in text or "%" in text or "\\" in text:
        return None
    for char in text:
        code = ord(char)
        if code < 32 or code == 127:
            return None
    if any(segment == "" for segment in text.split("/")):
        return None
    return text


def _is_supported_name(name, policy):
    if name in BOOL_CAPS or name == "machine_access":
        return True
    if name.startswith("skill.") and len(name) > len("skill."):
        return True
    policy = policy if isinstance(policy, dict) else {}
    for key in ("bool_capabilities", "capability_names"):
        extra = policy.get(key)
        if isinstance(extra, (list, tuple, set)) and name in extra:
            return True
    registry = policy.get("value_registry")
    if isinstance(registry, dict) and name in registry:
        return True
    return False


def _parse_requirement(req):
    """Split a requirement string into (name, scope), or None."""
    if not isinstance(req, str):
        return None
    text = req.strip()
    if not text:
        return None
    if "@" in text:
        name, scope = text.split("@", 1)
        if "@" in scope or not name or not scope:
            return None
        return (name, scope)
    return (text, DEFAULT_SCOPE)


def _normalize_text(text):
    if isinstance(text, bytes):
        text = text.decode("utf-8-sig")
    if not isinstance(text, str):
        raise ValueError("expected text input")
    if text.startswith("\ufeff"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n")


def parse_role_card(text):
    """Parse a Markdown role card with YAML frontmatter.

    Missing frontmatter or a missing capabilities block means zero
    capabilities, so legacy cards parse fine with everything unknown.
    Prose fields are never reinterpreted as capabilities. The legacy
    name field maps to agent_id. Limits are advisory only.
    """
    body = _normalize_text(text)
    lines = body.split("\n")
    frontmatter = {}
    if lines and lines[0].strip() == "---":
        end = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end = idx
                break
        if end is not None:
            parsed = load_yaml("\n".join(lines[1:end]))
            if parsed is None:
                parsed = {}
            if not isinstance(parsed, dict):
                raise ValueError("role card frontmatter must be a mapping")
            frontmatter = parsed
    capabilities = frontmatter.get("capabilities")
    if not isinstance(capabilities, list):
        capabilities = []
    limits = frontmatter.get("limits")
    if not isinstance(limits, dict):
        limits = {}
    card = {
        "schema_version": frontmatter.get("schema_version"),
        "agent_id": frontmatter.get("agent_id") or frontmatter.get("name"),
        "family": frontmatter.get("family"),
        "adapter_ref": frontmatter.get("adapter_ref"),
        "model_ref": frontmatter.get("model_ref"),
        "capabilities": capabilities,
        "limits": limits,
    }
    if "name" in frontmatter:
        card["name"] = frontmatter.get("name")
    return card


_FENCE_RE = re.compile(r"```yaml[ \t]*\n(.*?)```", re.DOTALL)


def parse_contract(text):
    """Parse a contract from a YAML document or a fenced yaml block.

    For Markdown input, the fenced block whose first key is
    schema_version is extracted. Parsing does not validate the schema;
    use validate_contract for that.
    """
    if isinstance(text, dict):
        return text
    body = _normalize_text(text)
    for match in _FENCE_RE.finditer(body):
        block = match.group(1)
        first_key = None
        for line in block.split("\n"):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            first_key = stripped.split(":", 1)[0].strip()
            break
        if first_key == "schema_version":
            parsed = load_yaml(block)
            if not isinstance(parsed, dict):
                raise ValueError("contract must be a mapping")
            return parsed
    parsed = load_yaml(body)
    if not isinstance(parsed, dict):
        raise ValueError("contract must be a mapping")
    return parsed


def parse_receipts(text):
    """Parse receipts from YAML text into a list of receipt mappings."""
    if isinstance(text, list):
        return text
    if isinstance(text, dict):
        nested = text.get("receipts")
        if isinstance(nested, list):
            return nested
        return [text]
    parsed = load_yaml(_normalize_text(text))
    if parsed is None:
        return []
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        nested = parsed.get("receipts")
        if isinstance(nested, list):
            return nested
        return [parsed]
    raise ValueError("receipts must be a list of mappings")


def effort_points(difficulty, minutes):
    """Effort points for a task: difficulty * ceil(minutes / 15)."""
    if _is_int(minutes):
        # Exact integer ceiling division: minutes / 15 raises
        # OverflowError for an int beyond float range.
        blocks = -(-minutes // 15)
        if _is_int(difficulty):
            return difficulty * blocks
        # A float difficulty times a huge block count overflows the
        # same way; multiply exactly and truncate, as the float
        # path's int() does.
        return int(Fraction(difficulty) * blocks)
    return int(difficulty * math.ceil(minutes / 15))


def _check_requirement_strings(values, field, errors):
    if not isinstance(values, list):
        errors.append("invalid_type: %s must be a list" % field)
        return
    for item in values:
        if _parse_requirement(item) is None:
            errors.append("invalid_requirement: %s entry %r" % (field, item))


def validate_contract(contract, now):
    """Validate a contract against the strict schema.

    Returns a list of error strings. An empty list means valid.
    Unknown fields anywhere are errors. The deadline must be an aware
    UTC timestamp later than now.
    """
    errors = []
    moment = _parse_ts(now)
    if moment is None:
        return ["invalid_timestamp: now must be timezone-aware UTC"]
    if isinstance(contract, str):
        try:
            contract = parse_contract(contract)
        except Exception as exc:
            return ["invalid_contract: %s" % exc]
    if not isinstance(contract, dict):
        return ["invalid_contract: contract must be a mapping"]
    for key in contract:
        if key not in CONTRACT_FIELDS:
            errors.append("unknown_field: %s" % key)
    for field in REQUIRED_FIELDS:
        if field not in contract:
            errors.append("missing_field: %s" % field)
    if "schema_version" in contract:
        version = contract.get("schema_version")
        if not _is_int(version) or version != 1:
            errors.append("invalid_schema_version: must equal 1")
    if "task_id" in contract:
        value = contract.get("task_id")
        if not isinstance(value, str) or not value:
            errors.append("invalid_task_id: must be a non-empty string")
    if "revision" in contract:
        value = contract.get("revision")
        if not _is_int(value) or value < 1:
            errors.append("invalid_revision: must be an int >= 1")
    phase = contract.get("phase")
    if "phase" in contract and phase not in PHASES:
        errors.append("unknown_phase: %r" % (phase,))
    if "objective" in contract:
        value = contract.get("objective")
        if not isinstance(value, str) or not value:
            errors.append("invalid_objective: must be a non-empty string")
    if "plan_ref" in contract:
        value = contract.get("plan_ref")
        if value is not None and not isinstance(value, str):
            errors.append("invalid_plan_ref: must be a string")
    for field in ("depends_on", "inputs"):
        if field in contract and not isinstance(contract.get(field), list):
            errors.append("invalid_type: %s must be a list" % field)
    if "output" in contract:
        output = contract.get("output")
        if not isinstance(output, dict):
            errors.append("invalid_output: must be a mapping")
        else:
            for key in output:
                if key not in OUTPUT_FIELDS:
                    errors.append("unknown_field: output.%s" % key)
            for key in ("kind", "base"):
                value = output.get(key)
                if not isinstance(value, str) or not value:
                    errors.append(
                        "invalid_output: %s must be a non-empty string" % key)
    global_requires = contract.get("requires")
    if "requires" in contract:
        _check_requirement_strings(global_requires, "requires", errors)
        if not isinstance(global_requires, list):
            global_requires = []
    else:
        global_requires = []
    routes = contract.get("routes")
    if "routes" in contract:
        if not isinstance(routes, list) or not routes:
            errors.append("invalid_routes: must be a non-empty list")
            routes = []
    else:
        routes = []
    seen_ids = set()
    for route in routes:
        if not isinstance(route, dict):
            errors.append("invalid_route: each route must be a mapping")
            continue
        for key in route:
            if key not in ROUTE_FIELDS:
                errors.append("unknown_field: route.%s" % key)
        route_id = route.get("id")
        if not isinstance(route_id, str) or not route_id:
            errors.append("invalid_route_id: must be a non-empty string")
        elif route_id in seen_ids:
            errors.append("duplicate_route_id: %s" % route_id)
        else:
            seen_ids.add(route_id)
        delivery = route.get("delivery")
        if delivery not in DELIVERIES:
            errors.append("invalid_delivery: %r" % (delivery,))
        route_requires = route.get("requires")
        if "requires" not in route:
            errors.append("missing_field: route.requires")
            route_requires = []
        else:
            _check_requirement_strings(
                route_requires, "route.requires", errors)
            if not isinstance(route_requires, list):
                route_requires = []
        effective = list(global_requires) + list(route_requires)
        if not effective:
            errors.append(
                "empty_effective_route: %s" % (route_id or "?"))
            continue
        names = set()
        for req in effective:
            parsed_req = _parse_requirement(req)
            if parsed_req is not None:
                names.add(parsed_req[0])
        if delivery == "inline_full" and "inline_receive" not in names:
            errors.append(
                "missing_inline_receive: route %s" % (route_id or "?"))
        if delivery == "workspace_read" and not (
                {"machine_access", "can_read"} <= names):
            errors.append(
                "missing_workspace_requires: route %s" % (route_id or "?"))
    if "difficulty" in contract:
        value = contract.get("difficulty")
        if not _is_int(value) or value < 1 or value > 5:
            errors.append("invalid_difficulty: must be an int 1-5")
    if "estimated_minutes" in contract:
        value = contract.get("estimated_minutes")
        if not _is_number(value) or value <= 0:
            errors.append("invalid_estimated_minutes: must be > 0")
    if "budget" in contract:
        budget = contract.get("budget")
        if not isinstance(budget, dict):
            errors.append("invalid_budget: must be a mapping")
        else:
            for key in budget:
                if key not in BUDGET_FIELDS:
                    errors.append("unknown_field: budget.%s" % key)
            for key, value in budget.items():
                if key in BUDGET_FIELDS and (
                        not _is_number(value) or value < 0):
                    errors.append(
                        "invalid_budget: %s must be a number >= 0" % key)
    if "deadline" in contract:
        deadline = _parse_ts(contract.get("deadline"))
        if deadline is None:
            errors.append(
                "invalid_deadline: must be a timezone-aware UTC timestamp")
        elif deadline <= moment:
            errors.append("invalid_deadline: must be after now")
    if "acceptance" in contract:
        acceptance = contract.get("acceptance")
        if not isinstance(acceptance, list) or not acceptance:
            errors.append("invalid_acceptance: must be a non-empty list")
        elif any(not isinstance(item, str) or not item
                 for item in acceptance):
            errors.append(
                "invalid_acceptance: entries must be non-empty strings")
    if "on_no_match" in contract:
        if contract.get("on_no_match") != "queue_until_deadline":
            errors.append("invalid_on_no_match: must be queue_until_deadline")
    if "data_class" in contract:
        value = contract.get("data_class")
        if not isinstance(value, str) or not value:
            errors.append("invalid_data_class: must be a non-empty string")
    for field in ("exclude_agent_ids", "exclude_families"):
        if field in contract:
            value = contract.get(field)
            if not isinstance(value, list) or any(
                    not isinstance(item, str) or not item
                    for item in value):
                errors.append(
                    "invalid_type: %s must be a list of strings" % field)
    if phase == "grade":
        excluded_ids = contract.get("exclude_agent_ids") or []
        excluded_families = contract.get("exclude_families") or []
        if not excluded_ids and not excluded_families:
            errors.append(
                "missing_exclusions: grade phase requires an exclusion")
    if "parent_task_id" in contract:
        value = contract.get("parent_task_id")
        if value is not None and not isinstance(value, str):
            errors.append("invalid_parent_task_id: must be a string")
    if "inputs_meta" in contract:
        meta = contract.get("inputs_meta")
        if not isinstance(meta, list):
            errors.append("invalid_inputs_meta: must be a list")
        else:
            for item in meta:
                if not isinstance(item, dict):
                    errors.append(
                        "invalid_inputs_meta: entries must be mappings")
                    continue
                for key in item:
                    if key not in INPUTS_META_FIELDS:
                        errors.append("unknown_field: inputs_meta.%s" % key)
                if not isinstance(item.get("id"), str) or not item.get("id"):
                    errors.append(
                        "invalid_inputs_meta: id must be a string")
                for key in ("byte_size", "encoded_bytes"):
                    value = item.get(key)
                    if not _is_number(value) or value < 0:
                        errors.append(
                            "invalid_inputs_meta: %s must be >= 0" % key)
    return errors


def _newest_receipt(receipts, agent_id, name, canonical_scope):
    """Return (receipt, verified_at, block_status) for the newest receipt.

    Selection runs over every receipt matching (agent_id, name, scope),
    whatever its result encoding, before any other validation, so a
    malformed newest receipt is never skipped in favor of an older
    one: verification requires the bool singleton True, and any other
    result on the newest receipt blocks (the caller returns "false").
    block_status is "false" when a matching receipt whose result is
    not True has an unparseable timestamp (a revocation that cannot
    be ordered still blocks), "missing" when same-timestamp true
    receipts disagree on value, else None. At an exact timestamp tie
    a not-True result wins over a True one, regardless of list order.
    The caller validates the returned receipt fully.
    """
    best = None
    best_at = None
    block_status = None
    ambiguous = False
    for receipt in receipts or []:
        if not isinstance(receipt, dict):
            continue
        if receipt.get("agent_id") != agent_id:
            continue
        if receipt.get("name") != name:
            continue
        if _canonical_scope(receipt.get("scope")) != canonical_scope:
            continue
        result = receipt.get("result")
        verified_at = _parse_ts(receipt.get("verified_at"))
        if verified_at is None:
            if result is not True:
                block_status = "false"
            continue
        if best_at is None or verified_at > best_at:
            best = receipt
            best_at = verified_at
            ambiguous = False
        elif verified_at == best_at:
            # Same-timestamp tie: a not-True result wins (safer), in
            # either list order.
            if result is not True and best.get("result") is True:
                best = receipt
                best_at = verified_at
                ambiguous = False
            elif result is True and best.get("result") is True and (
                    receipt.get("value") != best.get("value")):
                # True receipts disagreeing on value at the same instant
                # cannot be ordered; fail closed.
                ambiguous = True
    if ambiguous and block_status is None:
        block_status = "missing"
    return best, best_at, block_status


def _check_requirement(req, agent_id, receipts, policy, registry, moment,
                       card_model_ref=None):
    """Return verified, missing, false, value_mismatch or unsupported."""
    parsed_req = _parse_requirement(req)
    if parsed_req is None:
        return "unsupported"
    name, scope_raw = parsed_req
    canonical = _canonical_scope(scope_raw)
    if canonical is None or canonical not in registry:
        return "unsupported"
    if not _is_supported_name(name, policy):
        return "unsupported"
    receipt, verified_at, block_status = _newest_receipt(
        receipts, agent_id, name, canonical)
    if block_status is not None:
        return block_status
    if receipt is None:
        return "missing"
    # Any newest receipt whose result is not bool True blocks, in
    # whatever encoding the producer used; loosely encoded truth
    # gains nothing. A future-dated blocking receipt is not
    # trustworthy evidence, though: beyond the clock skew it reads
    # as malformed ("missing"), never as a revocation.
    if receipt.get("result") is not True:
        if verified_at > moment + SKEW:
            return "missing"
        return "false"
    # Validate the newest receipt fully. A malformed newest receipt
    # never falls back to an older one. The model binding applies
    # only when the receipt carries a model_ref: a present one must
    # equal the card model_ref, an absent one binds nothing.
    verifier_id = receipt.get("verifier_id")
    probe_id = receipt.get("probe_id")
    if not isinstance(verifier_id, str) or not verifier_id.strip() or (
            not isinstance(probe_id, str) or not probe_id.strip()):
        return "missing"
    receipt_model_ref = receipt.get("model_ref")
    if receipt_model_ref is not None and (
            receipt_model_ref != card_model_ref):
        return "missing"
    current_epoch = (policy or {}).get("current_epoch") if isinstance(
        policy, dict) else None
    if current_epoch is None:
        return "missing"
    if receipt.get("epoch") != current_epoch:
        return "missing"
    if not (verified_at <= moment + SKEW and moment < verified_at + TTL):
        return "missing"
    value = receipt.get("value")
    if name == "machine_access":
        allowed = (policy or {}).get("machine_access_allowed") if isinstance(
            policy, dict) else []
        if not isinstance(allowed, (list, tuple, set)):
            allowed = []
        if value not in allowed:
            return "value_mismatch"
    elif value is not True:
        return "value_mismatch"
    return "verified"


def _normalize_id(value):
    """Normalize an identifier for comparison: canonical NFC form,
    format characters dropped (Unicode category Cf, e.g. zero-width
    spaces), surrounding whitespace stripped, so a padded,
    invisible-character, or canonically-equivalent variant of an id
    cannot evade an exclusion or an allowlist."""
    if not isinstance(value, str):
        return value
    # Format characters drop out FIRST: a Cf char sitting between a
    # base letter and its combining mark is a composition barrier,
    # so normalizing first would leave the pair decomposed and the
    # id changed by the drop that follows.
    unformatted = "".join(
        char for char in value if unicodedata.category(char) != "Cf")
    return unicodedata.normalize("NFC", unformatted).strip()


def _family_excluded(family, exclude_families):
    """True when a card family matches the contract exclusion list.

    Cards normally carry one family name; a card carrying a list of
    names is excluded when any of its names is excluded. A family
    that is not a string, or a collection holding a non-string
    element, is a malformed family claim: it counts as excluded
    whenever the contract excludes anything at all, and is inert
    when the exclusion list is empty.
    """
    if isinstance(family, str):
        return _normalize_id(family) in exclude_families
    if isinstance(family, (list, tuple, set, frozenset)):
        if any(not isinstance(item, str) for item in family):
            return bool(exclude_families)
        return any(_normalize_id(item) in exclude_families
                   for item in family)
    return family is not None and bool(exclude_families)


def _ledger_state(ledger, agent_id, moment):
    agents = (ledger or {}).get("agents") if isinstance(
        ledger, dict) else {}
    if not isinstance(agents, dict):
        agents = {}
    entry = agents.get(agent_id)
    if not isinstance(entry, dict):
        entry = {}
    # Int and float points accumulate in separate lanes so a huge
    # int summed with a float cannot raise OverflowError mid-loop;
    # the lanes merge once, at the end.
    spent_int = 0
    spent_float = 0.0
    skipped = 0
    window_start = moment - TTL
    spent_items = entry.get("spent")
    if not isinstance(spent_items, list):
        spent_items = []
    for item in spent_items:
        if not isinstance(item, dict):
            skipped += 1
            continue
        points = item.get("points")
        stamp = _parse_ts(item.get("ts"))
        if not _is_number(points) or points < 0 or stamp is None:
            # Malformed entries never count toward load, but the
            # skip is surfaced on the decision, not silent.
            skipped += 1
            continue
        if window_start < stamp <= moment + SKEW:
            if _is_int(points):
                spent_int += points
            else:
                spent_float += points
    reserved_int = 0
    reserved_float = 0.0
    reserved_items = entry.get("reserved")
    if not isinstance(reserved_items, list):
        reserved_items = []
    for item in reserved_items:
        if not isinstance(item, dict):
            skipped += 1
            continue
        points = item.get("points", item.get("effort_points"))
        if not _is_number(points) or points < 0:
            skipped += 1
            continue
        lease = _parse_ts(item.get("lease_expires_at"))
        if lease is not None and lease <= moment:
            continue
        if _is_int(points):
            reserved_int += points
        else:
            reserved_float += points
    try:
        spent = spent_int + spent_float
    except OverflowError:
        spent = float("inf")
    try:
        reserved = reserved_int + reserved_float
    except OverflowError:
        reserved = float("inf")
    inflight = entry.get("inflight", 0)
    if isinstance(inflight, float) and inflight.is_integer():
        inflight = int(inflight)
    if not _is_int(inflight) or inflight < 0:
        # Fail closed: eligible() turns this into a parse_error rather
        # than reading a malformed count as spare capacity.
        raise ValueError("invalid_ledger: inflight must be an int >= 0")
    last_stamp = _parse_ts(entry.get("last_assigned"))
    last_key = last_stamp.timestamp() if last_stamp else float("-inf")
    return (spent, reserved, inflight, last_key,
            entry.get("last_assigned"), skipped)


def _over_budget_exact(max_tokens, price, max_cost, reserve_fraction):
    """Exact budget comparison for inputs that overflow float.

    Compares max_tokens * price * 1.2 against
    max_cost * (1 - reserve_fraction) with Fraction arithmetic, so a
    huge-int cap is a real (enormous) cap rather than infinity, a
    huge-int estimate is really over a finite cap, and a zero price
    is exactly zero however large the token count. Returns
    (over_budget, estimate_as_float), the estimate being inf only
    when it genuinely exceeds float range.
    """
    estimate = (Fraction(max_tokens) * Fraction(price)
                * Fraction(6, 5))
    threshold = Fraction(max_cost) * (1 - Fraction(reserve_fraction))
    return estimate > threshold, _exact_estimate(max_tokens, price)


def _exact_estimate(max_tokens, price):
    """The budget estimate computed exactly, as a float: inf only
    when the true value itself exceeds float range, so a zero price
    reports 0.0 however large the token count."""
    exact = (Fraction(max_tokens) * Fraction(price) * Fraction(6, 5))
    try:
        return float(exact)
    except OverflowError:
        return float("inf")


def _inflight_count(entry):
    """The entry's inflight count under the ledger state's rule:
    an integral float coerces to int; anything else that is not an
    int >= 0 raises ValueError instead of reading as spare capacity.
    """
    inflight = entry.get("inflight", 0)
    if isinstance(inflight, float) and inflight.is_integer():
        inflight = int(inflight)
    if not _is_int(inflight) or inflight < 0:
        raise ValueError("invalid_ledger: inflight must be an int >= 0")
    return inflight


def _identity_int(value):
    """Canonical int for an identity component, or the value itself
    when it has no int reading. Loose producers emit 1, "1", 1.0 and
    true for the same revision or attempt; those are one component,
    not four, or the tombstone is defeated by type juggling."""
    if _is_int(value):
        return value
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return int(text)
        except ValueError:
            pass
        try:
            number = float(text)
        except ValueError:
            return value
        return int(number) if number.is_integer() else value
    return value


def _reservation_identity(task_id, revision, attempt, agent_id):
    """Route-free identity of a reservation: the work itself, not
    the route it was reserved under. JSON-encoded so caller text
    containing separators cannot collide two identities, with the
    numeric components canonicalized so a type-juggled re-issue of
    the same work still matches. A null attempt is the loose
    serialization of an absent one and reads as attempt 1, the
    system default. Returns None when a component cannot be
    encoded at all; such an identity matches nothing."""
    if attempt is None:
        attempt = 1
    try:
        return json.dumps([task_id, _identity_int(revision),
                           _identity_int(attempt), agent_id])
    except (TypeError, ValueError):
        return None


def eligible(contract, cards, receipts, policy, ledger, now):
    """Decide which agents may take a contract, and pick one.

    Returns {task_id, revision, decisions, errors, chosen_agent_id}.
    Contract validation errors short-circuit with empty decisions.
    An empty eligible set means no dispatch.
    """
    try:
        moment = _require_now(now)
    except ValueError as exc:
        return {"task_id": None, "revision": None, "decisions": [],
                "errors": ["invalid_timestamp: %s" % exc],
                "chosen_agent_id": None}
    policy = policy if isinstance(policy, dict) else {}
    ledger = ledger if isinstance(ledger, dict) else {}
    if isinstance(contract, str):
        try:
            contract = parse_contract(contract)
        except Exception as exc:
            return {"task_id": None, "revision": None, "decisions": [],
                    "errors": ["invalid_contract: %s" % exc],
                    "chosen_agent_id": None}
    if not isinstance(contract, dict):
        return {"task_id": None, "revision": None, "decisions": [],
                "errors": ["invalid_contract: contract must be a mapping"],
                "chosen_agent_id": None}
    task_id = contract.get("task_id")
    revision = contract.get("revision")
    try:
        errors = validate_contract(contract, moment)
    except Exception as exc:
        return {"task_id": task_id, "revision": revision, "decisions": [],
                "errors": ["invalid_contract: %s" % exc],
                "chosen_agent_id": None}
    if errors:
        return {"task_id": task_id, "revision": revision, "decisions": [],
                "errors": errors, "chosen_agent_id": None}
    try:
        if isinstance(receipts, (str, dict)):
            receipts = parse_receipts(receipts)
    except Exception as exc:
        return {"task_id": task_id, "revision": revision, "decisions": [],
                "errors": ["invalid_receipts: %s" % exc],
                "chosen_agent_id": None}
    if receipts is None:
        receipts = []
    if not isinstance(receipts, list):
        return {"task_id": task_id, "revision": revision, "decisions": [],
                "errors": ["invalid_receipts: receipts must be a list"],
                "chosen_agent_id": None}
    card_errors = []
    if cards is None:
        cards_list = []
    elif isinstance(cards, (list, tuple)):
        cards_list = list(cards)
    elif isinstance(cards, (str, dict)):
        cards_list = [cards]
    else:
        cards_list = []
        card_errors.append("invalid_cards: cards must be a list")
    normalized_cards = []
    for card in cards_list:
        try:
            if isinstance(card, str):
                card = parse_role_card(card)
        except Exception as exc:
            card_errors.append("parse_error: %s" % exc)
            continue
        if isinstance(card, dict):
            normalized_cards.append(card)
        else:
            card_errors.append("parse_error: card must be a mapping")
    registry = set()
    scope_registry = policy.get("scope_registry")
    if not isinstance(scope_registry, (list, tuple, set)):
        scope_registry = []
    for scope in scope_registry:
        canonical = _canonical_scope(scope)
        if canonical is not None:
            registry.add(canonical)
    caps = policy.get("caps")
    if not isinstance(caps, dict):
        caps = {}
    cap_points = caps.get("effort_points_per_24h", 48)
    cap_inflight = caps.get("max_inflight", 1)
    if not _is_number(cap_points) or cap_points <= 0:
        cap_points = 48
    if not _is_int(cap_inflight) or cap_inflight < 0:
        cap_inflight = 1
    soft_threshold = policy.get("soft_threshold", 0.8)
    if not _is_number(soft_threshold) or soft_threshold < 0 or (
            soft_threshold > 1):
        soft_threshold = 0.8
    reserve_fraction = policy.get("acceptance_reserve_fraction", 0.2)
    if not _is_number(reserve_fraction) or reserve_fraction < 0 or (
            reserve_fraction > 1):
        reserve_fraction = 0.2
    try:
        task_points = effort_points(
            contract.get("difficulty"), contract.get("estimated_minutes"))
    except Exception as exc:
        return {"task_id": task_id, "revision": revision, "decisions": [],
                "errors": ["invalid_contract: %s" % exc],
                "chosen_agent_id": None}
    phase = contract.get("phase")
    difficulty = contract.get("difficulty")
    budget = contract.get("budget")
    if not isinstance(budget, dict):
        budget = {}
    max_tokens = budget.get("max_tokens")
    max_cost = budget.get("max_cost_usd")
    prices = policy.get("model_prices")
    if not isinstance(prices, dict):
        prices = {}
    tiers = policy.get("model_tiers")
    if not isinstance(tiers, dict):
        tiers = {}
    data_class = contract.get("data_class") or "standard"
    recipients_map = policy.get("data_recipients")
    if not isinstance(recipients_map, dict):
        recipients_map = {}
    inline_restricted = data_class in recipients_map
    allowed_recipients = recipients_map.get(data_class)
    if not isinstance(allowed_recipients, (list, tuple, set)):
        allowed_recipients = []
    allowed_recipients = [_normalize_id(item)
                          for item in allowed_recipients]
    inline_too_large = False
    meta = contract.get("inputs_meta")
    max_encoded = policy.get("max_inline_encoded_bytes")
    if isinstance(meta, list) and _is_number(max_encoded):
        total_encoded = 0
        try:
            for item in meta:
                if isinstance(item, dict) and _is_number(
                        item.get("encoded_bytes")):
                    total_encoded += item.get("encoded_bytes")
        except OverflowError:
            # A float item summed with a huge int item overflows;
            # fail closed as too large instead of crashing the call.
            inline_too_large = True
        else:
            inline_too_large = total_encoded > max_encoded
    global_requires = contract.get("requires")
    if not isinstance(global_requires, list):
        global_requires = []
    routes = contract.get("routes")
    if not isinstance(routes, list):
        routes = []
    exclude_ids = contract.get("exclude_agent_ids")
    if not isinstance(exclude_ids, list):
        exclude_ids = []
    exclude_ids = [_normalize_id(item) for item in exclude_ids]
    exclude_families = contract.get("exclude_families")
    if not isinstance(exclude_families, list):
        exclude_families = []
    exclude_families = [_normalize_id(item)
                        for item in exclude_families]
    decisions = []
    sort_keys = {}
    seen_agent_ids = set()
    for card in normalized_cards:
        agent_id = card.get("agent_id") or card.get("name")
        if not agent_id:
            card_errors.append("missing_agent_id: card skipped")
            continue
        if not isinstance(agent_id, str):
            card_errors.append("parse_error: agent_id must be a string")
            continue
        # One canonical id per agent: a padded or format-character
        # variant is the same agent, never a second one and never an
        # evasion of the exclusion lists.
        agent_id = _normalize_id(agent_id)
        if not agent_id:
            card_errors.append("missing_agent_id: card skipped")
            continue
        if agent_id in seen_agent_ids:
            card_errors.append("duplicate_agent_id: %s" % agent_id)
            continue
        seen_agent_ids.add(agent_id)
        family = card.get("family")
        if isinstance(family, str):
            family = _normalize_id(family)
        model_ref = card.get("model_ref")
        reasons = []
        hard_fail = False
        if agent_id in exclude_ids or (
                family is not None and _family_excluded(
                    family, exclude_families)):
            reasons.append("excluded")
            hard_fail = True
        inline_allowed = True
        if inline_restricted and agent_id not in allowed_recipients and (
                not isinstance(family, str)
                or family not in allowed_recipients):
            inline_allowed = False
        has_inline_route = any(
            isinstance(route, dict) and route.get("delivery") == "inline_full"
            for route in routes)
        if not inline_allowed and has_inline_route:
            reasons.append("data_not_allowed")
        if inline_too_large and has_inline_route:
            reasons.append("inline_too_large")
        route_id = None
        missing_ordered = []
        route_fail_codes = []
        for route in routes:
            if not isinstance(route, dict):
                continue
            delivery = route.get("delivery")
            if delivery == "inline_full" and (
                    not inline_allowed or inline_too_large):
                continue
            effective = []
            seen_reqs = set()
            for req in list(global_requires) + list(
                    route.get("requires") or []):
                if req not in seen_reqs:
                    seen_reqs.add(req)
                    effective.append(req)
            matched = True
            for req in effective:
                try:
                    status = _check_requirement(
                        req, agent_id, receipts, policy, registry, moment,
                        model_ref)
                except Exception:
                    status = "missing"
                if status == "verified":
                    continue
                matched = False
                if status == "missing":
                    if req not in missing_ordered:
                        missing_ordered.append(req)
                    if "needs_verification" not in route_fail_codes:
                        route_fail_codes.append("needs_verification")
                elif status == "false":
                    if "capability_false" not in route_fail_codes:
                        route_fail_codes.append("capability_false")
                elif status == "value_mismatch":
                    if "value_mismatch" not in route_fail_codes:
                        route_fail_codes.append("value_mismatch")
                elif status == "unsupported":
                    if "unsupported_requirement" not in route_fail_codes:
                        route_fail_codes.append("unsupported_requirement")
            if matched:
                route_id = route.get("id")
                break
        needs_verification = []
        if route_id is None:
            hard_fail = True
            needs_verification = missing_ordered
            for code in route_fail_codes:
                if code not in reasons:
                    reasons.append(code)
        tier = tiers.get(model_ref) if isinstance(model_ref, str) else None
        if tier not in ("high", "mid", "weak"):
            tier = None
        group = None
        if phase in ("plan", "spec", "review", "grade"):
            if tier == "high":
                group = "preferred"
            else:
                hard_fail = True
                reasons.append(
                    "tier_unknown" if tier is None else "tier_too_low")
        elif phase == "implement":
            if tier is None:
                hard_fail = True
                reasons.append("tier_unknown")
            elif tier == "weak":
                if difficulty >= 3 or not contract.get("acceptance"):
                    hard_fail = True
                    reasons.append("tier_too_low")
                else:
                    group = "preferred"
            elif tier == "mid":
                group = "preferred"
            else:
                group = "fallback"
        price = prices.get(model_ref) if isinstance(model_ref, str) else None
        estimated_cost = None
        if max_tokens is not None:
            if _is_number(price) and price >= 0:
                try:
                    estimated_cost = max_tokens * price * 1.2
                    if max_cost is not None and estimated_cost > (
                            max_cost * (1 - reserve_fraction)):
                        hard_fail = True
                        reasons.append("over_budget")
                except OverflowError:
                    # Huge int inputs overflow float conversion, on
                    # the estimate side or the cap side; the two mean
                    # opposite things, so decide exactly. A cap too
                    # large to convert is an enormous cap, not an
                    # infinite estimate.
                    if max_cost is not None:
                        over, exact_estimate = _over_budget_exact(
                            max_tokens, price, max_cost,
                            reserve_fraction)
                        if estimated_cost is None:
                            estimated_cost = exact_estimate
                        if over:
                            hard_fail = True
                            reasons.append("over_budget")
                    elif estimated_cost is None:
                        # Uncapped is no excuse for an infinite
                        # report: the exact estimate decides what
                        # the decision carries.
                        estimated_cost = _exact_estimate(max_tokens,
                                                         price)
            elif max_cost is not None:
                hard_fail = True
                reasons.append("budget_unknown")
        try:
            (spent, reserved, inflight, last_key, last_raw,
             ledger_skipped) = _ledger_state(ledger, agent_id, moment)
        except Exception:
            spent, reserved, inflight = 0, 0, 0
            last_key, last_raw = float("-inf"), None
            # The ledger failed to parse: the skipped count is
            # unknown, and reporting 0 would recreate the silent
            # skip this field exists to end.
            ledger_skipped = None
            load_ratio = float("inf")
            hard_fail = True
            reasons.append("parse_error")
        else:
            try:
                load_ratio = (spent + reserved + task_points) / cap_points
            except OverflowError:
                # The ledger parsed fine; only the ratio overflows
                # (a huge exact sum). That is an unbounded load, not
                # a parse error, and the parsed state stands.
                load_ratio = float("inf")
            if ledger_skipped:
                reasons.append("ledger_entries_skipped")
        if task_points > cap_points:
            hard_fail = True
            reasons.append("effort_exceeds_capacity")
        if inflight >= cap_inflight:
            hard_fail = True
            reasons.append("at_capacity")
        if load_ratio > 1.0:
            hard_fail = True
            reasons.append("over_cap")
        is_eligible = not hard_fail
        if is_eligible and load_ratio > soft_threshold:
            reasons.append("soft_exceeded")
        decision = {
            "agent_id": agent_id,
            "eligible": is_eligible,
            "route_id": route_id,
            "reasons": reasons,
            "needs_verification": needs_verification,
            "load_ratio": load_ratio,
            "effort_points": task_points,
            "group": group,
            "model_ref": model_ref,
            "family": family,
            "task_id": task_id,
            "revision": revision,
            "estimated_cost": estimated_cost,
            "last_assigned": last_raw,
            "ledger_skipped_entries": ledger_skipped,
        }
        decisions.append(decision)
        cost_key = estimated_cost if _is_number(estimated_cost) else (
            float("inf"))
        sort_keys[agent_id] = (load_ratio, cost_key, last_key, agent_id)
    pool = [item for item in decisions if item.get("eligible")]
    if phase == "implement":
        preferred = [item for item in pool
                     if item.get("group") == "preferred"]
        if preferred:
            pool = preferred
    soft_pool = [item for item in pool
                 if item.get("load_ratio", 0) <= soft_threshold]
    if soft_pool:
        pool = soft_pool
    pool.sort(key=lambda item: sort_keys[item.get("agent_id")])
    chosen = pool[0].get("agent_id") if pool else None
    return {"task_id": task_id, "revision": revision,
            "decisions": decisions, "errors": card_errors,
            "chosen_agent_id": chosen}


def would_reserve(decision, ledger, expected_version, now):
    """Simulate reserving a decision in a ledger (compare-and-swap).

    Returns a new ledger with version + 1 and a reservation record.
    Raises ValueError when the ledger version does not match the
    expected version, when the decision is not eligible, when
    effort_points is not a finite number above zero, or when the
    agent already holds a reservation with the same idempotency_key
    (duplicate_reservation). This is a simulation only: an in-memory
    reserve is not atomic across coordinators and is not enforcement.
    Transactional reserve storage is a later step.

    would_reserve trusts the decision as-is. The caller must re-run
    eligible() immediately before reserving. would_reserve does not
    re-validate TTL, epoch, or capacity itself.

    Reservations are tombstoned by identity (task_id, revision,
    attempt, agent_id), not by the route-included idempotency key:
    the same work settled or live-reserved under one route cannot be
    reserved again under another. The attempt component is
    caller-supplied (eligible() decisions do not carry one; it
    defaults to 1), so the tombstone binds exactly the attempt the
    caller names.
    """
    moment = _require_now(now)
    if isinstance(decision, dict) and "decisions" in decision:
        chosen_id = decision.get("chosen_agent_id")
        picked = None
        decisions_list = decision.get("decisions")
        if not isinstance(decisions_list, list):
            decisions_list = []
        for item in decisions_list:
            if isinstance(item, dict) and item.get("agent_id") == chosen_id:
                picked = item
                break
        if picked is None:
            raise ValueError("not_eligible: no chosen decision to reserve")
        decision = picked
    if not isinstance(decision, dict):
        raise ValueError("invalid_decision: decision must be a mapping")
    if decision.get("eligible") is not True:
        raise ValueError("not_eligible: decision is not eligible")
    agent_id = decision.get("agent_id")
    route_id = decision.get("route_id")
    points = decision.get("effort_points")
    task_id = decision.get("task_id")
    revision = decision.get("revision")
    if not isinstance(agent_id, str) or not agent_id or (
            not route_id) or not _is_number(points) or points <= 0:
        raise ValueError(
            "invalid_decision: agent_id, route_id and effort_points "
            "are required")
    if task_id is None or revision is None:
        raise ValueError(
            "invalid_decision: task_id and revision are required")
    base = ledger if isinstance(ledger, dict) else {"version": 0,
                                                     "agents": {}}
    current_version = base.get("version", 0)
    if current_version != expected_version:
        raise ValueError(
            "version_mismatch: expected %r, ledger has %r"
            % (expected_version, current_version))
    if not _is_int(current_version):
        raise ValueError("invalid_ledger: version must be an int")
    new_ledger = copy.deepcopy(base)
    new_ledger["version"] = current_version + 1
    agents = new_ledger.get("agents")
    if not isinstance(agents, dict):
        agents = {}
        new_ledger["agents"] = agents
    entry = agents.get(agent_id)
    if not isinstance(entry, dict):
        entry = {"spent": [], "reserved": [], "inflight": 0,
                 "last_assigned": None}
        agents[agent_id] = entry
    if not isinstance(entry.get("spent"), list):
        entry["spent"] = []
    if not isinstance(entry.get("reserved"), list):
        entry["reserved"] = []
    attempt = decision.get("attempt", 1)
    if not _is_int(revision) or not _is_int(attempt):
        # The identity tombstone is type-canonical; a decision whose
        # revision or attempt is not an int could mint a second
        # identity for the same work by type juggling alone.
        raise ValueError(
            "invalid_decision: revision and attempt must be ints")
    idempotency_key = decision.get("idempotency_key") or (
        "%s:%s:%s:%s:%s" % (task_id, revision, attempt, agent_id, route_id))
    for existing in entry["reserved"]:
        if isinstance(existing, dict) and (
                existing.get("idempotency_key") == idempotency_key):
            raise ValueError(
                "duplicate_reservation: %s" % idempotency_key)
    settled_keys = entry.get("settled_keys")
    if isinstance(settled_keys, list):
        for settled_key in settled_keys:
            if settled_key == idempotency_key:
                raise ValueError(
                    "duplicate_reservation: %s" % idempotency_key)
    # The tombstone binds the work, not the route: the same
    # (task_id, revision, attempt, agent_id) settled under one route
    # must not reserve again under another, and a live reservation
    # of the same work under any route blocks a second one.
    identity = _reservation_identity(task_id, revision, attempt,
                                     agent_id)
    if identity is None:
        raise ValueError(
            "invalid_decision: task_id cannot form an identity")
    settled_identities = entry.get("settled_identities")
    if isinstance(settled_identities, list) and (
            identity in settled_identities):
        raise ValueError("duplicate_reservation: %s" % identity)
    for existing in entry["reserved"]:
        if not isinstance(existing, dict):
            continue
        lease = _parse_ts(existing.get("lease_expires_at"))
        if lease is not None and lease <= moment:
            continue  # an expired lease no longer holds the work
        other = _reservation_identity(
            existing.get("task_id"), existing.get("revision"),
            existing.get("attempt", 1), agent_id)
        if other == identity:
            raise ValueError("duplicate_reservation: %s" % identity)
    record = {
        "points": points,
        "effort_points": points,
        "task_id": task_id,
        "revision": revision,
        "attempt": attempt,
        "route_id": route_id,
        "agent_id": agent_id,
        "model_ref": decision.get("model_ref"),
        "idempotency_key": idempotency_key,
        "lease_expires_at": _format_ts(moment + LEASE),
    }
    entry["reserved"].append(record)
    entry["inflight"] = _inflight_count(entry) + 1
    entry["last_assigned"] = _format_ts(moment)
    return new_ledger


def settle(ledger, reservation_key, actual_points, now):
    """Replace a reservation with a spent entry and return a new ledger.

    The reservation is found by idempotency key. The caller passes the
    actual points spent (failed attempts also spend points). Raises
    ValueError when no matching reservation exists, or when
    actual_points is not a finite number at or above zero. Actual
    points may be below the reserved points (early stop); the value
    is recorded as passed.
    """
    moment = _require_now(now)
    if not _is_number(actual_points) or actual_points < 0:
        raise ValueError(
            "invalid_actual_points: must be a finite number >= 0")
    key = reservation_key
    if isinstance(key, dict):
        key = key.get("idempotency_key")
    if not isinstance(ledger, dict):
        raise ValueError("invalid_ledger: ledger must be a mapping")
    new_ledger = copy.deepcopy(ledger)
    agents = new_ledger.get("agents")
    if not isinstance(agents, dict):
        agents = {}
    for agent_key, entry in agents.items():
        if not isinstance(entry, dict):
            continue
        reserved = entry.get("reserved")
        if not isinstance(reserved, list):
            continue
        for idx, record in enumerate(reserved):
            if isinstance(record, dict) and (
                    record.get("idempotency_key") == key):
                del reserved[idx]
                # Tombstone the key in this entry: a settled key must
                # never reserve again (would_reserve checks this list).
                settled_keys = entry.get("settled_keys")
                if not isinstance(settled_keys, list):
                    settled_keys = []
                    entry["settled_keys"] = settled_keys
                if key not in settled_keys:
                    settled_keys.append(key)
                # Tombstone the route-free identity too, keyed by
                # the entry the record was found under (the record's
                # own agent_id field is a claim; the entry key is
                # where the reservation actually lived). A record
                # missing attempt tombstones attempt 1, the same
                # default the live check applies, so settling never
                # weakens a block that held while the record was
                # live. Records missing task or revision cannot form
                # an identity; the key tombstone above still covers
                # their replay.
                if record.get("task_id") is not None and (
                        record.get("revision") is not None):
                    identity = _reservation_identity(
                        record.get("task_id"), record.get("revision"),
                        record.get("attempt", 1), agent_key)
                    identities = entry.get("settled_identities")
                    if not isinstance(identities, list):
                        identities = []
                        entry["settled_identities"] = identities
                    if identity is not None and (
                            identity not in identities):
                        identities.append(identity)
                if not isinstance(entry.get("spent"), list):
                    entry["spent"] = []
                entry["spent"].append({
                    "points": actual_points,
                    "ts": _format_ts(moment),
                })
                entry["inflight"] = max(
                    0, _inflight_count(entry) - 1)
                version = new_ledger.get("version", 0)
                new_ledger["version"] = (
                    version + 1 if _is_int(version) else 1)
                return new_ledger
    raise ValueError("reservation_not_found: %r" % (key,))


_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _logical_name_error(name):
    if not isinstance(name, str) or not name:
        return "logical_name must be a non-empty string"
    if name == ".":
        return "logical_name must be a label, never a path: %r" % name
    if "/" in name or "\\" in name or ".." in name or "\x00" in name:
        return "logical_name must be a label, never a path: %r" % name
    if _DRIVE_RE.match(name):
        return "logical_name must be a label, never a path: %r" % name
    for char in name:
        code = ord(char)
        if code < 32 or code == 127:
            return "logical_name contains control characters: %r" % name
    return None


def pack_inline(files, policy):
    """Pack inline files with per-file size, hash and encoding.

    Hash and size are computed on raw bytes before encoding. Encoding
    is utf-8 only when the bytes decode as utf-8, re-encode
    identically and contain no carriage return; otherwise base64.
    Exceeding policy file-count or total-byte limits raises
    InlineTooLarge. Bad or duplicate logical names raise ValueError.
    """
    policy = policy if isinstance(policy, dict) else {}
    try:
        items = list(files or [])
    except TypeError:
        raise TypeError("pack_inline files must be an iterable of pairs")
    max_files = policy.get("max_inline_files")
    max_total = policy.get("max_inline_total_bytes")
    if _is_number(max_files) and len(items) > max_files:
        raise InlineTooLarge(
            "inline_too_large: %d files exceeds limit %s"
            % (len(items), max_files))
    seen = set()
    packed = []
    total_bytes = 0
    total_encoded = 0
    for item in items:
        if isinstance(item, dict):
            name = item.get("logical_name")
            if "content" in item:
                raw = item.get("content")
            elif "bytes" in item:
                raw = item.get("bytes")
            else:
                raise ValueError(
                    "pack_inline dict items need content or bytes: %r"
                    % (name,))
        else:
            try:
                name, raw = item
            except (TypeError, ValueError):
                raise ValueError(
                    "pack_inline items must be (name, content) pairs")
        if not isinstance(name, str):
            raise TypeError("logical_name must be a string")
        name = unicodedata.normalize("NFC", name)
        problem = _logical_name_error(name)
        if problem:
            raise ValueError(problem)
        if name in seen:
            raise ValueError("duplicate logical_name: %r" % name)
        seen.add(name)
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        elif isinstance(raw, (bytes, bytearray)):
            raw = bytes(raw)
        else:
            raise TypeError(
                "inline content must be str or bytes: %r" % (name,))
        total_bytes += len(raw)
        encoding = "base64"
        content = base64.b64encode(raw).decode("ascii")
        if b"\r" not in raw:
            try:
                decoded = raw.decode("utf-8")
            except UnicodeDecodeError:
                decoded = None
            if decoded is not None and decoded.encode("utf-8") == raw:
                encoding = "utf-8"
                content = decoded
        total_encoded += len(content.encode("utf-8"))
        packed.append({
            "logical_name": name,
            "byte_size": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "encoding": encoding,
            "content": content,
        })
    if _is_number(max_total) and total_bytes > max_total:
        raise InlineTooLarge(
            "inline_too_large: %d bytes exceeds limit %s"
            % (total_bytes, max_total))
    return {"files": packed, "total_bytes": total_bytes,
            "total_encoded_bytes": total_encoded}


def verify_inline(package):
    """Verify an inline package. Returns {ok, errors}."""
    errors = []
    if not isinstance(package, dict):
        return {"ok": False, "errors": ["package must be a mapping"]}
    files = package.get("files")
    if not isinstance(files, list):
        return {"ok": False, "errors": ["package files must be a list"]}
    seen = set()
    declared_total = 0
    encoded_total = 0
    for entry in files:
        if not isinstance(entry, dict):
            errors.append("file entry must be a mapping")
            continue
        name = entry.get("logical_name")
        if isinstance(name, str):
            name = unicodedata.normalize("NFC", name)
        problem = _logical_name_error(name)
        if problem:
            errors.append(problem)
        elif name in seen:
            errors.append("duplicate logical_name: %r" % name)
        else:
            seen.add(name)
        encoding = entry.get("encoding")
        content = entry.get("content")
        raw = None
        if encoding == "utf-8":
            if not isinstance(content, str):
                errors.append("utf-8 content must be text: %r" % (name,))
            else:
                try:
                    raw = content.encode("utf-8", "strict")
                except UnicodeEncodeError:
                    errors.append("utf-8 decode failed: %r" % (name,))
        elif encoding == "base64":
            if not isinstance(content, str):
                errors.append("base64 content must be text: %r" % (name,))
            else:
                try:
                    raw = base64.b64decode(content, validate=True)
                except (binascii.Error, ValueError):
                    errors.append("base64 decode failed: %r" % (name,))
        else:
            errors.append("unknown encoding %r: %r" % (encoding, name))
        if isinstance(content, str):
            encoded_total += len(content.encode("utf-8"))
        if _is_number(entry.get("byte_size")):
            try:
                declared_total += entry.get("byte_size")
            except OverflowError:
                # A float byte_size summed with a huge int byte_size
                # overflows; the declared total cannot be trusted.
                errors.append("byte_size total overflow: %r" % (name,))
        if raw is None:
            continue
        if entry.get("byte_size") != len(raw):
            errors.append("byte_size mismatch: %r" % (name,))
        if entry.get("sha256") != hashlib.sha256(raw).hexdigest():
            errors.append("sha256 mismatch: %r" % (name,))
    if "total_bytes" in package and package.get("total_bytes") != (
            declared_total):
        errors.append("total_bytes mismatch")
    if "total_encoded_bytes" in package and package.get(
            "total_encoded_bytes") != encoded_total:
        errors.append("total_encoded_bytes mismatch")
    return {"ok": not errors, "errors": errors}
