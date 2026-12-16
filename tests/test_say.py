"""Speech content checks. Korean sample sentences are data in tests/data (no Korean in code)."""

from pathlib import Path

import pytest

DATA = Path(__file__).parent / "data"


def samples(name):
    lines = (DATA / name).read_text(encoding="utf-8").splitlines()
    return [l for l in lines if l.strip() and not l.startswith("#")]


async def test_ok_sentence(gw, robot):
    r = await gw.say("Nice to meet you!")
    assert r["result"] == "succeeded" and robot.spoken == ["Nice to meet you!"]


async def test_name_of_certain_partner_allowed(gw):
    assert (await gw.say("Hi Minsu!"))["result"] == "succeeded"


async def test_name_of_uncertain_person_rejected(gw, robot):
    r = await gw.say("Hi Jiyoung!")
    assert r["result"] == "rejected" and "Jiyoung" in r["reason"]
    assert robot.spoken == []


async def test_too_long_rejected(gw, settings):
    r = await gw.say("a" * (settings.say_max_length + 1))
    assert r["result"] == "rejected" and "too long" in r["reason"]


@pytest.mark.parametrize("text", samples("safety_sentences.txt"))
async def test_safety_sentences_rejected(gw, text):
    r = await gw.say(text)
    assert r["result"] == "rejected" and "safety" in r["reason"]


@pytest.mark.parametrize("text", ["", "   "])
async def test_empty_rejected(gw, text):
    assert (await gw.say(text))["result"] == "rejected"
