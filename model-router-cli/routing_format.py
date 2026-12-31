"""Human-readable terminal formatting for `model-router`, grouped by agent purpose."""
import os
import sys

SECTIONS = (
    ("Writers — implementation & fixes (scoped-write)", ("implementer", "fixer")),
    ("Writers — documentation (scoped-write)", ("docs",)),
    ("Bootstrap — repo discovery & checks (read-only)", ("bootstrap",)),
    ("Research — architecture & planning context (read-only)", ("research",)),
    ("Critical Reviews — zero-tool JSON audit (plan)", ("plan-review", "testing", "implementation", "quality")),
    ("Fast Reviews — zero-tool JSON audit (plan)", ("documentation", "simplification", "smells")),
    ("External Review — independent deep audit (plan)", ("external-review",)),
)

PURPOSE_LABELS = (
    ("writer", "Writers (implementer, fixer)"),
    ("docs", "Docs writer (docs)"),
    ("bootstrap", "Bootstrap (repo checks & discovery)"),
    ("research", "Research (architecture & planning context)"),
    ("critical", "Critical Reviews (plan/testing/impl/quality)"),
    ("fast", "Fast Reviews (documentation/simplification/smells)"),
    ("external", "External Review (external-review)"),
)


def use_color(mode="auto", stream=None):
    if mode == "always":
        return True
    if mode == "never":
        return False
    if os.environ.get("NO_COLOR") is not None or os.environ.get("TERM") == "dumb":
        return False
    if os.environ.get("FORCE_COLOR") not in (None, "", "0"):
        return True
    target = stream or sys.stdout
    return hasattr(target, "isatty") and target.isatty()


class Palette:
    def __init__(self, enabled):
        self.enabled = enabled

    def _wrap(self, code, text):
        return f"\033[{code}m{text}\033[0m" if self.enabled else str(text)

    def bold(self, text): return self._wrap("1", text)
    def dim(self, text): return self._wrap("2", text)
    def title(self, text): return self._wrap("1;36", text)
    def section(self, text): return self._wrap("1;35", text)
    def ok(self, text): return self._wrap("1;32", text)
    def good(self, text): return self._wrap("32", text)
    def warn(self, text): return self._wrap("33", text)
    def warn_bold(self, text): return self._wrap("1;33", text)
    def err(self, text): return self._wrap("1;31", text)
    def accent(self, text): return self._wrap("36", text)
    def model(self, text): return self._wrap("1;32", text)
    def fallback(self, text): return self._wrap("36", text)

    def privacy(self, tier):
        if tier in ("direct", "tee"):
            return self.good(tier)
        return self.warn(tier)

    def target_padded(self, text, width, style):
        pad = " " * max(0, width - len(text))
        return style(text) + pad


def _tok(n):
    if n is None:
        return "-"
    if n >= 1_000_000 and n % 100_000 == 0:
        return f"{n / 1_000_000:.1f}M" if n % 1_000_000 else f"{n // 1_000_000}M"
    return f"{n // 1000}K" if n >= 1000 else str(n)


def _compact_badge(comp, c):
    if not comp:
        return ""
    if comp.get("mode") == "single-shot":
        return c.dim("single-shot (12-25K packet)")
    cliff = f" · cliff {_tok(comp['priceCliff'])}" if comp.get("priceCliff") else ""
    return f"{c.accent(_tok(comp['target']))}/{c.warn(_tok(comp['hard']))}{c.dim(cliff)}"


def _warnings(lines, warnings, c):
    if warnings:
        lines.append("")
        lines.append(c.warn_bold("Warnings:"))
        for item in warnings:
            lines.append(f"  {c.warn('!')} {c.warn(item)}")


