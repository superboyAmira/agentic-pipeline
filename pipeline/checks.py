"""Run caller-validated checks and return review evidence for external storage."""
from fnmatch import fnmatchcase
import hashlib
import math
import os
from pathlib import Path
import re
import select
import selectors
import shutil
import signal
import subprocess
import time

from . import policy
from .privacy import REDACTED, redact, redact_output, sensitive_name
from .workspace import git_environment


_OUTPUT_BYTES = 16384
_FAILURE = re.compile(r"\b(?:FAIL(?:ED|URES)?|AssertionError|error(?:\[E\d+\])?:)|\.\w+:\d+:|^E\s|[✖✕✗]", re.I)


def _hints(text):
    lines = [line.strip()[:160] for line in text.splitlines() if line.strip()]
    matches = dict.fromkeys(line for line in lines if _FAILURE.search(line))
    return list(matches)[:5] or lines[-3:]


def _git(root, *args, exits=(0,)):
    try:
        result = subprocess.run(["git", *args], cwd=root, env={**git_environment(), "LC_ALL": "C"},
                                capture_output=True, stdin=subprocess.DEVNULL)
    except OSError as exc:
        raise ValueError("could not run git for change evidence") from exc
    if result.returncode not in exits:
        raise ValueError(f"cannot collect git {args[0]} evidence")
    return result.stdout


def _paths(root, *args):
    return [os.fsdecode(p) for p in _git(root, *args).split(b"\0") if p]


def _local_steps(root, config):
    defaults = config["steps"]
    rules = config.get("local_checks")
    if not rules:
        return defaults
    specs = ["--", "."] + [f":(exclude,literal){path}" for path in config.get("fingerprint_exclude", [])]
    changed = set()
    try:
        for command in (("diff", "--name-only", "-z", "--no-renames"),
                        ("diff", "--cached", "--name-only", "-z", "--no-renames"),
                        ("ls-files", "--others", "--exclude-standard", "-z")):
            changed.update(_paths(root, *command, *specs))
    except ValueError:
        return defaults
    selected = set()
    for path in changed:
        matches = {i for i, rule in enumerate(rules) if any(fnmatchcase(path, pat) for pat in rule["paths"])}
        if not matches:
            return defaults
        selected.update(matches)
    return [rules[i] for i in sorted(selected)] or defaults


_KEY_MARKER = re.compile(rb"-----(BEGIN|END) [^-\n]*PRIVATE KEY-----")


def _filter_keys(data, inside, *, final=False):
    """Suppress PEM bodies before tail truncation, retaining split delimiters."""
    output = bytearray()
    start = 0
    for marker in _KEY_MARKER.finditer(data):
        if marker[1] == b"BEGIN" and not inside:
            output.extend(data[start:marker.start()])
            output.extend(REDACTED.encode())
            start = marker.end()
            inside = True
        elif marker[1] == b"END" and inside:
            inside = False
            start = marker.end()
    # Only the last unfinished line can contain part of a delimiter.
    stop = len(data) if final else max(start, data.rfind(b"\n") + 1, len(data) - 256)
    if not inside:
        output.extend(data[start:stop])
    return output, data[stop:], inside


def _group_survives(proc, deadline):
    """Keep the exited session leader unreaped so its group ID cannot be reused."""
    if hasattr(select, "kqueue"):
        # macOS does not expose waitid on all supported Python versions.
        queue = select.kqueue()
        try:
            event = select.kevent(proc.pid, filter=select.KQ_FILTER_PROC,
                                  flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                  fflags=select.KQ_NOTE_EXIT)
            if not queue.control([event], 1, max(0, deadline - time.monotonic())):
                raise subprocess.TimeoutExpired(proc.args, 0)
        finally:
            queue.close()
        # Darwin excludes zombies from signal delivery. A zombie-only group
        # can report EPERM instead of ESRCH.
        try:
            os.killpg(proc.pid, 0)
        except (ProcessLookupError, PermissionError):
            return False
        return True
    while not os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(proc.args, 0)
        time.sleep(min(remaining, 0.005))
    # Linux counts the zombie leader in killpg(..., 0). Look for a second member.
    for name in os.listdir("/proc"):
        if name.isdecimal() and int(name) != proc.pid:
            try:
                if os.getpgid(int(name)) == proc.pid:
                    return True
            except ProcessLookupError:
                continue
    return False


