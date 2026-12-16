"""Gateway core: tool handlers, task contract, checks and audit (interfaces.md ch.1, I1).

Independent of MCP so it can be tested directly. server.py wraps it as MCP tools.

Task contract:
- The gateway makes a request id per tool call; the same request id returns the same task id.
- A rejected request still gets a task id and a `rejected` end event.
- Out-of-range numbers are clipped and the clipped values are returned; malformed arguments are rejected.
- The body runs one moving task at a time; a new moving task replaces the running one (`cancelled`).
- Stopping (`stop`, `cancel`) is always accepted, never rate limited.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional

from humanoid_interfaces import (
    MAJOR,
    CancelResult,
    CommandSource,
    JoyCommand,
    Link,
    PolicyRequest,
    StandPose,
    TaskResult,
    TaskSource,
    WalkVelocity,
    is_compatible,
)

from .audit import AuditLog
from .checks import ArgumentError, SayChecker, clamp
from .config import Settings
from .robot import Outcome, RobotPort

MOVING_TOOLS = ("walk", "set_stand_pose", "switch_policy")
RATE_LIMITED = MOVING_TOOLS + ("say",)


class IncompatibleVersion(RuntimeError):
    pass


@dataclass
class Task:
    task_id: str
    tool: str
    request_id: str
    source: TaskSource = TaskSource.CLAUDE
    start_seq: int = 0
    end: Optional[dict[str, Any]] = None
    done: asyncio.Event = field(default_factory=asyncio.Event)
    runner: Optional[asyncio.Task] = None
    cancel_reason: str = ""
    halt_on_cancel: bool = True


class Gateway:
    def __init__(self, settings: Settings, robot: RobotPort, audit: AuditLog):
        self.s = settings
        self.robot = robot
        self.audit = audit
        self.say_checker = SayChecker(
            settings.say_max_length, settings.banned_words, settings.safety_patterns, settings.registered_people
        )
        self.tasks: dict[str, Task] = {}
        self.responses: dict[str, dict[str, Any]] = {}  # request id -> first response
        self.active: Optional[Task] = None  # moving task holding the body
        self.seq = 0
        self.calls: deque[float] = deque()
        self.connected = False

    # --- connection ----------------------------------------------------------

    def connect(self) -> None:
        hello = self.robot.hello()
        if not is_compatible(hello.major):
            raise IncompatibleVersion(f"robot message major {hello.major} != gateway {MAJOR}")
        self.connected = True

    # --- tools ---------------------------------------------------------------

    async def walk(self, vx: Any, vy: Any, wz: Any, duration: Any, request_id: Optional[str] = None) -> dict:
        args = {"vx": vx, "vy": vy, "wz": wz, "duration": duration}

        def build() -> tuple[JoyCommand, dict, dict]:
            (lx, ly, lz) = self.s.limits.walk
            sent, clipped = {}, {}
            for (name, val), (lo, hi) in zip((("vx", vx), ("vy", vy), ("wz", wz)), (lx, ly, lz)):
                sent[name], c = clamp(val, lo, hi, name)
                if c:
                    clipped[name] = sent[name]
            sent["duration"], c = clamp(duration, 0.0, self.s.max_motion_time, "duration")
            if sent["duration"] <= 0.0:
                raise ArgumentError("duration: must be > 0")
            if c:
                clipped["duration"] = sent["duration"]
            cmd = JoyCommand(
                source=CommandSource.GATEWAY,
                walk=WalkVelocity(vx=sent["vx"], vy=sent["vy"], wz=sent["wz"]),
                request=PolicyRequest.WALK,
                valid_for=sent["duration"],
            )
            return cmd, sent, clipped

        return await self._moving("walk", args, build, request_id)

    async def set_stand_pose(self, dz: Any, roll: Any, pitch: Any, yaw: Any, request_id: Optional[str] = None) -> dict:
        args = {"dz": dz, "roll": roll, "pitch": pitch, "yaw": yaw}

        def build() -> tuple[JoyCommand, dict, dict]:
            sent, clipped = {}, {}
            for (name, val), (lo, hi) in zip(args.items(), self.s.limits.stand):
                sent[name], c = clamp(val, lo, hi, name)
                if c:
                    clipped[name] = sent[name]
            cmd = JoyCommand(
                source=CommandSource.GATEWAY,
                stand=StandPose(**sent),
                request=PolicyRequest.STAND,
                valid_for=self.s.pose_hold_time,
            )
            return cmd, sent, clipped

        return await self._moving("set_stand_pose", args, build, request_id)

    async def switch_policy(self, policy: Any, request_id: Optional[str] = None) -> dict:
        args = {"policy": policy}

        def build() -> tuple[JoyCommand, dict, dict]:
            if policy not in (PolicyRequest.WALK.value, PolicyRequest.STAND.value):
                raise ArgumentError("policy: must be 'walk' or 'stand'")
            cmd = JoyCommand(
                source=CommandSource.GATEWAY,
                request=PolicyRequest(policy),
                valid_for=self.s.max_motion_time,
            )
            return cmd, {"policy": policy}, {}

        return await self._moving("switch_policy", args, build, request_id)

    async def stop(self, request_id: Optional[str] = None) -> dict:
        rid = request_id or self._rid()
        if rid in self.responses:
            return self.responses[rid]
        task = self._new_task("stop", rid)
        if self.active:
            self._cancel_task(self.active, "stop requested", halt=False)  # the stop task halts
        resp = self._started(task, {})
        self._log("stop", rid, task.task_id, {}, {}, "pass", "")
        task.runner = asyncio.create_task(self._run_stop(task))
        return self._remember(rid, resp)

    async def say(self, text: Any, request_id: Optional[str] = None) -> dict:
        rid = request_id or self._rid()
        if rid in self.responses:
            return self.responses[rid]
        task = self._new_task("say", rid)
        if not self._rate_ok():
            return self._remember(rid, self._reject(task, "say", {"text": text}, "rate limit"))
        verdict = self.say_checker.check(text, self.robot.scene())
        if not verdict.ok:
            return self._remember(rid, self._reject(task, "say", {"text": text}, verdict.reason))
        self._started(task, {})
        await self.robot.speak(text)
        self._log("say", rid, task.task_id, {"text": text}, {"text": text}, "pass", "")
        self._finish(task, Outcome(TaskResult.SUCCEEDED, "spoken"))
        return self._remember(rid, {"task_id": task.task_id, "status": "ended", **task.end})

    async def wait_for_task(self, task_id: str, timeout: Optional[float] = None) -> dict:
        wait = self.s.max_wait if timeout is None else max(0.0, min(float(timeout), self.s.max_wait))
        task = self.tasks.get(task_id)
        args = {"task_id": task_id, "timeout": timeout}
        if task is None:
            self._log("wait_for_task", self._rid(), task_id, args, {"timeout": wait}, "unknown", "")
            return {"task_id": task_id, "status": "unknown"}
        self._log("wait_for_task", self._rid(), task_id, args, {"timeout": wait}, "pass", "")
        try:
            await asyncio.wait_for(task.done.wait(), wait)
        except asyncio.TimeoutError:
            return {"task_id": task_id, "status": "running", "seq": self.seq}
        return {"task_id": task_id, "status": "ended", **task.end}

    async def cancel(self, task_id: str) -> dict:
        task = self.tasks.get(task_id)
        if task is None:
            result = CancelResult.UNKNOWN
        elif task.end is not None:
            result = CancelResult.ALREADY_TERMINAL
        else:
            self._cancel_task(task, "cancelled by Claude")
            result = CancelResult.ACCEPTED
        self._log("cancel", self._rid(), task_id, {"task_id": task_id}, None, result.value, "")
        return {"task_id": task_id, "cancel": result.value}

    def get_status(self) -> dict:
        self._log("get_status", self._rid(), None, {}, None, "pass", "", input_tags=["robot_status", "scene_summary"])
        st = self.robot.status()
        return {
            "robot": self.s.robot_name,
            "mode": st.mode.value,
            "policy": st.policy.value,
            "stop_level": st.stop_level.value,
            "link": Link.OK.value if self.connected and getattr(self.robot, "link_ok", lambda: True)()
            else Link.LOCAL_LOST.value,
            "battery_soc": st.battery_soc,
            "active_task": self.active.task_id if self.active else None,
            "scene": self.robot.scene().model_dump(mode="json"),
            "seq": self.seq,
        }

    # --- internals -----------------------------------------------------------

    async def _moving(self, tool: str, args: dict, build, request_id: Optional[str]) -> dict:
        rid = request_id or self._rid()
        if rid in self.responses:
            return self.responses[rid]
        task = self._new_task(tool, rid)
        if not self._rate_ok():
            return self._remember(rid, self._reject(task, tool, args, "rate limit"))
        try:
            cmd, sent, clipped = build()
        except ArgumentError as e:
            return self._remember(rid, self._reject(task, tool, args, f"invalid argument: {e}"))
        blocked = self._precheck()
        if blocked:
            return self._remember(rid, self._reject(task, tool, args, blocked, sent))
        if self.active:
            self._cancel_task(self.active, "replaced by a new request", halt=False)
        self.active = task
        resp = self._started(task, {"sent": sent, "clipped": clipped})
        self._log(tool, rid, task.task_id, args, sent, "clipped" if clipped else "pass", "")
        task.runner = asyncio.create_task(self._run(task, cmd))
        task.runner.add_done_callback(lambda _t: self._finish_if_open(task))
        return self._remember(rid, resp)

    def _precheck(self) -> str:
        st = self.robot.status()
        if st.stop_level.value != "none":
            return f"{st.stop_level.value} stop"
        if st.mode.value == "joystick":
            return "joystick mode"
        return ""

    async def _run(self, task: Task, cmd: JoyCommand) -> None:
        limit = self.s.max_motion_time + self.s.motion_margin
        try:
            outcome = await asyncio.wait_for(self.robot.execute(cmd), limit)
        except asyncio.TimeoutError:
            await self.robot.halt()
            outcome = Outcome(TaskResult.CANCELLED, "timeout: max motion time")
        except asyncio.CancelledError:
            if task.halt_on_cancel:
                await self.robot.halt()
            outcome = Outcome(TaskResult.CANCELLED, task.cancel_reason or "cancelled")
        self._finish(task, outcome)

    async def _run_stop(self, task: Task) -> None:
        await self.robot.halt()
        st = self.robot.status()
        reason = "standing" if st.stop_level.value == "none" else f"robot in {st.stop_level.value} stop"
        self._finish(task, Outcome(TaskResult.SUCCEEDED, reason))

    def _cancel_task(self, task: Task, reason: str, halt: bool = True) -> None:
        task.cancel_reason = reason
        task.halt_on_cancel = halt
        if task.runner and not task.runner.done():
            task.runner.cancel()
        else:
            self._finish(task, Outcome(TaskResult.CANCELLED, reason))

    def _new_task(self, tool: str, rid: str) -> Task:
        task = Task(task_id=f"t-{uuid.uuid4().hex[:12]}", tool=tool, request_id=rid)
        self.tasks[task.task_id] = task
        return task

    def _started(self, task: Task, extra: dict) -> dict:
        self.seq += 1
        task.start_seq = self.seq
        return {"task_id": task.task_id, "status": "started", "seq": self.seq, **extra}

    def _finish(self, task: Task, outcome: Outcome) -> None:
        if task.end is not None:
            return  # an end event is sent exactly once
        self.seq += 1
        task.end = {
            "result": outcome.result.value,
            "reason": outcome.reason,
            "source": task.source.value,
            "seq": self.seq,
        }
        if self.active is task:
            self.active = None
        task.done.set()
        self._log(task.tool, task.request_id, task.task_id, None, None, "end", outcome.reason,
                  result=outcome.result.value)

    def _finish_if_open(self, task: Task) -> None:
        """A runner cancelled before it started never ran its own finish."""
        if task.end is None:
            self._finish(task, Outcome(TaskResult.CANCELLED, task.cancel_reason or "cancelled"))

    def _reject(self, task: Task, tool: str, args: dict, reason: str, sent: Optional[dict] = None) -> dict:
        self._log(tool, task.request_id, task.task_id, args, sent, "rejected", reason)
        self._finish(task, Outcome(TaskResult.REJECTED, reason))
        return {"task_id": task.task_id, "status": "ended", **task.end}

    def _rate_ok(self) -> bool:
        now = time.monotonic()
        while self.calls and now - self.calls[0] > self.s.rate_window:
            self.calls.popleft()
        if len(self.calls) >= self.s.rate_calls:
            return False
        self.calls.append(now)
        return True

    def _remember(self, rid: str, resp: dict) -> dict:
        self.responses[rid] = resp
        return resp

    def _log(self, tool, rid, task_id, received, sent, decision, reason, **extra) -> None:
        self.audit.write(tool=tool, request_id=rid, task_id=task_id, args_received=received,
                         args_sent=sent, decision=decision, reason=reason, **extra)

    @staticmethod
    def _rid() -> str:
        return f"r-{uuid.uuid4().hex[:12]}"
