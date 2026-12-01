"""Public smoke tests for the perturbation budget gate."""

from __future__ import annotations

import pytest

from advpert import apply_delta, clip_delta, linf, parse_request, reset, screen, submit, summary


def _state(spent=None, targets=None, requests=0):
    return {
        "spent": dict(spent or {}),
        "targets": dict(targets or {}),
        "requests": requests,
    }


def test_request_folding_tier_and_warnings() -> None:
    record = parse_request("  ACME-LAB | Sample-7 | STD | delta=1,-2 | delta=9 | zz=1 ")
    assert record["subject"] == "acme-lab"
    assert record["sample"] == "sample-7"
    assert record["tier"] == "std"
    assert record["delta"] == (1.0, -2.0)
    assert record["warnings"] == ["duplicate:delta", "unknown:zz"]
    with pytest.raises(ValueError):
        parse_request("acme-lab|s-1|weird|delta=1")


def test_norm_and_clipping_keep_the_direction() -> None:
    assert linf((-3.0, 2.0, 0.5)) == 3.0
    assert linf((0.0, 0.0)) == 0.0
    assert clip_delta((4.0, 1.0), 2.0) == (2.0, 0.5)
    assert clip_delta((1.0, 0.5), 2.0) == (1.0, 0.5)
    assert clip_delta((-4.0, 2.0), 2.0) == (-2.0, 1.0)
    with pytest.raises(ValueError):
        clip_delta((1.0,), 0)


def test_apply_clamps_into_the_display_range() -> None:
    assert apply_delta((250, 4, 128), (10.0, -6.0, 0.0)) == ((255.0, 0.0, 128.0), 2)
    assert apply_delta((0, 255), (0.0, 0.0)) == ((0.0, 255.0), 0)
    assert apply_delta((10,), (5.0,)) == ((15.0,), 0)
    with pytest.raises(ValueError):
        apply_delta((10,), (1.0, 2.0))


def test_screening_uses_the_tightest_of_tier_and_budget() -> None:
    state = _state()
    low = screen(state, {"subject": "acme-lab", "sample": "s-1", "tier": "low", "delta": (3.0,)})
    assert low["allowance"] == 2.0
    assert low["delta"] == (2.0,)
    assert low["codes"] == ("clipped",)
    assert low["ok"] is True
    high = screen(state, {"subject": "acme-lab", "sample": "s-2", "tier": "high", "delta": (100.0,)})
    assert high["allowance"] == 32.0
    assert high["delta"] == (32.0,)
    blocked = screen(
        _state(spent={"acme-lab": 64.0}),
        {"subject": "acme-lab", "sample": "s-3", "tier": "std", "delta": (1.0,)},
    )
    assert blocked["ok"] is False
    assert blocked["codes"] == ("budget-exhausted",)
    assert blocked["delta"] == ()


def test_submit_charges_what_was_applied_and_is_atomic() -> None:
    state = _state()
    batch = ["acme-lab|s-1|low|delta=4,1", "acme-lab|s-2|low|delta=0.5,0"]
    with pytest.raises(ValueError):
        submit(state, batch + ["oops"], (100, 100))
    assert state == _state()
    result = submit(state, batch, (100, 100))
    assert result["applied"] == ("acme-lab/s-1", "acme-lab/s-2")
    assert result["state"]["spent"] == {"acme-lab": 2.5}
    assert result["state"]["requests"] == 2
    assert result["codes"] == []
    assert state == _state()
    again = reset(result["state"], "ACME-LAB")
    assert again["changed"] == ("acme-lab",)
    assert again["state"]["spent"] == {"acme-lab": 0.0}
    repeat = reset(again["state"], "acme-lab")
    assert repeat["codes"] == ("already-reset",)
    assert repeat["changed"] == ()
    assert summary(again["state"]) == {
        "subjects": 1,
        "spent": {"acme-lab": 0.0},
        "requests": 2,
        "targets": 2,
    }