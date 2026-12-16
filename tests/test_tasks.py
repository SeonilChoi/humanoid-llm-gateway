"""Task contract (interfaces.md ch.1) and safety rules with the mock robot."""

import asyncio

import pytest

from humanoid_interfaces import MAJOR, Mode, PolicyRequest, StopLevel
from humanoid_llm_gateway.audit import AuditLog, REQUIRED_FIELDS
from humanoid_llm_gateway.gateway import Gateway, IncompatibleVersion
from humanoid_llm_gateway.robot import MockRobot

from .conftest import audit_records


async def test_walk_ends_standing_with_end_event(gw, robot):
    r = await gw.walk(0.1, 0, 0, duration=1.0)
    end = await gw.wait_for_task(r["task_id"], timeout=5)
    assert end["status"] == "ended" and end["result"] == "succeeded"
    assert robot.policy == PolicyRequest.STAND and robot.walk.vx == 0.0


async def test_same_request_id_same_task(gw):
    a = await gw.walk(0.1, 0, 0, 1.0, request_id="req-1")
    b = await gw.walk(0.1, 0, 0, 1.0, request_id="req-1")
    assert a["task_id"] == b["task_id"]
    r1 = await gw.walk("bad", 0, 0, 1.0, request_id="req-2")
    r2 = await gw.walk("bad", 0, 0, 1.0, request_id="req-2")
    assert r1["task_id"] == r2["task_id"] and r1["result"] == "rejected"


async def test_cancel_results(gw):
    assert (await gw.cancel("nope"))["cancel"] == "unknown"
    r = await gw.walk(0.1, 0, 0, duration=5.0)
    assert (await gw.cancel(r["task_id"]))["cancel"] == "accepted"
    end = await gw.wait_for_task(r["task_id"], timeout=5)
    assert end["result"] == "cancelled"
    assert (await gw.cancel(r["task_id"]))["cancel"] == "already_terminal"


async def test_wait_returns_running_at_max_wait(gw, settings):
    r = await gw.walk(0.1, 0, 0, duration=settings.max_motion_time)
    w = await gw.wait_for_task(r["task_id"], timeout=0.05)
    assert w["status"] == "running" and "seq" in w
    await gw.stop()


async def test_wait_timeout_capped(gw, settings):
    gw.s = settings.__class__(**{**settings.__dict__, "max_wait": 0.05})
    r = await gw.walk(0.1, 0, 0, duration=settings.max_motion_time)
    w = await gw.wait_for_task(r["task_id"], timeout=1000)
    assert w["status"] == "running"
    await gw.stop()


async def test_wait_unknown_task(gw):
    assert (await gw.wait_for_task("missing", 0.01))["status"] == "unknown"


async def test_new_moving_task_replaces_running(gw):
    a = await gw.walk(0.1, 0, 0, duration=5.0)
    b = await gw.walk(0.0, 0, 0.2, duration=1.0)
    ea = await gw.wait_for_task(a["task_id"], 5)
    assert ea["result"] == "cancelled" and "replaced" in ea["reason"]
    eb = await gw.wait_for_task(b["task_id"], 5)
    assert eb["result"] == "succeeded"


async def test_stop_cancels_and_stands(gw, robot):
    a = await gw.walk(0.1, 0, 0, duration=5.0)
    s = await gw.stop()
    ea = await gw.wait_for_task(a["task_id"], 5)
    es = await gw.wait_for_task(s["task_id"], 5)
    assert ea["result"] == "cancelled" and es["result"] == "succeeded"
    assert robot.policy == PolicyRequest.STAND and robot.walk.vx == 0.0


async def test_emergency_stop_rejects_everything_and_nothing_moves(gw, robot):
    a = await gw.walk(0.1, 0, 0, duration=5.0)
    await asyncio.sleep(0.02)
    robot.set_stop(StopLevel.EMERGENCY)
    ea = await gw.wait_for_task(a["task_id"], 5)
    assert ea["result"] == "safety_stop"
    n = len(robot.motion_log)
    state = (robot.policy, robot.walk, robot.stand)
    for call in (gw.walk(0.1, 0, 0, 1.0), gw.set_stand_pose(0.01, 0, 0, 0), gw.switch_policy("walk")):
        r = await call
        assert r["result"] == "rejected" and "emergency" in r["reason"]
    await gw.stop()
    await asyncio.sleep(0.05)
    assert (robot.policy, robot.walk, robot.stand) == state
    assert all(m.walk.vx == 0.0 for m in robot.motion_log[n:])


async def test_joystick_mode_wins(gw, robot):
    a = await gw.walk(0.1, 0, 0, duration=5.0)
    await asyncio.sleep(0.02)
    robot.set_mode(Mode.JOYSTICK)
    ea = await gw.wait_for_task(a["task_id"], 5)
    assert ea["result"] == "cancelled"
    r = await gw.walk(0.1, 0, 0, 1.0)
    assert r["result"] == "rejected" and "joystick" in r["reason"]


async def test_rate_limit(gw, settings):
    gw.s = settings.__class__(**{**settings.__dict__, "rate_calls": 3})
    results = [await gw.set_stand_pose(0, 0, 0, 0) for _ in range(4)]
    assert results[-1]["result"] == "rejected" and results[-1]["reason"] == "rate limit"
    s = await gw.stop()  # stopping is never rate limited
    assert s["status"] == "started"


async def test_moving_task_timeout(settings, tmp_path):
    class Hanging(MockRobot):
        async def execute(self, cmd):
            await asyncio.sleep(100)

    s = settings.__class__(**{**settings.__dict__, "max_motion_time": 0.05, "motion_margin": 0.05})
    g = Gateway(s, Hanging({"time_scale": 0.01}), AuditLog(tmp_path, s.model_id))
    g.connect()
    r = await g.walk(0.1, 0, 0, 1.0)
    e = await g.wait_for_task(r["task_id"], 5)
    assert e["result"] == "cancelled" and "timeout" in e["reason"]


def test_major_version_mismatch_refuses(settings, tmp_path):
    g = Gateway(settings, MockRobot({}, major=MAJOR + 1), AuditLog(tmp_path, settings.model_id))
    with pytest.raises(IncompatibleVersion):
        g.connect()


async def test_end_event_exactly_once_and_seq_increases(gw):
    r = await gw.walk(0.1, 0, 0, 1.0)
    e1 = await gw.wait_for_task(r["task_id"], 5)
    e2 = await gw.wait_for_task(r["task_id"], 5)
    assert e1 == e2 and e1["seq"] > r["seq"]
    ends = [a for a in audit_records(gw.s) if a["task_id"] == r["task_id"] and a["decision"] == "end"]
    assert len(ends) == 1


async def test_every_call_is_audited(gw):
    await gw.walk(1.0, 0, 0, 1.0)
    await gw.walk("x", 0, 0, 1.0)
    await gw.say("hello")
    s = await gw.stop()
    await gw.wait_for_task(s["task_id"], 1)
    await gw.cancel("missing")
    gw.get_status()
    await asyncio.sleep(0.05)
    recs = audit_records(gw.s)
    assert {"walk", "say", "stop", "wait_for_task", "cancel", "get_status"} <= {r["tool"] for r in recs}
    for r in recs:
        assert set(REQUIRED_FIELDS) <= set(r)
        assert r["source"] == "claude" and r["model_id"] == gw.s.model_id
    decisions = {r["decision"] for r in recs}
    assert {"clipped", "rejected", "pass", "end"} <= decisions
