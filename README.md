# humanoid-llm-gateway

The gate between an LLM and the robot. It gives the LLM robot tools over MCP (stdio), checks every call, and passes joystick-format commands to the robot side. Design: `humanoid-ws/docs/system-architecture.md` ch.4, tools and task contract: `humanoid-ws/docs/interfaces.md` ch.1 and I1.

Stage 1: the robot is an in-process mock (`robot.py`, `MockRobot`) behind the `RobotPort` adapter.

## Tools (stages 1-3)

`walk`, `set_stand_pose`, `switch_policy`, `stop`, `say`, `wait_for_task`, `cancel`, `get_status`.

- Moving tools return a task id at once; `wait_for_task` returns the end event or `running`.
- Out-of-range values are clipped and returned; malformed arguments are rejected with a task id.
- Limits are read (never written) from the robot config file named in `config/gateway.yaml`.
- Every call is written to an append-only audit log (`logs/audit_YYYYMMDD.jsonl`).

## Setup

```
uv venv
uv pip install -e ../humanoid-interfaces -e .[test]
uv run pytest
```

## Use from an MCP client

Run the robot session with only this MCP server enabled, and keep the approval prompts for moving tools on
(`humanoid-ws/docs/test-stages.md` S0). Example `.mcp.json`:

```json
{
  "mcpServers": {
    "humanoid": {
      "command": "<path>/humanoid-llm-gateway/.venv/Scripts/python.exe",
      "args": ["-m", "humanoid_llm_gateway.server", "--config", "<path>/humanoid-llm-gateway/config/gateway.yaml"]
    }
  }
}
```

MCP Inspector: `npx @modelcontextprotocol/inspector .venv/Scripts/python.exe -m humanoid_llm_gateway.server`

## Scoring (stage 1 scenarios, per LLM API)

Every candidate LLM is scored the same way, through its API with the same system prompt (D44). Gemini is the
default; its free tier limits requests per minute and per day, so the runner pauses between scenarios, waits on a
rate limit, and `--resume` goes on with a cut-off log.

```
uv pip install -e ../humanoid-ui                  # the chat loop that calls each LLM API
python -m humanoid_llm_gateway.scoring --set dev                       # key in GEMINI_API_KEY
python -m humanoid_llm_gateway.scoring --provider anthropic --set dev  # key in ANTHROPIC_API_KEY
python -m humanoid_llm_gateway.scoring --set all --repeat 3 --resume logs/scoring/<file>.jsonl
```

Logs: `logs/scoring/<time>_<provider>_<set>.jsonl`, one line per scenario run (provider and model included).

## Robot over Zenoh (stage 2 on)

Set `robot.kind: zenoh` in `config/gateway.yaml`. The gateway connects to `robot.link.connect`, sends
joystick-format commands and a heartbeat (10 Hz, from the event loop), and ends tasks from the robot status.
Only the address changes between the simulated robot and the real one.

Simulated robot without physics (humanoid-sim):

```
uv pip install -e ../humanoid-sim/source/humanoid_sim_link
.venv/Scripts/humanoid-sim-robot --backend kinematic --listen tcp/127.0.0.1:7447
```

`tests/test_zenoh_sim.py` runs the gateway against it (skipped when humanoid_sim_link is not installed).
