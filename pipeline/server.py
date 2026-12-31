"""Local dashboard. Only explicitly configured, private registry snapshots are visible."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import sqlite3
import stat

from . import analytics, guidance, web_ui
from .privacy import safe_json, unique_fields


def settings(path):
    if not path:
        return {}, {}
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or info.st_size > 65536):
        raise ValueError("expected a private dashboard config (chmod 600)")
    config = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    if not isinstance(config, dict) or config.keys() - {"homes", "rates"}:
        raise ValueError("invalid dashboard config")
    homes, rates = config.get("homes", {}), config.get("rates", {})
    if not isinstance(homes, dict) or not isinstance(rates, dict):
        raise ValueError("expected named homes and model rates")
    for label, value in homes.items():
        if (not label or label == "default" or not isinstance(value, str)
                or not Path(value).is_absolute() or ".." in Path(value).parts):
            raise ValueError("expected named absolute registry homes")
    for rate in rates.values():
        if (not isinstance(rate, dict) or set(rate) not in ({"input", "output"}, {"input", "output", "cached"})
                or any(type(x) not in (float, int) or not math.isfinite(x) or x < 0 for x in rate.values())):
            raise ValueError("invalid model rates per million tokens")
    return homes, rates


def measurement(row, rates):
    """Keep estimates separate. Never bill by requested model or count cached input twice."""
    models = row["usage_models"]
    model = row.get("executed_model")
    if models:
        model = models[0] if len(models) == 1 and model in (None, models[0]) else None
    inputs, outputs, cached = row["input_tokens"], row["output_tokens"], row["cached_tokens"]
    rate = rates.get(model)
    estimate = None
    if row["cost"] is None and rate and inputs is not None and outputs is not None:
        if "cached" not in rate:
            estimate = (inputs * rate["input"] + outputs * rate["output"]) / 1e6
        elif cached is not None and 0 <= cached <= inputs:
            estimate = ((inputs - cached) * rate["input"] + cached * rate["cached"]
                        + outputs * rate["output"]) / 1e6
    return dict(role=row.get("role", "parent"), status=row.get("status"), model=model,
                requested=row.get("requested_model"), input=inputs, output=outputs,
                cost=row["cost"], estimate=estimate, seconds=row["duration_s"])


def project_tasks(view, label, rates):
    steps = {}
    for task, name, status in view.db.execute("SELECT task_id,name,status FROM steps ORDER BY rowid"):
        steps.setdefault(task, []).append([name, status])
    for task in analytics.stats(view, stored_only=True)["tasks"]:
        ops = task["operations"]
        yield dict(source=label, id=task["task_id"], project=task["project"], title=task["title"],
                   updated=task["updated_at"], status=task["status"], stalled=task["stalled"],
                   steps=steps.get(task["task_id"], []), writers=ops["writers"]["peak"],
                   reviewers=ops["reviewers"]["peak"], blockers=task["blockers"],
                   runs=[measurement(row, rates) for row in task["parents"] + task["agents"]])


def snapshot(home, profile, config=None):
    extra, rates = settings(config)
    tasks, errors, seen = [], [], set()
    for label, root in {"default": home, **extra}.items():
        path = Path(root).expanduser().absolute()
        try:
            if label == "default" and not (path / profile / "registry/registry.sqlite3").exists():
                continue
            if any((folder / ".git").exists() for folder in (path, *path.parents)):
                raise ValueError("registry inside checkout")
            with guidance.readonly(path, profile) as view:
                identity = view.path.stat()
                key = identity.st_dev, identity.st_ino
                if key in seen:
                    continue
                rows = list(project_tasks(view, label, rates))
            seen.add(key)
            tasks.extend(rows)
        except (OSError, ValueError, sqlite3.Error, RuntimeError, KeyError, TypeError, OverflowError):
            errors.append(label)
    tasks.sort(key=lambda t: t["updated"] or 0, reverse=True)
    return dict(profile=profile, tasks=tasks, unavailable=errors)


class Handler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, *args):
        pass  # No request paths, headers or task data in logs.

    def reply(self, status, mime, text):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; "
                         "style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        host = f"127.0.0.1:{self.server.server_port}"
        if self.headers.get_all("Host") != [host]:
            return self.reply(403, "text/plain", "Forbidden")
        if self.path == "/api":
            if (self.headers.get("X-Pipeline") != "dashboard"
                    or self.headers.get("Origin", "http://" + host) != "http://" + host
                    or self.headers.get("Sec-Fetch-Site") not in (None, "none", "same-origin")):
                return self.reply(403, "text/plain", "Forbidden")
            try:
                data = safe_json(self.server.report())
            except (ValueError, OSError, TypeError, OverflowError):
                return self.reply(503, "application/json", '{"error":"Dashboard unavailable"}')
            return self.reply(200, "application/json", data)
        if self.path == "/health":
            return self.reply(200, "text/plain", f"agentic-pipeline {os.getpid()}")
        if self.path in web_ui.ASSETS:
            return self.reply(200, *web_ui.ASSETS[self.path])
        return self.reply(404, "text/plain", "Not found")


def create(home, profile, port, config=None):
    if not 0 <= port <= 65535:
        raise ValueError("invalid dashboard port")
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.report = lambda: snapshot(home, profile, config)
    return httpd


def serve(home, profile, port, config):
    with create(home, profile, port, config) as httpd:
        print(safe_json(dict(url=f"http://127.0.0.1:{httpd.server_port}/")), flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            return dict(stopped=True)
