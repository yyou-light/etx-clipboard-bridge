"""Check the wave query contract, native batching, and report evidence offline."""

from pathlib import Path
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"etx"))

from wave_batch import encoded_size, limit_wave_result, run_wave_queries
from wave_batch import finalize_wave_result, wave_child_failure, WAVE_RESULT_LIMIT
from wave_batch import failed_child_diagnostic, wave_open_timeout, wave_session_budget
from wave_batch import capture_wave_startup, startup_excerpt, wave_open_environment
from wave_queries import WaveQueryError, validate_wave_queries


def query(action, **args):
    return {"action": action, "args": args}


def vector(*signals):
    return query("value.at", signals=list(signals), time="1ns")


class NativeStartupTests(unittest.TestCase):
    def test_bounded_open_time(self):
        self.assertEqual(wave_open_timeout(1024 ** 3 - 1), 110)
        self.assertEqual(wave_open_timeout(1024 ** 3), 600)
        self.assertEqual(wave_open_timeout(2087694336), 600)
        self.assertEqual(wave_open_environment(1024 ** 3 - 1), {})
        large = wave_open_environment(1024 ** 3)
        self.assertEqual(large["XVERIF_MCP_STARTUP_TIMEOUT_SEC"], "600")
        self.assertEqual(large["XDEBUG_SESSION_START_TIMEOUT_SEC"], "600")
        self.assertEqual(large["XDEBUG_FILE_TRANSPORT_TIMEOUT_MS"], "600000")
        self.assertEqual(large["XDEBUG_FILE_CLAIM_TIMEOUT_MS"], "600000")

    def test_native_open_failure_propagates_only_codes_and_elapsed_time(self):
        cause = {"code":"SESSION_OPEN_TRANSPORT_FAILED", "message":"/private/file",
                 "cleanup":{"conditional_cleanup":{"backend_error_code":"ADMIN_PATH_FAILED"}}}
        child = dict(error="WAVE_OPEN_FAILED", open_dispatched=True,
                     open={"error":cause}, open_wait_s=215.2)
        body = dict(request_id="r", release="v", job_id="9", result=child)
        self.assertEqual(failed_child_diagnostic(body, "r", "v", "9"),
                         dict(phase="session.open", error="WAVE_OPEN_FAILED", open_wait_s=215.2,
                              open_code="SESSION_OPEN_TRANSPORT_FAILED", cleanup_code="ADMIN_PATH_FAILED"))

    def test_npi_log_is_bound_redacted_and_bounded_on_failure(self):
        header = "=== xdebug NPI startup diagnostics session=etx_wave_r ===\n"
        row = dict(bytes=9999, sha256="b"*64, path="/private", content_redacted=(
            header + "NPI started\nCookie: hidden\n" + "a"*8000))
        child = dict(open_dispatched=True, error="MCP_TIMEOUT", queries=["private"])
        capture_wave_startup(child, "r", {}, lambda rid, env: [row]*3)
        body = dict(request_id="r", release="v", job_id="9", result=child)
        detail = failed_child_diagnostic(body, "r", "v", "9")
        self.assertEqual(detail["npi_log_status"], "captured")
        self.assertEqual(len(detail["engine_npi_startup"]), 2)
        self.assertLessEqual(len(detail["engine_npi_startup"][0]["content_redacted"]), 4096)
        self.assertIn("NPI started", str(detail))
        self.assertNotIn("hidden", str(detail))
        self.assertNotIn("private", str(detail))
        self.assertIsNone(failed_child_diagnostic(body, "r", "v", "8"))
        self.assertEqual(startup_excerpt(child, "other"), {"npi_log_status":"not_found"})

    def test_missing_log_does_not_break_close_or_report_success(self):
        def missing(rid, env):
            raise OSError("sensitive path")
        child = dict(open_dispatched=True, query_ok=False)
        capture_wave_startup(child, "r", {}, missing)
        self.assertEqual(startup_excerpt(child, "r"), {"npi_log_status":"read_error"})
        self.assertNotIn("sensitive", str(child))
        self.assertFalse(child["query_ok"])

    def test_child_error_only_for_matching_job(self):
        child = dict(error="MCP_TIMEOUT", open_dispatched=True, queries=["private"],
                     resource_release={"confirmed": True})
        body = dict(request_id="r", release="v", job_id="9", result=child)

        def detail(response):
            return failed_child_diagnostic(response, "r", "v", "9")

        self.assertEqual(detail(body), {"phase": "session.open", "error": "MCP_TIMEOUT"})
        for key in ("request_id", "release", "job_id"):
            self.assertIsNone(detail(dict(body, **{key: "other"})))
        for value in (None, [], {}, {"error": "MCP_TIMEOUT: extra"}, {"query_ok": True}):
            self.assertIsNone(detail(dict(body, result=value)))


