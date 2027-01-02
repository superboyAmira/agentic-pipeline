"""Pure T3 launch contracts. The caller persists the request before dispatch."""
import re

from .privacy import REDACTED, redact


_ASTRA = ("codex", "gpt-6.3-astra", {"reasoningEffort": "high", "serviceTier": "default"})
_FLASH = ("opencode", "opencode/deepseek-v4.1-flash-free", {"variant": "high"})
_WRITERS = {"writer", "executor", "implementer", "fixer", "docs"}
_INDEPENDENT = {"independent-reviewer", "external-reviewer", "external-review", "independent-review"}
_REVIEWERS = _INDEPENDENT | {
    "reviewer", "review", "plan-reviewer", "plan-review", "testing", "implementation",
    "quality", "documentation", "simplification", "smells",
}
_SUPPORT = {"support", "cheap", "bootstrap", "research"}
_RESTRICTED_OPTION = re.compile(
    r"access|approval|permission|sandbox|runtime|interaction|isolation|bypass|unsafe|autoaccept|"
    r"workspace|allowlist|allowedtools|network|systemprompt|dangerous|yolo|apikey|privatekey|"
    r"^(?:mode|role|agent|driverkind|providerinstanceid|model|auto|tools|auth|env|write|readonly)$"
)
RUN_IDS = ("childRunId", "latestTerminalRunId", "runId")
_PENDING = ("hasPendingQuestion", "hasPendingApproval", "waitTimedOut", "timedOut")
SETTLEMENT_FIELDS = {"workState", "hasPendingChildRuns", "latestTerminalStatus",
                     "pendingApproval", "pendingQuestion", "failureKind", "runtimeMode", "interactionMode", *_PENDING}
TIMING_FIELDS = {"startedAt", "completedAt", "permissionWaits"}


def _one(entries, key, value):
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise ValueError(f"invalid T3 catalog for {value}")
    matches = [e for e in entries if e.get(key) == value]
    if len(matches) != 1:
        raise ValueError(f"missing or ambiguous T3 {key}: {value}")
    return matches[0]


def _options(raw):
    if isinstance(raw, list):
        options = {}
        for item in raw:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    or "value" not in item or item["id"] in options):
                raise ValueError("invalid or duplicate T3 option")
            options[item["id"]] = item["value"]
        raw = options
    if not isinstance(raw, dict) or any(type(v) not in (str, bool) for v in raw.values()):
        raise ValueError("invalid T3 options")
    return raw


def _route(target):
    """Validate a child target before storing it or binding it to a catalog."""
    if (not isinstance(target, dict) or set(target) != {"providerInstanceId", "model", "options"}
            or not isinstance(target["options"], dict) or redact(target) != target):
        raise ValueError("invalid pinned target")
    provider, model = target["providerInstanceId"], target["model"]
    options = _options(target["options"])
    for field in (provider, model):
        if (not isinstance(field, str) or not field or not field.isprintable()
                or any(c.isspace() for c in field) or REDACTED in field):
            raise ValueError("invalid T3 identifier")
    for name, value in options.items():
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", name)
                or _RESTRICTED_OPTION.search(re.sub(r"[_.-]", "", name.lower()))
                or isinstance(value, str) and (not value.strip() or not value.isprintable() or REDACTED in value)):
            raise ValueError("invalid T3 target option")
    return provider, model, options.copy()


def execution_aliases(target) -> tuple[str, ...]:
    """Return provider-native execution model aliases for an exact pinned target.

    T3's orchestrator_capabilities does not currently advertise execution aliases,
    so derive only exact, lossless provider-native forms without hardcoding model names:
    - Antigravity: `<model>-<thought_level>` for any model with a string `thought_level`.
    - OpenCode: gateway-unprefixed `<rest>` when pinned as `opencode/<rest>` or `openrouter/<rest>`.
    """
    provider = target.get("providerInstanceId")
    driver = target.get("driverKind", provider)
    model = target.get("model")
    if not isinstance(provider, str) or not isinstance(model, str) or not model or driver != provider:
        return ()
    options = _options(target.get("options"))
    aliases = []
    if provider == "antigravity":
        level = options.get("thought_level")
        if isinstance(level, str) and level and not model.endswith("-" + level):
            aliases.append(f"{model}-{level}")
    elif provider == "opencode":
        for prefix in ("opencode/", "openrouter/"):
            if model.startswith(prefix) and len(model) > len(prefix):
                aliases.append(model[len(prefix):])
                break
    return tuple(aliases)


