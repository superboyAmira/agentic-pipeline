"""Standalone `model-router` CLI: scan T3 providers, recommend, edit global config, endpoints."""
import argparse
import json
from pathlib import Path
import sys

import model_catalog as kb
import route_advisor as advisor
import route_config as store
import routing_format as fmt
from pipeline import receipts, routing
from pipeline.privacy import redact
from pipeline.registry import validate_profile
from pipeline.task_commands import _routes_file


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        raise ValueError(message)


def _catalog_arg(raw):
    try:
        return receipts.read() if raw == "-" else receipts.parse(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected T3 capabilities JSON or -") from exc


def _sources(parser):
    parser.add_argument("--capabilities", type=_catalog_arg, action="append", default=[],
                        help="orchestrator_capabilities JSON (repeat for search results, - for stdin)")
    parser.add_argument("--from-t3", action="store_true",
                        help="Query T3 through its terminal bridge (inside a T3 agent session)")
    parser.add_argument("--t3-settings", type=Path, default=advisor.T3_SETTINGS,
                        help="Offline fallback: T3 settings.json (favorites only)")


def _catalog(args, data):
    endpoints = data["endpoints"]
    return advisor.load_catalog(args.capabilities, args.from_t3, args.t3_settings, endpoints)


def _strip(inv):
    return {k: v for k, v in inv.items() if k != "candidates"}


def _scan(args, data):
    catalog, origin = _catalog(args, data)
    inv = advisor.inventory(catalog, data["endpoints"])
    top = {}
    for archetype in kb.ARCHETYPES:
        ranked = advisor._rank(inv["candidates"], archetype, "balanced", False)
        top[archetype] = [f"{c['provider']}:{c['model']} ({score})" for c, score, _, _ in ranked[:3]]
    for provider in inv["providers"]:
        if not args.all_models:
            provider["models"] = [m for m in provider["models"] if m["known"]]
    current = data["profiles"].get(args.profile)
    return dict(_strip(inv), source=origin, config=str(args.config),
                globalRouting="custom" if current else "built-in defaults",
                topByPurpose=top,
                usable=sorted({f"{c['provider']}:{c['model']}" for c in inv["candidates"]}))


def _recommend(args, data):
    catalog, origin = _catalog(args, data)
    inv = advisor.inventory(catalog, data["endpoints"])
    result = advisor.recommend(inv, args.goal, args.private, not args.no_fallback)
    result["source"] = origin
    if args.apply:
        section = store.store(data, args.profile, result["profile"],
                              dict(goal=args.goal, private=args.private, verified=result["verified"], source=origin),
                              compaction=result["compaction"])
        store.save(data, args.config)
        result["applied"] = dict(config=str(args.config), profile=args.profile,
                                 routeSource=store.source(args.profile, section))
    else:
        result["next"] = "rerun with --apply to save it as the global routing for new tasks"
    return result


def _show(args, data):
    section = data["profiles"].get(args.profile)
    profile = store._profile(section) if section else None
    _, roles = routing.resolve_profile(profile) if profile else routing._resolve({}, {})
    comp = store.effective_compaction(data, args.profile)
    result = dict(config=str(args.config), profile=args.profile, custom=bool(section),
                  meta=(section or {}).get("meta"),
                  routeSource=store.source(args.profile, section) if section else None,
                  parent=routing.PRESETS["astra"][1] + " (fixed)",
                  compaction=comp,
                  roles={role: dict(primary=advisor.label(spec["primary"]),
                                    **({"fallback": advisor.label(spec["fallback"])} if "fallback" in spec else {}),
                                    compaction=comp["roles"][role],
                                    source="global" if profile and role in profile["roles"] else "built-in")
                         for role, spec in roles.items()},
                  endpoints=sorted(data["endpoints"]))
    if args.capabilities or args.from_t3:
        catalog, _ = _catalog(args, data)
        targets, _ = routing.resolve_profile(profile) if profile else routing._resolve({}, {})
        used = {"astra"} | ({v for spec in profile["roles"].values() for v in spec.values()} if profile else set(routing.PRESETS))
        if not catalog.get("unverified"):
            providers = routing.diagnostics(catalog, profile)["providers"]
            result["availability"] = {k: v for k, v in providers.items() if k in used}
        else:
            by_id = {p["providerInstanceId"]: p for p in catalog["providers"]}
            availability = {}
            for name in sorted(used):
                spec = targets[name]
                entry = by_id.get(spec["providerInstanceId"])
                problem = advisor._delegation(entry) if entry else f"missing provider {spec['providerInstanceId']}"
                known = {m["id"] for m in (entry or {}).get("models") or []}
                if not problem and spec["model"] not in known:
                    problem = f"model {spec['model']} not found in local T3 scan"
                availability[name] = (dict(target=spec, available=True, optionsVerified=False) if not problem
                                      else dict(target=spec, available=False, reason=problem))
            result["availability"] = availability
    return result


def _export(args, data):
    section = data["profiles"].get(args.profile)
    if not section:
        raise ValueError("no global routing for this profile; built-in defaults apply")
    return store._profile(section)


def _set(args, data):
    catalog = None
    if args.capabilities or args.from_t3:
        catalog, _ = _catalog(args, data)

    def spec(text):
        if text is None or text == "default" or ":" not in text:
            return text
        return advisor.parse_target(text, catalog)

    section = store.set_roles(data, args.profile, args.role, spec(args.target), spec(args.fallback))
    store.save(data, args.config)
    return dict(profile=args.profile, roles=(section or {}).get("roles", {}),
                routeSource=store.source(args.profile, section) if section else None)


def _apply(args, data):
    section = store.store(data, args.profile, args.file, dict(source="file"))
    store.save(data, args.config)
    return dict(profile=args.profile, routeSource=store.source(args.profile, section), roles=section["roles"])


def _reset(args, data):
    removed = data["profiles"].pop(args.profile, None) is not None
    store.save(data, args.config)
    return dict(profile=args.profile, removed=removed, routing="built-in defaults")


def _endpoint(args, data):
    if args.endpoint_action == "list":
        return data["endpoints"]
    if args.endpoint_action == "remove":
        result = store.remove_endpoint(data, args.name)
        store.save(data, args.config)
        return result
    if args.endpoint_action == "check":
        record = data["endpoints"].get(args.name)
        if record is None:
            raise ValueError(f"unknown endpoint {args.name}")
        return store.check_endpoint(record)
    result = store.add_endpoint(data, args.name, args.base_url, args.models, key_env=args.key_env,
                                kind=args.kind, like=args.like, tier=args.tier, family=args.family,
                                opencode=args.opencode_config, dry_run=args.dry_run)
    if not args.dry_run:
        store.save(data, args.config)
    return result


def _compact(args, data):
    if args.compact_action == "show":
        return dict(
            config=str(args.config), profile=args.profile,
            compaction=store.effective_compaction(data, args.profile),
            host=store.host_compaction_status(args.t3_settings, args.opencode_config),
        )
    if args.compact_action == "set":
        result = store.set_compaction(data, args.profile, args.role, args.target, args.hard)
        store.save(data, args.config)
        return result
    return store.apply_opencode_compaction(auto=not args.no_auto, prune=not args.no_prune,
                                           reserved=args.reserved, opencode=args.opencode_config,
                                           dry_run=args.dry_run)


def handle(_, args):
    data = store.load(args.config)
    return args.routing_handler(args, data)


def parser():
    root = Parser(prog="model-router",
                  description="Global routing CLI for agentic-pipeline: scan T3, recommend, edit, endpoints")
    root.add_argument("--profile", default="personal", help="Pipeline profile name (default: personal)")
    root.add_argument("--config", type=Path, default=store.CONFIG, help="Private routing JSON")
    root.add_argument("--json", action="store_true", dest="as_json", help="Print machine-readable JSON")
    root.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                      help="Colorize terminal output (default: auto)")
    root.add_argument("--no-color", action="store_const", const="never", dest="color",
                      help="Disable ANSI colors")
    actions = root.add_subparsers(dest="routing_action", required=True)

    def _format_flags(target):
        target.add_argument("--json", action="store_true", dest="as_json", default=argparse.SUPPRESS,
                            help="Print machine-readable JSON")
        target.add_argument("--color", choices=("auto", "always", "never"), default=argparse.SUPPRESS,
                            help="Colorize terminal output")
        target.add_argument("--no-color", action="store_const", const="never", dest="color", default=argparse.SUPPRESS,
                            help="Disable ANSI colors")

    def action(name, fn, help_text):
        subparser = actions.add_parser(name, help=help_text)
        _format_flags(subparser)
        subparser.set_defaults(routing_handler=fn)
        return subparser

    sub = action("scan", _scan, "Enabled T3 providers matched with the research catalog")
    _sources(sub)
    sub.add_argument("--all-models", action="store_true", help="Include models without research data")
    sub = action("recommend", _recommend, "Recommend a role map for the enabled providers")
    _sources(sub)
    sub.add_argument("--goal", choices=tuple(advisor.GOALS), default="balanced")
    sub.add_argument("--private", action="store_true", help="Exclude free and OpenRouter non-TEE routes")
    sub.add_argument("--no-fallback", action="store_true")
    sub.add_argument("--apply", action="store_true", help="Save as the global routing for this profile")
    sub = action("show", _show, "Effective routing for new tasks")
    _sources(sub)
    action("export", _export, "Print the global profile as a --routes-file JSON")
    sub = action("set", _set, "Route a role or group: provider:model[@effort], a preset or default")
    sub.add_argument("role", help="Role, or writers|readers|reviews|critical|fast|all")
    sub.add_argument("target")
    sub.add_argument("--fallback")
    _sources(sub)
    sub = action("apply", _apply, "Save a JSON route profile as the global routing")
    sub.add_argument("file", type=_routes_file, metavar="FILE")
    action("reset", _reset, "Remove the global routing for this profile")

    sub = action("endpoint", _endpoint, "Custom OpenAI- or Anthropic-compatible API endpoints")
    ep = sub.add_subparsers(dest="endpoint_action", required=True)
    add = ep.add_parser("add")
    _format_flags(add)
    add.add_argument("name")
    add.add_argument("--base-url", required=True)
    add.add_argument("--model", dest="models", action="append", required=True)
    add.add_argument("--key-env", help="Name of the environment variable holding the key")
    add.add_argument("--kind", choices=tuple(store.KINDS), default="openai")
    hints = add.add_mutually_exclusive_group()
    hints.add_argument("--like", help="Research model this endpoint serves, e.g. glm-5.4")
    hints.add_argument("--tier", choices=tuple(store.kb.TIERS))
    add.add_argument("--family", help="Model family for reviewer independence")
    add.add_argument("--opencode-config", type=Path, default=store.OPENCODE)
    add.add_argument("--dry-run", action="store_true")
    _format_flags(ep.add_parser("list"))
    for name in ("remove", "check"):
        p = ep.add_parser(name)
        _format_flags(p)
        p.add_argument("name")

    sub = action("compact", _compact, "Inspect, tune and apply per-model auto-compaction settings")
    cp = sub.add_subparsers(dest="compact_action", required=True)
    cp_show = cp.add_parser("show")
    _format_flags(cp_show)
    cp_show.add_argument("--t3-settings", type=Path, default=advisor.T3_SETTINGS)
    cp_show.add_argument("--opencode-config", type=Path, default=store.OPENCODE)
    cp_set = cp.add_parser("set")
    _format_flags(cp_set)
    cp_set.add_argument("role", help="parent, a role name, or writers|readers|reviews|critical|fast|all")
    cp_set.add_argument("--target", type=int, required=True, help="Soft auto-compact target in tokens")
    cp_set.add_argument("--hard", type=int, required=True, help="Hard pre-compaction ceiling in tokens")
    cp_oc = cp.add_parser("apply-opencode")
    _format_flags(cp_oc)
    cp_oc.add_argument("--reserved", type=int, help="Optional token buffer reserved for compaction summary")
    cp_oc.add_argument("--no-auto", action="store_true")
    cp_oc.add_argument("--no-prune", action="store_true")
    cp_oc.add_argument("--opencode-config", type=Path, default=store.OPENCODE)
    cp_oc.add_argument("--dry-run", action="store_true")
    return root


def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in raw_argv
    color = "never" if "--no-color" in raw_argv else "auto"
    try:
        args = parser().parse_args(argv)
        as_json, color = args.as_json, args.color
        validate_profile(args.profile)
        result = redact(handle(None, args))
        if args.as_json or args.routing_action == "export":
            print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False))
        else:
            sub = getattr(args, "endpoint_action", None) or getattr(args, "compact_action", None)
            print(fmt.render(args.routing_action, result, sub, color=args.color))
        return 0
    except (ValueError, OSError, TypeError, OverflowError, RuntimeError) as exc:
        message = redact(str(exc) if isinstance(exc, ValueError) else type(exc).__name__)[:512]
        if as_json:
            print(json.dumps({"error": message}), file=sys.stderr)
        else:
            print(fmt.format_error(message, color=color), file=sys.stderr)
        return 2