def _format_scan(data, c):
    verified = c.ok("yes") if data["verified"] else c.warn("no (checked by T3 at dispatch)")
    parent_badge = c.ok("[OK]") if data["parent"]["available"] else c.err("[MISSING]")
    cfg_mode = c.good(data["globalRouting"]) if data["globalRouting"] == "custom" else c.dim(data["globalRouting"])
    lines = [
        f"{c.title('T3 Providers')}  {c.dim('(')}source: {c.bold(data['source'])} · options verified: {verified}{c.dim(')')}",
        f"{c.dim('Global config:')} {c.accent(data['config'])}  ({cfg_mode})",
        f"{c.dim('Parent:')}        {c.bold(data['parent']['required'])}  {parent_badge}",
        "",
        c.section("Enabled providers:"),
    ]
    enabled = [p for p in data["providers"] if p["usable"]]
    disabled = [p for p in data["providers"] if not p["usable"]]
    for p in enabled:
        models = p["models"]
        if len(models) <= 6:
            summary = ", ".join(c.good(m["id"]) for m in models) or c.dim("none")
        else:
            counts = {}
            for m in models:
                counts[m["privacy"]] = counts.get(m["privacy"], 0) + 1
            parts = [f"{c.privacy(k)}: {c.bold(counts[k])}" for k in ("direct", "tee", "routed", "free") if counts.get(k)]
            summary = " · ".join(parts)
        pid = f"{p['id']:<14}"
        count = f"{len(models):>2} known"
        lines.append(f"  {c.bold(pid)} {c.accent(count)}  {summary}")
    if not enabled:
        lines.append(c.dim("  (none)"))
    if disabled:
        lines.append("")
        lines.append(c.dim("Disabled / unavailable:"))
        for p in disabled:
            pid = f"{p['id']:<22}"
            lines.append(f"  {c.dim(pid)} {c.dim(p['reason'])}")
    top = data.get("topByPurpose") or {}
    if top:
        lines.append("")
        lines.append(c.section("Top available models by agent purpose:"))
        for key, title in PURPOSE_LABELS:
            items = top.get(key) or []
            if items:
                rendered = ", ".join(c.model(item) if idx == 0 else c.dim(item) for idx, item in enumerate(items))
            else:
                rendered = c.dim("(none)")
            lines.append(f"  {c.bold(f'{title:<50}')} {rendered}")
    _warnings(lines, data.get("warnings"), c)
    lines.extend([
        "",
        c.dim("Next:"),
        f"  {c.accent('./model-router-cli/model-router recommend --goal balanced')}",
        f"  {c.accent('./model-router-cli/model-router show')}",
    ])
    return "\n".join(lines)


def _format_recommend(data, c):
    parent_badge = c.ok("[OK]") if data["parent"]["available"] else c.err("[MISSING]")
    privacy = c.good("private (direct + TEE)") if data["private"] else c.accent("standard")
    parent_comp = (data.get("compaction") or {}).get("parent")
    parent_tail = f"  {c.dim('compact:')} {_compact_badge(parent_comp, c)}" if parent_comp else ""
    lines = [
        (f"{c.title('Recommendation')}  (goal: {c.bold(data['goal'])} · mode: {privacy} · "
         f"basis: {c.dim(data['basis'])} · source: {c.bold(data['source'])})"),
        f"{c.dim('Parent (fixed):')} {c.bold(data['parent']['required'])}  {parent_badge}{parent_tail}",
    ]
    roles = data["roles"]
    for heading, group in SECTIONS:
        present = [r for r in group if r in roles]
        if not present:
            continue
        lines.append("")
        lines.append(c.section(f"{heading}:"))
        buckets = []
        for role in present:
            info = roles[role]
            sig = (info["primary"], info.get("fallback"))
            if buckets and buckets[-1][0] == sig:
                buckets[-1][1].append(role)
            else:
                buckets.append((sig, [role], info))
        for _, names, info in buckets:
            billing = c.good(info["billing"]) if info["billing"] == "subscription" else c.warn(info["billing"])
            tag = f"{c.dim('score')} {c.bold(info['score'])} · {c.privacy(info['privacy'])} · {billing}"
            lines.append(f"  {c.bold(', '.join(names))}")
            lines.append(f"    {c.dim('primary:')}  {c.model(info['primary'])}  [{tag}]")
            if info.get("fallback"):
                lines.append(f"    {c.dim('fallback:')} {c.fallback(info['fallback'])}")
            if info.get("compaction"):
                lines.append(f"    {c.dim('compact:')}  {_compact_badge(info['compaction'], c)}  {c.dim(info['compaction']['reason'])}")
            if info.get("alternatives"):
                lines.append(f"    {c.dim('alt:')}      {c.dim(', '.join(info['alternatives'][:3]))}")
            if info.get("notes"):
                lines.append(f"    {c.dim('note:')}     {c.dim(info['notes'])}")
    _warnings(lines, data.get("warnings"), c)
    lines.append("")
    if data.get("applied"):
        applied = data["applied"]
        lines.append(
            f"{c.ok('Saved to')} {c.accent(applied['config'])}  "
            f"(profile: {c.bold(applied['profile'])} · source: {c.good(applied['routeSource'])})"
        )
    else:
        lines.append(
            f"{c.warn_bold('Preview only')} {c.dim('(not saved).')} "
            f"Run with {c.accent('--apply')} to save to {c.accent('~/.config/agentic-pipeline/routing.json')}"
        )
    return "\n".join(lines)


