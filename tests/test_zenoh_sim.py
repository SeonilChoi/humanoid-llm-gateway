"""Gateway over I3/Zenoh against the simulated robot (humanoid-sim/source/humanoid_sim_link, kinematic backend).

Skipped when humanoid_sim_link is not installed: `uv pip install -e ../humanoid-sim/source/humanoid_sim_link`.
"""

import asyncio
import itertools

import pytest

sim = pytest.importorskip("humanoid_sim_link.server")
from humanoid_sim_link.backend import KinematicBackend  # noqa: E402

from humanoid_interfaces import Mode, StopLevel, ros2  # noqa: E402
from humanoid_llm_gateway.audit import AuditLog  # noqa: E402
from humanoid_llm_gateway.gateway import Gateway  # noqa: E402
from humanoid_llm_gateway.robot_zenoh import LinkSettings, ZenohRobot  # noqa: E402

PORTS = itertools.count(17451)


@pytest.fixture
def link():
    port = next(PORTS)
    server = sim.RobotLinkServer(KinematicBackend(switch_time=0.2, tau=0.1), listen=f"tcp/127.0.0.1:{port}",
                                 watchdog_timeout=0.3).start()
    robot = ZenohRobot(LinkSettings(connect=f"tcp/127.0.0.1:{port}", switch_timeout=2.0))
    yield server, robot
    robot.close()
    server.close()


@pytest.fixture
def zgw(settings, link, tmp_path):
    server, robot = link
    g = Gateway(settings, robot, AuditLog(tmp_path, settings.model_id))
    g.connect()
    return g, server, robot


async def test_walk_through_sim_and_back_to_stand(zgw):
    g, server, robot = zgw
    r = await g.walk(0.1, 0.0, 0.0, duration=1.0)
    await asyncio.sleep(0.8)
    st = server.state
    assert st.policy == 1 and abs(st.meas[0] - 0.1) < 0.01  # command error < 1 % once tracked
    e = await g.wait_for_task(r["task_id"], 5)
    assert e["result"] == "succeeded", e
    await asyncio.sleep(0.5)
    assert server.state.policy == 2 and server.state.meas[0] == pytest.approx(0.0, abs=1e-3)


async def test_command_values_arrive_exactly(zgw):
    g, server, _ = zgw
    await g.walk(0.123, -0.05, 0.3, duration=2.0)
    await asyncio.sleep(0.3)
    assert server.arbiter.target.walk == pytest.approx((0.123, -0.05, 0.3))
    await g.stop()


async def test_stand_pose(zgw):
    g, server, _ = zgw
    r = await g.set_stand_pose(-0.01, 0.0, 0.05, 0.0)
    e = await g.wait_for_task(r["task_id"], 5)
    assert e["result"] == "succeeded" and server.state.pose_settled


async def test_emergency_stop_in_sim(zgw):
    g, server, _ = zgw
    r = await g.walk(0.1, 0, 0, duration=5.0)
    await asyncio.sleep(0.4)
    server.set_stop(StopLevel.EMERGENCY)
    e = await g.wait_for_task(r["task_id"], 5)
    assert e["result"] == "safety_stop"
    r2 = await g.walk(0.1, 0, 0, 1.0)
    assert r2["result"] == "rejected"
    assert server.state.meas == (0.0, 0.0, 0.0)


async def test_joystick_mode_in_sim(zgw):
    g, server, _ = zgw
    r = await g.walk(0.1, 0, 0, duration=5.0)
    await asyncio.sleep(0.4)
    server.set_mode(Mode.JOYSTICK)
    e = await g.wait_for_task(r["task_id"], 5)
    assert e["result"] == "cancelled" and "joystick" in e["reason"]


async def test_cancel_stops_in_sim(zgw):
    g, server, _ = zgw
    r = await g.walk(0.1, 0, 0, duration=5.0)
    await asyncio.sleep(0.5)
    await g.cancel(r["task_id"])
    e = await g.wait_for_task(r["task_id"], 5)
    assert e["result"] == "cancelled"
    await asyncio.sleep(0.6)
    assert server.state.policy == 2


async def test_watchdog_when_gateway_heartbeat_stops(zgw):
    g, server, robot = zgw
    await g.walk(0.1, 0, 0, duration=5.0)
    await asyncio.sleep(0.5)
    assert server.state.policy == 1
    robot._hb_task.cancel()  # the gateway stops (hung or killed)
    t0 = asyncio.get_running_loop().time()
    while not server.arbiter.watchdog_tripped:
        await asyncio.sleep(0.01)
    assert asyncio.get_running_loop().time() - t0 < 0.5
    assert server.arbiter.target.walk == (0.0, 0.0, 0.0) and server.arbiter.target.policy == 2


async def test_restarted_gateway_after_watchdog(settings, link, tmp_path):
    """A new gateway process must not take the robot's old command seq and watchdog flag as its own."""
    server, first = link
    g1 = Gateway(settings, first, AuditLog(tmp_path / "a", settings.model_id))
    g1.connect()
    for _ in range(3):
        r = await g1.set_stand_pose(0.0, 0.0, 0.0, 0.0)
        assert (await g1.wait_for_task(r["task_id"], 5))["result"] == "succeeded"
    first._hb_task.cancel()
    first.close()
    while not server.arbiter.watchdog_tripped:
        await asyncio.sleep(0.01)
    second = ZenohRobot(LinkSettings(connect=first.link.connect, switch_timeout=2.0))
    try:
        g2 = Gateway(settings, second, AuditLog(tmp_path / "b", settings.model_id))
        g2.connect()
        r = await g2.set_stand_pose(-0.01, 0.0, 0.0, 0.0)
        e = await g2.wait_for_task(r["task_id"], 5)
        assert e["result"] == "succeeded", e
        assert not server.arbiter.watchdog_tripped
    finally:
        second.close()


async def test_say_reaches_a_speaker_on_the_link(zgw):
    """A speaker is a client of the robot's link, like the speech program on the robot."""
    import json

    import zenoh

    g, server, _ = zgw
    cfg = {"mode": "client", "scouting": {"multicast": {"enabled": False}}, "connect": {"endpoints": [server.listen]}}
    speaker = zenoh.open(zenoh.Config.from_json5(json.dumps(cfg)))
    heard = []
    sub = speaker.declare_subscriber(ros2.KEY_SPEECH, lambda s: heard.append(ros2.Speech.deserialize(s.payload.to_bytes())))
    await asyncio.sleep(0.5)
    r = await g.say("hello")
    await asyncio.sleep(0.5)
    sub.undeclare()
    speaker.close()
    assert r["result"] == "succeeded" and [m.text for m in heard] == ["hello"]
    rejected = await g.say("x" * 1000)
    assert rejected["result"] == "rejected" and len(heard) == 1
