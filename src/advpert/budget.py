"""Perturbation budget gate: parse, resolve tier, clip, apply, charge.

A request walks five ordered stages.  The descriptor is folded and parsed, the
tier cap and the remaining subject budget are resolved, the delta is scaled
into the allowance, the sample is perturbed under the display range, and the
ledger is charged with what was actually applied.  A refused batch leaves the
ledger untouched, and resetting a subject twice changes nothing.
"""

from __future__ import annotations

import math

MIN_DIM = 1
MAX_DIM = 16
LOW = 0.0
HIGH = 255.0
TOTAL_BUDGET = 64.0
PLACES = 6
TIERS = {"high": 32.0, "low": 2.0, "std": 8.0}
TIER_NAMES = ("high", "low", "std")
_REQUEST_PARAMS = ("delta",)

_SUBJECT_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789._-")
_SAMPLE_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")


def _fold_subject(value):
    if not isinstance(value, str):
        raise ValueError("invalid subject")
    text = value.strip().lower()
    if not 3 <= len(text) <= 32 or any(ch not in _SUBJECT_CHARS for ch in text):
        raise ValueError("invalid subject")
    if not text[0].isalpha():
        raise ValueError("invalid subject")
    return text


def _fold_sample(value):
    if not isinstance(value, str):
        raise ValueError("invalid sample")
    text = value.strip().lower()
    if not 1 <= len(text) <= 32 or any(ch not in _SAMPLE_CHARS for ch in text):
        raise ValueError("invalid sample")
    return text


def _fold_tier(value):
    if not isinstance(value, str):
        raise ValueError("invalid tier")
    text = value.strip().lower()
    if text not in TIERS:
        raise ValueError("invalid tier")
    return text


def _as_vector(value, label="delta"):
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError("invalid " + label)
    if not MIN_DIM <= len(value) <= MAX_DIM:
        raise ValueError("invalid " + label)
    out = []
    for item in value:
        if not isinstance(item, (int, float)) or isinstance(item, bool):
            raise ValueError("invalid " + label)
        if not math.isfinite(item):
            raise ValueError("invalid " + label)
        out.append(float(item))
    return tuple(out)


def _parse_vector(text):
    if not isinstance(text, str):
        raise ValueError("invalid delta")
    body = text.strip()
    if not body:
        raise ValueError("invalid delta")
    out = []
    for chunk in body.split(","):
        token = chunk.strip()
        if not token:
            raise ValueError("invalid delta")
        try:
            number = float(token)
        except (TypeError, ValueError):
            raise ValueError("invalid delta") from None
        if not math.isfinite(number):
            raise ValueError("invalid delta")
        out.append(number)
    return _as_vector(out)