def _unittest_discovery(command):
    """Recognize unittest invocations without matching command text inside echo or -c."""
    if isinstance(command, str):
        if "unittest" not in command:
            return False
        text = policy._strip_comments(command.replace("\\\n", ""))
        return any(_unittest_discovery(words) for words, _ in policy._command_parts(text))
    args, _ = policy._unwrap_wrappers(command)
    if not args:
        return False
    name, rest = os.path.basename(args[0]), args[1:]
    if name in policy._SHELLS:
        payload, _ = policy._shell_invocation(rest)
        return bool(payload and _unittest_discovery(payload))
    if policy._PYTHON.fullmatch(name):
        rest = policy._python_arguments(rest)
        if rest[:1] != ["-m"] or len(rest) < 2:
            return False
        name, rest = rest[1].removesuffix(".__main__"), rest[2:]
        if name == "unittest":
            return not any(arg in ("-h", "--help") for arg in rest)
    if name in policy._RUNNERS:
        inner, payload, _ = policy._runner_invocation(name, rest)
        return _unittest_discovery(payload or inner or [])
    return False


_TEST_COUNT = re.compile(rb"\bRan (\d+) tests? in [\d.]+s")


def _capture(proc, timeout, discovery):
    """Drain both streams into a bounded tail without buffering the whole log."""
    deadline = time.monotonic() + timeout
    tail = bytearray()
    total = 0
    pending = b""
    inside = False
    summary = b""
    observed = None
    reason = ""
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise subprocess.TimeoutExpired(proc.args, timeout)
                chunk = os.read(proc.stdout.fileno(), 65536)
                total += len(chunk)
                clean, pending, inside = _filter_keys(pending + chunk, inside, final=not chunk)
                if discovery and observed is not False:
                    summary += clean
                    for match in _TEST_COUNT.finditer(summary):
                        observed = match[1] != b"0"
                        if not observed:
                            break
                    summary = summary[-128:]
                tail.extend(clean)
                del tail[:-_OUTPUT_BYTES - 1]
                if not chunk:
                    break
            if _group_survives(proc, deadline):
                reason = "check left a background process running"
                os.killpg(proc.pid, signal.SIGKILL)
            code = proc.wait()
    except subprocess.TimeoutExpired:
        code = None
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
    if pending:
        tail.extend(_filter_keys(pending, inside, final=True)[0])
    if len(tail) > _OUTPUT_BYTES:
        # Discard the whole cut line. Its assignment/header may already be gone.
        tail = tail[-_OUTPUT_BYTES - 1:].partition(b"\n")[2]
    if discovery and not reason and code is not None and (observed is False or (code == 0 and not observed)):
        reason = "unittest discovery reported zero tests" if observed is False else "missing unittest test count"
    output = redact_output(tail.decode(errors="replace"))
    return output[-_OUTPUT_BYTES:], total > _OUTPUT_BYTES, code, reason


