"""Pure T3 launch contracts. The caller persists the request before dispatch."""
import re


_ASTRA = ("codex", "gpt-6.3-astra", {"reasoningEffort": "high", "serviceTier": "default"})
_FLASH = ("opencode", "opencode/deepseek-v4.1-flash-free", {"variant": "high"})
_WRITERS = {"writer", "executor", "implementer", "fixer", "docs"}
_INDEPENDENT = {"independent-reviewer", "external-reviewer", "external-review", "independent-review"}
_REVIEWERS = _INDEPENDENT | {
    "reviewer", "review", "plan-reviewer", "plan-review", "testing", "implementation",
    "quality", "documentation", "simplification", "smells",
}
_SUPPORT = {"support", "cheap", "bootstrap", "research"}
RUN_IDS = ("childRunId", "latestTerminalRunId", "runId")
_PENDING = ("hasPendingQuestion", "hasPendingApproval", "waitTimedOut", "timedOut")
SETTLEMENT_FIELDS = {"workState", "hasPendingChildRuns", "latestTerminalStatus",
                     "pendingApproval", "pendingQuestion", *_PENDING}


def _one(entries, key, value):
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise ValueError(f"invalid T3 catalog for {value}")
    matches = [e for e in entries if e.get(key) == value]
    if len(matches) != 1:
        raise ValueError(f"missing or ambiguous T3 {key}: {value}")
    return matches[0]


def _options(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, list):
        options = {}
        for item in raw:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    or "value" not in item or item["id"] in options):
                raise ValueError("invalid or duplicate T3 option")
            options[item["id"]] = item["value"]
        return options
    raise ValueError("missing T3 options")


def validate_observed(target: dict, observed: dict) -> str | None:
    """Validate the route and return only the execution model confirmed by T3."""
    if not isinstance(target, dict) or not isinstance(observed, dict):
        raise ValueError("missing T3 route")
    for key in ("providerInstanceId", "model"):
        if not target.get(key) or observed.get(key) != target[key]:
            raise ValueError(f"T3 route mismatch: {key}")
    executed = observed.get("executedModel")
    if executed is not None and executed != target["model"]:
        raise ValueError("T3 route mismatch: executedModel")
    driver = target.get("driverKind", target["providerInstanceId"])
    if "driverKind" in observed and observed["driverKind"] != driver:
        raise ValueError("T3 driver mismatch")
    options = _options(observed.get("options")).copy()
    expected = _options(target.get("options"))
    # Astra can report host metadata in both inherited and observed options.
    if ((target["providerInstanceId"], target["model"]) == _ASTRA[:2]
            and "cyberAccessProgram" not in expected
            and options.get("cyberAccessProgram") == "standard"):
        del options["cyberAccessProgram"]
    if options != expected:
        raise ValueError("T3 options mismatch")
    return executed


def validate_inputs(before: dict, after: dict) -> None:
    """Require matching nonempty caller snapshots, including external review material."""
    if not isinstance(before, dict) or not before or before != after or not any(before.values()):
        raise ValueError("missing or changed review inputs")


def validate_status(host: dict, status: str) -> None:
    """Only a positive, settled native receipt can close a reservation."""
    if not isinstance(host, dict):
        raise ValueError("missing T3 host receipt")
    if status == "running":
        if "status" in host and host["status"] not in ("queued", "starting", "running", "waiting"):
            raise ValueError("contradictory T3 host status")
        return
    # A completed turn can deliver partial work. An interruption is a failure.
    allowed = {"completed": ("completed",), "partial": ("completed",),
               "failed": ("failed", "interrupted"), "cancelled": ("cancelled",)}
    if not isinstance(status, str) or status not in allowed:
        raise ValueError("unknown or ambiguous host status")
    actual = host.get("status")
    if (actual not in allowed[status] or host.get("latestTerminalStatus") not in (None, actual)):
        raise ValueError("contradictory T3 host status")
    if (host.get("workState") != "result_available" or host.get("hasPendingChildRuns") is not False
            or any(host.get(key, False) is not False for key in _PENDING)
            or host.get("pendingApproval") is not None or host.get("pendingQuestion") is not None):
        raise ValueError("unsettled T3 host work")


def _bind(route, capabilities):
    provider, model, options = route
    entry = _one(capabilities.get("providers"), "providerInstanceId", provider)
    if (entry.get("driverKind") != provider or entry.get("canRunChildTask") is not True
            or entry.get("canRunCrossProviderChildTask") is not True):
        raise ValueError(f"T3 delegation unavailable for {provider}")
    selected = _one(entry.get("models"), "id", model)
    for name, value in options.items():
        values = _one(selected.get("options"), "id", name).get("values")
        if not isinstance(values, list) or values.count(value) != 1:
            raise ValueError(f"unsupported T3 option {name}={value}")
    return {"providerInstanceId": provider, "model": model, "options": options.copy()}


def validate_parent(capabilities: dict) -> dict:
    """Require an Astra parent. T3 can omit the implicit default service tier."""
    if not isinstance(capabilities, dict):
        raise ValueError("missing T3 capabilities")
    parent = _bind(_ASTRA, capabilities)
    options = _options(capabilities.get("inheritedOptions")).copy()
    options.setdefault("serviceTier", "default")
    validate_observed(parent, {"providerInstanceId": capabilities.get("inheritedProviderInstanceId"),
                               "model": capabilities.get("inheritedModel"), "options": options})
    return parent


def launch(role: str, request_id: str, capabilities: dict, *, full_access=False, auto=False) -> dict:
    """Build delegate_task fields. Access choices are per call and never inherited."""
    if not isinstance(role, str) or role not in _WRITERS | _REVIEWERS | _SUPPORT | {"parent", "planner"}:
        raise ValueError("unknown T3 role")
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:/@+-]{1,128}", request_id):
        raise ValueError("invalid clientRequestId")
    review = role in _REVIEWERS
    if type(auto) is not bool or type(full_access) is not bool or (full_access and (review or auto)):
        raise ValueError("invalid T3 access choice")
    parent = validate_parent(capabilities)
    target = parent if role in _WRITERS | _INDEPENDENT | {"parent", "planner"} else _bind(_FLASH, capabilities)
    runtime = "approval-required" if review else "auto-accept-edits"
    if auto:
        runtime = "auto"
    elif full_access:
        runtime = "full-access"
    return {
        "clientRequestId": request_id, "mode": "async", "isolation": "shared",
        "role": "review" if review else "research" if role in _SUPPORT else "implementation",
        "interactionMode": "plan" if review else "default", "runtimeMode": runtime,
        "target": target,
    }
