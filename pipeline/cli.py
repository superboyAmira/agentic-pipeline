"""Compose the local JSON CLI. Host calls are always the caller's responsibility."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

from . import boundary, guidance, operator_commands, routing, task_commands, workflow, workflow_commands
from .privacy import redact, safe_json
from .registry import Registry, default_home, profiles, validate_profile


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        raise ValueError(message)


def parser():
    root = Parser(prog="python3 -m pipeline", description="Local T3 pipeline registry and evidence")
    root.add_argument("--home", type=Path, help="Dedicated product directory outside project checkouts")
    root.add_argument("--profile", default="personal")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("boundary-cases", help="Print the deterministic boundary batch for project adapters")
    task_commands.register(commands, discover=operator_commands.discover)
    workflow_commands.register(commands)
    operator_commands.register(commands)
    return root


def execute(args, *, before_serve=None):
    if args.command == "boundary-cases":
        return boundary.cases()
    if args.command == "new" and args.mode not in workflow.ORDERS:
        raise ValueError("unsupported workflow mode")
    validate_profile(args.profile)
    if args.command == "providers" or getattr(args, "action", None) == "mutate":
        return args.handler(None, args)
    if (args.command == "new" and args.home is None and not args.default_routes and args.routes is None
            and args.routes_file is None and not args.benchmark and args.mode != "eval"):
        args.routes = routing.global_routes(args.profile)  # Frozen into the task at creation.
    target = args.home or default_home()
    home = target.expanduser().resolve()
    if any((folder / ".git").exists() for folder in (home, *home.parents)):
        raise ValueError("registry home must be outside Git checkouts")
    if args.command in ("new", "import", "bind") or getattr(args, "action", None) == "record":
        path = args.path.expanduser().resolve()
        if home.is_relative_to(path) or path.is_relative_to(home):
            raise ValueError("registry and project paths must be separate")
    if args.command == "profiles":
        return profiles(target, args.profile)
    if args.command == "serve":
        from . import server
        if before_serve:
            before_serve()
        config = args.config
        if config is None and args.home is None:
            default = Path.home() / ".config/agentic-pipeline/dashboard.json"
            if default.exists():
                config = default
        return server.serve(target, args.profile, args.port, config)
    if args.command in ("next", "reconcile", "execution", "preview-group", "review-next", "review-summary"):
        with guidance.readonly(target, args.profile) as registry:
            return args.handler(registry, args)
    if args.command == "metering":
        args.readonly = args.consent == "status"
    if args.command == "resume":
        args.readonly = not any(hasattr(args, key) for key in args.takeover_options)
    if (args.command in ("resume", "recover", "tasks", "imports") and args.readonly
            and getattr(args, "task_id", None) is None
            and not (home / args.profile / "registry" / "registry.sqlite3").exists()):
        if args.command == "imports" and (args.operation != "list" or args.import_id):
            raise ValueError("unknown import")
        return []
    with closing(Registry(args.home, args.profile)) as registry:
        if getattr(args, "readonly", False):
            registry.db.execute("PRAGMA query_only=ON")
            registry.db.execute("BEGIN")
        return args.handler(registry, args)


def main(argv=None, *, before_serve=None):
    try:
        args = parser().parse_args(argv)
        result = execute(args, before_serve=before_serve)
        print(safe_json(result))
        if (args.command == "doctor" and not result["ok"]
                or args.command == "review-batch" and "error" in result
                or args.command in ("verify", "integrate") and result["status"] in ("fail", "stale")
                or getattr(args, "action", None) in ("run", "suite", "mutate") and result["success"] is not True):
            return 1
        return 0
    except (ValueError, OSError, sqlite3.Error, TypeError, OverflowError, RuntimeError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        print(json.dumps({"error": redact(message)[:512]}), file=sys.stderr)
        return 2
