"""Workflow adapters for the parent-owned CLI. No command contacts T3."""
import json
from pathlib import Path

from . import dispatch, verification, workflow
from .task_commands import _call


def register(subparsers):
    def command(name, fn, *fields, readonly=False):
        parser = subparsers.add_parser(name)
        parser.add_argument("task_id")
        keys = ["task_id"]
        if not readonly:
            parser.add_argument("--owner", required=True)
            parser.add_argument("--generation", required=True, type=int)
            keys.extend(("owner", "generation"))
        parser.set_defaults(handler=_call(fn, *keys, *fields), readonly=readonly)
        return parser

    command("start", workflow.start, "step").add_argument("step")
    parser = command("finish", workflow.finish, "step", "note")
    parser.add_argument("step")
    parser.add_argument("--note", required=True)
    parser = command("stage-report", workflow.stage_report, "step", "database", readonly=True)
    parser.add_argument("--step")
    parser.add_argument("--database", type=Path)
    command("batch", dispatch.ready, readonly=True)
    parser = command("dispatch", dispatch.reserve, "role", "capabilities", "host_workspace",
                     "item_id", "files", "lens")
    parser.add_argument("--host-workspace", type=Path, required=True,
                        help="Absolute checkout root reported by the current T3 thread")
    parser.add_argument("--role", required=True)
    parser.add_argument("--lens", choices=dispatch.PLAN_LENSES)
    parser.add_argument("--capabilities", type=json.loads, required=True)
    parser.add_argument("--item-id")
    parser.add_argument("--file", dest="files", action="append", default=[])

    parser = command("record", dispatch.record, "request_id", "host", "status", "observed", "summary",
                     "metrics", "database", "adopt")
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--host", type=json.loads, required=True)
    parser.add_argument("--status", choices=("running", "completed", "partial", "failed", "cancelled"),
                        required=True)
    parser.add_argument("--observed", type=json.loads)
    parser.add_argument("--summary")
    parser.add_argument("--metrics", type=json.loads)
    parser.add_argument("--database", type=Path)
    parser.add_argument("--adopt", action="store_true")
    parser = command("discard", dispatch.discard, "request_id", "reason")
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--reason", required=True)

    parser = command("verify", verification.verify, "only", "local")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--only")
    group.add_argument("--local", action="store_true")
    parser = command("interrupt-check", verification.interrupt, "verification_id", "reason")
    parser.add_argument("--verification-id", required=True)
    parser.add_argument("--reason", required=True)
    parser = command("accept", verification.accept, "item_id", "reason")
    parser.add_argument("--item-id", required=True)
    parser.add_argument("--reason", required=True)
    parser = command("review-index", verification.review_index, "impacts", "comparison_base")
    parser.add_argument("--comparison-base")
    parser.add_argument("--impact", dest="impacts", action="append", default=[])

    parser = command("finding", workflow.finding, "severity", "summary", "agent_id", "path", "line")
    parser.add_argument("--severity", type=str.lower, required=True)
    parser.add_argument("--summary", required=True)
    parser.add_argument("--agent-id")
    parser.add_argument("--path")
    parser.add_argument("--line", type=int)
    parser = command("verdict", workflow.verdict, "finding_id", "verdict", "reason")
    parser.add_argument("--finding-id", required=True)
    parser.add_argument("--verdict", required=True)
    parser.add_argument("--reason", required=True)
    parser = command("bump", workflow.bump, "counter", "reason")
    parser.add_argument("--counter", required=True)
    parser.add_argument("--reason", required=True)
