"""Offline oracle for the public release report. No imports from the implementation under test."""
import argparse
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from pipeline.evals import mutation_report


KEYS = {"practices": "practice_id", "categories": "category", "sources": "source_id"}
ORIGINAL_ROW_MUTATIONS = {
    "category-active-rules": ("categories", "active_rules", 0),
    "source-active-rule-ids": ("sources", "active_rule_ids", []),
    "practice-eligible": ("practices", "eligible", False),
    "practice-rule-ids": ("practices", "rule_ids", []),
}
ROW_MUTATIONS = {**ORIGINAL_ROW_MUTATIONS, "exclusion-reasons": ("practices", "reasons", [])}
RENAMES = {"release_sha256": "release_hash", "active_sources": "enabled_sources",
           "categories": "category_counts", "sources": "source_rows"}
CATALOGUE = (*ROW_MUTATIONS, "empty-category", "active-source-total", "release-hash",
             *("rename-" + field for field in RENAMES))
INPUT_DIGEST = "bc13f01a88c3692f0785819c96bae16e33cc57b50916d7c1fbf09e55fe3daa02"


class ContentError(AssertionError):
    """An observed output mismatch, distinct from a failed invocation or unusable control."""

    def __init__(self, fmt, table, key, field, difference):
        self.location = (fmt, table, key, field)
        # Only print stable keys from trusted inputs, never arbitrary output cells.
        label = key if re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", key) else "<row>"
        super().__init__(f"{fmt} {table}[{label}] {field}: {difference}")


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _index(rows, field):
    result = {}
    for row in rows:
        key = row[field]
        if not isinstance(key, str) or not key.strip() or key in result:
            raise ValueError("invalid reference identifier")
        result[key] = row
    return result


def reference(release_bytes, policies):
    """Compute rows independently from raw release.json bytes and decoded category policies."""
    release = json.loads(release_bytes, object_pairs_hook=_unique)
    practices = _index(release["practices"], "practice_id")
    categories = _index(policies["categories"], "category")
    sources = _index(release["sources"], "id")
    rules = _index(release["rules"], "rule_id")
    reasons = {}
    for key, practice in practices.items():
        reasons[key] = [reason for reason, applies in (
            ("unapproved", not practice["approved_for_scoring"]),
            ("disabled", not practice["scoring_enabled"]),
            ("regression_only", practice.get("regression_only", False))) if applies]
    active = {key for key in practices if not reasons[key]}
    active_rules = {key for key, rule in rules.items() if rule["practice_id"] in active}
    by_practice = {key: [] for key in practices}
    by_source = {key: [] for key in sources}
    counts = {key: dict(category=key, practices=0, active_practices=0, rules=0, active_rules=0)
              for key in sorted(categories)}
    for key, practice in practices.items():
        row = counts[practice["category"]]
        row["practices"] += 1
        row["active_practices"] += key in active
    for key in sorted(rules):
        rule = rules[key]
        row = counts[rule["category"]]
        row["rules"] += 1
        row["active_rules"] += key in active_rules
        by_practice[rule["practice_id"]].append(key)
        for source in set(rule["source_refs"]):
            by_source[source].append(key)
    source_rows = [dict(source_id=key, rule_ids=by_source[key],
                        active_rule_ids=[rule for rule in by_source[key] if rule in active_rules])
                   for key in sorted(sources)]
    return dict(
        release_id=release["release_id"], release_sha256=hashlib.sha256(release_bytes).hexdigest(),
        totals=dict(practices=len(practices), active_practices=len(active), rules=len(rules),
                    active_rules=len(active_rules), sources=len(sources),
                    active_sources=sum(bool(row["active_rule_ids"]) for row in source_rows)),
        practices=[dict(practice_id=key, category=practices[key]["category"], eligible=key in active,
                        reasons=reasons[key], rule_ids=by_practice[key]) for key in sorted(practices)],
        categories=list(counts.values()),
        sources=source_rows)


def _compare(fmt, table, key, field, expected, actual):
    if type(expected) is not type(actual):
        detail = f"expected {type(expected).__name__}, got {type(actual).__name__}"
    elif isinstance(expected, dict):
        for name, value in expected.items():
            if name not in actual:
                raise ContentError(fmt, table, key, name, "missing field")
            _compare(fmt, table, key, name, value, actual[name])
        if expected.keys() == actual.keys():
            return
        detail = "unexpected field"
    elif expected == actual:
        return
    elif isinstance(expected, (list, str)):
        first = next((i for i, pair in enumerate(zip(expected, actual)) if pair[0] != pair[1]),
                     min(len(expected), len(actual)))
        detail = f"first difference at index {first}, expected length {len(expected)}, got {len(actual)}"
    else:
        detail = f"expected {expected}, got {str(actual)[:20]}"
    raise ContentError(fmt, table, key, field, detail)


