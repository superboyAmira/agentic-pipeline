"""Private global routing config and OpenCode-backed custom API endpoints.

`~/.config/agentic-pipeline/routing.json` holds one route profile per pipeline
profile. New tasks freeze the resolved targets, so later edits only affect
future tasks. Keys are never stored: endpoints reference an environment
variable that OpenCode expands at runtime.
"""
from datetime import datetime, timezone
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from urllib import parse, request

import model_catalog as kb
from pipeline import receipts, routing
from pipeline.settings import layers_digest

CONFIG = Path.home() / ".config" / "agentic-pipeline" / "routing.json"
OPENCODE = Path.home() / ".config" / "opencode" / "opencode.json"
KINDS = {"openai": "@ai-sdk/openai-compatible", "anthropic": "@ai-sdk/anthropic"}
GROUPS = {
    "writers": ("implementer", "fixer"), "readers": ("bootstrap", "research"),
    "reviews": ("plan-review", "testing", "implementation", "quality", "documentation", "simplification", "smells"),
    "critical": ("plan-review", "testing", "implementation", "quality"),
    "fast": ("documentation", "simplification", "smells"),
}
RESERVED = {"openrouter", "opencode", "openai", "anthropic", "google", "deepseek", "mistral", "amazon-bedrock",
            "github-copilot", "groq", "xai", "vertex", "azure", "ollama", "lmstudio"}
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}")
_ENV = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")


def _empty():
    return dict(version=1, profiles={}, endpoints={})


def load(path=CONFIG):
    path = Path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return _empty()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
            or info.st_size > 256 * 1024):
        raise ValueError(f"expected a private routing config (chmod 600): {path}")
    data = receipts.parse(path.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or data.get("version") != 1 or data.keys() - {"version", "profiles", "endpoints"}
            or not isinstance(data.get("profiles", {}), dict) or not isinstance(data.get("endpoints", {}), dict)):
        raise ValueError(f"invalid routing config: {path}")
    return dict(_empty(), **data)


def _write(path, data, mode=0o600):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"refusing to replace a link: {path}")
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
        os.chmod(name, mode)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def save(data, path=CONFIG):
    _write(path, data)


def _profile(section):
    return {k: section[k] for k in ("presets", "roles") if k in section}


def source(profile, section):
    return f"global:{profile}:{layers_digest(_profile(section))[:12]}"


def global_routes(profile, path=None):
    """Routes for `new` without explicit flags, or None for built-in defaults."""
    section = load(path or CONFIG)["profiles"].get(profile)
    if not section:
        return None
    try:
        routing.resolve_profile(_profile(section))
    except ValueError as exc:
        raise ValueError(f"invalid global routing for profile {profile}: run model-router show") from exc
    return dict(_profile(section), approved=True, source=source(profile, section))


def store(data, profile, routes, meta, compaction=None):
    clean = dict(presets=routes.get("presets", {}), roles=routes["roles"])
    if not clean["presets"]:
        del clean["presets"]
    routing.resolve_profile(clean)
    entry = dict(clean, meta=dict(meta, basis=kb.BASIS,
                                  updatedAt=datetime.now(timezone.utc).isoformat(timespec="seconds")))
    if compaction is not None:
        entry["compaction"] = compaction
    data["profiles"][profile] = entry
    return entry


def roles_for(name):
    if name in GROUPS:
        return GROUPS[name]
    if name == "all":
        return tuple(sorted(routing.WRITERS | routing.READERS | routing.REVIEWS))
    if name in routing.WRITERS | routing.READERS | routing.REVIEWS:
        return (name,)
    raise ValueError(f"unknown role or group {name}")


def set_roles(data, profile, role, primary, fallback=None):
    """Point roles at a target or preset. `default` restores the built-in route."""
    section = data["profiles"].get(profile) or dict(roles={})
    presets, roles = dict(section.get("presets", {})), dict(section.get("roles", {}))

    def preset(spec):
        if isinstance(spec, str):
            if spec not in presets and spec not in routing.PRESETS:
                raise ValueError(f"unknown preset {spec}")
            return spec
        from route_advisor import _preset_name
        return _preset_name(spec, presets)

    for name in roles_for(role):
        if primary == "default":
            roles.pop(name, None)
            continue
        roles[name] = dict(primary=preset(primary))
        if fallback is not None:
            roles[name]["fallback"] = preset(fallback)
    used = {value for spec in roles.values() for value in spec.values()}
    presets = {k: v for k, v in presets.items() if k in used}
    if not roles:
        data["profiles"].pop(profile, None)
        return None
    comp = section.get("compaction")
    if isinstance(comp, dict):
        from route_advisor import compaction_for
        comp = dict(comp, roles=dict(comp.get("roles", {})))
        _, resolved = routing.resolve_profile(dict(presets=presets, roles=roles))
        for name in roles_for(role):
            if name in roles:
                comp["roles"][name] = compaction_for(resolved[name]["primary"]["model"],
                                                     kb.ROLE_ARCHETYPE[name],
                                                     goal=section.get("meta", {}).get("goal", "balanced"))
            else:
                comp["roles"].pop(name, None)
    return store(data, profile, dict(presets=presets, roles=roles),
                 dict(section.get("meta", {}), edited=True), compaction=comp)


