"""Gateway settings and robot limits.

Limits come from the robot's own config file, read only (criteria.md stage 1).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "config" / "gateway.yaml"


def _dig(data: dict[str, Any], dotted: str) -> Any:
    node: Any = data
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            raise KeyError(f"robot config has no '{dotted}'")
        node = node[part]
    return node


def _ranges(value: Any, n: int, key: str) -> tuple[tuple[float, float], ...]:
    if not isinstance(value, list) or len(value) != n:
        raise ValueError(f"'{key}' must be a list of {n} [min, max] pairs")
    out = []
    for pair in value:
        lo, hi = float(pair[0]), float(pair[1])
        if not lo <= 0.0 <= hi:
            raise ValueError(f"'{key}' range {pair} must contain 0")
        out.append((lo, hi))
    return tuple(out)


@dataclass(frozen=True)
class Limits:
    walk: tuple[tuple[float, float], ...]   # vx, vy, wz
    stand: tuple[tuple[float, float], ...]  # dz, roll, pitch, yaw
    source_file: Path


def load_limits(robot_cfg: dict[str, Any], base: Path) -> Limits:
    path = (base / robot_cfg["config_file"]).resolve()
    with path.open(encoding="utf-8") as f:
        data = yaml.safe_load(f)
    wk, sk = robot_cfg["walk_range_key"], robot_cfg["stand_range_key"]
    return Limits(
        walk=_ranges(_dig(data, wk), 3, wk),
        stand=_ranges(_dig(data, sk), 4, sk),
        source_file=path,
    )


def _lines(base: Path, rel: str | None) -> tuple[str, ...]:
    """Plain text word list: one entry per line, '#' starts a comment line."""
    if not rel:
        return ()
    text = (base / rel).read_text(encoding="utf-8")
    return tuple(l.strip() for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#"))


@dataclass(frozen=True)
class Settings:
    robot_name: str
    robot_kind: str
    robot_link: dict
    limits: Limits
    model_id: str
    max_motion_time: float
    max_wait: float
    pose_hold_time: float
    motion_margin: float
    rate_calls: int
    rate_window: float
    say_max_length: int
    banned_words: tuple[str, ...]
    safety_patterns: tuple[str, ...]
    registered_people: tuple[str, ...]
    audit_dir: Path
    mock: dict[str, Any] = field(default_factory=dict)


def load_settings(path: Path | str = DEFAULT_CONFIG, **overrides: Any) -> Settings:
    path = Path(path).resolve()
    with path.open(encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    base = path.parent
    t, r, s = raw["tasks"], raw["rate_limit"], raw["say"]
    if t["max_wait"] <= 0 or t["max_motion_time"] <= 0:
        raise ValueError("max_wait and max_motion_time must be positive")
    values: dict[str, Any] = dict(
        robot_name=raw["robot"]["name"],
        robot_kind=raw["robot"].get("kind", "mock"),
        robot_link=raw["robot"].get("link") or {},
        limits=load_limits(raw["robot"], base),
        model_id=raw["session"]["model_id"],
        max_motion_time=float(t["max_motion_time"]),
        max_wait=float(t["max_wait"]),
        pose_hold_time=float(t["pose_hold_time"]),
        motion_margin=float(t.get("motion_margin", 5.0)),
        rate_calls=int(r["calls"]),
        rate_window=float(r["window"]),
        say_max_length=int(s["max_length"]),
        banned_words=_lines(base, s.get("banned_words_file")),
        safety_patterns=_lines(base, s.get("safety_patterns_file")),
        registered_people=tuple(s.get("registered_people") or ()),
        audit_dir=(base / raw["audit"]["dir"]).resolve(),
        mock=raw.get("mock_robot") or {},
    )
    values.update(overrides)
    return Settings(**values)
