"""RobotPort over I3 on Zenoh (stage 2: simulated robot; stage 3: the robot's Zenoh-ROS 2 bridge).

The gateway sends joystick-format commands and its heartbeat, and follows the robot status to decide when a
task ends. Only the address changes between the simulator and the robot (criteria.md stage 2).
"""

from __future__ import annotations

import asyncio
import itertools
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import zenoh

from humanoid_interfaces import (
    MAJOR,
    Hello,
    JoyCommand,
    Mode,
    PolicyRequest,
    SceneSummary,
    StandPose,
    StopLevel,
    TaskResult,
    WalkVelocity,
    CommandSource,
)
from humanoid_interfaces import ros2

from .robot import Outcome, RobotStatus, scene_from_config

WALK = ros2.REQUEST[PolicyRequest.WALK]
STAND = ros2.REQUEST[PolicyRequest.STAND]


@dataclass
class LinkSettings:
    connect: str = "tcp/127.0.0.1:7447"
    heartbeat_period: float = 0.1
    status_timeout: float = 0.5     # s without robot status = link lost
    ack_timeout: float = 0.5        # s for the robot to take a command
    switch_timeout: float = 3.0     # s for a policy switch
    connect_timeout: float = 5.0
    scene: dict[str, Any] = field(default_factory=dict)


def _config(connect: str) -> zenoh.Config:
    cfg = {"mode": "peer", "scouting": {"multicast": {"enabled": False}}, "connect": {"endpoints": [connect]}}
    return zenoh.Config.from_json5(json.dumps(cfg))


