"""Closed T3 presets, immutable task consent and single-use failure evidence."""
import json
import re

from . import t3, usage
from .privacy import REDACTED, redact
from .settings import layers_digest


PRESETS = {"astra": t3._ASTRA, "flash": t3._FLASH}
WRITERS = {"implementer", "fixer", "docs"}
READERS = {"bootstrap", "research"}
REVIEWS = {"plan-review", "external-review", "testing", "implementation", "quality",
           "documentation", "simplification", "smells"}


def _target(name):
    if not isinstance(name, str) or name not in PRESETS:
        raise ValueError("unsupported T3 preset")
    provider, model, options = PRESETS[name]
    return dict(providerInstanceId=provider, model=model, options=options.copy())


def freeze(mode, routes=None, benchmark=False):
    fixed = mode == "eval" or benchmark
    if type(benchmark) is not bool or fixed and routes is not None:
        raise ValueError("fixed benchmark routes cannot be changed")
    approved = {}
    source = None
    if routes is not None:
        if (not isinstance(routes, dict) or set(routes) != {"approved", "source", "roles"}
                or routes["approved"] is not True or not isinstance(routes["source"], str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", routes["source"])
                or redact(routes) != routes or not isinstance(routes["roles"], dict)
                or not routes["roles"] or routes["roles"].keys() - WRITERS - READERS - REVIEWS):
            raise ValueError("expected explicit task route approval and source reference")
        approved, source = routes["roles"], routes["source"]
    roles = {}
    for role in sorted(WRITERS | READERS | REVIEWS):
        default = "astra" if role in WRITERS or role == "external-review" else "flash"
        spec = approved.get(role, {"primary": default})
        if not isinstance(spec, dict) or set(spec) not in ({"primary"}, {"primary", "fallback"}):
            raise ValueError("invalid role route")
        entry = dict(primary=_target(spec["primary"]), runtimeMode="auto",
                     access="scoped-write" if role in WRITERS else "read-only")
        if "fallback" in spec:
            entry["fallback"] = _target(spec["fallback"])
            if spec["fallback"] == spec["primary"]:
                raise ValueError("fallback must be distinct")
        roles[role] = entry
    authors = {roles[role][key]["model"] for role in WRITERS for key in ("primary", "fallback")
               if key in roles[role]} | {t3._ASTRA[1]}
    for role in REVIEWS:
        if roles[role].get("fallback", {}).get("model") in authors:
            raise ValueError("independent fallback cannot use author model")
    return dict(mode=mode, fixed=fixed, parent=_target("astra"), roles=roles,
                approval=dict(source=source, roles=sorted(approved)) if approved else None)


def diagnostics(capabilities):
    """Return only allowlisted fields. A catalog is never an authorization."""
    def check(fn, *args):
        try:
            fn(*args)
            return dict(available=True)
        except ValueError as exc:
            return dict(available=False, reason=str(exc))

    if not isinstance(capabilities, dict):
        raise ValueError("expected T3 catalog")
    return dict(parent=check(t3.validate_parent, capabilities),
                providers={k: dict(target=_target(k), **check(t3._bind, v, capabilities))
                           for k, v in PRESETS.items()}, defaults=freeze("full")["roles"])


def select(policy, role, fallback_for):
    key = "primary" if fallback_for is None else "fallback"
    spec = policy["roles"][role]
    if key not in spec or key == "fallback" and (not fallback_for or policy["fixed"]):
        raise ValueError("fallback not authorized")
    return spec[key]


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
                or usage.route_mismatch(job["model"], old.get("metrics", {}))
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
