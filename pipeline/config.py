"""Read-only verification inputs, including agentic-loop detection and manifest rules."""
import hashlib
import json
import os
import re
import shlex
from copy import deepcopy
from pathlib import Path

from . import acceptance, boundary, policy
from .privacy import sensitive_name


_MAKE_RULE = re.compile(r"^([A-Za-z0-9_./-][A-Za-z0-9_./ -]*?)\s*::?(?![:=])")


class MissingMandatoryChecks(ValueError):
    """No non-optional verification steps are available yet."""


def _file(root: Path, name: str) -> Path | None:
    """Resolve optional inputs without following an escape or hiding a broken link."""
    path = root / name
    try:
        resolved = path.resolve()
        if not resolved.is_relative_to(root) or ".git" in resolved.relative_to(root).parts:
            raise ValueError(f"unsafe project input: {name}")
        if not path.exists() and not path.is_symlink():
            return None
        if not resolved.is_file():
            raise ValueError(f"expected a regular file: {name}")
        return resolved
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"cannot resolve project input: {name}") from exc


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read {path.name}") from exc


def _object(path: Path) -> dict:
    data = json.loads(_read(path))
    if not isinstance(data, dict):
        raise ValueError(f"expected JSON object in {path.name}")
    return data


def _node_steps(root: Path, package: Path) -> list:
    pkg = _object(package)
    scripts = pkg.get("scripts") or {}
    if not isinstance(scripts, dict):
        raise ValueError("invalid package scripts")
    if (root / "pnpm-lock.yaml").exists():
        pm = "pnpm"
    elif (root / "yarn.lock").exists():
        pm = "yarn"
    elif (root / "bun.lockb").exists() or (root / "bun.lock").exists():
        pm = "bun"
    else:
        pm = "npm"
    steps = []
    for name in ("build", "typecheck", "lint", "test"):
        body = scripts.get(name, "")
        if not isinstance(body, str):
            raise ValueError(f"invalid package script: {name}")
        if not body or "no test specified" in body:
            continue
        for script in ("pre" + name, name, "post" + name):
            if script in scripts and policy.check_command(scripts[script]):
                raise ValueError(f"unsafe package script: {script}")
        step = {"name": name, "cmd": f"{pm} run {name}"}
        if name == "build":
            step["blocking"] = True
        steps.append(step)
    return steps


def _make_targets(root: Path) -> set:
    mk = _file(root, "Makefile")
    if mk is None:
        return set()
    targets = set()
    for line in _read(mk).splitlines():
        # `name:` or `name::` rules; not `name := value` / `name ::= value` assignments.
        m = _MAKE_RULE.match(line)
        if m:
            targets.update(t for t in m.group(1).split() if not t.startswith("."))
    return targets