def _step(root, step, timeout):
    result = dict(name=step["name"], status="fail", exit_code=None, duration_s=0.0,
                  output="", truncated=False, failed_hints=[])
    required = step.get("requires")
    if required and shutil.which(required) is None:
        result.update(reason=f"{required} not installed", status="skipped" if step.get("optional") else "fail")
        return result
    started = time.monotonic()
    command = step["cmd"]
    discovery = _unittest_discovery(command)
    if isinstance(command, str):
        command = ["bash", "-o", "pipefail", "-c", command]
    try:
        with subprocess.Popen(command, cwd=root, env=git_environment(), start_new_session=True,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
            output, truncated, code, reason = _capture(proc, timeout, discovery)
        result.update(exit_code=code, output=output, truncated=truncated)
        if code == 0 and not reason:
            result["status"] = "pass"
        else:
            result.update(reason=reason or (f"timeout after {timeout}s" if code is None else f"exit {code}"),
                          failed_hints=_hints(output))
    except OSError as exc:
        result.update(reason=f"could not run check: {exc}")
    result["duration_s"] = round(time.monotonic() - started, 3)
    return result


def run_checks(root: Path, config: dict, *, only=None, local=False) -> dict:
    """A passing partial run is diagnostic only. Caller checks policy and freshness."""
    if not root.is_dir() or not isinstance(config, dict) or not config.get("steps"):
        raise ValueError("expected an existing workspace and nonempty checks")
    if local and only is not None:
        raise ValueError("choose one check scope")
    steps = _local_steps(root, config) if local else config["steps"]
    if only is not None:
        names = {s.strip() for s in only.split(",")} if isinstance(only, str) else set(only)
        if not names or not names <= {s["name"] for s in steps}:
            raise ValueError("unknown or empty check selection")
        steps = [s for s in steps if s["name"] in names]
    timeouts = [s.get("timeout", s.get("timeout_s", config.get("timeout_s", 900))) for s in steps]
    if not steps or any(type(t) not in (int, float) or not math.isfinite(t) or t <= 0 for t in timeouts):
        raise ValueError("expected applicable checks with positive timeouts")
    start = time.monotonic()
    results = []
    blocked = False
    for step, timeout in zip(steps, timeouts):
        if blocked:
            results.append(dict(name=step["name"], status="not_run", reason="earlier blocking failure",
                                duration_s=0.0, exit_code=None, output="", truncated=False, failed_hints=[]))
            continue
        result = _step(root, step, timeout)
        results.append(result)
        blocked = result["status"] == "fail" and step.get("blocking", False)
    failed = [r["name"] for r in results if r["status"] == "fail"]
    passed = not failed and any(r["status"] == "pass" for r in results)
    partial = only is not None or local
    return dict(status="pass" if passed else "fail", partial=partial, green=passed and not partial,
                duration_s=round(time.monotonic() - start, 3), steps=results, failed=failed,
                not_run=[r["name"] for r in results if r["status"] == "not_run"])


LENSES = ("testing", "implementation", "quality", "documentation", "simplification")
_IMPACTS = {
    "behavior": {"implementation", "quality"},
    "logic": {"quality"},
    "contract": {"implementation", "documentation", "quality"},
    "refactor": {"quality", "simplification"},
    "docs": {"documentation"},
    "broad": set(LENSES),
}


def _suggestions(first, changed, impacts):
    if first or not changed or "broad" in impacts:
        return list(LENSES)
    if not impacts - {"docs"}:
        if all(Path(p).suffix.lower() in (".md", ".rst", ".txt", ".adoc") for p in changed):
            return ["documentation"]
        return list(LENSES)
    selected = {"testing"}
    for impact in impacts:
        selected.update(_IMPACTS[impact])
    return [name for name in LENSES if name in selected]


def _fingerprint(root, name, kind):
    if kind == "D":
        return "deleted"
    path = root / name
    try:
        if path.parent.resolve() != path.parent:
            raise ValueError("ambiguous review path")
        digest = hashlib.sha256(str(path.lstat().st_mode).encode())
        if path.is_symlink():
            digest.update(os.fsencode(os.readlink(path)))
        elif path.is_file():
            with path.open("rb") as source:
                for chunk in iter(lambda: source.read(65536), b""):
                    digest.update(chunk)
        else:
            raise ValueError(f"unsupported review path: {name}")
        return digest.hexdigest()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"cannot index {name}") from exc


_DIFF = ("--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--ignore-submodules=none")


def _changes(root, *revisions):
    """Keep full index object IDs and modes even when the worktree cancels a change."""
    records = iter(_paths(root, "diff", *_DIFF, "--raw", "--no-abbrev", "-z", *revisions, "--"))
    return {name: meta for meta, name in zip(records, records, strict=True)}


