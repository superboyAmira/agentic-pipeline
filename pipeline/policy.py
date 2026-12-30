"""Static command preflight ported from agentic-loop/bin/verify-gate.py.

This recognizes known file-changing commands. Opaque scripts still require
review and an independent before/after workspace check by the runner.
"""
import os
import re


_SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "ash"}
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_KEYWORDS = {"if", "then", "elif", "else", "fi", "do", "done", "while", "until", "case", "esac",
             "!", "{", "}", "function"}
_GENERIC_WRITE_FLAGS = {"--fix", "--fix-only", "--write", "--in-place", "--sync", "--sync-session",
                        "--auto-fix", "--write-back", "--apply"}
_W_OPTIONAL_TOOLS = {"gofmt", "gofumpt", "goimports", "shfmt", "prettier", "clang-format", "dprint"}
_INPLACE_SHORT_TOOLS = {"sed", "perl", "ruby"}
_MAKE_VALUE_OPTS = {"-f", "--file", "--makefile", "-C", "--directory", "-I", "-o", "-W", "--what-if", "--new-file",
                    "-E", "--eval"}
# Target/script names that usually rewrite files (make/just/task targets and `npm run <script>`).
_MUTATING_TARGET = re.compile(
    r"(^|[:._-])(fix|lint-fix|fmt|format|write|update|sync|generate|gen|codegen|autofix|prettier|reformat)($|[:._-])",
    re.I)
_GIT_QUERIES = {"diff", "diff-files", "diff-index", "diff-tree", "status", "log", "show",
                "rev-parse", "rev-list", "ls-files", "ls-tree", "merge-base", "describe",
                "show-ref", "for-each-ref", "blame", "grep", "check-ignore", "check-attr", "version"}
_GIT_GLOBAL = {"--no-pager", "-P", "--no-optional-locks", "--no-replace-objects", "--literal-pathspecs",
               "--glob-pathspecs", "--noglob-pathspecs", "--icase-pathspecs"}
_GIT_READONLY_CONFIG = {"--get", "--get-all", "--get-regexp", "--list", "-l"}
_GIT_BRANCH_LIST = {"-a", "--all", "-l", "--list", "-r", "--remotes", "--show-current", "-v", "-vv", "--contains",
                    "--merged", "--no-merged", "--points-at"}
_GIT_BRANCH_FILTERS = {"-l", "--list", "--contains", "--merged", "--no-merged", "--points-at", "--show-current"}

# python -m modules and what they may do
_PYTHON = re.compile(r"(?:python|pypy)(?:[23](?:\.\d+)?)?")
_PY_OPTION = re.compile(r"-[bBdEhiIOPqRsSuvVx?]*(?:([cmWX])(.*))?")
_PY_MODULES_REJECT = {"venv": "creates a virtual environment", "ensurepip": "installs pip packages",
                      "http.server": "starts a server",
                      "build": "builds and writes distribution artifacts", "twine": "publishes packages",
                      "flit": "builds or publishes packages", "hatch": "builds or publishes packages",
                      "pyinstaller": "writes a bundled artifact", "uvicorn": "starts a server",
                      "gunicorn": "starts a server", "django": "runs application management commands",
                      "alembic": "migrates databases", "tox": "creates environments and runs isolated builds",
                      "nox": "creates environments", "pre-commit": "installs or rewrites git hooks"}
_PY_MODULES_CONDITIONAL = {"black": ({"--check", "--diff", "--code", "-c"}, "black rewrites files unless --check/--diff"),
                           "isort": ({"--check", "--diff", "--check-only", "-c"}, "isort rewrites files unless --check/--diff"),
                           "ruff": ({"--check", "--diff"}, "ruff rewrites files unless --check/--diff; use `ruff check`")}
_PY_PIP_READONLY = {"list", "show", "freeze", "check", "debug", "hash", "help", "--version", "-V", "index", "inspect"}
_PY_PACKAGES = {"pip", "conda", "poetry", "pdm", "pipenv"}


def _strip_quotes_aware_split(text: str) -> list:
    """Split shell text on top-level control operators (; && || | & newline), keeping quotes."""
    parts, cur = [], []
    i, n = 0, len(text)
    quote = None
    depth = 0
    while i < n:
        ch = text[i]
        if quote:
            cur.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                cur.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            cur.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            cur.append(ch)
            cur.append(text[i + 1])
            i += 2
            continue
        if ch == "$" and text[i + 1:i + 2] == "(":
            depth += 1
            cur.append(ch)
            cur.append("(")
            i += 2
            continue
        if ch == "(":
            cur.append(ch)
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            cur.append(ch)
            i += 1
            continue
        if depth == 0 and ch in ";|&\n":
            nxt = text[i + 1:i + 2]
            if ch == "&" and (nxt == ">" or nxt.isdigit()):
                cur.append(ch)
                i += 1
                continue
            if nxt == ch and ch in "|&":
                i += 2
            else:
                i += 1
            parts.append("".join(cur))
            cur = []
            continue
        cur.append(ch)
        i += 1
    if cur:
        parts.append("".join(cur))
    return parts