def _rows(fmt, table, expected, actual):
    field = KEYS[table]
    if not isinstance(actual, list) or not actual:
        raise ContentError(fmt, table, "all", field, "missing or empty rows")
    index = _index(expected, field)
    seen = set()
    for pos, row in enumerate(actual):
        key = row.get(field) if isinstance(row, dict) else None
        if not isinstance(key, str) or not key.strip() or key not in index:
            raise ContentError(fmt, table, str(pos), field, "empty, malformed or unknown row")
        if key in seen:
            raise ContentError(fmt, table, key, field, "duplicate row")
        seen.add(key)
        _compare(fmt, table, key, "fields", index[key], row)
    if missing := index.keys() - seen:
        raise ContentError(fmt, table, min(missing), field, "missing row")
    for pos, row in enumerate(actual):
        if row[field] != expected[pos][field]:
            raise ContentError(fmt, table, row[field], field, f"unexpected order at index {pos}")


def check_json(expected, output):
    try:
        actual = json.loads(output, object_pairs_hook=_unique)
    except ValueError as exc:
        raise ContentError("JSON", "report", "all", "keys", "invalid or duplicate JSON field") from exc
    if isinstance(actual, dict) and (missing := expected.keys() - actual.keys()):
        raise ContentError("JSON", "report", "all", min(missing), "missing report field")
    if not isinstance(actual, dict) or actual.keys() != expected.keys():
        raise ContentError("JSON", "report", "all", "keys", "unexpected report keys")
    for name, value in expected.items():
        if name in KEYS:
            _rows("JSON", name, value, actual[name])
        else:
            _compare("JSON", "report", "all", name, value, actual[name])
    return actual


def _cells(line):
    return [cell.strip() for cell in line.strip().removeprefix("|").removesuffix("|").split("|")]


def _cell(field, text):
    if field in ("rule_ids", "active_rule_ids", "reasons"):
        if text in ("", "-", "[]"):
            return []
        return [part.strip().strip("`") for part in text.split(",")]
    if field == "eligible":
        return {"yes": True, "no": False, "true": True, "false": False}.get(text.lower(), text)
    if field in ("practices", "active_practices", "rules", "active_rules"):
        return int(text) if re.fullmatch(r"0|[1-9][0-9]{0,15}", text) else text
    return text.strip("`")


def _separator(cells, width):
    return len(cells) == width and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)


def _html_block_end(line, delimiter):
    _, closed, tail = line.lower().partition(delimiter)
    if tail.strip():
        raise ContentError("Markdown", "report", "all", "html", "ambiguous HTML boundary")
    return None if closed else delimiter