def detect(root: Path) -> list:
    """Best-effort command detection. The orchestrator confirms the result with the user."""
    root = root.resolve()
    if _file(root, "go.mod"):
        return [
            {"name": "build", "cmd": "go build ./...", "blocking": True},
            {"name": "vet", "cmd": "go vet ./..."},
            {"name": "lint", "cmd": "golangci-lint run", "requires": "golangci-lint", "optional": True},
            {"name": "test", "cmd": "go test ./...", "timeout": 1800},
        ]
    if _file(root, "Cargo.toml"):
        return [
            {"name": "build", "cmd": "cargo build --all-targets", "blocking": True},
            {"name": "lint", "cmd": "cargo clippy --all-targets -- -D warnings",
             "requires": "cargo-clippy", "optional": True},
            {"name": "test", "cmd": "cargo test"},
        ]
    if package := _file(root, "package.json"):
        steps = _node_steps(root, package)
        if steps:
            return steps
    if any((root / f).exists() for f in ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt")):
        steps = [{"name": "lint", "cmd": "ruff check .", "requires": "ruff", "optional": True}]
        project = _file(root, "pyproject.toml")
        if (root / "mypy.ini").exists() or (project and "[tool.mypy]" in _read(project)):
            steps.append({"name": "typecheck", "cmd": "mypy .", "requires": "mypy"})
        steps.append({"name": "test", "cmd": "python3 -m pytest -q"})
        return steps
    targets = _make_targets(root)
    steps = []
    for name in ("build", "lint", "test"):
        if name in targets:
            step = {"name": name, "cmd": f"make {name}"}
            if name == "build":
                step["blocking"] = True
            steps.append(step)
    return steps


MANIFEST_SECTIONS = ("documents", "entrypoints")


def _inside(resolved: Path, boundary: Path) -> bool:
    try:
        return os.path.commonpath([str(resolved), str(boundary)]) == str(boundary)
    except ValueError:
        return False


def _manifest_path_error(root: Path, rel: str, kind: str) -> tuple:
    """Return (rule, reason) for an invalid manifest path, or ("", "") when acceptable."""
    if "\x00" in rel:
        return "invalid-path", "path contains a NUL byte"
    if os.path.isabs(rel) or re.match(r"^[A-Za-z]:[\\/]", rel):
        return "invalid-path", "path must be relative to the project root"
    directory = rel.endswith("/")
    parts = (rel[:-1] if directory else rel).split("/")
    if not rel.strip() or any(p in ("", ".", "..") for p in parts):
        return "invalid-path", "path must be a normalized relative path without '.' or '..' segments"
    if ".git" in parts:
        return "invalid-path", "path must not point into .git"
    resolved_root = root.resolve()
    try:
        resolved = root.joinpath(*parts).resolve()
    except (OSError, RuntimeError):
        return "invalid-path", "path cannot be resolved"
    if not _inside(resolved, resolved_root):
        return "escape", "path resolves outside the project root (symlink escape)"
    if ".git" in resolved.relative_to(resolved_root).parts:
        return "invalid-path", "path resolves into .git"
    if not resolved.exists():
        return "missing-path", "path does not exist"
    if directory:
        return ("", "") if resolved.is_dir() else ("invalid-path", "trailing slash requires a directory")
    if kind == "documents" and not resolved.is_file():
        return "invalid-path", "documents[].path must be a file"
    if kind == "entrypoints" and not (os.path.isfile(str(resolved)) or os.path.isdir(str(resolved))):
        return "invalid-path", "entrypoints[].path must be a file or directory"
    return "", ""


def _manifest_result(path: str) -> dict:
    return {"ok": False, "path": path, "documents": 0, "entrypoints": 0, "errors": []}


def check_manifest(root: Path, *, include_data=False) -> dict:
    """Validate .llm/manifest.json without writing anything (no state, lock or cache)."""
    def error(rule, reason):
        result = _manifest_result(".llm/manifest.json")
        result["errors"].append({"rule": rule, "reason": reason})
        return result

    path = root / ".llm" / "manifest.json"
    if not path.exists() and not path.is_symlink():
        return error("missing-manifest", ".llm/manifest.json does not exist")
    try:
        target = path.resolve()
    except (OSError, RuntimeError):
        return error("invalid-path", "cannot resolve manifest path")
    if not _inside(target, root.resolve()) or ".git" in target.relative_to(root.resolve()).parts:
        return error("escape", ".llm/manifest.json resolves outside the project root")
    try:
        if not target.is_file():
            return error("unreadable", "manifest must be a regular file")
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        return error("unreadable", "manifest cannot be read: %s" % exc)
    except ValueError as exc:
        return error("invalid-json", "manifest is not valid JSON: %s" % exc)
    return _validate_manifest(root, data, ".llm/manifest.json", include_data=include_data)


def _validate_manifest(root: Path, data, source: str, *, include_data: bool) -> dict:
    result = _manifest_result(source)
    errors = result["errors"]

    def add(rule, reason, **fields):
        errors.append({**fields, "rule": rule, "reason": reason})

    if not isinstance(data, dict):
        add("schema", "manifest root must be a JSON object")
        return result
    if "version" in data and (isinstance(data["version"], bool) or not isinstance(data["version"], int)):
        add("schema", "version must be an integer", field="version")
    if "module" in data and not isinstance(data["module"], str):
        add("schema", "module must be a string", field="module")
    if not any(kind in data for kind in MANIFEST_SECTIONS):
        add("schema", "manifest must declare a documents and/or entrypoints array")

    for kind in MANIFEST_SECTIONS:
        if kind not in data:
            continue
        items = data[kind]
        if not isinstance(items, list):
            add("schema", "%s must be an array" % kind, section=kind)
            continue
        result[kind] = len(items)
        seen_ids = {}
        for index, entry in enumerate(items):
            where = {"section": kind, "index": index}
            if not isinstance(entry, dict):
                add("schema", "%s[%d] must be an object" % (kind, index), **where)
                continue
            ident = entry.get("id")
            if isinstance(ident, str) and ident:
                where["id"] = ident
                if ident in seen_ids:
                    add("duplicate-id", "id %r already used by %s" % (ident, seen_ids[ident]), **where)
                else:
                    seen_ids[ident] = "%s[%d]" % (kind, index)
            for field in ("id", "path", "title"):
                value = entry.get(field)
                if not isinstance(value, str) or not value.strip():
                    add("schema", "%s[%d] needs a non-empty string %r" % (kind, index, field),
                        field=field, **where)
            for field in ("summary",):
                if field in entry and not isinstance(entry[field], str):
                    add("schema", "%s[%d].%s must be a string" % (kind, index, field), field=field, **where)
            for field in ("tags", "related"):
                value = entry.get(field)
                if field in entry and not (
                        isinstance(value, list) and all(isinstance(v, str) for v in value)):
                    add("schema", "%s[%d].%s must be an array of strings" % (kind, index, field),
                        field=field, **where)
            rel = entry.get("path")
            if not isinstance(rel, str) or not rel.strip():
                continue
            where["path"] = rel
            rule, reason = _manifest_path_error(root, rel, kind)
            if rule:
                add(rule, reason, **where)
    result["ok"] = not errors
    if include_data and result["ok"]:
        result["data"] = data
    return result


def _instructions(root: Path) -> dict:
    """Return relative paths with content hashes. CI text is never run as a command."""
    names = ["AGENTS.md", "CONTRIBUTING.md", ".gitlab-ci.yml", ".gitlab-ci.yaml",
             "Jenkinsfile", ".circleci/config.yml", "azure-pipelines.yml", ".travis.yml",
             "bitbucket-pipelines.yml"]
    for folder in (".github/workflows", ".gitea/workflows", ".forgejo/workflows"):
        directory = root / folder
        try:
            resolved = directory.resolve()
            if not resolved.is_relative_to(root) or ".git" in resolved.relative_to(root).parts:
                raise ValueError(f"unsafe CI directory: {folder}")
            if directory.exists() or directory.is_symlink():
                names.extend(f"{folder}/{p.name}" for p in directory.iterdir()
                             if p.suffix in {".yml", ".yaml"})
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"cannot inspect {folder}") from exc
    result = {}
    for name in sorted(names):
        if path := _file(root, name):
            result[name] = hashlib.sha256(_read(path).encode()).hexdigest()
    return result


