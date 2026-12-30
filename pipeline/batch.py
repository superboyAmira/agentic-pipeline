"""Select a contiguous, conflict-free prefix of the remaining T3 plan."""
from pathlib import Path
import re
from typing import NamedTuple
import unicodedata

HEADER = re.compile(r"^### (?:Task|Iteration) (\d+)\b.*$", re.M)
CHECKBOX = re.compile(r"^\s*[-*] \[([ xX])\]", re.M)
FILE = re.compile(r"-\s+(?:Create|Modify|Delete|Test|Create / Modify):\s*(`[^`]+`(?:\s*,\s*`[^`]+`)*)", re.I)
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


def valid_path(root, name):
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
        return parent.is_dir() and (not path.exists() or (path.is_file() and path.stat().st_nlink == 1))
    except (OSError, RuntimeError):
        return False


def _file_block(root, lines):
    """Extract only the leading Files block, independently of serial barriers."""
    if not lines or lines[0] not in ("**Files:**", "Files:", "**Files**:"):
        return [], 0
    files = []
    i = 1
    while i < len(lines) and (match := FILE.fullmatch(lines[i])):
        files.extend(re.findall(r"`([^`]+)`", match[1]))
        i += 1
    return (files if all(valid_path(root, name) for name in files) else []), i


def _scope(root, body):
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    files, i = _file_block(root, lines)
    group = None
    while i < len(lines) and not CHECKBOX.match(lines[i]):
        line = lines[i]
        if re.fullmatch(r"Parallel group: [\w.-]+", line) and group is None:
            group = line.split()[-1]
            if group.lower() in ("none", "-"):
                return files, None, False
        elif not line.startswith("Depends on:") and (
                not line.startswith("Constraints:") or BARRIER.search(line)):
            return files, None, False
        i += 1
    rest = "\n".join(lines[i:])
    if BARRIER.search(rest) or re.search(r"(?im)^(?:Depends on|Parallel group|\**Files):", rest):
        return files, None, False
    return files, group, True


def _conflict(files, previous):
    for name in files:
        key = unicodedata.normalize("NFC", name.casefold())
        if any(key == p or key.startswith(p + "/") or p.startswith(key + "/") for p in previous):
            return True
        previous.add(key)
    return False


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
    if not root.is_dir():
        raise ValueError("missing workspace")
    previous = set()
    for section in plan:
        if not section.checks:
            raise ValueError("expected plan checkboxes")
        if " " in section.checks:
            if _dependencies(section.body, previous) is None:
                raise ValueError(f"Task {section.number} has unresolved or invalid dependencies")
            lines = [line.strip() for line in section.body.splitlines() if line.strip()]
            files, end = _file_block(root, lines)
            if not files or any(re.match(r"^[-*]\s+(?:Create|Modify|Delete|Test|Create / Modify)\s*:", line, re.I)
                                for line in lines[end:]):
                raise ValueError(f"Task {section.number} needs a valid Files block")
            yield section, files
        previous.add(section.number)


def select_sections(root, plan, *, accepted=()):
    """Return at most three tasks. Unknown scopes are strictly serial."""
    if not root.is_dir():
        raise ValueError("missing workspace")
    root = root.resolve()
    completed, used, batch = set(), set(), []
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
        files, group, parallel = _scope(root, body)
        safe = parallel and bool(files and checks and (deps or group)) and not _conflict(files, used)
        if batch and (not safe or batch[0]["group"] != group):
            break
        batch.append(dict(number=number, files=files, group=group))
        if not safe or len(batch) == 3:
            break
    return batch
