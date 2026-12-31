"""Creation-time criteria and their interpretation against a single parent check."""
import re

from .privacy import redact, redact_output


def _name(value):
    return (isinstance(value, str) and 0 < len(value) <= 512 and value.strip() == value
            and value.isprintable() and redact_output(value) == value)


def validate_inventory(spec, *, names_required=True):
    if not isinstance(spec, dict) or spec.keys() - {"tests", "subtests", "allow_skips"}:
        raise ValueError("invalid inventory fields")
    if type(spec.get("allow_skips", False)) is not bool:
        raise ValueError("invalid inventory skip policy")
    for key in ("tests", "subtests"):
        names = spec.get(key, [])
        if (not isinstance(names, list) or len(names) > 256 or not all(map(_name, names))
                or len(names) != len(set(names))):
            raise ValueError("invalid inventory names")
    if names_required and not (spec.get("tests") or spec.get("subtests")):
        raise ValueError("missing mandatory inventory names")


def _inventory_id(entry):
    suffix = f"/{entry['item']}" if "item" in entry else ""
    return "inventory/" + entry["step"] + suffix


def validate(value, mode):
    if not isinstance(value, dict) or value.keys() - {"inventory", "obligations"} or redact(value) != value:
        raise ValueError("invalid acceptance requirements")
    seen = set()
    for field in ("inventory", "obligations"):
        entries = value.get(field, [])
        if not isinstance(entries, list) or len(entries) > 128:
            raise ValueError("expected bounded acceptance list")
        for entry in entries:
            if not isinstance(entry, dict) or not _name(entry.get("step")):
                raise ValueError("missing acceptance step")
            rest = dict(entry)
            rest.pop("step")
            key = _inventory_id(entry)
            item = rest.pop("item", None)
            if "item" in entry and (type(item) is not int or not 1 <= item <= 2147483647
                                    or mode in ("review-only", "pr-only") or mode == "quick" and item != 1):
                raise ValueError("invalid acceptance item position")
            if field == "obligations":
                key = rest.pop("id", None)
                if (not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", key)
                        or type(rest.pop("critical", True)) is not bool):
                    raise ValueError("invalid obligation")
            if key in seen:
                raise ValueError("duplicate acceptance criterion")
            seen.add(key)
            validate_inventory(rest, names_required=field == "inventory")
    if not seen:
        raise ValueError("empty acceptance requirements")
    return value


def criteria(value):
    for entry in value.get("inventory", []):
        yield dict(entry, id=_inventory_id(entry), critical=True)
    yield from value.get("obligations", [])


def inventory_error(spec, evidence):
    """Only successful, uniquely identified cases count, never skipped parents or cache hits."""
    from .checks import consistent
    if not isinstance(evidence, dict) or evidence.get("runner") not in ("unittest", "go-json") or not consistent(
            evidence, evidence["runner"]):
        return "test inventory unavailable or invalid"
    if evidence.get("cached") is not False or evidence.get("truncated") is not False:
        return "cached or truncated test inventory"
    if evidence.get("skipped") and not spec.get("allow_skips", False):
        return "disallowed skipped tests"
    if evidence.get("failed") or not evidence.get("passed"):
        return "no passing inventory"
    for kind in ("tests", "subtests"):
        if not spec.get(kind):
            continue
        if evidence.get("complete") is not True or kind == "subtests" and not evidence.get("subtests_available"):
            return "required test names unavailable"
        for name in spec[kind]:
            matches = [case["status"] for case in evidence[kind]
                       if name == case["name"] or case["package"] and name == case["package"] + "::" + case["name"]]
            if matches != ["pass"]:
                return "missing, ambiguous or unsuccessful mandatory test"
    return ""


def check_error(step, row, config):
    if "protected_inputs" in step:
        digest = config.get("protected_digests", {}).get(step["name"])
        if not digest or row.get("protected_digest") != digest:
            return "missing or stale protected verification evidence"
    if "inventory" in step:
        return inventory_error(step["inventory"], row.get("inventory"))
    return ""


def report(value, config, result, *, current):
    checks = {step["name"]: step for step in config["steps"] if not step.get("optional")}
    rows = {step["name"]: step for step in result.get("steps", [])}
    entries = list(criteria(value))
    entries.extend(dict(step=name, id="check/" + name, critical=True, **step["inventory"])
                   for name, step in checks.items() if "inventory" in step)
    items = []
    for entry in entries:
        name = entry["step"]
        row = rows.get(name)
        status, reason = "unverified", "missing mandatory check"
        if not current or result.get("partial", False):
            reason = "stale or partial verification"
        elif not entry["id"].startswith("check/") and name not in config.get("acceptance_steps", checks):
            reason = "unprotected or missing check"
        elif name in checks and row and row["status"] == "fail":
            status, reason = "rejected", "check failed"
        elif name in checks and row and row["status"] == "pass" and row["exit_code"] == 0:
            reason = check_error(checks[name], row, config)
            if not reason and (entry.get("tests") or entry.get("subtests") or "inventory" in row):
                reason = inventory_error(entry, row.get("inventory"))
            if not reason:
                status = "verified"
            elif reason.startswith(("disallowed", "missing,")):
                status = "rejected"
        items.append(dict(id=entry["id"], step=name, item=entry.get("item"),
                          critical=entry.get("critical", True), status=status, reason=reason))
    return dict(configured=bool(items), criteria=items)


def require(report, position=None):
    positions = position if isinstance(position, (list, tuple)) else (position,)
    for entry in report["criteria"]:
        if (entry["critical"] and entry["status"] != "verified"
                and (position is None or entry["item"] is None or entry["item"] in positions)):
            raise ValueError(f"critical acceptance criterion {entry['id']} is {entry['status']}")
