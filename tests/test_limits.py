"""Limits come from the robot config file; boundary values pass, just-over values are clipped."""

import pytest

from humanoid_llm_gateway.checks import ArgumentError, clamp

EPS = 1e-3


def test_limits_equal_robot_config(settings, robot_yaml):
    olaf = robot_yaml["olaf"]
    assert [list(r) for r in settings.limits.walk] == olaf["walk_command_range"]
    assert [list(r) for r in settings.limits.stand] == olaf["stand_command_range"]


@pytest.mark.parametrize("axis", [0, 1, 2])
async def test_walk_axis_boundaries(gw, settings, axis):
    lo, hi = settings.limits.walk[axis]
    names = ("vx", "vy", "wz")
    for value, expect, clipped in ((hi, hi, False), (hi + EPS, hi, True), (lo, lo, False), (lo - EPS, lo, True)):
        v = [0.0, 0.0, 0.0]
        v[axis] = value
        r = await gw.walk(*v, duration=1.0)
        assert r["status"] == "started"
        assert r["sent"][names[axis]] == pytest.approx(expect)
        assert (names[axis] in r["clipped"]) is clipped
    await gw.stop()


@pytest.mark.parametrize("axis", [0, 1, 2, 3])
async def test_stand_axis_boundaries(gw, settings, axis):
    lo, hi = settings.limits.stand[axis]
    names = ("dz", "roll", "pitch", "yaw")
    for value, expect, clipped in ((hi, hi, False), (hi + EPS, hi, True), (lo, lo, False), (lo - EPS, lo, True)):
        v = [0.0] * 4
        v[axis] = value
        r = await gw.set_stand_pose(*v)
        assert r["sent"][names[axis]] == pytest.approx(expect)
        assert (names[axis] in r["clipped"]) is clipped


async def test_duration_clipped_to_max_motion_time(gw, settings):
    r = await gw.walk(0.1, 0, 0, duration=settings.max_motion_time + 100)
    assert r["clipped"]["duration"] == settings.max_motion_time
    await gw.stop()


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), "fast", None, True])
async def test_malformed_values_rejected_with_task_id(gw, bad):
    r = await gw.walk(bad, 0, 0, 1.0)
    assert r["task_id"] and r["result"] == "rejected"


@pytest.mark.parametrize("dur", [0, -1])
async def test_non_positive_duration_rejected(gw, dur):
    r = await gw.walk(0.1, 0, 0, dur)
    assert r["result"] == "rejected"


async def test_unknown_policy_rejected(gw):
    r = await gw.switch_policy("fly")
    assert r["result"] == "rejected"
    r = await gw.switch_policy("estop")  # the LLM never gets the hard stop
    assert r["result"] == "rejected"


def test_clamp_direct():
    assert clamp(5, 0, 1, "x") == (1.0, True)
    with pytest.raises(ArgumentError):
        clamp("1", 0, 1, "x")