def _extract_substitutions(text: str) -> list:
    """Find command substitutions and unquoted shell process substitutions."""
    found = []
    i, n = 0, len(text)
    quote = None
    while i < n:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                quote = None
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch in ("'", '"'):
            if ch == "'":
                if quote is None:  # inside double quotes an apostrophe is literal, not a quote opener
                    quote = "'"
            elif quote is None:
                quote = '"'
            elif quote == '"':
                quote = None
            # inside single quotes a literal double quote is not a quote opener
            i += 1
            continue
        if ch == "$" and text[i + 1:i + 2] == "(":
            depth, k = 1, i + 2
            while k < n and depth:
                if text[k] == "(":
                    depth += 1
                elif text[k] == ")":
                    depth -= 1
                k += 1
            if depth == 0:
                found.append(text[i + 2:k - 1])
                i = k
                continue
            i += 1
            continue
        if ch in "<>" and quote is None and text[i + 1:i + 2] == "(":
            # Process substitution `<(...)`/`>(...)` runs a command; unquoted only.
            depth, k = 1, i + 2
            while k < n and depth:
                if text[k] == "(":
                    depth += 1
                elif text[k] == ")":
                    depth -= 1
                k += 1
            if depth == 0:
                found.append(text[i + 2:k - 1])
                i = k
                continue
            i += 1
            continue
        if ch == "`":
            k = i + 1
            while k < n and text[k] != "`":
                if text[k] == "\\" and k + 1 < n:
                    k += 2
                    continue
                k += 1
            found.append(text[i + 1:k])
            i = k + 1
            continue
        i += 1
    return found


def _safe_output(target: str) -> bool:
    return target in {"/dev/null", "/dev/stdout", "/dev/stderr"} or bool(
        re.fullmatch(r"/dev/fd/[0-9]+", target))


def _redirect_writes(tok: str, target: str) -> bool:
    if tok.startswith("<") and tok != "<>":
        return False  # reading or here-doc/here-string; `<>` opens read-write and creates a missing file
    if _safe_output(target):
        return False
    if tok in (">&", "<&") and re.fullmatch(r"\d+|-", target):
        return False  # file-descriptor duplication
    return True


_REDIRECT_OP_RE = re.compile(r"&>>|&>|>>|>\||>&|<&|<<-|<<<|<>|<<|>|<")


def _split_lex(segment: str) -> list:
    """Quote-aware split into ('word', text) and ('op', redirect operator) tokens; quotes are stripped."""
    tokens, buf, quoted, i, n = [], [], False, 0, len(segment)
    while i < n:
        ch = segment[i]
        if ch.isspace():
            if buf:
                tokens.append(("word", "".join(buf)))
                buf, quoted = [], False
            i += 1
            continue
        if ch in "'\"":
            j, quoted = i + 1, True
            while j < n and segment[j] != ch:
                if ch == '"' and segment[j] == "\\" and j + 1 < n and segment[j + 1] in '"$`\\\n':
                    j += 2
                    continue
                j += 1
            buf.append(segment[i + 1:j].replace("\\\n", ""))
            i = j + 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(segment[i + 1])
            i += 2
            continue
        is_op = ch in "<>" or (ch == "&" and segment[i + 1:i + 2] == ">")
        if is_op:
            # An unquoted all-digit word right before the operator is a file descriptor, not an argument.
            if buf and not (all(c.isdigit() for c in buf) and not quoted):
                tokens.append(("word", "".join(buf)))
            buf, quoted = [], False
            m = _REDIRECT_OP_RE.match(segment, i)
            tokens.append(("op", m.group(0)))
            i += len(m.group(0))
            continue
        buf.append(ch)
        i += 1
    if buf:
        tokens.append(("word", "".join(buf)))
    return tokens


def _lex_words(segment: str) -> tuple:
    """Split one simple command into (words, redirect reasons), dropping safe redirections."""
    tokens = _split_lex(segment)
    words, redirects = [], []
    i = 0
    while i < len(tokens):
        kind, tok = tokens[i]
        if kind == "op":
            target = tokens[i + 1][1] if i + 1 < len(tokens) and tokens[i + 1][0] == "word" else ""
            if _redirect_writes(tok, target):
                redirects.append(f"`{tok} {target}` redirects output into a file; keep the gate output on stdout")
            i += 2 if target or (i + 1 < len(tokens) and tokens[i + 1][0] == "word") else 1
            continue
        words.append(tok)
        i += 1
    return words, redirects


