"""Argument range checks and speech content checks (interfaces.md ch.1, architecture ch.4)."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

from humanoid_interfaces import Recognition, SceneSummary


class ArgumentError(ValueError):
    """Malformed argument: the request is rejected, not clipped."""


def clamp(value: float, lo: float, hi: float, name: str) -> tuple[float, bool]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ArgumentError(f"{name}: not a number")
    if math.isnan(value) or math.isinf(value):
        raise ArgumentError(f"{name}: not a finite number")
    v = float(value)
    c = min(max(v, lo), hi)
    return c, c != v


@dataclass(frozen=True)
class SayVerdict:
    ok: bool
    reason: str = ""


class SayChecker:
    def __init__(self, max_length: int, banned_words, safety_patterns, registered_people):
        self.max_length = max_length
        self.banned = tuple(banned_words)
        self.safety = tuple(re.compile(p) for p in safety_patterns)
        self.registered = tuple(registered_people)

    def check(self, text: str, scene: SceneSummary) -> SayVerdict:
        if not isinstance(text, str) or not text.strip():
            return SayVerdict(False, "empty text")
        if len(text) > self.max_length:
            return SayVerdict(False, f"too long ({len(text)} > {self.max_length})")
        for w in self.banned:
            if w and w in text:
                return SayVerdict(False, "banned word")
        for p in self.safety:
            if p.search(text):
                return SayVerdict(False, "safety state sentence: only the behavior manager guide voice says these")
        for name in self.registered:
            if name in text and not self._may_name(name, scene):
                return SayVerdict(False, f"name of a person not recognized as certain: {name}")
        return SayVerdict(True)

    @staticmethod
    def _may_name(name: str, scene: SceneSummary) -> bool:
        """A registered name only for a person who is 'certain' and is the conversation partner."""
        for p in scene.people:
            if (
                p.name == name
                and p.recognition == Recognition.CERTAIN
                and p.track_id == scene.conversation_partner
            ):
                return True
        return False
