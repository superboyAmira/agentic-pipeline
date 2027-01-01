"""Validated T3 presets, immutable task consent and single-use failure evidence."""
import json
import os
from pathlib import Path
import re
import stat

from . import t3, usage
from .privacy import REDACTED, redact, unique_fields
from .settings import layers_digest


GLOBAL_CONFIG = Path.home() / ".config" / "agentic-pipeline" / "routing.json"
PRESETS = {"astra": t3._ASTRA, "flash": t3._FLASH}
WRITERS = {"implementer", "fixer", "docs"}
READERS = {"bootstrap", "research"}
REVIEWS = {"plan-review", "external-review", "testing", "implementation", "quality",
           "documentation", "simplification", "smells"}


def resolve_profile(profile):
    """Resolve a reusable child profile without granting task approval."""
    if (not isinstance(profile, dict) or not ({"roles"} <= set(profile) <= {"roles", "presets", "parent"})
            or not isinstance(profile["roles"], dict) or not profile["roles"]
            or profile["roles"].keys() - WRITERS - READERS - REVIEWS
            or not isinstance(profile.get("presets", {}), dict) or redact(profile) != profile):
        raise ValueError("invalid child routing profile")
    return _resolve(profile["roles"], profile.get("presets", {}), parent=profile.get("parent"))


def global_routes(profile, path=None):
    """Load the private global routing profile for `new`, or None for built-in defaults."""
    target = Path(path) if path is not None else GLOBAL_CONFIG
    try:
        info = target.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or info.st_size > 256 * 1024):
        raise ValueError(f"expected a private routing config (chmod 600): {target}")
    try:
        data = json.loads(target.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    except (OSError, ValueError) as exc:
        raise ValueError(f"invalid routing config: {target}") from exc
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("profiles", {}), dict):
        raise ValueError(f"invalid routing config: {target}")
    section = data["profiles"].get(profile)
    if not section:
        return None
    if not isinstance(section, dict):
        raise ValueError(f"invalid global routing for profile {profile}")
    routes = {k: section[k] for k in ("parent", "presets", "roles") if k in section}
    try:
        resolve_profile(routes)
    except ValueError as exc:
        raise ValueError(f"invalid global routing for profile {profile}") from exc
    return dict(routes, approved=True, source=f"global:{profile}:{layers_digest(routes)[:12]}")


def global_compaction(profile, path=None):
    """Return the validated parent auto-compaction policy from the global routing config, or None."""
    target = Path(path) if path is not None else GLOBAL_CONFIG
    try:
        info = target.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or info.st_size > 256 * 1024):
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != 1:
        return None
    section = (data.get("profiles") or {}).get(profile)
    parent = (section.get("compaction") or {}).get("parent") if isinstance(section, dict) else None
    if not isinstance(parent, dict):
        return None
    soft, hard = parent.get("target"), parent.get("hard")
    cliff = parent.get("priceCliff")
    if type(soft) is not int or type(hard) is not int or not 10_000 <= soft < hard <= 4_000_000:
        return None
    if cliff is not None and (type(cliff) is not int or cliff <= 0):
        cliff = None
    return dict(target=soft, hard=hard, priceCliff=cliff)


def _parent_target(targets, parent):
    if parent is None:
        return dict(targets["astra"], options=targets["astra"]["options"].copy())
    if isinstance(parent, str):
        if parent not in targets:
            raise ValueError("unsupported T3 preset")
        target = targets[parent]
        return dict(target, options=target["options"].copy())
    if isinstance(parent, dict):
        provider, model, options = t3._route(parent)
        return dict(providerInstanceId=provider, model=model, options=options)
    raise ValueError("invalid parent route")


