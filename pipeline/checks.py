"""Run caller-validated checks and return review evidence for external storage."""
from contextlib import nullcontext
from fnmatch import fnmatchcase
import hashlib
import json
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

from . import boundary, policy
from .privacy import REDACTED, redact, redact_output, sensitive_name, unique_fields
from .workspace import GIT_TIMEOUT, git_environment


_OUTPUT_BYTES = 16384
_FAILURE = re.compile(r"\b(?:FAIL(?:ED|URES)?|AssertionError|error(?:\[E\d+\])?:)|\.\w+:\d+:|^E\s|[✖✕✗]", re.I)


def _hints(text):
    lines = [line.strip()[:160] for line in text.splitlines() if line.strip()]
    matches = dict.fromkeys(line for line in lines if _FAILURE.search(line))
    return list(matches)[:5] or lines[-3:]


def _mixed_hints(result):
    """Never splice text from separate pipes, even after redaction."""
    hints = ["Mixed stdout and stderr withheld to protect sensitive values."]
    inventory = result.get("inventory", {})
    if inventory.get("valid") and inventory.get("failed"):
        hints.append("Check the test inventory for failed cases.")
    elif result.get("format", {}).get("clean") is False:
        hints.append("The formatting check reported differences.")
    elif result["exit_code"] in (126, 127):
        hints.append("Check the executable path and permissions.")
    else:
        hints.append("Inspect the failing check in a private terminal.")
    return hints