def _unwrap_wrappers(argv: list, *, directories=None, executables=None) -> tuple:
    """Strip assignments and wrapper commands; return (effective argv, error reason or '')."""
    args = list(argv)
    while args:
        head = args[0]
        base = os.path.basename(head)  # `/usr/bin/env`, `/usr/bin/time` are the same wrappers
        if _ASSIGNMENT.match(head):
            # A substitution on the right-hand side is validated as a command by _extract_substitutions;
            # a plain `name=value` assignment only sets a shell variable. Tokens after an unterminated
            # `$(` (the word splitter cut on whitespace inside the substitution) belong to the value.
            args.pop(0)
            balance = head.count("(") - head.count(")")
            while balance > 0 and args:
                tok = args.pop(0)
                balance += tok.count("(") - tok.count(")")
            continue
        if executables is not None and head not in _KEYWORDS:
            executables.append(head)
        if base in _KEYWORDS:
            args.pop(0)
            continue
        if head.startswith("$") or head.startswith("`"):
            return [], "command name comes from a variable or substitution and cannot be validated"
        if base == "env":
            args.pop(0)
            while args and args[0].startswith("-"):
                flag = args.pop(0)
                if flag == "--":
                    break
                if flag.partition("=")[0] in ("-S", "--split-string") or flag.startswith("-S"):
                    return [], "`env -S`/`--split-string` splits an opaque command string and cannot be validated"
                if flag.startswith("-C") or flag.partition("=")[0] == "--chdir":
                    if flag in ("-C", "--chdir"):
                        directory = args.pop(0) if args else ""
                    else:
                        directory = flag[2:] if flag.startswith("-C") else flag.partition("=")[2]
                    if directories is not None:
                        directories.append(directory)
                elif flag in ("-u", "--unset") and args:
                    args.pop(0)
            continue
        if base in ("sudo", "doas"):
            args.pop(0)
            while args and args[0].startswith("-"):
                flag = args.pop(0)
                if flag.startswith("-D") or flag.partition("=")[0] == "--chdir":
                    return [], "ambiguous privileged command directory"
                if flag in ("-u", "-g", "-C", "-h", "-p", "-r", "-t", "-U", "--user", "--group") and args:
                    args.pop(0)
            continue
        if base == "time":
            args.pop(0)
            while args and args[0].startswith("-"):
                flag = args.pop(0)
                if flag == "--":
                    break
                name, eq, _ = flag.partition("=")
                if name in ("-o", "--output") or (flag.startswith("-o") and not flag.startswith("--")):
                    target = flag.split("=", 1)[1] if eq else (flag[2:] if name == "-o" and len(flag) > 2 else "")
                    if not target and args:
                        target = args.pop(0)
                    if not _safe_output(target):
                        return [], f"`time {name} {target}` writes timing output to a file"
                elif name in ("-f", "--format") and not eq and args:
                    args.pop(0)
            continue
        if base in ("command", "builtin", "exec", "nohup", "setsid", "unbuffer"):
            args.pop(0)
            while args and args[0].startswith("-"):
                flag = args.pop(0)
                if flag == "--":
                    break
                if base == "exec" and not re.fullmatch("-[cl]+", flag):
                    return [], "ambiguous exec options"
            continue
        if base == "nice":
            args.pop(0)
            while args and args[0].startswith("-"):
                flag = args.pop(0)
                if flag in ("-n", "--adjustment") and args:
                    args.pop(0)
            continue
        if base == "timeout":
            args.pop(0)
            while args and args[0].startswith("-"):
                flag = args.pop(0)
                if flag in ("-s", "--signal", "-k", "--kill-after") and args:
                    args.pop(0)
            if args:
                args.pop(0)  # duration
            continue
        if base == "stdbuf":
            args.pop(0)
            while args and args[0].startswith("-"):
                flag = args.pop(0)
                if flag in ("-i", "-o", "-e") and args:
                    args.pop(0)
            continue
        if base == "xargs":
            args.pop(0)
            while args and args[0].startswith("-"):
                flag = args.pop(0)
                if flag in ("-I", "-L", "-n", "-P", "-s", "-E", "-a", "-d", "--arg-file", "--max-args",
                            "--max-lines", "--max-procs", "--max-chars", "--delimiter", "--eof") and args:
                    args.pop(0)
            continue
        if base == "watch":
            args.pop(0)
            while args and args[0].startswith("-"):
                flag = args.pop(0)
                if flag in ("-n", "--interval") and args:
                    args.pop(0)
            continue
        if base == "eval":
            return [], "`eval` runs arbitrary shell code and cannot be validated"
        break
    return args, ""


