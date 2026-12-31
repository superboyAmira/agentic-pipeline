"""Private, offline HTML snapshot. No source bodies, scripts or external assets."""
from datetime import datetime, timezone
from html import escape
import os
import re
from urllib.parse import quote, unquote
from uuid import uuid4

from . import analytics
from .privacy import redact
from .registry import private_dir


_STYLE = """
:root {color-scheme:light dark;--paper:#f4f6f8;--card:#fff;--ink:#162b38;--muted:#506879;
 --line:#d6e1e7;--accent:#006961;--alert:#aa4313}
@media(prefers-color-scheme:dark){:root{--paper:#101b26;--card:#192a36;--ink:#eff5f7;
 --muted:#b0c7d4;--line:#355061;--accent:#7eddd1;--alert:#ffb17c}}
*{box-sizing:border-box} body{margin:auto;padding:3vw;max-width:1240px;background:var(--paper);
 color:var(--ink);font:15px/1.55 system-ui,sans-serif;overflow-wrap:anywhere}
header,summary,.cards{display:flex;align-items:center;flex-wrap:wrap;gap:1rem}
header{justify-content:space-between} h1,h2,h3,p{margin:.45em 0} h1{letter-spacing:-.04em}
small,dt,th{color:var(--muted)} small,dt{font-size:.8rem;letter-spacing:.035em}
section,details,.cards>div{padding:1rem 1.3rem;border:1px solid var(--line);border-radius:14px;
 background:var(--card);margin:1rem 0} .cards>div{flex:1 1 140px;margin:0}
dd{margin:0;font-size:1.45rem;font-weight:650;font-variant-numeric:tabular-nums}
a,summary strong{color:var(--accent)} summary{cursor:pointer} summary:before{content:"+"}
details[open] summary:before{content:"−"} summary b{margin-left:auto} .alert{color:var(--alert)}
.scroll{overflow:auto} table{width:100%;border-collapse:collapse;text-align:left;font-size:.92rem}
td,th{padding:.5rem .7rem;border-bottom:1px solid var(--line);min-width:6rem;vertical-align:top}
code{font-size:.88em} h3{margin-top:1.3rem;font-size:1rem}
"""


def _text(value):
    if value is None:
        return "Unknown"
    if isinstance(value, float):
        return f"{value:,.3f}".rstrip("0").rstrip(".")
    return escape(str(redact(value)))


def _native_link(url, thread, environment):
    match = re.fullmatch(r"t3-thread://v2/([^/]+)/([^/]+)", url)
    if not match:
        return False
    env, target = map(unquote, match.groups())
    return (target == thread and (not environment or env == environment)
            and all(part not in (".", "..") and re.fullmatch(r"[a-zA-Z0-9._~:+-]{1,256}", part)
                    and redact(part) == part for part in (env, target)))


def _thread(thread, environment, links):
    if not thread:
        return "Unknown"
    url = links.get(thread)
    if url is None:
        prefix = "t3-thread://v2/" + quote(environment, safe="") + "/" if environment else "t3://thread/"
        url = prefix + quote(thread, safe="")
    if (not isinstance(url, str) or redact(url) != url
            or not (_native_link(url, thread, environment)
                    or not environment and thread not in (".", "..")
                    and re.fullmatch(r"[a-zA-Z0-9._~:+-]{1,256}", thread)
                    and url in ("t3://thread/" + quote(thread, safe=""),
                                "t3code://thread/" + quote(thread, safe="")))):
        return _text(thread)
    return f'<a rel="noreferrer" href="{escape(url)}">{_text(thread)}</a>'


def _table(columns, rows):
    if not rows:
        return "<small>No records</small>"
    head = "".join(f"<th>{_text(label)}</th>" for label in columns)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def _cards(pairs):
    return '<dl class="cards">' + "".join(
        f"<div><dt>{_text(k)}</dt><dd>{_text(v)}</dd></div>" for k, v in pairs) + "</dl>"


