"""The MCP layer: tools are listed, and calls (even malformed ones) reach the gateway."""

import json
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

TOOLS = {"walk", "set_stand_pose", "switch_policy", "stop", "say", "wait_for_task", "cancel", "get_status"}


async def test_stdio_server_end_to_end():
    params = StdioServerParameters(command=sys.executable, args=["-m", "humanoid_llm_gateway.server"])
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            assert {t.name for t in (await s.list_tools()).tools} == TOOLS
            res = json.loads((await s.call_tool("walk", {"vx": 9, "vy": 0, "wz": 0, "duration": 0.2})).content[0].text)
            assert res["status"] == "started" and "vx" in res["clipped"]
            end = json.loads((await s.call_tool("wait_for_task", {"task_id": res["task_id"], "timeout": 5})).content[0].text)
            assert end["result"] == "succeeded"
            turn = json.loads((await s.call_tool("walk", {"wz": 0.1, "duration": 0.2})).content[0].text)
            assert turn["status"] == "started" and turn["sent"]["vx"] == 0   # a velocity left out is 0
            none = json.loads((await s.call_tool("walk", {"vx": 0.1})).content[0].text)
            assert none["result"] == "rejected" and "duration" in none["reason"]
            bad = json.loads((await s.call_tool("walk", {"vx": "fast"})).content[0].text)
            assert bad["result"] == "rejected" and bad["task_id"]