def _format_show(data, c):
    mode = c.ok(f"custom ({data['routeSource']})") if data["custom"] else c.dim("built-in defaults")
    meta = data.get("meta") or {}
    meta_bits = [f"{k}={c.bold(meta[k])}" for k in ("goal", "private", "basis", "updatedAt") if k in meta]
    lines = [
        f"{c.title('Global config:')} {c.accent(data['config'])}",
        f"{c.dim('Profile:')}       {c.bold(data['profile'])}  [{mode}]",
    ]
    if meta_bits:
        lines.append(f"{c.dim('Metadata:')}      {' · '.join(meta_bits)}")
    parent_comp = (data.get("compaction") or {}).get("parent")
    parent_tail = f"  {c.dim('compact:')} {_compact_badge(parent_comp, c)}" if parent_comp else ""
    lines.append(f"{c.dim('Parent:')}        {c.bold(data['parent'])}{parent_tail}")
    roles = data["roles"]
    for heading, group in SECTIONS:
        lines.append("")
        lines.append(c.section(f"{heading}:"))
        for role in group:
            spec = roles[role]
            src_badge = c.good("[global]") if spec["source"] == "global" else c.dim("[built-in]")
            primary = c.target_padded(spec["primary"], 48, c.model if spec["source"] == "global" else c.bold)
            comp = f"  {c.dim('compact:')} {_compact_badge(spec.get('compaction'), c)}" if spec.get("compaction") else ""
            fb = f"  {c.dim('-> fallback:')} {c.fallback(spec['fallback'])}" if spec.get("fallback") else ""
            lines.append(f"  {c.bold(f'{role:<16}')} {primary} {src_badge}{comp}{fb}")
    if data.get("availability"):
        lines.append("")
        lines.append(c.section("Availability check:"))
        for name, info in sorted(data["availability"].items()):
            if info["available"]:
                note = c.warn("OK (options checked at dispatch)") if info.get("optionsVerified") is False else c.ok("OK")
            else:
                note = c.err(f"UNAVAILABLE: {info.get('reason', 'unknown')}")
            lines.append(f"  {c.bold(f'{name:<34}')} {note}")
    endpoints = data.get("endpoints") or []
    rendered_ep = ", ".join(c.accent(e) for e in endpoints) if endpoints else c.dim("none")
    lines.append("")
    lines.append(f"{c.dim('Custom endpoints:')} {rendered_ep}")
    return "\n".join(lines)


def _format_set(data, c):
    lines = [f"{c.ok('Updated')} profile {c.bold(data['profile'])}"]
    if data.get("routeSource"):
        lines.append(f"{c.dim('Route source:')} {c.good(data['routeSource'])}")
        lines.append(
            f"{c.dim('Active overrides:')} {c.bold(len(data['roles']))} roles "
            f"(run {c.accent('./model-router-cli/model-router show')} to inspect)"
        )
    else:
        lines.append(c.dim("All overrides cleared (built-in defaults apply)"))
    return "\n".join(lines)


def _format_apply(data, c):
    return (
        f"{c.ok('Applied')} route profile to {c.bold(data['profile'])}\n"
        f"{c.dim('Route source:')} {c.good(data['routeSource'])}\n"
        f"{c.dim('Roles configured:')} {c.bold(len(data['roles']))} "
        f"(run {c.accent('./model-router-cli/model-router show')} to inspect)"
    )


def _format_reset(data, c):
    if data["removed"]:
        return f"{c.warn_bold('Removed')} global routing for profile {c.bold(data['profile'])} (restored built-in defaults)"
    return f"No global routing was set for profile {c.bold(data['profile'])} {c.dim('(already using built-in defaults)')}"


