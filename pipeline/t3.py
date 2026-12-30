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
                     "pendingApproval", "pendingQuestion", "failureKind", "runtimeMode", "interactionMode", *_PENDING}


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


def validate_access(host, details):
    """Compare native evidence with the original launch, including on takeover."""
    mode = details.get("launch", {}).get("interactionMode")
    if mode is not None and host.get("interactionMode", mode) != mode:
        raise ValueError("T3 host access mismatch")
    if (mode == "plan" or details.get("scope") == []) and host.get("changedFiles", []) != []:
        raise ValueError("read-only T3 host reported changes")


def validate_status(host: dict, status: str) -> None:
    """Only a positive, settled native receipt can close a reservation."""
    if not isinstance(host, dict):
        raise ValueError("missing T3 host receipt")
    if host.get("runtimeMode", "auto") != "auto" or host.get("interactionMode", "plan") not in ("default", "plan"):
        raise ValueError("invalid T3 host access")
    if "failureKind" in host and (host["failureKind"] != "provider" or host.get("status") != "failed"):
        raise ValueError("invalid T3 host failure evidence")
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
    if "runtimeModes" in entry:
        modes = entry["runtimeModes"]
        if (not isinstance(modes, list) or not all(isinstance(mode, str) for mode in modes)
                or modes.count("auto") != 1):
            raise ValueError(f"T3 auto runtime unavailable for {provider}")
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


def launch(role: str, request_id: str, capabilities: dict, *, full_access=False, auto=True, target=None) -> dict:
    """Build an automatic launch without overriding an explicit access restriction."""
    if not isinstance(role, str) or role not in _WRITERS | _REVIEWERS | _SUPPORT | {"parent", "planner"}:
        raise ValueError("unknown T3 role")
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:/@+-]{1,128}", request_id):
        raise ValueError("invalid clientRequestId")
    review = role in _REVIEWERS
    if auto is not True or full_access is not False:
        raise ValueError("invalid T3 access choice")
    parent = validate_parent(capabilities)
    if target is None:
        target = parent if role in _WRITERS | _INDEPENDENT | {"parent", "planner"} else _bind(_FLASH, capabilities)
    else:
        if role == "parent":
            raise ValueError("invalid pinned T3 access")
        for preset in (_ASTRA, _FLASH):
            provider, model, options = preset
            if target == dict(providerInstanceId=provider, model=model, options=options):
                target = _bind(preset, capabilities)
                break
        else:
            raise ValueError("unsupported pinned target")
    return {
        "clientRequestId": request_id, "mode": "async", "isolation": "shared",
        "role": "review" if review else "research" if role in _SUPPORT else "implementation",
        "interactionMode": "plan" if review or role in _SUPPORT else "default", "runtimeMode": "auto",
        "target": target,
    }


def projection(registry):
    """Only the OS account's local host can supply automatic observations.

    HOME, cwd, registry paths and explicit report databases are not authorities.
    Never create, chmod or follow links in the host's data directory.
    """
    import os
    from pathlib import Path
    import pwd
    import stat

    if not registry.projection_enabled():
        return None
    uid = os.getuid()
    try:
        home = Path(pwd.getpwuid(uid).pw_dir)
    except (KeyError, OSError):
        return None
    if not home.is_absolute():
        return None
    directory = home / ".t3" / "userdata"
    path = directory / "statev2.sqlite"
    try:
        for folder in (home, directory.parent, directory):
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o022:
                return None
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                info = Path(str(path) + suffix).lstat()
            except FileNotFoundError:
                if suffix:
                    continue
                return None
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_nlink != 1
                    or info.st_mode & 0o022):
                return None
        return path
    except OSError:
        return None
