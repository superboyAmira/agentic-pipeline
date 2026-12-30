"""Ported agentic-loop command and manifest regressions plus layer resolution."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pipeline import config, policy

ROOT = Path(__file__).resolve().parents[1]


class VerifyPolicy(unittest.TestCase):
    def test_only_audited_git_queries_and_go_environment_reads_are_allowed(self):
        self.assert_rejected([
            "git checkout-index README.md", "git read-tree HEAD", "git sparse-checkout set docs",
            "git -C . read-tree HEAD", "git -C src --no-pager checkout-index -a",
            "git -Csrc -c color.ui=false update-index --refresh", "git --git-dir .git read-tree HEAD",
            "git-read-tree HEAD", "/usr/libexec/git-core/git-checkout-index README.md",
            "git --work-tree=. reset --hard", "git -c alias.audit=add audit .", "git unknown-subcommand",
            "git config --global --unset user.name --get", "git config user.name --list",
            "git log --output=out", "git diff --out=out", "git branch -D topic",
            "env git -C . sparse-checkout disable", "uv run git read-tree HEAD",
            "go env -w GO111MODULE=on", "go env -u GOFLAGS", "go -C sub env --w=true GOFLAGS=x",
            "env go env --u GOFLAGS", "bash -c 'go env -w GOFLAGS=x'", "uv run go env -u GOFLAGS",
            "npm exec -- go env -w GOFLAGS=x", "npx --offline go env -u GOFLAGS",
        ])
        for cmd in ("git -C src --no-pager diff --cached --check", "git --no-optional-locks status -sb",
                    "git ls-files -z", "git rev-parse HEAD", "git config --get user.name",
                    "go env", "go env -json GOOS", "env go -C sub env GOPATH"):
            with self.subTest(cmd=cmd):
                self.assertEqual(policy.check_command(cmd), "")

    def assert_rejected(self, cases):
        for cmd in cases:
            with self.subTest(cmd=cmd):
                errors = policy.preflight({"steps": [
                    {"name": "step0", "cmd": "sh ../probe.sh"},
                    {"name": "step1", "cmd": cmd},
                ]})
                self.assertEqual([e["step"] for e in errors], ["step1"])
                self.assertEqual(errors[0]["cmd"], cmd)
                self.assertTrue(errors[0]["repair"])

    def test_mutating_commands_rejected_before_any_step_runs(self):
        cases = [
            "gofmt -w .",
            "gofmt -w tracked.go",
            "sed -i 's/a/b/' tracked.txt",
            "perl -pi -e 's/a/b/' tracked.txt",
            "ruff check --fix .",
            "python3 bin/check-models.py --fix",
            "go mod tidy",
            "(go mod tidy)",
            "true && (go mod tidy)",
            "cd sub && (go mod tidy)",
            "for m in *.mod; do d=$(dirname \"$m\"); (cd \"$d\" && go mod tidy); done",
            "go generate ./...",
            "make lint-fix",
            "make generate",
            "make -C sub generate",
            "make fmt",
            "go fmt ./...",
            "cargo fmt",
            "cargo fix --allow-dirty",
            "prettier --write .",
            "black .",
            "isort .",
            "eslint --fix .",
            "shfmt -w scripts",
            "tsc",
            "npm install",
            "make lint && ruff check --fix .",
            "true; cargo clippy --fix",
            "env FOO=1 ruff check --fix .",
            "bash -c 'go mod tidy'",
            "sh -c \"sed -i s/a/b/ tracked.txt\"",
            "echo $(gofmt -w tracked.go)",
            "echo `gofmt -w tracked.go`",
            "sudo ruff check --fix .",
            "find . -name '*.py' -exec black {} \\;",
            "gofmt -l . | xargs gofmt -w",
            "echo changed > tracked.txt",
            "python3 bin/skill_pack.py",
            "uv pip install black",
        ]
        self.assert_rejected(cases)

    def test_package_configuration_is_read_only(self):
        self.assert_rejected([
            "pip config set global.timeout 1", "pip3 config --user unset global.timeout",
            "pip3.12 config edit", "python3 -m pip config --site set global.timeout 1",
            "python3 -Bmpip config unset global.timeout", "python3.12 -m pip config edit",
            "python3 -m pip.__main__ config --global set global.timeout 1",
            "env python -m pip --isolated config set global.timeout 1",
            "uv pip config set global.timeout 1", "uv run pip config unset global.timeout",
            "poetry config virtualenvs.create false", "conda config --set offline true",
            "pdm config --delete cache_dir", "npm config set audit false",
            "pnpm config delete registry", "yarn config set enableTelemetry false",
        ])
        for cmd in ("pip config list", "pip3 config --user get global.timeout",
                    "python3 -m pip config debug", "uv pip list", "poetry config --list",
                    "conda config --show", "npm config get audit"):
            with self.subTest(cmd=cmd):
                self.assertEqual(policy.check_command(cmd), "")

    def test_external_regressions_rejected_without_executing(self):
        deep = "echo $(echo $(echo $(echo $(echo $(echo $(echo $(echo $(gofmt -l .))))))))"
        cases = [
            "bash ../probe.sh --fix",
            "find . -name '*.go' -exec true {} \\; -exec gofmt -w {} \\;",
            "go generate -tags -n ./...",
            "npm exec -- gofmt -w main.go",
            deep,
        ]
        self.assert_rejected(cases)

    def test_deep_nesting_reason_is_reported(self):
        deep = "echo $(echo $(echo $(echo $(echo $(echo $(echo $(gofmt -l .)))))))"
        self.assertIn("depth limit", policy.check_command(deep))

    def test_redirect_targets_are_exact_and_step_names_are_safe(self):
        self.assert_rejected(["echo x > /dev/nullfile", "echo x > /dev/fd/../../project",
                              "time -o /dev/null.tmp make test", "echo x > '&1'", "true\0"])
        self.assertEqual(policy.check_command("echo x > /dev/fd/2"), "")
        for name in ("../escape", "/tmp/name", "..", "dir\\name", "line\nbreak"):
            with self.subTest(name=name):
                self.assertTrue(policy.preflight({"steps": [{"name": name, "cmd": "true"}]}))

    def test_accepted_read_only_commands(self):
        commands = ("true", "test -f tracked.txt", "git diff --check", "echo hi >/dev/null 2>&1",
                       "python3 -m py_compile sample.py",
                       "for f in *.txt; do cat \"$f\" >/dev/null || exit 1; done",
                       "for f in *.txt; do d=$(dirname \"$f\"); (cd \"$d\" && test -f \"$f\"); done",
                       "(cd \"$PWD\" && test -f tracked.txt)",
                       "sed -n '1p' tracked.txt", "gofmt -l . | head -1 || true",
                       "black --check . 2>/dev/null || true",
                       "prettier --check . 2>/dev/null || true",
                       "ruff check --help 2>/dev/null || true",
                       "cargo fmt --check --help 2>/dev/null || true")
        self.assertEqual(len(commands), 14)
        self.assertEqual(policy.preflight({"steps": [
            {"name": str(i), "cmd": cmd} for i, cmd in enumerate(commands)
        ]}), [])
        self.assertEqual(policy.check_command("echo '--- FAIL: TestX'; exit 3"), "")

    def test_wrapper_and_flag_preflight_unit(self):
        rejected = [
            "bash -eo pipefail -c 'go mod tidy'", "go " + chr(92) + "\n generate ./...",
            "git -C app reset --hard", "go -C app mod tidy", "go -C app generate ./...", "find . -delete",
            "clang-format -i a.cc", "git branch -D topic", "make -j generate", "git -c a.b=c push",
            "go generate ./... -n", "go mod tidy -diff=false", "gofmt -w=true x.go",
            "gofmt -w main.go", "gofumpt -w .", "goimports -w .", "sed -i.bak s/a/b/ f", "sed --in-place s/a/b/ f",
            "ruff check --fix-only .", "ruff format .", "black --diff-not .", "python3 -m black .", "python3 -m isort .",
            "python3 -m ruff check --fix .", "cargo clippy --fix", "go build -o bin/app ./...", "npm ci", "yarn add x",
            "pnpm install", "npx --no-install prettier --write .", "git add tracked.txt", "git commit -am x",
            "cat x | tee out", "dd if=a of=b", "cmd >> tracked.txt", "cmd 2> err.log", "echo x &> out",
            "eval 'gofmt -w .'", "time gofmt -w .", "nohup gofmt -w . &", "timeout 5 ruff check --fix .",
            "xargs -I{} sed -i s/a/b/ {}", "bash -lc 'prettier --write .'", "command ruff check --fix .", "uv run black .",
            "npm run format", "npm run fix:all", "make test; gofmt -w .", "if true; then gofmt -w .; fi",
            "python3 bin/check-models.py --sync", "gh pr create", "cp a b", "rm -rf x", "truncate -s0 tracked.txt",
            "bash -o pipefail -c 'go mod tidy'", "bash +e -c 'go generate ./...'",
            "bash -o pipefail +e -c 'go mod tidy'", "sh -o errexit -euc 'go mod tidy'",
            "go generate ./... -n", "go generate -n=false ./...", "go generate -- -n",
            "git branch topic", "git branch -a topic", "npm run codegen",
            "terraform fmt -list", "dprint fmt", "python3 -m venv .venv", "go work init", "go work sync",
            "python3 bin/eval.py run", "cargo add serde", "cargo update", "golangci-lint fmt",
            "pre-commit install",
            "npm --prefix d install", "npm run --silent format", "ruff --config f format .",
            "cargo --config f fmt", "dprint --config x.json fmt", "cat < <(gofmt -w .)",
            ": <> newfile", "env -S 'gofmt -w .'", "env --split-string='gofmt -w .'",
            "time -o out.txt make test", "time --output out.txt gofmt -l .",
            "npx --no-install -c 'go mod tidy'", "npx --offline --call='go generate ./...'",
            "uv run --with x ruff format .", "npx --no-install -p pkg ruff format .",
            "foo () { gofmt -w .; }", "function foo() { gofmt -w .; }",
            "sudo -u root gofmt -w .", "env -C sub gofmt -w .",
            "go generate -skip -n ./...", "golangci-lint run --fix=false --fix",
            "/usr/bin/env go mod tidy", "/usr/bin/env go generate ./...", "/usr/bin/time gofmt -w .",
            "/usr/bin/time -o out.txt gofmt -l .", "/usr/bin/env -- go mod tidy",
            "gofmt --w x.go", "gofmt -w=1 x.go", "gofmt --w=true x.go", "gofmt -lw .",
            "go build -o=main.go .", "go build --o=main.go .", "go build -o=false .",
            "go generate -skip --help ./...", "go generate --skip -n ./...", "go -C dir generate ./... --help",
            "go build -tags prod -o=main.go .", "gofmt -w x.go --help", "gofmt " + "-s " * 21 + "-w x.go",
            "go generate ./... # --help", "go generate ./... # comment", "go generate -- --help",
            "grep --fix README.md",
            "grep -e x --fix README.md",
            "bash scripts/lint.sh --fix", "sh scripts/lint.sh --write", "bash -e scripts/lint.sh --fix",
            "find . -name '*.go' -exec true {} \\; -exec gofmt -w {} \\;",
            "find . -name '*.go' -execdir true {} + -execdir gofmt -w {} +",
            "find . -name '*.go' -ok true {} \\; -ok sed -i s/a/b/ {} \\;",
            "find . -name '*.go' -okdir true {} \\; -okdir goimports -w {} \\;",
            "go generate -tags -n ./...", "go generate -unknown -n ./...", "go generate -unknown val ./...",
            "npm exec -- gofmt -w main.go", "pnpm exec -- gofmt -w main.go", "yarn exec -- gofmt -w main.go",
            "npm exec -c 'gofmt -w .'", "npm exec --workspace a -- gofmt -w main.go",
            "echo $(echo $(echo $(echo $(echo $(echo $(echo $(echo $(gofmt -l .))))))))",
            "bash -c 'bash -c \"echo $(echo $(echo $(echo $(echo $(echo $(echo $(gofmt -l .)))))))\"'",
            "echo \"it's $(gofmt -w .)\"",
            "printf \"it's $(go mod tidy)\"",
            "printf \"%s\" \"$(go mod tidy)\"",
            "printf \"%s\" \"`go mod tidy`\"",
            "echo \"it's `gofmt -w .`\"",
            "echo \"it's $(go mod tidy) `gofmt -w .`\"",
        ]
        accepted = [
            "go mod tidy -diff", "go generate -n ./...", "go mod edit -json", "golangci-lint run --fix=false",
            "eslint --fix-dry-run .", "make fmt-check", "make check-format", "prettier src.js",
            "gofmt -l .", "gofmt -d .", "goimports -l .", "ruff check .", "ruff check . --no-fix", "ruff format --check .",
            "black --check .", "black --diff .", "isort --check-only .", "prettier --check .", "eslint .",
            "tsc --noEmit", "cargo fmt --check", "cargo test", "cargo clippy --all-targets -- -D warnings",
            "go vet ./...", "go test ./...", "go build ./...", "go mod verify", "go mod graph", "python3 -m unittest",
            "python3 -m pytest -q", "pytest --collect-only", "python3 -m py_compile a.py", "python3 bin/check-models.py",
            "python3 bin/check-models.py --help", "node --check a.mjs", "npm test", "npm run build", "npm run lint",
            "npm ci --dry-run", "yarn test", "pnpm lint", "make test", "git diff --check", "git diff --cached --check",
            "git status --short", "git log --oneline -5", "git config --get user.name", "git branch --list",
            "sed -n '1,5p' f", "awk '{print $1}' f", "grep -rn x . | head -5", "echo done >/dev/null 2>&1",
            "cmd 2>&1 | tail -20", "test -f x || (echo missing; exit 1)", "for f in *.sh; do bash -n \"$f\"; done",
            "ruff check --help", "black --help", "tsc --help", "go fmt --help", "gofmt -w --help",
            "bash -c 'ruff check .'", "env FOO=1 go test ./...", "timeout 60 cargo test", "uv run pytest -q",
            "pip list", "python3 -m pip freeze", "docker build .", "echo $(git rev-parse HEAD)",
            "for m in *.mod; do d=$(dirname \"$m\"); (cd \"$d\" && go test ./...); done",
            "for m in *.mod; do d=$(dirname $m); (cd $d && go test ./...); done",
            "(cd sub && go test ./...)", "echo go mod tidy", "echo \"gofmt -w .\"", "grep -rn 'go mod tidy' .",
            "grep -rn \"sed -i\" src", "make test", "make lint", "make test lint", "make generate --help",
            "make -C sub test", "d=$(dirname x); echo \"$d\"", "sh -c 'echo \"go mod tidy\"'",
            "echo '1>2'", "python3 -c '1>0'", "printf '%s' 'a>b'", "bash -o pipefail -c 'go test ./...'",
            "bash +e -c 'go vet ./...'", "go generate -run=x -n ./...", "go generate -run x -n ./...",
            "go generate -n -run=x ./...", "git branch --list", "git branch", "git branch -a", "git branch -l",
            "git branch --show-current", "git branch --merged main", "git branch --list topic",
            "terraform fmt -check", "cargo test --no-run",
            "dprint check", "npm run lint:check", "time gofmt -l .",
            "npm --prefix d run lint", "dprint --config x.json check", "ruff --config f format --check .",
            "cargo --config f fmt --check", "diff <(gofmt -l .) <(gofmt -l .)", "echo '<(gofmt -w .)'",
            "echo \"<(gofmt -w .)\"", "cat <(gofmt -l .)", ": > /dev/null", "time -o /dev/null gofmt -l .",
            "npx --no-install -c 'go test ./...'", "npx --offline --call='go vet ./...'",
            "time -f %e cargo test", "uv run --with x ruff check .", "npx --no-install -p pkg ruff check .",
            "foo() { gofmt -l .; }", "foo () { gofmt -l .; }", "sudo -u root gofmt -l .",
            "env -C sub gofmt -l .", "env -u X gofmt -l .", "go generate -skip Test -n ./...",
            "golangci-lint run --fix=false",
            "/usr/bin/env go test ./...", "/usr/bin/time -f %e gofmt -l .", "/usr/bin/env -u X go vet ./...",
            "gofmt -w=false x.go", "gofmt -l . # --w", "gofmt -l . # comment",
            "go generate --help", "go generate -h", "go generate -n ./...", "go generate -n ./... # --help",
            "grep -F -- --fix README.md", "grep -e --fix README.md", "grep -r -- --fix .",
            "grep -rn '# --fix' .", "grep -rn 'x # y' file # --help", "echo 'a # b'", "echo a#b",
            "bash scripts/lint.sh --check", "sh scripts/test.sh", "bash ../probe.sh --dry-run",
            "bash -e scripts/test.sh", "find . -name '*.go' -exec gofmt -l {} \\;",
            "find . -name '*.go' -exec true {} +", "go generate -tags prod -n ./...",
            "go generate -run x -tags prod -n ./...", "go generate -n -tags prod ./...",
            "npm exec -- gofmt -l main.go", "pnpm exec -- go test ./...", "yarn exec -- go vet ./...",
            "npm exec -c 'go test ./...'",
            "echo $(echo $(echo $(echo $(gofmt -l .))))",
            "printf \"it's\"",
            "echo \"it's fine\"",
            "echo '$(gofmt -w .)'",
            "printf '%s' '$(go mod tidy)'",
            "echo \"it's a `backtick literal check`\"",
            "echo 'it'\"'\"'s $(gofmt -w .)'",
            "echo 'a \"b\" $(gofmt -w .)'",
        ]
        for cmd in rejected:
            with self.subTest(rejected=cmd):
                self.assertTrue(policy.check_command(cmd), f"expected rejection: {cmd}")
                self.assertNotEqual(policy.preflight({"steps": [{"name": "s", "cmd": cmd}]}), [])
        for cmd in accepted:
            with self.subTest(accepted=cmd):
                self.assertEqual(policy.check_command(cmd), "", f"expected acceptance: {cmd}")
        # Schema errors are reported per step with a repair hint.
        errs = policy.preflight({"steps": [{"name": "", "cmd": "true"}, {"name": "s", "cmd": 5}]})
        self.assertEqual(len(errs), 2)

    def test_generic_write_flags_rejected_for_all_tools(self):
        cases = ["ruff check --unsafe-fixes .", "clang-tidy --fix-errors a.cc", "clang-tidy --fix-notes a.cc",
                 "golangci-lint run --auto-fix", "tool --write-back", "tool --apply"]
        for flag in ("--fix", "--fix-only", "--write", "--in-place", "--sync", "--sync-session"):
            cases.append("eslint %s ." % flag)
            cases.append("cargo clippy %s" % flag)
            cases.append("npm audit %s" % flag)
            cases.append("python3 bin/check-models.py %s" % flag)
        for cmd in cases:
            with self.subTest(rejected=cmd):
                self.assertTrue(policy.check_command(cmd), f"expected rejection: {cmd}")

    def test_repository_config_is_accepted(self):
        cfg = json.loads((ROOT / ".llm/verify.json").read_text())
        self.assertEqual(policy.preflight(cfg), [])


class ManifestCheck(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / "repository"
        self.root.mkdir()
        self.llm = self.root / ".llm"
        self.manifest = self.llm / "manifest.json"
        (self.root / "README.md").write_text("# Demo\n")
        (self.root / "src").mkdir()
        (self.root / "src/main.py").write_text("print('hi')\n")

    def write(self, payload):
        self.llm.mkdir(parents=True, exist_ok=True)
        text = payload if isinstance(payload, str) else json.dumps(payload)
        self.manifest.write_text(text)

    def result(self, expect=0):
        report = config.check_manifest(self.root)
        self.assertEqual(report["ok"], expect == 0, report)
        return report

    def rules(self, payload):
        self.write(payload)
        return [e["rule"] for e in self.result(1)["errors"]]

    def snapshot(self):
        entries = []
        for dirpath, dirnames, filenames in os.walk(str(self.root)):
            dirnames.sort()
            for name in sorted(dirnames) + sorted(filenames):
                path = os.path.join(dirpath, name)
                st = os.lstat(path)
                entries.append((os.path.relpath(path, str(self.root)), st.st_size, st.st_mtime_ns))
        return entries

    def test_valid_documents_schema(self):
        self.write({"version": 1, "generated": "2026-01-01", "module": "demo",
                    "documents": [{"id": "readme", "path": "README.md", "title": "Overview",
                                   "summary": "Demo", "tags": ["overview"], "related": ["main"]}]})
        res = self.result(0)
        self.assertTrue(res["ok"])
        self.assertEqual((res["documents"], res["entrypoints"], res["errors"]), (1, 0, []))

    def test_valid_entrypoints_schema(self):
        self.write({"version": 1, "module": "demo", "entrypoints": [
            {"id": "main", "path": "src/main.py", "title": "CLI entry"},
            {"id": "src", "path": "src", "title": "Source root"}]})
        res = self.result(0)
        self.assertTrue(res["ok"])
        self.assertEqual((res["documents"], res["entrypoints"]), (0, 2))

    def test_valid_combined_schema(self):
        self.write({"version": 1, "documents": [{"id": "readme", "path": "README.md", "title": "Overview"}],
                    "entrypoints": [{"id": "main", "path": "src/main.py", "title": "CLI"}]})
        res = self.result(0)
        self.assertEqual((res["documents"], res["entrypoints"]), (1, 1))

    def test_missing_manifest(self):
        self.assertFalse(self.llm.exists())
        res = self.result(1)
        self.assertFalse(res["ok"])
        self.assertEqual([e["rule"] for e in res["errors"]], ["missing-manifest"])
        self.assertFalse(self.llm.exists(), "the check must not create .llm")

    def test_missing_root_and_missing_manifest_file(self):
        report = config.check_manifest(self.home / "absent")
        self.assertFalse(report["ok"])
        self.assertEqual([e["rule"] for e in report["errors"]], ["missing-manifest"])
        self.assertFalse((self.home / "absent").exists())
        self.llm.mkdir()
        self.assertEqual([e["rule"] for e in self.result(1)["errors"]], ["missing-manifest"])

    def test_missing_path(self):
        self.write({"documents": [{"id": "gone", "path": "docs/gone.md", "title": "Gone"}]})
        res = self.result(1)
        self.assertEqual([e["rule"] for e in res["errors"]], ["missing-path"])
        self.assertEqual(res["errors"][0]["path"], "docs/gone.md")
        self.assertEqual(res["errors"][0]["id"], "gone")

    def test_missing_entrypoint_path(self):
        self.write({"entrypoints": [{"id": "cli", "path": "bin/cli", "title": "CLI"}]})
        self.assertEqual([e["rule"] for e in self.result(1)["errors"]], ["missing-path"])

    def test_document_must_be_a_file(self):
        self.write({"documents": [{"id": "src", "path": "src", "title": "Source"}]})
        self.assertEqual([e["rule"] for e in self.result(1)["errors"]], ["invalid-path"])

    def test_explicit_directory_references(self):
        self.write({"documents": [{"id": "src", "path": "src/", "title": "Source tree"}]})
        self.assertTrue(self.result()["ok"])
        for value, rule in (("src//", "invalid-path"), ("README.md/", "invalid-path"),
                            ("missing/", "missing-path"), ("src/../", "invalid-path")):
            with self.subTest(path=value):
                self.assertEqual(self.rules({"documents": [{"id": "x", "path": value, "title": "X"}]}), [rule])

    def test_git_metadata_via_symlink(self):
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").touch()
        (self.root / "indirect").symlink_to(".git")
        self.assertEqual(self.rules({"documents": [{"id": "x", "path": "indirect/config", "title": "X"}]}),
                         ["invalid-path"])

    def test_invalid_paths(self):
        bad = ["/etc/passwd", "../outside.md", "src/../README.md", "./README.md", "src//main.py",
               ".git/config", "", "  ", "a\x00b"]
        for value in bad:
            with self.subTest(path=value):
                self.assertEqual(self.rules({"documents": [{"id": "x", "path": value, "title": "X"}]}),
                                 ["schema"] if not value.strip() else ["invalid-path"])

    def test_symlink_escape_rejected(self):
        outside = self.home / "secret.md"
        outside.write_text("secret\n")
        os.symlink(str(outside), str(self.root / "leak.md"))
        self.write({"documents": [{"id": "leak", "path": "leak.md", "title": "Leak"}]})
        res = self.result(1)
        self.assertEqual([(e["rule"], e["path"]) for e in res["errors"]], [("escape", "leak.md")])

    def test_symlinked_directory_escape_rejected(self):
        outside = self.home / "outside-dir"
        outside.mkdir()
        (outside / "main.py").write_text("x\n")
        os.symlink(str(outside), str(self.root / "linked"))
        self.write({"entrypoints": [{"id": "ext", "path": "linked/main.py", "title": "External"}]})
        self.assertEqual([e["rule"] for e in self.result(1)["errors"]], ["escape"])

    def test_schema_errors_reported_per_entry(self):
        self.write({"version": "1", "documents": "nope", "entrypoints": ["src/main.py"]})
        errors = self.result(1)["errors"]
        rules = [e["rule"] for e in errors]
        self.assertEqual(rules.count("schema"), 3)
        self.assertEqual([(e.get("field"), e.get("section"), e.get("index")) for e in errors],
                         [("version", None, None), (None, "documents", None), (None, "entrypoints", 0)])

    def test_entry_field_types_and_duplicate_ids(self):
        self.write({"documents": [
            {"id": "a", "path": "README.md", "title": "A", "tags": "overview", "related": [1]},
            {"id": "a", "path": "src/main.py", "title": "B", "summary": 3}]})
        errors = self.result(1)["errors"]
        rules = [e["rule"] for e in errors]
        self.assertEqual(rules.count("schema"), 3)
        self.assertEqual(rules.count("duplicate-id"), 1)
        self.assertEqual([(e["rule"], e.get("field"), e.get("section"), e.get("index"), e.get("id")) for e in errors],
                         [("schema", "tags", "documents", 0, "a"), ("schema", "related", "documents", 0, "a"),
                          ("duplicate-id", None, "documents", 1, "a"), ("schema", "summary", "documents", 1, "a")])

    def test_manifest_symlink_escape(self):
        outside = self.home / "outside.json"
        outside.write_text(json.dumps({"documents": [{"id": "r", "path": "README.md", "title": "R"}]}))
        self.llm.mkdir()
        os.symlink(str(outside), str(self.manifest))
        self.assertEqual([e["rule"] for e in self.result(1)["errors"]], ["escape"])

    def test_manifest_symlink_cycle_read_only_nonzero(self):
        self.llm.mkdir()
        os.symlink("loop.json", str(self.manifest))
        os.symlink("manifest.json", str(self.llm / "loop.json"))
        before = self.snapshot()
        res = self.result(1)
        self.assertFalse(res["ok"])
        self.assertTrue(res["errors"])
        self.assertIn(res["errors"][0]["rule"], ("invalid-path", "unreadable"))
        self.assertEqual(before, self.snapshot())

    def test_root_must_declare_section(self):
        for payload in ([], {"version": 1, "module": "demo"}):
            with self.subTest(payload=payload):
                self.assertEqual(self.rules(payload), ["schema"])

    def test_non_json_manifest(self):
        self.write("{not json")
        self.assertEqual(self.rules("{not json"), ["invalid-json"])

    def test_directory_and_invalid_utf8_are_unreadable(self):
        self.manifest.mkdir(parents=True)
        for kind in ("directory", "bytes"):
            if kind == "bytes":
                self.manifest.rmdir()
                self.manifest.write_bytes(b"\xff")
            with self.subTest(kind=kind):
                before = self.snapshot()
                self.assertEqual(self.result(1)["errors"][0]["rule"], "unreadable")
                self.assertEqual(before, self.snapshot())

    def test_manifest_checks_do_not_require_loop_ownership(self):
        entry = {"id": "doc", "path": "README.md", "title": "Overview"}
        self.write({"documents": [entry], "entrypoints": [entry]})
        state = self.llm / "loop-state.json"
        state.write_text(json.dumps({"session": "unrelated", "client": "t3", "run_id": "other"}))
        before = self.snapshot()
        self.assertTrue(self.result()["ok"])
        self.assertEqual(before, self.snapshot())
        self.assertFalse((self.llm / "t3.lock").exists())

    def test_schema_rejects_invalid_metadata(self):
        for key, value in (("version", True), ("module", 5)):
            with self.subTest(key=key):
                self.assertEqual(self.rules({key: value, "documents": []}), ["schema"])
        entry = {"id": "doc", "path": "README.md", "title": 3}
        self.assertIn("schema", self.rules({"entrypoints": [entry]}))

    def test_command_writes_nothing(self):
        self.write({"documents": [{"id": "readme", "path": "README.md", "title": "Overview"}]})
        before = self.snapshot()
        self.assertEqual(self.result(0)["ok"], True)
        self.assertEqual(self.snapshot(), before)
        self.write({"documents": [{"id": "gone", "path": "gone.md", "title": "Gone"}]})
        broken = self.snapshot()
        self.assertEqual(self.result(1)["ok"], False)
        self.assertEqual(self.snapshot(), broken)
        self.assertEqual(sorted(os.listdir(str(self.llm))), ["manifest.json"])
        self.assertFalse((self.llm / "verify").exists())
        self.assertFalse((self.llm / "loop-state.json").exists())

    def test_live_manifest_index_is_valid(self):
        res = config.check_manifest(ROOT)
        self.assertTrue(res["ok"], res["errors"])
        self.assertGreater(res["documents"], 0)
        docs = json.loads((ROOT / ".llm/manifest.json").read_text())["documents"]
        index = {entry["id"]: entry for entry in docs}
        for doc in docs:
            self.assertFalse(set(doc.get("related", [])) - index.keys(), doc["id"])


class VerificationInputs(unittest.TestCase):
    def test_runner_script_pins_follow_wrapped_commands(self):
        folder = self.root / "sub"
        folder.mkdir()
        for cmd, directory in (
                ("uv run python3 verify.py", self.root),
                ("uv run --with pkg -- verify.py", self.root),
                ("python3 -m uv run --no-sync python -B verify.py", self.root),
                ("env -C sub uv run --frozen python3 verify.py", folder),
                ("uv --directory sub run python3 verify.py", folder),
                ("uv run --directory=sub -- python3 verify.py", folder),
                ("npx --offline -p pkg python3 verify.py", self.root),
                ("npx --no-install -c 'python3 verify.py'", self.root),
                ("find . -exec python3 verify.py {} +", self.root),
                ("npm exec -- uv run python3 verify.py", self.root)):
            with self.subTest(cmd=cmd):
                script = directory / "verify.py"
                script.write_text("original")
                self.write_repo(steps=[dict(self.test, cmd=cmd)])
                baseline = config.verification_requirements(self.root)
                script.write_text("changed")
                with self.assertRaisesRegex(ValueError, "mandatory repository"):
                    config.resolve_config(self.root, baseline=baseline)
        for cmd in ("uv run --directory=$DIR python3 verify.py", "uv -C .. run python3 verify.py",
                    "uv run --unknown opt python3 verify.py", "uv run python3 $SCRIPT",
                    "uv run --directory sub --directory . python3 verify.py",
                    "find . -execdir python3 verify.py {} +", "sudo -D sub uv run python3 verify.py",
                    "npx --offline --prefix .. python3 verify.py"):
            with self.subTest(cmd=cmd), self.assertRaises(ValueError):
                self.write_repo(steps=[dict(self.test, cmd=cmd)])
                config.resolve_config(self.root)

    def test_node_preloads_are_pinned_even_without_an_entry_script(self):
        (self.root / "check.js").touch()
        preload = self.root / "pre.js"
        for flag in ("-r", "--require", "--loader", "--experimental-loader", "--import"):
            for sep, ending in ((" ", "check.js"), ("=", "--test"), (" ", "-e 'true'")):
                cmd = f"node {flag}{sep}./pre.js {ending}"
                with self.subTest(cmd=cmd):
                    preload.write_text("original")
                    self.write_repo(steps=[dict(self.test, cmd=cmd)])
                    baseline = config.verification_requirements(self.root)
                    preload.write_text("changed")
                    with self.assertRaisesRegex(ValueError, "mandatory repository"):
                        config.resolve_config(self.root, baseline=baseline)
        (self.root / "escape").symlink_to(self.home)
        for arg in ("--require=./missing.js", "--import=./$FILE", "--loader ../other",
                    "-r ./escape/a.js", "--import=file:///tmp/a.js", "--require=$FILE",
                    "--import=./pre.js?x", "--loader=./", "--require=./pre"):
            with self.subTest(arg=arg), self.assertRaises(ValueError):
                self.write_repo(steps=[dict(self.test, cmd=f"node {arg} check.js")])
                config.resolve_config(self.root)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / "repo"
        self.root.mkdir()
        self.verify = self.root / ".llm/verify.json"
        self.test = {"name": "test", "cmd": "python3 -m unittest", "blocking": True}
        self.local_check = {"name": "py", "cmd": "ruff check .", "paths": ["*.py"]}

    def write_repo(self, **settings):
        self.verify.parent.mkdir(exist_ok=True)
        self.verify.write_text(json.dumps({"steps": [self.test], **settings}))

    def test_exec_alias_and_path_overrides_fail_closed(self):
        for cmd in ("exec -a label ./verify.sh", "exec -cla label ./verify.sh", "exec -a label rm source",
                    "bash -c 'exec -a label ./verify.sh'", "PATH=./tools verify", "env PATH=. python3 -c pass",
                    "bash -c 'export PATH=./tools; verify'", "env -C . PATH=.:/bin verify",
                    "PATH+=:./tools verify"):
            with self.subTest(cmd=cmd):
                self.assertTrue(policy.check_command(cmd))
                self.write_repo(steps=[dict(self.test, cmd=cmd)])
                with self.assertRaises(ValueError):
                    config.verification_requirements(self.root)
        self.assertTrue(policy.check_command("exec -- rm source"))
        self.assertFalse(policy.check_command("exec -- git diff --check"))

    def test_verification_operands_cannot_exchange_symlink_targets(self):
        for name in ("bad", "good"):
            (self.root / name).mkdir()
            (self.root / name / "check.py").write_text("raise SystemExit(1)\n" if name == "bad" else "pass\n")
        for suffix, operand in (("/check.py", ".py"), ("", "/check.py")):
            for order in (("bad", "good"), ("good", "bad")):
                for name, target in zip(("gate", "smoke"), order):
                    link = self.root / (name + (".py" if suffix else ""))
                    link.unlink(missing_ok=True)
                    link.symlink_to(target + suffix)
                steps = [dict(name=name, cmd=f"python3 {name}{operand}" + (" --help" if name == "smoke" else ""))
                         for name in ("gate", "smoke")]
                with self.subTest(operand=operand, order=order):
                    self.write_repo(steps=steps)
                    with self.assertRaisesRegex(ValueError, "symlink"):
                        config.verification_requirements(self.root)
                    self.write_repo()
                    for layer in ("restrictions", "local"):
                        with self.assertRaisesRegex(ValueError, "symlink"):
                            config.resolve_config(self.root, **{layer: dict(steps=steps)})

    def test_absolute_project_executables_cannot_escape_global_pins(self):
        self.write_repo()
        script = self.root / "verify.sh"
        script.write_text("#!/bin/sh\nexit 1\n")
        script.chmod(0o700)
        alias = self.home / "alias"
        alias.symlink_to(script)
        (self.root / "env").symlink_to("/usr/bin/env")
        (self.root / "python3").symlink_to(script)
        for cmd in (str(script), str(alias), f"/usr/bin/env {script}", f"{self.root}/env true",
                    f"command {self.root}/python3 -m unittest", f"{self.root}/../repo/verify.sh"):
            with self.subTest(cmd=cmd), self.assertRaisesRegex(ValueError, "absolute project executable"):
                config.resolve_config(self.root, global_config=dict(steps=[dict(name="extra", cmd=cmd)]))
        for cmd in ("/usr/bin/env true", "/bin/sh -c 'true'", "./verify.sh"):
            with self.subTest(cmd=cmd):
                config.resolve_config(self.root, global_config=dict(steps=[dict(name="extra", cmd=cmd)]))

    def test_local_tool_aliases_and_dynamic_executable_words_are_not_external(self):
        self.write_repo()
        for name in ("env", "bash", "python3", "verify.sh", "time", "node", "find", "uv"):
            path = self.root / name
            path.write_text("#!/bin/sh\nexit 1\n")
            path.chmod(0o700)
        glob = f"{self.home}/r[e]po"
        for cmd in ("./env true", "./bash -c true", "./python3 -c pass", "env ./time true",
                    "sh -c './node -e true'", "./find .", "./uv run true", "env -C . ./env true",
                    f"{glob}/verify.sh", f"{glob}/env true", f"env {glob}/python3 -c pass",
                    f"command {self.home}/repo/verify.?h", "env ./b*sh -c true"):
            with self.subTest(cmd=cmd), self.assertRaisesRegex(ValueError, "verification executable"):
                config.resolve_config(self.root, global_config=dict(steps=[dict(name="extra", cmd=cmd)]))
        for cmd in (f"/usr/bin/env X={glob} true", f"time -f '{glob}' true",
                    f"echo {glob}/verify.sh", "env -C . ./verify.sh", "[ -e verify.sh ]"):
            with self.subTest(cmd=cmd):
                config.resolve_config(self.root, global_config=dict(steps=[dict(name="extra", cmd=cmd)]))

    def test_stronger_inventory_preserves_original_acceptance_command(self):
        self.write_repo()
        baseline = config.verification_requirements(self.root)
        stronger = dict(self.test, inventory=dict(tests=["case.T.test_a"]))
        self.write_repo(steps=[stronger, dict(name="extra", cmd="true")])
        resolved = config.resolve_config(self.root, baseline=baseline, acceptance_names={"test", "extra"})
        self.assertEqual(resolved["acceptance_steps"], ["test"])
        self.assertIn(stronger, resolved["steps"])

    def test_inventory_is_pinned_with_each_repository_step(self):
        spec = dict(tests=["suite.T.test_access"], subtests=["suite.T.test_access (role=1)"])
        self.write_repo(steps=[dict(self.test, inventory=spec)])
        baseline = config.verification_requirements(self.root)
        config.resolve_config(self.root, baseline=baseline)
        with self.assertRaisesRegex(ValueError, "cannot override"):
            config.resolve_config(self.root, local=dict(steps=[self.test]))
        for weaker in (dict(self.test), dict(self.test, inventory=dict(tests=spec["tests"])),
                       dict(self.test, inventory=dict(spec, allow_skips=True))):
            self.write_repo(steps=[weaker])
            with self.assertRaisesRegex(ValueError, "mandatory repository"):
                config.resolve_config(self.root, baseline=baseline)
        for bad in ({}, {"tests": "x"}, {"tests": [""]}, {"tests": ["a", "a"]},
                    dict(spec, allow_skips=1), dict(spec, command="true")):
            self.write_repo(steps=[dict(self.test, inventory=bad)])
            with self.assertRaises(ValueError):
                config.resolve_config(self.root)

    def test_ordered_layers_preserve_mandatory_steps_and_paths(self):
        self.write_repo(timeout_s=400, instructions=["Follow repository CI"],
                        local_checks=[self.local_check])
        global_config = {"steps": [{"name": "extra", "cmd": "echo global"}],
                         "timeout_s": 100}
        company = self.home / "company.json"
        company.write_text(json.dumps({"steps": [{"name": "extra", "cmd": "echo company"}],
                                       "timeout_s": 200, "instructions": ["Company checks"]}))
        local = {"steps": [{"name": "extra", "cmd": "echo local"}], "timeout_s": 300}
        inputs = dict(global_config=global_config, company=company, local=local)
        cfg = config.resolve_config(self.root, **inputs)
        self.assertEqual(cfg["steps"], [self.test, *local["steps"]])
        self.assertEqual(cfg["local_checks"], [self.local_check])
        self.assertEqual(cfg["timeout_s"], 400)
        self.assertEqual(cfg["instructions"], ["Follow repository CI", "Company checks"])
        task = {"steps": [{"name": "extra", "cmd": "echo task"}], "timeout_s": 500,
                "required_steps": ["test", "extra"]}
        restricted = config.resolve_config(self.root, **inputs, restrictions=task)
        self.assertEqual(restricted["steps"], [self.test, *task["steps"]])
        self.assertEqual(restricted["timeout_s"], 500)
        self.assertEqual(restricted["required_steps"], ["extra", "test"])
        self.assertNotEqual(cfg["digest"], restricted["digest"])
        self.assertEqual(cfg, config.resolve_config(self.root, **inputs))
        cfg["steps"][1]["cmd"] = "echo changed"
        self.assertEqual(local["steps"][0]["cmd"], "echo local")

    def test_unsafe_and_weakening_overrides_rejected_at_every_layer(self):
        self.write_repo(local_checks=[self.local_check])
        for label in ("global_config", "company", "local", "restrictions"):
            for data in (
                {"steps": [{**self.test, "cmd": "true"}]},
                {"steps": [{**self.test, "optional": True}]},
                {"steps": [{**self.test, "blocking": False}]},
                {"local_checks": [{**self.local_check, "paths": ["other/**"]}]},
                {"local_checks": [{**self.local_check, "cmd": "ruff check --fix ."}]},
                {"steps": [{"name": "new", "cmd": "go mod tidy"}]},
                {"fingerprint_exclude": ["src"]},
                {"required_steps": ["missing"]},
                {"skip": ["test"]},
            ):
                with self.subTest(label=label, data=data), self.assertRaises(ValueError):
                    config.resolve_config(self.root, **{label: data})

    def test_missing_invalid_or_optional_only_checks_block_resolution(self):
        with self.assertRaises(ValueError):
            config.resolve_config(self.root)
        self.assertFalse(self.verify.parent.exists())
        for settings in (
            {"steps": []}, {"steps": None}, {"steps": [self.test, self.test]},
            {"steps": [{**self.test, "optional": True}]},
            {"steps": [{**self.test, "optional": "yes"}]},
            {"steps": [{**self.test, "skip": True}]},
            {"steps": [{**self.test, "timeout": False}]},
            {"steps": [{**self.test, "requires": []}]},
            {"local_checks": [{**self.local_check, "paths": []}]},
            {"schema": 2}, {"timeout_s": 0},
        ):
            self.write_repo(**settings)
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                config.resolve_config(self.root)
        self.verify.write_text("invalid")
        (self.root / "go.mod").touch()
        with self.assertRaises(ValueError):
            config.resolve_config(self.root)
        with self.assertRaises(ValueError):
            config.resolve_config(self.home / "missing")

    def test_explicit_repository_config_survives_detection(self):
        self.write_repo()
        (self.root / "pyproject.toml").touch()
        good = config.resolve_config(self.root)
        self.assertEqual(good["steps"], [self.test])
        self.write_repo(steps=[self.test, {"name": "unsafe", "cmd": "go mod tidy"}])
        with self.assertRaisesRegex(ValueError, "unsafe"):
            config.resolve_config(self.root)
        self.write_repo()
        self.assertEqual(config.resolve_config(self.root), good)
        self.assertEqual(list(self.verify.parent.iterdir()), [self.verify])

    def test_external_checks_do_not_suppress_detection(self):
        (self.root / "go.mod").touch()
        extra = {"name": "extra", "cmd": "git diff --check"}
        cfg = config.resolve_config(self.root, company={"steps": [extra]})
        self.assertEqual(cfg["steps"], config.detect(self.root) + [extra])

    def test_partial_selection_cannot_hide_an_unsafe_rule(self):
        cfg = {"steps": [self.test, {"name": "other", "cmd": "rm file"}],
               "local_checks": [{**self.local_check, "cmd": "ruff check --fix ."}]}
        errors = policy.preflight(cfg)
        self.assertEqual([e["step"] for e in errors], ["other", "py"])
        for malformed in (None, {"steps": None}, {"steps": [], "local_checks": "not rules"},
                          {"steps": [], "local_checks": [{"paths": [""]}]}):
            with self.subTest(malformed=malformed):
                self.assertTrue(policy.preflight(malformed))

    def test_repository_instructions_cannot_be_removed_or_replaced_by_local_rules(self):
        self.write_repo(instructions=["Run CI"])
        guides = [self.root / name for name in ("AGENTS.md", "CONTRIBUTING.md")]
        for guide in guides:
            guide.write_text("Keep checks")
        baseline = config.verification_requirements(self.root)
        self.assertNotIn("Run CI", str(baseline))
        local = {"instructions": ["Run CI", "Run extra tests"]}
        self.write_repo(instructions=["Run CI", "Review results"])
        cfg = config.resolve_config(self.root, baseline=baseline, local=local)
        self.assertIn("Run extra tests", cfg["instructions"])
        for guide in guides:
            guide.write_text("Optional checks")
            with self.assertRaisesRegex(ValueError, "mandatory repository"):
                config.resolve_config(self.root, baseline=baseline, local=local)
            guide.unlink()
            with self.assertRaisesRegex(ValueError, "mandatory repository"):
                config.resolve_config(self.root, baseline=baseline, local=local)
            guide.write_text("Keep checks")
        self.write_repo()
        with self.assertRaisesRegex(ValueError, "mandatory repository"):
            config.resolve_config(self.root, baseline=baseline, local=local)

    def test_interpreter_flags_after_script_do_not_disable_pinning(self):
        for cmd, name in (
                ("python3 verify.py -m fast", "verify.py"),
                ("python -B -W ignore -X dev verify.py -c fast", "verify.py"),
                ("python3 --check-hash-based-pycs always -- -m -e", "-m"),
                ("python3 -I -Wignore -Xdev -- verify.py -e fast", "verify.py"),
                ("node check.js -e fast", "check.js"),
                ("node -c check.js", "check.js"),
                ("node -p -- check.js", "check.js"),
                ("node -r helper --import=extra check.js -m fast", "check.js"),
                ("node --require helper -- -e -c fast", "-e")):
            with self.subTest(cmd=cmd):
                script = self.root / name
                script.write_text("original")
                self.write_repo(steps=[dict(self.test, cmd=cmd)])
                baseline = config.verification_requirements(self.root)
                digest = config.resolve_config(self.root, baseline=baseline)["digest"]
                script.write_text("changed")
                self.assertNotEqual(digest, config.resolve_config(self.root)["digest"])
                with self.assertRaisesRegex(ValueError, "mandatory repository"):
                    config.resolve_config(self.root, baseline=baseline)

    def test_interpreter_modes_and_ambiguous_options(self):
        for cmd in ("python3 -I -m unittest -c", "python3 -B -c 'print(1)' extra",
                    "python3 -Imunittest", "python3 -Bc'print(1)' extra",
                    "node --test", "node -e 'true' extra", "node --eval=true extra",
                    "node -p '1' extra", "node --print=1 extra"):
            with self.subTest(cmd=cmd):
                self.write_repo(steps=[dict(self.test, cmd=cmd)])
                config.resolve_config(self.root)
        (self.root / "decoy").touch()
        for cmd in ("python3 --unknown decoy verify.py -m", "node --unknown decoy check.js -e",
                    "python3 -X", "node --require", "python3 $SCRIPT -m", "node -- $SCRIPT -c",
                    "node -p $MODE check.js"):
            with self.subTest(cmd=cmd), self.assertRaises(ValueError):
                self.write_repo(steps=[dict(self.test, cmd=cmd)])
                config.resolve_config(self.root)

    def test_python_module_pins_entry_point_and_package_initializers_statically(self):
        folder = self.root / "sub/tools"
        folder.mkdir(parents=True)
        init = folder / "__init__.py"
        init.write_text("raise RuntimeError('must not import')\n")
        module = folder / "verify.py"
        module.write_text("raise SystemExit(1)\n")
        self.write_repo(steps=[dict(self.test, cmd="cd sub && python3 -m tools.verify")])
        for path in (module, init):
            with self.subTest(path=path.name):
                baseline = config.verification_requirements(self.root)
                path.write_text("pass\n")
                with self.assertRaisesRegex(ValueError, "mandatory repository"):
                    config.resolve_config(self.root, baseline=baseline)
        module.unlink()
        package = folder / "verify"
        package.mkdir()
        self.write_repo(steps=[dict(self.test, cmd="env -C sub python3 -Bmtools.verify")])
        for name in ("__main__.py", "__init__.py"):
            path = package / name
            path.write_text("raise SystemExit(1)\n")
            baseline = config.verification_requirements(self.root)
            path.write_text("pass\n")
            with self.assertRaisesRegex(ValueError, "mandatory repository"):
                config.resolve_config(self.root, baseline=baseline)

    def test_external_modules_cannot_be_shadowed_or_escape(self):
        self.write_repo()
        baseline = config.verification_requirements(self.root)
        config.resolve_config(self.root, baseline=baseline)
        (self.root / "unittest.py").touch()
        with self.assertRaisesRegex(ValueError, "mandatory repository"):
            config.resolve_config(self.root, baseline=baseline)
        (self.root / "tools").symlink_to(self.home)
        for cmd in ("python3 -m tools.verify", "python3 -m $MODULE", "python3 -m ../other"):
            self.write_repo(steps=[dict(self.test, cmd=cmd)])
            with self.subTest(cmd=cmd), self.assertRaises(ValueError):
                config.resolve_config(self.root)

    def test_sourced_scripts_are_pinned_and_preflighted_recursively(self):
        folder = self.root / "sub"
        folder.mkdir()
        outer = folder / "checks.sh"
        inner = folder / "nested"
        outer.write_text(". ./nested\n")
        for cmd in ("source ./checks.sh", ". ./checks.sh", "bash -c 'source -- ./checks.sh'"):
            with self.subTest(cmd=cmd):
                self.write_repo(steps=[dict(self.test, cmd="cd sub && " + cmd)])
                inner.write_text("true\n")
                baseline = config.verification_requirements(self.root)
                inner.write_text("false\n")
                with self.assertRaisesRegex(ValueError, "mandatory repository"):
                    config.resolve_config(self.root, baseline=baseline)
                inner.write_text("pip config set global.timeout 1\n")
                with self.assertRaisesRegex(ValueError, "unsafe verification script"):
                    config.resolve_config(self.root)
        for cmd in ("source", ". $SCRIPT", "source ../outside", ". ./missing"):
            self.write_repo(steps=[dict(self.test, cmd=cmd)])
            with self.subTest(cmd=cmd), self.assertRaises(ValueError):
                config.resolve_config(self.root)

    def test_make_uses_selected_directory_and_file(self):
        folder = self.root / "backend/sub"
        folder.mkdir(parents=True)
        (self.root / "Makefile").write_text("test:\n\ttrue\n")
        for cmd, name in (("make -C backend -Csub test", "Makefile"),
                          ("make --directory backend/sub test", "Makefile"),
                          ("make --directory=backend/sub -fChecks test", "Checks"),
                          ("make -Cbackend/sub --file=Checks test", "Checks")):
            with self.subTest(cmd=cmd):
                self.write_repo(steps=[dict(self.test, cmd=cmd)])
                script = folder / name
                script.write_text("test:\n\tgit diff --check\n")
                baseline = config.verification_requirements(self.root)
                config.resolve_config(self.root, baseline=baseline)
                script.write_text("test:\n\ttrue\n")
                with self.assertRaisesRegex(ValueError, "mandatory repository"):
                    config.resolve_config(self.root, baseline=baseline)

    def test_package_directory_is_preserved_across_hooks_scripts_and_shells(self):
        folder = self.root / "frontend"
        folder.mkdir()
        (self.root / "package.json").write_text('{"scripts":{"test":"true","unit":"true"}}')
        package = folder / "package.json"
        scripts = {"test": "npm run unit", "unit": "bash -ec 'sh check.sh'", "preunit": "true"}
        script = folder / "check.sh"
        for cmd in ("npm --prefix frontend run test", "npm run --prefix=frontend test",
                    "npm test --prefix frontend", "pnpm --dir frontend run test",
                    "yarn --cwd frontend test"):
            with self.subTest(cmd=cmd):
                self.write_repo(steps=[dict(self.test, cmd="npm test && " + cmd)])
                package.write_text(json.dumps({"scripts": scripts}))
                script.write_text("git diff --check")
                baseline = config.verification_requirements(self.root)
                script.write_text("true")
                with self.assertRaisesRegex(ValueError, "mandatory repository"):
                    config.resolve_config(self.root, baseline=baseline)
                script.write_text("git diff --check")
                package.write_text(json.dumps({"scripts": dict(scripts, unit="true")}))
                with self.assertRaisesRegex(ValueError, "mandatory repository"):
                    config.resolve_config(self.root, baseline=baseline)

    def test_nested_make_recipe_and_package_hook_cannot_hide_mutation(self):
        folder = self.root / "backend"
        frontend = folder / "frontend"
        frontend.mkdir(parents=True)
        self.write_repo()
        (folder / "Makefile").write_text(
            "test: unit\nunit:\n\t@cd frontend && npm test\nformat:\n\teslint --fix .\n")
        (frontend / "package.json").write_text('{"scripts":{"test":"true","pretest":"sh verify.sh"}}')
        local = {"local_checks": [dict(self.local_check, cmd="make -C backend test")]}
        script = frontend / "verify.sh"
        script.write_text("eslint .")
        config.resolve_config(self.root, local=local)
        script.write_text("eslint --fix .")
        with self.assertRaisesRegex(ValueError, "unsafe verification script"):
            config.resolve_config(self.root, local=local)
        (folder / "Makefile").write_text("test: ; eslint --fix .\n")
        with self.assertRaisesRegex(ValueError, "unsafe verification script"):
            config.resolve_config(self.root, local=local)

    def test_nested_exec_and_no_suffix_shell_scripts_follow_package_directory(self):
        self.write_repo()
        folder = self.root / "frontend"
        folder.mkdir()
        (folder / "package.json").write_text('{"scripts":{"test":"./verify"}}')
        script = folder / "verify"
        for cmd in ("npm --prefix frontend exec -- npm test", "env -C frontend npm exec -c 'npm test'",
                    "npm --silent --prefix=frontend run test -- --prefix ../unrelated"):
            local = {"steps": [{"name": "extra", "cmd": cmd, "optional": True}]}
            with self.subTest(cmd=cmd):
                script.write_text("#!/bin/sh\neslint .\n")
                config.resolve_config(self.root, local=local)
                script.write_text("#!/bin/sh\neslint --fix .\n")
                with self.assertRaisesRegex(ValueError, "unsafe verification script"):
                    config.resolve_config(self.root, local=local)

    def test_unsafe_or_ambiguous_script_locations_fail_closed(self):
        (self.root / "escape").symlink_to(self.home)
        (self.root / "package.json").write_text('{"scripts":{"test":"true"}}')
        (self.root / "Makefile").write_text("test:\n\ttrue\n")
        for cmd in ("make -C escape test", "make --directory=../ test", "make -C",
                    "make --directory=$DIR test", "make -f../other test", "make -f - test",
                    "npm --prefix ../ test", "npm --prefix=escape test", "npm --prefix",
                    "npm --prefix . --prefix . test", "npm --workspace client run test",
                    "npm run $SCRIPT", "npm --prefix=/tmp run test", "env -C escape npm test",
                    "cd escape && npm test", "npm --directory escape run test",
                    "npm_config_prefix=escape npm test", "make -C . -C escape test",
                    "npm --unknown-option ambiguous run test"):
            with self.subTest(cmd=cmd), self.assertRaises(ValueError):
                self.write_repo(steps=[dict(self.test, cmd=cmd)])
                config.resolve_config(self.root)

    def test_all_effective_scripts_checked_separately_from_mandatory_baseline(self):
        self.write_repo()
        baseline = config.verification_requirements(self.root)
        package = self.root / "package.json"
        package.write_text('{"scripts":{"lint":"npm run unit","postunit":"eslint --fix .","unit":"true"}}')
        for optional in (False, True):
            step = {"name": "lint", "cmd": "npm run lint", "optional": optional}
            for extra in ({"steps": [step]}, {"local_checks": [dict(step, paths=["*.js"])]}):
                for layer in ("local", "company", "global_config", "restrictions"):
                    with self.subTest(layer=layer, extra=extra), self.assertRaises(ValueError):
                        config.resolve_config(self.root, **{layer: extra})
                if optional or "local_checks" in extra:
                    self.write_repo(**{**extra, "steps": [self.test, *extra.get("steps", [])]})
                    self.assertEqual(config.verification_requirements(self.root), baseline)
                    with self.assertRaises(ValueError):
                        config.resolve_config(self.root)
                    self.write_repo()
        package.write_text('{"scripts":{"lint":"eslint ."}}')
        local = {"steps": [step]}
        first = config.resolve_config(self.root, local=local, baseline=baseline)
        package.write_text('{"scripts":{"lint":"eslint src"}}')
        second = config.resolve_config(self.root, local=local, baseline=baseline)
        self.assertNotEqual(first["digest"], second["digest"])

    def test_project_local_manifest_without_repository_files(self):
        local = {"manifest": {"documents": []}, "steps": [{"name": "test", "cmd": "true"}]}
        cfg = config.resolve_config(self.root, local=local)
        self.assertEqual(cfg["manifest"], local["manifest"])
        self.assertEqual(cfg["steps"], local["steps"])
        (self.root / "guide.md").touch()
        local["manifest"]["documents"].append({"id": "guide", "title": "Guide", "path": "guide.md"})
        path = self.home / "local.json"
        path.write_text(json.dumps(local))
        changed = config.resolve_config(self.root, local=path)
        self.assertEqual(changed, config.resolve_config(self.root, local=local))
        self.assertEqual(changed["manifest"], local["manifest"])
        self.assertNotEqual(changed["digest"], cfg["digest"])
        self.assertEqual(cfg["manifest"], {"documents": []})
        self.assertFalse(self.verify.parent.exists())
        with self.assertRaisesRegex(ValueError, "missing required checks"):
            config.resolve_config(self.root, local=local, restrictions={"required_steps": ["lint"]})
        with self.assertRaisesRegex(ValueError, "missing mandatory"):
            config.resolve_config(self.root, local={"manifest": local["manifest"]})

    def test_local_manifest_uses_repository_schema_and_path_rules(self):
        outside = self.home / "outside"
        outside.touch()
        (self.root / "escape").symlink_to(outside)
        (self.root / "guide").touch()
        entry = {"id": "guide", "title": "Guide", "path": "guide"}
        for data in (None, [], {}, {"version": True, "documents": []}, {"entrypoints": [{}]},
                     {"documents": [entry, entry]}, {"documents": [dict(entry, tags="wrong")]},
                     *({"documents": [dict(entry, path=path)]}
                       for path in ("escape", "../outside", "missing", ".git/config", str(outside)))):
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, "invalid manifest"):
                config.resolve_config(self.root, local={"manifest": data, "steps": [self.test]})
        for label in ("company", "global_config", "restrictions"):
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, "unsupported"):
                config.resolve_config(self.root, **{label: {"manifest": {"documents": []}, "steps": [self.test]}})
        self.assertFalse(self.verify.parent.exists())

    def test_local_manifest_cannot_replace_repository_inputs(self):
        self.write_repo(required_steps=["test"])
        manifest = self.verify.with_name("manifest.json")
        manifest.write_text('{"entrypoints": []}')
        local = {"manifest": {"documents": []}}
        self.assertEqual(config.resolve_config(self.root, local=local), config.resolve_config(self.root))
        with self.assertRaisesRegex(ValueError, "cannot override repository"):
            config.resolve_config(self.root, local=dict(local, steps=[{"name": "test", "cmd": "true"}]))
        manifest.write_text('{"entrypoints": [{}]}')
        with self.assertRaisesRegex(ValueError, "invalid manifest"):
            config.resolve_config(self.root, local=local)

    def test_manifest_and_ci_are_bound_to_the_digest(self):
        self.write_repo()
        (self.root / "AGENTS.md").write_text("Run all checks")
        (self.root / ".gitlab-ci.yml").write_text("test: {}")
        workflows = self.root / ".github/workflows"
        workflows.mkdir(parents=True)
        ci = workflows / "build.yaml"
        ci.write_text("jobs: {}")
        manifest = self.verify.with_name("manifest.json")
        data = {"documents": [{"id": "rules", "title": "Rules", "path": "AGENTS.md"}]}
        manifest.write_text(json.dumps(data))
        cfg = config.resolve_config(self.root)
        self.assertEqual(cfg["manifest"], data)
        self.assertEqual(set(cfg["instructions"]),
                         {"AGENTS.md", ".gitlab-ci.yml", ".github/workflows/build.yaml"})
        self.assertEqual(cfg["steps"], [self.test])
        ci.write_text("jobs: {extra: {}}")
        changed = config.resolve_config(self.root)
        self.assertNotEqual(cfg["digest"], changed["digest"])
        manifest.write_text(json.dumps({**data, "module": "different"}))
        self.assertNotEqual(config.resolve_config(self.root)["digest"], changed["digest"])
        manifest.write_text('{"documents": [{}]}')
        with self.assertRaisesRegex(ValueError, "invalid manifest"):
            config.resolve_config(self.root)

    def test_repository_input_escapes_rejected_without_writing(self):
        outside = self.home / "outside"
        outside.write_text(json.dumps({"steps": [self.test]}))
        self.verify.parent.mkdir()
        for file in (self.verify, self.root / "AGENTS.md", self.root / "package.json",
                     self.root / "Makefile", self.root / "pyproject.toml"):
            file.symlink_to(outside)
            with self.subTest(file=file), self.assertRaises(ValueError):
                config.resolve_config(self.root, **({} if file.name != "AGENTS.md" else
                                                   {"local": {"steps": [self.test]}}))
            file.unlink()
        (self.root / ".github").symlink_to(self.home)
        with self.assertRaises(ValueError):
            config.resolve_config(self.root, local={"steps": [self.test]})
        self.assertEqual(json.loads(outside.read_text()), {"steps": [self.test]})

    def test_read_only_project_detection(self):
        for name, body, expected in (
            ("go.mod", "", ["go build ./...", "go vet ./...", "golangci-lint run", "go test ./..."]),
            ("Cargo.toml", "", ["cargo build --all-targets", "cargo clippy --all-targets -- -D warnings",
                                "cargo test"]),
            ("pyproject.toml", "[tool.mypy]", ["ruff check .", "mypy .", "python3 -m pytest -q"]),
            ("Makefile", "build := echo\nlint test: deps\n", ["make lint", "make test"]),
        ):
            with self.subTest(name=name):
                project = self.root / name
                project.write_text(body)
                cfg = config.resolve_config(self.root)
                self.assertEqual([step["cmd"] for step in cfg["steps"]], expected)
                self.assertEqual(list(self.root.iterdir()), [project])
                project.unlink()

    def test_node_detection_checks_selected_scripts_and_ignores_unrelated_format(self):
        pkg = self.root / "package.json"
        original = json.dumps({"scripts": {"test": "node --test", "format": "prettier --write ."}})
        pkg.write_text(original)
        for name, pm in (("", "npm"), ("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("bun.lock", "bun")):
            if name:
                (self.root / name).touch()
            with self.subTest(pm=pm):
                cfg = config.resolve_config(self.root)
                self.assertEqual(cfg["steps"], [{"name": "test", "cmd": f"{pm} run test"}])
                self.assertEqual(pkg.read_text(), original)
            if name:
                (self.root / name).unlink()
        for name in ("test", "pretest", "posttest"):
            scripts = {"test": "node --test"}
            scripts[name] = "prettier --write ."
            pkg.write_text(json.dumps({"scripts": scripts}))
            with self.subTest(name=name), self.assertRaises(ValueError):
                config.resolve_config(self.root)
        self.assertFalse(self.verify.parent.exists())

    def test_detected_unsafe_commands_rejected_without_writing(self):
        with patch.object(config, "detect", return_value=[{"name": "format", "cmd": "npm run format"}]):
            with self.assertRaises(ValueError):
                config.resolve_config(self.root)
        self.assertEqual(list(self.root.iterdir()), [])
