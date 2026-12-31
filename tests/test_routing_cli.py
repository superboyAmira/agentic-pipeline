"""Tests for global routing CLI, T3 provider recommendations and custom endpoints."""
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

ROUTER_DIR = Path(__file__).resolve().parents[1] / "model-router-cli"
if str(ROUTER_DIR) not in sys.path:
    sys.path.insert(0, str(ROUTER_DIR))

import model_catalog as kb
import route_advisor as advisor
import route_config as store
import routing_cli
from pipeline import cli, guidance, routing
from tests.test_dispatch import PipelineFixture


def sample_catalog(*, with_claude=False, with_openrouter=True, with_tee=True, custom_models=()):
    providers = [
        dict(
            providerInstanceId="codex", driverKind="codex", displayName="Codex",
            canRunChildTask=True, canRunCrossProviderChildTask=True,
            models=[
                dict(id="gpt-6.3-astra", options=[
                    dict(id="reasoningEffort", values=["low", "medium", "high", "xhigh", "max"]),
                    dict(id="serviceTier", values=["default", "priority"]),
                ]),
                dict(id="gpt-6.2-sol", options=[
                    dict(id="reasoningEffort", values=["low", "medium", "high", "xhigh", "max"]),
                    dict(id="serviceTier", values=["default", "priority"]),
                ]),
                dict(id="gpt-6-luna", options=[
                    dict(id="reasoningEffort", values=["low", "medium", "high"]),
                    dict(id="serviceTier", values=["default", "priority"]),
                ]),
            ],
        ),
        dict(
            providerInstanceId="antigravity", driverKind="antigravity", displayName="Antigravity",
            canRunChildTask=True, canRunCrossProviderChildTask=True,
            runtimeModes=["approval-required", "auto", "full-access"],
            models=[
                dict(id="gemini-4-neon", options=[dict(id="thought_level", values=["low", "medium", "high", "xhigh"])]),
                dict(id="gemini-helium", options=[dict(id="thought_level", values=["low", "medium", "high", "xhigh"])]),
                dict(id="gemini-4-argon", options=[dict(id="thought_level", values=["high"])]),
                dict(id="gemini-pro-orchestrator-neon"),
                dict(id="claude-sonnet-5-5", options=[dict(id="thought_level", values=["low", "medium", "high"])]),
            ],
        ),
        dict(
            providerInstanceId="claudeAgent", driverKind="claudeAgent", displayName="Claude",
            canRunChildTask=with_claude, canRunCrossProviderChildTask=with_claude,
            constraints=[] if with_claude else ["Provider instance is disabled."],
            models=[
                dict(id="claude-opus-5-6", options=[dict(id="effort", values=["low", "medium", "high", "xhigh", "max"])]),
                dict(id="claude-sonnet-5-6", options=[dict(id="effort", values=["low", "medium", "high", "xhigh", "max"])]),
            ],
        ),
    ]
    opencode_models = []
    if with_openrouter:
        opencode_models.extend([
            dict(id="openrouter/anthropic/claude-opus-5.6",
                 options=[dict(id="variant", values=["t3:default", "low", "medium", "high", "xhigh", "max"])]),
            dict(id="openrouter/anthropic/claude-sonnet-5.6",
                 options=[dict(id="variant", values=["t3:default", "low", "medium", "high", "xhigh", "max"])]),
            dict(id="openrouter/openai/gpt-6.3-astra",
                 options=[dict(id="variant", values=["t3:default", "low", "medium", "high", "xhigh", "max"])]),
            dict(id="openrouter/meta/muse-ember-1.1",
                 options=[dict(id="variant", values=["t3:default", "minimal", "low", "medium", "high", "xhigh"])]),
            dict(id="openrouter/meta/muse-ember",
                 options=[dict(id="variant", values=["t3:default", "low", "medium", "high"])]),
            dict(id="opencode/muse-ember-1.1-free",
                 options=[dict(id="variant", values=["t3:default", "low", "medium", "high"])]),
            dict(id="openrouter/deepseek/deepseek-v4.1-flash-1214",
                 options=[dict(id="variant", values=["t3:default", "none", "low", "high", "max"])]),
            dict(id="openrouter/moonshotai/kimi-k3.2-flash",
                 options=[dict(id="variant", values=["t3:default", "low", "high", "max"])]),
            dict(id="openrouter/~anthropic/claude-opus-latest",
                 options=[dict(id="variant", values=["t3:default", "high"])]),
            dict(id="openrouter/openrouter/auto"),
        ])
    if with_tee:
        opencode_models.append(
            dict(id="openrouter/deepseek/deepseek-v4.1-flash-1214:tee",
                 options=[dict(id="variant", values=["t3:default", "none", "low", "high", "max"])]))
    for model_id in custom_models:
        opencode_models.append(dict(id=model_id, options=[dict(id="variant", values=["low", "medium", "high"])]))
    providers.append(dict(
        providerInstanceId="opencode", driverKind="opencode", displayName="OpenCode",
        canRunChildTask=True, canRunCrossProviderChildTask=True,
        runtimeModes=["approval-required", "auto", "full-access"],
        models=opencode_models,
    ))
    providers.append(dict(
        providerInstanceId="acpRegistry_qwen_code", driverKind="acpRegistry", displayName="Qwen Code",
        canRunChildTask=True, canRunCrossProviderChildTask=True, models=[dict(id="default")],
    ))
    return dict(inheritedProviderInstanceId="codex", inheritedModel="gpt-6.3-astra", providers=providers)


