"""Compare saved CLI recordings without running the traced programs."""

import json
import math
from collections import Counter, defaultdict
from decimal import Context, Decimal, localcontext
from pathlib import Path


def _milliseconds(value):
    try:
        return type(value) in (int, float) and value >= 0 and math.isfinite(value)
    except OverflowError:
        return False


def _label(value):
    return isinstance(value, str) and value.isprintable() and bool(value.strip())


def _check_symbol(filename, name):
    if (not _label(filename) or "\\" in filename or filename[1:2] == ":" or
            any(part in ("", ".", "..") for part in filename.split("/"))):
        raise ValueError("expected a relative filename")
    if not _label(name):
        raise ValueError("invalid function name")


def _validate_call(call, stack_size, known):
    if not isinstance(call, dict):
        raise TypeError("expected a call object")
    key = call.get("filename"), call.get("name")
    if type(key[0]) is not str or type(key[1]) is not str or key not in known:
        _check_symbol(*key)
    if type(call.get("lineno")) is not int or call["lineno"] < 1:
        raise ValueError("invalid lineno")
    if type(call.get("depth")) is not int or not 0 <= call["depth"] <= stack_size:
        raise ValueError("invalid call depth")
    if not _milliseconds(call.get("duration_ms")):
        raise ValueError("invalid duration_ms")
    if not _milliseconds(call.get("self_ms")) or call["self_ms"] > call["duration_ms"]:
        raise ValueError("invalid self_ms")
    if "exception" not in call or (call["exception"] is not None and not _label(call["exception"])):
        raise ValueError("invalid exception")
    return key


def _stats():
    return {"calls": 0, "self_ms": Decimal(0), "exceptions": 0}


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field")
    return fields


def _summarize(path, side):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
    except OSError:
        raise ValueError(f"cannot read {side} report") from None
    except (ValueError, RecursionError):
        raise ValueError(f"invalid JSON in {side} report") from None
    profile = isinstance(data, dict) and data.get("schema") == "traceflow.profile/1"
    if (not isinstance(data, dict) or not isinstance(data.get("title", ""), str) or
            (not profile and not isinstance(data.get("calls"), list)) or
            not isinstance(data.get("truncated"), bool) or
            not isinstance(data.get("incomplete", False), bool)):
        raise ValueError(f"invalid {side} report: expected TraceFlow JSON")
    if data["truncated"]:
        if profile:
            raise ValueError(f"{side} profile is truncated. Check recording limits and rerun.")
        raise ValueError(f"{side} report is truncated; rerun with a higher --max-calls")
    if data.get("incomplete"):
        raise ValueError(f"{side} report is incomplete")
    if profile:
        from ._profile_diff import summarize
        try:
            for frame in data["frames"]:
                _check_symbol(frame["file"], frame["name"])
            return summarize(data)
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            raise ValueError(f"invalid {side} profile: check frames, stacks and sample timings") from error

    totals = {"calls": len(data["calls"]), "duration_ms": Decimal(0), "exceptions": 0}
    functions = defaultdict(_stats)
    callers = defaultdict(Counter)
    stack = []
    for index, call in enumerate(data["calls"], 1):
        try:
            key = _validate_call(call, len(stack), functions)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{side} report, call {index}: {exc}") from None

        # The recorder appends on entry. Popping to this depth leaves the direct caller.
        del stack[call["depth"]:]
        if stack:
            callers[key][stack[-1]] += 1
        else:
            totals["duration_ms"] += Decimal(str(call["duration_ms"]))
        stack.append(key)

        stats = functions[key]
        stats["calls"] += 1
        # Keep decimal values through the limit check so 0.1 + 0.2 passes a 0.3 ms budget.
        stats["self_ms"] += Decimal(str(call["self_ms"]))
        if call["exception"] is not None:
            stats["exceptions"] += 1
            totals["exceptions"] += 1
    if not math.isfinite(totals["duration_ms"]) or any(
            not math.isfinite(stats["self_ms"]) for stats in functions.values()):
        raise ValueError(f"timings overflow in {side} report")
    totals["duration_ms"] = float(totals["duration_ms"])
    return totals, functions, callers


def _top_caller(before, after):
    increases = after - before
    if increases:
        filename, name = min(increases, key=lambda key: (-increases[key], key))
        return {"filename": filename, "name": name, "extra_calls": increases[filename, name]}
    return None


def _rank(row):
    before, after = row["before"], row["after"]
    return (not row["regressions"], before["calls"] - after["calls"],
            before["self_ms"] - after["self_ms"], row["filename"], row["name"])


def compare(before_path, after_path, *, max_extra_calls=None, max_extra_ms=None):
    """Group by file and function name so edits that shift line numbers still match."""
    with localcontext(Context(prec=34)):
        return _compare(before_path, after_path, max_extra_calls, max_extra_ms)


def _compare(before_path, after_path, max_extra_calls, max_extra_ms):
    if max_extra_calls is not None and (type(max_extra_calls) is not int or max_extra_calls < 0):
        raise ValueError("max_extra_calls must be a nonnegative integer")
    if max_extra_ms is not None:
        if not _milliseconds(max_extra_ms):
            raise ValueError("max_extra_ms must be a finite nonnegative number")
        max_extra_ms = Decimal(str(max_extra_ms))
    before, old, old_callers = _summarize(before_path, "before")
    after, new, new_callers = _summarize(after_path, "after")
    if "samples" in before or "samples" in after:
        if "samples" not in before or "samples" not in after:
            raise ValueError("cannot mix exact call traces and sampled profiles")
        if max_extra_calls is not None:
            raise ValueError("--fail-on-extra-calls requires exact call traces")
        from ._profile_diff import compare_profiles
        return compare_profiles(before, after, old, new, old_callers, new_callers, max_extra_ms)
    if (max_extra_calls is not None or max_extra_ms is not None) and (not old or not new):
        raise ValueError("cannot check limits with an empty trace")

    rows = []
    for key in old.keys() | new.keys():
        first, last = old[key], new[key]
        extra_calls = last["calls"] - first["calls"]
        extra_ms = last["self_ms"] - first["self_ms"]
        regressions = []
        if max_extra_calls is not None and extra_calls > max_extra_calls:
            regressions.append("calls")
        if max_extra_ms is not None and extra_ms > max_extra_ms:
            regressions.append("self_ms")
        first["self_ms"] = float(first["self_ms"])
        last["self_ms"] = float(last["self_ms"])
        rows.append({
            "filename": key[0], "name": key[1], "before": first, "after": last,
            "caller": _top_caller(old_callers[key], new_callers[key])
            if extra_calls > 0 and key in new_callers else None,
            "regressions": regressions,
        })
    rows.sort(key=_rank)
    return {"before": before, "after": after, "functions": rows,
            "failed": any(row["regressions"] for row in rows)}