def parse_request(raw):
    """Parse ``<subject>|<sample>|<tier>|delta=<floats>``."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("invalid request")
    parts = raw.split("|")
    if len(parts) < 3:
        raise ValueError("invalid request")
    subject = _fold_subject(parts[0])
    sample = _fold_sample(parts[1])
    tier = _fold_tier(parts[2])
    seen = {}
    warnings = []
    for part in parts[3:]:
        part = part.strip()
        if not part:
            continue
        field, sep, value = part.partition("=")
        field = field.strip().lower()
        if not sep or not field:
            raise ValueError("invalid request")
        if field not in _REQUEST_PARAMS:
            warnings.append("unknown:" + field)
            continue
        if field in seen:
            warnings.append("duplicate:" + field)
            continue
        seen[field] = value.strip()
    if "delta" not in seen:
        raise ValueError("invalid request")
    return {
        "subject": subject,
        "sample": sample,
        "tier": tier,
        "delta": _parse_vector(seen["delta"]),
        "warnings": sorted(set(warnings)),
    }


def _check_request(record):
    if not isinstance(record, dict):
        raise ValueError("invalid request")
    for field in ("subject", "sample", "tier", "delta"):
        if field not in record:
            raise ValueError("invalid request")
    return {
        "subject": _fold_subject(record["subject"]),
        "sample": _fold_sample(record["sample"]),
        "tier": _fold_tier(record["tier"]),
        "delta": _as_vector(record["delta"]),
    }


def linf(delta):
    """Return the largest absolute component of a delta."""
    vector = _as_vector(delta)
    return max(abs(value) for value in vector)


def clip_delta(delta, allowance):
    """Scale a delta uniformly so that its L-infinity norm fits the allowance."""
    vector = _as_vector(delta)
    if not isinstance(allowance, (int, float)) or isinstance(allowance, bool):
        raise ValueError("invalid allowance")
    if not math.isfinite(allowance) or allowance <= 0:
        raise ValueError("invalid allowance")
    peak = max(abs(value) for value in vector)
    if peak <= allowance:
        return tuple(vector)
    scale = allowance / peak
    return tuple(round(value * scale, PLACES) for value in vector)


def apply_delta(base, delta, low=LOW, high=HIGH):
    """Add a delta to a sample and clamp it into the display range."""
    base_vector = _as_vector(base, "base")
    vector = _as_vector(delta)
    if len(base_vector) != len(vector):
        raise ValueError("invalid delta")
    for bound in (low, high):
        if not isinstance(bound, (int, float)) or isinstance(bound, bool):
            raise ValueError("invalid range")
        if not math.isfinite(bound):
            raise ValueError("invalid range")
    if low > high:
        raise ValueError("invalid range")
    out = []
    saturated = 0
    for start, step in zip(base_vector, vector):
        moved = start + step
        final = min(high, max(low, moved))
        if final != moved:
            saturated += 1
        out.append(round(final, PLACES))
    return tuple(out), saturated


def _check_state(state):
    if not isinstance(state, dict):
        raise ValueError("invalid state")
    for field in ("spent", "targets"):
        if not isinstance(state.get(field), dict):
            raise ValueError("invalid state")
    for key, value in state["spent"].items():
        if not isinstance(key, str) or not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValueError("invalid state")
    for key, value in state["targets"].items():
        if not isinstance(key, str) or not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValueError("invalid state")
    if not isinstance(state.get("requests"), int) or isinstance(state.get("requests"), bool):
        raise ValueError("invalid state")


def _copy(state):
    return {
        "spent": {key: float(value) for key, value in state["spent"].items()},
        "targets": {key: float(value) for key, value in state["targets"].items()},
        "requests": state["requests"],
    }


def _remaining(state, subject):
    return round(TOTAL_BUDGET - float(state["spent"].get(subject, 0.0)), PLACES)


def _target_key(subject, sample):
    return subject + "/" + sample


def _verdict(state, rec):
    allowance = min(TIERS[rec["tier"]], _remaining(state, rec["subject"]))
    key = _target_key(rec["subject"], rec["sample"])
    codes = []
    if key in state["targets"]:
        codes.append("duplicate-target")
    if allowance <= 0:
        codes.append("budget-exhausted")
        return tuple(sorted(set(codes))), (), 0.0, 0.0
    clipped = clip_delta(rec["delta"], allowance)
    if tuple(clipped) != tuple(rec["delta"]):
        codes.append("clipped")
    return tuple(sorted(set(codes))), clipped, allowance, linf(clipped)


def screen(state, request):
    """Return the full verdict for one request against the ledger."""
    _check_state(state)
    rec = _check_request(request)
    codes, clipped, allowance, spend = _verdict(state, rec)
    blocking = tuple(code for code in codes if code != "clipped")
    return {
        "ok": not blocking,
        "codes": codes,
        "delta": clipped,
        "allowance": round(allowance, PLACES),
        "spend": round(spend, PLACES),
    }


def submit(state, raws, base):
    """Run the ordered gate over one batch and charge it atomically."""
    _check_state(state)
    _as_vector(base, "base")
    if not isinstance(raws, (list, tuple)):
        raise ValueError("invalid batch")
    parsed = []
    for item in raws:
        if isinstance(item, str):
            parsed.append(parse_request(item))
        elif isinstance(item, dict):
            parsed.append(_check_request(item))
        else:
            raise ValueError("invalid request")
    snapshot = _copy(state)
    seen = set()
    applied = []
    reports = []
    for rec in parsed:
        codes, clipped, allowance, spend = _verdict(snapshot, rec)
        key = _target_key(rec["subject"], rec["sample"])
        if key in seen:
            codes = tuple(sorted(set(codes) | {"duplicate-target"}))
        seen.add(key)
        blocking = tuple(code for code in codes if code != "clipped")
        if blocking:
            reports.append(
                {
                    "subject": rec["subject"],
                    "sample": rec["sample"],
                    "tier": rec["tier"],
                    "codes": codes,
                    "outcome": "refuse",
                    "spend": 0.0,
                }
            )
            continue
        snapshot["spent"][rec["subject"]] = round(
            float(snapshot["spent"].get(rec["subject"], 0.0)) + spend, PLACES
        )
        snapshot["targets"][key] = round(spend, PLACES)
        snapshot["requests"] += 1
        applied.append(key)
        reports.append(
            {
                "subject": rec["subject"],
                "sample": rec["sample"],
                "tier": rec["tier"],
                "codes": codes,
                "outcome": "apply",
                "spend": round(spend, PLACES),
            }
        )
    reports.sort(key=lambda row: (row["subject"], row["sample"]))
    return {
        "state": snapshot,
        "applied": tuple(sorted(applied)),
        "reports": tuple(reports),
        "codes": [] if applied else ["no-applied-requests"],
    }


def reset(state, subject):
    """Zero one subject's spend; repeating the call reports it as already done."""
    _check_state(state)
    key = _fold_subject(subject)
    if round(float(state["spent"].get(key, 0.0)), PLACES) == 0.0:
        return {"state": _copy(state), "changed": (), "codes": ("already-reset",)}
    new = _copy(state)
    new["spent"][key] = 0.0
    return {"state": new, "changed": (key,), "codes": ()}


def summary(state):
    """Report the ledger without mutating it."""
    _check_state(state)
    return {
        "subjects": len(state["spent"]),
        "spent": {key: round(float(state["spent"][key]), PLACES) for key in sorted(state["spent"])},
        "requests": state["requests"],
        "targets": len(state["targets"]),
    }