def _protected_inputs(step):
    names = step["protected_inputs"]
    if (not isinstance(names, list) or not 1 <= len(names) <= 256
            or any(not isinstance(name, str) or not name.isprintable() or name != str(Path(name))
                   or Path(name).is_absolute() or ".." in Path(name).parts
                   or any(sensitive_name(part) for part in Path(name).parts) for name in names)
            or len(set(names)) != len(names)):
        raise ValueError("invalid protected verification inputs")
    return names


def _layer(source, label: str) -> dict:
    if source is None:
        return {}
    data = _object(source) if isinstance(source, Path) else deepcopy(source)
    if not isinstance(data, dict):
        raise ValueError(f"{label} must be an object")
    allowed = {"steps", "local_checks", "timeout_s", "instructions", "schema",
               "fingerprint_exclude", "required_steps"}
    if label == "local":
        allowed.add("manifest")
    if unknown := data.keys() - allowed:
        raise ValueError(f"unsupported {label} settings: {sorted(unknown)}")
    if type(data.get("schema", 1)) is not int or data.get("schema", 1) != 1:
        raise ValueError(f"invalid {label} schema")
    if "timeout_s" in data and (type(data["timeout_s"]) is not int or data["timeout_s"] <= 0):
        raise ValueError(f"invalid {label} timeout")
    for field in ("instructions", "required_steps", "fingerprint_exclude"):
        values = data.get(field, [])
        if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
            raise ValueError(f"invalid {label} {field}")
    if "fingerprint_exclude" in data and label != "repository":
        raise ValueError("external settings cannot exclude project files from verification")
    errors = policy.preflight({"steps": [], **data})
    if errors:
        raise ValueError(f"{label}: {errors[0]['reason']}")
    for field in ("steps", "local_checks"):
        seen = set()
        for step in data.get(field, []):
            name = step["name"]
            fields = {"name", "cmd", "timeout", "requires", "optional", "blocking"}
            if field == "local_checks":
                fields.add("paths")
            if "boundary" in step:
                if (label != "repository" or field != "steps" or step.get("blocking") is not True
                        or step.get("optional") or "inventory" in step):
                    raise ValueError("boundary requires a mandatory blocking repository step")
                fields.update(("boundary", "protected_inputs"))
                step.setdefault("protected_inputs", [step["boundary"]])
                if step["boundary"] not in _protected_inputs(step):
                    raise ValueError("boundary oracle must be a protected input")
            if field == "steps" and "inventory" in step:
                fields.add("inventory")
                if step.get("optional"):
                    raise ValueError("inventory requires a mandatory check")
                acceptance.validate_inventory(step["inventory"])
                if "protected_inputs" in step:
                    fields.add("protected_inputs")
                    _protected_inputs(step)
            if step.keys() - fields:
                raise ValueError(f"unsupported settings for {name}")
            if name in seen:
                raise ValueError(f"duplicate {label} {field} name: {name}")
            seen.add(name)
            for flag in ("blocking", "optional"):
                if flag in step and type(step[flag]) is not bool:
                    raise ValueError(f"invalid {flag} for {name}")
            if "timeout" in step and (type(step["timeout"]) is not int or step["timeout"] <= 0):
                raise ValueError(f"invalid timeout for {name}")
            if "requires" in step and (not isinstance(step["requires"], str) or not step["requires"].strip()):
                raise ValueError(f"invalid requires for {name}")
    return data


