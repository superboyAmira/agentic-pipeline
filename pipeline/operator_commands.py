"""Read-only discovery, offline reports, quarantine and isolated evaluation adapters."""
import json
from pathlib import Path

from . import analytics, dashboard, evals, guidance, legacy, receipts, routing, t3
from .task_commands import _call, _routes_file


def _providers(_, args):
    if args.routes_file is None:
        return routing.diagnostics(args.capabilities)
    return routing.diagnostics(args.capabilities, args.routes_file)


def discover(registry, args):
    if args.task_id is None:
        return analytics.recover(registry, args.search)
    if args.search is not None:
        raise ValueError("choose a task ID or --search")
    result = analytics.status(registry, args.task_id)
    if result["status"] == "abandoned":
        raise ValueError("task abandoned, use status to inspect it")
    return result


def _imports(registry, args):
    if args.operation == "show" and args.import_id:
        return legacy.imports(registry, args.import_id)
    if args.operation == "show" or args.import_id:
        raise ValueError("expected imports list or imports show ID")
    return legacy.imports(registry, None if args.operation == "list" else args.operation)


def _context(raw):
    try:
        return receipts.parse(raw)
    except ValueError:
        return None  # Untrusted context is equivalent to no measurement.


def _metering(registry, args):
    if args.consent != "status":
        return registry.projection_consent(args.consent == "enable")
    return dict(profile=registry.profile, enabled=registry.projection_enabled(),
                available=t3.projection(registry) is not None)


def register(subparsers):
    def command(name, handler, *, readonly=True, parent=subparsers):
        parser = parent.add_parser(name)
        parser.set_defaults(handler=handler, readonly=readonly)
        return parser

    def search(parser):
        parser.add_argument("--search")

    def metrics(parser):
        parser.add_argument("--database", type=Path, help="Explicit read-only T3 SQLite projection")

    command("profiles", None)
    parser = command("providers", _providers)
    parser.add_argument("--capabilities", required=True,
                        type=lambda raw: receipts.read() if raw == "-" else receipts.parse(raw))
    parser.add_argument("--routes-file", type=_routes_file, metavar="PATH", help="Preview a JSON route profile")
    parser = command("next", _call(guidance.next_action, "task_id", "view", "context", "window"))
    parser.add_argument("task_id")
    parser.add_argument("--view", choices=guidance.VIEWS, default="normal")
    parser.add_argument("--window", type=int, help="Current parent context window size")
    parser.add_argument("--context", type=_context,
                        help="Ephemeral JSON with source=t3, consent=true, session, model, window, used and at")
    parser = command("metering", _metering, readonly=False)
    parser.add_argument("consent", choices=("enable", "disable", "status"))
    parser = command("tasks", _call(analytics.tasks, "search", "include_completed"))
    search(parser)
    parser.add_argument("--all", action="store_true", dest="include_completed",
                        help="Include completed and abandoned tasks")
    command("status", _call(analytics.status, "task_id")).add_argument("task_id")
    command("execution", _call(analytics.execution, "task_id")).add_argument("task_id")
    command("history", _call(analytics.history, "task_id")).add_argument("task_id")

    parser = command("recover", discover)
    parser.add_argument("task_id", nargs="?")
    search(parser)
    for name, fn in (("agents", analytics.agents), ("stats", analytics.stats)):
        parser = command(name, _call(fn, "task_id", "database"))
        parser.add_argument("task_id", nargs="?")
        metrics(parser)
    command("worktrees", _call(analytics.worktrees))
    command("doctor", lambda registry, args: registry.doctor())
    command("cleanup", _call(analytics.cleanup)).add_argument("--dry-run", action="store_true", required=True)
    parser = command("dashboard", _call(dashboard.generate, "database", "thread_links"))
    metrics(parser)
    parser.add_argument("--thread-links", type=json.loads, help="JSON map of thread IDs to T3 links")
    parser = command("serve", None)
    parser.add_argument("--port", type=int, default=8765, help="Loopback port (default 8765)")
    parser.add_argument("--config", type=Path, help="Private dashboard JSON with extra homes and rates")
    command("backup", lambda registry, args: dict(path=str(registry.backup())), readonly=False)
    command("import", _call(legacy.import_legacy, "path"), readonly=False).add_argument("path", type=Path)
    parser = command("imports", _imports)
    parser.add_argument("operation", nargs="?", metavar="list|show|ID", default="list")
    parser.add_argument("import_id", nargs="?")

    group = subparsers.add_parser("evals", aliases=["eval"]).add_subparsers(dest="action", required=True)
    parser = command("mutate", lambda _, args: evals.mutate(args.suite), parent=group)
    parser.add_argument("--suite", choices=tuple(evals.mutations.SUITES), default="regression")
    parser = command("record", _call(evals.record, "path", "name", "base", "plan", "acceptance"),
                     parent=group, readonly=False)
    parser.add_argument("name")
    parser.add_argument("path", type=Path)
    parser.add_argument("--base", default="HEAD")
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--acceptance", action="append", default=[])
    command("list", _call(evals.cases), parent=group)
    parser = command("run", _call(evals.run, "name", "label", "candidate", "timeout"),
                     parent=group, readonly=False)
    parser.add_argument("name")
    parser.add_argument("--label", required=True)
    parser.add_argument("--candidate", help="Optional committed descendant of the recorded base")
    parser.add_argument("--timeout", type=int, default=900)
    parser = command("suite", _call(evals.suite, "label", "names", "repetitions", "order",
                                      "candidate", "timeout"), parent=group, readonly=False)
    parser.add_argument("--label", required=True)
    parser.add_argument("--case", dest="names", action="append", default=[])
    parser.add_argument("--repetitions", type=int, default=1)
    parser.add_argument("--order", choices=("listed", "reverse"), default="listed")
    parser.add_argument("--candidate")
    parser.add_argument("--timeout", type=int, default=900)
    command("unresolved", _call(evals.unresolved), parent=group)
    parser = command("recover", _call(evals.recover, "run_id", "stopped"), parent=group, readonly=False)
    parser.add_argument("run_id")
    parser.add_argument("--stopped", type=receipts.parse, required=True)
    command("report", _call(evals.report, "label"), parent=group).add_argument("--label")
    parser = command("compare", _call(evals.compare, "left", "right"), parent=group)
    parser.add_argument("left")
    parser.add_argument("right")
