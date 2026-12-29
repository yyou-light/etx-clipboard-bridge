"""Bounded waveform request contract shared by the client and the Worker."""

from decimal import Decimal, localcontext
import re


WAVE_ACTIONS = frozenset(("scope.roots", "scope.list", "value.at", "signal.changes"))
MAX_QUERIES = 16
MAX_PATTERNS = 16
MAX_SIGNALS = 32
MAX_VALUE_SIGNALS = 64
MAX_TIMES = 8
MAX_WAIT_SECONDS = 60

LEGACY_MAX_QUERIES = 4
LEGACY_MAX_PATTERNS = 8
TIME_SCALES = {"fs": -3, "ps": 0, "ns": 3, "us": 6, "ms": 9, "s": 12}
TIME_PATTERN = re.compile(r"([0-9]+(?:\.[0-9]+)?)(fs|ps|ns|us|ms|s)")
SCOPE_KINDS = frozenset((
    "all", "module", "interface", "interface_array", "gen_scope", "internal_scope",
    "modport", "mpport", "port", "signal",
))


class WaveQueryError(ValueError):
    pass


def wave_text(value):
    return isinstance(value, str) and 0 < len(value) <= 512 and all(ord(c) >= 32 for c in value)


def time_in_ps(value):
    match = TIME_PATTERN.fullmatch(value) if isinstance(value, str) and len(value) <= 40 else None
    if not match:
        raise WaveQueryError("EXPLICIT_WAVE_TIME_REQUIRED: use a nonnegative time such as 20ns or 1.25ms")
    with localcontext() as context:
        context.prec = 60
        return Decimal(match[1]).scaleb(TIME_SCALES[match[2]])


def native_time(value):
    ps = time_in_ps(value)
    if value.endswith(("ps", "ns", "us")):
        return value
    converted = f"{ps:f}"
    if "." in converted:
        converted = converted.rstrip("0").rstrip(".")
    if len(converted) > 38:
        raise WaveQueryError("EXPLICIT_WAVE_TIME_REQUIRED: converted time exceeds the native time length limit")
    return converted + "ps"


def check_fields(args, allowed, description):
    extra = set(args) - allowed
    if extra:
        raise WaveQueryError(f"BAD_WAVE_ARGUMENTS: {description}; unexpected: {', '.join(sorted(extra))}")


def validate_scope_query(action, args):
    allowed = {"source"}
    if action == "scope.list":
        allowed |= {"path", "level", "kind", "include_patterns", "exclude_patterns"}
    check_fields(args, allowed, f"{action} accepts only its waveform scope fields")
    if args.get("source", "wave") != "wave":
        raise WaveQueryError("WAVE_SOURCE_REQUIRED: only source='wave' is supported")
    if args.get("path", "") != "" and not wave_text(args["path"]):
        raise WaveQueryError("BAD_WAVE_SCOPE: path must be a waveform scope name")
    level = args.get("level", 0)
    if type(level) is not int or not 0 <= level <= 2:
        raise WaveQueryError("WAVE_DEPTH_LIMIT: level must be an integer from 0 to 2")
    kind = args.get("kind", "all")
    if not isinstance(kind, str) or kind not in SCOPE_KINDS:
        raise WaveQueryError("BAD_WAVE_KIND: use a supported scope kind such as all, module, port, or signal")
    for key in ("include_patterns", "exclude_patterns"):
        if key in args:
            patterns = args[key]
            if not isinstance(patterns, list) or len(patterns) > MAX_PATTERNS or not all(map(wave_text, patterns)):
                raise WaveQueryError(f"BAD_WAVE_PATTERNS: {key} must be a list of at most {MAX_PATTERNS} glob patterns")
            if len(set(patterns)) != len(patterns):
                raise WaveQueryError(f"BAD_WAVE_PATTERNS: {key} must contain distinct glob patterns")