def _repository(root):
    verify = _file(root, ".llm/verify.json")
    repo = _layer(verify or {"steps": detect(root)}, "repository")
    if verify and not repo.get("steps"):
        raise ValueError("repository verification steps missing")
    return repo


def _relative(root, cwd, value):
    """Only literal project paths can identify a verification input."""
    if (not value or value == "-" or Path(value).is_absolute()
            or re.search(r"[$`*?\[{}~\\\x00]", value)):
        raise ValueError("ambiguous verification path")
    try:
        # The baseline is a set of resolved file digests. A symlink at any
        # component could exchange two operands without changing that set.
        path = cwd
        for part in Path(value).parts:
            path /= part
            if path.is_symlink():
                raise ValueError("ambiguous symlink in verification path")
        path = path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError("cannot resolve verification path") from exc
    if not path.is_relative_to(root) or ".git" in path.relative_to(root).parts:
        raise ValueError("verification path outside project")
    return path


def _directory(root, cwd, value):
    path = _relative(root, cwd, value)
    if not path.is_dir():
        raise ValueError("missing verification directory")
    return path


def _make_invocation(root, cwd, rest):
    files, targets = [], []
    args = iter(rest)
    for arg in args:
        if arg == "--":
            targets.extend(args)
            break
        key, sep, value = arg.partition("=")
        if arg.startswith(("-C", "-f")):
            key, value = arg[:2], arg[2:] or next(args, "")
        elif key in ("--directory", "--file", "--makefile"):
            value = value if sep else next(args, "")
        elif arg.startswith("-"):
            if (key.startswith(("--eval", "-E")) or re.match(r"^-[^-].*[Cf]", key)
                    or any(option.startswith(key) for option in ("--directory", "--file", "--makefile"))):
                raise ValueError("ambiguous make options")
            if arg in policy._MAKE_VALUE_OPTS:
                next(args, None)
            continue
        else:
            if not policy._ASSIGNMENT.match(arg):
                targets.append(arg)
            continue
        if key in ("-C", "--directory"):
            cwd = _directory(root, cwd, value)
        else:
            files.append(value)
    if not files:
        files = [next((name for name in ("GNUmakefile", "makefile", "Makefile")
                       if (cwd / name).exists()), "Makefile")]
    return cwd, files, targets


def _make_commands(text, targets):
    """Inspect ordinary recipes and their prerequisites without running make."""
    rules = {}
    current = []
    for line in text.replace("\\\n", " ").splitlines():
        if line.startswith("\t"):
            for name in current:
                rules[name][1].append(line.strip())
        elif match := _MAKE_RULE.match(line):
            current = match[1].split()
            deps, _, inline = line[match.end():].partition(";")
            for name in current:
                prerequisites, commands = rules.setdefault(name, ([], []))
                prerequisites.extend(deps.partition("#")[0].split())
                if inline:
                    commands.append(inline.strip())
        elif line.strip() and not line.lstrip().startswith("#"):
            current = []
    pending = targets.copy() or [next((key for key in rules if not key.startswith(".")), "")]
    seen = set()
    while pending:
        target = pending.pop()
        if target in seen or target not in rules:
            continue
        seen.add(target)
        deps, commands = rules[target]
        pending.extend(deps)
        for command in commands:
            yield command.lstrip("@+-").replace("$(MAKE)", "make").replace("${MAKE}", "make")