def _review_patch(root, staged, unstaged, untracked, commit):
    """Collect text only, in base -> index -> worktree order, without rename inference."""
    omitted = {}
    patches = []
    args = (*_DIFF, "--unified=2147483647")
    for paths, revisions in ((staged, ("--cached", commit)), (unstaged, ()), (untracked, None)):
        for name in paths:
            if name in omitted:
                continue
            if any(sensitive_name(part) for part in Path(name).parts):
                omitted[name] = "sensitive"
                continue
            if revisions is None:
                patch = _git(root, "diff", "--no-index", *args, "--", os.devnull,
                             name if name != "-" else "./-", exits=(1,))
            else:
                # A path can change from a file to a directory containing private files.
                patch = _git(root, "diff", *args, *revisions, "--", f":(literal){name}",
                             f":(exclude,literal){name}/")
            try:
                text = patch.decode("utf-8")
            except UnicodeDecodeError:
                omitted[name] = "binary"
                continue
            if re.search(r"(?m)^Binary files |[\x00-\x08\x0b\x0e-\x1f\x7f]", text):
                omitted[name] = "binary"
                continue
            text = redact(text)
            if text == REDACTED:
                omitted[name] = "transcript"
                continue
            patches.append((name, text))
    return {"patch": "".join(text for name, text in patches if name not in omitted),
            "omitted": [{"path": name, "reason": reason} for name, reason in sorted(omitted.items())]}


def change_index(root: Path, base: str = "HEAD", *, previous=None, impacts=()) -> dict:
    """Return a JSON index and reviewable text patch for the caller's private artifact store.

    Supply a previous index only for the same run and review step. The caller
    checks freshness and redacts the comparison before persistence.
    """
    if not root.is_dir() or not isinstance(base, str) or not base.strip() or "\0" in base:
        raise ValueError("missing workspace or review base")
    root = root.resolve()
    if _git(root, "rev-parse", "--show-prefix") != b"\n":
        raise ValueError("expected a git workspace root")
    commit = _git(root, "rev-parse", "--verify", "--end-of-options", base + "^{commit}").decode().strip()
    if _git(root, "ls-files", "-u", "-z"):
        raise ValueError("unresolved merge in review workspace")
    if any(record[:1].islower() or record.startswith(b"S ")
           for record in _git(root, "ls-files", "-v", "-z").split(b"\0")):
        raise ValueError("hidden index entries prevent a complete review")
    cached = _changes(root, "--cached", commit)
    working = _changes(root)
    staged = {name: meta.split()[-1] for name, meta in cached.items()}
    unstaged = {name: meta.split()[-1] for name, meta in working.items()}
    untracked = _paths(root, "ls-files", "--others", "--exclude-standard", "-z")
    files = {**staged, **unstaged, **dict.fromkeys(untracked, "A")}
    # A staged addition remains new relative to the base after further edits.
    for name in staged.keys() & unstaged.keys():
        if staged[name] == "A" and unstaged[name] != "D":
            files[name] = "A"
    fingerprints = {}
    for name, kind in files.items():
        state = (cached.get(name), working.get(name), _fingerprint(root, name, kind))
        fingerprints[name] = hashlib.sha256(repr(state).encode()).hexdigest()
    comparison = _review_patch(root, staged, unstaged, untracked, commit)
    first = not previous or previous.get("commit") != commit
    prior = {} if first else previous["fingerprints"]
    delta = sorted(p for p in prior.keys() | files.keys() if prior.get(p) != fingerprints.get(p))
    impacts = set(impacts)
    if impacts - _IMPACTS.keys():
        raise ValueError("unknown review impact")
    if any(re.search(r"(?i)(^|/)(api|public|contracts?|schemas?)/|[.](proto|graphql|d[.]ts)$|openapi", p)
           for p in delta):
        impacts.add("contract")
    if any(Path(p).suffix.lower() in (".md", ".rst", ".txt", ".adoc") for p in delta):
        impacts.add("docs")
    return dict(base=base, commit=commit, files=files, untracked=untracked, fingerprints=fingerprints,
                staged=staged, unstaged=unstaged, comparison=comparison, since_previous=delta,
                suggested_lenses=_suggestions(first, delta, impacts), decision="parent")
