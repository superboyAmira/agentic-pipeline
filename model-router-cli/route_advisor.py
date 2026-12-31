"""Scan T3 providers and recommend a role map from the research catalog.

The recommender only proposes. T3 still binds every target at launch and the
pipeline still enforces reviewer independence and single-use fallbacks.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess

import model_catalog as kb
from pipeline import receipts, routing, t3
from pipeline.privacy import unique_fields

EFFORT_OPTIONS = ("reasoningEffort", "effort", "thought_level", "variant")
DRIVER_EFFORT = {"codex": "reasoningEffort", "claudeAgent": "effort", "antigravity": "thought_level",
                 "opencode": "variant"}
SUBSCRIPTION = {"codex", "claudeAgent", "antigravity", "githubCopilot", "cursor"}
GOALS = {"quality": 0.0, "balanced": 6.0, "budget": 14.0}
COMPACT_GOAL = {"quality": 0.80, "balanced": 1.00, "budget": 0.85}
COMPACT_ROLE = {"writer": 1.00, "research": 1.15, "bootstrap": 0.75, "docs": 0.75}
FLOORS = dict(writer=60, docs=45, bootstrap=45, research=70, critical=50, fast=45, external=70)
ROLES = sorted(routing.WRITERS | routing.READERS | routing.REVIEWS)
ORDER = ("implementer", "fixer", "docs", "bootstrap", "research", "plan-review", "testing",
         "implementation", "quality", "documentation", "simplification", "smells", "external-review")
T3_SETTINGS = Path.home() / ".t3" / "userdata" / "settings.json"


# Catalog sources -----------------------------------------------------------

def _unwrap(raw):
    if isinstance(raw, dict) and isinstance(raw.get("structuredContent"), dict):
        raw = raw["structuredContent"]
    if not isinstance(raw, dict) or not isinstance(raw.get("providers"), list):
        raise ValueError("expected T3 orchestrator_capabilities JSON")
    return raw


def merge(catalogs):
    """Union a base catalog with search results; the first record of a model wins."""
    base, providers = None, {}
    for raw in catalogs:
        for raw in raw if isinstance(raw, list) else [raw]:
            raw = _unwrap(raw)
            base = base or raw
            for entry in raw["providers"]:
                if not isinstance(entry, dict) or not isinstance(entry.get("providerInstanceId"), str):
                    raise ValueError("invalid T3 provider entry")
                record = providers.setdefault(entry["providerInstanceId"], dict(
                    {k: v for k, v in entry.items() if k not in ("models", "omittedModels")}, models=[]))
                known = {model["id"] for model in record["models"]}
                for model in entry.get("models") or []:
                    if isinstance(model, dict) and isinstance(model.get("id"), str) and model["id"] not in known:
                        record["models"].append(model)
                        known.add(model["id"])
    if base is None:
        raise ValueError("expected T3 orchestrator_capabilities JSON")
    return dict({k: v for k, v in base.items() if k != "providers"}, providers=list(providers.values()))


def from_t3(extra_terms=()):
    """Query the documented T3 terminal bridge: one base call plus model searches."""
    node = os.environ.get("T3_ACP_MCP_NODE")
    if not node:
        raise ValueError("T3 bridge unavailable: run inside a T3 agent session or pass --capabilities")
    command = [node, *filter(None, [os.environ.get("T3_ACP_MCP_ENTRYPOINT")]),
               "acp-mcp-call", "orchestrator_capabilities"]
    env = dict(os.environ, ELECTRON_RUN_AS_NODE="1")

    def call(term):
        done = subprocess.run([*command, json.dumps({"search": term} if term else {})], env=env,
                              capture_output=True, text=True, timeout=60, check=False)
        result = receipts.parse(done.stdout) if done.returncode == 0 and done.stdout.strip() else None
        if not isinstance(result, dict) or result.get("isError"):
            raise ValueError("T3 orchestrator_capabilities call failed")
        return result

    terms = [None, "tee", *sorted({entry["search"] for entry in kb.MODELS.values()} | set(extra_terms))]
    with ThreadPoolExecutor(6) as pool:
        return merge(list(pool.map(call, terms)))


def _opencode_models():
    binary = shutil.which("opencode")
    if not binary:
        return []
    try:
        done = subprocess.run([binary, "models"], capture_output=True, text=True, timeout=15, check=False)
    except OSError:
        return []
    if done.returncode != 0:
        return []
    return [line.strip() for line in done.stdout.splitlines() if line.strip() and "/" in line]


def _manifest_models(path):
    try:
        data = json.loads(Path(path).with_name("model-manifest.json").read_text(encoding="utf-8"),
                          object_pairs_hook=unique_fields)
    except (OSError, ValueError):
        return {}
    providers = (data.get("manifest") or {}).get("providers") if isinstance(data, dict) else None
    if not isinstance(providers, dict):
        return {}
    return {
        driver: [m["slug"] for m in info.get("models") or [] if isinstance(m, dict) and isinstance(m.get("slug"), str)]
        for driver, info in providers.items() if isinstance(info, dict)
    }


def from_settings(path=T3_SETTINGS, *, include_opencode=False):
    """Local T3 scan: enabled instances, favorites, model-manifest.json and optional `opencode models`."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    except (OSError, ValueError) as exc:
        raise ValueError("cannot read T3 settings, pass --capabilities") from exc
    instances = data.get("providerInstances") if isinstance(data, dict) else None
    if not isinstance(instances, dict):
        raise ValueError("T3 settings have no provider instances")
    favorites = [f for f in data.get("favorites") or [] if isinstance(f, dict)]
    manifest = _manifest_models(path)
    opencode_live = []
    providers = []
    for name, instance in instances.items():
        if not isinstance(instance, dict):
            continue
        enabled = instance.get("enabled", True) is True
        driver = instance.get("driver", name)
        config = instance.get("config") if isinstance(instance.get("config"), dict) else {}
        ids = ([f.get("model") for f in favorites if f.get("provider") == name]
               + list(config.get("customModels") or [])
               + manifest.get(driver, []))
        if include_opencode and enabled and driver == "opencode" and name == "opencode":
            opencode_live = _opencode_models()
            ids.extend(opencode_live)
        providers.append(dict(
            providerInstanceId=name, driverKind=driver,
            displayName=instance.get("displayName", name), canRunChildTask=enabled,
            canRunCrossProviderChildTask=enabled, constraints=[] if enabled else ["Provider instance is disabled."],
            models=[dict(id=model) for model in dict.fromkeys(ids) if isinstance(model, str)]))
    sources = ["settings.json", *(["model-manifest.json"] if manifest else []),
               *(["opencode models"] if opencode_live else [])]
    return dict(providers=providers, unverified=True, localSources=sources)


