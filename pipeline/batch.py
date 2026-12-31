"""Select a contiguous, conflict-free prefix of the remaining T3 plan."""
from pathlib import Path
import re
from typing import NamedTuple
import unicodedata

from .privacy import sensitive_name

MAX_WRITERS = 3

HEADER = re.compile(r"^### (?:Task|Iteration) (\d+)\b.*$", re.M)
CHECKBOX = re.compile(r"^\s*[-*] \[([ xX])\]", re.M)
FILE = re.compile(r"-\s+(?:Create|Modify|Delete|Test|Create / Modify):\s*(`[^`]+`(?:\s*,\s*`[^`]+`)*)", re.I)
EFFECT = re.compile(r"-\s+(Read|Resources):\s*(`[^`]+`(?:\s*,\s*`[^`]+`)*)", re.I)
DECLARATION = re.compile(r"^[-*]\s+(?:Create|Modify|Delete|Test|Create / Modify|Read|Resources)\s*:", re.I)
BARRIER = re.compile(r"fails until|needs? task|requires? task|after task|depends on|shared (?:state|artifact|database|file)|"
                     r"\bserial(?:ly)?\b|^\s*[-*]\s+(?:Create|Modify|Delete|Test):", re.I | re.M)


class Section(NamedTuple):
    number: int
    title: str
    body: str
    checks: list[str]


def _prose(text):
    """Exclude fenced examples, including shorter fences nested inside a longer one."""
    fence = None
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if fence:
            if len(stripped) >= len(fence) and not stripped.strip(fence[0]):
                fence = None
        elif match := re.fullmatch(r"(`{3,})[^`]*|(~{3,}).*", stripped):
            fence = match[1] or match[2]
        else:
            yield line


def sections(text):
    text = "".join(_prose(text))
    headers = list(HEADER.finditer(text))
    numbers = [int(m[1]) for m in headers]
    if not numbers or len(set(numbers)) != len(numbers) or min(numbers) < 1:
        raise ValueError("expected unique numbered task sections")
    result = []
    for i, header in enumerate(headers):
        end = headers[i+1].start() if i+1 < len(headers) else len(text)
        body = text[header.end():end]
        result.append(Section(numbers[i], header[0][4:], body, CHECKBOX.findall(body)))
    return result


def valid_path(root, name, *, directory=False):
    """Reject aliases and non-file scopes in plans and direct requests."""
    if (not re.fullmatch(r"[\w./+@-]+", name) or Path(name).is_absolute()
            or any(p.casefold() in ("", ".", "..", ".git") for p in name.split("/"))):
        return False
    path = root / name
    try:
        if path.resolve() != path or path.is_symlink():
            return False
        parent = path.parent
        while parent != root and not parent.exists():
            parent = parent.parent
        return parent.is_dir() and (not path.exists() or (directory and path.is_dir())
                                    or (path.is_file() and path.stat().st_nlink == 1))
    except (OSError, RuntimeError):
        return False


def _resource(root, value):
    """Build, generator and lock paths are also exclusive filesystem effects."""
    kind, sep, name = value.partition(":")
    if not sep:
        kind, name = "resource", value
    kind = kind.casefold()
    if kind in ("build", "generator", "lock"):
        if valid_path(root, name, directory=True) and not any(sensitive_name(p) for p in Path(name).parts):
            return kind + ":" + name
    elif kind == "port":
        if re.fullmatch(r"[1-9][0-9]{0,4}", name) and int(name) <= 65535:
            return "port:" + name
    elif kind in ("resource", "db") and re.fullmatch(r"[\w@+-][\w.@+-]*", name):
        return kind + ":" + name.casefold()
    raise ValueError("invalid exclusive resource")


def _file_block(root, lines):
    """Extract only the leading Files block, independently of serial barriers."""
    if not lines or lines[0] not in ("**Files:**", "Files:", "**Files**:"):
        return [], {}, 0
    files = []
    i = 1
    reads, resources = [], []
    while i < len(lines):
        if match := FILE.fullmatch(lines[i]):
            files.extend(re.findall(r"`([^`]+)`", match[1]))
        elif match := EFFECT.fullmatch(lines[i]):
            names = re.findall(r"`([^`]+)`", match[2])
            if match[1].lower() == "read":
                reads.extend(names)
            else:
                resources.extend(_resource(root, name) for name in names)
        else:
            break
        i += 1
    if (any(not valid_path(root, name, directory=True) or any(sensitive_name(p) for p in Path(name).parts)
            for name in reads) or _conflict(reads, set()) or _conflict(resources, set())):
        raise ValueError("ambiguous or invalid read/resource scope")
    effects = dict(reads=sorted(reads), resources=sorted(resources))
    return (files if all(valid_path(root, name) for name in files) else []), effects, i


def _scope(root, body):
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    files, effects, i = _file_block(root, lines)
    return files, effects, lines[i:]


def _parallel(lines):
    i = 0
    group = None
    while i < len(lines) and not CHECKBOX.match(lines[i]):
        line = lines[i]
        if re.fullmatch(r"Parallel group: [\w.-]+", line) and group is None:
            group = line.split()[-1]
            if group.lower() in ("none", "-"):
                return None, False
        elif not line.startswith("Depends on:") and (
                not line.startswith("Constraints:") or BARRIER.search(line)):
            return None, False
        i += 1
    rest = "\n".join(lines[i:])
    if BARRIER.search(rest) or re.search(r"(?im)^(?:Depends on|Parallel group|\**Files):", rest):
        return None, False
    return group, True