def _package_invocation(root, cwd, tool, rest):
    """Resolve package options before the argument separator, including npm exec."""
    directories = {"npm": ("--prefix",), "pnpm": ("-C", "--dir"),
                   "yarn": ("--cwd",), "bun": ("--cwd",)}
    selected = False
    operands = []
    args = iter(rest)
    for arg in args:
        if arg == "--":
            if len(operands) < 2:
                operands.extend(args)
            break
        key, sep, value = arg.partition("=")
        if arg.startswith("-C") and len(arg) > 2:
            key, sep, value = "-C", "=", arg[2:]
        if key in directories[tool]:
            if selected:
                raise ValueError("multiple package directories")
            cwd = _directory(root, cwd, value if sep else next(args, ""))
            selected = True
        elif key in ("--registry", "--cache", "--userconfig", "--loglevel"):
            if not sep:
                next(args, None)
        elif (key in ("--prefix", "--cwd", "--dir", "--directory", "-C", "--workspace", "--workspaces",
                      "--filter", "--recursive", "--global", "-g", "-r", "--script-shell")
              or key.startswith(("-w", "-F")) or (key.startswith("--") and "--prefix".startswith(key))):
            raise ValueError("ambiguous package script location")
        elif arg.startswith("-"):
            if not operands or operands in (["run"], ["run-script"]):
                if key not in ("--silent", "-s", "--verbose", "--offline", "--if-present",
                               "--ignore-scripts", "--foreground-scripts", "--no-color",
                               "--color", "--help", "-h", "--version", "-v", "--no-progress"):
                    raise ValueError("ambiguous package script options")
        elif arg == "exec" and not operands:
            inner = list(args)
            if inner[:1] == ["--"]:
                inner = inner[1:]
            if len(inner) == 2 and inner[0] in ("-c", "--call"):
                return cwd, "", inner[1]
            if not inner or inner[0].startswith("-"):
                raise ValueError("ambiguous package exec command")
            return cwd, "", shlex.join(inner)
        else:
            operands.append(arg)
    if not operands:
        return cwd, "", None
    name = operands[0]
    if name in ("run", "run-script"):
        name = operands[1] if len(operands) > 1 else ""
    elif tool == "npm" and name in ("t", "tst"):
        name = "test"
    if re.search(r"[$`*?\[{}]", name):
        raise ValueError("ambiguous package script name")
    return cwd, name, None


def _module_paths(root, cwd, module):
    """Find local Python sources without importing the module or its parents."""
    parts = module.split(".")
    if not all(re.fullmatch(r"[\w-]+", part) for part in parts):
        raise ValueError("ambiguous Python module")
    base = Path()
    candidates = []
    for part in parts:
        base /= part
        candidates.extend((base / "__init__.py", base.with_suffix(".py")))
    candidates.append(base / "__main__.py")
    return [str(name) for name in candidates if _file(root, str(cwd.relative_to(root) / name))]


def _interpreter_script(tool, args):
    """Return a script operand list, or the module name for Python -m."""
    i = 0
    preloads = []
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == "--":
            return preloads + args[i:i + 1]
        if not arg.startswith("-") or arg == "-":
            return [*preloads, arg]
        if tool == "node":
            key, sep, value = arg.partition("=")
            if key in ("-e", "--eval", "-pe"):
                if (sep and not value) or (not sep and i == len(args)):
                    raise ValueError("missing interpreter expression")
                return preloads
            if key in ("-p", "--print"):
                # Node accepts a following expression only if it isn't another option.
                if i < len(args) and not args[i].startswith("-"):
                    if i + 1 < len(args) and args[i].startswith(("$", "`", "*", "?", "[")):
                        raise ValueError("ambiguous Node print expression")
                    return preloads
                continue
            if arg in ("-c", "--check", "--test", "--no-warnings", "--trace-warnings",
                       "--enable-source-maps", "--experimental-vm-modules", "--experimental-strip-types",
                       "--no-experimental-strip-types", "-v", "--version", "-h", "--help"):
                continue
            if key in ("-r", "--require", "--import", "--loader", "--experimental-loader"):
                if not sep:
                    value = args[i] if i < len(args) else ""
                    i += 1
                if value.startswith(("./", "../")):
                    if re.search(r"[#%:]", value):
                        raise ValueError("ambiguous local Node preload")
                    preloads.append(value)
                elif not re.fullmatch(r"(?:node:|@[\w.-]+/)?[\w][\w.-]*(?:/[\w.-]+)*", value):
                    raise ValueError("ambiguous Node preload")
                continue
            if key not in ("-C", "--conditions", "--input-type", "--env-file", "--env-file-if-exists",
                           "--test-reporter", "--test-name-pattern", "--test-concurrency"):
                raise ValueError("ambiguous Node interpreter option")
            if sep:
                if not value:
                    raise ValueError("missing interpreter option value")
                continue
        elif arg in ("--help", "--help-env", "--help-xoptions", "--help-all", "--version"):
            continue
        elif arg != "--check-hash-based-pycs":
            # Python short options can be bundled, with an attached or separate value.
            match = policy._PY_OPTION.fullmatch(arg)
            if not match:
                raise ValueError("ambiguous Python interpreter option")
            option, attached = match.groups()
            if option in ("c", "m"):
                if not attached and i == len(args):
                    raise ValueError("missing interpreter expression or module")
                if option == "m":
                    return attached or args[i]
                return []
            if not option or attached:
                continue
        if i == len(args) or not args[i] or re.search(r"[$`*?\[{}]", args[i]):
            raise ValueError("missing or ambiguous interpreter option value")
        i += 1
    return preloads


