"""Waveform batch execution inside one owned native session."""

from decimal import Decimal, localcontext
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time

# The standalone module and the inlined LSF child share the same validator.
if "time_in_ps" not in globals():
    from wave_queries import MAX_VALUE_SIGNALS, time_in_ps


WAVE_RESULT_LIMIT = 176 * 1024
MAX_LEAF_HINTS = 8
MAX_HINT_LOOKUPS = 4
LARGE_WAVE_BYTES = 1024 ** 3
LARGE_WAVE_LSF_SECONDS = 900


def new_wave_home(request_id):
    """Use a fresh, short UDS namespace on the actual LSF execution host."""
    if re.fullmatch(r"[0-9a-f]{32}", request_id) is None:
        raise ValueError("BAD_WAVE_HOME_REQUEST")
    path = Path(tempfile.mkdtemp(prefix="etxw-" + request_id[:12] + "-", dir="/tmp"))
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise RuntimeError("WAVE_HOME_NOT_PRIVATE")
    return path, info.st_dev, info.st_ino


def retire_wave_home(home, release):
    """Only retire the directory we created, after native release is proven."""
    if release.get("confirmed") is not True:
        return "retained_unconfirmed"
    path, device, inode = home
    try:
        info = path.lstat()
        if (not shutil.rmtree.avoids_symlink_attacks or not stat.S_ISDIR(info.st_mode)
                or (info.st_dev, info.st_ino) != (device, inode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            return "retained_identity"
        shutil.rmtree(path)
    except OSError:
        return "cleanup_failed"
    return "removed"


def wave_open_timeout(size):
    return 600 if size >= LARGE_WAVE_BYTES else 110


def wave_open_environment(size, seconds=None):
    """Apply the outer limit inside this wave's MCP and native engine processes."""
    if seconds is None:
        if size < LARGE_WAVE_BYTES:
            return {}
        seconds = wave_open_timeout(size)
    return {"XVERIF_MCP_STARTUP_TIMEOUT_SEC": str(seconds),
            "XDEBUG_SESSION_START_TIMEOUT_SEC": str(seconds),
            "XDEBUG_FILE_TRANSPORT_TIMEOUT_MS": str(seconds * 1000),
            "XDEBUG_FILE_CLAIM_TIMEOUT_MS": str(seconds * 1000)}


def wave_session_budget(remaining, size, reserve):
    # Queueing and setup consume the same deadline. Reserve time for close and the receipt.
    if size >= LARGE_WAVE_BYTES:
        return max(1, min(LARGE_WAVE_LSF_SECONDS - 5, remaining) - 35)
    return max(1, min(220, remaining) - reserve)


def compact_session_owner(client, unpack, opened, request_id, fsdb, before):
    """Bind a compact open response to a managed session before closing it."""
    try:
        sid = "etx_wave_" + request_id
        session = opened["session"]
        if (opened.get("ok") is not True or session.get("backend") != "xdebug"
                or session.get("session_id") != sid or "ownership" in session
                or session.get("state") != "alive"):
            return False
        fingerprint = session["resource_identity"]["path_hash"]
        import hashlib
        if fingerprint != hashlib.sha256(os.path.abspath(fsdb).encode()).hexdigest()[:12]:
            return False
        listing = unpack(client.tool("xverif_debug_session_list", {"verbose": True}))
        if listing.get("ok") is not True:
            return False
        sessions = listing.get("sessions", (listing.get("data") or {}).get("sessions", []))
        matches = [v for v in sessions if v.get("session_id") == sid]
        if len(matches) != 1:
            return False
        record = matches[0]
        identity = record["resource_identity"]
        meta = identity["stat"]
        return (record.get("backend") == "xdebug" and record.get("launcher") == "direct"
                and record.get("management_key") == sid and record.get("state") == "alive"
                and record.get("resource_path") == str(fsdb) and identity["path_hash"] == fingerprint
                and (meta["dev"], meta["inode"], meta["size_bytes"], meta["mtime_ns"]) ==
                (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns))
    except Exception:
        # Never let an optional provenance check prevent the normal close.
        return False


def compact_release_evidence(closed, session_id, opened, owner):
    """Accept a confirmed managed exit separately from a clean session.close."""
    try:
        err = closed["error"]
        c = err["cleanup"]
        record = err["session"]
        termination = c["termination"]
        process = termination["process"]
        native = c["errors"]["backend_close"]
        if (owner is True and closed.get("ok") is False
                and err["code"] == "SESSION_CLEANUP_PARTIAL_FAILURE"
                and record["session_id"] == session_id == opened["session"]["session_id"]
                and record["backend"] == "xdebug" and record["state"] == "cleanup_partial"
                and "ownership" not in record and "ownership_confirmed" not in record
                and record["resource_identity"] == opened["session"]["resource_identity"]
                and native["action"] == "session.close" and native["ok"] is False
                and native["error"]["code"] == "SESSION_CLEANUP_FAILED"
                and native["error"]["session_id"] == session_id
                and set(c["errors"]) == {"backend_close"} and c["manager_record"] == "evicted"
                and c["backend_close"] == "failed" and c["terminate"] == "ok"
                and c["stdio_quit"] in ("ok", "ok_process_exited")
                and termination["launcher"] == "direct" and termination["ok"] is True
                and termination["scheduler"]["status"] == "not_applicable"
                and process["ok"] is True and process["status"] == "terminated"
                and type(process.get("returncode")) is int):
            return dict(confirmed=True, method="managed_process_termination", backend_close_ok=False,
                        ownership_source="verbose_session_list", process_returncode=process["returncode"],
                        warning=err["code"], tombstone=c.get("tombstone"))
    except (KeyError, TypeError, AttributeError):
        pass
    return {"confirmed": False}


def capture_wave_startup(result, request_id, env, reader):
    """Capture the private NPI log before close can remove the owner directory."""
    try:
        logs = reader(request_id, env)
        if logs:
            result["engine_npi_startup"] = logs
    except Exception as exc:
        # An optional diagnostic must never prevent closing an owned session.
        result["npi_read_error"] = type(exc).__name__


def startup_excerpt(child, request_id):
    """Only carry bounded, already redacted startup records for this request."""
    logs = child.get("engine_npi_startup")
    header = "=== xdebug NPI startup diagnostics session=etx_wave_" + request_id + " ==="
    excerpts = []
    for row in (logs[:2] if isinstance(logs, list) else []):
        if not isinstance(row, dict):
            continue
        text, size, digest = (row.get(k) for k in ("content_redacted", "bytes", "sha256"))
        if (type(size) is not int or not 0 < size <= 1048576 or not isinstance(digest, str)
                or not re.fullmatch("[0-9a-f]{64}", digest) or not isinstance(text, str)
                or not text.startswith(header)):
            continue
        text = re.sub(r"(?im)^.*(?:authorization|bearer|password|passwd|token|secret|cookie|"
                      r"credential|private[_ ]key|license[_ =]).*$", "[REDACTED]", text[:4096])
        excerpts.append({"bytes": size, "sha256": digest, "content_redacted": text})
    if excerpts:
        return {"engine_npi_startup": excerpts, "npi_log_status": "captured"}
    if child.get("engine_npi_startup_error") or child.get("npi_read_error"):
        return {"npi_log_status": "read_error"}
    return {"npi_log_status": "not_found" if child.get("open_dispatched") else "not_dispatched"}


def failed_child_diagnostic(response, request_id, release, job_id):
    """Return diagnostics only. Never promote a failed child's samples or release claims."""
    if (not isinstance(response, dict) or not job_id or not release or not request_id
            or response.get("request_id") != request_id or response.get("release") != release
            or response.get("job_id") != job_id):
        return None
    child = response.get("result")
    if not isinstance(child, dict):
        return None
    error = child.get("error")
    if not isinstance(error, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", error):
        return None
    phase = ("query" if child.get("session_opened") is True else
             "session.open" if child.get("open_dispatched") is True else "startup")
    detail = {"phase": phase, "error": error}
    # Keep only stable error codes and elapsed time. The raw backend message can contain paths.
    opened = child.get("open")
    cause = opened.get("error") if isinstance(opened, dict) else None
    if isinstance(cause, dict):
        cleanup = cause.get("cleanup")
        admin = cleanup.get("conditional_cleanup") if isinstance(cleanup, dict) else None
        for name, code in (("open_code", cause.get("code")),
                           ("backend_code", cause.get("backend_error_code")),
                           ("cleanup_code", admin.get("backend_error_code") if isinstance(admin, dict) else None)):
            if isinstance(code, str) and re.fullmatch("[A-Z][A-Z0-9_]{0,63}", code):
                detail[name] = code
    elapsed = child.get("open_wait_s")
    if type(elapsed) in (int, float) and 0 <= elapsed <= LARGE_WAVE_LSF_SECONDS:
        detail["open_wait_s"] = elapsed
    if "npi_log_status" in child or "engine_npi_startup" in child:
        detail.update(startup_excerpt(child, request_id))
    return detail


def native_query(client, session_id, action, args, unwrap, sanitize, *, rows=64, timeout_ms=25000):
    limits = {"timeout_ms": timeout_ms}
    if action == "scope.list":
        limits["max_rows"] = rows
    if action in ("scope.roots", "scope.list"):
        args = {"source": "wave", **args}
    elif action == "signal.changes":
        args = {"mode": "timeline", "line_limit": 64, **args}
    params = {"action": action, "args": args, "session_id": session_id,
              "limits": limits, "output_format": "json"}
    if timeout_ms > 25000:
        reply = client.call("tools/call", {"name": "xverif_debug_query", "arguments": params},
                            timeout=timeout_ms / 1000 + 5)
    else:
        reply = client.tool("xverif_debug_query", params)
    return sanitize(unwrap(reply))


def glob_literal(value):
    return "".join("[" + char + "]" if char in "[*?" else char for char in value)


def native_array_child(signal, error, sample_time, invoke):
    expected = error.get("expected")
    if not isinstance(expected, str):
        return None, None
    # The native error includes example indices. Check the exact candidate in
    # the owned session before presenting it as a child.
    match = re.search(re.escape(signal) + r"\[[0-9]{1,10}\](?=[\s,.]|$)", expected[:4096])
    if not match or len(match[0]) > 512:
        return None, None
    child = match[0]
    answer = invoke("value.at", {"signal": child, "time": sample_time})
    if answer.get("ok") is True:
        return child, {}
    error = answer.get("error") or {}
    return (child, error) if error.get("code") == "SIGNAL_NOT_LEAF" else (None, None)


def leaf_hints(signal, response, args, invoke, hints):
    error = response.get("error")
    if not isinstance(error, dict) or error.get("code") != "SIGNAL_NOT_LEAF":
        return
    if signal not in hints and len(hints) < MAX_HINT_LOOKUPS:
        parent, _, leaf = signal.rpartition(".")
        prefix = glob_literal(leaf)
        children = invoke("scope.list", {"path": parent, "source": "wave", "level": 0, "kind": "all",
                          "include_patterns": [prefix + "[[]*", prefix + ".*"]}, rows=MAX_LEAF_HINTS)
        data = children.get("data") or {}
        paths = (item.get("path") for bucket in ("signals", "ports", "mpports") for item in data.get(bucket, ()))
        direct = list(dict.fromkeys(path for path in paths if isinstance(path, str)
                      and path.startswith((signal + "[", signal + "."))
                      and "." not in path[len(signal) + 1:]))[:MAX_LEAF_HINTS]
        observed = {"child_signals": direct} if direct else {}
        if not direct:
            sample_time = args.get("time") or (args.get("times") or [None])[0]
            if sample_time is None:
                sample_time = args["time_range"]["begin"]
            child, child_error = native_array_child(signal, error, sample_time, invoke)
            if child:
                observed["child_signals"] = [child]
                if not child_error:
                    observed["leaf_example"] = child
                else:
                    leaf, leaf_error = native_array_child(child, child_error, sample_time, invoke)
                    if leaf and not leaf_error:
                        observed["leaf_example"] = leaf
        hints[signal] = observed
    error.update(hints.get(signal, {}))


def sample_value(sample):
    values = sample.get("values", ())
    if len(values) != 1:
        return {"status": "unavailable"}
    row = values[0]
    result = {"status": row.get("status", "unavailable")}
    value = row.get("value")
    if isinstance(value, dict):
        result.update({key: value[key] for key in ("value", "width", "known") if key in value})
    elif isinstance(value, str) and value:
        # Recent xdebug versions return a scalar SV literal directly.
        result["value"] = value
        literal = re.fullmatch(r"([1-9][0-9]{0,8})'[sS]?[bBoOdDhH](-?[0-9a-fA-FxXzZ?_]+)", value)
        if literal:
            result["width"] = int(literal[1])
            result["known"] = not any(c in literal[2] for c in "xXzZ?")
    return result


def compact_validation_errors(obj):
    """Bound repeated native schema diagnostics, never the waveform rows."""
    if isinstance(obj, list):
        for child in obj:
            compact_validation_errors(child)
    elif isinstance(obj, dict):
        validation = obj.get("validation")
        if isinstance(validation, dict) and isinstance(validation.get("issues"), list):
            issues = validation["issues"]
            if len(issues) > 4 or encoded_size(issues) > 2048:
                examples = []
                for issue in issues:
                    if not isinstance(issue, dict):
                        continue
                    # Retain actionable field errors ahead of generic oneOf diagnostics.
                    message = str(issue.get("message", ""))
                    if "required property" in message or "additional property" in message:
                        examples.append({"path": str(issue.get("path", ""))[:120],
                                         "message": message[-240:]})
                    if len(examples) >= 4:
                        break
                validation.update(issues=examples, original_issue_count=len(issues),
                                  issues_truncated=True)
        for child in obj.values():
            compact_validation_errors(child)


def change_samples(args, invoke):
    """Return separate observations. These cannot prove edges or pulse widths."""
    interval = args["time_range"]
    with localcontext() as ctx:
        ctx.prec = 60
        start, end = (time_in_ps(interval[k]) for k in ("begin", "end"))
        # Choose points strictly within the requested range, on the fs grid.
        count = min(5, args.get("line_limit", 64))
        points = [start]
        if count > 1:
            for k in range(1, count - 1):
                t = (start + (end - start) * k / (count - 1)).quantize(Decimal("0.001"))
                if points[-1] < t < end:
                    points.append(t)
            if start < end:
                points.append(end)
    times = [format(t, "f") + "ps" for t in points]
    opts = {k: args[k] for k in ("signal", "render_time_unit", "value_format") if k in args}
    answer = invoke("value.at", dict(opts, times=times))
    samples = (answer.get("data") or {}).get("samples") or []
    fallback = {"action": "value.at", "kind": "samples_only", "ok": False}
    if answer.get("ok") is True and len(samples) == len(times):
        rows = [dict(sample_value(s), time=s.get("time")) for s in samples]
        if all(time_in_ps(row.get("time")) == expected and row["status"] == "ok" and "value" in row
               for row, expected in zip(rows, points)):
            fallback.update(ok=True, samples=rows)
            return fallback
    fallback["error"] = (answer.get("error") or {}).get("code", "WAVE_SAMPLE_UNAVAILABLE")
    return fallback


def vector_values(args, invoke, hints):
    common_args = {key: value for key, value in args.items() if key != "signals"}
    sample_times = None
    results = []
    for signal in args["signals"]:
        body = invoke("value.at", dict(common_args, signal=signal))
        if body.get("ok") is not True:
            leaf_hints(signal, body, common_args, invoke, hints)
            results.append({"signal": signal, "ok": False, "error": body.get("error", {})})
            continue
        samples = (body.get("data") or {}).get("samples", ())
        times = [row["time"] for row in samples]
        if times and sample_times is None:
            sample_times = times
        if not times or times != sample_times:
            results.append({"signal": signal, "ok": False, "error": {"code": "WAVE_BATCH_TIME_MISMATCH"}})
            continue
        values = [sample_value(row) for row in samples]
        if any(row["status"] == "ok" and row.get("value") in (None, "") for row in values):
            results.append({"signal": signal, "ok": False, "error": {"code": "WAVE_VALUE_MISSING"}})
            continue
        results.append({"signal": signal, "ok": True, "values": values})
    successes = sum(row["ok"] for row in results)
    return {"action": "value.at", "ok": successes == len(results),
            "summary": {"signal_count": len(results), "successful_signals": successes},
            "data": {"times": sample_times or [], "signals": results}}


def run_wave_queries(client, session_id, queries, unwrap, sanitize, *, large_wave=False, timeout_error=()):
    stopped = False

    def invoke(action, args, *, rows=64):
        nonlocal stopped
        timeout_ms = 85000 if large_wave else 25000
        deadline = getattr(client, "deadline", None)
        if deadline is not None:
            timeout_ms = min(timeout_ms, int((deadline - time.monotonic() - 6) * 1000))
        if stopped or timeout_ms < 1000:
            stopped = True
            return {"ok": False, "error": {"code": "WAVE_QUERY_BUDGET_EXHAUSTED"}}
        try:
            answer = native_query(client, session_id, action, args, unwrap, sanitize,
                                  rows=rows, timeout_ms=timeout_ms)
            compact_validation_errors(answer)
            return answer
        except timeout_error as error:
            if str(error) != "MCP_TIMEOUT":
                raise
            # A late MCP reply must not be interpreted as another signal.
            stopped = True
            return {"ok": False, "error": {"code": "MCP_TIMEOUT"}}

    results = []
    hints = {}
    for query in queries:
        action, args = query["action"], query["args"]
        if action == "value.at" and "signals" in args:
            response = vector_values(args, invoke, hints)
        else:
            response = invoke(action, args)
            if "signal" in args and response.get("ok") is not True:
                leaf_hints(args["signal"], response, args, invoke, hints)
        results.append(dict(query, response=response))
    # Do not spend the primary queries' time budget on optional samples.
    remaining = MAX_VALUE_SIGNALS - sum(len(q["args"].get("signals", (None,)))
                                        for q in queries if q["action"] == "value.at")
    for query in results:
        response = query["response"]
        if (not stopped and query["action"] == "signal.changes" and response.get("ok") is False
                and (response.get("error") or {}).get("code") == "INTERNAL_RESPONSE_SCHEMA_VIOLATION"):
            if remaining <= 0:
                response["fallback"] = {"action": "value.at", "ok": False, "error": "WAVE_SAMPLE_BUDGET"}
                continue
            remaining -= 1
            try:
                response["fallback"] = change_samples(query["args"], invoke)
            except timeout_error:
                response["fallback"] = {"action": "value.at", "ok": False, "error": "WAVE_FALLBACK_FAILED"}
                break
            except (ValueError, ArithmeticError, KeyError, TypeError, AttributeError):
                response["fallback"] = {"action": "value.at", "ok": False, "error": "WAVE_FALLBACK_FAILED"}
                break
    return results


def encoded_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))


def wave_child_failure(result, error):
    """Unknown execution state is not a negative MCP or release observation."""
    if isinstance(error, RuntimeError) and str(error) in ("WAVE_HOME_NOT_PRIVATE", "WAVE_RESULT_BUDGET_EXCEEDED"):
        result["error"] = str(error)
    result.update(connected=None, session_opened=None, waveform_read=None, query_ok=False,
                  failure_phase="wave_child", resource_release={"confirmed": False})


def finalize_wave_result(result):
    """Don't let a formatting exception replace the entire child's receipt."""
    try:
        limit_wave_result(result)
    except (ValueError, TypeError, AttributeError, KeyError, RuntimeError) as error:
        result.update(query_ok=False, transport_truncated=True, failure_phase="serialization",
                      serialization_error=type(error).__name__)
        result.setdefault("error", "WAVE_RESULT_SERIALIZATION_FAILED")
        result.pop("queries", None)
        for key in ("metadata_calls", "schemas", "session_response_schema", "wave_runtime",
                    "engine_npi_startup", "server", "open", "close"):
            result.pop(key, None)


def limit_wave_result(result, limit=WAVE_RESULT_LIMIT):
    compact_validation_errors(result)
    if result.get("error") and not result.get("failure_phase"):
        result["failure_phase"] = ("query" if result.get("session_opened") else
                                   "session.open" if result.get("open_dispatched") else
                                   "metadata" if result.get("connected") else "startup")
    if result.get("session_opened") and result.get("session_closed") is False:
        result["close_failure_phase"] = "session.close"
    if any((q["response"].get("fallback") or {}).get("ok") for q in result.get("queries", ())):
        result.update(waveform_read=True, query_ok=False)
    if encoded_size(result) <= limit:
        return
    for key in ("schemas", "session_response_schema", "wave_runtime", "metadata_calls"):
        if key in result:
            result.pop(key)
            result.setdefault("omitted_metadata", []).append(key)
            if encoded_size(result) <= limit:
                return
    # Error-only replies can exceed the cap even if every data object is null.
    for query in result.get("queries", ()):
        response = query["response"]
        if response.get("ok") is not True and encoded_size(response.get("summary")) > 1024:
            response.pop("summary")
        data = response.get("data")
        signals = data.get("signals") if isinstance(data, dict) else None
        for item in [response] + (signals if isinstance(signals, list) else []):
            if isinstance(item, dict) and isinstance(item.get("error"), dict):
                item["error"] = small_wave_error(item["error"])
    result["diagnostics_truncated"] = True
    if encoded_size(result) <= limit:
        return
    result["transport_truncated"] = True
    result["query_ok"] = False
    result["waveform_queries_enabled"] = False
    # Native counts remain available; only evidence returned to the client is reduced.
    while encoded_size(result) > limit:
        responses = [query["response"] for query in result.get("queries", ())
                     if isinstance(query["response"].get("data"), dict) and query["response"]["data"]]
        if not responses:
            reduce_wave_envelope(result, limit)
            return
        largest = max(responses, key=lambda row: encoded_size(row["data"]))
        data = largest["data"]
        lists = [(key, value) for key, value in data.items() if key != "times" and isinstance(value, list) and value]
        if lists:
            key, rows = max(lists, key=lambda item: encoded_size(item[1]))
            largest.setdefault("transport_original_counts", {}).setdefault(key, len(rows))
            data[key] = rows[:len(rows) // 2]
        else:
            largest.pop("data")
        largest["transport_truncated"] = True


def small_wave_error(error):
    return {key: error[key][:128] for key in ("code", "error_layer", "backend_error_code")
            if isinstance(error.get(key), str)}


def reduce_wave_envelope(result, limit):
    """Fail closed without erasing the execution phase and release evidence."""
    result["transport_error"] = "WAVE_RESULT_BUDGET_EXCEEDED"
    for key in ("open", "close", "engine_npi_startup", "server"):
        detail = result.pop(key, None)
        if isinstance(detail, dict) and isinstance(detail.get("error"), dict):
            result[key] = {"ok": False, "error": small_wave_error(detail["error"])}
    if encoded_size(result) <= limit:
        return
    result["query_errors"] = [
        {"index": i, **small_wave_error(q["response"].get("error") or {})}
        for i, q in enumerate(result.pop("queries", ())) if q["response"].get("error")]
    if encoded_size(result) > limit:
        keep = ("configured", "connected", "session_opened", "open_dispatched", "session_closed",
                "waveform_read", "resource_release", "error", "query_ok", "transport_truncated",
                "transport_error", "failure_phase", "fsdb", "lsf", "wave_home_cleanup")
        for key in list(result):
            if key not in keep:
                del result[key]
