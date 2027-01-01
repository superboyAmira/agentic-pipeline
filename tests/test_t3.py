"""Synthetic host catalog, plan and turn fixtures. No T3 installation required."""
from contextlib import closing
from itertools import product
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from pipeline import batch, t3, usage


def settled(status="completed", **fields):
    return dict(status=status, workState="result_available", hasPendingChildRuns=False, **fields)


def capabilities():
    def provider(name, model, **options):
        descriptors = [{"id": k, "values": [v]} for k, v in options.items()]
        return dict(providerInstanceId=name, driverKind=name, canRunChildTask=True,
                    canRunCrossProviderChildTask=True, models=[dict(id=model, options=descriptors)])

    return dict(inheritedProviderInstanceId="codex", inheritedModel="gpt-6.3-astra",
                inheritedOptions=[dict(id="reasoningEffort", value="high"), dict(id="serviceTier", value="default")],
                providers=[provider("codex", "gpt-6.3-astra", reasoningEffort="high", serviceTier="default"),
                           provider("opencode", "opencode/deepseek-v4.1-flash-free", variant="high")])


def custom_catalog():
    catalog = capabilities()
    luna = dict(providerInstanceId="codex", model="gpt-6-luna",
                options=dict(reasoningEffort="medium", serviceTier="default"))
    native = dict(providerInstanceId="fixture", model="fixture/model", options=dict(thinking=True))
    catalog["providers"][0]["models"].append(dict(
        id=luna["model"], options=[dict(id=k, values=[v]) for k, v in luna["options"].items()]))
    catalog["providers"].append(dict(providerInstanceId="fixture", driverKind="fixture",
                                     canRunChildTask=True, canRunCrossProviderChildTask=True,
                                     runtimeModes=["auto"], models=[dict(id=native["model"], options=[
                                         dict(id="thinking", values=[True, False])])]))
    return catalog, luna, native


