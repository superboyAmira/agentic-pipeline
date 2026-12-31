"""Read-only Git inspection and proposals for T3-owned workspace changes."""
import hashlib
import os
import re
import stat
import subprocess
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

GIT_TIMEOUT = 30


class WorkspaceDrift(ValueError):
    """A previously observed checkout or file changed."""


def git_environment():
    """Keep inspection and nested check commands on the caller-selected checkout."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0",
               GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.fsmonitor", GIT_CONFIG_VALUE_0="false")
    return env


def _git(root: Path, *args: str, absent=()) -> bytes:
    try:
        result = subprocess.run(
            ["git", *args], cwd=root, capture_output=True, env=git_environment(), stdin=subprocess.DEVNULL,
            timeout=GIT_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Git inspection timed out") from exc
    except OSError as exc:
        raise ValueError("Git inspection unavailable") from exc
    if result.returncode in absent:
        return b""
    if result.returncode:
        raise ValueError(f"cannot inspect Git workspace ({args[0]})")
    return result.stdout


def _text(root: Path, *args: str, absent=()) -> str:
    return os.fsdecode(_git(root, *args, absent=absent).removesuffix(b"\n"))


def _remote(url: str) -> str | None:
    """Keep network identity without URL credentials, queries or fragments."""
    if not url or any(c.isspace() for c in url):
        return None
    if "://" not in url:
        match = re.fullmatch(r"(?:[^@/]+@)?([\w.-]+):([^?#@]+)(?:[?#].*)?", url)
        return f"{match[1]}:{match[2]}" if match else None
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https", "git", "ssh"} or not parsed.hostname:
            return None
        host = parsed.hostname
        if ":" in host:
            host = f"[{host}]"
        if parsed.port:
            host += f":{parsed.port}"
        return urlunsplit((parsed.scheme, host, parsed.path, "", ""))
    except ValueError:
        return None


def file_content(mode: int, digest: bytes) -> bytes:
    return b"file:%o:" % stat.S_IMODE(mode) + digest


def matches_blob(data: bytes, permissions: int, oid: bytes, mode: bytes) -> bool:
    """Compare guarded regular-file bytes and owner execute bit to a Git tree entry."""
    algorithm = "sha256" if len(oid) == 64 else "sha1"
    blob = hashlib.new(algorithm, b"blob %d\0" % len(data), usedforsecurity=False)
    blob.update(data)
    return blob.hexdigest().encode() == oid and bool(permissions & stat.S_IXUSR) == (mode == b"100755")


def writer_digest(index: bytes, content: bytes) -> str:
    """Preserve the exact index flags, NUL separator and framed workspace content."""
    return hashlib.sha256(index + b"\0" + content).hexdigest()


def _content(root: Path, raw: bytes) -> bytes:
    path = root / os.fsdecode(raw)
    # A tracked directory may have been replaced by a link. Never read its target.
    if path.parent.resolve() != path.parent:
        return b"shadowed"
    try:
        meta = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return b"missing"
    if stat.S_ISLNK(meta.st_mode):
        return b"link:" + os.fsencode(os.readlink(path))
    if stat.S_ISDIR(meta.st_mode):
        if (path / ".git").exists():
            raise ValueError("nested repository requires separate inspection")
        return b"directory"
    if not stat.S_ISREG(meta.st_mode):
        raise ValueError("unsupported file type in workspace")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").digest()
    return file_content(meta.st_mode, digest)


def _fingerprint(root: Path, head: str, branch: str | None, tree=None) -> tuple[str, bool]:
    digest = hashlib.sha256()

    def add(data: bytes | bytearray):
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)

    add(os.fsencode(head))
    add(os.fsencode(branch or ""))
    listing = _git(root, "ls-files", "--stage", "-v", "-z", "--cached", "--others", "--exclude-standard")
    index = bytearray()
    names = {}
    hidden = False
    for record in listing.split(b"\0")[:-1]:
        if record.startswith(b"? "):
            names.setdefault(record[2:], b"")
            continue
        # Preserve the exact staged stream, including flags and conflict stages.
        index.extend(record)
        index.append(0)
        meta, name = record.split(b"\t", 1)
        if tree is not None and names.get(name):
            raise ValueError("ambiguous index")
        names[name] = meta
        # Porcelain status can hide changes behind skip-worktree or assume-unchanged.
        hidden = hidden or record[:1].islower() or record.startswith(b"S ")
    add(index)
    for name in sorted(names):
        add(name)
        content = _content(root, name)
        add(content)
        if tree is not None:
            tree.append([os.fsdecode(name), writer_digest(names[name], content)])
    return digest.hexdigest(), hidden


def _directory_id(path):
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("expected workspace directory")
    return f"{info.st_dev}:{info.st_ino}"


def _checkout_info(root: Path) -> tuple[str, str, str, str]:
    fields = _text(root, "rev-parse", "--path-format=absolute", "--show-toplevel",
                   "--git-common-dir", "--absolute-git-dir", "--verify", "HEAD^{commit}").split("\n")
    if len(fields) == 4:
        return tuple(fields)
    # rev-parse has no NUL delimiter. Read paths separately if any contain newlines.
    return (
        _text(root, "rev-parse", "--show-toplevel"),
        _text(root, "rev-parse", "--path-format=absolute", "--git-common-dir"),
        _text(root, "rev-parse", "--absolute-git-dir"),
        _text(root, "rev-parse", "--verify", "HEAD^{commit}"),
    )


def inspect_workspace(path: Path, *, proof_only=False, tree=None) -> dict:
    """Inspect exactly this checkout, never a parent of a missing or nested root."""
    try:
        root = path.resolve(strict=True)
        root_id = _directory_id(root)
        toplevel, common_dir, git_dir, head = _checkout_info(root)
        if not root.is_dir() or Path(toplevel).resolve() != root:
            raise ValueError("expected a Git workspace root")
        common = Path(common_dir).resolve(strict=True)
        admin = Path(git_dir)
        common_id, git_dir_id = _directory_id(common), _directory_id(admin)
        ref = _text(root, "symbolic-ref", "-q", "HEAD", absent=(1,))
        branch = ref.removeprefix("refs/heads/") or None
        if not proof_only:
            remote = _text(root, "config", "--get", "remote.origin.url", absent=(1,))
            status = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
        fingerprint, hidden = _fingerprint(root, head, branch, tree)
        if (root_id, common_id, git_dir_id) != tuple(_directory_id(p) for p in (root, common, admin)):
            raise WorkspaceDrift("workspace identity changed during inspection")
        result = {
            "path": str(root), "common_dir": str(common), "root_id": root_id,
            "common_dir_id": common_id, "git_dir_id": git_dir_id,
            "head": head, "branch": branch, "fingerprint": fingerprint,
        }
        if not proof_only:
            result.update(remote=_remote(remote), dirty=bool(status) or hidden)
        return result
    except (OSError, RuntimeError) as exc:
        raise ValueError("workspace missing or unreadable") from exc


def check_resources(requested, allowed, occupied=()) -> list[str]:
    """Resources are explicit opaque registry names, never globs or path prefixes."""
    def names(values):
        if not isinstance(values, (list, tuple, set, frozenset)) or not all(
            isinstance(name, str) and name and name == name.strip() and "\0" not in name
            for name in values
        ):
            raise ValueError("invalid resource names")
        return set(values)

    selected = names(requested)
    if selected - names(allowed):
        raise ValueError("resource not allowed")
    if selected & names(occupied):
        raise ValueError("resource already occupied")
    return sorted(selected)


def _occupied(root: Path, occupied) -> bool:
    if isinstance(occupied, bool):
        return occupied
    if not isinstance(occupied, (list, tuple, set, frozenset)):
        raise ValueError("expected occupancy flag or checkout paths")
    try:
        return any(Path(path).resolve() == root for path in occupied)
    except (TypeError, OSError, RuntimeError) as exc:
        raise ValueError("invalid occupied workspace") from exc


def choose_workspace(path: Path, occupied, base=None, dependent=False, *, integration=None,
                     resources=(), allowed_resources=(), occupied_resources=()) -> dict:
    """Plan a new task. Resume existing tasks via reconcile_workspace instead.

    Pass the handoff args to T3 as the last action of the turn. On continuation,
    verify the actual host checkout before recording any binding.
    """
    if integration is not None and (not isinstance(integration, str) or not integration.strip()):
        raise ValueError("invalid integration choice")
    if dependent and (not base or not integration):
        raise ValueError("dependent work requires an explicit base and integration choice")
    if base is not None and (not isinstance(base, str) or not base.strip() or base.startswith("-")):
        raise ValueError("invalid base")
    selected = check_resources(resources, allowed_resources, occupied_resources)
    source = inspect_workspace(path)
    root = Path(source["path"])
    busy = _occupied(root, occupied)
    reuse = not busy and not source["dirty"] and source["branch"] is not None
    from_origin = False
    if base is None and not reuse:
        remote = _text(root, "symbolic-ref", "-q", "refs/remotes/origin/HEAD", absent=(1,))
        if remote:
            base = remote.removeprefix("refs/remotes/")
            from_origin = True
        elif _text(root, "remote"):
            raise ValueError("unknown remote default branch, specify the base")
        else:
            for ref in ("refs/heads/main", "refs/heads/master"):
                if _text(root, "rev-parse", "--verify", "--quiet", ref, absent=(1,)):
                    base = ref
                    break
            if not base:
                branches = _text(root, "for-each-ref", "--format=%(refname)", "refs/heads").splitlines()
                if len(branches) != 1:
                    raise ValueError("unknown default branch, specify the base")
                base = branches[0]
    sha = _text(root, "rev-parse", "--verify", "--end-of-options", f"{base or 'HEAD'}^{{commit}}")
    reuse = reuse and sha == source["head"]
    branch = source["branch"] if reuse else f"pipeline/{uuid.uuid4().hex}"
    handoff = None
    if not reuse:
        handoff = {
            "tool": "t3_worktree_handoff",
            "args": {"baseRef": base if from_origin else sha, "branch": branch,
                     "runSetupScript": False, "startFromOrigin": from_origin},
        }
    return {
        "mode": "reuse" if reuse else "worktree", "path": source["path"] if reuse else None,
        "source_path": source["path"], "common_dir": source["common_dir"],
        "root_id": source["root_id"], "git_dir_id": source["git_dir_id"],
        "common_dir_id": source["common_dir_id"],
        "branch": branch, "base_sha": sha, "integration": integration,
        "resources": selected, "handoff": handoff,
    }


def verify_workspace(path: Path, proposal: dict, *, occupied=False) -> dict:
    """Validate the host's actual result before binding a new task."""
    current = inspect_workspace(path)
    root = Path(current["path"])
    mode = proposal.get("mode")
    if mode == "worktree":
        if (current["path"] == proposal.get("source_path") or not (root / ".git").is_file()
                or current["root_id"] == proposal.get("root_id")
                or current["git_dir_id"] in (proposal.get("git_dir_id"), current["common_dir_id"])):
            raise ValueError("expected a separate linked worktree")
    elif mode != "reuse" or any(current[key] != proposal.get(key) for key in ("path", "root_id", "git_dir_id")):
        raise ValueError("unexpected workspace")
    if (current["dirty"] or _occupied(root, occupied)
            or current["common_dir"] != proposal.get("common_dir")
            or current["common_dir_id"] != proposal.get("common_dir_id")
            or current["head"] != proposal.get("base_sha")
            or current["branch"] != proposal.get("branch")):
        raise ValueError("workspace does not match proposal or is unavailable")
    return current