def _skip_leading_options(args: list, valued=()) -> int:
    """Index of the first operand after leading options. `--` ends options; `--opt=value`, attached short
    values and valued options consume their argument."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            return i + 1
        if not arg.startswith("-") or arg == "-":
            return i
        i += 2 if arg in valued else 1
    return i


def _subcommand(args: list, valued=()) -> tuple:
    """Return (index, word) of the first non-option word, or (-1, '')."""
    i = _skip_leading_options(args, valued)
    return (i, args[i]) if i < len(args) else (-1, "")


def _write_flag(arg: str, tool: str = "") -> bool:
    """True when option `arg` requests rewriting files; golangci-lint accepts an explicit --fix=false."""
    if tool == "golangci-lint" and arg == "--fix=false":
        return False
    return arg.partition("=")[0] in _GENERIC_WRITE_FLAGS


def _flag_present(rest: list, *names: str) -> str:
    for arg in rest:
        for name in names:
            if arg == name or (name.startswith("--") and arg.startswith(name + "=")):
                return arg
    return ""


def _short_flag(arg: str, letter: str) -> bool:
    return arg.startswith("-") and not arg.startswith("--") and len(arg) > 1 and letter in arg[1:]


_GREP_FAMILY = {"grep", "egrep", "fgrep", "rg", "ag"}
_GREP_VALUE_OPTS = {"-e", "-f", "--regexp", "--file", "-m", "--max-count", "-A", "-B", "-C", "--include",
                    "--exclude", "--exclude-dir", "-g", "--glob", "--type", "-t", "--color", "-d", "--directories"}
_COMMENT_PREV = set(" \t\n;|&()<>")


def _strip_comments(text: str) -> str:
    """Remove unquoted shell comments: `#` at word start to end of line; quoted/escaped `#` is kept."""
    out, i, n, quote = [], 0, len(text), None
    while i < n:
        ch = text[i]
        if quote:
            out.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(ch)
            out.append(text[i + 1])
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "#" and (i == 0 or text[i - 1] in _COMMENT_PREV):
            while i < n and text[i] != "\n":
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _grep_option_words(rest: list) -> list:
    """Options of grep-family commands; `--` ends options and `-e/-f` values are patterns, not flags."""
    opts, i = [], 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--":
            break
        if not arg.startswith("-") or arg == "-":
            break  # pattern operand; the rest are files
        opts.append(arg)
        i += 1
        if arg in _GREP_VALUE_OPTS:
            i += 1
    return opts


def _go_flag(arg: str, names: tuple) -> bool:
    """Go flag syntax: `-o x`, `-o=x`, `--o=x`; any value writes a file, caller checks flag position."""
    return arg.partition("=")[0] in names


_GO_GENERATE_BOOL_FLAGS = {"-v", "--v", "-x", "--x", "-race", "--race", "-a", "-trimpath", "-work", "-msan", "-asan"}
_GO_GENERATE_VALUE_FLAGS = {"-run", "--run", "-skip", "--skip", "-tags", "--tags", "-ldflags", "-gcflags",
                            "-asmflags", "-gccgoflags", "-mod", "-modfile", "-buildmode", "-compiler", "-p",
                            "-toolexec", "-overlay", "-pkgdir", "-coverpkg", "-covermode", "-buildvcs"}


def _go_dry_flag_on(arg: str) -> bool:
    """True when `arg` is an apparent `-n` dry-run flag not explicitly turned off."""
    name, eq, val = arg.partition("=")
    return name in ("-n", "--n") and (not eq or val.lower() not in ("false", "0", "f"))


def _go_generate_dry_run(opts: list) -> bool:
    """True only for `go generate` with flags before every package and a non-overridden `-n`."""
    dry, i = False, 0
    while i < len(opts):
        arg = opts[i]
        if not arg.startswith("-") or arg == "-":
            return dry  # a package operand ends the flag list; later flags go to the generator, not go
        if arg == "--":
            return dry
        name, eq, val = arg.partition("=")
        if name in ("-n", "--n"):
            dry = (val.lower() not in ("false", "0", "f")) if eq else True
            i += 1
        elif name in _GO_GENERATE_VALUE_FLAGS and not eq:
            if i + 1 < len(opts) and _go_dry_flag_on(opts[i + 1]):
                return False  # the apparent `-n` is consumed as this flag's value, not a dry run
            i += 2  # value flag: the next token is not a command or dry-run flag
        elif name in _GO_GENERATE_BOOL_FLAGS or eq:
            i += 1
        else:
            # Unknown option without `=`: it may consume the next token as a value, so an apparent -n is ambiguous.
            return False
    return dry


def _check_package_config(name, args):
    """Allow known queries only. Some managers write with plain key/value operands."""
    if name == "conda":
        if args[:1] in (["--show"], ["--show-sources"], ["--describe"]) and all(
                not arg.startswith("-") for arg in args[1:]):
            return ""
    elif name in ("poetry", "pdm"):
        if args in ([], ["--list"]) or (len(args) == 1 and not args[0].startswith("-")):
            return ""
    else:
        operands = [a for a in args if a not in ("--user", "--global", "--site", "--local", "-v", "-q")]
        if operands in (["list"], ["debug"], ["--help"]) or (
                len(operands) == 2 and operands[0] == "get" and not operands[1].startswith("-")):
            return ""
    return f"{name} config can modify configuration"


def _python_arguments(args):
    """Normalize bundled Python options up to the script, -m or -c."""
    rest = list(args)
    while rest and rest[0].startswith("-") and rest[0] != "-":
        flag = rest.pop(0)
        if flag == "--":
            break
        match = _PY_OPTION.fullmatch(flag)
        if match and match[1] in ("m", "c"):
            rest = ["-" + match[1], *([match[2]] if match[2] else []), *rest]
            break
        if flag in ("-Q", "--check-hash-based-pycs") or (match and match[1] in ("W", "X") and not match[2]):
            if not rest:
                break
            rest.pop(0)
    return rest


def _check_python(args: list, depth: int) -> str:
    rest = _python_arguments(args)
    if rest and rest[0] == "-m":
        mod = rest[1] if len(rest) > 1 else ""
        modargs = rest[2:]
        package = mod.removesuffix(".__main__")
        if package in _PY_PACKAGES or package == "uv":
            return _check_tool(package, modargs, depth)
        if mod in _PY_MODULES_REJECT:
            return f"`python -m {mod}` {_PY_MODULES_REJECT[mod]}"
        if mod in _PY_MODULES_CONDITIONAL:
            allowed, msg = _PY_MODULES_CONDITIONAL[mod]
            if any(a in allowed for a in modargs):
                return ""
            if mod == "ruff" and "check" in modargs[:1]:
                return ""
            return msg
        return ""
    if rest and rest[0] == "-c":
        return ""  # inline code cannot be validated statically; the fingerprint catches edits it makes
    script = rest[0] if rest else ""
    base = os.path.basename(script)
    sargs = rest[1:]
    if base == "skill_pack.py" and not _flag_present(sargs, "--check", "--dry-run"):
        return "`skill_pack.py` renders and writes client skill packs"
    if base == "eval.py" and sargs and sargs[0] in ("run", "record", "import", "prune"):
        return f"`eval.py {sargs[0]}` writes evaluation records"
    return ""


def _check_git(args):
    """Reject aliases, unknown global options and plumbing outside the query list."""
    while args and args[0].startswith("-"):
        if args[0] == "-C" and len(args) > 1 and not re.search(r"[$`*?\[{}]", args[1]):
            args = args[2:]
        elif args[0] in _GIT_GLOBAL:
            args = args[1:]
        else:
            return "unsupported git global option"
    if not args:
        return "missing git query"
    sub, *tail = args
    if sub == "branch":
        flags = {a for a in tail if a.startswith("-")}
        if flags <= _GIT_BRANCH_LIST and (all(a.startswith("-") for a in tail) or flags & _GIT_BRANCH_FILTERS):
            return ""
        return "`git branch` may modify refs"
    if sub == "config":
        if tail and tail[0] in ("--local", "--global", "--system", "--worktree"):
            tail = tail[1:]
        if tail and tail[0] in _GIT_READONLY_CONFIG and all(not a.startswith("-") for a in tail[1:]):
            return ""
        return "`git config` requires an explicit read operation"
    if sub not in _GIT_QUERIES:
        return "git command is not an audited read operation"
    for arg in tail:
        if arg == "--":
            break
        # Git accepts abbreviated long options, including --out for --output.
        key = arg.partition("=")[0]
        if (key.startswith("--") and any(opt.startswith(key) for opt in
                ("--output", "--ext-diff", "--textconv", "--open-files-in-pager", "--exec"))
                or (sub == "grep" and _short_flag(arg, "O"))):
            return "git option may write a file or execute an external command"
    return ""


def _check_tool(name: str, rest: list, depth: int) -> str:
    """Return a reason when [name, *rest] can rewrite files, else ''."""
    if name == "go":
        while rest and rest[0].startswith("-"):
            rest = rest[2:] if rest[0] in ("-C", "--C") else rest[1:]
    flags = [a for a in rest if a.startswith("-") and a != "-"]
    if name in _W_OPTIONAL_TOOLS:
        # Go flag style: `-w`, `--w`, `-w=true`, `-w=false`, and the bundled `-lw`.
        for arg in rest:
            key, eq, val = arg.partition("=")
            on = val.lower() not in ("false", "0", "f") if eq else True
            if key in ("-w", "--w", "--write") and on:
                return f"`{name}` in write mode rewrites files in place; use the check-only variant"
            if eq and not arg.startswith("--") and "w" in key[1:] and len(key) > 2 and on:
                return f"`{name}` in write mode rewrites files in place; use the check-only variant"
            if not eq and (_short_flag(arg, "w") or arg == "-write"):
                return f"`{name}` in write mode rewrites files in place; use the check-only variant"
            if arg == "--":
                break
        if name == "clang-format" and ("-i" in rest or _short_flag(next((a for a in rest if a.startswith("-")), ""), "i")):
            return "`clang-format -i` rewrites files in place; use the check-only variant"
        if name == "dprint" and _subcommand(rest, ("-c", "--config", "-p", "--plugins", "--incremental"))[1] == "fmt":
            return "use `dprint check` instead of `dprint fmt`"
        return ""
    if name in _INPLACE_SHORT_TOOLS:
        for arg in rest:
            if arg == "--in-place" or arg.startswith("--in-place="):
                return f"`{name} --in-place` edits files in place"
            if _short_flag(arg, "i"):
                return f"`{name} -i` edits files in place; write the output to stdout or use a check variant"
        return ""

    if name in _GREP_FAMILY:
        flags = _grep_option_words(rest)
    for flag in flags:
        if _write_flag(flag, name):
            return f"`{flag}` rewrites project files"

    if _PYTHON.fullmatch(name):
        return _check_python(rest, depth)
    if name in _PY_PACKAGES or re.fullmatch(r"pip[23](?:\.\d+)?", name):
        index, sub = _subcommand(rest, ("--python", "--timeout", "--retries", "--proxy",
                                        "--cache-dir", "--cert", "--trusted-host", "--directory", "-C"))
        if sub == "config":
            return _check_package_config(name, rest[index + 1:])
        if sub in _PY_PIP_READONLY:
            return ""
        return f"`{name} {sub}` modifies installed packages or project environments".strip()
    if name in _RUNNERS:
        try:
            inner, payload, _ = _runner_invocation(name, rest)
        except ValueError as exc:
            return str(exc)
        if payload is not None:
            return _check_text(payload, depth + 1)
        if inner is not None:
            return _check_command(inner, depth + 1)
        sub_idx, sub = _subcommand(rest, _UV_VALUES)
        if sub == "pip":
            return _check_tool("pip", rest[sub_idx + 1:], depth)
        if sub in _PY_PIP_READONLY:
            return ""
        return f"`uv {sub}` modifies project environments"
    if name in ("tsc",):
        if not _flag_present(rest, "--noEmit", "--noemit"):
            return "`tsc` emits compiled files unless `--noEmit` is given"
        return ""
    if name in ("ruff",):
        _, sub = _subcommand(rest, ("--config", "--exclude", "--extend-exclude", "--select", "--ignore",
                                    "--extend-select", "--extend-ignore", "--per-file-ignores", "--line-length",
                                    "--target-version", "--cache-dir", "--output-format", "--fixable",
                                    "--unfixable", "--preview-rules"))
        if sub == "format":
            if not _flag_present(rest, "--check", "--diff"):
                return "`ruff format` rewrites files unless `--check` is given"
            return ""
        if _flag_present(rest, "--unsafe-fixes"):
            return "`ruff --fix` rewrites source files; use `ruff check .` and run `--fix` as a separate repair"
        return ""
    if name in ("black",):
        if not _flag_present(rest, "--check", "--diff", "--code", "-c"):
            return "`black` rewrites files unless `--check` or `--diff` is given"
        return ""
    if name in ("isort",):
        if not _flag_present(rest, "--check", "--check-only", "--diff", "--code", "-c"):
            return "`isort` rewrites files unless `--check` or `--diff` is given"
        return ""
    if name in ("autopep8", "yapf", "docformatter", "pyupgrade", "django-upgrade"):
        if not _flag_present(rest, "--diff", "-d", "--check") or _flag_present(rest, "-i", "--in-place"):
            return f"`{name}` rewrites files unless a diff/check mode is given"
        return ""
    if name in ("rustfmt", "cargo-fmt"):
        if not _flag_present(rest, "--check"):
            return "`rustfmt` rewrites files unless `--check` is given"
        return ""
    if name in ("clang-tidy",):
        if _flag_present(rest, "--fix-errors", "--fix-notes"):
            return "`clang-tidy --fix` rewrites sources"
        return ""
    if name in ("cargo",):
        _, sub = _subcommand(rest, ("-C", "--config", "--color", "-Z", "--explain"))
        if sub == "fmt":
            if not _flag_present(rest, "--check"):
                return "`cargo fmt` rewrites files; use `cargo fmt --check`"
            return ""
        if sub == "fix":
            return "`cargo fix` rewrites source files"
        if sub in ("add", "remove", "rm", "update", "upgrade", "install", "uninstall", "publish", "init", "new",
                   "vendor", "yank", "login", "logout", "generate-lockfile", "clean", "package"):
            return f"`cargo {sub}` modifies the project manifest, lockfile or artifacts"
        return ""
    if name == "go":
        sub_idx, sub = _subcommand(rest)
        if sub == "env" and any(_go_flag(arg, ("-w", "--w", "-u", "--u")) for arg in rest[sub_idx + 1:]):
            return "`go env -w/-u` modifies persistent Go configuration"
        if sub == "fmt":
            return "`go fmt` rewrites Go sources; use `gofmt -l` or `go vet`"
        if sub == "generate":
            if not _go_generate_dry_run(rest[sub_idx + 1:]):
                return "`go generate` rewrites or creates generated sources; run it separately as a repair"
        if sub in ("get", "install"):
            return f"`go {sub}` downloads or installs modules/tools"
        if sub == "mod":
            args = [a for a in rest if not a.startswith("-")]
            action = args[1] if len(args) > 1 else ""
            if rest[sub_idx:] in (["mod", "tidy", "-diff"], ["mod", "edit", "-json"], ["mod", "edit", "-print"]):
                return ""
            if action in ("tidy", "edit", "vendor", "init"):
                return f"`go mod {action}` edits go.mod/go.sum or vendor; run `go mod {action}` separately as a repair"
            return ""
        if sub == "work":
            args = [a for a in rest if not a.startswith("-")]
            action = args[1] if len(args) > 1 else ""
            if action in ("init", "use", "sync", "edit", "vendor"):
                return f"`go work {action}` edits workspace files"
            return ""
        if sub == "build":
            for arg in rest[sub_idx + 1:]:
                if arg == "--":
                    break
                if _go_flag(arg, ("-o", "--o")):
                    return "`go build -o` writes a binary artifact"
        return ""
    if name in _GREP_FAMILY:
        return ""  # literal search patterns are never write flags
    if name.startswith("git-"):
        return "direct git helpers are not audited read operations"
    if name == "git":
        return _check_git(rest)
    if name in ("npm", "pnpm", "yarn", "bun"):
        npm_valued = ("--prefix", "-C", "--workspace", "-w", "--filter", "-F", "--cwd", "--dir",
                      "--registry", "--userconfig", "--cache")
        sub_idx, sub = _subcommand(rest, npm_valued)
        if sub == "" and rest:
            sub_idx, sub = 0, rest[0]  # global options only
        if sub in ("install", "i", "ci", "add", "remove", "rm", "uninstall", "un", "update", "up", "upgrade",
                   "link", "unlink", "publish", "init", "create", "dlx", "outdated", "prune", "rebuild", "pack",
                   "version", "login", "logout", "deprecate"):
            if _flag_present(rest, "--dry-run", "-n"):
                return ""
            return f"`{name} {sub}` modifies dependencies, lockfiles or publishes packages"
        tail = rest[sub_idx + 1:] if sub_idx >= 0 else []
        if sub == "config":
            return _check_package_config(name, tail)
        if sub in ("run", "run-script"):
            script = tail[_skip_leading_options(tail, npm_valued):]
            if script and _MUTATING_TARGET.search(script[0]):
                return f"`{name} run {script[0]}` usually rewrites files; keep only read-only script names in the gate"
        if sub == "exec":
            # Parse exec options and the `--` separator before validating the executed command.
            exec_valued = ("-p", "--package", "-w", "--workspace", "-C", "--prefix", "--registry",
                           "--userconfig", "--cache")
            i = 0
            while i < len(tail):
                arg = tail[i]
                if arg == "--":
                    i += 1
                    break
                if not arg.startswith("-") or arg == "-":
                    break
                key, sep, value = arg.partition("=")
                if key in ("-c", "--call"):
                    payload = value if sep else (tail[i + 1] if i + 1 < len(tail) else "")
                    reason = _check_text(payload, depth + 1)
                    if reason:
                        return reason
                    i += 1 if sep else 2
                    continue
                i += 2 if (arg in exec_valued and i + 1 < len(tail)) else 1
            inner = tail[i:]
            return _check_command(inner, depth + 1) if inner else ""
        return ""
    if name in ("make", "gmake", "just", "task"):
        targets, skip = [], False
        for arg in rest:
            if skip:
                skip = False
                continue
            if arg in _MAKE_VALUE_OPTS:
                skip = True
                continue
            if arg.startswith("-") or _ASSIGNMENT.match(arg):
                continue
            targets.append(arg)
        for target in targets:
            if target in ("fmt-check", "format-check", "check-fmt", "check-format"):
                continue
            if _MUTATING_TARGET.search(target):
                return (f"`{name} {target}` usually rewrites files; keep only read-only targets in the gate "
                        f"or run `{name} {target}` separately as a repair")
        return ""
    if name == "find":
        if "-delete" in rest:
            return "`find -delete` removes files"
        for _, tail in _find_commands(rest):
            reason = _check_command(tail, depth + 1)
            if reason:
                return reason
        return ""
    if name == "golangci-lint":
        sub = rest[0] if rest else ""
        if sub == "fmt" and not _flag_present(rest, "--diff", "--check"):
            return "`golangci-lint fmt` rewrites files unless `--diff` is given"
        return ""
    if name in ("pre-commit", "lefthook"):
        if rest and rest[0] == "run":
            return ""
        return f"`{name}` modifies hooks or configuration"
    if name in ("protoc", "buf", "swagger", "openapi-generator", "graphql-codegen", "prisma", "alembic",
                "terraform", "tofu", "pulumi", "kustomize", "helm", "django-admin"):
        if name == "buf" and rest and rest[0] in ("build", "lint", "breaking", "format"):
            if rest[0] == "format" and not _flag_present(rest, "--diff", "-d", "--exit-code"):
                return "`buf format` rewrites protobuf files unless `--diff` is given"
            return ""
        if name == "terraform" and rest and rest[0] in ("validate", "plan", "fmt", "providers", "version", "show", "output"):
            if rest[0] in ("validate", "plan", "providers", "version", "show", "output"):
                return ""
            if rest[0] == "fmt" and _flag_present(rest, "-check"):
                return ""  # `fmt -check` is read-only; `-list` alone still rewrites
        return f"`{name}` generates or applies changes to project files"
    if name in ("truncate", "tee", "dd", "patch", "shred", "rsync", "install", "mv", "cp", "rm", "touch",
                "chmod", "chown", "mkdir", "ln", "mkfifo", "mknod", "unzip", "tar"):
        return f"`{name}` writes to the filesystem"
    if name in ("gh", "hub", "glab"):
        return f"`{name}` can write to a remote service"
    return ""


def _find_commands(rest):
    args = iter(rest)
    for action in args:
        if action in ("-exec", "-execdir", "-ok", "-okdir"):
            inner = []
            for arg in args:
                if arg in (";", "+"):
                    break
                inner.append(arg)
            yield action, inner


_RUNNERS = {"uv", "npx", "bunx", "pnpx"}
_UV_VALUES = {"--with", "--with-editable", "--with-requirements", "--group", "--extra",
              "--python", "-p", "--directory", "-C", "--env-file", "--config-file", "--cache-dir",
              "--index", "--index-url", "--extra-index-url", "--find-links", "--constraint"}
_UV_FLAGS = {"--frozen", "--locked", "--no-sync", "--offline", "--isolated", "--no-project",
             "--no-config", "--no-cache", "--no-dev", "--all-extras", "--no-env-file",
             "--quiet", "-q", "--verbose", "-v", "--script", "-s", "--module", "-m"}


def _runner_invocation(name, rest):
    """Share command, shell payload and cwd parsing between preflight and pinning."""
    uv = name == "uv"
    if rest in (["--version"], ["--help"], ["-h"], ["-V"]):
        return None, None, None
    valued = _UV_VALUES if uv else {"-p", "--package", "--node-arg", "-n", "-c", "--call"}
    flags = _UV_FLAGS if uv else {"--no-install", "--no", "--offline", "--quiet", "-q", "--yes", "-y"}
    if uv:
        index, sub = _subcommand(rest, valued)
        if sub != "run":
            return None, None, None
    else:
        index = -1
    start = index + 1
    end = start + _skip_leading_options(rest[start:], valued)
    options = rest[:index] + rest[start:end] if uv else rest[:end]
    directory = payload = None
    mode = None
    offline = False
    args = iter(options)
    for arg in args:
        key, sep, value = arg.partition("=")
        if key in valued:
            value = value if sep else next(args, "")
            if not value:
                raise ValueError("missing runner option value")
            if key in ("-C", "--directory"):
                if directory is not None:
                    raise ValueError("multiple runner directories")
                directory = value
            elif key in ("-c", "--call"):
                if payload is not None:
                    raise ValueError("multiple runner commands")
                payload = value
        elif arg in ("--no-install", "--no", "--offline") and not uv:
            offline = True
        elif arg in ("-m", "--module", "-s", "--script") and uv:
            mode = arg
        elif arg != "--" and arg not in flags:
            raise ValueError("ambiguous runner option")
    if not uv and not offline:
        raise ValueError(f"`{name}` downloads and executes packages; not a deterministic gate step")
    inner = rest[end:]
    if payload is not None:
        if inner:
            raise ValueError("ambiguous runner command")
    elif not inner:
        raise ValueError("missing runner command")
    elif mode in ("-m", "--module"):
        inner = ["python", "-m", *inner]
    elif uv and (mode or inner[0].endswith(".py")):
        inner = ["python", "--", *inner]
    return inner, payload, directory


_HELP_FLAGS = ("--help", "-h", "--version", "-V", "-help", "-version")


def _is_help_only(name: str, rest: list) -> bool:
    if any(_write_flag(a, name) for a in rest):
        return False
    # A help token can also be a filename, option value or argument to a nested command.
    if not rest or rest[-1] not in _HELP_FLAGS or "--" in rest:
        return False
    prefix = rest[:-1]
    if not prefix:
        return True
    if name == "go":
        return prefix in (["generate"], ["fmt"], ["build"], ["mod", "tidy"])
    if name in _W_OPTIONAL_TOOLS:
        return all(arg in ("-w", "-l", "-s", "-d") for arg in prefix)
    return len(prefix) == 1 and not prefix[0].startswith("-") and name in (
        "make", "gmake", "ruff", "cargo", "golangci-lint", "npm", "pnpm", "yarn")



_DEPTH_LIMIT = 6
_DEPTH_REASON = "command nesting exceeds the validation depth limit and cannot be validated"


def _shell_invocation(rest):
    """Return (inline command, script argv) after the shell's own options."""
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg in ("--rcfile", "--init-file") or re.fullmatch(r"[-+][a-bd-zA-Z]*[oO]", arg):
            i += 2
            continue
        if arg == "-c" or (arg[:1] in "-+" and not arg.startswith("--") and "c" in arg[1:]):
            return rest[i + 1] if i + 1 < len(rest) else "", []
        if arg == "--":
            i += 1
            break
        if arg[:1] not in "-+":
            break
        i += 1
    return None, rest[i:]


