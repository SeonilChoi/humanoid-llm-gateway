"""Robot side of the gateway. Stage 1: an in-process mock robot behind the RobotPort adapter.

Stage 3 replaces MockRobot with an adapter that sends the same JoyCommand over the robot link.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol

from humanoid_interfaces import (
    RESERVED_POLICIES,
    Hello,
    JoyCommand,
    Mode,
    Person,
    PolicyRequest,
    Recognition,
    SceneSummary,
    StandPose,
    StopLevel,
    TaskResult,
    WalkVelocity,
)


@dataclass(frozen=True)
class Outcome:
    result: TaskResult
    reason: str = ""


@dataclass(frozen=True)
class RobotStatus:
    mode: Mode
    policy: PolicyRequest
    stop_level: StopLevel
    battery_soc: Optional[float]


class RobotPort(Protocol):
    def hello(self) -> Hello: ...
    def status(self) -> RobotStatus: ...
    def scene(self) -> SceneSummary: ...
    async def execute(self, cmd: JoyCommand) -> Outcome: ...
    async def halt(self) -> None: ...
    async def speak(self, text: str) -> None: ...


class _Interrupted(Exception):
    def __init__(self, outcome: Outcome):
        self.outcome = outcome


@dataclass
class MotionRecord:
    t: float
    policy: PolicyRequest
    walk: WalkVelocity
    stand: StandPose
    stop_level: StopLevel


def scene_from_config(cfg: dict[str, Any]) -> SceneSummary:
    people = tuple(
        Person(
            track_id=str(p["track_id"]),
            recognition=Recognition(p["recognition"]),
            name=p.get("name"),
            distance=float(p["distance"]),
            bearing=float(p["bearing"]),
        )
        for p in cfg.get("people") or ()
    )
    return SceneSummary(people=people, conversation_partner=cfg.get("conversation_partner"))


class MockRobot:
    """Follows the controller's rules closely enough to test the gateway.

    - Continuous values expire after `valid_for`; walking then returns to stand.
    - Emergency / protective stop: nothing moves, running commands end with safety_stop.
    - Joystick mode: commands from the gateway are rejected (the real joystick wins).
    """

    def __init__(self, cfg: Optional[dict[str, Any]] = None, major: Optional[int] = None):
        cfg = cfg or {}
        self.time_scale = float(cfg.get("time_scale", 1.0))
        self.switch_time = float(cfg.get("switch_time", 0.5))
        self.pose_time = float(cfg.get("pose_time", 0.5))
        self.mode = Mode(cfg.get("mode", "autonomous"))
        self.stop_level = StopLevel.NONE
        self.battery_soc: Optional[float] = cfg.get("battery_soc", 0.8)
        self._scene = scene_from_config(cfg.get("scene") or {})
        self._major = major
        self.policy = PolicyRequest.STAND
        self.walk = WalkVelocity()
        self.stand = StandPose()
        self.received: list[JoyCommand] = []
        self.spoken: list[str] = []
        self.motion_log: list[MotionRecord] = []
        self._waiters: set[asyncio.Future] = set()
        self._expiry: Optional[asyncio.Task] = None
        self._record()

    # --- RobotPort -----------------------------------------------------------

    def hello(self) -> Hello:
        return Hello(component="mock_robot") if self._major is None else Hello(
            component="mock_robot", major=self._major
        )

    def status(self) -> RobotStatus:
        return RobotStatus(self.mode, self.policy, self.stop_level, self.battery_soc)

    def scene(self) -> SceneSummary:
        return self._scene

    async def execute(self, cmd: JoyCommand) -> Outcome:
        self.received.append(cmd)
        blocked = self._blocked()
        if blocked:
            return blocked
        req = cmd.request or self.policy
        if req == PolicyRequest.ESTOP or req in RESERVED_POLICIES:
            return Outcome(TaskResult.REJECTED, f"unsupported request: {req.value}")
        try:
            self._cancel_expiry()
            if req != self.policy:
                await self._wait(self.switch_time)
                self._set(policy=req)
            if req == PolicyRequest.WALK:
                self._set(walk=cmd.walk)
                done = asyncio.get_running_loop().create_future()
                self._expiry = asyncio.create_task(self._expire_walk(cmd.valid_for, done))
                if cmd.walk == WalkVelocity():
                    return Outcome(TaskResult.SUCCEEDED, "walk policy")
                await self._race(done)
                return Outcome(TaskResult.SUCCEEDED, "duration ended, standing")
            await self._wait(self.pose_time)
            self._set(stand=cmd.stand)
            self._expiry = asyncio.create_task(self._expire_pose(cmd.valid_for))
            return Outcome(TaskResult.SUCCEEDED, "stand pose reached")
        except _Interrupted as e:
            return e.outcome

    async def halt(self) -> None:
        """Stop moving: zero velocity, back to stand. Never moves the robot during a stop."""
        self._cancel_expiry()
        if self.stop_level != StopLevel.NONE:
            return
        self._set(walk=WalkVelocity())
        if self.policy == PolicyRequest.WALK:
            await asyncio.sleep(self.switch_time * self.time_scale)
            if self.stop_level == StopLevel.NONE:
                self._set(policy=PolicyRequest.STAND)

    async def speak(self, text: str) -> None:
        self.spoken.append(text)

    # --- test hooks: what the controller / safety layer would do ------------

    def set_stop(self, level: StopLevel) -> None:
        self.stop_level = level
        if level != StopLevel.NONE:
            self._cancel_expiry()
            self.walk = WalkVelocity()
            self._interrupt(Outcome(TaskResult.SAFETY_STOP, "emergency stop" if level == StopLevel.EMERGENCY else "protective stop"))
        self._record()

    def set_mode(self, mode: Mode) -> None:
        self.mode = mode
        if mode == Mode.JOYSTICK:
            self._cancel_expiry()
            self._interrupt(Outcome(TaskResult.CANCELLED, "mode change: joystick"))
        self._record()

    # --- internals -----------------------------------------------------------

    def _blocked(self) -> Optional[Outcome]:
        if self.stop_level == StopLevel.EMERGENCY:
            return Outcome(TaskResult.REJECTED, "emergency stop")
        if self.stop_level == StopLevel.PROTECTIVE:
            return Outcome(TaskResult.REJECTED, "protective stop")
        if self.mode == Mode.JOYSTICK:
            return Outcome(TaskResult.REJECTED, "joystick mode")
        return None

    def _set(self, **kw: Any) -> None:
        if self.stop_level != StopLevel.NONE or self.mode == Mode.JOYSTICK:
            return  # nothing moves the robot during a stop or in joystick mode
        for k, v in kw.items():
            setattr(self, k, v)
        self._record()

    def _record(self) -> None:
        self.motion_log.append(MotionRecord(time.monotonic(), self.policy, self.walk, self.stand, self.stop_level))

    def _interrupt(self, outcome: Outcome) -> None:
        for f in list(self._waiters):
            if not f.done():
                f.set_result(outcome)

    async def _race(self, fut: asyncio.Future) -> None:
        intr = asyncio.get_running_loop().create_future()
        self._waiters.add(intr)
        try:
            done, _ = await asyncio.wait({fut, intr}, return_when=asyncio.FIRST_COMPLETED)
            if intr in done:
                raise _Interrupted(intr.result())
        finally:
            self._waiters.discard(intr)

    async def _wait(self, seconds: float) -> None:
        sleeper = asyncio.ensure_future(asyncio.sleep(seconds * self.time_scale))
        try:
            await self._race(sleeper)
        finally:
            sleeper.cancel()

    def _cancel_expiry(self) -> None:
        if self._expiry and not self._expiry.done():
            self._expiry.cancel()
        self._expiry = None

    async def _expire_walk(self, valid_for: float, done: asyncio.Future) -> None:
        try:
            await asyncio.sleep(valid_for * self.time_scale)
            self._set(walk=WalkVelocity())
            await asyncio.sleep(self.switch_time * self.time_scale)
            self._set(policy=PolicyRequest.STAND)
            if not done.done():
                done.set_result(None)
        except asyncio.CancelledError:
            if not done.done():
                done.cancel()
            raise

    async def _expire_pose(self, valid_for: float) -> None:
        await asyncio.sleep(valid_for * self.time_scale)
        self._set(stand=StandPose())