def execution_alias(target):
    """Return the primary provider-native execution alias, or None."""
    aliases = execution_aliases(target)
    return aliases[0] if aliases else None


def _matches_executed(target: dict, executed: str) -> bool:
    model = target["model"]
    if executed == model or executed in execution_aliases(target):
        return True
    provider = target.get("providerInstanceId")
    driver = target.get("driverKind", provider)
    if (provider == "claudeAgent" and driver == "claudeAgent"
            and isinstance(executed, str)
            and re.fullmatch(re.escape(model) + r"-\d{8}", executed)):
        return True
    return False


def validate_observed(target: dict, observed: dict) -> str | None:
    """Validate the route and return only the execution model confirmed by T3."""
    if not isinstance(target, dict) or not isinstance(observed, dict):
        raise ValueError("missing T3 route")
    for key in ("providerInstanceId", "model"):
        if not target.get(key) or observed.get(key) != target[key]:
            raise ValueError(f"T3 route mismatch: {key}")
    executed = observed.get("executedModel")
    driver = target.get("driverKind", target["providerInstanceId"])
    if "driverKind" in observed and observed["driverKind"] != driver:
        raise ValueError("T3 driver mismatch")
    options = _options(observed.get("options")).copy()
    expected = _options(target.get("options"))
    # Codex can report host metadata in both inherited and observed options.
    if (target["providerInstanceId"] == "codex"
            and "cyberAccessProgram" not in expected
            and options.get("cyberAccessProgram") == "standard"):
        del options["cyberAccessProgram"]
    if options != expected:
        raise ValueError("T3 options mismatch")
    if executed is not None and not _matches_executed(target, executed):
        raise ValueError("T3 route mismatch: executedModel")
    return executed


def validate_inputs(before: dict, after: dict) -> None:
    """Require matching nonempty caller snapshots, including external review material."""
    if not isinstance(before, dict) or not before or before != after or not any(before.values()):
        raise ValueError("missing or changed review inputs")


def validate_access(host, details, *, check_changes=True):
    """Compare native evidence with the original launch, including on takeover."""
    mode = details.get("launch", {}).get("interactionMode")
    if mode is not None and host.get("interactionMode", mode) != mode:
        raise ValueError("T3 host access mismatch")
    if check_changes and (mode == "plan" or details.get("scope") == []) and host.get("changedFiles", []) != []:
        raise ValueError("read-only T3 host reported changes")


def clean_review(host, run):
    """Require explicit clean, exact-run evidence in addition to native settlement."""
    return (host.get("status") == "completed" and host.get("runtimeMode") == "auto"
            and host.get("interactionMode") == "plan" and host.get("permissionWaits") == []
            and host.get("changedFiles") == []
            and all(host[k] == run for k in RUN_IDS if host.get(k) is not None))


def terminal_result(host):
    """Translate native termination without treating an interruption as success."""
    status = host.get("status")
    result = "failed" if status == "interrupted" else status
    if result == "running":
        raise ValueError("unsettled T3 host work")
    validate_status(host, result)
    return result