class ZenohRobot:
    def __init__(self, link: LinkSettings):
        self.link = link
        self._scene = scene_from_config(link.scene)
        self._status: Optional[ros2.RobotStatus] = None
        self._status_t = 0.0
        self._switched: list[ros2.PolicySwitched] = []
        self._last_seq = 0  # continues after the robot's last_command_seq, so a restarted gateway is not taken as acked
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._changed: Optional[asyncio.Event] = None
        self._hb_task: Optional[asyncio.Task] = None
        self.spoken: list[str] = []
        self.session = zenoh.open(_config(link.connect))
        self._pub_cmd = self.session.declare_publisher(ros2.KEY_JOY_COMMAND)
        self._pub_hb = self.session.declare_publisher(ros2.KEY_GATEWAY_HEARTBEAT)
        self._pub_speech = self.session.declare_publisher(ros2.KEY_SPEECH)
        self._subs = [
            self.session.declare_subscriber(ros2.KEY_ROBOT_STATUS, self._on_status),
            self.session.declare_subscriber(ros2.KEY_POLICY_SWITCHED, self._on_switched),
        ]

    # --- zenoh callbacks (zenoh threads) ---------------------------------------

    def _on_status(self, sample: zenoh.Sample) -> None:
        try:
            st = ros2.RobotStatus.deserialize(sample.payload.to_bytes())
        except Exception:
            return
        self._status, self._status_t = st, time.monotonic()
        self._notify()

    def _on_switched(self, sample: zenoh.Sample) -> None:
        try:
            self._switched.append(ros2.PolicySwitched.deserialize(sample.payload.to_bytes()))
        except Exception:
            return
        self._notify()

    def _notify(self) -> None:
        loop = self._loop
        if loop and self._changed and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._changed.set)
            except RuntimeError:
                pass  # the loop closed between the check and the call (shutdown); a late status needs no wake-up

    # --- connection -------------------------------------------------------------

    def wait_connected(self) -> None:
        end = time.monotonic() + self.link.connect_timeout
        while self._status is None and time.monotonic() < end:
            time.sleep(0.02)

    def _ensure_loop(self) -> None:
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
            self._changed = asyncio.Event()
            # one heartbeat before the first command: the robot clears its watchdog when it takes a command and
            # would trip it again at once if this gateway's heartbeat had not arrived yet
            self._pub_hb.put(ros2.heartbeat("humanoid_llm_gateway", 0).serialize())
            self._hb_task = asyncio.create_task(self._heartbeat())

    async def _heartbeat(self) -> None:
        """Sent from the event loop on purpose: a hung gateway stops its heartbeat (robot watchdog)."""
        for n in itertools.count(1):
            self._pub_hb.put(ros2.heartbeat("humanoid_llm_gateway", n).serialize())
            await asyncio.sleep(self.link.heartbeat_period)

    def close(self) -> None:
        if self._hb_task:
            self._hb_task.cancel()
        self.session.close()

    # --- RobotPort ----------------------------------------------------------------

    def hello(self) -> Hello:
        self.wait_connected()
        if self._status is None:
            raise ConnectionError(f"no robot status on {self.link.connect}")
        return Hello(component="robot", major=self._status.major, minor=self._status.minor)

    def status(self) -> RobotStatus:
        st = self._status
        if st is None or self._stale():
            return RobotStatus(Mode.AUTONOMOUS, PolicyRequest.STAND, StopLevel.NONE, None)
        return RobotStatus(
            ros2.MODE_OF.get(st.mode, Mode.AUTONOMOUS),  # unknown mode: treat as autonomous
            ros2.REQUEST_OF.get(st.policy, PolicyRequest.STAND),
            ros2.STOP_OF.get(st.stop_level, StopLevel.EMERGENCY),  # unknown stop level: safe side
            st.battery_soc if st.battery_soc >= 0 else None,
        )

    def scene(self) -> SceneSummary:
        return self._scene

    def link_ok(self) -> bool:
        return self._status is not None and not self._stale()

    async def speak(self, text: str) -> None:
        """Send the checked sentence to the robot's speaker. Nothing answers: with no speaker on the link it is lost."""
        self.spoken.append(text)
        self._pub_speech.put(ros2.speech(text, len(self.spoken)).serialize())

    async def halt(self) -> None:
        self._ensure_loop()
        self._send(JoyCommand(source=CommandSource.GATEWAY, request=PolicyRequest.STAND, valid_for=1.0))

    async def execute(self, cmd: JoyCommand) -> Outcome:
        self._ensure_loop()
        st = self._status
        if st is None or self._stale():
            return Outcome(TaskResult.REJECTED, "robot link lost")
        req = ros2.REQUEST[cmd.request] if cmd.request else st.policy
        n_switched = len(self._switched)
        seq = self._send(cmd)
        t0 = time.monotonic()

        # 1. the robot takes the command
        out = await self._until(lambda s: s.last_command_seq >= seq, self.link.ack_timeout, "robot did not take the command",
                                acked=False)
        if out:
            return out
        # 2. policy switch
        if req != st.policy or st.switching:
            out = await self._until(lambda s: s.policy == req and not s.switching, self.link.switch_timeout,
                                    "policy switch timeout", seq=seq)
            if out:
                return out
        # 3. task goal
        if req == WALK:
            if cmd.walk == WalkVelocity():
                return Outcome(TaskResult.SUCCEEDED, "walk policy")
            limit = cmd.valid_for + self.link.switch_timeout
            out = await self._until(
                lambda s: time.monotonic() - t0 >= cmd.valid_for and s.policy == STAND and not s.switching,
                limit, "did not return to stand", seq=seq)
            return out or Outcome(TaskResult.SUCCEEDED, "duration ended, standing")
        out = await self._until(lambda s: s.pose_settled, self.link.switch_timeout, "stand pose not reached", seq=seq)
        return out or Outcome(TaskResult.SUCCEEDED, "stand pose reached")

    # --- internals ------------------------------------------------------------------

    def _send(self, cmd: JoyCommand) -> int:
        robot_seq = self._status.last_command_seq if self._status is not None else 0
        seq = self._last_seq = max(self._last_seq, robot_seq) + 1
        self._pub_cmd.put(ros2.joy_to_cdr(cmd, seq).serialize())
        return seq

    def _stale(self) -> bool:
        return time.monotonic() - self._status_t > self.link.status_timeout

    def _interrupt(self, s: ros2.RobotStatus, seq: Optional[int], acked: bool = True) -> Optional[Outcome]:
        if s.stop_level != ros2.STOP[StopLevel.NONE]:
            return Outcome(TaskResult.SAFETY_STOP, "emergency stop" if s.stop_level == 2 else "protective stop")
        if s.fallen:
            return Outcome(TaskResult.SAFETY_STOP, "fall")
        if s.mode == ros2.MODE[Mode.JOYSTICK]:
            return Outcome(TaskResult.CANCELLED, "mode change: joystick")
        if s.watchdog_tripped and acked:  # before the ack the flag may be left over; taking a command clears it
            return Outcome(TaskResult.CANCELLED, "robot watchdog: gateway heartbeat lost")
        if seq is not None and s.last_command_seq > seq:
            return Outcome(TaskResult.CANCELLED, "replaced by another command")
        return None

    async def _until(self, done: Callable[[ros2.RobotStatus], bool], timeout: float, why: str,
                     seq: Optional[int] = None, acked: bool = True) -> Optional[Outcome]:
        """None when `done` holds; otherwise the outcome that ended the wait."""
        end = time.monotonic() + timeout
        while True:
            s = self._status
            if s is None or self._stale():
                return Outcome(TaskResult.CANCELLED, "robot link lost")
            intr = self._interrupt(s, seq, acked)
            if intr:
                return intr
            if done(s):
                return None
            left = end - time.monotonic()
            if left <= 0:
                return Outcome(TaskResult.CANCELLED, f"timeout: {why}")
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), min(left, self.link.status_timeout))
            except asyncio.TimeoutError:
                pass