def _conflict(files, previous):
    for name in files:
        key = unicodedata.normalize("NFC", name.casefold())
        if any(key == p or key.startswith(p + "/") or p.startswith(key + "/") for p in previous):
            return True
        previous.add(key)
    return False


def overlap(left, right):
    """Compare effects across members, allowing shared reads and local read-modify-write."""
    def writes(item):
        return item["files"] + [r.split(":", 1)[1] for r in item["resources"]
                                if r.startswith(("build:", "generator:", "lock:"))]

    def intersects(first, second):
        keys = {unicodedata.normalize("NFC", p.casefold()) for p in first}
        return any(_conflict([p], keys.copy()) for p in second)

    if intersects(left["resources"], right["resources"]):
        return "exclusive resource"
    if intersects(writes(left), writes(right)):
        return "write conflict"
    if intersects(writes(left), right["reads"]) or intersects(writes(right), left["reads"]):
        return "read/write conflict"
    return None


def accepted_positions(items):
    """Do not replay a partially recorded acceptance or guess between duplicate positions."""
    positions, accepted = set(), set()
    for item in items:
        number = item["position"]
        if (number in positions or (item["status"] == "accepted") != (item["accepted_at"] is not None)):
            raise ValueError("inconsistent work item acceptance")
        positions.add(number)
        if item["status"] == "accepted":
            accepted.add(number)
    return accepted


def select(root: Path, text: str, *, accepted=()) -> list[dict]:
    return select_sections(root, sections(text), accepted=accepted)


def _dependencies(body, completed):
    deps = re.findall(r"(?im)^\s*Depends on:[ \t]*(.*)$", body)
    if not deps:
        return False
    value = deps[0].strip().lower()
    if len(deps) == 1 and (value == "none" or (
            re.fullmatch(r"\d+(?:\s*,\s*\d+)*", value)
            and {int(v) for v in value.split(",")} <= completed)):
        return True
    return None


def unfinished(root, plan):
    """Check the entire plan in execution order, independent of parallel batch limits."""
    for section, (files, _, _) in _unfinished(root, plan):
        yield section, files


def _unfinished(root, plan):
    if not root.is_dir():
        raise ValueError("missing workspace")
    previous = set()
    for section in plan:
        if not section.checks:
            raise ValueError("expected plan checkboxes")
        if " " in section.checks:
            if _dependencies(section.body, previous) is None:
                raise ValueError(f"Task {section.number} has unresolved or invalid dependencies")
            scope = _scope(root, section.body)
            files, _, rest = scope
            if not files or any(DECLARATION.match(line) for line in rest):
                raise ValueError(f"Task {section.number} needs a valid Files block")
            yield section, scope
        previous.add(section.number)


def planned(root, text, accepted):
    """Validate the entire remaining plan before exposing any ready prefix."""
    plan = sections(text)
    pending = {section.number: scope for section, scope in _unfinished(root, plan)}
    completed = set(accepted) | {s.number for s in plan if s.number not in pending}
    result = []
    for index, section in enumerate(plan):
        if section.number not in pending:
            continue
        files, effects, rest = pending[section.number]
        group, parallel = _parallel(rest)
        deps = _dependencies(section.body, completed)
        metadata = section.body[:CHECKBOX.search(section.body).start()]
        if (len(re.findall(r"(?im)^\s*Parallel group:", metadata)) > 1
                or re.search(r"(?im)^\s*(?:depends on|parallel group)\s+:", metadata)
                or re.search(r"(?im)^\s*Parallel group:(?! [\w.-]+\s*$)", metadata)
                or _conflict(files, set()) or any(sensitive_name(p) for name in files for p in Path(name).parts)
                or re.search(r"(?im)^\s*(?:-\s*)?(?:read|resources|depends on|parallel group)\s*:",
                             section.body[CHECKBOX.search(section.body).end():])):
            raise ValueError(f"Task {section.number} has ambiguous scope or metadata")
        # The acceptance path reconstructs the same contiguous prefix. A section
        # completed in the original plan has no work_items row to mark its boundary.
        boundary = index > 0 and plan[index - 1].number not in pending
        result.append(dict(number=section.number, files=sorted(files), group=group, ready=deps is not None,
                           parallel=bool(parallel and (deps or group)), boundary_before=boundary, **effects))
    return result


def select_sections(root, plan, *, accepted=()):
    """Return at most three tasks. Unknown scopes are strictly serial."""
    if not root.is_dir():
        raise ValueError("missing workspace")
    root = root.resolve()
    completed, used, batch, members = set(), set(), [], []
    for number, _, body, checks in plan:
        if number in accepted or (checks and " " not in checks):
            if batch:
                break
            completed.add(number)
            continue
        deps = _dependencies(body, completed)
        if deps is None:
            if batch:
                break
            raise ValueError(f"Task {number} has unresolved or invalid dependencies")
        files, effects, rest = _scope(root, body)
        group, parallel = _parallel(rest)
        member = dict(files=files, **effects)
        safe = parallel and bool(files and checks and (deps or group)) and not _conflict(files, used)
        if batch and (not safe or batch[0]["group"] != group or any(overlap(member, p) for p in members)):
            break
        batch.append(dict(number=number, files=files, group=group,
                          **{key: values for key, values in effects.items() if values}))
        members.append(member)
        if not safe or len(batch) == MAX_WRITERS:
            break
    return batch