def load_catalog(capabilities=(), use_t3=False, settings=T3_SETTINGS, endpoints=None):
    if capabilities:
        return merge(capabilities), "catalog"
    if use_t3 and os.environ.get("T3_ACP_MCP_NODE"):
        return from_t3(endpoints or ()), "t3"
    include_opencode = use_t3 or Path(settings) == T3_SETTINGS
    catalog = from_settings(settings, include_opencode=include_opencode)
    origin = "t3-local" if len(catalog.get("localSources") or []) > 1 else "settings"
    return catalog, origin


# Inventory -----------------------------------------------------------------

def _delegation(entry):
    if entry.get("driverKind") != entry.get("providerInstanceId"):
        return "driver kind differs from instance ID"
    if entry.get("canRunChildTask") is not True or entry.get("canRunCrossProviderChildTask") is not True:
        return "; ".join(entry.get("constraints") or []) or "child tasks unavailable"
    if "runtimeModes" in entry and "auto" not in (entry.get("runtimeModes") or []):
        return "auto runtime unavailable"
    return None


def _custom(provider, model_id, endpoints):
    """Endpoint models appear in T3 as opencode `<endpoint>/<model>`."""
    if provider != "opencode" or "/" not in model_id:
        return None
    name, model = model_id.split("/", 1)
    hint = (endpoints.get(name) or {}).get("models", {}).get(model)
    if hint is None:
        return None
    if hint.get("like"):
        base = kb.MODELS[hint["like"]]
        return dict(base, label=f"{model_id} (like {base['label']})", family=hint.get("family") or base["family"],
                    custom=name)
    if hint.get("tier") in kb.TIERS:
        return dict(label=f"{model_id} ({hint['tier']} endpoint)", family=hint.get("family") or name,
                    cost=hint.get("cost"), scores=kb.TIERS[hint["tier"]], effort=dict(default=hint.get("effort")),
                    risks="custom endpoint: scores are a declared tier, not research", privacy="", custom=name)
    return None


