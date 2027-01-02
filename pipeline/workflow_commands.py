"""Workflow adapters for the parent-owned CLI. No command contacts T3."""
import argparse
from pathlib import Path

from . import dispatch, integration, receipts, review_commands, reviews, usage, verification, workflow
from .task_commands import _call


class _ReviewContext(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None or len(values.encode()) > 32768:
            raise ValueError("expected one bounded --review-context array")
        try:
            ranges = receipts.parse(values)
        except ValueError as exc:
            raise ValueError("invalid --review-context JSON or duplicate field") from exc
        if not isinstance(ranges, list) or not ranges:
            raise ValueError("expected a nonempty --review-context array")
        setattr(namespace, self.dest, ranges)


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
    inputs = ("capabilities", "host_workspace", "estimate", "retry_reason", "worktree")
    preview = command("preview-group", dispatch.preview_group, *inputs, readonly=True)
    reserve = command("reserve-group", dispatch.reserve_group, *inputs, "preview")
    reserve.add_argument("--preview", required=True, type=lambda raw: receipts.read() if raw == "-"
                         else receipts.parse(raw), help="Exact preview JSON or - for stdin")
    for parser in (preview, reserve):
        parser.add_argument("--capabilities", type=receipts.parse, required=True)
        parser.add_argument("--host-workspace", type=Path, required=True)
        parser.add_argument("--estimate", type=receipts.parse, help="Per-writer reservation JSON")
        parser.add_argument("--retry-reason")
        parser.add_argument("--worktree", type=receipts.parse, help="Native clean worktree probe JSON")
    parser = command("begin-submission", dispatch.begin_submission, "group_id", "request_id")
    parser.add_argument("--group-id", required=True)
    parser.add_argument("--request-id", required=True)
    command("integrate", integration.integrate, "group_id").add_argument("--group-id", required=True)
    for name, handler in (("accept-group", verification.accept_group), ("reject-group", integration.reject_group)):
        parser = command(name, handler, "group_id", "reason")
        parser.add_argument("--group-id", required=True)
        parser.add_argument("--reason", required=True)
    command("review-next", review_commands.next_review, readonly=True)
    parser = command("review-summary", review_commands.summary, "compact", readonly=True)
    parser.add_argument("--compact", action="store_true", help="Preview credited reports up to 512 characters each")
    parser = command("review-ingest", review_commands.ingest, "request_id", "phase")
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--phase", choices=("setup", "running", "terminal"), default="terminal")

    fields = ("capabilities", "host_workspace", "estimate", "review_transport")
    single = ("retry_reason", "fallback_for", "review_context", "allow_redacted_gaps")
    for name, fn, extra in (
        ("dispatch", dispatch.reserve, (*single, "role", "lens", "item_id", "files")),
        ("review-prepare", review_commands.prepare, (*single, "role", "lens")),
        ("review-batch", review_commands.prepare, ("batch",)),
        ("review-retry", review_commands.prepare, (*single, "request_id")),
    ):
        review = name != "dispatch"
        options = ("compact", "exact_delegation") if review else ()
        parser = command(name, fn, *fields, *extra, *options)
        transports = ("direct", "ready", "auto") if review else ("direct", "ready")
        parser.add_argument("--review-transport", choices=transports,
                            default="direct" if review else None, help="Verified review packet delivery method")
        if review:
            parser.add_argument("--exact-delegation", action="store_true",
                                help="Adapter supports exact task forwarding. Auto uses READY without this flag")
            parser.add_argument("--compact", action="store_true",
                                help="Return pending work and only the immediate launch or READY setup")
        parser.add_argument("--estimate", type=receipts.parse,
                            help="JSON inputTokens, outputTokens and optional cachedInputTokens")
        parser.add_argument("--host-workspace", type=Path, required=True,
                            help="Absolute checkout root reported by the current T3 thread")
        parser.add_argument("--capabilities", type=receipts.parse, required=True)
        if name == "review-batch":
            parser.set_defaults(batch=True)
            continue
        parser.add_argument("--review-context", action=_ReviewContext, metavar="JSON",
                            help='Parent-selected tracked excerpts, e.g. [{"path":"main.go","first":1,"last":20}]')
        parser.add_argument("--allow-redacted-gaps", action="store_true",
                            help="Explicitly acknowledge privacy-redacted review packet gaps so review can settle")
        parser.add_argument("--fallback-for", help="Disposed provider failure request ID")
        parser.add_argument("--retry-reason")
        if name == "review-retry":
            parser.add_argument("--request-id", required=True)
        else:
            parser.add_argument("--role", required=name == "dispatch")
            parser.add_argument("--lens", choices=dispatch.PLAN_LENSES)
        if name == "dispatch":
            parser.add_argument("--item-id")
            parser.add_argument("--file", dest="files", action="append", default=[])

    command("refresh-usage", usage.refresh)
    parser = command("reconcile", receipts.inspect, "request_id", readonly=True)
    parser.add_argument("--request-id", required=True)
    parser = command("repair", receipts.repair, "request_id", "reason")
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--reason", required=True)
    parser = command("receipt", receipts.submit, "request_id", "status", "summary", "adopt", "settle")
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--status", choices=("running", "completed", "partial", "failed", "cancelled"),
                        help="Use running for launch. Omit for native settlement or cancellation acknowledgement")
    parser.add_argument("--settle", action="store_true", help="Settle partial output against native completion")
    parser.add_argument("--summary")
    parser.add_argument("--adopt", action="store_true")

    parser = command("record", dispatch.record, "request_id", "host", "status", "observed", "summary",
                     "metrics", "database", "adopt")
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--host", type=receipts.parse, required=True)
    parser.add_argument("--status", choices=("running", "completed", "partial", "failed", "cancelled"),
                        required=True)
    parser.add_argument("--observed", type=receipts.parse)
    parser.add_argument("--summary")
    parser.add_argument("--metrics", type=receipts.parse)
    parser.add_argument("--database", type=Path)
    parser.add_argument("--adopt", action="store_true")
    parser = command("discard", dispatch.discard, "request_id", "reason")
    parser.add_argument("--request-id", required=True)
    parser.add_argument("--reason", required=True)

    parser = command("verify", verification.verify, "only", "local", "save_regressions")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--only")
    group.add_argument("--local", action="store_true")
    group.add_argument("--save-regressions", action="store_true",
                       help="Preserve confirmed boundary mismatches as private task replay inputs")
    parser = command("interrupt-check", verification.interrupt, "verification_id", "reason")
    parser.add_argument("--verification-id", required=True)
    parser.add_argument("--reason", required=True)
    parser = command("accept", verification.accept, "item_id", "reason")
    parser.add_argument("--item-id", required=True)
    parser.add_argument("--reason", required=True)
    parser = command("review-index", verification.review_index, "impacts", "comparison_base")
    parser.add_argument("--comparison-base")
    parser.add_argument("--impact", dest="impacts", action="append", default=[])

    parser = command("carry", reviews.carry, "role", "reason")
    parser.add_argument("--role", required=True, choices=dispatch.REVIEW["5"])
    parser.add_argument("--reason", required=True)

    parser = command("finding", workflow.finding, "severity", "summary", "agent_id", "path", "line",
                     "suggestion", "duplicate_of")
    parser.add_argument("--severity", type=str.lower, required=True)
    parser.add_argument("--summary", required=True)
    parser.add_argument("--agent-id")
    parser.add_argument("--path")
    parser.add_argument("--line", type=int)
    parser.add_argument("--suggestion", action="store_true")
    parser.add_argument("--duplicate-of")
    parser = command("verdict", workflow.verdict, "finding_id", "verdict", "reason")
    parser.add_argument("--finding-id", required=True)
    parser.add_argument("--verdict", required=True)
    parser.add_argument("--reason", required=True)
    parser = command("bump", workflow.bump, "counter", "reason")
    parser.add_argument("--counter", required=True)
    parser.add_argument("--reason", required=True)