def _resolve(approved, presets, *, parent=None):
    targets = {name: dict(providerInstanceId=provider, model=model, options=options.copy())
               for name, (provider, model, options) in PRESETS.items()}
    for name, target in presets.items():
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name)
                or name in PRESETS):
            raise ValueError("invalid or reserved T3 preset")
        provider, model, options = t3._route(target)
        targets[name] = dict(providerInstanceId=provider, model=model, options=options)
    used = set()

    def resolve(name):
        if not isinstance(name, str) or name not in targets:
            raise ValueError("unsupported T3 preset")
        used.add(name)
        target = targets[name]
        return dict(target, options=target["options"].copy())

    parent_target = _parent_target(targets, parent)
    if isinstance(parent, str):
        used.add(parent)

    roles = {}
    for role in sorted(WRITERS | READERS | REVIEWS):
        default = "astra" if role in WRITERS or role == "external-review" else "flash"
        spec = approved.get(role, {"primary": default})
        if not isinstance(spec, dict) or set(spec) not in ({"primary"}, {"primary", "fallback"}):
            raise ValueError("invalid role route")
        entry = dict(primary=resolve(spec["primary"]), runtimeMode="auto",
                     access="scoped-write" if role in WRITERS else "read-only")
        if "fallback" in spec:
            entry["fallback"] = resolve(spec["fallback"])
            if entry["fallback"] == entry["primary"]:
                raise ValueError("fallback must be distinct")
        roles[role] = entry
    if presets.keys() - used:
        raise ValueError("unused T3 preset")
    authors = {roles[role][key]["model"] for role in WRITERS for key in ("primary", "fallback")
               if key in roles[role]} | {parent_target["model"]}
    for role in REVIEWS:
        if roles[role].get("fallback", {}).get("model") in authors:
            raise ValueError("independent fallback cannot use author model")
    return targets, roles


