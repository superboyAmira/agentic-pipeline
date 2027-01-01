"""Argparse adapters. No Git writes or implicit host calls."""
import argparse
import json
import os
from pathlib import Path
import stat

from . import analytics, config, lifecycle as life, receipts, recovery, reviews, settings
from .artifacts import read_artifact, snapshot_changes, write_artifact
from .privacy import redact, safe_json


def _acceptance(raw):
    value = receipts.parse(raw)
    if not isinstance(value, dict):
        raise ValueError("expected acceptance object")
    return value


def _routes_file(path):
    # Check the opened descriptor, and never wait for a writer on a FIFO.
    def opener(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    limit = 64 * 1024
    with open(path, "rb", opener=opener) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise argparse.ArgumentTypeError("expected a regular file")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise argparse.ArgumentTypeError("route file exceeds 64 KiB")
    try:
        profile = receipts.parse(data.decode("utf-8"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected valid UTF-8 JSON with unique keys") from exc
    if (not isinstance(profile, dict) or profile.keys() - {"roles", "presets", "parent"}
            or not isinstance(profile.get("roles"), dict) or not profile["roles"]
            or not isinstance(profile.get("presets", {}), dict)):
        raise argparse.ArgumentTypeError("expected nonempty roles and optional presets/parent only")
    return profile


def _new(registry, *, routes, routes_file, route_source, strategy, collective_acceptance,
         require_isolation, **options):
    if routes_file is not None:
        if not route_source:
            raise ValueError("--routes-file requires --route-source")
        routes = dict(routes_file, approved=True, source=route_source)
    elif route_source is not None:
        raise ValueError("--route-source requires --routes-file")
    execution = dict(strategy=strategy, collective_acceptance=collective_acceptance,
                     require_isolation=require_isolation)
    return life.new(registry, routes=routes, execution=execution, **options)


def _config(registry, args):
    row = life.state(registry.db, args.task_id)
    if args.value is None:
        if args.scope == "effective":
            return settings.effective_config(registry, args.task_id)
        return settings.load_layers(registry.db, row)[args.scope]
    if args.scope == "effective":
        raise ValueError("select a writable configuration scope")
    value = json.loads(args.value)
    if not isinstance(value, dict) or redact(value) != value:
        raise ValueError("unsafe or invalid configuration")
    config._layer(value, "local" if args.scope == "project" else args.scope)
    with life.guard(registry, *_identity(args), kind="config", details={"scope": args.scope}) as (db, _):
        db.execute("""INSERT INTO config(scope,scope_id,key,value) VALUES(?,?,'verify',?)
                      ON CONFLICT(scope,scope_id,key) DO UPDATE SET
                      value=excluded.value,updated_at=unixepoch()""",
                   (args.scope, settings.scope_id(row, args.scope), safe_json(value)))
        return value


def _identity(args):
    return args.task_id, args.owner, args.generation


def _artifact(registry, args):
    from . import verification

    kind = args.artifact_kind
    if args.content is not None:
        if not args.name:
            raise ValueError("missing artifact name")
        event = {"name": args.name, "kind": kind}
        # Earlier drafts remain readable, but only a verified step 10 draft can close the task.
        proof = None
        if kind == "draft":
            row = life.state(registry.db, args.task_id)
            step = registry.db.execute("""SELECT id FROM steps WHERE task_id=? AND name='10'
                                        AND status='in_progress'""", (args.task_id,)).fetchone()
            if step:
                proof = verification.snapshot(registry, args.task_id)
        with life.guard(registry, *_identity(args), kind="artifact", details=event,
                        expected_fingerprint=proof["fingerprint"] if proof else None) as (db, _):
            if proof:
                verification.unchanged(db, row)
                event.update(step_id=step["id"], proof=proof,
                             verification_id=verification.require_green(registry, proof))
            artifact = write_artifact(registry, args.task_id, args.name, args.content,
                                      kind=kind or "text", db=db)
            if proof:
                db.execute("UPDATE artifacts SET details=? WHERE id=?", (safe_json(event), artifact["id"]))
            return artifact
    rows = registry.db.execute("""
        SELECT id,name,kind,size,sha256 FROM artifacts WHERE task_id=?
        AND (? IS NULL OR kind=?) AND (? IS NULL OR name=?)
        ORDER BY rowid DESC
    """, (args.task_id, kind, kind, args.name, args.name))
    if args.name:
        row = rows.fetchone()
        if not row:
            raise ValueError("unknown task artifact")
        return {**dict(row), "content": read_artifact(registry, row["id"])}
    return {"artifacts": [dict(row) for row in rows]}


def _snapshot(registry, args):
    # snapshot_changes performs Git inspection outside its own fenced transaction.
    row = life.state(registry.db, args.task_id)
    life._check_owner(row, args.owner, args.generation)
    life.inspect_bound(row)
    return snapshot_changes(registry, args.task_id, Path(row["path"]), opt_in=args.opt_in,
                            name=args.name, fence=life.fence_for(row))


def _call(function, *keys):
    def handler(registry, args):
        return function(registry, **{key: getattr(args, key) for key in keys})
    return handler


def _register_resume(subparsers, discover):
    """Only omitted takeover options permit discovery, even for empty JSON values."""
    parser = subparsers.add_parser("resume", argument_default=argparse.SUPPRESS)
    if discover is None:
        parser.add_argument("task_id")
    else:
        parser.add_argument("task_id", nargs="?", default=None)
        parser.add_argument("--search", default=None)
    options = {
        "owner": str, "generation": int, "thread_id": str, "environment_id": str, "ttl": int,
        "stopped": json.loads, "checks": json.loads, "changes": json.loads,
        "jobs": lambda raw: receipts.read() if raw == "-" else receipts.parse(raw),
    }
    for key, convert in options.items():
        parser.add_argument("--" + key.replace("_", "-"), type=convert,
                            required=discover is None and key in ("owner", "generation"))

    def handler(registry, args):
        supplied = {key: getattr(args, key) for key in options if hasattr(args, key)}
        if discover is not None and not supplied:
            return discover(registry, args)
        if (getattr(args, "search", None) is not None or not args.task_id
                or not {"owner", "generation"} <= supplied.keys()):
            raise ValueError("takeover requires a task ID, --owner and --generation without --search")
        return recovery.resume(registry, args.task_id, **supplied)

    parser.set_defaults(handler=handler, takeover_options=tuple(options))


def register(subparsers, *, discover=None):
    """Register commands on a parent-owned parser. Task IDs are positional."""
    def command(name, handler, *, task=True, ownership=True):
        parser = subparsers.add_parser(name)
        parser.set_defaults(handler=handler)
        if task:
            parser.add_argument("task_id")
        if ownership is not None:
            parser.add_argument("--owner", required=ownership)
            if task:
                parser.add_argument("--generation", type=int, required=ownership)
        return parser

    def session(parser):
        parser.add_argument("--thread-id")
        parser.add_argument("--environment-id")
        parser.add_argument("--ttl", type=int, default=life.TTL)

    identity = ("task_id", "owner", "generation")
    session_keys = ("thread_id", "environment_id", "ttl")
    parser = command("new", _call(_new, "path", "goal", "owner", "mode", "base", "dependent",
                                  "integration", "resources", "allowed_resources", "constraints",
                                  "budgets", "restrictions", "acceptance", "review_policy", "plan", "items",
                                  "routes", "routes_file", "route_source", "benchmark", "strategy",
                                  "collective_acceptance", "require_isolation", *session_keys), task=False)
    parser.add_argument("path", type=Path)
    parser.add_argument("--goal", required=True)
    parser.add_argument("--mode", default="full")
    parser.add_argument("--strategy", choices=("auto", "shared", "isolated", "sequential"), default="auto")
    parser.add_argument("--collective-acceptance", action="store_true",
                        help="Allow shared group acceptance without individual attribution")
    parser.add_argument("--require-isolation", action="store_true",
                        help="Require separate native checkouts for parallel writers")
    parser.add_argument("--review-policy", choices=reviews.POLICIES, default="strict")
    routes = parser.add_mutually_exclusive_group()
    routes.add_argument("--routes", type=_acceptance, help="Task-specific approval, source and role presets")
    routes.add_argument("--routes-file", type=_routes_file, metavar="PATH", help="Reusable JSON route profile")
    routes.add_argument("--default-routes", action="store_true",
                        help="Ignore the global routing config and use built-in routes")
    parser.add_argument("--route-source", metavar="REF", help="Task approval reference for --routes-file")
    parser.add_argument("--benchmark", action="store_true", help="Lock benchmark to the default routes")
    parser.add_argument("--base")
    parser.add_argument("--dependent", action="store_true")
    parser.add_argument("--integration")
    parser.add_argument("--resource", dest="resources", action="append", default=[])
    parser.add_argument("--allow-resource", dest="allowed_resources", action="append", default=[])
    parser.add_argument("--constraint", dest="constraints", action="append", default=[])
    parser.add_argument("--budgets", type=receipts.parse)
    parser.add_argument("--restrictions", type=json.loads)
    parser.add_argument("--acceptance", type=_acceptance,
                        help="Immutable JSON inventory and obligations by check step and optional item position")
    parser.add_argument("--plan")
    parser.add_argument("--item", dest="items", action="append", default=[])
    session(parser)

    parser = command("bind", _call(life.bind, *identity, "path"))
    parser.add_argument("path", type=Path)
    parser = command("recovery", _call(analytics.recovery_report, "task_id", "job_offset"), ownership=None)
    parser.add_argument("--job-offset", type=int, default=0)
    parser.set_defaults(readonly=True)
    command("requirements", _call(life.requirements, "task_id"), ownership=None).set_defaults(readonly=True)
    _register_resume(subparsers, discover)
    parser = command("heartbeat", _call(life.heartbeat, *identity, "ttl"))
    parser.add_argument("--ttl", type=int, default=life.TTL)
    command("pause", _call(life.pause, *identity, "reason")).add_argument("--reason", required=True)
    parser = command("abandon", _call(life.abandon, *identity, "reason", "confirm_stopped"))
    parser.add_argument("--reason", required=True)
    parser.add_argument("--confirm-stopped", action="store_true", required=True,
                        help="Confirm all host operations have stopped and permanently release this task")
    parser = command("handoff", _call(life.handoff, *identity, "reason", "target"))
    parser.add_argument("--reason", required=True)
    parser.add_argument("--target", required=True)
    parser = command("checkpoint", _call(life.checkpoint, *identity, "note", "next_action",
                                         "pre_compaction", "edit"))
    parser.add_argument("--edit", action="store_true", help="Attest to an inspected new parent edit")
    parser.add_argument("--note", required=True)
    parser.add_argument("--next-action", required=True)
    parser.add_argument("--pre-compaction", action="store_true")
    parser = command("decision", _call(life.decide, *identity, "scope", "verdict", "reason"))
    for field in ("scope", "verdict", "reason"):
        parser.add_argument("--" + field, required=True)
    parser = command("plan", _call(life.set_plan, *identity, "plan", "items", "revise"))
    parser.add_argument("--plan", required=True)
    parser.add_argument("--revise", action="store_true", help="Replace the active full step 3 plan")
    parser.add_argument("--item", dest="items", action="append", default=[])
    parser = command("snapshot", _snapshot)
    parser.add_argument("--name")
    parser.add_argument("--opt-in", action="store_true")
    parser = command("config", _config, ownership=False)
    parser.add_argument("--scope", choices=(*settings.SCOPES, "effective"), default="effective")
    parser.add_argument("--value", help="JSON object for a fenced configuration update")
    for name, kind in (("artifact", None), ("reviews", "review"), ("draft", "draft")):
        parser = command(name, _artifact, ownership=False)
        parser.set_defaults(artifact_kind=kind)
        parser.add_argument("--name")
        parser.add_argument("--content")