class Routing(unittest.TestCase):
    def test_native_worktree_launch_and_exact_parent_checkout(self):
        launch = t3.launch("implementer", "reserved", capabilities(), isolation="worktree")
        self.assertEqual((launch["isolation"], launch["runtimeMode"]), ("worktree", "auto"))
        for role, isolation in (("quality", "worktree"), ("fixer", "worktree"), ("implementer", "other")):
            with self.subTest(role=role), self.assertRaises(ValueError):
                t3.launch(role, "reserved", capabilities(), isolation=isolation)
        parent = dict(threadId="parent", branch="bound", worktreePath="/work")
        current = dict(branch="bound", path="/work", git_dir_id="linked", common_dir_id="main")
        self.assertEqual(t3.parent_checkout(parent, None, "parent", current)["path"], "/work")
        for bad in (dict(worktreePath=None), dict(branch="main"), dict(threadId="other"),
                    dict(worktreePath="/different")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                t3.parent_checkout(dict(parent, **bad), None, "parent", current)

    def test_native_termination_excludes_cancel_request_and_pending_work(self):
        self.assertEqual(t3.terminal_result(settled("interrupted")), "failed")
        for host in (settled("cancel_requested"), settled("running"), dict(settled(), hasPendingChildRuns=True),
                     settled("interrupted", latestTerminalStatus="completed"), settled(pendingApproval={})):
            with self.subTest(host=host), self.assertRaises(ValueError):
                t3.terminal_result(host)

    def test_neon_high_execution_id_is_specific_to_the_native_route(self):
        target = dict(providerInstanceId="antigravity", model="gemini-4-neon",
                      options={"thought_level": "high"})
        executed = "gemini-4-neon-high"
        observed = dict(target, executedModel=executed)
        self.assertEqual(t3.validate_observed(target, observed), executed)
        self.assertEqual(t3.validate_observed(target, dict(target, executedModel=target["model"])),
                         target["model"])
        self.assertIsNone(t3.validate_observed(target, target))
        for change in (dict(providerInstanceId="other"), dict(driverKind="other"),
                       dict(model="other"), dict(options={"thought_level": "medium"})):
            pin = dict(target, **change)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "executedModel"):
                t3.validate_observed(pin, dict(pin, executedModel=executed))
        for change in (dict(model=executed), dict(executedModel="gemini-4-neon-xhigh"),
                       dict(options={"thought_level": "low"})):
            with self.subTest(change=change), self.assertRaises(ValueError):
                t3.validate_observed(target, dict(observed, **change))

    def test_provider_native_execution_aliases_work_for_any_model(self):
        # Antigravity: any model + string thought_level accepts <model>-<thought_level>
        for model, level in (("gemini-4-carbon", "high"), ("gemini-helium", "medium"),
                             ("claude-opus-5-5", "high"), ("future-model-x", "low")):
            target = dict(providerInstanceId="antigravity", model=model, options={"thought_level": level})
            alias = f"{model}-{level}"
            self.assertEqual(t3.execution_aliases(target), (alias,))
            self.assertEqual(t3.validate_observed(target, dict(target, executedModel=alias)), alias)
            with self.assertRaisesRegex(ValueError, "executedModel"):
                t3.validate_observed(target, dict(target, executedModel=f"{model}-xhigh"))
        # OpenCode: gateway-prefixed models accept gateway-unprefixed executedModel
        oc = dict(providerInstanceId="opencode", model="openrouter/anthropic/claude-opus-5.6",
                  options={"variant": "high"})
        self.assertEqual(t3.execution_aliases(oc), ("anthropic/claude-opus-5.6",))
        self.assertEqual(t3.validate_observed(oc, dict(oc, executedModel="anthropic/claude-opus-5.6")),
                         "anthropic/claude-opus-5.6")
        with self.assertRaisesRegex(ValueError, "executedModel"):
            t3.validate_observed(oc, dict(oc, executedModel="anthropic/claude-sonnet-5.6"))
        # ClaudeAgent: accepts exact -YYYYMMDD dated snapshot only
        cl = dict(providerInstanceId="claudeAgent", model="claude-opus-5-6", options={"effort": "high"})
        self.assertEqual(t3.validate_observed(cl, dict(cl, executedModel="claude-opus-5-6-20261201")),
                         "claude-opus-5-6-20261201")
        with self.assertRaisesRegex(ValueError, "executedModel"):
            t3.validate_observed(cl, dict(cl, executedModel="claude-opus-5-6-beta"))

    def test_configurable_parent_validation_and_launch(self):
        ag_parent = dict(providerInstanceId="antigravity", model="gemini-4-neon",
                         options={"thought_level": "high"})
        ag_reviewer = dict(providerInstanceId="antigravity", model="gemini-4-carbon",
                           options={"thought_level": "high"})
        catalog = dict(
            inheritedProviderInstanceId="antigravity",
            inheritedModel="gemini-4-neon",
            inheritedOptions=[dict(id="thought_level", value="high")],
            providers=[dict(
                providerInstanceId="antigravity", driverKind="antigravity",
                canRunChildTask=True, canRunCrossProviderChildTask=True, runtimeModes=["auto"],
                models=[
                    dict(id="gemini-4-neon", options=[dict(id="thought_level", values=["high", "medium"])]),
                    dict(id="gemini-4-carbon", options=[dict(id="thought_level", values=["high"])]),
                ],
            )],
        )
        # Default validate_parent still enforces Astra; explicit expected validates Antigravity parent.
        with self.assertRaises(ValueError):
            t3.validate_parent(catalog)
        self.assertEqual(t3.validate_parent(catalog, expected=ag_parent), ag_parent)
        launched = t3.launch("quality", "req-1", catalog, target=ag_reviewer, parent=ag_parent)
        self.assertEqual(launched["target"], ag_reviewer)
        self.assertEqual(launched["interactionMode"], "plan")
        bad_catalog = dict(catalog, inheritedModel="gemini-4-carbon")
        with self.assertRaisesRegex(ValueError, "model"):
            t3.validate_parent(bad_catalog, expected=ag_parent)

    def test_custom_review_launch_and_luna_metadata(self):
        catalog, luna, native = custom_catalog()
        for target in (luna, native):
            result = t3.launch("quality", "id", catalog, target=target)
            self.assertEqual(result["target"], target)
            self.assertEqual(result["runtimeMode"], "auto")
            self.assertEqual(result["interactionMode"], "plan")
            observed = dict(target, executedModel=target["model"],
                            options=dict(target["options"], cyberAccessProgram="standard"))
            if target == luna:
                self.assertEqual(t3.validate_observed(target, observed), target["model"])
                observed["options"]["cyberAccessProgram"] = "other"
            with self.assertRaises(ValueError):
                t3.validate_observed(target, observed)
            with self.assertRaises(ValueError):
                t3.launch("parent", "id", catalog, target=target)

    def test_custom_catalog_requires_exact_native_provider_and_typed_options(self):
        catalog, _, target = custom_catalog()
        for value in (True, False):
            pin = dict(target, options=dict(thinking=value))
            self.assertEqual(t3.launch("docs", "id", catalog, target=pin)["target"], pin)
            for wrong in (int(value), str(value), not value, None):
                with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                    t3.validate_observed(pin, dict(pin, options=[dict(id="thinking", value=wrong)]))
        for change in (dict(model="absent"), dict(providerInstanceId="other"), dict(driverKind="fixture"),
                       dict(options={"thinking": 1}), dict(options={"thinking": "true"}), dict(options=[])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                t3.launch("docs", "id", catalog, target=dict(target, **change))
        for change in (dict(driverKind="alias"), dict(runtimeModes=["other"]), dict(canRunChildTask=1),
                       dict(canRunCrossProviderChildTask=False)):
            bad, _, _ = custom_catalog()
            bad["providers"][-1].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                t3.launch("quality", "id", bad, target=target)
        for values in ([1], [True, True], ["true"], [False], None):
            catalog["providers"][-1]["models"][0]["options"][0]["values"] = values
            with self.subTest(values=values), self.assertRaises(ValueError):
                t3.launch("docs", "id", catalog, target=target)

    def test_custom_catalog_cannot_grant_access(self):
        catalog, _, target = custom_catalog()
        for name in ("permissionMode", "runtime-mode", "interaction_mode", "sandbox", "fullAccess",
                     "approvalPolicy", "cyberAccessProgram", "apiKey", "api.key", "allowedTools",
                     "network", "readOnly", "agent", "dangerouslySkipPermissions"):
            catalog["providers"][-1]["models"][0]["options"] = [dict(id=name, values=[True])]
            with self.subTest(name=name), self.assertRaises(ValueError):
                t3.launch("quality", "id", catalog, target=dict(target, options={name: True}))

    def test_terminal_status_requires_native_evidence(self):
        for requested, native in (("completed", "completed"), ("partial", "completed"),
                                  ("failed", "failed"), ("failed", "interrupted"), ("cancelled", "cancelled")):
            receipt = settled(native, latestTerminalStatus=native)
            t3.validate_status(receipt, requested)
            for key in ("status", "workState", "hasPendingChildRuns"):
                with self.subTest(requested=requested, key=key), self.assertRaises(ValueError):
                    t3.validate_status({k: v for k, v in receipt.items() if k != key}, requested)
        for field in (dict(status="partial"), dict(hasPendingChildRuns=0), dict(hasPendingChildRuns=None)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                t3.validate_status({**settled(), **field}, "partial")

    def test_exact_stable_launch(self):
        catalog = capabilities()
        astra = dict(providerInstanceId="codex", model="gpt-6.3-astra",
                     options=dict(reasoningEffort="high", serviceTier="default"))
        flash = dict(providerInstanceId="opencode", model="opencode/deepseek-v4.1-flash-free",
                     options=dict(variant="high"))
        self.assertEqual(t3.validate_parent(catalog), astra)
        for role in ("parent", "implementer", "fixer", "docs", "independent-reviewer", "external-reviewer"):
            result = t3.launch(role, "run:1/task-2", catalog)
            self.assertEqual(result, t3.launch(role, "run:1/task-2", catalog))
            self.assertEqual(result["clientRequestId"], "run:1/task-2")
            self.assertEqual(result["target"], astra)
            self.assertEqual(result["mode"], "async")
            self.assertEqual(result["isolation"], "shared")
            self.assertNotIn("task", result)
        for role in ("support", "plan-reviewer", "quality", "reviewer"):
            self.assertEqual(t3.launch(role, "id", catalog)["target"], flash)
        self.assertEqual(catalog, capabilities())
        catalog["inheritedOptions"].pop()
        self.assertEqual(t3.validate_parent(catalog), astra)

    def test_astra_standard_host_metadata_only(self):
        catalog = capabilities()
        metadata = dict(id="cyberAccessProgram", value="standard")
        catalog["inheritedOptions"].append(metadata)
        catalog["providers"][0]["models"][0]["options"].append(
            dict(id="cyberAccessProgram", values=["standard"]))
        target = t3.launch("implementer", "one", catalog)["target"]
        self.assertEqual(target, t3.validate_parent(capabilities()))
        observed = dict(target, options=catalog["inheritedOptions"], executedModel=target["model"])
        self.assertEqual(t3.validate_observed(target, observed), target["model"])
        options = dict(target["options"], cyberAccessProgram="standard")
        t3.validate_observed(target, dict(observed, options=options))
        self.assertEqual(options["cyberAccessProgram"], "standard")
        for extra in ([dict(metadata, value="other")], [dict(id="unknown", value="standard")],
                      [metadata, metadata]):
            bad = capabilities()
            bad["inheritedOptions"].extend(extra)
            with self.assertRaises(ValueError):
                t3.validate_parent(bad)
            with self.assertRaises(ValueError):
                t3.validate_observed(target, dict(observed, options=bad["inheritedOptions"]))
        flash = t3.launch("reviewer", "two", catalog)["target"]
        with self.assertRaises(ValueError):
            t3.validate_observed(flash, dict(flash, options=dict(flash["options"], cyberAccessProgram="standard")))

    def test_executed_model_is_independent_evidence(self):
        for role in ("implementer", "reviewer"):
            target = t3.launch(role, "one", capabilities())["target"]
            self.assertIsNone(t3.validate_observed(target, target))
            self.assertIsNone(t3.validate_observed(target, dict(target, executedModel=None)))
            for executed in ("different", "", False):
                with self.assertRaisesRegex(ValueError, "executedModel"):
                    t3.validate_observed(target, dict(target, executedModel=executed))
            with self.assertRaises(ValueError):
                t3.validate_observed(target, dict(target, model="other", executedModel=target["model"]))

    def test_explicit_access_and_read_only_contract(self):
        groups = {
            "review": ("independent-reviewer", "external-reviewer", "external-review", "independent-review",
                       "reviewer", "review", "plan-reviewer", "plan-review", "testing", "implementation",
                       "quality", "documentation", "simplification", "smells"),
            "research": ("support", "cheap", "bootstrap", "research"),
            "implementation": ("writer", "executor", "implementer", "fixer", "docs", "parent", "planner"),
        }
        catalog = capabilities()
        pins = [t3.launch(role, "id", catalog)["target"] for role in ("writer", "reviewer")]
        for native, roles in groups.items():
            interaction = "default" if native == "implementation" else "plan"
            for role, target in product(roles, [None, *pins]):
                with self.subTest(role=role, target=target):
                    if role == "parent" and target is not None:
                        with self.assertRaises(ValueError):
                            t3.launch(role, "id", catalog, target=target)
                        continue
                    result = t3.launch(role, "id", catalog, target=target)
                    self.assertEqual(result, t3.launch(role, "id", catalog, target=target, auto=True))
                    self.assertEqual(result["runtimeMode"], "auto")
                    self.assertEqual(result["role"], native)
                    self.assertEqual(result["interactionMode"], interaction)
                    if target is not None:
                        self.assertEqual(result["target"], target)
                    for flags in (dict(auto=False), dict(full_access=True), dict(auto=True, full_access=True)):
                        with self.assertRaisesRegex(ValueError, "access"):
                            t3.launch(role, "id", catalog, target=target, **flags)

    def test_invalid_flags_and_identifiers(self):
        for kwargs in (dict(full_access="false"), dict(full_access=0), dict(auto=1), dict(auto=None)):
            with self.assertRaisesRegex(ValueError, "access"):
                t3.launch("writer", "id", capabilities(), **kwargs)
        for role, request in (("unknown", "id"), ("writer", ""), ("writer", "id\n")):
            with self.assertRaises(ValueError):
                t3.launch(role, request, capabilities())

    def test_auto_must_be_available_when_advertised(self):
        catalog = capabilities()
        expected = t3.launch("reviewer", "id", catalog)
        for provider in catalog["providers"]:
            provider["runtimeModes"] = ["other", "auto"]
        self.assertEqual(t3.launch("reviewer", "id", catalog), expected)
        for provider in catalog["providers"]:
            for modes in (None, [], ["other"], "auto", {"auto": True}, ["auto", None], ["auto", "auto"]):
                with self.subTest(provider=provider["driverKind"], modes=modes):
                    provider["runtimeModes"] = modes
                    with self.assertRaisesRegex(ValueError, "auto runtime"):
                        t3.launch("reviewer", "id", catalog, target=expected["target"])
            provider["runtimeModes"] = ["auto"]

    def test_mismatch_or_ambiguous_catalog(self):
        for mutate in (
            lambda c: c.update(inheritedModel="wrong"),
            lambda c: c.update(inheritedProviderInstanceId="other"),
            lambda c: c["inheritedOptions"][0].update(value="medium"),
            lambda c: c["inheritedOptions"][1].update(value="fast"),
            lambda c: c["inheritedOptions"].append(c["inheritedOptions"][0]),
            lambda c: c["providers"].pop(),
            lambda c: c["providers"].append(c["providers"][1]),
            lambda c: c["providers"][1].update(driverKind="other"),
            lambda c: c["providers"][1].update(canRunCrossProviderChildTask=False),
            lambda c: c["providers"][1].update(canRunChildTask=False),
            lambda c: c["providers"][1]["models"][0].update(id="other"),
            lambda c: c["providers"][1]["models"].append(c["providers"][1]["models"][0]),
            lambda c: c["providers"][1]["models"][0]["options"][0].update(id="effort"),
            lambda c: c["providers"][1]["models"][0]["options"][0].update(values=["low"]),
            lambda c: c["providers"][0]["models"][0]["options"].pop(),
        ):
            catalog = capabilities()
            mutate(catalog)
            with self.assertRaises(ValueError):
                t3.launch("reviewer", "id", catalog)

    def test_observation_and_input_rejection(self):
        expected = t3.launch("reviewer", "id", capabilities())["target"]
        t3.validate_observed(expected, dict(expected, options=[dict(id="variant", value="high")]))
        for changed in ({"driverKind": "other"}, {"providerInstanceId": "other"}, {"model": "wrong"},
                        {"options": {"variant": "low"}}, {"options": None}):
            with self.assertRaises(ValueError):
                t3.validate_observed(expected, dict(expected, **changed))
        snapshot = {"tree": "a", "rules": "b", "plan": "c", "patch": "d"}
        t3.validate_inputs(snapshot, snapshot.copy())
        for key in snapshot:
            with self.assertRaises(ValueError):
                t3.validate_inputs(snapshot, dict(snapshot, **{key: "changed"}))
        with self.assertRaises(ValueError):
            t3.validate_inputs({}, {})
        with self.assertRaises(ValueError):
            t3.validate_inputs({"tree": None}, {"tree": None})


class Workspace(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()


def task(number, path, deps="none", done=False):
    return (f"### Task {number}: example\n**Files:**\n- Modify: `{path}`\nDepends on: {deps}\n"
            f"- [{'x' if done else ' '}] implement\n")


class Selection(Workspace):
    def numbers(self, text):
        return [r["number"] for r in batch.select(self.root, text)]

    def test_fenced_examples_are_not_plan_metadata(self):
        for marker in ("````", "~~~"):
            example = (f"  {marker}markdown\n- [ ] example\n```\n" + task(2, "../outside", "99")
                       + f"  {marker + marker[0]}\n")
            plan = task(1, "a", done=True) + example + task(2, "b", "1")
            with self.subTest(marker=marker):
                self.assertEqual([s.checks for s in batch.sections(plan)], [["x"], [" "]])
                self.assertEqual(self.numbers(plan), [2])
        with self.assertRaises(ValueError):
            batch.sections("```md\n" + task(1, "example") + "```\n")

    def test_prefix_dependencies_and_resume(self):
        plan = "".join(task(n, f"{n}.py") for n in range(1, 6))
        self.assertEqual(self.numbers(plan), [1, 2, 3])
        self.assertEqual(self.numbers(plan.replace("[ ]", "[x]", 3)), [4, 5])
        self.assertEqual(self.numbers(plan.replace("[ ]", "[x]")), [])
        self.assertEqual(self.numbers(task(1, "a") + task(2, "b", "1")), [1])
        self.assertEqual(self.numbers(task(1, "a", done=True) + task(2, "b", "1") + task(3, "c")), [2, 3])
        for plan in ("", task(1, "a", "2"), task(1, "a") + task(1, "b")):
            with self.assertRaises(ValueError):
                self.numbers(plan)

    def test_planned_validates_each_unfinished_scope_once_per_call(self):
        first = task(1, "z").replace("Depends on:", "- Read: `src`\n- Resources: `db:Cache`\n"
                                     "Parallel group: api\nDepends on:")
        plan = first + task(2, "done", done=True) + task(3, "a", "1")
        with patch.object(batch, "_file_block", wraps=batch._file_block) as parse:
            result = batch.planned(self.root, plan, set())
            self.assertEqual(parse.call_count, 2)
        self.assertEqual(result, [
            dict(number=1, files=["z"], reads=["src"], resources=["db:cache"], group="api",
                 ready=True, parallel=True, boundary_before=False),
            dict(number=3, files=["a"], reads=[], resources=[], group=None,
                 ready=False, parallel=False, boundary_before=True),
        ])
        self.assertEqual([(s.number, files) for s, files in batch.unfinished(self.root, batch.sections(plan))],
                         [(1, ["z"]), (3, ["a"])])
        (self.root / "a").mkdir()
        with self.assertRaisesRegex(ValueError, "Task 3 needs a valid Files block"):
            batch.planned(self.root, plan, set())

    def test_conflicts_aliases_and_unclear_scopes(self):
        (self.root / "dir").mkdir()
        (self.root / "alias").symlink_to("dir")
        (self.root / "linked").touch()
        os.link(self.root / "linked", self.root / "hard")
        for path in ("dir/a", "DIR/A", "alias/a", "dir/a/b", "../x", "dir/../x", "/x", "hard", "*", ".git/config"):
            with self.subTest(path=path):
                self.assertEqual(self.numbers(task(1, "dir/a") + task(2, path) + task(3, "b")), [1])
        self.assertEqual(self.numbers(task(1, "a") + task(2, "b").replace("implement", "needs task 1")), [1])
        self.assertEqual(self.numbers(task(1, "a").replace("Depends on: none", "") + task(2, "b")), [1])

    def test_serial_barriers_preserve_only_the_leading_file_block(self):
        missing = task(1, "a").replace("**Files:**\n- Modify: `a`\n", "")
        self.assertEqual(batch.select(self.root, missing + task(2, "b")),
                         [dict(number=1, files=[], group=None)])
        with self.assertRaisesRegex(ValueError, "Task 1 needs a valid Files block"):
            batch.planned(self.root, missing, set())
        first = task(1, "a").replace("- Modify: `a`", "- Create / Modify: `a`, `b`\n- Test: `test`")
        for barrier in ("Constraints: serial", "Parallel group: none", "Unknown header"):
            plan = first.replace("Depends on:", barrier + "\nDepends on:") + task(2, "c")
            with self.subTest(barrier=barrier):
                self.assertEqual(batch.select(self.root, plan),
                                 [dict(number=1, files=["a", "b", "test"], group=None)])
        plan = first.replace("implement", "needs task 2\n- Modify: `outside`")
        self.assertEqual(batch.select(self.root, plan)[0]["files"], ["a", "b", "test"])

    def test_plain_path_is_never_a_markdown_list(self):
        self.assertFalse(batch.valid_path(self.root, "a`, `b"))
        self.assertEqual(batch.select(self.root, task(1, "a`, `b"))[0]["files"], ["a", "b"])


class Usage(Workspace):
    def test_completed_turn_can_fill_gaps_but_cannot_replace_individual_counts(self):
        row = dict(thread="child", turn="one", started=1, ended=2, model=None,
                   inputTokens=90, outputTokens=2, cachedInputTokens=5)
        unfinished = dict(row, ended=None, incomplete=True, inputTokens=None, outputTokens=None,
                          cachedInputTokens=None)
        initial = usage._merge([unfinished], "target", {})
        for missing, changed in (("outputTokens", "inputTokens"), ("inputTokens", "outputTokens"),
                                 ("outputTokens", "cachedInputTokens")):
            with self.subTest(missing=missing, changed=changed):
                partial = usage._merge([{**row, missing: None}], "target", initial)
                self.assertEqual(partial[changed], row[changed])
                complete = usage._merge([row], "target", partial)
                self.assertEqual(complete[missing], row[missing])
                conflict = usage._merge([{**row, changed: 0}], "target", partial)
                self.assertTrue(conflict["conflict"])
                self.assertIsNone(conflict[changed])
                self.assertEqual(conflict["projection_v1"]["confirmed"], partial["projection_v1"]["confirmed"])

    def setUp(self):
        super().setUp()
        self.db = self.root / "state.sqlite"

    def add(self, turn, start, end, *, thread="t", status="complete", **counts):
        payload = dict(model="fixture", tokenUsage=dict(inputTokens=99000),
                       turnTokenUsage=dict(usageScope="main_agent", usageStatus=status, **counts))

        def stamp(t):
            return f"1970-01-01T00:00:{t:02d}Z" if t is not None else None

        with closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS orchestration_v2_projection_provider_turns "
                       "(provider_turn_id, thread_id, started_at, completed_at, payload_json)")
            db.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES (?,?,?,?,?)",
                       (turn, thread, stamp(start), stamp(end), json.dumps(payload)))
            db.commit()

    def test_incomplete_offline_and_zero(self):
        job = dict(childThreadId="t")
        self.assertIsNone(usage.child(job, database=self.db)["inputTokens"])
        self.assertFalse(self.db.exists())
        self.add("a", 1, 2, inputTokens=0, outputTokens=3)
        result = usage.child(dict(job, outputTokens=0), database=self.db)
        self.assertEqual(result["inputTokens"], 0)
        self.assertEqual(result["outputTokens"], 0)
        self.assertIsNone(result["cachedInputTokens"])
        self.add("b", 3, 4, status="partial", inputTokens=9, outputTokens=4)
        self.add("c", 5, None, inputTokens=13, outputTokens=3)
        self.add("d", 6, 7, inputTokens=True, outputTokens=8)
        totals = usage.summarize(usage.turns(self.db, "t"))
        self.assertEqual(totals["covered"], 1)
        self.assertEqual(totals["coverage"], "incomplete")
        self.assertIsNone(totals["inputTokens"])
        self.assertIsNone(totals["outputTokens"])
        self.db.write_bytes(b"invalid")
        self.assertEqual(usage.summarize(usage.turns(self.db, "t"))["coverage"], "unknown")

    def test_duplicate_and_conflicting_measurements(self):
        for _ in range(2):
            self.add("a", 1, 2, inputTokens=8, outputTokens=2, cachedInputTokens=5)
        self.add("b", 3, 4, inputTokens=6, outputTokens=1, cachedInputTokens=0)
        before = self.db.read_bytes()
        result = usage.child({"childThreadId": "t"}, database=self.db)
        self.assertEqual(result["inputTokens"], 14)
        self.assertEqual(result["outputTokens"], 3)
        self.assertEqual(result["cachedInputTokens"], 5)
        self.assertEqual(before, self.db.read_bytes())
        self.add("a", 1, 2, inputTokens=300, outputTokens=2, cachedInputTokens=1)
        self.assertIsNone(usage.child({"childThreadId": "t"}, database=self.db)["inputTokens"])

    def test_delegated_id_and_thread_isolation(self):
        self.add("one", 1, 2, thread="thread:delegated-task:42", inputTokens=8, outputTokens=2)
        self.add("one", 3, 4, thread="other", inputTokens=9, outputTokens=1)
        result = usage.child({"taskId": "node:delegated-task:42"}, database=self.db)
        self.assertEqual(result["inputTokens"], 8)
        rows = usage.turns(self.db, "thread:delegated-task:42") + usage.turns(self.db, "other")
        self.assertEqual(usage.summarize(rows)["inputTokens"], 17)

    def test_parent_deduplication_and_boundaries(self):
        mark = dict(type="mark", thread="t", run_id="r", ts=1, step="4", attempt=1)
        events = [mark, dict(mark, ts=5, attempt=2), dict(type="finished", ts=10)]
        for start in (2, 4, 7, 11):
            self.add(str(start), start, start + 2, inputTokens=5, outputTokens=1)
        rows = usage.parent_turns(events, database=self.db)
        self.assertEqual([r["attempt"] for r in rows], [1, None, 2])
        events.append(dict(type="t3_usage", turns=rows))
        self.assertEqual(usage.parent_turns(events, database=self.db), rows)
        self.assertEqual(usage.parent_turns(events, database=self.root / "offline"), rows)

    def test_cache_is_a_subset_and_invalid_counts_do_not_supply_coverage(self):
        self.add("impossible", 1, 2, inputTokens=2, cachedInputTokens=3, outputTokens=0)
        result = usage.summarize(usage.turns(self.db, "t"))
        self.assertIsNone(result["cachedInputTokens"])
        self.assertIsNone(result["inputTokens"])
        self.assertEqual(result["covered"], 0)

    def test_local_projection_does_not_follow_links_or_user_home_override(self):
        from unittest.mock import Mock, patch
        registry = Mock()
        registry.projection_enabled.return_value = False
        with patch("pwd.getpwuid") as account:
            account.return_value.pw_dir = str(self.root)
            self.assertIsNone(t3.projection(registry))
            account.assert_not_called()
            registry.projection_enabled.return_value = True
            path = self.root / ".t3/userdata/statev2.sqlite"
            path.parent.mkdir(parents=True)
            self.db.write_bytes(b"untrusted")
            path.symlink_to(self.db)
            self.assertIsNone(t3.projection(registry))
            path.unlink()
            path.write_bytes(b"synthetic")
            with patch.dict(os.environ, HOME=str(self.root / "foreign")):
                self.assertEqual(t3.projection(registry), path)
