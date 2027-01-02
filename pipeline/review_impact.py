"""Conservative Step 5 projections for regular tracked files, without storing source."""
import ast
import hashlib
import os
from pathlib import Path
import re
import stat
import sys

from . import batch, settings, workspace
from .artifacts import _directory
from .privacy import REDACTED, redact

_LIMIT = 16384
_HELPER = re.compile(r"(?:(?:src|lib|internal)/)?_[a-zA-Z][a-zA-Z0-9_]*\.py")
_TEST = re.compile(r"(?:tests/(?:[a-zA-Z0-9_]+/)*)?test_[a-zA-Z0-9_]+\.py")
_DOCS = re.compile(r"README\.md|docs/(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+\.md")
_STABLE = re.compile(r"(?:(?:src|lib|internal)/)*[a-zA-Z][a-zA-Z0-9_]*\.(?:go|py)")
_REQUIRED = {
    "docs": {"documentation"},
    "tests": {"testing"},
    "refactor": {"quality", "implementation"},
    "logic": {"quality", "implementation", "testing"},
}


def _require(condition):
    if not condition:
        raise ValueError("unproven adaptive review scope")


def _shape(text, tests, helpers):
    """Allow assertion-only tests or one private numeric helper with a stable signature."""
    _require(text.isascii() and "#" not in text)
    module = ast.parse(text)
    compile(module, "<review>", "exec")
    _require(0 < len(list(ast.walk(module))) <= 256)
    if tests:
        imports = []
        subjects = {}
        names = set()
        for fn in module.body:
            if isinstance(fn, ast.ImportFrom) and not names:
                _require(not fn.level and fn.module in helpers and len(fn.names) == 1)
                subject, arity = helpers[fn.module]
                _require(fn.names[0].name == subject and not fn.names[0].asname and subject not in subjects)
                imports.append(ast.dump(fn))
                subjects[subject] = arity
                continue
            _require(isinstance(fn, ast.FunctionDef) and re.fullmatch(r"test_[a-zA-Z0-9_]+", fn.name)
                     and fn.name not in names and not fn.decorator_list and not fn.returns
                     and not getattr(fn, "type_params", ()) and not (fn.args.posonlyargs or fn.args.args
                     or fn.args.kwonlyargs or fn.args.vararg or fn.args.kwarg))
            names.add(fn.name)
            for assertion in fn.body:
                _require(isinstance(assertion, ast.Assert) and assertion.msg is None)
                # Calls must resolve to a checked local helper with matching arguments.
                for node in ast.walk(assertion.test):
                    _require(isinstance(node, (ast.Constant, ast.Compare, ast.cmpop, ast.Call, ast.Name, ast.Load,
                                               ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.UnaryOp, ast.USub)))
                    if isinstance(node, ast.Name):
                        _require(node.id in subjects)
                    if isinstance(node, ast.Call):
                        _require(isinstance(node.func, ast.Name) and subjects.get(node.func.id) == len(node.args)
                                 and not node.keywords and all(isinstance(a, ast.Constant) and type(a.value) is int
                                                               for a in node.args))
        _require(names)
        return imports, None
    _require(len(module.body) == 1)
    fn = module.body[0]
    _require(isinstance(fn, ast.FunctionDef) and re.fullmatch(r"_[a-zA-Z][a-zA-Z0-9_]*", fn.name)
             and not fn.decorator_list and not fn.returns and not getattr(fn, "type_params", ())
             and fn.args.args and not (fn.args.posonlyargs or fn.args.kwonlyargs or fn.args.defaults
             or fn.args.vararg or fn.args.kwarg or any(a.annotation for a in fn.args.args))
             and len(fn.body) <= 2 and isinstance(fn.body[-1], ast.Return))
    args = [a.arg for a in fn.args.args]
    expression = fn.body[-1].value
    if len(fn.body) == 2:
        # Inline a single local immediately returned, without changing evaluation order.
        assignment = fn.body[0]
        _require(isinstance(assignment, ast.Assign) and len(assignment.targets) == 1
                 and isinstance(assignment.targets[0], ast.Name) and isinstance(expression, ast.Name)
                 and assignment.targets[0].id == expression.id and expression.id not in args)
        expression = assignment.value
    _require(expression)
    for node in ast.walk(expression):
        _require(isinstance(node, (ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.UnaryOp, ast.USub,
                                   ast.Compare, ast.cmpop, ast.Name, ast.Constant, ast.Load)))
        if isinstance(node, ast.Name):
            _require(node.id in args)
        if isinstance(node, ast.Constant):
            _require(type(node.value) is int)
    return [fn.name, args], settings.layers_digest(ast.dump(expression))


