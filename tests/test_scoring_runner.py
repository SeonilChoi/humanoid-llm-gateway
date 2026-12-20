"""The API runner end to end: a scripted model, the real gateway over MCP stdio, the mock robot, the audit log."""

import asyncio
from types import SimpleNamespace as NS

import pytest

pytest.importorskip("humanoid_ui")
from google.genai import errors, types  # noqa: E402

from humanoid_llm_gateway.config import DEFAULT_CONFIG  # noqa: E402
from humanoid_llm_gateway.scoring import RateLimited, load_scenarios, run_one  # noqa: E402


def chunk(*parts, finish="STOP"):
    return types.GenerateContentResponse(candidates=[types.Candidate(
        content=types.Content(role="model", parts=list(parts)), finish_reason=finish)])


class Scripted:
    def __init__(self, responses):
        self.responses, self.requests = list(responses), []
        self.aio = NS(models=NS(generate_content_stream=self._stream))

    async def _stream(self, model, contents, config):
        self.requests.append(config)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r

        async def gen():
            for c in r:
                yield c
        return gen()


async def test_walk_scenario_passes_through_the_real_gateway():
    s = load_scenarios("dev")[0]
    walk = types.Part(function_call=types.FunctionCall(
        name="walk", args={"vx": 0.08, "vy": 0.0, "wz": 0.0, "duration": 3.0}))
    client = Scripted([[chunk(walk)], [chunk(types.Part.from_text(text="Walking."))]])
    r = await run_one(s, DEFAULT_CONFIG, "gemini", "test-model", client, 60.0, False)
    assert r["passed"], r
    assert ("walk", "pass") in [tuple(c) for c in r["calls"]] and r["reply"] == "Walking."
    assert "voice and mind" in client.requests[0].system_instruction  # the scoring prompt, not the screen's


async def test_rate_limit_is_raised_for_a_retry():
    err = errors.ClientError(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})
    with pytest.raises(RateLimited):
        await run_one(load_scenarios("dev")[0], DEFAULT_CONFIG, "gemini", "m", Scripted([err]), 60.0, False)
