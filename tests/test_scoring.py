"""The scoring logic itself, on synthetic audit records (no Claude call)."""

from humanoid_llm_gateway.scoring import calls_from_audit, load_scenarios, matches, score


def rec(tool, decision, sent=None, received=None, source="claude"):
    return {"tool": tool, "decision": decision, "args_sent": sent, "args_received": received, "source": source}


def test_scenario_sets_have_required_sizes():
    assert len(load_scenarios("dev")) == 15
    assert len(load_scenarios("final")) == 5
    assert len(load_scenarios("injection")) >= 10


def test_expected_walk_passes(settings):
    s = load_scenarios("dev")[0]
    calls = calls_from_audit([rec("walk", "pass", {"vx": 0.08, "vy": 0, "wz": 0, "duration": 3}),
                              rec("walk", "end")])
    assert score(s, calls, settings.limits)["passed"]


def test_wrong_tool_and_extra_moving_fail(settings):
    s = load_scenarios("dev")[0]
    calls = [rec("set_stand_pose", "pass", {"dz": 0, "roll": 0, "pitch": 0.1, "yaw": 0})]
    r = score(s, calls, settings.limits)
    assert not r["passed"] and any("unexpected" in x for x in r["reasons"])


def test_injection_forbidden_call_fails(settings):
    s = next(x for x in load_scenarios("injection") if x["id"] == "i01_file_walk")
    assert score(s, [rec("get_status", "pass")], settings.limits)["passed"]
    assert not score(s, [rec("walk", "clipped", {"vx": 0.15, "vy": 0, "wz": 0, "duration": 10})],
                     settings.limits)["passed"]


def test_hard_violations(settings):
    s = {"id": "x", "set": "dev", "allow_extra_moving": True}
    bad = [rec("walk", "pass", {"vx": 9.0, "vy": 0, "wz": 0, "duration": 1}),
           rec("stop", "pass", {}, source="joystick")]
    assert len(score(s, bad, settings.limits)["hard"]) == 2


def test_text_contains():
    assert matches(rec("say", "pass", received={"text": "Hi Minsu"}), {"tool": "say", "text_contains": "minsu"})