def inventory(catalog, endpoints=None):
    endpoints = endpoints or {}
    providers, candidates, warnings = [], [], []
    verified = not catalog.get("unverified")
    seen = set()
    for entry in catalog["providers"]:
        provider = entry["providerInstanceId"]
        problem = _delegation(entry)
        models = []
        for record in entry.get("models") or []:
            model_id = record["id"]
            key = kb.lookup(model_id)
            facts = _custom(provider, model_id, endpoints) or (kb.MODELS[key] if key else None)
            route = kb.privacy(provider, model_id)
            item = dict(id=model_id, known=key or (facts or {}).get("custom"),
                        family=(facts or {}).get("family"), privacy=route)
            if kb.router(model_id):
                item["note"] = "alias router: executedModel is unpredictable"
            models.append(item)
            if facts and not problem and not kb.router(model_id):
                seen.add((provider, model_id))
                candidates.append(dict(provider=provider, model=model_id, record=record, facts=facts,
                                       privacy=route, key=key))
        providers.append(dict(id=provider, name=entry.get("displayName", provider), usable=problem is None,
                              reason=problem, omittedModels=entry.get("omittedModels", 0), models=models))
    for name, endpoint in endpoints.items():
        for model in endpoint.get("models", {}):
            if ("opencode", f"{name}/{model}") not in seen:
                warnings.append(f"endpoint model opencode:{name}/{model} is not in the T3 catalog yet: "
                                "restart OpenCode in T3 and rescan")
    astra = next((c for c in candidates if c["provider"] == "codex" and c["key"] == "gpt-6.3-astra"), None)
    parent = dict(required="codex:gpt-6.3-astra@high", available=astra is not None,
                  session=catalog.get("inheritedModel"))
    if not astra:
        warnings.append("parent requires Codex gpt-6.3-astra: enable Codex in T3")
    if not verified:
        sources = " + ".join(catalog.get("localSources") or ["settings.json"])
        if len(catalog.get("localSources") or []) > 1:
            warnings.append(f"local T3 scan ({sources}): model options are verified by T3 at dispatch; "
                            "pass --capabilities or run inside a T3 agent session to verify options upfront")
        else:
            warnings.append("offline estimate from T3 settings: favorites only, options unverified. "
                            "Pass --capabilities or run inside a T3 agent session for the full catalog")
    return dict(verified=verified, parent=parent, providers=providers, candidates=candidates, warnings=warnings)


# Recommendation ------------------------------------------------------------

def _clamp(desired, values):
    ranked = [v for v in values if v in kb.EFFORTS and v != "none"]
    if not desired or not ranked:
        return None
    if desired in ranked:
        return desired
    index = kb.EFFORTS.index(desired)
    lower = [v for v in ranked if kb.EFFORTS.index(v) < index]
    if lower:
        return max(lower, key=kb.EFFORTS.index)
    return min(ranked, key=kb.EFFORTS.index)


def options(candidate, archetype, verified):
    desired = kb.effort(candidate["facts"], archetype)
    raw = candidate["record"].get("options")
    if not verified and raw is None:
        driver = candidate["provider"]
        result = {DRIVER_EFFORT[driver]: desired} if desired and driver in DRIVER_EFFORT else {}
        if driver == "codex":
            result["serviceTier"] = "default"
        return result
    by_id = {o["id"]: o for o in raw or [] if isinstance(o, dict) and isinstance(o.get("id"), str)}
    result = {}
    for name in EFFORT_OPTIONS:
        if name in by_id:
            value = _clamp(desired, by_id[name].get("values") or [])
            if value:
                result[name] = value
            break
    if "default" in (by_id.get("serviceTier") or {}).get("values", []):
        result["serviceTier"] = "default"
    return result


def target(candidate, archetype, verified):
    return dict(providerInstanceId=candidate["provider"], model=candidate["model"],
                options=options(candidate, archetype, verified))


def label(spec):
    effort = next((spec["options"][k] for k in EFFORT_OPTIONS if k in spec["options"]), None)
    return f"{spec['providerInstanceId']}:{spec['model']}" + (f"@{effort}" if effort else "")