class ModelCatalogTests(unittest.TestCase):
    def test_lookup_normalization_router_and_privacy(self):
        self.assertEqual(kb.lookup("openrouter/anthropic/claude-opus-5.6"), "claude-opus-5.6")
        self.assertEqual(kb.lookup("claude-opus-5-6"), "claude-opus-5.6")
        self.assertEqual(kb.lookup("openrouter/deepseek/deepseek-v4.1-flash-1214:tee"), "deepseek-v4.1-flash-1214")
        self.assertEqual(kb.lookup("opencode/muse-ember-1.1-free"), "muse-ember-1.1")
        self.assertIsNone(kb.lookup("openrouter/meta/muse-ember"))
        for alias in ("openrouter/openrouter/auto", "openrouter/~anthropic/claude-opus-latest",
                      "gemini-pro-orchestrator-neon", "default"):
            self.assertTrue(kb.router(alias))
            self.assertIsNone(kb.lookup(alias))
        self.assertEqual(kb.privacy("codex", "gpt-6.3-astra"), "direct")
        self.assertEqual(kb.privacy("opencode", "openrouter/anthropic/claude-opus-5.6"), "routed")
        self.assertEqual(kb.privacy("opencode", "openrouter/deepseek/deepseek-v4.1-flash-1214:tee"), "tee")
        self.assertEqual(kb.privacy("opencode", "opencode/muse-ember-1.1-free"), "free")