def freeze(mode, routes=None, benchmark=False):
    fixed = mode == "eval" or benchmark
    if type(benchmark) is not bool or fixed and routes is not None:
        raise ValueError("fixed benchmark routes cannot be changed")
    approval = None
    if routes is None:
        targets, roles = _resolve({}, {})
        parent_target = _parent_target(targets, None)
    else:
        if (not isinstance(routes, dict) or routes.get("approved") is not True
                or not isinstance(routes.get("source"), str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", routes["source"])
                or redact(routes["source"]) != routes["source"]):
            raise ValueError("expected explicit task route approval and source reference")
        profile = {k: v for k, v in routes.items() if k not in ("approved", "source")}
        targets, roles = resolve_profile(profile)
        parent_target = _parent_target(targets, profile.get("parent"))
        approval = dict(source=routes["source"], roles=sorted(routes["roles"]))
    return dict(mode=mode, fixed=fixed, parent=parent_target, roles=roles, approval=approval,
                review_packet_v1=True)


def diagnostics(capabilities, profile=None):
    """Return only allowlisted fields. A catalog is never an authorization."""
    def check(fn, *args):
        try:
            fn(*args)
            return dict(available=True)
        except ValueError as exc:
            return dict(available=False, reason=str(exc))

    if not isinstance(capabilities, dict):
        raise ValueError("expected T3 catalog")
    targets, roles = _resolve({}, {}) if profile is None else resolve_profile(profile)
    parent_target = _parent_target(targets, None if profile is None else profile.get("parent"))
    return dict(parent=check(t3.validate_parent, capabilities, parent_target),
                providers={k: dict(target=v, **check(t3._bind, t3._route(v), capabilities))
                           for k, v in targets.items()}, defaults=roles)


def select(policy, role, fallback_for):
    key = "primary" if fallback_for is None else "fallback"
    spec = policy["roles"][role]
    if key not in spec or key == "fallback" and (not fallback_for or policy["fixed"]):
        raise ValueError("fallback not authorized")
    return spec[key]


def review_authority(policy, role, launch, fallback_for):
    """Only a frozen default or a task-approved role may receive review material."""
    spec = policy["roles"][role]
    approved = policy["approval"]
    default = freeze(policy["mode"])["roles"][role]
    if (policy.get("review_packet_v1") is not True or role not in REVIEWS
            or spec.get("access") != "read-only" or spec.get("runtimeMode") != "auto"
            or launch["runtimeMode"] != "auto" or launch["interactionMode"] != "plan"
            or launch["isolation"] != "shared" or launch["role"] != "review"
            or launch["target"] != select(policy, role, fallback_for)
            or spec != default and (policy["fixed"] or not approved or not approved.get("source")
                                    or role not in approved["roles"])):
        raise ValueError("unauthorized review packet route")
    return layers_digest([policy, role, launch["target"], fallback_for])


def binding(job, details):
    return layers_digest([job["step_id"], job["work_item_id"], job["role"], details["scope"],
                          details["before"], details.get("lens"), details.get("plan_id")])


def _event(db, task, kind, request):
    rows = db.execute("""SELECT id,details FROM events WHERE task_id=? AND kind=?
                       AND json_extract(details,'$.request_id')=?
                       AND json_extract(details,'$.status') IS NOT 'running'""",
                      (task, kind, request)).fetchall()
    if len(rows) != 1:
        raise ValueError("missing or ambiguous route evidence")
    return rows[0][0], json.loads(rows[0][1])


def authorize(db, row, prior, details, info, step_id, fallback_for, pending, policy, source):
    role, task = info["role"], row["task_id"]
    target = details["launch"]["target"]
    receipt = dict(target=target, binding=binding(dict(step_id=step_id, work_item_id=info["item_id"],
                                                      role=role), details))
    if fallback_for is not None:
        if pending or not prior or prior[0]["request_id"] != fallback_for:
            raise ValueError("fallback requires idle task and latest failed attempt")
        job = prior[0]
        old = json.loads(job["details"])
        start, launch = _event(db, task, "dispatch_pending", fallback_for)
        end, result = _event(db, task, "agent_result", fallback_for)
        discard, disposition = _event(db, task, "discard", fallback_for)
        primary = policy["roles"][role]["primary"]
        failure = result.get("provider_failure_v1") or {}
        if (job["status"] != "failed" or not start < end < discard
                or not old.get("disposition") or old["disposition"] != disposition
                or launch.get("route_v1") != dict(target=primary, binding=receipt["binding"])
                or result.get("status") != "failed" or result.get("problems") != []
                or not failure or result.get("agent_id") != job["id"] or launch.get("agent_id") != job["id"]
                or any(job[key] != value for key, value in failure["identities"].items())
                or old.get("observed") != failure["observed"] or old.get("problems") != []
                or usage.measure_child(job, source, old.get("metrics", {})).get("conflict")
                or usage.route_mismatch(job["model"], old.get("metrics", {}), provider=job["provider"], details=old)
                or db.execute("""SELECT 1 FROM events WHERE task_id=? AND kind='dispatch_pending'
                    AND json_extract(details,'$.role')=? AND json_extract(details,'$.item_id') IS ?
                    AND json_extract(details,'$.route_v1.fallback_for') IS NOT NULL""",
                              (task, role, info["item_id"])).fetchone()):
            raise ValueError("missing or spent provider failure evidence")
        if role in REVIEWS and db.execute("""SELECT 1 FROM agents WHERE task_id=? AND
                role IN ('implementer','fixer','docs') AND model=?""", (task, target["model"])).fetchone():
            raise ValueError("independent fallback cannot use author model")
        receipt.update(fallback_for=fallback_for, primary=primary, failure_event=end)
    info["route_v1"] = receipt
    info["launch_digest"] = layers_digest(details["launch"])


def validate_job(db, job, details, policy):
    """Never trust a mutable agents.launch to select or expand a task route."""
    _, event = _event(db, job["task_id"], "dispatch_pending", job["request_id"])
    route = event.get("route_v1")
    if not route:
        raise ValueError("missing immutable route")
    target = select(policy, job["role"], route.get("fallback_for"))
    if (event.get("agent_id") != job["id"] or route.get("binding") != binding(job, details)
            or event.get("launch_digest") != layers_digest(details["launch"])
            or event.get("review_packet_v1") != details.get("review_packet_v1")
            or route.get("target") != target or details["launch"]["target"] != target
            or details["launch"]["runtimeMode"] != "auto"
            or job["model"] != target["model"] or job["provider"] != target["providerInstanceId"]):
        raise ValueError("changed route evidence")
    return route


def exact(identities, target, observed):
    if (not all(identities.get(k) and REDACTED not in identities[k]
                for k in ("t3_task_id", "thread_id", "t3_run_id"))
            or t3.validate_observed(target, observed) is None):
        raise ValueError("expected distinct host child and exact execution evidence")


def failure(job, identities, details, host, tree, structured):
    if (not structured or host.get("failureKind") != "provider"
            or job["role"] in REVIEWS and (details.get("review_permission_v1")
                                           or details.get("cancel_requested_v1") or host.get("permissionWaits", []) != [])
            or host.get("status") != "failed" or host.get("latestTerminalStatus") != "failed"
            or host.get("clientRequestId") != job["request_id"] or host.get("changedFiles") != []
            or details["result"] != "failed" or details["problems"] or details["metrics"].get("conflict")
            or tree is not None and tree != details["before"]):
        return None
    try:
        exact(identities, details["launch"]["target"], details["observed"])
    except ValueError:
        return None
    return dict(identities=identities, observed=details["observed"], failureKind="provider",
                clientRequestId=job["request_id"], latestTerminalStatus="failed",
                workState=host["workState"], hasPendingChildRuns=False, changedFiles=[])