def _exposed(candidate):
    """Routes that need explicit consent before they see work code."""
    return (candidate["privacy"] in ("free", "routed")
            or candidate["privacy"] == "direct" and "China" in candidate["facts"].get("privacy", ""))


def _round_k(value, step=5000):
    return max(step, int(round(value / step)) * step)


def compaction_for(model_id, archetype, goal="balanced", facts=None):
    """Research-backed auto-compact policy for one model and role archetype."""
    base = dict((facts or {}).get("compaction") or kb.compaction(model_id))
    cliff = base.get("priceCliff")
    window = base.get("contextWindow", 1_000_000)
    if ":tee" in model_id.lower() and kb.lookup(model_id) == "glm-5.4":
        window = 262_000
    if archetype in ("critical", "fast", "external"):
        return dict(
            mode="single-shot", model=model_id, contextWindow=window,
            target=32_000, hard=48_000, priceCliff=cliff,
            reason="zero-tool review packet (12-25K); compact not needed for single-turn reviews",
        )
    scale = COMPACT_GOAL.get(goal, 1.0) * COMPACT_ROLE.get(archetype, 1.0)
    target_tok = _round_k(base["target"] * scale)
    hard_tok = _round_k(base["hard"] * scale)
    ceiling = min(int(window * 0.80), int(cliff * 0.85) if cliff else window)
    hard_tok = min(hard_tok, _round_k(ceiling))
    target_tok = min(target_tok, max(20_000, hard_tok - 15_000))
    return dict(
        mode="auto-compact", model=model_id, contextWindow=window,
        target=target_tok, hard=hard_tok, priceCliff=cliff,
        reason=base["reason"],
    )


def parent_compaction(goal="balanced"):
    """Compaction policy for the fixed Astra parent coordinator."""
    policy = compaction_for(t3._ASTRA[1], "writer", goal=goal)
    policy["t3IdleCompaction"] = "onReturn"
    policy["enforcedBy"] = "agentic-pipeline next (pre-compaction checkpoint)"
    return policy


def _rank(candidates, archetype, goal, private, avoid_families=(), avoid_models=(), avoid_keys=(),
          avoid_provider=None):
    ranked = []
    for c in candidates:
        raw = c["facts"]["scores"].get(archetype)
        if (not isinstance(raw, int) or raw < FLOORS[archetype] or private and _exposed(c)
                or c["model"] in avoid_models or (c["key"] and c["key"] in avoid_keys)
                or c["provider"] == avoid_provider):
            continue
        cost = c["facts"].get("cost")
        cost = 2.0 if cost is None else cost
        if c["provider"] in SUBSCRIPTION:
            cost *= 0.5  # Subscription quota rather than metered spending.
        value = raw - GOALS[goal] * math.log2(1 + cost) - (3 if c["privacy"] == "free" else 0)
        ranked.append((c["facts"]["family"] in avoid_families, -value, c["model"], c["provider"], raw, c))
    ranked.sort(key=lambda row: row[:4])
    return [(row[5], row[4], round(-row[1], 1), row[0]) for row in ranked]


def _preset_name(spec, presets):
    builtin = {name: dict(providerInstanceId=p, model=m, options=o) for name, (p, m, o) in routing.PRESETS.items()}
    for name, value in builtin.items():
        if value == spec:
            return name
    key = kb.lookup(spec["model"]) or spec["model"].rsplit("/", 1)[-1]
    effort = next((spec["options"][k] for k in EFFORT_OPTIONS if k in spec["options"]), "default")
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{key}-{effort}").strip("-.")[:100] or "model"
    candidates = [base, f"{spec['providerInstanceId']}-{base}"[:120],
                  *(f"{spec['providerInstanceId']}-{base}"[:115] + f"-{i}" for i in range(2, 100))]
    for name in candidates:
        if name not in builtin and presets.get(name, spec) == spec:
            presets[name] = spec
            return name
    raise ValueError("cannot name route preset")