def _check_executable(root, word, *, wrapper):
    """Only external commands can be classified by their tool or wrapper name."""
    if word not in ("[", "[[") and re.search(r"[$`*?\[{}~\\\x00]", word):
        raise ValueError("dynamic verification executable")
    path = Path(word)
    if not path.is_absolute():
        tool = path.name
        if "/" in word and (wrapper or tool in policy._RUNNERS or tool in policy._SHELLS
                or tool in ("find", "npm", "pnpm", "yarn", "bun", "make", "gmake", "source", "node")
                or policy._PYTHON.fullmatch(tool)):
            raise ValueError("ambiguous relative verification executable")
        return
    try:
        if any(part.resolve().is_relative_to(root) for part in (path, *path.parents)):
            raise ValueError("absolute project executable in verification command")
    except (OSError, RuntimeError) as exc:
        raise ValueError("cannot resolve verification executable") from exc


def _script_inputs(root, commands):
    """Traverse selected scripts, preserving the invocation directory at each edge."""
    pending = [(root, command) for command in commands]
    seen = set()
    while pending:
        cwd, command = pending.pop()
        if (cwd, command) in seen:
            continue
        seen.add((cwd, command))
        if policy.check_command(command):
            raise ValueError("unsafe verification script")
        text = policy._strip_comments(command.replace("\\\n", "")).strip()
        # Only a leading, successful cd has a unique directory for the remaining chain.
        first = next(iter(policy._strip_quotes_aware_split(text)), "")
        if first.strip().startswith("cd ") and text[len(first):].startswith("&&"):
            words, _ = policy._lex_words(first)
            if len(words) != 2 or words[1].startswith("-") or "||" in text or ";" in text or "\n" in text:
                raise ValueError("ambiguous verification directory change")
            pending.append((_directory(root, cwd, words[1]), text[len(first) + 2:]))
            continue
        pending.extend((cwd, inner) for inner in policy._extract_substitutions(text))
        for words, _ in policy._command_parts(text):
            directories, executables = [], []
            args, error = policy._unwrap_wrappers(words, directories=directories, executables=executables)
            if error or any(re.match(r"(?i)(npm_config_(prefix|workspace|workspaces)|MAKEFLAGS|MAKEFILES)=",
                                     word) for word in words[:len(words) - len(args)]):
                raise ValueError("ambiguous verification command")
            # Check wrappers too, before dispatching on trusted tool basenames.
            for index, word in enumerate(executables):
                _check_executable(root, word, wrapper=not args or index < len(executables) - 1)
            if not args:
                continue
            directory = cwd
            for value in directories:
                directory = _directory(root, directory, value)
            tool, rest = os.path.basename(args[0]), args[1:]
            if tool in ("cd", "pushd", "popd"):
                raise ValueError("ambiguous verification directory change")
            if tool == "find":
                for action, inner in policy._find_commands(rest):
                    if action.endswith("dir") or not inner or "{}" in inner[0]:
                        raise ValueError("ambiguous find invocation")
                    pending.append((directory, shlex.join(inner)))
                continue
            if tool in policy._RUNNERS:
                inner, payload, selected = policy._runner_invocation(tool, rest)
                if selected is not None:
                    directory = _directory(root, directory, selected)
                if inner is not None:
                    pending.append((directory, payload if payload is not None else shlex.join(inner)))
                continue
            if tool in ("npm", "pnpm", "yarn", "bun"):
                directory, name, payload = _package_invocation(root, directory, tool, rest)
                if payload is not None:
                    pending.append((directory, payload))
                if not name:
                    continue
                relative = directory.relative_to(root) / "package.json"
                package = _file(root, str(relative))
                if not package:
                    raise ValueError("missing verification package")
                scripts = _object(package).get("scripts", {})
                if not isinstance(scripts, dict):
                    raise ValueError("invalid package scripts")
                for key in ("pre" + name, name, "post" + name):
                    if key in scripts:
                        body = scripts[key]
                        if not isinstance(body, str):
                            raise ValueError("invalid package script")
                        pending.append((directory, body))
                        yield ("script", str(relative), key, body)
                continue
            if tool in ("make", "gmake"):
                directory, paths, targets = _make_invocation(root, directory, rest)
            elif tool in policy._SHELLS:
                payload, script = policy._shell_invocation(rest)
                if payload is not None:
                    pending.append((directory, payload))
                    continue
                paths = script[:1]
            elif tool in ("source", "."):
                if rest[:1] == ["--"]:
                    rest = rest[1:]
                if not rest or rest[0].startswith("-") or "/" not in rest[0]:
                    raise ValueError("ambiguous sourced script path")
                paths = rest[:1]
            elif tool == "node" or policy._PYTHON.fullmatch(tool):
                paths = _interpreter_script(tool, rest)
                if isinstance(paths, str):
                    module = paths
                    paths = _module_paths(root, directory, module)
                    # Pin the resolution too, including absence of local shadows.
                    yield ("module", str(directory.relative_to(root)), module, tuple(paths))
                    if module.removesuffix(".__main__") == "uv":
                        pending.append((directory, shlex.join(["uv", *policy._python_arguments(rest)[2:]])))
            else:
                paths = [args[0]] if "/" in args[0] and not Path(args[0]).is_absolute() else []
            makefiles = []
            for name in paths:
                path = _relative(root, directory, name)
                if not path.is_file():
                    raise ValueError("missing verification script")
                try:
                    with path.open("rb") as source:
                        header = source.readline(256)
                        source.seek(0)
                        digest = hashlib.file_digest(source, "sha256").hexdigest()
                except OSError as exc:
                    raise ValueError("cannot read verification script") from exc
                yield ("file", str(path.relative_to(root)), digest)
                if tool in ("make", "gmake"):
                    makefiles.append(_read(path))
                elif (tool in policy._SHELLS or tool in ("source", ".") or path.suffix in (".sh", ".bash", ".zsh")
                      or re.match(rb"^#!.*\b(?:bash|sh|zsh|dash|ksh|ash)\b", header)):
                    pending.append((directory, _read(path)))
            if makefiles:
                pending.extend((directory, body) for body in _make_commands("\n".join(makefiles), targets))