def _operations(task):
    op = task["operations"]
    limits = op["limits"]
    usage = task["summary"]["usage"]
    parts = [_cards([("Next action", task["next_action"]), ("Current owner", task["owner"]),
                     ("Generation", task["generation"]), ("Open reservations", op["native"]["open_reservations"]),
                     ("Pending", op["dispatch_pending"]), ("Retries", op["retries"]),
                     ("Reviewed findings", op["reviewed_findings"]), ("First edit (s)", op["first_edit_s"]),
                     ("First green (s)", op["first_green_s"]), ("Review overhead", op["review_overhead"]),
                     ("Rework ratio", op["rework_ratio"]), ("Parent share", op["parent_share"]),
                     ("Agent utilization (reservation)", op["utilization"]),
                     ("Timed attempts (native)", f'{op["native"]["measured"]} / {op["native"]["expected"]}'),
                     ("Measured usage", f'{usage["measured"]} / {usage["expected"]}')]),
             "<h3>Native execution</h3>",
             _table(["Role", "Open slots", "Running receipts", "Timed", "Active (s)", "Peak",
                     "Overlap (s)", "Permission wait (s)", "Known tokens", "Usage coverage"],
                    [[_text(name), _text(r["open_reservations"]), _text(r["running"]),
                      f'{r["measured"]} / {r["expected"]}', _text(r["active_s"]), _text(r["peak"]),
                      _text(r["overlap_s"]), _text(r["permission_wait_s"]), _text(r["usage"]["known"]),
                      f'{r["usage"]["measured"]} / {r["usage"]["expected"]}']
                     for name, r in (("Writers", op["writers"]), ("Reviewers", op["reviewers"]),
                                     ("All agents", op["native"]))]),
             "<h3>Execution groups</h3>",
             _table(["Group", "Mode", "Reason", "Attribution", "State", "Writer peak", "Overlap (s)"],
                    [[_text(g[k]) for k in ("group_id", "mode", "reason", "attribution", "state")]
                     + [_text(g["writers"][k]) for k in ("peak", "overlap_s")] for g in op["groups"]]),
             _table(["Local phase", "Seconds", "Timed"],
                    [[_text(name), _text(r["seconds"]), f'{r["measured"]} / {r["expected"]}']
                     for name, r in op["phases"].items()]),
             "<h3>Leases</h3>", _table(["Resource", "Owner", "Generation", "Expiry (Unix s)"],
                [[_text(r[k]) for k in ("resource", "owner", "generation", "expires_at")] for r in op["leases"]]),
             "<h3>Dispatch budget</h3>", _cards([("Attempts", op["attempts"]),
                 ("Attempt limit", limits["max_agents"]), ("Parallel limit", limits["max_parallel"]),
                 ("Retry limit", limits["max_retries"]), ("Elapsed (s)", task["elapsed_s"]),
                 ("Time limit (s)", limits["max_seconds"] if limits["max_seconds"] is not None else "Uncapped")]),
             _table(["Tokens", "Limit", "Consumed", "Reserved", "Missing", "Remaining"],
                [[_text(name), _text(r["limit"] if r["limit"] is not None else "Uncapped")]
                 + [_text(r[k]) for k in ("consumed", "reserved", "unknown", "remaining")]
                 for name, r in task["budget_balance"].items()]),
             "<h3>Duration by step</h3>", _table(["Step", "Seconds"],
                [[_text(k), _text(v)] for k, v in op["stage_seconds"].items()]),
             "<h3>Roles</h3>", _table(["Role", "Attempts", "Active", "Retries", "Reviewed findings",
                                       "Timed", "Utilization", "Rework ratio", "Task share"],
                [[_text(k)] + [_text(r[field]) for field in ("attempts", "active_agents", "retries",
                   "reviewed_findings", "covered_attempts", "utilization", "rework_ratio", "task_share")]
                 for k, r in op["roles"].items()])]
    return "".join(parts)