def validate_value_query(args):
    check_fields(args, {"signal", "signals", "time", "times", "value_format", "render_time_unit"},
                 "value.at takes signal or signals, and time or times")
    scalar = "signal" in args
    if scalar == ("signals" in args):
        raise WaveQueryError("DIRECT_WAVE_SIGNAL_REQUIRED: use exactly one of signal or signals")
    signals = [args["signal"]] if scalar else args["signals"]
    if not isinstance(signals, list) or not 1 <= len(signals) <= MAX_SIGNALS or not all(map(wave_text, signals)):
        raise WaveQueryError(f"DIRECT_WAVE_SIGNAL_REQUIRED: give 1 to {MAX_SIGNALS} exact waveform signal paths")
    if len(set(signals)) != len(signals):
        raise WaveQueryError("DUPLICATE_WAVE_SIGNAL: all signal paths must be distinct")
    if ("time" in args) == ("times" in args):
        raise WaveQueryError("EXACTLY_ONE_WAVE_TIME_FORM: give time or times")
    times = [args["time"]] if "time" in args else args["times"]
    if not isinstance(times, list) or not 1 <= len(times) <= MAX_TIMES:
        raise WaveQueryError(f"WAVE_TIME_COUNT_LIMIT: give 1 to {MAX_TIMES} sample times")
    if len({time_in_ps(t) for t in times}) != len(times):
        raise WaveQueryError("DUPLICATE_WAVE_TIME: sample times must differ, including across units")
    if "time" in args:
        args["time"] = native_time(times[0])
    else:
        args["times"] = [native_time(t) for t in times]
    return len(signals)


def validate_changes_query(args):
    check_fields(args, {"signal", "time_range", "line_limit", "mode", "value_format", "render_time_unit"},
                 "signal.changes requires time_range={begin, end}")
    if not wave_text(args.get("signal")):
        raise WaveQueryError("DIRECT_WAVE_SIGNAL_REQUIRED: give an exact waveform signal path")
    interval = args.get("time_range")
    if not isinstance(interval, dict) or set(interval) != {"begin", "end"}:
        raise WaveQueryError("BOUNDED_WAVE_RANGE_REQUIRED: use time_range={begin, end}")
    with localcontext() as context:
        context.prec = 60
        span = time_in_ps(interval["end"]) - time_in_ps(interval["begin"])
    if not 0 <= span <= 1_000_000:
        raise WaveQueryError("WAVE_RANGE_LIMIT_1US: begin must precede or equal end and the window is at most 1us")
    limit = args.get("line_limit", 64)
    if args.get("mode", "timeline") != "timeline" or type(limit) is not int or not 1 <= limit <= 128:
        raise WaveQueryError("WAVE_EVIDENCE_LIMIT: use timeline mode and a line_limit from 1 to 128")
    args["time_range"] = {key: native_time(value) for key, value in interval.items()}


def validate_wave_queries(queries):
    if type(queries) is not list or not 1 <= len(queries) <= MAX_QUERIES:
        raise WaveQueryError(f"WAVE_QUERY_COUNT_LIMIT: supply 1 to {MAX_QUERIES} queries")
    normalized = []
    value_signals = 0
    for index, query in enumerate(queries, start=1):
        if not isinstance(query, dict) or set(query) != {"action", "args"}:
            raise WaveQueryError(f"WAVE_QUERY_NOT_ALLOWED: query {index} requires action and args")
        action = query["action"]
        if not isinstance(action, str) or action not in WAVE_ACTIONS:
            raise WaveQueryError(f"WAVE_ACTION_NOT_ALLOWED: query {index} is outside the fixed waveform actions")
        if not isinstance(query["args"], dict):
            raise WaveQueryError(f"BAD_WAVE_ARGUMENTS: query {index} args must be an object")
        args = dict(query["args"])
        if action in ("scope.roots", "scope.list"):
            validate_scope_query(action, args)
        else:
            if args.get("value_format", "hex") not in ("hex", "bin", "dec") or args.get("render_time_unit", "auto") not in ("auto", "ps", "ns", "us"):
                raise WaveQueryError("BAD_WAVE_FORMAT: use hex/bin/dec and render_time_unit auto/ps/ns/us")
            if action == "value.at":
                value_signals += validate_value_query(args)
            else:
                validate_changes_query(args)
        normalized.append({"action": action, "args": args})
    if value_signals > MAX_VALUE_SIGNALS:
        raise WaveQueryError(f"WAVE_SAMPLE_BUDGET: at most {MAX_VALUE_SIGNALS} value.at signals in one request")
    return normalized


def requires_wave_batch(queries):
    return len(queries) > LEGACY_MAX_QUERIES or any(
        "signals" in query["args"] or any(
            len(query["args"].get(key, ())) > LEGACY_MAX_PATTERNS
            for key in ("include_patterns", "exclude_patterns")
        )
        for query in queries
    )


def validate_wait_seconds(wait_seconds):
    if type(wait_seconds) is not int or not 0 <= wait_seconds <= MAX_WAIT_SECONDS:
        raise WaveQueryError(f"BAD_WAVE_WAIT: wait_seconds must be an integer from 0 to {MAX_WAIT_SECONDS}")