INVENTORY_PIN = hashlib.sha256(b"project.inventory.v1").hexdigest()


def protected_digest(root, step, *, oracle=None):
    """Bind protected checks to scripts and data, retaining the exact oracle used if requested."""
    files = []
    for name in _protected_inputs(step):
        path = _relative(root, root, name)
        if not path.is_file():
            raise ValueError("missing protected verification input")
        if name == step.get("boundary"):
            digest, expected = boundary.oracle(path)
            files.append((name, digest, boundary.SUITE))
            if oracle is not None:
                oracle.update(expected)
            continue
        try:
            with path.open("rb") as source:
                files.append((name, hashlib.file_digest(source, "sha256").hexdigest()))
        except OSError as exc:
            raise ValueError("cannot read protected verification input") from exc
    scripts = sorted(set(_script_inputs(root, [step["cmd"]])))
    binding = ("protected_inputs", step["name"], step["cmd"], sorted(files), scripts)
    return hashlib.sha256(json.dumps(binding).encode()).hexdigest()


def protected_digests(root, steps):
    return {s["name"]: protected_digest(root, s) for s in steps if "protected_inputs" in s}


def check_pins(cfg):
    return sorted(set(inventory_pins(cfg["steps"])).union(cfg.get("protected_digests", {}).values()))


def inventory_pins(steps):
    """Pin individual cases so adding coverage does not relax a previous requirement."""
    inputs = set()
    for step in steps:
        if "inventory" not in step:
            continue
        spec = step["inventory"]
        inputs.add(INVENTORY_PIN)
        base = ("inventory", step["name"], step["cmd"])
        cases = [(kind, name) for kind in ("tests", "subtests") for name in spec.get(kind, [])]
        if not spec.get("allow_skips", False):
            cases.append(("no_skips", True))
        for case in cases:
            inputs.add(hashlib.sha256(json.dumps(base + case).encode()).hexdigest())
    return sorted(inputs)


def _step_pin(step):
    return hashlib.sha256(json.dumps(("step", step["name"], step["cmd"])).encode()).hexdigest()