def validate_status(host: dict, status: str) -> None:
    """Only a positive, settled native receipt can close a reservation."""
    if not isinstance(host, dict):
        raise ValueError("missing T3 host receipt")
    if host.get("runtimeMode", "auto") != "auto" or host.get("interactionMode", "plan") not in ("default", "plan"):
        raise ValueError("invalid T3 host access")
    if "failureKind" in host and (host["failureKind"] != "provider" or host.get("status") != "failed"):
        raise ValueError("invalid T3 host failure evidence")
    if status == "running":
        if "status" in host and host["status"] not in ("preparing", "queued", "starting", "running", "waiting"):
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
        if (not isinstance(values, list) or any(type(v) not in (str, bool) for v in values)
                or values.count(value) != 1):
            raise ValueError(f"unsupported T3 option {name}={value}")
    return {"providerInstanceId": provider, "model": model, "options": options.copy()}


def validate_parent(capabilities: dict, expected: dict | None = None) -> dict:
    """Validate the inherited T3 parent route (defaulting to Astra when unspecified)."""
    if not isinstance(capabilities, dict):
        raise ValueError("missing T3 capabilities")
    route = _ASTRA if expected is None else _route(expected)
    parent = _bind(route, capabilities)
    options = _options(capabilities.get("inheritedOptions")).copy()
    if parent["providerInstanceId"] == "codex" and parent["options"].get("serviceTier") == "default":
        options.setdefault("serviceTier", "default")
    validate_observed(parent, {"providerInstanceId": capabilities.get("inheritedProviderInstanceId"),
                               "model": capabilities.get("inheritedModel"), "options": options})
    return parent


def parent_checkout(parent, project, parent_id, current):
    """Bind the capabilities/session identity to a thread or its project's main root."""
    if (not isinstance(parent, dict) or not parent_id or parent.get("threadId") != parent_id
            or parent.get("branch") != current["branch"] or not current["branch"]
            or "worktreePath" not in parent):
        raise ValueError("invalid native parent thread")
    path = parent["worktreePath"]
    if path is None:
        if (not isinstance(project, dict) or not parent.get("projectId")
                or project.get("id") != parent["projectId"]
                or current["git_dir_id"] != current["common_dir_id"]):
            raise ValueError("missing native parent project root")
        path = project.get("workspaceRoot")
    if path != current["path"]:
        raise ValueError("native parent checkout mismatch")
    return dict(threadId=parent_id, branch=current["branch"], path=path)


def checkout(raw):
    """Project t3_thread_read without retaining messages, activity or titles."""
    if (not isinstance(raw, dict) or not isinstance(raw.get("thread"), dict)
            or not isinstance(raw.get("recentRuns"), list) or not raw["recentRuns"]
            or not isinstance(raw["recentRuns"][0], dict)):
        raise ValueError("missing typed T3 thread and latest run")
    thread, run = raw["thread"], raw["recentRuns"][0]
    keys = ("threadId", "parentThreadId", "relationshipToParent", "branch", "worktreePath",
            "latestRunId", "runtimeMode", "interactionMode")
    fields = ("runId", "status", "model", "providerInstanceId", "executedModel")
    return dict(thread={k: thread[k] for k in keys if k in thread},
                recentRuns=[{k: run[k] for k in fields if k in run}])


def launch(role: str, request_id: str, capabilities: dict, *, full_access=False, auto=True, target=None,
           isolation="shared", parent=None) -> dict:
    """Build an automatic launch without overriding an explicit access restriction."""
    if not isinstance(role, str) or role not in _WRITERS | _REVIEWERS | _SUPPORT | {"parent", "planner"}:
        raise ValueError("unknown T3 role")
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:/@+-]{1,128}", request_id):
        raise ValueError("invalid clientRequestId")
    review = role in _REVIEWERS
    if (auto is not True or full_access is not False
            or isolation != "shared" and (isolation != "worktree" or role != "implementer")):
        raise ValueError("invalid T3 access choice")
    parent_target = validate_parent(capabilities, expected=parent)
    if target is None:
        target = parent_target if role in _WRITERS | _INDEPENDENT | {"parent", "planner"} else _bind(_FLASH, capabilities)
    else:
        if role == "parent":
            raise ValueError("invalid pinned T3 access")
        target = _bind(_route(target), capabilities)
    return {
        "clientRequestId": request_id, "mode": "async", "isolation": isolation,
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