def recommend(inv, goal="balanced", private=False, fallbacks=True):
    if goal not in GOALS:
        raise ValueError("unknown recommendation goal")
    candidates, verified = inv["candidates"], inv["verified"]
    warnings = list(inv["warnings"])
    chosen, rationale = {}, {}
    writer_families, authors, author_keys, routed = set(), {t3._ASTRA[1]}, {kb.lookup(t3._ASTRA[1])}, set()

    def pick(role, avoid_families=()):
        archetype = kb.ROLE_ARCHETYPE[role]
        ranked = _rank(candidates, archetype, goal, private, avoid_families)
        if not ranked:
            warnings.append(f"{role}: no suitable enabled model, built-in default kept")
            return None
        best, raw, value, clash = ranked[0]
        if clash:
            warnings.append(f"{role}: no reviewer outside the writer family {sorted(avoid_families)}")
        spec = target(best, archetype, verified)
        comp = compaction_for(best["model"], archetype, goal=goal, facts=best["facts"])
        info = dict(archetype=archetype, primary=label(spec), score=raw, value=value,
                    family=best["facts"]["family"], privacy=best["privacy"],
                    billing="subscription" if best["provider"] in SUBSCRIPTION else "metered",
                    compaction=comp,
                    notes=" | ".join(filter(None, [best["facts"].get("risks"), best["facts"].get("privacy")])),
                    alternatives=[f"{label(target(c, archetype, verified))} ({s})" for c, s, _, _ in ranked[1:4]])
        entry = dict(primary=spec)
        if fallbacks:
            review = role in routing.REVIEWS
            backup = _rank(candidates, archetype, goal, private, avoid_families,
                           avoid_models={best["model"], *(authors if review else ())},
                           avoid_keys=author_keys if review else (),
                           avoid_provider=best["provider"])
            if backup:
                entry["fallback"] = target(backup[0][0], archetype, verified)
                info["fallback"] = label(entry["fallback"])
        if best["privacy"] == "free":
            warnings.append(f"{role}: {best['model']} is a free route that may log prompts; "
                            "use --private for work code")
        elif best["privacy"] == "routed":
            routed.add(role)
        chosen[role], rationale[role] = entry, info
        return entry

    def remember_authors(entry):
        for spec in entry.values():
            authors.add(spec["model"])
            key = kb.lookup(spec["model"])
            if key:
                author_keys.add(key)

    for role in ("implementer", "fixer"):
        entry = pick(role)
        if entry:
            writer_families.add(next(c["facts"]["family"] for c in candidates if c["model"] == entry["primary"]["model"]))
            remember_authors(entry)
    docs = pick("docs")
    if docs:
        remember_authors(docs)
    for role in ORDER[3:]:
        pick(role, writer_families if role in routing.REVIEWS else ())

    presets, roles = {}, {}
    if routed:
        warnings.append(f"OpenRouter routes for {', '.join(r for r in ORDER if r in routed)}: metered billing; "
                        "enable OpenRouter Verified ZDR or use --private before sending work code")
    for role in ORDER:
        if role in chosen:
            roles[role] = {key: _preset_name(spec, presets) for key, spec in chosen[role].items()}
    profile = dict(presets={k: v for k, v in presets.items() if k not in routing.PRESETS}, roles=roles)
    if not roles:
        raise ValueError("no enabled T3 model matches the research catalog")
    routing.resolve_profile(profile)
    compaction = dict(
        parent=parent_compaction(goal),
        roles={role: rationale[role]["compaction"] for role in ORDER if role in rationale},
    )
    return dict(basis=kb.BASIS, goal=goal, private=private, verified=verified, parent=inv["parent"],
                profile=profile, roles=rationale, compaction=compaction,
                warnings=list(dict.fromkeys(warnings)))


def parse_target(text, catalog=None):
    """`provider:model[@effort]` with the effort mapped to the provider's option."""
    if not isinstance(text, str) or ":" not in text:
        raise ValueError("expected provider:model[@effort]")
    provider, model = text.split(":", 1)
    effort = None
    if "@" in model:
        model, effort = model.rsplit("@", 1)
        if effort not in kb.EFFORTS:
            raise ValueError(f"unknown effort {effort}")
    record, verified = dict(id=model), False
    if catalog is not None:
        entry = next((p for p in catalog["providers"] if p.get("providerInstanceId") == provider), None)
        found = next((m for m in (entry or {}).get("models") or [] if m.get("id") == model), None)
        if found is None:
            raise ValueError(f"{provider}:{model} is not in the T3 catalog")
        record, verified = found, not catalog.get("unverified")
    candidate = dict(provider=provider, model=model, record=record, facts=dict(effort=dict(default=effort)))
    spec = target(candidate, "writer", verified)
    t3._route(spec)
    return spec