def effective_compaction(data, profile):
    """Return effective parent + per-role compaction (saved overrides + research defaults)."""
    from route_advisor import compaction_for, parent_compaction
    section = data["profiles"].get(profile) or {}
    goal = (section.get("meta") or {}).get("goal", "balanced")
    routes = _profile(section) if section.get("roles") else None
    _, resolved = routing.resolve_profile(routes) if routes else routing._resolve({}, {})
    saved = section.get("compaction") if isinstance(section.get("compaction"), dict) else {}
    saved_roles = saved.get("roles") if isinstance(saved.get("roles"), dict) else {}
    parent = dict(parent_compaction(goal), **(saved.get("parent") if isinstance(saved.get("parent"), dict) else {}))
    roles = {}
    for role, spec in resolved.items():
        base = compaction_for(spec["primary"]["model"], kb.ROLE_ARCHETYPE[role], goal=goal)
        override = saved_roles.get(role)
        roles[role] = dict(base, **override) if isinstance(override, dict) else base
    return dict(parent=parent, roles=roles)


def set_compaction(data, profile, role_or_group, target_tokens, hard_tokens):
    if (type(target_tokens) is not int or type(hard_tokens) is not int
            or target_tokens < 10_000 or hard_tokens <= target_tokens or hard_tokens > 4_000_000):
        raise ValueError("expected 10000 <= --target < --hard <= 4000000")
    section = data["profiles"].get(profile)
    if not section:
        raise ValueError(f"no global routing for profile {profile}; run `model-router recommend --apply` first")
    comp = effective_compaction(data, profile)
    warnings = []
    targets = ["parent"] if role_or_group == "parent" else list(roles_for(role_or_group))
    for name in targets:
        entry = comp["parent"] if name == "parent" else comp["roles"][name]
        cliff = entry.get("priceCliff")
        if cliff and hard_tokens >= cliff:
            warnings.append(f"{name}: hard ({hard_tokens}) is at or above price cliff ({cliff})")
        updated = dict(entry, target=target_tokens, hard=hard_tokens, custom=True)
        if name == "parent":
            comp["parent"] = updated
        else:
            comp["roles"][name] = updated
    section["compaction"] = comp
    section.setdefault("meta", {})["edited"] = True
    return dict(profile=profile, updated=targets, target=target_tokens, hard=hard_tokens,
                warnings=warnings)