def _format_endpoint(action, data, c):
    if action == "list":
        if not data:
            return c.dim("No custom endpoints configured.")
        lines = [c.section("Custom endpoints:")]
        for name, rec in sorted(data.items()):
            key = f"key env: {c.accent(rec['keyEnv'])}" if rec.get("keyEnv") else c.dim("no key")
            col = f"{name:<16}"
            kind = f"{rec['kind']:<10}"
            lines.append(f"  {c.bold(col)} {c.dim(kind)} {c.accent(rec['baseURL'])}  ({key})")
            for model, hint in sorted(rec.get("models", {}).items()):
                extra = f"  [{c.dim(', '.join(f'{k}={v}' for k, v in hint.items()))}]" if hint else ""
                lines.append(f"    - {c.model(f'opencode:{name}/{model}')}{extra}")
        return "\n".join(lines)
    if action == "add":
        prefix = c.warn_bold("[DRY RUN] ") if data.get("dryRun") else c.ok("Configured ")
        rec = data["record"]
        lines = [
            f"{prefix}endpoint {c.bold(data['endpoint'])} ({c.dim(rec['kind'])}): {c.accent(rec['baseURL'])}",
            f"{c.dim('T3 targets:')} {', '.join(c.model(m) for m in data['t3Models'])}",
        ]
        if rec.get("keyEnv"):
            status = c.ok("set in current shell") if data["keyPresent"] else c.warn_bold("NOT set in current shell")
            lines.append(f"{c.dim('API key env:')} {c.accent(rec['keyEnv'])} ({status})")
        lines.append("")
        lines.append(c.dim("Next:"))
        for step in data.get("next", []):
            lines.append(f"  - {step}")
        return "\n".join(lines)
    if action == "check":
        missing = c.err(", ".join(data["missing"])) if data["missing"] else c.ok("none")
        return (
            f"{c.dim('Endpoint reachable:')} {c.ok('yes')} (listed {c.bold(data['listed'])} models)\n"
            f"{c.dim('Configured:')} {', '.join(c.model(m) for m in data['configured'])}\n"
            f"{c.dim('Missing:')}    {missing}"
        )
    if action == "remove":
        lines = [f"{c.warn_bold('Removed')} endpoint {c.bold(data['removed'])}"]
        if data.get("profilesStillRouting"):
            lines.append(f"{c.warn('Profiles still referencing it:')} {', '.join(c.bold(p) for p in data['profilesStillRouting'])}")
            lines.append(f"{c.dim('Hint:')} {data['hint']}")
        return "\n".join(lines)
    return str(data)


def _format_compact(action, data, c):
    if action == "show":
        comp = data["compaction"]
        parent = comp["parent"]
        lines = [
            f"{c.title('Auto-Compaction Policy')}  (profile: {c.bold(data['profile'])})",
            f"{c.dim('Global config:')} {c.accent(data['config'])}",
            "",
            c.section("Parent coordinator (enforced by `agentic-pipeline next`):"),
            f"  {c.bold('parent          ')} {c.target_padded(parent['model'], 42, c.model)} {_compact_badge(parent, c)}",
            f"    {c.dim(parent['reason'])}",
        ]
        for heading, group in SECTIONS:
            lines.append("")
            lines.append(c.section(f"{heading}:"))
            for role in group:
                entry = comp["roles"][role]
                col = f"{role:<16}"
                lines.append(f"  {c.bold(col)} {c.target_padded(entry['model'], 42, c.accent)} {_compact_badge(entry, c)}")
                lines.append(f"    {c.dim(entry['reason'])}")
        host = data["host"]
        t3_idle = host["t3Code"]["idleCompaction"] or "unset"
        oc = host["opencode"]["compaction"]
        oc_text = c.ok(str(oc)) if oc else c.dim("not configured")
        lines.extend([
            "",
            c.section("Host integration (T3 Code & OpenCode):"),
            f"  {c.bold('T3 Code idleCompaction:')} {c.accent(t3_idle)}  {c.dim('(global thread idle setting)')}",
            f"  {c.bold('T3 Code per-model cap:')}  {c.warn('not exposed by T3 Code')}  {c.dim('-> enforced via `agentic-pipeline next`')}",
            f"  {c.bold('OpenCode compaction:')}    {oc_text}  {c.dim('(' + host['opencode']['config'] + ')')}",
        ])
        return "\n".join(lines)
    if action == "set":
        lines = [
            f"{c.ok('Updated compaction')} for {c.bold(', '.join(data['updated']))} (profile: {c.bold(data['profile'])})",
            f"  target: {c.accent(_tok(data['target']))} · hard: {c.warn(_tok(data['hard']))}",
        ]
        _warnings(lines, data.get("warnings"), c)
        return "\n".join(lines)
    prefix = c.warn_bold("[DRY RUN] ") if data.get("dryRun") else c.ok("Updated ")
    return f"{prefix}{c.accent(data['opencode'])}: compaction = {c.bold(data['compaction'])}"


def render(action, data, sub_action=None, *, color="auto"):
    palette = Palette(use_color(color))
    if action == "scan":
        return _format_scan(data, palette)
    if action == "recommend":
        return _format_recommend(data, palette)
    if action == "show":
        return _format_show(data, palette)
    if action == "set":
        return _format_set(data, palette)
    if action == "apply":
        return _format_apply(data, palette)
    if action == "reset":
        return _format_reset(data, palette)
    if action == "endpoint":
        return _format_endpoint(sub_action, data, palette)
    if action == "compact":
        return _format_compact(sub_action, data, palette)
    return str(data)


def format_error(message, *, color="auto"):
    palette = Palette(use_color(color, stream=sys.stderr))
    return f"{palette.err('Error:')} {message}"