def inspect_recorded(recorded: dict, *, proof_only=False, tree=None) -> dict:
    """Validate checkout identity while allowing edits within the bound workspace."""
    if not isinstance(recorded.get("path"), str) or not Path(recorded["path"]).is_absolute():
        raise ValueError("missing recorded workspace")
    current = inspect_workspace(Path(recorded["path"]), proof_only=proof_only, tree=tree)
    keys = ("path", "root_id", "git_dir_id", "common_dir", "common_dir_id", "branch", "head")
    if any(current[key] != recorded.get(key) for key in keys):
        raise WorkspaceDrift("workspace identity or HEAD changed")
    return current


def reconcile_workspace(recorded: dict) -> dict:
    """Resume only the recorded checkout, including its known in-progress edits."""
    current = inspect_recorded(recorded)
    if current["fingerprint"] != recorded.get("fingerprint"):
        raise ValueError("recorded workspace has changed, reconciliation required")
    return current


def inspect_linked_child(parent, path, branch, *, recorded=None, tree=None):
    """Check native host metadata against both sides of a Git worktree link.

    At binding the child must be clean. Later allow edits only in that same
    checkout, on the originally reported branch and parent commit.
    """
    try:
        root = Path(path)
        source = Path(parent["path"])
        marker = root / ".git"
        if (not root.is_absolute() or str(root.resolve(strict=True)) != str(path)
                or root.is_relative_to(source) or source.is_relative_to(root)
                or not branch or branch == parent["branch"]
                or not stat.S_ISREG(marker.lstat().st_mode)):
            raise ValueError("expected separate canonical linked checkout")
        if recorded is None:
            current = inspect_workspace(root, tree=tree)
            if current["dirty"]:
                raise ValueError("dirty child at start")
        else:
            if recorded.get("path") != str(root):
                raise ValueError("child checkout path changed")
            current = inspect_recorded(recorded, proof_only=True, tree=tree)
        if (current["branch"] != branch or current["head"] != parent["head"]
                or current["root_id"] == parent["root_id"]
                or current["git_dir_id"] in (parent["git_dir_id"], parent["common_dir_id"])
                or any(current[k] != parent[k] for k in ("common_dir", "common_dir_id"))):
            raise ValueError("child repository, branch or base mismatch")
        admin = Path(_text(root, "rev-parse", "--absolute-git-dir"))
        backlink = admin / "gitdir"
        if (admin.parent != Path(parent["common_dir"]) / "worktrees"
                or admin.resolve(strict=True) != admin or _directory_id(admin) != current["git_dir_id"]
                or not stat.S_ISREG(backlink.lstat().st_mode)
                or (admin / os.fsdecode(backlink.read_bytes().removesuffix(b"\n"))).resolve(strict=True) != marker):
            raise ValueError("invalid linked checkout registration")
        return current
    except (OSError, RuntimeError, TypeError) as exc:
        raise ValueError("missing or invalid linked checkout") from exc