def _report_lines(output):
    """Treat code and standalone HTML blocks as boundaries between report tables."""
    fence = None
    html_end = None
    for line in output.splitlines():
        if html_end:
            html_end = _html_block_end(line, html_end)
            continue
        marker = re.match(r" {0,3}(`{3,}|~{3,})(.*)", line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip(" \t"):
                fence = None
            continue
        if marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
            yield ""
        elif re.match(r"    | {0,3}\t", line):
            yield ""
        elif opening := re.match(r" {0,3}(?:<!--|<(pre|script|style|textarea)(?=[\s>]|$))", line, re.I):
            delimiter = f"</{opening[1].lower()}>" if opening[1] else "-->"
            html_end = _html_block_end(line[opening.end():], delimiter)
            yield ""
        elif re.search(r"<(?:[!?]|/?[a-zA-Z])", line):
            raise ContentError("Markdown", "report", "all", "html", "unsupported inline or raw HTML")
        else:
            yield line.strip()


def check_markdown(expected, output):
    labels = {"Release ID": "release_id", "- Release ID": "release_id",
              "Release SHA-256": "release_sha256", "- Release SHA-256": "release_sha256",
              "SHA-256": "release_sha256"}
    metrics = {name.replace("_", " ").capitalize(): name for name in expected["totals"]}
    labels.update({"- " + label: name for label, name in metrics.items()})
    summary = {}
    sections = {}
    current = None
    unexpected = False

    def record(field, value):
        if field in summary:
            raise ContentError("Markdown", "report", "all", field, "duplicate field")
        summary[field] = value

    for line in _report_lines(output):
        if heading := re.fullmatch(r"#{1,6}\s+(.+?)\s*", line):
            current = heading[1].lower()
            if current in KEYS or current == "totals":
                if current in sections:
                    raise ContentError("Markdown", current, "all", "heading", "duplicate table")
                sections[current] = []
        elif "|" in line:
            if current not in sections:
                unexpected = True
                continue
            sections[current].append(_cells(line))
        else:
            label, separator, value = line.partition(":")
            if separator and label in labels:
                record(labels[label], value.strip())
            elif plain := re.fullmatch(r"(Release ID|SHA-256) +(.+)", line):
                record(labels[plain[1]], plain[2])
            elif line.startswith("- ") or (current == "totals" and line):
                raise ContentError("Markdown", "report", "all", "totals", "unexpected total")
            elif line.startswith(("Release ", "SHA-256")) or (separator and label.endswith("SHA-256")):
                unexpected = True
            # Once the header starts, a non-table line ends the table.
            if sections.get(current):
                current = None
    if totals := sections.get("totals"):
        if summary.keys() & expected["totals"].keys():
            raise ContentError("Markdown", "report", "all", "totals", "mixed totals formats")
        if len(totals) < 2 or totals[0] != ["Metric", "Count"] or not _separator(totals[1], 2):
            raise ContentError("Markdown", "totals", "all", "columns", "invalid table header")
        for pos, cells in enumerate(totals[2:]):
            if len(cells) != 2 or cells[0] not in metrics:
                raise ContentError("Markdown", "totals", str(pos), "columns", "invalid total row")
            record(metrics[cells[0]], cells[1])
    required_summary = {name: str(value) for name, value in expected["totals"].items()}
    required_summary.update(release_id=expected["release_id"], release_sha256=expected["release_sha256"])
    _compare("Markdown", "report", "all", "summary", required_summary, summary)
    for table, field in KEYS.items():
        lines = sections.get(table, [])
        if len(lines) < 3 or not expected[table]:
            raise ContentError("Markdown", table, "all", field, "missing or empty table")
        headers = [name.lower().replace(" ", "_") for name in lines[0]]
        required = expected[table][0].keys()
        if len(headers) != len(required) or set(headers) != required or not _separator(lines[1], len(headers)):
            raise ContentError("Markdown", table, "all", "columns", "invalid table header")
        rows = []
        for pos, cells in enumerate(lines[2:]):
            if len(cells) != len(headers):
                raise ContentError("Markdown", table, str(pos), "columns", "wrong number of cells")
            rows.append({name: _cell(name, cell) for name, cell in zip(headers, cells)})
        _rows("Markdown", table, expected[table], rows)
    if unexpected:
        raise ContentError("Markdown", "report", "all", "summary", "unexpected table or release field")


def check_cli(expected, json_command, markdown_command, *, cwd, timeout=30):
    """Run both public commands. Build errors, timeouts and bad controls propagate."""
    def run(command):
        return subprocess.run(command, cwd=cwd, check=True, capture_output=True,
                              encoding="utf-8", timeout=timeout).stdout

    clean = check_json(expected, run(json_command))
    check_markdown(expected, run(markdown_command))
    return clean


def _mutate(clean, name):
    """Apply a single defect to a fresh copy of a validated public report."""
    changed = deepcopy(clean)
    location = ("JSON", "report", "all")
    if name in ROW_MUTATIONS:
        table, field, replacement = ROW_MUTATIONS[name]
        for row in changed[table]:
            if field == "rule_ids" and not row["eligible"]:
                continue
            if row[field] != replacement:
                row[field] = deepcopy(replacement)
                location = ("JSON", table, row[KEYS[table]])
                break
    elif name == "empty-category":
        field = "category"
        for row in changed["categories"]:
            if not row["practices"] and not row["rules"]:
                location = ("JSON", "categories", row[field])
                changed["categories"].remove(row)
                break
    elif name == "active-source-total":
        field = "active_sources"
        changed["totals"][field] += 1
    elif name == "release-hash":
        field = "release_sha256"
        changed[field] = changed["release_id"]
    else:
        field = name.removeprefix("rename-")
        target = changed["totals"] if field == "active_sources" else changed
        target[RENAMES[field]] = target.pop(field)
    if changed == clean:
        raise ValueError(f"ineffective mutation of {name}")
    return (*location, field), changed


def mutations(clean):
    """The original four row defects, each preserving the totals."""
    for name in ORIGINAL_ROW_MUTATIONS:
        location, changed = _mutate(clean, name)
        yield location, json.dumps(changed)


def detect(expected, location, changed):
    return _detect_payload(expected, location, json.dumps(changed))


def _detect_payload(expected, location, payload):
    try:
        check_json(expected, payload)
    except ContentError as error:
        if error.location != location:
            raise
        return True
    return False


def check_mutations(expected, clean):
    """Count only effective mutations caught at their exact row and field on a clean control."""
    check_json(expected, json.dumps(clean))
    detected = []
    for location, payload in mutations(clean):
        if not _detect_payload(expected, location, payload):
            raise AssertionError(f"undetected mutation of {location[1]}.{location[3]}")
        detected.append(location)
    return detected


def _inputs_digest(inputs):
    checksum = hashlib.sha256()
    for path in sorted(inputs.rglob("*")):
        if path.is_file():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            checksum.update(f"{digest}  inputs/{path.relative_to(inputs).as_posix()}\n".encode())
    return checksum.hexdigest()


def _feature_tests(application):
    names = []
    for stem in ("commands_coverage", "coverage_categories", "coverage_practices", "coverage_sources"):
        source = (application / (stem + "_test.go")).read_text()
        tests = re.findall(r"^func\s+(Test[A-Z_][a-zA-Z0-9_]*)\s*\(", source, re.M)
        if not tests:
            raise ValueError(f"no feature tests in {stem}")
        names.extend(tests)
    if len(names) != len(set(names)):
        raise ValueError("ambiguous feature test inventory")
    return sorted(names)


def _failures(result, tests):
    """Require an uncached, complete named Go test run, including package status."""
    started, finished, failures, package = set(), set(), [], []
    for line in result.stdout.splitlines():
        event = json.loads(line, object_pairs_hook=_unique)
        action, test = event["Action"], event.get("Test")
        if (event.get("FailedBuild") or action in ("skip", "build-fail")
                or re.search(r"^(panic:|fatal error:)|\(cached\)", event.get("Output", ""))):
            raise ValueError("unusable feature test run")
        if test and test.partition("/")[0] not in tests:
            raise ValueError("unexpected test")
        if test and action == "run":
            if test in started:
                raise ValueError("duplicate test")
            started.add(test)
        if action in ("pass", "fail"):
            if not test:
                package.append(action)
                continue
            if test not in started or test in finished:
                raise ValueError("invalid test terminal event")
            finished.add(test)
            if action == "fail":
                failures.append(test)
    if (not tests or not set(tests) <= started or started != finished
            or package != ["fail" if failures else "pass"] or result.returncode != int(bool(failures))):
        raise ValueError("incomplete or unrelated feature test result")
    return sorted(failures)


def _inject(source, name, before, report, tables):
    """Locate Go fields by the contract tags, independent of implementation spelling."""
    def field(key, *, table=None, count=False):
        code = source if table is None else tables[table]
        matches = re.findall(r'^\s*([A-Z]\w*)\s+(\S+)\s+`json:"' + key + '"', code, re.M)
        names = {ident for ident, kind in matches
                 if key not in KEYS or kind.startswith("[]") != count}
        if len(names) != 1:
            raise ValueError(f"ambiguous or absent field {key}")
        return names.pop()

    if name.startswith("rename-"):
        key = name.removeprefix("rename-")
        tag = 'json:"' + key + '"'
        pattern = r'^(\s*' + field(key) + r'\s+\S+\s+`)' + tag
        # The totals.sources count may have the same tag and Go field name.
        if key == "sources":
            pattern = pattern.replace(r'\S+', r'\[\]\S+')
        changed, count = re.subn(pattern, r'\1json:"' + RENAMES[key] + '"', source, flags=re.M)
        if count != 1:
            raise ValueError(f"ambiguous or absent wire tag {key}")
        return changed
    if not re.fullmatch(r"[a-zA-Z_]\w*", report) or not before or source.count(before) != 1:
        raise ValueError("select one pre-render statement and report variable")
    if name == "active-source-total":
        statement = f"{report}.{field('totals')}.{field('active_sources')}++"
    elif name == "release-hash":
        statement = f"{report}.{field('release_sha256')} = {report}.{field('release_id')}"
    else:
        if name == "empty-category":
            rows = f"{report}.{field('categories')}"
            condition = (f"row.{field('practices', table='categories', count=True)} == 0 && "
                         f"row.{field('rules', table='categories')} == 0")
            change = f"{rows} = append({rows}[:idx], {rows}[idx+1:]...)"
        else:
            table, key, replacement = ROW_MUTATIONS[name]
            rows = f"{report}.{field(table)}"
            cell = field(key, table=table)
            value = "[]string{}" if replacement == [] else json.dumps(replacement)
            condition = f"len(row.{cell}) > 0" if replacement == [] else f"row.{cell} != {value}"
            if key == "rule_ids":
                condition = f"row.{field('eligible', table=table)} && {condition}"
            change = f"{rows}[idx].{cell} = {value}"
        statement = f"for idx, row := range {rows} {{ if {condition} {{ {change}; break }} }}"
    return source.replace(before, statement + "\n" + before)


def _copy_tree(source, target):
    if source.is_symlink() or any(path.is_symlink() for path in source.rglob("*")):
        raise ValueError("use a plain source snapshot without symbolic links")
    shutil.copytree(source, target, ignore=shutil.ignore_patterns(".git"))


def measure(module, inputs, *, before, report):
    """Run the frozen trial on disposable copies of trusted sources and inputs."""
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        work = root / "mvp-0"
        _copy_tree(module, work)
        _copy_tree(inputs, root / "inputs")
        inputs = root / "inputs"
        if _inputs_digest(inputs) != INPUT_DIGEST:
            raise ValueError("unexpected release archive")
        env = dict(PATH=os.environ["PATH"], GOENV="off", GOPROXY="off", GOTOOLCHAIN="local", GOWORK="off")
        env.update({k: os.environ[k] for k in ("GOMODCACHE", "GOCACHE") if k in os.environ})
        cache = subprocess.run(["go", "env", "GOMODCACHE", "GOCACHE"], check=True, timeout=30,
                               cwd=root, capture_output=True, text=True, env=dict(env, HOME=os.environ["HOME"]))
        modules, builds = cache.stdout.splitlines()
        env.update(HOME=folder, TMPDIR=folder, GOMODCACHE=modules, GOCACHE=builds)
        application = work / "internal/application"
        source = application / "commands_coverage.go"
        base = source.read_text()
        tables = {key: (application / f"coverage_{key}.go").read_text() for key in KEYS}
        tests = _feature_tests(application)
        binary = root / "cli"

        def run(*args, check=True):
            return subprocess.run(args, cwd=work, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                  text=True, timeout=180, check=check)

        def build():
            run("go", "build", "-o", binary, "./cmd/appercept-mvp0")

        def output(release, fmt):
            kb = inputs / release / "mvp-0/kb"
            return run(binary, "kb-coverage", "--kb-dir", kb, "--format", fmt).stdout

        def feature():
            pattern = "^(" + "|".join(tests) + ")$"
            return _failures(run("go", "test", "-count=1", "-json", "-run", pattern,
                                 "./internal/application", check=False), tests)

        build()
        controls = {}
        for release in ("original", "pilot"):
            kb = inputs / release / "mvp-0/kb"
            expected = reference((kb / "release.json").read_bytes(),
                                 json.loads((kb / "category_policies.json").read_bytes(), object_pairs_hook=_unique))
            clean = check_json(expected, output(release, "json"))
            check_markdown(expected, output(release, "markdown"))
            controls[release] = dict(release_sha256=expected["release_sha256"],
                                     rows={key: len(expected[key]) for key in KEYS}, json=True, markdown=True)
        if feature():
            raise ValueError("feature control failed")
        observations = []
        for name in CATALOGUE:
            location, changed = _mutate(clean, name)
            row = dict(name=name, effective=True, location=location, injected=False,
                       independent=detect(expected, location, changed))
            observations.append(row)
            try:
                source.write_text(_inject(base, name, before, report, tables))
                build()
                actual = json.loads(output("pilot", "json"), object_pairs_hook=_unique)
                if json.dumps(actual, sort_keys=True) != json.dumps(changed, sort_keys=True):
                    raise ValueError("wrong or ineffective source injection")
                row["injected"] = True
                failures = feature()
                if failures and feature() != failures:
                    raise ValueError("unstable failure")
                row.update(feature=bool(failures), failures=failures)
            except (ValueError, subprocess.SubprocessError) as error:
                row["error"] = str(error) if type(error) is ValueError else type(error).__name__
            finally:
                source.write_text(base)
        if feature() or _inputs_digest(inputs) != INPUT_DIGEST:
            raise ValueError("control drift")
        return dict(controls=controls, tests=tests, mutations=observations, go=run("go", "version").stdout.strip(),
                    injected=[r["name"] for r in observations if r["injected"]],
                    summary=mutation_report(CATALOGUE, observations))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("module", type=Path, help="candidate mvp-0 directory")
    parser.add_argument("inputs", type=Path, help="frozen inputs directory containing original and pilot")
    parser.add_argument("--before", required=True, help="unique statement immediately before rendering")
    parser.add_argument("--report", required=True, help="completed report variable at that statement")
    result = measure(**vars(parser.parse_args()))
    print(json.dumps(result, indent=2))
    summary = result["summary"]
    raise SystemExit(0 if summary["complete"] and summary["independent"]["detected"] == list(CATALOGUE) else 1)