def _check_command(words: list, depth: int) -> str:
    if not words:
        return ""
    if depth > _DEPTH_LIMIT:
        return _DEPTH_REASON
    first = words[0]
    if first in ("for", "select", "case", "in"):
        return ""
    # Function definitions: `name() { body; }`, `name () { body; }` and `function name() { body; }`.
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", first) and words[1:2] == ["()"]:
        return _check_text(" ".join(words[2:]), depth + 1)
    if re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\(\)", first):
        return _check_text(" ".join(words[1:]), depth + 1)
    if first == "function" and len(words) > 1:
        return _check_text(" ".join(words[2:]), depth + 1)
    # `{ body; }` group or leftover keywords: validate the remaining words as a command list
    if first == "{":
        return _check_text(" ".join(words[1:]), depth + 1)
    args, reason = _unwrap_wrappers(words)
    # Check user commands here. Inventory detection also unwraps the trusted
    # environment constructed by the isolated evaluation runner.
    prefix = words[:len(words) - len(args) + 1]
    if args and args[0] in ("export", "declare", "typeset", "local", "readonly"):
        prefix = words
    if any(word.startswith(("PATH=", "PATH+=")) for word in prefix):
        return "cannot validate executables with a custom PATH"
    if reason:
        return reason
    if not args:
        return ""
    if args[0].startswith("(") and not args[0].startswith("(("):
        # `(cmd ...)` subshell group: validate the inner command list.
        inner = list(args)
        inner[0] = inner[0][1:]
        if not inner[0]:
            inner.pop(0)
        if inner and inner[-1].endswith(")") and inner[-1].count(")") > inner[-1].count("("):
            inner[-1] = inner[-1][:-1]
        return _check_command([w for w in inner if w != ")"], depth + 1) if inner else ""
    name = os.path.basename(args[0])
    rest = args[1:]
    if name not in _SHELLS and name not in ("xargs", "find", "eval", "watch") and _is_help_only(name, rest):
        return ""  # help and version output never writes
    if name in _SHELLS:
        payload, script = _shell_invocation(rest)
        if payload is not None:
            return _check_text(payload, depth + 1)
        for arg in script[1:]:
            if _write_flag(arg):
                return f"`{name} {script[0]} {arg}` passes a write flag that may rewrite files"
        return ""
    if name == "xargs":
        return _check_command(rest, depth + 1)
    return _check_tool(name, rest, depth)


