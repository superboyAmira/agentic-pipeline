"""Bounded selection of tracked context for packet-only reviewers."""
from pathlib import Path
import re

from . import workspace
from .privacy import safe_json


_ORDER = {
    "completeness": ("entry", "test", "code", "docs"),
    "scope": ("code", "entry", "docs", "test"),
    "testing": ("test", "code", "entry", "docs"),
    "implementation": ("entry", "code", "test", "docs"),
    "documentation": ("docs", "entry", "code", "test"),
    "quality": ("code", "test", "entry", "docs"),
    "simplification": ("code", "entry", "test", "docs"),
    "smells": ("code", "test", "entry", "docs"),
    "external-review": ("entry", "code", "test", "docs"),
}
_NAMES = re.compile(r"[\w./+@-]+")
# Shared by git grep -E and the excerpt anchor. Use literal spaces and tabs
# so both engines recognize the same declarations, including Go receivers.
_DEFINITION = "[ \t]*((async[ \t]+)?def|class|fn|function|func([ \t]+\\([^)]*\\))?|interface|type)[ \t]+"
_SYMBOL = re.compile(r"^[-+ ]" + _DEFINITION + r"(?P<name>[a-zA-Z_]\w{0,95})\b")
_CALL = re.compile(r"\b([a-zA-Z_]\w{1,95})[ \t]*\(")
_KEYWORDS = {"async", "case", "catch", "class", "def", "elif", "else", "fn", "for", "func", "function",
             "if", "interface", "return", "switch", "type", "while", "with", "yield"}
_QUOTED = re.compile(r"`((?:[a-zA-Z_]\w*\.)*[a-zA-Z_]\w{1,95})`")


def _kind(path):
    name = path.name.lower()
    directories = {p.lower() for p in path.parts[:-1]}
    if directories & {"test", "tests", "spec", "specs", "__tests__"} or re.search(r"(^test_|[._-](test|spec)\.)", name):
        return "test"
    if path.suffix.lower() in (".md", ".rst", ".txt", ".adoc") or directories & {"doc", "docs", "man"}:
        return "docs"
    if (directories & {"bin", "cmd", "api", "contract", "contracts", "schemas", "public"}
            or re.search(r"^(?:__main__|main|cli|api|schema|routes|openapi)(?:\.|$)", name)):
        return "entry"
    return "code"


def _stem(path):
    name = re.sub(r"^test_", "", path.stem.lower())
    return re.sub(r"[._-](?:test|spec)$", "", name)


def _matching_files(root, head, *flags):
    listing = workspace._git(root, "grep", "--no-textconv", "-I", "-l", "-z",
                             *flags, head, "--", absent=(1,))
    prefix = head.encode() + b":"
    return {record[len(prefix):] for record in listing.split(b"\0") if record.startswith(prefix)}


def _terms(diff, prose, named, stems):
    """Prioritize explicit identifiers and added calls within the shared grep budget."""
    explicit = set(_CALL.findall(prose)) - _KEYWORDS
    explicit.update(word.split(".")[-1] for word in _QUOTED.findall(prose) if word not in named)
    calls = set()
    fallback = {s for s in stems if 4 <= len(s) <= 96 and s.isidentifier()}
    for line in diff.splitlines():
        match = _SYMBOL.match(line)
        if match and len(match["name"]) >= 4:
            fallback.add(match["name"])
        if line.startswith("+"):
            calls.update(_CALL.findall(line, match.end() if match else 0))
    targets = (sorted(explicit) + sorted(calls - explicit - _KEYWORDS))[:24]
    return targets, (targets + sorted(fallback - set(targets)))[:24]


def _excerpt(name, source, anchor, expanded):
    lines = source.splitlines(keepends=True)
    if not lines:
        return None
    center = next((i for i, line in enumerate(lines) if anchor and anchor.search(line)), 0)
    radius = 42 if expanded else 16
    first, last = max(0, center - radius // 2), min(len(lines), center + radius + 1)
    limit = 3600 if expanded else 2000
    while last > first:
        entry = dict(path=name, first=first + 1, last=last, text="".join(lines[first:last]))
        if len(safe_json(entry).encode()) <= limit:
            return entry
        if last - center > max(1, center - first):
            last -= 1
        elif first < center:
            first += 1
        else:
            break
    return None


def select(root, before, parts, role, lens, tree, expanded, *, allowed, read):
    """Rank references, neighboring code and role-specific supporting material."""
    head = before["head"]
    listing = workspace._git(root, "ls-tree", "-rz", "--full-tree", head)
    prose = parts.get("plan", "") + "\n" + parts["requirements"]["goal"]
    mentioned = {name.removeprefix("./") for name in _NAMES.findall(prose)}
    plan_review = "files" not in parts
    missing = False
    entries = {}
    for record in listing.split(b"\0")[:-1]:
        meta, raw = record.split(b"\t", 1)
        name = raw.decode("utf-8", errors="replace")
        if "\ufffd" not in name and allowed(name):
            entries[name] = (meta, raw)
        elif plan_review and name in mentioned:
            missing = True
    changed = set(parts.get("files", ()))
    named = mentioned & entries.keys()
    required = named if plan_review else set()
    anchors = [Path(name) for name in sorted(changed | named)[:64]]
    stems = {_stem(path) for path in anchors}
    parents = {path.parent for path in anchors} - {Path(".")}
    targets, terms = _terms(parts.get("diff", ""), prose, named, stems)
    flags = [flag for name in terms for flag in ("-e", name)]
    references = _matching_files(root, head, "-i", "-w", "-F", *flags) if terms else set()
    anchor = re.compile(r"\b(?:" + "|".join(map(re.escape, terms)) + r")\b", re.I) if terms else None
    definition, definitions = None, set()
    if targets:
        definition = re.compile("^" + _DEFINITION + "(" + "|".join(targets) + ")([^a-zA-Z0-9_]|$)")
        definitions = _matching_files(root, head, "-E", "-e", definition.pattern)
    order = _ORDER[lens or role]
    ranked = []
    for name, (meta, raw) in entries.items():
        if name in changed:
            continue  # The comparison supplies the changed source.
        path = Path(name)
        kind = _kind(path)
        relation = max(9 if name in named else 0, 6 if raw in references else 0,
                       5 if _stem(path) in stems else 0, 3 if path.parent in parents else 0)
        if not relation and anchors and (kind == "entry" or kind == "docs" and path.stem.lower() == "readme"):
            relation = 1
        if relation:
            rank = 2 * relation + 3 * (4 - order.index(kind))
            ranked.append((name not in required, raw not in definitions, -rank, name, meta))

    excerpts = []
    snapshot = dict(tree)
    limit = 10 if expanded else 5
    for _optional, incidental, _rank, name, meta in sorted(ranked)[:2 * limit]:
        try:
            source = read(root, name, meta, snapshot.get(name))
            entry = _excerpt(name, source, anchor if incidental else definition, expanded)
        except ValueError:
            entry = None
        if entry is not None:
            excerpts.append(entry)
            if len(excerpts) == limit:
                break
    return excerpts, missing, required
