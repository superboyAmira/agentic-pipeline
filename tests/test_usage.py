"""Run-bound timing and safe accounting for native settlement."""
import unittest

from pipeline import usage


class SettlementUsageTests(unittest.TestCase):
    def test_pending_alias_requires_exact_completed_settlement_bindings(self):
        target = dict(providerInstanceId="antigravity", model="gemini-4-neon", options={"thought_level": "high"})
        ids = dict(thread_id="thread", t3_run_id="run", t3_task_id="task", environment_id="env")
        job = dict(**ids, status="stopped", model=target["model"], provider=target["providerInstanceId"])
        details = dict(launch=dict(target=target), scope=["source"], problems=[])

        def pending(identities, status="completed"):
            record = dict(host_status=status, identities=identities)
            return usage.pending_alias(job, dict(details, settlement_v1=record), ["gemini-4-neon-high"])

        self.assertTrue(pending(ids))
        self.assertFalse(pending(ids, "failed"))
        for key in ids:
            with self.subTest(key=key):
                self.assertFalse(pending(dict(ids, **{key: "another"})))
                self.assertFalse(pending({k: v for k, v in ids.items() if k != key}))

    def test_only_an_exact_second_review_turn_can_supplement_reported_spend(self):
        high = "gemini-4-neon-high"
        target = dict(providerInstanceId="antigravity", model="gemini-4-neon", options={"thought_level": "high"})
        observed = dict(target, executedModel=high)
        ids = dict(thread_id="thread", t3_run_id="run", t3_task_id="task")
        job = dict(**ids, role="quality", status="completed", model=target["model"], provider="antigravity")
        reported = dict(inputTokens=10, outputTokens=3, cachedInputTokens=0)
        record = dict(host_status="completed", identities=ids, started=3, ended=6, reported=reported)
        details = dict(launch=dict(target=target), observed=observed, scope=[], problems=[], result="completed",
                       review_packet_v1=dict(digest="packet"), review_result_v1=dict(complete=True, missing=[]),
                       settlement_v1=record)
        ready = dict(thread="thread", turn="init", model=high, started=1, ended=2, zoned=True,
                     inputTokens=4, outputTokens=1, cachedInputTokens=2)
        review = dict(ready, turn="review", started=4, ended=5, **reported)
        source = usage._Measurements(None, ())

        def measure(rows=(ready, review), prior=reported, evidence=details, **changes):
            source.rows["thread"] = list(rows)
            return usage.measure_child(dict(job, details=evidence, **changes), source, prior)

        first = measure([review])
        both = measure(prior=first)
        self.assertEqual([both[k] for k in usage._FIELDS], [14, 4, 2])
        self.assertEqual(measure(prior=both), both)
        pending = measure([ready])
        self.assertNotIn("conflict", pending)
        self.assertEqual(pending["usageCoverage"], "incomplete")
        self.assertTrue(all(pending[k] is None for k in usage._FIELDS))
        self.assertEqual(pending["projection_v1"]["explicit"], reported)
        self.assertEqual(measure([ready], prior=pending), pending)
        self.assertEqual(measure(prior=pending), both)
        self.assertEqual(measure([dict(ready, **reported)])["usageCoverage"], "incomplete")
        for case in (
            dict(rows=[ready], role="implementer"), dict(rows=[ready], status="stopped"),
            dict(rows=[ready], t3_task_id="other"), dict(rows=[ready], environment_id="other"),
            dict(rows=[ready], evidence=dict(details, review_result_v1=dict(complete=False))),
            dict(rows=[ready], evidence=dict(details, review_packet_v1=None)),
            dict(rows=[ready], evidence=dict(details, review_packet_v1=["invalid"])),
            dict(rows=[ready], evidence=dict(details, review_packet_v1=dict(transport_v2="ready"))),
            dict(rows=[ready], evidence=dict(details, observed=None)),
            dict(rows=[ready], evidence=dict(details, settlement_v1=dict(record, ended=2))),
            dict(rows=[dict(ready, ended=3)]), dict(rows=[dict(ready, zoned=False)]),
            dict(rows=[dict(ready, model="other")]), dict(rows=[dict(ready, cachedInputTokens=None)]),
            dict(rows=[ready], prior=both), dict(rows=[review], prior=pending),
            dict(rows=[dict(ready, inputTokens=5), review], prior=pending),
            dict(rows=[ready, dict(review, model="other")], prior=pending),
            dict(rows=[ready, dict(review, outputTokens=4)], prior=pending),
            dict(role="implementer"), dict(status="stopped"), dict(provider="other"), dict(t3_run_id="other"),
            dict(evidence=dict(details, review_result_v1=dict(complete=False))),
            dict(evidence=dict(details, review_packet_v1=None)), dict(evidence=dict(details, route_mismatch=True)),
            dict(evidence=dict(details, review_packet_v1="invalid")),
            dict(evidence=dict(details, review_packet_v1=dict(digest="packet", transport_v2=None))),
            dict(evidence=dict(details, observed=None)), dict(evidence=dict(details, observed=target)),
            dict(evidence=dict(details, observed=dict(observed, options={}))),
            dict(evidence=dict(details, settlement_v1=dict(record, host_status="failed"))),
            dict(evidence=dict(details, settlement_v1=dict(record, started=None))),
            dict(evidence=dict(details, settlement_v1=dict(record, ended=None))),
            dict(evidence=dict(details, settlement_v1=dict(record, reported=dict(reported, inputTokens=11)))),
            dict(rows=[dict(ready, ended=4), review]), dict(rows=[ready, dict(review, started=2)]),
            dict(rows=[ready, dict(review, ended=7)]), dict(rows=[dict(ready, zoned=False), review]),
            dict(rows=[dict(ready, model=None), review]), dict(rows=[ready, dict(review, model="other")]),
            dict(rows=[dict(ready, cachedInputTokens=None), review]),
            dict(rows=[ready, review, dict(review, turn="extra")]),
            dict(prior=dict(reported, conflict=True)), dict(prior=dict(reported, usageModels=["other"])),
            dict(prior=both, rows=[dict(ready, inputTokens=5), review]),
            *(dict(rows=[ready, dict(review, **{k: reported[k] + 1})]) for k in usage._FIELDS),
        ):
            with self.subTest(case=case):
                result = measure(**case)
                self.assertTrue(result["conflict"])
                self.assertTrue(all(result[k] is None for k in usage._FIELDS))
                self.assertTrue(measure(prior=result)["conflict"])

    def test_usage_execution_id_requires_the_exact_launch_and_observation(self):
        model, high = "gemini-4-neon", "gemini-4-neon-high"
        target = dict(providerInstanceId="antigravity", model=model, options={"thought_level": "high"})
        observed = dict(target, executedModel=high)

        def mismatch(pin=target, receipt=observed, models=(high,), provider="antigravity", **metrics):
            details = dict(launch=dict(target=pin), observed=receipt)
            return usage.route_mismatch(model, dict(usageModels=models, **metrics), provider=provider, details=details)

        self.assertFalse(mismatch())
        self.assertFalse(mismatch(models=(model, high)))
        self.assertTrue(usage.route_mismatch(model, dict(usageModels=[high])))
        self.assertTrue(mismatch(receipt=None))
        self.assertTrue(mismatch(provider="other"))
        self.assertTrue(mismatch(conflict=True))
        for unexpected in ("other", "gemini-4-neon-low", "gemini-4-neon-xhigh"):
            self.assertTrue(mismatch(models=(high, unexpected)))
            self.assertTrue(mismatch(models=(unexpected,)))
        for change in (dict(providerInstanceId="other"), dict(model="other"), dict(driverKind="other"),
                       dict(options={"thought_level": "medium"}), dict(options={}),
                       dict(options={"thought_level": "high", "extra": True})):
            with self.subTest(change=change):
                self.assertTrue(mismatch(pin=dict(target, **change)))
                self.assertTrue(mismatch(receipt=dict(observed, **change)))
        for execution in (None, model, "gemini-4-neon-low"):
            self.assertTrue(mismatch(receipt=dict(observed, executedModel=execution)))

    def test_native_times_and_permission_intervals_drop_bodies(self):
        wait = dict(runId="r", requestedAt="2026-12-01T01:00:03+01:00",
                    resolvedAt="2026-12-01T00:00:06Z", command="NEVER_STORE")
        host = dict(status="interrupted", startedAt="2026-12-01T00:00:00Z",
                    completedAt="2026-12-01T00:00:10Z", permissionWaits=[wait])
        record = usage.settlement(host, {"t3_run_id": "r"}, {"inputTokens": 0})
        self.assertEqual(usage.duration(record), 10)
        interval, = record["permission_waits"]
        self.assertEqual(interval["resolved"] - interval["requested"], 3)
        self.assertNotIn("NEVER_STORE", str(record))
        self.assertEqual(record["reported"]["inputTokens"], 0)
        self.assertIsNone(record["reported"]["outputTokens"])
        for modified in (dict(runId="foreign"), dict(requestedAt="invalid"),
                         dict(resolvedAt="2026-12-01T00:00:01Z")):
            host["permissionWaits"] = [{**wait, **modified}]
            self.assertIsNone(usage.settlement(host, {"t3_run_id": "r"}, {})["permission_waits"])

    def test_unknown_times_are_never_local_elapsed_time(self):
        for start in (None, "invalid", "2026-12-01T00:00:00", "2026-12-02T00:00:00Z"):
            host = dict(status="completed", startedAt=start, completedAt="2026-12-01T00:00:00Z")
            record = usage.settlement(host, {"t3_run_id": "r"}, {})
            self.assertIsNone(usage.duration(record))
            self.assertIsNone(record["permission_waits"])