def _command_parts(text: str):
    """Use the same shell groups for policy checks and project script resolution."""
    group_depth = 0
    for part in _strip_quotes_aware_split(text):
        part = part.strip()
        if not part:
            continue
        # The splitter cuts on `&&`/`;` inside subshell groups; keep track of `(`/`)` left on parts.
        while part.startswith("(") and not part.startswith("(("):
            group_depth += 1
            part = part[1:].lstrip()
        while group_depth and part.endswith(")"):
            group_depth -= 1
            part = part[:-1].rstrip()
        if part:
            yield _lex_words(part)


def _check_text(text: str, depth: int = 0) -> str:
    if not text.strip():
        return ""
    if depth > _DEPTH_LIMIT:
        return _DEPTH_REASON
    text = _strip_comments(text.replace("\\\n", ""))
    for inner in _extract_substitutions(text):
        reason = _check_text(inner, depth + 1)
        if reason:
            return reason
    for words, redirects in _command_parts(text):
        if redirects:
            return redirects[0]
        reason = _check_command(words, depth)
        if reason:
            return reason
    return ""


def check_command(cmd) -> str:
    """Return the reason when config `cmd` may rewrite project files, else ''."""
    if not isinstance(cmd, str):
        return "step command must be a string"
    if not cmd.strip():
        return "step command is empty"
    if "\0" in cmd:
        return "step command contains a NUL byte"
    return _check_text(cmd)


