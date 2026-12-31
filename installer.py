"""Install the T3 skill and isolated CLI through one atomic release pointer."""
import argparse
import fcntl
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
import tempfile
import zipfile


SOURCE = Path(__file__).resolve().parent
NAME = "agentic-pipeline"
MODULES = (
    "__init__", "__main__", "acceptance", "analytics", "artifacts", "batch", "budgets", "checks", "cli",
    "config", "dashboard", "dispatch", "evals", "execution", "guidance", "integration", "legacy", "lifecycle", "mutations",
    "operations", "operator_commands", "patches", "policy", "privacy", "receipts", "recovery", "registry",
    "review_packet", "reviews", "routing", "settings", "t3",
    "task_commands", "usage", "verification", "workflow", "workflow_commands", "workspace",
)
DOCS = ("SKILL.md", "workflow.md", "roles.md", "recovery.md")
FILES = (NAME, "pipeline.zip", "LICENSE", *("skill/" + doc for doc in DOCS))
VERSION = re.compile(r"v1-[0-9a-f]{64}")
MARKER = b"agentic-pipeline T3 installer v1\n"
# Pin imports to the resolved release even if another install switches current.
# A fresh T3 shell may resolve python3 to an older system interpreter.
LAUNCHER = f"""#!/bin/sh
exec {shlex.quote(sys.executable)} -I -B -S -c '
import fcntl, os, sys
from pathlib import Path
lock = os.open(Path.home(), os.O_RDONLY | os.O_DIRECTORY)
fcntl.flock(lock, fcntl.LOCK_SH)
sys.path.insert(0, str(Path(sys.argv.pop(1)).resolve(strict=True).with_name("pipeline.zip")))
from pipeline.cli import main
sys.exit(main())
' "$0" "$@"
""".encode()


def regular(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"expected a regular private file: {path}")
    return path.read_bytes()


def directory(path):
    if path.is_symlink() or not path.is_dir() or path.stat().st_uid != os.getuid():
        raise ValueError(f"unsafe installation directory: {path}")


def payload():
    archive = BytesIO()
    package = SOURCE / "pipeline"
    if package.is_symlink() or (SOURCE / "skill").is_symlink():
        raise ValueError("unexpected source link")
    with zipfile.ZipFile(archive, "w") as bundle:
        for module in MODULES:
            path = package / (module + ".py")
            data = regular(path)
            compile(data, path.name, "exec")
            # Fixed metadata keeps a rebuild of the same bytes idempotent.
            bundle.writestr(zipfile.ZipInfo("pipeline/" + path.name), data)
    result = {NAME: LAUNCHER, "pipeline.zip": archive.getvalue()}
    for name in FILES[2:]:
        result[name] = regular(SOURCE / name)
        if not result[name].strip():
            raise ValueError(f"empty payload file: {name}")
    return result


def version(data):
    digest = hashlib.sha256()
    for name in FILES:
        digest.update(hashlib.sha256(data[name]).digest())
    return "v1-" + digest.hexdigest()


def validate_release(path):
    directory(path)
    directory(path / "skill")
    if version({name: regular(path / name) for name in FILES}) != path.name:
        raise ValueError(f"modified installation: {path}")


def pointer(path):
    if not path.is_symlink() or not VERSION.fullmatch(os.readlink(path)):
        raise ValueError(f"invalid release pointer: {path}")
    return os.readlink(path)


def inspect_install(root, links):
    current = previous = None
    if os.path.lexists(root):
        directory(root)
        if not (root / ".owner").exists() or regular(root / ".owner") != MARKER:
            raise ValueError(f"unowned installation: {root}")
        if os.path.lexists(root / "current"):
            current = pointer(root / "current")
            validate_release(root / current)
            if os.path.lexists(root / "previous"):
                previous = pointer(root / "previous")
                validate_release(root / previous)
        else:
            # First install may stop after writing the marker or moving one release.
            pending = [path for path in root.iterdir() if path.name != ".owner"]
            if len(pending) > 1 or (pending and not VERSION.fullmatch(pending[0].name)):
                raise ValueError(f"ambiguous incomplete installation: {root}")
            if pending:
                validate_release(pending[0])
    for link, target in links.items():
        if os.path.lexists(link) and (
                not current or not link.is_symlink() or os.readlink(link) != str(target)):
            raise ValueError(f"refusing to replace unrelated path: {link}")
    return current, previous


def ready(cli, skill):
    for doc in DOCS:
        if not regular(skill / doc).strip():
            raise ValueError(f"empty skill document: {doc}")
    if b"name: agentic-pipeline\n" not in regular(skill / "SKILL.md"):
        raise ValueError("invalid skill entry point")
    # Exercise imports, SQLite migrations and integrity without opening a user profile.
    with tempfile.TemporaryDirectory() as scratch:
        result = subprocess.run([cli, "doctor"], cwd=scratch, timeout=30, check=True,
                                env=dict(os.environ, HOME=scratch), capture_output=True)
        report = json.loads(result.stdout)
        if not isinstance(report, dict) or report.get("ok") is not True:
            raise ValueError("installed CLI readiness check failed")


def dependencies():
    subprocess.run(["git", "--version"], check=True, capture_output=True, timeout=10)
    db = sqlite3.connect(":memory:")
    try:
        db.execute("SELECT unixepoch(), json_extract('{}', '$')").fetchone()
    except sqlite3.Error as exc:
        raise ValueError("SQLite with unixepoch and JSON support required") from exc
    finally:
        db.close()