def host_compaction_status(t3_settings, opencode=OPENCODE):
    """Read-only status of host compaction levers in T3 Code and OpenCode."""
    t3_idle = None
    try:
        raw = receipts.parse(Path(t3_settings).read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            t3_idle = raw.get("idleCompaction")
    except (OSError, ValueError):
        pass
    oc_comp = None
    try:
        if Path(opencode).exists():
            raw = receipts.parse(Path(opencode).read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                oc_comp = raw.get("compaction")
    except (OSError, ValueError):
        pass
    return dict(
        t3Code=dict(
            idleCompaction=t3_idle,
            perModelAutoCompactSupported=False,
            note="T3 Code exposes global idleCompaction only; per-model token thresholds are enforced by `agentic-pipeline next`",
        ),
        opencode=dict(config=str(opencode), compaction=oc_comp),
    )


def apply_opencode_compaction(*, auto=True, prune=True, reserved=None, opencode=OPENCODE, dry_run=False):
    if reserved is not None and (type(reserved) is not int or not 4_000 <= reserved <= 200_000):
        raise ValueError("--reserved must be between 4000 and 200000 tokens")
    config = _opencode(opencode)
    block = dict(auto=bool(auto), prune=bool(prune))
    if reserved is not None:
        block["reserved"] = reserved
    config["compaction"] = block
    if not dry_run:
        _write(opencode, config, mode=0o600)
    return dict(opencode=str(opencode), compaction=block, dryRun=dry_run)


# Custom endpoints ------------------------------------------------------------

def _url(raw):
    url = parse.urlsplit(raw)
    host = url.hostname or ""
    try:
        local = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = False
    if (url.scheme not in ("https", "http") or url.scheme == "http" and not local or not host
            or url.username or url.password or url.query or url.fragment):
        raise ValueError("expected an https base URL without credentials (http only on loopback)")
    return raw.rstrip("/")


def _opencode(path):
    path = Path(path)
    if not path.exists():
        return {"$schema": "https://opencode.ai/config.json"}
    try:
        data = receipts.parse(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{path} is not plain JSON (comments?): edit it manually") from exc
    if not isinstance(data, dict) or not isinstance(data.get("provider", {}), dict):
        raise ValueError(f"unexpected OpenCode config: {path}")
    return data


def add_endpoint(data, name, base_url, models, *, key_env=None, kind="openai", like=None, tier=None,
                 family=None, opencode=OPENCODE, dry_run=False):
    if not _NAME.fullmatch(name or "") or name in RESERVED:
        raise ValueError("endpoint name must be lowercase [a-z0-9-] and not a built-in OpenCode provider")
    if kind not in KINDS or not models or any(not _MODEL.fullmatch(m) for m in models):
        raise ValueError("expected --kind openai|anthropic and plain model IDs")
    if key_env is not None and not _ENV.fullmatch(key_env):
        raise ValueError("--key-env expects an environment variable name, never the key itself")
    if like is not None:
        like = kb.lookup(like) or like
    if like is not None and like not in kb.MODELS or tier is not None and tier not in kb.TIERS or like and tier:
        raise ValueError(f"choose --like from {sorted(kb.MODELS)} or --tier from {sorted(kb.TIERS)}")
    if family is not None and not _NAME.fullmatch(family):
        raise ValueError("invalid --family")
    url = _url(base_url)
    config = _opencode(opencode)
    providers = config.setdefault("provider", {})
    if name in providers and name not in data["endpoints"]:
        raise ValueError(f"OpenCode provider {name} exists and is not managed by agentic-pipeline")
    options = {"baseURL": url}
    if key_env:
        options["apiKey"] = "{env:%s}" % key_env
    providers[name] = {"npm": KINDS[kind], "name": name, "options": options,
                       "models": {model: {"name": model} for model in models}}
    hint = {k: v for k, v in dict(like=like, tier=tier, family=family).items() if v}
    record = dict(baseURL=url, kind=kind, keyEnv=key_env, opencode=str(opencode),
                  models={model: hint for model in models})
    result = dict(endpoint=name, record=record, t3Models=[f"opencode:{name}/{m}" for m in models],
                  keyPresent=bool(key_env and os.environ.get(key_env)), dryRun=dry_run,
                  next=["Restart OpenCode in T3 (Settings > Providers) so the models appear in its catalog",
                        *([f"Export {key_env} where T3 starts (for example ~/.zshenv), then restart T3"]
                          if key_env else []),
                        "model-router recommend --from-t3"])
    if not hint:
        result["next"].insert(0, "Without --like or --tier the recommender skips these models; "
                                 "route them with model-router set")
    if not dry_run:
        _write(opencode, config, mode=0o600)
        data["endpoints"][name] = record
    return result


def remove_endpoint(data, name):
    record = data["endpoints"].pop(name, None)
    if record is None:
        raise ValueError(f"unknown endpoint {name}")
    path = Path(record["opencode"])
    config = _opencode(path)
    if config.get("provider", {}).pop(name, None) is not None:
        _write(path, config, mode=0o600)
    prefix = f"opencode:{name}/"
    stale = [p for p, section in data["profiles"].items()
             if any(spec.get("providerInstanceId") == "opencode" and spec.get("model", "").startswith(name + "/")
                    for spec in section.get("presets", {}).values())]
    return dict(removed=name, profilesStillRouting=stale, hint=f"reroute roles using {prefix}* with model-router set")


def check_endpoint(record, timeout=10):
    """List the endpoint's models with the key from the environment. Never prints the key."""
    headers = {"Accept": "application/json"}
    key = os.environ.get(record["keyEnv"]) if record.get("keyEnv") else None
    if record.get("keyEnv") and not key:
        raise ValueError(f"{record['keyEnv']} is not set in this shell")
    if key:
        headers.update({"Authorization": f"Bearer {key}"} if record["kind"] == "openai"
                       else {"x-api-key": key, "anthropic-version": "2023-06-01"})
    call = request.Request(record["baseURL"] + "/models", headers=headers)
    try:
        with request.urlopen(call, timeout=timeout) as response:  # noqa: S310 - validated scheme
            body = json.loads(response.read(2 * 1024 * 1024))
    except (OSError, ValueError) as exc:
        raise ValueError(f"endpoint check failed: {type(exc).__name__}") from exc
    listed = {m.get("id") for m in body.get("data", []) if isinstance(m, dict)} if isinstance(body, dict) else set()
    configured = sorted(record["models"])
    return dict(reachable=True, listed=len(listed), configured=configured,
                missing=[m for m in configured if listed and m not in listed])