def _details(registry, task, links):
    key = task["task_id"]
    info = task["summary"]
    measured = info["usage"]
    heading = "Stalled" if task["stalled"] else task["status"]
    page = [f'<details id="{_text(key)}"><summary><strong>{_text(key)}</strong>'
            f'{_text(task["title"])} <b>{_text(heading)}</b></summary>',
            f'<p>{_text(task["project"])} · {_text(task["mode"])} · Step {_text(task["step"])}</p>',
            f'<code>{_text(task["path"])} · {_text(task["branch"])}</code>',
            _cards([("Active (s)", info["active_s"]), ("Waiting (s)", info["wait_s"]),
                    ("Input tokens", measured["input_tokens"]), ("Output tokens", measured["output_tokens"]),
                    ("Cost", measured["cost"])])]
    page.append(_operations(task))
    sessions = analytics._rows(registry.db, """SELECT owner,status,environment_id,thread_id FROM sessions
                                WHERE task_id=? ORDER BY rowid""", key)
    page.extend(["<h3>Sessions</h3>", _table(["Owner", "Status", "T3 thread"],
                 [[_text(s["owner"]), _text(s["status"]), _thread(s["thread_id"], s["environment_id"], links)]
                  for s in sessions])])
    page.extend(["<h3>Agents</h3>", _table(["Role", "Attempt", "Status", "Requested", "Observed", "Executed",
                                          "T3 thread", "Input", "Output", "Cost", "Usage coverage", "Model coverage"],
                [[_text(a[k]) for k in ("role", "attempt", "status", "requested_model", "observed_model",
                                        "executed_model")] + [_thread(a["thread_id"], a["environment_id"], links)]
                 + [_text(a[k]) for k in ("input_tokens", "output_tokens", "cost")]
                 + [_text(a["usage_coverage"]["status"]), _text(a["usage_model_coverage"])] for a in task["agents"]])])
    page.append("<h3>Blockers</h3>")
    findings = analytics._rows(registry.db, """SELECT severity,status,summary FROM findings
                              WHERE task_id=? AND status IN ('open','confirmed')""", key)
    for f in findings:
        page.append(f'<p class="alert">{_text(f["severity"])} · {_text(f["summary"])}</p>')
    if task["outstanding"] or task["stalled"]:
        page.append(f'<p class="alert">{task["outstanding"]} unresolved requests · {_text(heading)}</p>')
    if task["status"] in ("paused", "handoff", "abandoned"):
        stop = registry.db.execute("SELECT json_extract(details,'$.reason') FROM runs WHERE id=?",
                                   (task["run_id"],)).fetchone()
        page.append(f'<p>{_text(stop[0] if stop else None)}</p>')
    elif not findings and not task["outstanding"] and not task["stalled"]:
        page.append("<small>None recorded</small>")
    page.append(f'<h3>Recorded changes</h3><p>Base <code>{_text(task["base_sha"])}</code></p>')
    scope = sorted({path for a in task["agents"] for path in a["scope"] or []})
    if scope:
        page.append("<p>Assigned files · " + ", ".join(_text(path) for path in scope) + "</p>")
    index = analytics.changes(registry, key)
    if index and "files" in index:
        page.append(_table(["Change", "File"], [[_text(v), _text(k)] for k, v in index["files"].items()]))
    else:
        page.append("<small>No readable review index</small>")
    checks = analytics._rows(registry.db, """SELECT name,status,head,fingerprint FROM verifications
                              WHERE task_id=? ORDER BY rowid DESC LIMIT 12""", key)
    page.extend(["<h3>Check history</h3>", _table(["Scope", "Result", "HEAD", "Fingerprint"],
                 [[_text(r[k]) for k in ("name", "status", "head", "fingerprint")] for r in checks]), "</details>"])
    return "".join(page)


def render(registry, *, database=None, thread_links=None):
    if thread_links is not None and not isinstance(thread_links, dict):
        raise ValueError("expected a thread link map")
    report = analytics.stats(registry, database=database)
    totals = report["summary"]
    usage = totals["usage"]
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    page = ["""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Pipeline · Task overview</title>""", f"<style>{_STYLE}</style></head><body>",
            f'<header><div><small>PRIVATE / {_text(registry.profile)}</small><h1>Pipeline overview</h1></div>'
            f'<small>Offline snapshot · {stamp}</small></header>',
            _cards([("Running", totals["running"]), ("Stalled", totals["stalled"]),
                    ("Active agents", totals["active_agents"]), ("Tasks", totals["tasks"]), ("Completed", totals["completed"]), ("Agent attempts", totals["attempts"]),
                    ("Rework", totals["rework"]), ("Usage coverage", f'{usage["measured"]} / {usage["expected"]}'),
                    ("Total cost", usage["cost"])]),
            "<p><small>Coverage counts parent runs and child requests with measured input and output. "
            "Missing measurements leave totals unknown.</small></p><main><h2>Tasks</h2>"]
    page.extend(_details(registry, t, thread_links or {}) for t in report["tasks"])
    if not report["tasks"]:
        page.append("<p>No tasks recorded.</p>")
    page.append("<section><h2>Evaluation checks</h2>")
    page.append(_table(["Label", "Runs", "Passed", "Missing evidence"],
                       [[_text(k), _text(v["runs"]), _text(v["passed"]), _text(v["missing"]["success"])]
                        for k, v in report["evals"]["labels"].items()]))
    page.append("</section></main></body></html>")
    return "".join(page)


def generate(registry, *, database=None, thread_links=None):
    content = render(registry, database=database, thread_links=thread_links)
    registry.check_storage()
    folder = private_dir(registry.root / "dashboard")
    path = folder / f"{uuid4().hex}.html"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600),
                   "w", encoding="utf-8") as stream:
        stream.write(content)
    return dict(path=str(path))