def remove_release(path):
    for name in FILES:
        (path / name).unlink()
    for folder in (path / "skill", path):
        if not any(folder.iterdir()):
            folder.rmdir()


def uninstall(root, links):
    releases = [path for path in root.iterdir() if VERSION.fullmatch(path.name)]
    for path in releases:
        validate_release(path)
    for link in (*links, root / "current", root / "previous"):
        link.unlink(missing_ok=True)
    for path in releases:
        remove_release(path)
    (root / ".owner").unlink()
    if not any(root.iterdir()):
        root.rmdir()


def switch(root, links, current, dest, staging):
    def point(name, target):
        temp = staging / name
        temp.symlink_to(target)
        temp.replace(root / name)

    added = []
    try:
        if current != dest:
            point("current", dest)
        for link, target in links.items():
            if not os.path.lexists(link):
                link.symlink_to(target)
                added.append(link)
        ready(*links)
        if current and current != dest:
            point("previous", current)
    except BaseException:
        if current != dest:
            if current:
                point("current", current)
            else:
                (root / "current").unlink(missing_ok=True)
        for link in added:
            link.unlink()
        raise


def check_rollback(home, additional):
    """Under the installer lock, inspect only a Boolean from each private snapshot."""
    # install.sh runs this trusted distribution with -I, outside the current release.
    sys.path.insert(0, str(SOURCE))
    try:
        from pipeline.guidance import readonly
        from pipeline.registry import validate_profile
    finally:
        sys.path.pop(0)
    for product in (home / "Library/Application Support" / NAME, *additional):
        if not product.is_absolute():
            raise ValueError("absolute registry home required")
        if not os.path.lexists(product):
            if product in additional:
                raise ValueError("registry home unavailable")
            continue
        directory(product)
        for profile in product.iterdir():
            try:
                validate_profile(profile.name)
            except ValueError:
                continue
            if profile.is_symlink():
                raise ValueError("unsafe registry profile")
            root = profile / "registry"
            if root.is_symlink():
                raise ValueError("unsafe registry directory")
            if not os.path.lexists(root / "registry.sqlite3"):
                continue
            with readonly(product, profile.name) as registry:
                if registry.db.execute("""SELECT 1 FROM leases WHERE resource='protocol:execution-v1'
                        UNION ALL SELECT 1 FROM events e JOIN tasks t ON t.id=e.task_id
                        WHERE e.kind='execution_group_v1' AND t.status NOT IN ('completed','abandoned')
                        LIMIT 1""").fetchone():
                    raise ValueError("active execution group requires current release until task closure")


def install(action, home, registry_homes=()):
    root = home / ".local/lib" / NAME
    links = {home / ".local/bin" / NAME: root / "current" / NAME,
             home / ".codex/skills" / NAME: root / "current/skill"}
    for path in (root, *links):
        for parent in reversed(path.relative_to(home).parents):
            folder = home / parent
            if os.path.lexists(folder):
                directory(folder)
    new_root = not os.path.lexists(root)
    current, previous = inspect_install(root, links)
    if action == "uninstall":
        if not new_root:
            uninstall(root, links)
        return "Uninstalled. Profiles, checkouts and settings retained."
    dependencies()
    if action == "check":
        if not current:
            raise ValueError("not installed")
        ready(*links)
        return f"Local CLI and skill ready: {current}"
    if action == "rollback":
        if not previous or current == previous:
            raise ValueError("no previous release")
        check_rollback(home, registry_homes)
        dest = previous
    else:
        files = payload()
        dest = version(files)
    for path in (root, *links):
        path.parent.mkdir(parents=True, exist_ok=True)
    release = root / dest
    created = False
    with tempfile.TemporaryDirectory(dir=root.parent) as temp:
        staging = Path(temp)
        if action != "rollback" and not os.path.lexists(release):
            build = staging / dest
            (build / "skill").mkdir(parents=True)
            for name, data in files.items():
                (build / name).write_bytes(data)
            (build / NAME).chmod(0o700)
            ready(build / NAME, build / "skill")
            validate_release(build)
        else:
            validate_release(release)
        if new_root:
            root.mkdir()
        try:
            if new_root:
                (root / ".owner").write_bytes(MARKER)
            if (staging / dest).exists():
                (staging / dest).rename(release)
                created = True
            switch(root, links, current, dest, staging)
        except BaseException:
            if created:
                remove_release(release)
            if new_root:
                (root / ".owner").unlink(missing_ok=True)
                root.rmdir()
            raise
    cli, skill = links
    return f"Active release: {dest}\nCLI: {cli}\nT3 Codex skill: {skill}"


def main():
    parser = argparse.ArgumentParser(prog="install.sh", description=__doc__)
    parser.add_argument("action", nargs="?", default="install",
                        choices=("install", "update", "check", "rollback", "uninstall"))
    parser.add_argument("--registry-home", action="append", type=Path, default=[],
                        help="Additional absolute Pipeline --home to check before rollback (repeatable)")
    args = parser.parse_args()
    if args.registry_home and args.action != "rollback":
        parser.error("--registry-home applies only to rollback")
    if sys.version_info < (3, 11):
        parser.error("Python 3.11+ required")
    home = Path(os.environ.get("HOME", ""))
    if not home.is_absolute() or home.resolve() == Path("/"):
        parser.error("an absolute user HOME is required")
    try:
        directory(home)
        # Serialize installers without persistent locks or settings files.
        fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            print(install(args.action, home.resolve(strict=True), args.registry_home))
        finally:
            os.close(fd)
    except (ImportError, OSError, ValueError, SyntaxError, sqlite3.Error, subprocess.SubprocessError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