def _requirements(root, repo, hashes, protected=None):
    """Persist only digests, comparing individual requirements to allow additions."""
    steps = [step for step in repo.get("steps", []) if not step.get("optional")]
    inputs = [("blocking", step["name"]) for step in steps if step.get("blocking")]
    inputs.extend(("required", name) for name in repo.get("required_steps", []))
    inputs.extend(("instruction", text) for text in repo.get("instructions", []))
    inputs.extend(("ci", name, digest) for name, digest in hashes.items())
    inputs.extend(_script_inputs(root, (step["cmd"] for step in steps)))
    pins = {hashlib.sha256(json.dumps(item).encode()).hexdigest() for item in inputs}
    if protected is None:
        protected = protected_digests(root, steps)
    return sorted(pins.union(map(_step_pin, steps), inventory_pins(steps), protected.values()))


def verification_requirements(root: Path) -> list:
    """Pin the clean bound checkout, even if it still needs bootstrap checks."""
    return _requirements(root, _repository(root), _instructions(root))


def resolve_config(root: Path, *, local=None, company=None, global_config=None,
                   restrictions=None, baseline=None, acceptance_names=(), pinned_steps=()) -> dict:
    """Merge verification rules without changing the checkout.

    Layers are dictionaries or paths to JSON files. Named steps take precedence
    as whole units. Repository rules cannot be replaced. All required_steps are
    cumulative and must be present in the full, non-optional check set. A local
    manifest supplies the project map only when the repository has none.
    """
    try:
        root = root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("missing project root") from exc
    if not root.is_dir():
        raise ValueError("missing project root")
    repo = _repository(root)
    task = _layer(restrictions, "restrictions")
    project = _layer(local, "local")
    layers = [task, repo, project, _layer(company, "company"),
              _layer(global_config, "global")]
    hashes = _instructions(root)
    report = None
    if _file(root, ".llm/manifest.json"):
        report = check_manifest(root, include_data=True)
    elif "manifest" in project:
        report = _validate_manifest(root, project["manifest"], "local.manifest", include_data=True)
    if report is not None and not report["ok"]:
        raise ValueError(f"invalid manifest: {report['errors'][0]['reason']}")
    instructions = list(hashes)
    for layer in layers:
        instructions.extend(layer.get("instructions", []))
    cfg = {
        "schema": 1,
        "timeout_s": next((layer["timeout_s"] for layer in layers if "timeout_s" in layer), 900),
        "instructions": list(dict.fromkeys(instructions)),
        "instruction_digests": hashes,
        "manifest": report["data"] if report is not None else None,
    }
    if "fingerprint_exclude" in repo:
        cfg["fingerprint_exclude"] = repo["fingerprint_exclude"]
    for field in ("steps", "local_checks"):
        mandatory = {step["name"]: step for step in repo.get(field, [])}
        selected = mandatory.copy()
        for layer in layers:
            for step in layer.get(field, []):
                name = step["name"]
                if name in mandatory and mandatory[name] != step:
                    raise ValueError(f"cannot override repository {field}: {name}")
                if (name in selected and selected[name] != step
                        and ("inventory" in step or "inventory" in selected[name])):
                    raise ValueError("cannot override mandatory inventory")
                selected.setdefault(name, step)
        cfg[field] = list(selected.values())
    checks = {step["name"] for step in cfg["steps"] if not step.get("optional")}
    if not checks:
        raise MissingMandatoryChecks("missing mandatory verification checks")
    required = {name for layer in layers for name in layer.get("required_steps", [])}
    if missing := required - checks:
        raise ValueError(f"missing required checks: {sorted(missing)}")
    cfg["required_steps"] = sorted(required)
    digests = protected_digests(root, cfg["steps"])
    if digests:
        cfg["protected_digests"] = digests
    if acceptance_names:
        protected = task.get("steps", []) + list(pinned_steps)
        frozen = set(baseline or ())
        cfg["acceptance_steps"] = [s["name"] for s in cfg["steps"]
                                   if s["name"] in acceptance_names and not s.get("optional")
                                   and (s in protected or _step_pin(s) in frozen
                                        and ("protected_inputs" not in s or digests[s["name"]] in frozen))]
    repo_digests = {s["name"]: digests[s["name"]] for s in repo.get("steps", []) if "protected_inputs" in s}
    requirements = _requirements(root, repo, hashes, repo_digests)
    if baseline is not None and not set(baseline).issubset(requirements):
        raise ValueError("mandatory repository verification inputs changed")
    # Local and optional checks need the same preflight, but cannot satisfy a repository pin.
    pinned = {step["cmd"] for step in repo.get("steps", []) if not step.get("optional")}
    commands = {step["cmd"] for step in cfg["steps"] + cfg["local_checks"]} - pinned
    scripts = sorted(set(_script_inputs(root, commands)))
    encoded = json.dumps([cfg, requirements, scripts], sort_keys=True, allow_nan=False)
    cfg["digest"] = hashlib.sha256(encoded.encode()).hexdigest()
    return cfg
