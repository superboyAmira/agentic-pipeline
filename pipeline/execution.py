"""Immutable execution policy and deterministic Step 4 group selection."""
import json

from . import batch


def freeze(value=None):
    """Isolation and collective acceptance apply only to parallel writers."""
    policy = dict(version=1, strategy="auto", collective_acceptance=False, require_isolation=False)
    if value is not None:
        if not isinstance(value, dict) or value.keys() - policy.keys():
            raise ValueError("invalid execution policy")
        policy.update(value)
    if (type(policy["version"]) is not int or policy["version"] != 1
            or policy["strategy"] not in ("auto", "shared", "isolated", "sequential")
            or type(policy["collective_acceptance"]) is not bool
            or type(policy["require_isolation"]) is not bool
            or policy["strategy"] == "shared" and policy["require_isolation"]):
        raise ValueError("invalid execution strategy or isolation requirements")
    return policy


def _mode(policy, count, capacity, attributed, isolated, barrier):
    strategy = policy["strategy"]
    if strategy == "sequential":
        return "sequential", "sequential policy"
    if count == 1:
        return "sequential", barrier or "one ready item"
    can_share = not policy["require_isolation"] and (attributed or policy["collective_acceptance"])
    if capacity < 2:
        reason = "insufficient parallel or attempt budget"
    elif strategy != "isolated" and can_share:
        return "shared", "host attribution" if attributed else "collective acceptance"
    elif strategy != "shared" and isolated:
        return "isolated", "confirmed worktree base"
    elif strategy == "shared":
        reason = "shared requires host attribution or collective acceptance"
    elif strategy == "isolated" or policy["require_isolation"]:
        reason = "isolated requires a confirmed clean worktree base"
    else:
        reason = "no safe shared or isolated route"
    if strategy != "auto":
        raise ValueError(f"requested {strategy} unavailable: {reason}")
    return "sequential", reason


def select(policy, plan, items, budget, *, attributed=False, isolated=False):
    """Keep the established contiguous prefix and explain every deferral."""
    policy = freeze(policy)
    accepted = batch.accepted_positions(items)
    indexed = {i["position"]: i for i in items}
    if sorted(indexed) != [p["number"] for p in plan]:
        raise ValueError("work items do not match plan")
    candidates, reasons = [], {}
    barrier = None
    for spec in plan:
        number = spec["number"]
        item = indexed[number]
        if number in accepted:
            if not spec["ready"]:
                raise ValueError("accepted item has unmet dependencies")
            if candidates:
                barrier = barrier or "accepted item boundary"
            continue
        if item["status"] not in ("pending", "retry"):
            raise ValueError("settle or accept previous writers before reserving a group")
        if not spec["ready"]:
            barrier = "dependency"
        elif len(candidates) == batch.MAX_WRITERS:
            barrier = "group capacity"
        elif not barrier and candidates:
            if spec["boundary_before"] or not spec["parallel"] or spec["group"] != candidates[0]["group"]:
                barrier = "serial or group boundary"
            else:
                for peer in candidates:
                    barrier = batch.overlap(spec, peer)
                    if barrier:
                        break
        if barrier:
            reasons[number] = barrier
            continue
        candidates.append(dict(spec, item_id=item["id"], attempt=item["attempt"] + 1))
        if not spec["parallel"]:
            barrier = "serial or unknown effects"
    if not candidates:
        raise ValueError("no ready implementation items")
    mode, reason = _mode(policy, len(candidates), budget["capacity"], attributed is True,
                         isolated is True, next(iter(reasons.values()), None))
    limit = 1 if mode == "sequential" else budget["capacity"]
    for item in candidates[limit:]:
        reasons[item["number"]] = reason if limit == 1 else "group capacity"
    members = candidates[:limit]
    deferred = [dict(number=p["number"], reason=reasons[p["number"]])
                for p in plan if p["number"] in reasons]
    return dict(mode=mode, reason=reason, members=members, deferred=deferred,
                collective=mode == "shared" and attributed is not True)


def protect(members, protected):
    """Apply the same alias, ancestor and resource rules as group selection."""
    reserved = dict(files=list(protected), resources=[], reads=[])
    for member in members:
        writes = dict(files=member["files"], resources=member.get("resources", []), reads=[])
        if batch.overlap(writes, reserved):
            raise ValueError("writer scope overlaps protected verification inputs")


def isolated_order(members):
    """Recheck the closed plan order and every pair of effects before integration."""
    positions = [m["number"] for m in members]
    if not 2 <= len(members) <= batch.MAX_WRITERS or positions != sorted(set(positions)):
        raise ValueError("invalid integration order")
    for i, member in enumerate(members):
        if any(batch.overlap(member, peer) for peer in members[:i]):
            raise ValueError("overlapping isolated writers")


def group(db, task_id, group_id):
    """Read the closed membership from the journal, never from a host reply."""
    rows = db.execute("""SELECT details FROM events WHERE task_id=? AND kind='execution_group_v1'
                         AND json_extract(details,'$.group_id')=?""", (task_id, group_id)).fetchall()
    if len(rows) != 1:
        raise ValueError("missing or ambiguous execution group")
    return json.loads(rows[0][0])


def for_item(db, task_id, item_id):
    """A scoped fixer extends the original implementation group."""
    row = db.execute("""SELECT json_extract(e.details,'$.execution_group_v1')
                        FROM events e WHERE task_id=? AND kind='dispatch_pending'
                        AND json_extract(e.details,'$.item_id')=?
                        AND json_extract(e.details,'$.role')='implementer'
                        ORDER BY e.id DESC LIMIT 1""", (task_id, item_id)).fetchone()
    if row and row[0]:
        return group(db, task_id, row[0])


def delta(before, after):
    left, right = dict(before), dict(after)
    return [[name, right.get(name)] for name in sorted(left.keys() | right.keys())
            if left.get(name) != right.get(name)]