def _git(root, *args, exits=(0,)):
    if args[0] == "diff":
        # Keep repository stat shortcuts from suppressing same-size replacements.
        args = ("-c", "core.trustctime=true", "-c", "core.checkStat=default", *args)
    try:
        result = subprocess.run(["git", *args], cwd=root, env={**git_environment(), "LC_ALL": "C"},
                                capture_output=True, stdin=subprocess.DEVNULL, timeout=GIT_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("git change evidence timed out") from exc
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


def _runners(command):
    """Recognize actual invocations, including wrappers, never arguments to echo or -c."""
    if isinstance(command, str):
        text = policy._strip_comments(command.replace("\\\n", ""))
        for words, _ in policy._command_parts(text):
            yield from _runners(words)
        return
    args, _ = policy._unwrap_wrappers(command)
    if not args:
        return
    name, rest = os.path.basename(args[0]), args[1:]
    if name in policy._SHELLS:
        payload, _ = policy._shell_invocation(rest)
        if payload:
            yield from _runners(payload)
    elif policy._PYTHON.fullmatch(name):
        rest = policy._python_arguments(rest)
        if (rest[:1] == ["-m"] and len(rest) >= 2 and rest[1].removesuffix(".__main__") == "unittest"
                and not any(arg in ("-h", "--help") for arg in rest[2:])):
            yield "unittest"
    elif name == "go":
        if rest[:1] == ["-C"]:
            rest = rest[2:]
        elif rest and rest[0].startswith("-C="):
            rest = rest[1:]
        if rest[:1] == ["test"] and any(x in ("-json", "--json", "-json=true", "--json=true")
                                        for x in rest[1:]):
            yield "go-json"
    elif name in policy._RUNNERS:
        inner, payload, _ = policy._runner_invocation(name, rest)
        yield from _runners(payload or inner or [])


_COUNT = re.compile(r"Ran (\d{1,10}) tests? in \d+(?:\.\d+)?s")
_OUTCOME = re.compile(r"(OK|FAILED)(?: \(([^()]*)\))?")
_STATUS = r" \.\.\. (ok|FAIL|ERROR|skipped .+|expected failure|unexpected success)"
_VERBOSE = re.compile(r"(\w+) \(([^()]+)\)(.*?)" + _STATUS)
_HEADER = re.compile(r"(\w+) \(([^()\s]+\.\1)\)")
_DESCRIPTION = re.compile(r".+" + _STATUS)
_MAX_NAMES = 2048
_MAX_LINE = 65536


class Inventory:
    """Stream test evidence separately from the redacted log tail."""

    def __init__(self, runners):
        self.runner = runners[0]
        self.expected = len(runners)
        self.pending = {}
        self.discard = set()
        self.invalid = len(set(runners)) != 1
        self.truncated = self.cached = False
        self.count = None
        self.summaries = self.collected = self.failed = self.skipped = 0
        self.cases = {}
        self.outcomes = dict.fromkeys(("pass", "fail", "skip"), 0)
        self.packages = {}
        self.paused = set()
        self.failure_trace = False
        self.description_for = None

    def feed(self, chunk, stream=None):
        lines = (self.pending.get(stream, b"") + chunk).split(b"\n")
        self.pending[stream] = pending = lines.pop()
        for raw in lines:
            if stream in self.discard or len(raw) > _MAX_LINE:
                self.truncated = True
                self.discard.discard(stream)
                continue
            line = re.sub(rb"\x1b\[[0-9;]*m", b"", raw).decode(errors="replace").strip()
            if not line:
                continue
            try:
                if self.runner == "unittest":
                    self._python(line)
                else:
                    self._go(json.loads(line, object_pairs_hook=unique_fields))
            except (ValueError, TypeError, AttributeError, RecursionError, UnicodeError):
                self.invalid = True
        if len(pending) > _MAX_LINE:
            self.truncated = True
            self.discard.add(stream)
            self.pending[stream] = b""

    def _case(self, package, name, nested, state):
        key = (package, name, nested)
        if len(name) > 512 or len(package) > 512 or len(self.cases) >= _MAX_NAMES and key not in self.cases:
            self.truncated = True
            return
        if self.cases.get(key) != ("run" if package and state != "run" else None):
            self.invalid = True
        self.cases[key] = state

    def _python(self, line):
        # TextTestRunner puts the first docstring line and outcome on
        # the line immediately following the canonical method identity.
        if self.description_for is not None:
            ident, self.description_for = self.description_for, None
            description = _DESCRIPTION.fullmatch(line)
            if (not description or _VERBOSE.fullmatch(line) or line.count(" ... ") != 1
                    or line.startswith(("FAIL: ", "ERROR: ", "FAILED", "OK (", "Ran ", "NO TESTS RAN"))):
                self.invalid = True
            else:
                self._python_case(ident, "", description[1])
            return
        if match := _COUNT.fullmatch(line):
            if self.count is not None or not int(match[1]):
                self.invalid = True
            self.count = int(match[1])
        elif match := _OUTCOME.fullmatch(line):
            if self.count is None:
                self.invalid = True
                return
            values = {}
            for field in match[2].split(", ") if match[2] else ():
                key, value = field.split("=")
                if (key not in ("skipped", "failures", "errors", "expected failures", "unexpected successes")
                        or key in values or not re.fullmatch(r"\d{1,10}", value)):
                    self.invalid = True
                    return
                values[key] = int(value)
            failed = sum(values.get(k, 0) for k in ("failures", "errors", "unexpected successes"))
            skipped = values.get("skipped", 0)
            if ((match[1] == "FAILED") != bool(failed) or skipped + failed > self.count
                    or skipped >= self.count or values.get("expected failures", 0)):
                self.invalid = True
            self.collected += self.count
            self.skipped += skipped
            self.failed += failed
            self.summaries += 1
            self.count = None
        elif match := _VERBOSE.fullmatch(line):
            method, ident, sub, outcome = match.groups()
            if ident.split(".")[-1] != method:
                ident += "." + method
            self._python_case(ident, sub, outcome)
        elif match := _HEADER.fullmatch(line):
            self.description_for = match[2]
        elif line.startswith(("FAIL: ", "ERROR: ")):
            self.failure_trace = True
        elif line.startswith(("FAILED", "OK (", "Ran ", "NO TESTS RAN")):
            self.invalid = True

    def _python_case(self, ident, sub, outcome):
        if self.count is not None or self.summaries >= self.expected:
            self.invalid = True
        state = "pass" if outcome == "ok" else "skip" if outcome.startswith("skipped ") else "fail"
        self.outcomes[state] += 1
        self._case("", ident + sub, bool(sub), state)

    def _go(self, event):
        package, test, action = event.get("Package"), event.get("Test"), event.get("Action")
        if (not isinstance(package, str) or not package or len(package) > 512
                or test is not None and (not isinstance(test, str) or not test)):
            self.invalid = True
            return
        if action == "start" and test is None:
            if package in self.packages or len(self.packages) >= _MAX_NAMES:
                self.invalid = True
                return
            self.packages[package] = "run"
        elif self.packages.get(package) != "run":
            self.invalid = True
        elif action == "output":
            output = event.get("Output")
            if (not isinstance(output, str) or test and (package, test, "/" in test) not in self.cases):
                self.invalid = True
            elif test is None and "(cached)" in output:
                self.cached = True
        elif test and action in ("run", "pass", "fail", "skip"):
            if (package, test) in self.paused:
                self.invalid = True
            if "/" in test:
                parent = test.rsplit("/", 1)[0]
                if self.cases.get((package, parent, "/" in parent)) != "run":
                    self.invalid = True
            self._case(package, test, "/" in test, action)
        elif not test and action in ("pass", "skip", "fail"):
            self.packages[package] = action
            if action == "fail" or action == "skip" and any(k[0] == package for k in self.cases):
                self.invalid = True
        elif not test or action not in ("pause", "cont") or self.cases.get(
                (package, test, "/" in test)) != "run":
            self.invalid = True
        elif action == "pause" and (package, test) not in self.paused:
            self.paused.add((package, test))
        elif action == "cont" and (package, test) in self.paused:
            self.paused.remove((package, test))
        else:
            self.invalid = True

    def finish(self):
        for stream in tuple(self.pending):
            self.feed(b"\n", stream)
        python = self.runner == "unittest"
        if python:
            if (self.description_for is not None or self.count is not None or self.summaries != self.expected
                    or self.failure_trace and not self.failed):
                self.invalid = True
        else:
            if ("run" in self.packages.values() or "run" in self.cases.values()
                    or len(self.packages) < self.expected or self.truncated):
                self.invalid = True
            self.collected = len(self.cases)
            self.failed = list(self.cases.values()).count("fail")
            self.skipped = list(self.cases.values()).count("skip")
            parents = {(pkg, name.rsplit("/", 1)[0]) for pkg, name, sub in self.cases if sub}
            if not any(state in ("pass", "fail") and (pkg, name) not in parents
                       for (pkg, name, _), state in self.cases.items()):
                self.invalid = True
        executed = max(0, self.collected - self.skipped)
        passed = max(0, executed - self.failed)
        names = {"tests": [], "subtests": []}
        for (package, name, nested), state in self.cases.items():
            if (redact_output(name) != name or redact_output(package) != package
                    or any(not text.isprintable() or "\ufffd" in text for text in (name, package))):
                self.truncated = True
                continue
            names["subtests" if nested else "tests"].append(dict(package=package, name=name, status=state))
        counts = dict(collected=self.collected, executed=executed, passed=passed,
                      failed=self.failed, skipped=self.skipped)
        if python and any(self.outcomes.values()) and self.outcomes != {"pass": passed, "skip": self.skipped,
                                                                        "fail": self.failed}:
            self.invalid = True
        valid = not self.invalid and executed > 0 and executed == passed + self.failed
        return dict(runner=self.runner, **counts, **names, cached=self.cached, valid=valid,
                    complete=valid and not self.truncated and len(self.cases) == self.collected,
                    subtests_available=not python, truncated=self.truncated)


def consistent(evidence, runner):
    if (not isinstance(evidence, dict) or evidence.get("runner") != runner or evidence.get("valid") is not True
            or any(type(evidence.get(k)) is not int or evidence[k] < 0
                   for k in ("collected", "executed", "passed", "skipped", "failed"))
            or not evidence["executed"] or evidence["collected"] != evidence["executed"] + evidence["skipped"]
            or evidence["executed"] != evidence["passed"] + evidence["failed"]
            or any(type(evidence.get(k)) is not bool for k in ("complete", "cached", "truncated", "subtests_available"))
            or not all(isinstance(evidence.get(k), list) for k in ("tests", "subtests"))):
        return False
    if (evidence["subtests_available"] != (runner == "go-json")
            or runner == "go-json" and not evidence["complete"]
            or runner == "unittest" and any(case.get("status") == "pass" for case in evidence["subtests"]
                                          if isinstance(case, dict))):
        return False
    cases = evidence["tests"] + evidence["subtests"]
    seen = set()
    counts = {"pass": 0, "fail": 0, "skip": 0}
    for case in cases:
        if (not isinstance(case, dict) or case.get("status") not in ("pass", "fail", "skip")
                or not isinstance(case.get("name"), str) or not case["name"]
                or not isinstance(case.get("package"), str) or bool(case["package"]) != (runner == "go-json")):
            return False
        seen.add((case["package"], case["name"]))
        counts[case["status"]] += 1
    return (len(seen) == len(cases) and not (evidence["complete"] and evidence["truncated"])
            and (not evidence["complete"] or len(cases) == evidence["collected"])
            and counts["pass"] <= evidence["passed"] and counts["fail"] <= evidence["failed"]
            and counts["skip"] <= evidence["skipped"])


class _Stream:
    def __init__(self):
        self.tail = bytearray()
        self.pending = b""
        self.inside = self.key = False
        self.total = 0

    def feed(self, chunk):
        self.total += len(chunk)
        data = self.pending + chunk
        self.key |= b"-----BEGIN" in data or b"PRIVATE KEY-----" in data
        clean, self.pending, self.inside = _filter_keys(data, self.inside, final=not chunk)
        self.tail.extend(clean)
        del self.tail[:-_OUTPUT_BYTES - 1]
        return clean

    def output(self):
        # Drop the whole cut line, which may have started with a sensitive value.
        tail = self.tail if len(self.tail) <= _OUTPUT_BYTES else self.tail.partition(b"\n")[2]
        return redact_output(tail.decode(errors="replace"))[-_OUTPUT_BYTES:]


def _capture(proc, timeout, inventory, *, private_stdout=None):
    """Drain both streams with separate framing and a shared process deadline."""
    deadline = time.monotonic() + timeout
    streams = {name: _Stream() for name in ("stdout", "stderr")}
    reason = ""
    try:
        with selectors.DefaultSelector() as selector:
            for name, stream in streams.items():
                selector.register(getattr(proc, name), selectors.EVENT_READ, (name, stream))
            while selector.get_map():
                remaining = deadline - time.monotonic()
                ready = selector.select(remaining) if remaining > 0 else []
                if not ready:
                    raise subprocess.TimeoutExpired(proc.args, timeout)
                for key, _ in ready:
                    name, stream = key.data
                    chunk = os.read(key.fd, 65536)
                    if private_stdout is not None:
                        # A boundary response is data, never a diagnostic log.
                        stream.total += len(chunk)
                        if name == "stdout":
                            private_stdout.extend(chunk[:_OUTPUT_BYTES - len(private_stdout)])
                    else:
                        clean = stream.feed(chunk)
                        if inventory:
                            inventory.feed(clean, name)
                    if not chunk:
                        selector.unregister(key.fileobj)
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
    for stream in streams.values():
        if stream.pending:
            stream.feed(b"")
    presence = {name: bool(stream.total) for name, stream in streams.items()}
    # A PEM body may have been emitted on a different descriptor from its fence.
    mixed = all(presence.values())
    mixed_private = mixed and any(s.key for s in streams.values())
    if mixed_private and inventory:
        inventory.cases.clear()
        inventory.pending.clear()
        inventory.invalid = inventory.truncated = True
    # Separate pipes lose write ordering. A credential can span arbitrarily
    # many alternating writes, so retain only structured facts for mixed logs.
    stdout = "" if mixed_private else streams["stdout"].output()
    output = "" if mixed else stdout or streams["stderr"].output()
    truncated = sum(stream.total for stream in streams.values()) > _OUTPUT_BYTES
    encoded = output.encode()
    if len(encoded) > _OUTPUT_BYTES:
        output = encoded[-_OUTPUT_BYTES - 1:].partition(b"\n")[2].decode()
    return output, truncated, code, reason, presence, stdout


def _intact(root, step, expected, *, oracle=None):
    from .config import protected_digest
    try:
        return expected is not None and protected_digest(root, step, oracle=oracle) == expected
    except (OSError, ValueError):
        return False


_GO_COVERAGE = re.compile(
    r"ok *\t([^\s]+)\t\d+\.\d+s\tcoverage: (\d{1,3})(?:\.(\d{1,2}))?% of statements")


def _metrics(command, code, stdout, truncated, streams):
    if code is None:
        return {}
    # gofmt -l exits zero even for differences. Inspect the original command
    # before shell parsing can discard a redirection or unwrap a pipeline.
    words = re.split(r"[ \t]+", command.strip(" \t")) if isinstance(command, str) else command
    if (code == 0 and streams["stderr"] is False and type(streams["stdout"]) is bool and len(words) >= 3
            and re.fullmatch(r"(/[\w./+-]*/)?gofmt", words[0]) and words[1] == "-l"
            and all(re.fullmatch(r"[\w./+][\w./+-]*", path) for path in words[2:])):
        return dict(format=dict(tool="gofmt", clean=not streams["stdout"]))
    if isinstance(command, str):
        parts = list(policy._command_parts(policy._strip_comments(command.replace("\\\n", ""))))
        if len(parts) != 1 or parts[0][1]:
            return {}
        command = parts[0][0]
    args, _ = policy._unwrap_wrappers(command)
    if not args or set(args[1:]) & {"-h", "--help", "-V", "--version"}:
        return {}
    name, *rest = args
    name = os.path.basename(name)
    flags = rest[:rest.index("--")] if "--" in rest else rest
    formatter = None
    if name == "git" and rest[:1] == ["diff"] and "--check" in flags[1:] and code in (0, 2):
        formatter = "git-diff-check"
    elif code in (0, 1) and "--check" in flags and (name == "black" or name == "ruff" and rest[:1] == ["format"]):
        formatter = name
    if formatter:
        return dict(format=dict(tool=formatter, clean=code == 0))

    if (name != "go" or rest[:1] != ["test"] or "-cover" not in flags[1:] or code != 0 or truncated
            or any(arg.startswith(("-v", "-test.v", "-args", "-json")) for arg in rest[1:])):
        return {}
    observed = {}
    for line in stdout.splitlines():
        if match := _GO_COVERAGE.fullmatch(line):
            package, whole, fraction = match.groups()
            rate = int(whole) * 100 + int((fraction or "").ljust(2, "0"))
            if package in observed or rate > 10000:
                return {}
            observed[package] = rate
    return (dict(coverage=dict(tool="go-test-cover", reports=len(observed),
                               min_basis_points=min(observed.values()), max_basis_points=max(observed.values())))
            if observed else {})


def review_facts(step):
    """Closed schema for check observations exposed to reviewers."""
    code = step["exit_code"]
    streams = step.get("streams", dict(stdout=None, stderr=None))
    if (code is not None and (type(code) is not int or not -255 <= code <= 255)
            or not isinstance(streams, dict) or set(streams) != {"stdout", "stderr"}
            or (any(type(v) is not bool for v in streams.values())
                and streams != dict(stdout=None, stderr=None))):
        raise ValueError("invalid review check observations")
    result = dict(exit_code=code, streams=streams)
    if "format" in step:
        value = step["format"]
        exits = {"git-diff-check": (0, 2), "black": (0, 1), "ruff": (0, 1), "gofmt": (0,)}
        if (not isinstance(value, dict) or set(value) != {"tool", "clean"}
                or not isinstance(value["tool"], str) or code not in exits.get(value["tool"], ())):
            raise ValueError("invalid review formatter evidence")
        listing = value["tool"] == "gofmt"
        clean = not streams["stdout"] if listing else code == 0
        if listing and streams["stderr"] is not False or value["clean"] is not clean:
            raise ValueError("invalid review formatter evidence")
        result["format"] = value
    if "coverage" in step:
        value = step["coverage"]
        keys = ("reports", "min_basis_points", "max_basis_points")
        if (not isinstance(value, dict) or set(value) != {"tool", *keys} or value["tool"] != "go-test-cover"
                or any(type(value[key]) is not int for key in keys) or code != 0 or streams["stdout"] is not True
                or not 1 <= value["reports"] <= 1024
                or not 0 <= value["min_basis_points"] <= value["max_basis_points"] <= 10000):
            raise ValueError("invalid review coverage evidence")
        result["coverage"] = value
    return result


def _step(root, step, timeout, *, expected=None):
    result = dict(name=step["name"], status="fail", exit_code=None, duration_s=0.0,
                  output="", truncated=False, failed_hints=[], streams=dict(stdout=False, stderr=False))
    oracle = {} if "boundary" in step else None
    if ("protected_inputs" in step or oracle is not None) and not _intact(root, step, expected, oracle=oracle):
        result.update(reason="missing or changed protected verification inputs")
        return result
    required = step.get("requires")
    if required and shutil.which(required) is None:
        result.update(reason=f"{required} not installed", status="skipped" if step.get("optional") and "inventory" not in step else "fail")
        return result
    started = time.monotonic()
    command = spec = step["cmd"]
    runners = list(_runners(command))
    inventory = Inventory(runners) if runners else None
    if isinstance(command, str):
        command = ["bash", "-o", "pipefail", "-c", command]
    try:
        response = bytearray() if oracle is not None else None
        with (
            (boundary.stdin() if oracle is not None else nullcontext(subprocess.DEVNULL)) as stdin,
            subprocess.Popen(command, cwd=root, env=git_environment(), start_new_session=True,
                             stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc,
        ):
            output, truncated, code, reason, streams, stdout = _capture(
                proc, timeout, inventory, private_stdout=response)
        if response is not None and code == 0 and not reason:
            if truncated or streams["stderr"]:
                reason = "unexpected or truncated boundary output"
            else:
                try:
                    result["boundary"] = boundary.compare(response, oracle)
                except ValueError as error:
                    reason = str(error)
                else:
                    if result["boundary"]["mismatches"]:
                        reason = "boundary result mismatch"
        if inventory:
            evidence = result["inventory"] = inventory.finish()
            if not consistent(evidence, inventory.runner) or evidence["failed"]:
                reason = reason or f"{inventory.runner}: failed, missing, contradictory or zero executed tests"
        if "inventory" in step:
            from .acceptance import inventory_error
            reason = reason or inventory_error(step["inventory"], result.get("inventory"))
        if "protected_inputs" in step:
            if _intact(root, step, expected):
                result["protected_digest"] = expected
            else:
                reason = "protected verification inputs changed during check"
        result.update(exit_code=code, output=output, truncated=truncated, streams=streams)
        result.update(_metrics(spec, code, stdout, truncated, streams))
        if code == 0 and not reason:
            result["status"] = "pass"
        else:
            result.update(reason=reason or (f"timeout after {timeout}s" if code is None else f"exit {code}"),
                          failed_hints=(_mixed_hints(result) if response is None and all(streams.values())
                                        else _hints(output)))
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
                                duration_s=0.0, exit_code=None, output="", truncated=False, failed_hints=[],
                                streams=dict(stdout=False, stderr=False)))
            continue
        result = _step(root, step, timeout, expected=config.get("protected_digests", {}).get(step["name"]))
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
    "tests": {"testing"},
    "comment": {"quality"},
    "broad": set(LENSES),
    **{risk: set(LENSES) for risk in ("financial", "authorization", "migration", "critical", "uncertain", "disputed")},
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
    untracked = []
    listing = _git(root, "ls-files", "--stage", "-v", "-z", "--cached", "--others", "--exclude-standard")
    for record in listing.split(b"\0")[:-1]:
        if record.startswith(b"? "):
            untracked.append(os.fsdecode(record[2:]))
        elif not record.split(b"\t", 1)[0].endswith(b" 0"):
            raise ValueError("unresolved merge in review workspace")
        elif record[:1].islower() or record.startswith(b"S "):
            raise ValueError("hidden index entries prevent a complete review")
    cached = _changes(root, "--cached", commit)
    working = _changes(root)
    staged = {name: meta.split()[-1] for name, meta in cached.items()}
    unstaged = {name: meta.split()[-1] for name, meta in working.items()}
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
                impacts=sorted(impacts), suggested_lenses=_suggestions(first, delta, impacts), decision="parent")
