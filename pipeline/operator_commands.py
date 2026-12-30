"""Read-only discovery, offline reports, quarantine and isolated evaluation adapters."""
import json
from pathlib import Path

from . import analytics, dashboard, evals, legacy
from .task_commands import _call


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


def register(subparsers):
    def command(name, handler, *, readonly=True, parent=subparsers):
        parser = parent.add_parser(name)
        parser.set_defaults(handler=handler, readonly=readonly)
        return parser

    def search(parser):
        parser.add_argument("--search")

    def metrics(parser):
        parser.add_argument("--database", type=Path, help="Explicit read-only T3 SQLite projection")

    parser = command("tasks", _call(analytics.tasks, "search", "include_completed"))
    search(parser)
    parser.add_argument("--all", action="store_true", dest="include_completed",
                        help="Include completed and abandoned tasks")
    command("status", _call(analytics.status, "task_id")).add_argument("task_id")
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
    command("backup", lambda registry, args: dict(path=str(registry.backup())), readonly=False)
    command("import", _call(legacy.import_legacy, "path"), readonly=False).add_argument("path", type=Path)
    parser = command("imports", _imports)
    parser.add_argument("operation", nargs="?", metavar="list|show|ID", default="list")
    parser.add_argument("import_id", nargs="?")

    group = subparsers.add_parser("evals", aliases=["eval"]).add_subparsers(dest="action", required=True)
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
    command("report", _call(evals.report, "label"), parent=group).add_argument("--label")
    parser = command("compare", _call(evals.compare, "left", "right"), parent=group)
    parser.add_argument("left")
    parser.add_argument("right")
