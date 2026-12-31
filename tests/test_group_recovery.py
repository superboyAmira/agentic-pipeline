"""Original group dispositions fence recovered writers, in either order."""
from unittest.mock import patch

from pipeline import dispatch, guidance, patches, recovery
from tests.test_integration import IsolatedFixture
from tests.test_t3 import settled


class IsolatedDispositionTests(IsolatedFixture):
    def takeover(self):
        self.start()
        self.launch()
        (self.children[1] / "two").write_text("recovered\n")
        proofs = []
        for job, launch, status in zip(self.jobs, self.hosts, ("failed", "completed")):
            host = dict(launch)
            checkout = host.pop("checkout")
            host.update(settled(status))
            target = job["launch"]["target"]
            observed = dict(target, executedModel=target["model"])
            proofs.append(dict(host, source="native", request_id=job["request_id"], observed=observed))
            if status == "completed":
                checkout["recentRuns"][0]["status"] = status
                self.adoption = dict(request_id=job["request_id"], adopt=True, observed=observed,
                                     host=dict(host, checkout=checkout), summary="inspected")
        stopped = dict(owner="one", run_id=self.created["run_id"], status="stopped", source="operator")
        recovery.resume(self.registry, self.task, "next", 1, stopped=stopped, jobs=proofs, thread_id="next-parent")
        self.identity = self.task, "next", 2
        pending = recovery.bundle(self.registry, self.task)["pending_results"]["entries"]
        self.assertEqual([job["action"] for job in pending], ["discard", "adopt_or_discard"])

    def retry_group(self):
        self.assertFalse(recovery.bundle(self.registry, self.task)["pending_results"]["entries"])
        self.assertEqual(self.file.read_text(), "base\n")
        self.assertEqual((self.children[1] / "two").read_text(), "recovered\n")
        self.catalog["parentThreadId"] = self.evidence["parent"]["threadId"] = "next-parent"
        self.evidence["probe"]["thread"]["parentThreadId"] = "next-parent"
        retry = self.invoke(dispatch.reserve_group, preview=self.preview(), **self.options)
        self.assertNotEqual(retry["group_id"], self.key)
        self.assertEqual([(m["number"], m["attempt"]) for m in retry["members"]], [(1, 2), (2, 2)])

    def test_discard_then_adopt_refuses_peer_before_patch_checks(self):
        self.takeover()
        failed, peer = self.jobs
        self.discard(failed)
        with patch.object(patches, "attest", wraps=patches.attest) as attest:
            with self.assertRaisesRegex(ValueError, "missing completed"):
                self.invoke(dispatch.record, **self.adoption)
        attest.assert_not_called()
        bundle = recovery.bundle(self.registry, self.task)
        pending, = bundle["pending_results"]["entries"]
        self.assertEqual((pending["request_id"], pending["action"]), (peer["request_id"], "discard"))
        self.assertEqual(bundle["next_action"], "discard")
        self.assertEqual(guidance.next_action(self.registry, self.task)["next_action"], "discard")
        self.discard(peer)
        self.retry_group()

    def test_adopt_then_discard_invalidates_peer_and_allows_retry(self):
        self.takeover()
        failed, peer = self.jobs
        self.assertEqual(self.invoke(dispatch.record, **self.adoption)["status"], "completed")
        self.assertEqual(self.discard(failed)["invalidated"], [peer["agent_id"]])
        self.assertEqual(guidance.next_action(self.registry, self.task)["next_action"], "discard")
        self.discard(peer)
        self.retry_group()