class RouteAdvisorTests(unittest.TestCase):
    def test_merge_unwraps_and_deduplicates_models(self):
        base = dict(structuredContent=dict(inheritedModel="gpt-6.3-astra", providers=[
            dict(providerInstanceId="opencode", driverKind="opencode", canRunChildTask=True,
                 canRunCrossProviderChildTask=True, models=[dict(id="a", options=[])]),
        ]))
        extra = dict(providers=[
            dict(providerInstanceId="opencode", driverKind="opencode", canRunChildTask=True,
                 canRunCrossProviderChildTask=True, models=[dict(id="a", options=[]), dict(id="b", options=[])]),
        ])
        merged = advisor.merge([base, extra])
        self.assertEqual([m["id"] for m in merged["providers"][0]["models"]], ["a", "b"])

    def test_recommendations_respect_disqualifiers_independence_and_goals(self):
        inv = advisor.inventory(sample_catalog())
        usable = {p["id"]: p["usable"] for p in inv["providers"]}
        self.assertTrue(usable["codex"] and usable["antigravity"] and usable["opencode"])
        self.assertFalse(usable["claudeAgent"] or usable["acpRegistry_qwen_code"])

        for goal in ("quality", "balanced", "budget"):
            rec = advisor.recommend(inv, goal=goal)
            _, resolved = routing.resolve_profile(rec["profile"])
            # Disqualified models never appear anywhere.
            chosen_models = {spec[k]["model"] for spec in resolved.values() for k in ("primary", "fallback") if k in spec}
            self.assertNotIn("gemini-4-argon", chosen_models)
            self.assertNotIn("openrouter/moonshotai/kimi-k3.2-flash", chosen_models)
            self.assertNotIn("claude-sonnet-5-5", {resolved["implementer"]["primary"]["model"],
                                                    resolved["fixer"]["primary"]["model"]})
            # Astra never runs zero-tool internal reviews.
            for role in ("plan-review", "testing", "implementation", "quality",
                         "documentation", "simplification", "smells"):
                self.assertNotEqual(kb.lookup(resolved[role]["primary"]["model"]), "gpt-6.3-astra")
            # Reviewer fallbacks never reuse an author model even across providers.
            author_keys = {kb.lookup(resolved[r][k]["model"]) for r in routing.WRITERS
                           for k in ("primary", "fallback") if k in resolved[r]} | {"gpt-6.3-astra"}
            for role in routing.REVIEWS:
                if "fallback" in resolved[role]:
                    self.assertNotIn(kb.lookup(resolved[role]["fallback"]["model"]), author_keys)
            # Every chosen target binds cleanly against T3 capabilities.
            diag = routing.diagnostics(sample_catalog(), rec["profile"])
            used = {v for spec in rec["profile"]["roles"].values() for v in spec.values()}
            self.assertTrue(all(diag["providers"][name]["available"] for name in used))

        quality = advisor.recommend(inv, goal="quality")
        balanced = advisor.recommend(inv, goal="balanced")
        budget = advisor.recommend(inv, goal="budget")
        self.assertEqual(quality["roles"]["implementer"]["primary"], "opencode:openrouter/anthropic/claude-opus-5.6@high")
        self.assertEqual(quality["roles"]["external-review"]["primary"], "codex:gpt-6.3-astra@high")
        self.assertEqual(balanced["roles"]["implementer"]["primary"], "codex:gpt-6.3-astra@high")
        self.assertEqual(balanced["roles"]["external-review"]["primary"],
                         "opencode:openrouter/anthropic/claude-opus-5.6@high")
        self.assertEqual(balanced["roles"]["plan-review"]["primary"], "antigravity:gemini-4-neon@high")
        self.assertEqual(balanced["roles"]["bootstrap"]["primary"], "opencode:openrouter/meta/muse-ember-1.1@medium")
        self.assertEqual(balanced["roles"]["research"]["primary"], "antigravity:gemini-helium@high")
        self.assertEqual(quality["roles"]["research"]["primary"], "opencode:openrouter/anthropic/claude-opus-5.6@high")
        self.assertEqual(budget["roles"]["implementer"]["primary"], "codex:gpt-6.2-sol@high")

    def test_private_mode_excludes_free_and_routed_openrouter_but_allows_tee(self):
        inv = advisor.inventory(sample_catalog(with_claude=False, with_openrouter=True, with_tee=True))
        rec = advisor.recommend(inv, goal="balanced", private=True)
        _, resolved = routing.resolve_profile(rec["profile"])
        for spec in resolved.values():
            for key in ("primary", "fallback"):
                if key in spec:
                    route = kb.privacy(spec[key]["providerInstanceId"], spec[key]["model"])
                    self.assertIn(route, ("direct", "tee"))
        self.assertEqual(rec["roles"]["bootstrap"]["fallback"],
                         "opencode:openrouter/deepseek/deepseek-v4.1-flash-1214:tee@high")

    def test_offline_settings_fallback_and_custom_endpoint_hints(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            settings_path = Path(tmp) / "settings.json"
            settings_path.write_text(json.dumps(dict(
                favorites=[
                    dict(provider="codex", model="gpt-6.3-astra"),
                    dict(provider="antigravity", model="gemini-4-neon"),
                    dict(provider="antigravity", model="gemini-helium"),
                ],
                providerInstances=dict(
                    codex=dict(driver="codex", enabled=True),
                    antigravity=dict(driver="antigravity", enabled=True),
                    opencode=dict(driver="opencode", enabled=True, config=dict(customModels=["corp/coder-pro"])),
                    claudeAgent=dict(driver="claudeAgent", enabled=False),
                ),
            )))
            catalog = advisor.from_settings(settings_path)
            endpoints = {"corp": dict(models={"coder-pro": dict(tier="frontier", family="corp")})}
            inv = advisor.inventory(catalog, endpoints)
            self.assertFalse(inv["verified"])
            self.assertTrue(any("offline estimate" in w for w in inv["warnings"]))
            rec = advisor.recommend(inv, goal="balanced")
            routing.resolve_profile(rec["profile"])
            # Endpoint model appears as a candidate in inventory.
            self.assertTrue(any(c["model"] == "corp/coder-pro" for c in inv["candidates"]))


class RoutingCliAndConfigTests(PipelineFixture):
    def setUp(self):
        super().setUp()
        self.routing_cfg = self.home / "routing.json"
        self.opencode_cfg = self.home / "opencode.json"

    def run_router(self, *argv, stdin=None, as_json=True):
        out, err = StringIO(), StringIO()
        args = (["--json", *argv] if as_json else list(argv))
        with patch("sys.stdout", out), patch("sys.stderr", err), patch("sys.stdin", StringIO(stdin or "")):
            code = routing_cli.main(args)
        if not as_json:
            return code, out.getvalue(), err.getvalue()
        return code, json.loads(out.getvalue()) if out.getvalue().strip() else None, (
            json.loads(err.getvalue()) if err.getvalue().strip() else None)

    def run_cli(self, *argv, stdin=None):
        out, err = StringIO(), StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err), patch("sys.stdin", StringIO(stdin or "")):
            code = cli.main(list(argv))
        return code, json.loads(out.getvalue()) if out.getvalue().strip() else None, (
            json.loads(err.getvalue()) if err.getvalue().strip() else None)

    def test_scan_recommend_apply_show_export_set_reset_lifecycle(self):
        caps = json.dumps(sample_catalog())
        code, scan, err = self.run_router("--config", str(self.routing_cfg),
                                          "scan", "--capabilities", "-", stdin=caps)
        self.assertEqual((code, err), (0, None))
        self.assertEqual(scan["globalRouting"], "built-in defaults")
        self.assertTrue(scan["parent"]["available"])

        code, rec, err = self.run_router("--config", str(self.routing_cfg),
                                         "recommend", "--capabilities", "-", "--apply", stdin=caps)
        self.assertEqual((code, err), (0, None))
        self.assertEqual(rec["applied"]["profile"], "personal")
        self.assertEqual(self.routing_cfg.stat().st_mode & 0o777, 0o600)

        code, shown, _ = self.run_router("--config", str(self.routing_cfg),
                                         "show", "--capabilities", "-", stdin=caps)
        self.assertEqual(code, 0)
        self.assertTrue(shown["custom"])
        self.assertTrue(all(v["available"] for v in shown["availability"].values()))

        code, exported, _ = self.run_router("--config", str(self.routing_cfg), "export")
        self.assertEqual(code, 0)
        routing.resolve_profile(exported)

        code, edited, _ = self.run_router("--config", str(self.routing_cfg),
                                          "set", "readers", "codex:gpt-6-luna@medium", "--capabilities", "-", stdin=caps)
        self.assertEqual(code, 0)
        self.assertEqual(edited["roles"]["bootstrap"], edited["roles"]["research"])

        # Re-apply from exported file into a separate profile.
        export_path = self.home / "exported.json"
        export_path.write_text(json.dumps(exported))
        code, applied, _ = self.run_router("--profile", "work", "--config", str(self.routing_cfg),
                                           "apply", str(export_path))
        self.assertEqual(code, 0)
        self.assertTrue(applied["routeSource"].startswith("global:work:"))

        code, reset, _ = self.run_router("--config", str(self.routing_cfg), "reset")
        self.assertEqual((code, reset["removed"]), (0, True))
        code, _, err = self.run_router("--config", str(self.routing_cfg), "export")
        self.assertEqual(code, 2)
        self.assertIn("no global routing", err["error"])

    def test_new_freezes_global_routing_and_respects_overrides_and_benchmarks(self):
        caps = json.dumps(sample_catalog())
        code, rec, _ = self.run_router("--config", str(self.routing_cfg),
                                       "recommend", "--capabilities", "-", "--apply", stdin=caps)
        self.assertEqual(code, 0)
        expected_source = rec["applied"]["routeSource"]

        with patch.object(routing, "GLOBAL_CONFIG", self.routing_cfg), patch("pipeline.cli.default_home", return_value=self.product):
            code, created, err = self.run_cli("new", str(self.root), "--goal", "Use global routing", "--owner", "o1")
            self.assertEqual((code, err), (0, None))
            code, req, _ = self.run_cli("requirements", created["task_id"])
            self.assertEqual(code, 0)
            self.assertEqual(req["routing_v1"]["approval"]["source"], expected_source)
            self.assertEqual(req["routing_v1"]["roles"]["plan-review"]["primary"]["model"], "gemini-4-neon")

            # Editing or resetting global config later never mutates the existing task.
            code, _, _ = self.run_router("--config", str(self.routing_cfg), "reset")
            self.assertEqual(code, 0)
            code, req_after, _ = self.run_cli("requirements", created["task_id"])
            self.assertEqual(req_after["routing_v1"], req["routing_v1"])

            # Re-enable global routing and verify --default-routes and --benchmark ignore it.
            self.run_router("--config", str(self.routing_cfg),
                            "recommend", "--capabilities", "-", "--apply", stdin=caps)
            code, created_def, _ = self.run_cli("new", str(self.root), "--goal", "Use defaults",
                                                "--owner", "o2", "--default-routes")
            self.assertEqual(code, 0)
            code, req_def, _ = self.run_cli("requirements", created_def["task_id"])
            self.assertIsNone(req_def["routing_v1"]["approval"])
            self.assertEqual(req_def["routing_v1"]["roles"]["plan-review"]["primary"]["model"],
                             "opencode/deepseek-v4.1-flash-free")

            code, created_bench, _ = self.run_cli("new", str(self.root), "--goal", "Benchmark",
                                                  "--owner", "o3", "--benchmark")
            self.assertEqual(code, 0)
            code, req_bench, _ = self.run_cli("requirements", created_bench["task_id"])
            self.assertTrue(req_bench["routing_v1"]["fixed"])
            self.assertIsNone(req_bench["routing_v1"]["approval"])

    def test_custom_endpoint_add_check_recommend_and_remove(self):
        seen_headers = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen_headers["auth"] = self.headers.get("Authorization")
                seen_headers["x-api-key"] = self.headers.get("x-api-key")
                body = json.dumps(dict(data=[dict(id="coder-max"), dict(id="other-model")])).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"

        # Reject non-loopback http, embedded secrets, raw key in --key-env, and reserved names.
        for bad_args in (
            ["add", "gw", "--base-url", "http://example.com/v1", "--model", "m"],
            ["add", "gw", "--base-url", "https://user:pass@example.com/v1", "--model", "m"],
            ["add", "gw", "--base-url", base_url, "--model", "m", "--key-env", "sk-secret123"],
            ["add", "openrouter", "--base-url", base_url, "--model", "m"],
        ):
            code, _, _ = self.run_router("--config", str(self.routing_cfg), "endpoint", *bad_args,
                                         "--opencode-config", str(self.opencode_cfg))
            self.assertEqual(code, 2)

        # Dry run writes neither file.
        code, dry, _ = self.run_router(
            "--config", str(self.routing_cfg), "endpoint", "add", "wb-gw",
            "--base-url", base_url, "--model", "coder-max", "--key-env", "WB_TEST_KEY",
            "--like", "claude-sonnet-5-6", "--opencode-config", str(self.opencode_cfg), "--dry-run")
        self.assertEqual(code, 0)
        self.assertTrue(dry["dryRun"])
        self.assertFalse(self.opencode_cfg.exists() or self.routing_cfg.exists())

        # Real add writes OpenCode config with {env:WB_TEST_KEY} and never the secret value.
        with patch.dict(os.environ, {"WB_TEST_KEY": "super-secret-value"}):
            code, added, err = self.run_router(
                "--config", str(self.routing_cfg), "endpoint", "add", "wb-gw",
                "--base-url", base_url, "--model", "coder-max", "--model", "missing-m",
                "--key-env", "WB_TEST_KEY", "--like", "claude-sonnet-5-6",
                "--opencode-config", str(self.opencode_cfg))
            self.assertEqual((code, err), (0, None))
            self.assertTrue(added["keyPresent"])
            oc_text = self.opencode_cfg.read_text()
            self.assertIn("{env:WB_TEST_KEY}", oc_text)
            self.assertNotIn("super-secret-value", oc_text)
            self.assertNotIn("super-secret-value", self.routing_cfg.read_text())

            # Endpoint check verifies live connectivity and flags missing models.
            code, checked, err = self.run_router("--config", str(self.routing_cfg),
                                                 "endpoint", "check", "wb-gw")
            self.assertEqual((code, err), (0, None))
            self.assertEqual(seen_headers["auth"], "Bearer super-secret-value")
            self.assertEqual(checked["missing"], ["missing-m"])

        # Recommender recognizes the endpoint model once OpenCode exposes it in T3.
        caps = json.dumps(sample_catalog(with_openrouter=False, with_tee=False, custom_models=["wb-gw/coder-max"]))
        code, rec, _ = self.run_router("--config", str(self.routing_cfg),
                                       "recommend", "--capabilities", "-", "--private", "--apply", stdin=caps)
        self.assertEqual(code, 0)
        self.assertIn("opencode:wb-gw/coder-max@high",
                      {rec["roles"]["implementer"].get("fallback"), rec["roles"]["plan-review"].get("fallback")})

        # Remove cleans up OpenCode config and reports profiles still routing to it.
        code, removed, _ = self.run_router("--config", str(self.routing_cfg),
                                           "endpoint", "remove", "wb-gw")
        self.assertEqual(code, 0)
        self.assertEqual(removed["profilesStillRouting"], ["personal"])
        self.assertNotIn("wb-gw", json.loads(self.opencode_cfg.read_text())["provider"])

    def test_private_config_rejects_world_readable_permissions(self):
        self.routing_cfg.write_text('{"version":1,"profiles":{},"endpoints":{}}')
        self.routing_cfg.chmod(0o644)
        code, _, err = self.run_router("--config", str(self.routing_cfg), "show")
        self.assertEqual(code, 2)
        self.assertIn("chmod 600", err["error"])

    def test_standalone_executable_works_outside_t3_session(self):
        settings_path = self.home / "settings.json"
        settings_path.write_text(json.dumps(dict(
            favorites=[dict(provider="codex", model="gpt-6.3-astra"),
                       dict(provider="antigravity", model="gemini-4-neon")],
            providerInstances=dict(codex=dict(driver="codex", enabled=True),
                                   antigravity=dict(driver="antigravity", enabled=True)),
        )))
        env = {k: v for k, v in os.environ.items() if not k.startswith("T3_ACP_MCP_")}
        done = subprocess.run(
            [str(ROUTER_DIR / "model-router"), "--json", "--config", str(self.routing_cfg),
             "scan", "--t3-settings", str(settings_path)],
            env=env, capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        data = json.loads(done.stdout)
        self.assertTrue(data["parent"]["available"])
        self.assertIn("antigravity:gemini-4-neon", data["usable"])

        # Default console output is human-readable and grouped by agent purpose.
        human = subprocess.run(
            [str(ROUTER_DIR / "model-router"), "--config", str(self.routing_cfg),
             "scan", "--t3-settings", str(settings_path)],
            env=env, capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual(human.returncode, 0, human.stderr)
        self.assertIn("Enabled providers:", human.stdout)
        self.assertIn("Top available models by agent purpose:", human.stdout)
        self.assertNotIn('"providers":', human.stdout)

        caps = json.dumps(sample_catalog())
        code, text, err = self.run_router("--config", str(self.routing_cfg),
                                          "recommend", "--capabilities", "-", "--apply", stdin=caps, as_json=False)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Writers — implementation & fixes", text)
        self.assertIn("Critical Reviews — zero-tool JSON audit", text)
        self.assertIn("Saved to", text)

        code, shown, err = self.run_router("--config", str(self.routing_cfg), "show", as_json=False)
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"Global config: {self.routing_cfg}", shown)
        self.assertIn("External Review", shown)
        self.assertNotIn("\033[", shown)

        code, colored, err = self.run_router("--config", str(self.routing_cfg), "show", "--color", "always", as_json=False)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("\033[1;35m", colored)
        self.assertIn("\033[1;32m", colored)

        code, plain, err = self.run_router("--config", str(self.routing_cfg), "show", "--no-color", as_json=False)
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("\033[", plain)

        # `export` always prints valid JSON even without `--json`.
        code, exported, err = self.run_router("--config", str(self.routing_cfg), "export", as_json=False)
        self.assertEqual((code, err), (0, ""))
        routing.resolve_profile(json.loads(exported))

    def test_compaction_recommendations_tuning_opencode_and_guidance_enforcement(self):
        caps = json.dumps(sample_catalog())
        code, bal, err = self.run_router("--config", str(self.routing_cfg),
                                         "recommend", "--capabilities", "-", "--goal", "balanced", "--apply", stdin=caps)
        self.assertEqual((code, err), (0, None))
        code, qual, _ = self.run_router("--config", str(self.routing_cfg),
                                        "recommend", "--capabilities", "-", "--goal", "quality", stdin=caps)
        self.assertEqual(code, 0)

        # Quality compacts tighter than balanced; Astra stays strictly below 272K price cliff.
        p_bal = bal["compaction"]["parent"]
        p_qual = qual["compaction"]["parent"]
        self.assertLess(p_qual["target"], p_bal["target"])
        self.assertLess(p_bal["hard"], 272_000)
        self.assertEqual(bal["compaction"]["roles"]["plan-review"]["mode"], "single-shot")
        self.assertGreater(bal["compaction"]["roles"]["research"]["target"],
                           bal["compaction"]["roles"]["bootstrap"]["target"])
        # Haiku 5.5 respects its 70K standard-token cliff.
        haiku_comp = advisor.compaction_for("claude-haiku-5-5", "bootstrap", goal="balanced")
        self.assertLess(haiku_comp["hard"], 70_000)

        # `compact show` reports both model policies and host integration.
        code, shown, err = self.run_router("--config", str(self.routing_cfg), "compact", "show",
                                           "--opencode-config", str(self.opencode_cfg))
        self.assertEqual((code, err), (0, None))
        self.assertFalse(shown["host"]["t3Code"]["perModelAutoCompactSupported"])
        self.assertEqual(shown["compaction"]["parent"]["target"], p_bal["target"])

        # Human-readable `compact show` renders cleanly.
        code, text, err = self.run_router("--config", str(self.routing_cfg), "compact", "show",
                                          "--opencode-config", str(self.opencode_cfg), as_json=False)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Auto-Compaction Policy", text)
        self.assertIn("Host integration (T3 Code & OpenCode):", text)

        # Tuning parent compaction updates routing.json and warns if hard >= cliff.
        code, tuned, err = self.run_router("--config", str(self.routing_cfg), "compact", "set", "parent",
                                           "--target", "120000", "--hard", "280000")
        self.assertEqual((code, err), (0, None))
        self.assertTrue(any("price cliff" in w for w in tuned["warnings"]))

        code, tuned, _ = self.run_router("--config", str(self.routing_cfg), "compact", "set", "parent",
                                         "--target", "120000", "--hard", "180000")
        self.assertEqual((code, tuned["warnings"]), (0, []))

        # `pipeline.routing.global_compaction` + `guidance.occupancy` enforce the saved thresholds.
        loaded = routing.global_compaction("personal", self.routing_cfg)
        self.assertEqual((loaded["target"], loaded["hard"]), (120_000, 180_000))
        sample = dict(source="t3", consent=True, session="parent", model="gpt-6.3-astra",
                      window=1_000_000, used=185_000, at=1000)
        # Without compaction policy, 18.5% of 1M would say "continue".
        self.assertEqual(guidance.occupancy(sample, "parent", 1_000_000, 1000)["guidance"], "continue")
        # With compaction policy, 185K >= 180K triggers checkpoint_before_compaction!
        enforced = guidance.occupancy(sample, "parent", 1_000_000, 1000, compaction=loaded)
        self.assertEqual(enforced["guidance"], "checkpoint_before_compaction")
        self.assertEqual((enforced["compact_target"], enforced["compact_hard"]), (120_000, 180_000))

        # `compact apply-opencode` writes OpenCode's compaction settings cleanly.
        code, dry, _ = self.run_router("compact", "apply-opencode", "--reserved", "32000",
                                       "--opencode-config", str(self.opencode_cfg), "--dry-run")
        self.assertEqual((code, dry["dryRun"]), (0, True))
        self.assertFalse(self.opencode_cfg.exists())

        code, applied, err = self.run_router("compact", "apply-opencode", "--reserved", "32000",
                                             "--opencode-config", str(self.opencode_cfg))
        self.assertEqual((code, err), (0, None))
        self.assertEqual(json.loads(self.opencode_cfg.read_text())["compaction"],
                         dict(auto=True, prune=True, reserved=32000))


if __name__ == "__main__":
    unittest.main()