def _project(path, original, current, helpers):
    if _DOCS.fullmatch(path):
        for text in (original, current):
            _require(text.strip() and all(re.fullmatch(r"(?:#{1,6} )?[a-zA-Z0-9][a-zA-Z0-9 ,.'?!()-]*", line)
                                          for line in text.splitlines() if line))
        return "docs", None, None
    tests = _TEST.fullmatch(path)
    if not tests and _STABLE.fullmatch(path):
        # Stable sources must also exclude consumers of prose, tests and helpers.
        _require(not re.search(r"test|config|setup|build|generated|settings", path, re.I))
        for text in (original, current):
            if path.endswith(".py"):
                _shape(text, False, helpers)
            else:
                _require(re.fullmatch(r"package [a-z][a-zA-Z0-9_]*\s+"
                                      r"(?:func [a-z][a-zA-Z0-9_]*\(\) int\s*\{\s*return [0-9]+\s*\}\s*)+", text))
        return "opaque", None, None
    _require(tests or _HELPER.fullmatch(path))
    baseline, left = _shape(original, tests, helpers)
    signature, right = _shape(current, tests, helpers)
    _require(baseline == signature)
    if not tests:
        module = ".".join(Path(path).with_suffix("").parts)
        if module.partition(".")[0] not in sys.stdlib_module_names:
            helpers[module] = (signature[0], len(signature[1]))
    return ("tests" if tests else "helper"), left, right


def snapshot(root, index, dependencies, tree, *, first):
    """Bind each projection to HEAD, stage zero, mode and the exact captured workspace bytes."""
    _require(index["head"] == index["commit"] and not (index["staged"] or index["untracked"])
             and 0 < len(index["files"]) <= 32 and set(index["files"].values()) == {"M"})
    paths = set(index["files"])
    # Even prose may be runtime input. Only the separately pinned verification
    # config can skip projection, regardless of the declared or detected delta.
    for path, _ in tree:
        if path == ".llm/verify.json" and path not in index["files"]:
            continue
        _require(any(pattern.fullmatch(path) for pattern in (_HELPER, _TEST, _DOCS, _STABLE)))
        paths.add(path)
    _require(len(paths) <= 32)
    projections = {}
    helpers = {}
    # Verify local definitions before resolving imports in any test module.
    for path in sorted(paths, key=lambda p: (bool(_TEST.fullmatch(p)), p)):
        _require(batch.valid_path(root, path) and re.fullmatch(r"[a-zA-Z0-9_./-]+", path))
        entry = workspace._git(root, "ls-tree", "-l", index["head"], "--", path)
        meta, _, name = entry.partition(b"\t")
        _require(name == os.fsencode(path) + b"\n" and meta.startswith(b"100644 blob "))
        mode, _, oid, size = meta.split()
        _require(int(size) <= _LIMIT)
        original = workspace._git(root, "cat-file", "blob", oid.decode())
        parts = Path(path).parts
        with _directory(root, parts[:-1]) as directory:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= _LIMIT
                         and not stat.S_IMODE(info.st_mode) & ~0o666)
                current = stream.read(_LIMIT + 1)
        _require(len(current) == info.st_size and (original != current) == (path in index["files"]))

        def digest(data):
            content = workspace.file_content(info.st_mode, hashlib.sha256(data).digest())
            return workspace.writer_digest(b"H " + mode + b" " + oid + b" 0", content)

        _require(dependencies[settings.layers_digest(path)] == digest(current))
        texts = [data.decode("utf-8") for data in (original, current)]
        _require(all(redact(t) == t and REDACTED not in t for t in texts))
        kind, left, right = _project(path, *texts, helpers)
        _require(first or kind != "opaque" or path not in index["since_previous"])
        if path in index["files"]:
            projections[path] = dict(kind=kind, base=digest(original), original=left, current=right)
    return projections


def required(before, after, dependencies):
    """Take the union of all affected roles. An impact label never authorizes carry."""
    required = set()
    for path in after["since_previous"]:
        new = after["adaptive_v1"][path]
        old = before["adaptive_v1"].get(path)
        if old:
            _require(all(old[k] == new[k] for k in ("base", "kind", "original")))
        else:
            _require(dependencies[settings.layers_digest(path)] == new["base"])
        kind = new["kind"]
        if kind == "helper":
            original = old["current"] if old else new["original"]
            kind = "refactor" if original == new["current"] else "logic"
        required.update(_REQUIRED[kind])
    for label in after["impacts"]:
        required.update(_REQUIRED[{"behavior": "logic"}.get(label, label)])
    return sorted(required)