def preflight(cfg: dict) -> list:
    """Validate every configured step before any command runs. Returns offending findings."""
    errors = []
    steps = cfg.get("steps") if isinstance(cfg, dict) else None
    if not isinstance(steps, list):
        return [{"step": "", "rule": "schema", "reason": "steps must be a list", "repair": ""}]
    local = cfg.get("local_checks", [])
    if not isinstance(local, list):
        return [{"step": "", "rule": "schema", "reason": "local_checks must be a list", "repair": ""}]
    for rule in local:
        paths = rule.get("paths") if isinstance(rule, dict) else None
        if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p.strip() for p in paths):
            errors.append({"step": "", "rule": "schema", "reason": "local checks need path patterns",
                           "repair": "set paths to a non-empty list of globs"})
    for index, step in enumerate(steps + local):
        if not isinstance(step, dict) or not isinstance(step.get("name"), str) or not step["name"].strip():
            errors.append({"step": f"#{index + 1}", "rule": "schema", "reason": "each step needs a non-empty name",
                           "repair": "fix .llm/verify.json"})
            continue
        name = step["name"]
        if name in {".", ".."} or any(c in name for c in "/\\\0\r\n"):
            errors.append({"step": name, "rule": "schema", "reason": "unsafe step name",
                           "repair": "use a plain name without path components"})
            continue
        cmd = step.get("cmd")
        reason = check_command(cmd)
        if reason:
            shown = cmd if isinstance(cmd, str) else repr(cmd)
            errors.append({
                "step": name,
                "cmd": shown,
                "rule": "mutating-command",
                "reason": f"step `{name}` is not allowed in the gate: {reason}",
                "repair": (f"replace step `{name}` ({shown}) with a read-only check that exits non-zero on drift, "
                           "or run the repair command by hand as a separate step, inspect `git diff`, and rerun "
                           "the gate; do not put the repair in .llm/verify.json"),
            })
    return errors
