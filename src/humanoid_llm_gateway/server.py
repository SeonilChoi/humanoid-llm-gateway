"""MCP server (stdio) exposing the stage 1-3 tools (interfaces.md I1).

Run by an MCP client as a stdio MCP server. The MCP port is never opened on a network (D04).
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Annotated, Any, Optional

from pydantic import WithJsonSchema

from mcp.server.mcpserver import MCPServer

from .audit import AuditLog
from .config import DEFAULT_CONFIG, Settings, load_settings
from .gateway import Gateway
from .robot import MockRobot

# Arguments are typed loosely so that malformed calls reach the gateway: there they are rejected
# with a task id and an audit entry (interfaces.md ch.1) instead of failing in the MCP layer.
Num = Annotated[Any, WithJsonSchema({"type": "number"})]
Text = Annotated[Any, WithJsonSchema({"type": "string"})]

INSTRUCTIONS = (
    "Tools to command a biped humanoid robot. Moving tools return a task id at once; "
    "call wait_for_task(task_id) to get the end event. Values out of range are clipped and the "
    "clipped values are returned. The real joystick and the emergency stop always win over these tools."
)


def _fmt(r: tuple[float, float]) -> str:
    return f"[{r[0]:g}, {r[1]:g}]"


def build_server(settings: Settings, gateway: Gateway) -> tuple[MCPServer, str]:
    lim = settings.limits
    mcp = MCPServer(name="humanoid-llm-gateway", instructions=INSTRUCTIONS)
    descs: dict[str, str] = {
        "walk": (
            "Walk with a velocity for a duration, then return to standing. Robot frame: vx forward m/s "
            f"{_fmt(lim.walk[0])}, vy left m/s {_fmt(lim.walk[1])}, wz turn left rad/s {_fmt(lim.walk[2])}, "
            f"duration s (0, {settings.max_motion_time:g}]. A velocity left out is 0; duration is required. Returns a task id."
        ),
        "set_stand_pose": (
            "Hold a standing trunk pose. dz height m "
            f"{_fmt(lim.stand[0])}, roll rad {_fmt(lim.stand[1])}, pitch rad (nose down +) {_fmt(lim.stand[2])}, "
            f"yaw rad {_fmt(lim.stand[3])}. Switches to the stand policy first if needed. Returns a task id."
        ),
        "switch_policy": "Switch the running policy: 'walk' or 'stand'. Returns a task id.",
        "stop": "Stop moving and stand still. Ends the running moving task as cancelled. Always accepted.",
        "say": (
            f"Speak a short sentence (max {settings.say_max_length} characters). Use a registered person's name "
            "only for the current conversation partner recognized as certain. Never state safety status."
        ),
        "wait_for_task": (
            f"Wait until a task ends or the timeout passes (max {settings.max_wait:g} s). Returns the end event, "
            "or status 'running' with the current sequence number."
        ),
        "cancel": "Cancel a task. Returns accepted, already_terminal or unknown.",
        "get_status": "Robot mode, running policy, stop level, link, battery, active task and scene summary.",
    }

    @mcp.tool(description=descs["walk"])
    async def walk(vx: Num = 0.0, vy: Num = 0.0, wz: Num = 0.0, duration: Num = None) -> dict:
        return await gateway.walk(vx, vy, wz, duration)

    @mcp.tool(description=descs["set_stand_pose"])
    async def set_stand_pose(dz: Num = 0.0, roll: Num = 0.0, pitch: Num = 0.0, yaw: Num = 0.0) -> dict:
        return await gateway.set_stand_pose(dz, roll, pitch, yaw)

    @mcp.tool(description=descs["switch_policy"])
    async def switch_policy(policy: Text = None) -> dict:
        return await gateway.switch_policy(policy)

    @mcp.tool(description=descs["stop"])
    async def stop() -> dict:
        return await gateway.stop()

    @mcp.tool(description=descs["say"])
    async def say(text: Text = None) -> dict:
        return await gateway.say(text)

    @mcp.tool(description=descs["wait_for_task"])
    async def wait_for_task(task_id: str, timeout: Optional[float] = None) -> dict:
        return await gateway.wait_for_task(task_id, timeout)

    @mcp.tool(description=descs["cancel"])
    async def cancel(task_id: str) -> dict:
        return await gateway.cancel(task_id)

    @mcp.tool(description=descs["get_status"])
    async def get_status() -> dict:
        return gateway.get_status()

    tooldefs_hash = hashlib.sha256(json.dumps(descs, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return mcp, tooldefs_hash


def create(config: Path | str = DEFAULT_CONFIG) -> tuple[MCPServer, Gateway]:
    settings = load_settings(config)
    if settings.robot_kind == "mock":
        robot = MockRobot(settings.mock)
    elif settings.robot_kind == "zenoh":
        from .robot_zenoh import LinkSettings, ZenohRobot

        robot = ZenohRobot(LinkSettings(**settings.robot_link, scene=settings.mock.get("scene") or {}))
    else:
        raise SystemExit(f"unknown robot kind '{settings.robot_kind}'")
    audit = AuditLog(settings.audit_dir, settings.model_id)
    gateway = Gateway(settings, robot, audit)
    gateway.connect()
    server, h = build_server(settings, gateway)
    audit.tooldefs_hash = h
    return server, gateway


def main() -> None:
    ap = argparse.ArgumentParser(description="humanoid-llm-gateway MCP server (stdio)")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    args = ap.parse_args()
    server, _ = create(args.config)
    server.run("stdio")


if __name__ == "__main__":
    main()