class FakeNative:
    def __init__(self):
        self.calls = []

    def tool(self, name, request):
        self.calls.append(request)
        if request["action"] == "scope.list":
            return {"ok": True, "data": {"signals": [{"path": f"tb.array[{i}]"} for i in range(10)]}}
        signal = request["args"]["signal"]
        if signal == "tb.array":
            return {"ok": False, "error": {"code": "SIGNAL_NOT_LEAF"}}
        if signal == "tb.missing":
            return {"ok": False, "error": {"code": "SIGNAL_NOT_FOUND"}}
        return {"ok": True, "data": {"samples": [{
            "time": "1000ps",
            "values": [{"status": "ok", "value": {"bits": "1", "known": True, "value": "1'h1", "width": 1}}],
        }]}}


class WaveBatchTests(unittest.TestCase):
    def test_compact_release_requires_exact_owner_and_termination(self):
        import copy
        import hashlib
        import os
        from types import SimpleNamespace
        from wave_batch import compact_release_evidence, compact_session_owner

        request = "a" * 32
        sid = "etx_wave_" + request
        fsdb = os.path.abspath("sample.fsdb")
        stat = SimpleNamespace(st_dev=1, st_ino=2, st_size=1024, st_mtime_ns=3)
        path_hash = hashlib.sha256(fsdb.encode()).hexdigest()[:12]
        resource = {"path_hash": path_hash}
        session = dict(session_id=sid, state="alive", backend="xdebug", resource_identity=resource)
        opened = dict(ok=True, session=session)
        identity = dict(resource, stat=dict(dev=1, inode=2, size_bytes=1024, mtime_ns=3))
        row = dict(session, resource_identity=identity, resource_path=fsdb, launcher="direct", management_key=sid)
        def managed(rows):
            client = SimpleNamespace(tool=lambda name, args: dict(ok=True, sessions=rows))
            return compact_session_owner(client, lambda x: x, opened, request, fsdb, stat)

        self.assertTrue(managed([row]))
        for rows in ([], [row, row], [dict(row, launcher="lsf")], [dict(row, management_key="other")],
                     [dict(row, resource_path="other")], [dict(row, resource_identity=resource)]):
            self.assertFalse(managed(rows))
        process = dict(ok=True, status="terminated", returncode=-15)
        term = dict(launcher="direct", ok=True, process=process, scheduler=dict(status="not_applicable"))
        native = dict(action="session.close", ok=False, error=dict(code="SESSION_CLEANUP_FAILED", session_id=sid))
        cleanup = dict(backend_close="failed", terminate="ok", stdio_quit="ok", termination=term,
                       manager_record="evicted", errors=dict(backend_close=native))
        closed = dict(ok=False, error=dict(code="SESSION_CLEANUP_PARTIAL_FAILURE", cleanup=cleanup,
                                          session=dict(session, state="cleanup_partial")))
        def proof():
            return compact_release_evidence(closed, sid, opened, True)
        original = copy.deepcopy(closed)
        self.assertTrue(proof()["confirmed"])
        self.assertFalse(proof()["backend_close_ok"])
        self.assertEqual(original, closed)
        self.assertFalse(compact_release_evidence(closed, sid, opened, False)["confirmed"])
        for obj, key, value in [(process, "status", "running"), (term, "ok", False),
                                (native["error"], "session_id", "another"), (cleanup, "manager_record", "alive")]:
            prior, obj[key] = obj[key], value
            self.assertFalse(proof()["confirmed"])
            obj[key] = prior

    def test_scalar_and_object_values_are_equivalent(self):
        from wave_batch import sample_value

        def point(v):
            return sample_value({"values": [{"status": "ok", "value": v}]})

        for literal, width, known in [("1'h1", 1, True), ("4'b10xz", 4, False),
                                      ("16'h0_3af", 16, True), ("8'd-1", 8, True)]:
            self.assertEqual(point(literal), point(dict(value=literal, width=width, known=known)))
        self.assertEqual(point("untyped"), {"status": "ok", "value": "untyped"})

    def test_success_without_a_value_fails_the_vector(self):
        from wave_batch import vector_values
        def missing(action, args):
            row = {"time": "1ns", "values": [{"status": "ok"}]}
            return {"ok": True, "data": {"samples": [row]}}
        answer = vector_values({"signals": ["tb.a"], "times": ["1ns"]}, missing, {})
        self.assertFalse(answer["ok"])
        self.assertEqual(answer["data"]["signals"][0]["error"]["code"], "WAVE_VALUE_MISSING")

    def test_error_only_bloat_keeps_samples_and_execution_history(self):
        issue = {"path": "data.changes[0]", "message": "required property 'status' missing " * 7}
        result = dict(connected=True, session_opened=True, session_closed=False,
                      resource_release={"confirmed": True}, error="WAVE_QUERY_FAILED", query_ok=False,
                      queries=[{"response": {"ok": True, "data": {"samples": [1, 2]}}}])
        for _ in range(3):
            result["queries"].append({"response": {"ok": False, "data": None,
                "error": {"code": "INTERNAL_RESPONSE_SCHEMA_VIOLATION", "validation": {"issues": [issue]*500}}}})
        self.assertGreater(encoded_size(result), WAVE_RESULT_LIMIT)
        finalize_wave_result(result)
        self.assertLess(encoded_size(result), WAVE_RESULT_LIMIT)
        self.assertTrue(result["connected"] and result["resource_release"]["confirmed"])
        self.assertEqual(result["failure_phase"], "query")
        self.assertEqual(result["close_failure_phase"], "session.close")
        self.assertEqual(result["queries"][0]["response"]["data"]["samples"], [1, 2])
        self.assertEqual(result["queries"][1]["response"]["error"]["validation"]["original_issue_count"], 500)
        self.assertFalse(result["query_ok"])

    def test_unknown_child_state_is_not_startup_failure(self):
        result = {"connected": False, "error": "RuntimeError"}
        wave_child_failure(result, RuntimeError("sensitive details"))
        self.assertIsNone(result["connected"])
        self.assertIsNone(result["session_opened"])
        self.assertFalse(result["resource_release"]["confirmed"])
        self.assertNotIn("sensitive", str(result))
        self.assertEqual(result["failure_phase"], "wave_child")

    def test_changes_use_separate_samples_only_after_primary_queries(self):
        calls = []
        class Client:
            def tool(self, name, params):
                calls.append(params["action"])
                if params["action"] == "signal.changes":
                    return {"ok": False, "error": {"code": "INTERNAL_RESPONSE_SCHEMA_VIOLATION"}}
                if params["action"] == "scope.roots":
                    return {"ok": True, "data": {}}
                times = params["args"]["times"]
                self.times = times
                return {"ok": True, "data": {"samples": [
                    {"time": t, "values": [{"status": "ok", "value": {"value": "1'hz", "known": False}}]}
                    for t in times]}}
        client = Client()
        qs = [query("signal.changes", signal="tb.clk", time_range={"begin":"1ns", "end":"1004ps"}),
              query("scope.roots")]
        items = run_wave_queries(client, "owned", qs, lambda x:x, lambda x:x)
        self.assertEqual(calls, ["signal.changes", "scope.roots", "value.at"])
        reply = items[0]["response"]
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["fallback"]["kind"], "samples_only")
        self.assertEqual([s["value"] for s in reply["fallback"]["samples"]], ["1'hz"]*5)
        self.assertEqual(reply["fallback"]["samples"][2]["time"], "1002.000ps")
        self.assertNotIn("data", reply)
        result = {"queries": items, "query_ok": False}
        finalize_wave_result(result)
        self.assertTrue(result["waveform_read"])
        self.assertFalse(result["query_ok"])

    def test_error_envelope_without_data_stays_bounded(self):
        result = dict(connected=True, session_opened=True, query_ok=False, error="WAVE_QUERY_FAILED",
                      resource_release={"confirmed": False},
                      queries=[{"response": {"error": {"code": "ERROR"}, "summary": "a"*3000}}])
        finalize_wave_result(result)
        limit_wave_result(result, 512)
        self.assertLessEqual(encoded_size(result), 512)
        self.assertTrue(result["diagnostics_truncated"])
        self.assertEqual(result["queries"][0]["response"]["error"]["code"], "ERROR")
        self.assertTrue(result["connected"])
        self.assertFalse(result["resource_release"]["confirmed"])

    def test_deadline_bounds_large_wave_and_preserves_close_reserve(self):
        self.assertEqual(wave_session_budget(900, 2087694336, 40), 860)
        self.assertEqual(wave_session_budget(239, 2087694336, 40), 204)
        self.assertEqual(wave_session_budget(150, 2087694336, 40), 115)
        self.assertEqual(wave_session_budget(239, 42, 40), 180)
        client = FakeNative()
        client.deadline = time.monotonic() + 5
        result = run_wave_queries(client, "session", [vector("tb.s")], dict, dict, large_wave=True)
        self.assertFalse(result[0]["response"]["ok"])
        self.assertFalse(client.calls)

    def test_slow_query_keeps_earlier_samples_and_stops_dispatch(self):
        class Delayed(FakeNative):
            def call(self, method, params, timeout):
                if self.calls:
                    raise RuntimeError("MCP_TIMEOUT")
                self.timeout = timeout
                return self.tool(params["name"], params["arguments"])

        client = Delayed()
        client.deadline = time.monotonic() + 70
        result = run_wave_queries(client, "session", [vector("tb.a", "tb.b", "tb.c")],
                                  dict, dict, large_wave=True, timeout_error=RuntimeError)
        response = result[0]["response"]
        self.assertFalse(response["ok"])
        self.assertEqual(response["summary"]["successful_signals"], 1)
        self.assertLessEqual(client.calls[0]["limits"]["timeout_ms"], 64000)
        self.assertLessEqual(client.timeout, 69)
        self.assertEqual([i.get("error", {}).get("code") for i in response["data"]["signals"]],
                         [None, "MCP_TIMEOUT", "WAVE_QUERY_BUDGET_EXHAUSTED"])

    def test_other_protocol_errors_are_not_treated_as_timeouts(self):
        class Broken(FakeNative):
            def tool(self, *args):
                raise RuntimeError("MCP_RESPONSE_ID_MISMATCH")

        with self.assertRaisesRegex(RuntimeError, "MCP_RESPONSE_ID_MISMATCH"):
            run_wave_queries(Broken(), "session", [vector("tb.a")], dict, dict, timeout_error=RuntimeError)

    def test_sixteen_queries_and_pattern_limit(self):
        patterns = [f"match_{i}*" for i in range(16)]
        batch = [query("scope.list", path="tb", include_patterns=patterns) for _ in range(16)]
        self.assertEqual(validate_wave_queries(batch), batch)
        with self.assertRaisesRegex(WaveQueryError, "1 to 16 queries"):
            validate_wave_queries(batch + batch[:1])
        with self.assertRaisesRegex(WaveQueryError, "at most 16 glob patterns"):
            validate_wave_queries([query("scope.list", include_patterns=patterns + ["extra"])])

    def test_time_units_and_window_are_exact(self):
        converted = validate_wave_queries([query("value.at", signal="t.s", times=["5fs", "1.25ms", "2s"])])
        self.assertEqual(converted[0]["args"]["times"], ["0.005ps", "1250000000ps", "2000000000000ps"])
        with self.assertRaisesRegex(WaveQueryError, "DUPLICATE_WAVE_TIME"):
            validate_wave_queries([query("value.at", signal="t.s", times=["1000fs", "1ps"])])
        with self.assertRaisesRegex(WaveQueryError, "WAVE_RANGE_LIMIT_1US"):
            validate_wave_queries([query("signal.changes", signal="t.s", time_range={"begin": "0ns", "end": "1.001us"})])

    def test_single_session_32_values_with_partial_evidence_and_hints(self):
        client = FakeNative()
        signals = ["tb.array", "tb.missing"] + [f"tb.sig_{i}" for i in range(30)]
        batch = validate_wave_queries([vector(*signals), query("value.at", signal="tb.other", time="1ns")])
        result = run_wave_queries(client, "one-native-session", batch, lambda x: x, lambda x: x)
        first = result[0]["response"]
        self.assertFalse(first["ok"])
        self.assertEqual(first["summary"]["successful_signals"], 30)
        rows = first["data"]["signals"]
        self.assertEqual(rows[0]["error"]["child_signals"], [f"tb.array[{i}]" for i in range(8)])
        self.assertEqual(rows[1]["error"]["code"], "SIGNAL_NOT_FOUND")
        self.assertEqual(rows[31]["values"], [{"status": "ok", "known": True, "value": "1'h1", "width": 1}])
        self.assertTrue(result[1]["response"]["ok"])
        self.assertEqual({call["session_id"] for call in client.calls}, {"one-native-session"})
        self.assertEqual(sum(call["action"] == "scope.list" for call in client.calls), 1)

    def test_array_hint_checks_native_examples_when_scope_hides_children(self):
        class HiddenChildren(FakeNative):
            def tool(self, name, request):
                if request["action"] == "scope.list":
                    self.calls.append(request)
                    return {"ok": True, "data": {"signals": [{"path": "tb.array"}]}}
                signal = request["args"]["signal"]
                if signal in ("tb.array", "tb.array[0]"):
                    self.calls.append(request)
                    return {"ok": False, "error": {"code": "SIGNAL_NOT_LEAF",
                            "expected": f"final leaf path such as {signal}[0], {signal}.field"}}
                return super().tool(name, request)

        client = HiddenChildren()
        results = run_wave_queries(client, "owned", [vector("tb.array", "tb.next")], lambda x: x, lambda x: x)
        rows = results[0]["response"]["data"]["signals"]
        self.assertEqual(rows[0]["error"]["child_signals"], ["tb.array[0]"])
        self.assertEqual(rows[0]["error"]["leaf_example"], "tb.array[0][0]")
        self.assertTrue(rows[1]["ok"])
        self.assertEqual({call["session_id"] for call in client.calls}, {"owned"})

    def test_budget_marks_evidence_loss(self):
        result = {"query_ok": True, "schemas": {"schema": "a" * 2000},
                  "queries": [{"response": {"ok": True, "data": {"signals": ["b" * 100] * 50}}}]}
        limit_wave_result(result, 1000)
        first = result["queries"][0]["response"]
        self.assertLessEqual(encoded_size(result), 1000)
        self.assertEqual(first["transport_original_counts"], {"signals": 50})
        self.assertTrue(result["transport_truncated"])
        self.assertFalse(result["query_ok"])


if __name__ == "__main__":
    unittest.main()
