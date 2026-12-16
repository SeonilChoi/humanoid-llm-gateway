import json
from pathlib import Path

import pytest
import yaml

from humanoid_llm_gateway.audit import AuditLog
from humanoid_llm_gateway.config import DEFAULT_CONFIG, load_settings
from humanoid_llm_gateway.gateway import Gateway
from humanoid_llm_gateway.robot import MockRobot

FAST = {"time_scale": 0.01}


@pytest.fixture
def settings(tmp_path):
    s = load_settings(DEFAULT_CONFIG, audit_dir=tmp_path)
    return s


@pytest.fixture
def robot(settings):
    return MockRobot({**settings.mock, **FAST})


@pytest.fixture
def gw(settings, robot):
    g = Gateway(settings, robot, AuditLog(settings.audit_dir, settings.model_id))
    g.connect()
    return g


@pytest.fixture
def robot_yaml(settings):
    """The robot's own config file, read directly by the tests (criteria.md stage 1)."""
    with settings.limits.source_file.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def audit_records(settings):
    out = []
    for p in Path(settings.audit_dir).glob("audit_*.jsonl"):
        out += [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()]
    return out
