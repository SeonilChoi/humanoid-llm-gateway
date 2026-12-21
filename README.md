# humanoid-llm-gateway

LLM과 로봇 사이의 문이다. LLM에게 로봇 도구를 MCP(stdio)로 주고, 모든 호출을 검사한 뒤 조이스틱 형식 명령으로 바꿔 로봇 쪽에 넘긴다.

- 설계: `humanoid-ws/docs/design.md` 6장(LLM), 5.1장(작업 계약)
- 완료 기준: `humanoid-ws/docs/operations.md` 3장

## 도구

`walk`, `set_stand_pose`, `switch_policy`, `stop`, `say`, `wait_for_task`, `cancel`, `get_status`

- 움직이는 도구는 작업 ID를 바로 돌려준다. `wait_for_task`가 종료 이벤트나 `running`을 돌려준다.
- 범위 밖 값은 자르고, 잘린 값을 알려 준다. 형식이 틀린 호출은 작업 ID와 함께 거부한다.
- 제한값은 `config/gateway.yaml`에 적힌 로봇 설정 파일에서 읽는다. 쓰지는 않는다.
- 모든 호출을 감사 로그에 남긴다. 덧붙이기만 한다: `logs/audit_YYYYMMDD.jsonl`

## 로봇 종류

`config/gateway.yaml`의 `robot.kind`로 고른다.

| `robot.kind` | 로봇 | 쓰는 단계 |
|---|---|---|
| `mock` | 게이트웨이 안의 모의 로봇 | 1단계 |
| `zenoh` | Zenoh로 연결한 시뮬레이터나 실제 로봇 | 2단계부터 |

## 설치

```
python -m venv .venv
.venv/bin/pip install -e ../humanoid-interfaces -e .[test]      # Windows: .venv\Scripts\pip
.venv/bin/python -m pytest
```

`uv`를 쓰면 `uv venv`, `uv pip install -e ../humanoid-interfaces -e .[test]`, `uv run pytest`.

## MCP 클라이언트에서 쓰기

로봇 세션에는 이 MCP 서버만 켜고, 움직이는 도구의 승인 묻기를 켜 둔다(`operations.md` 1단계). `.mcp.json` 예:

```json
{
  "mcpServers": {
    "humanoid": {
      "command": "<경로>/humanoid-llm-gateway/.venv/Scripts/python.exe",
      "args": ["-m", "humanoid_llm_gateway.server", "--config", "<경로>/humanoid-llm-gateway/config/gateway.yaml"]
    }
  }
}
```

MCP Inspector: `npx @modelcontextprotocol/inspector .venv/Scripts/python.exe -m humanoid_llm_gateway.server`

## 채점 (1단계 시나리오, LLM API마다)

후보 LLM은 모두 같은 방법으로 채점한다: API로, 같은 시스템 프롬프트로 부른다(D44). 채점은 LLM이 아니라 규칙으로 한다.

```
.venv/bin/pip install -e ../humanoid-ui                                 # LLM API를 부르는 대화 루프
python -m humanoid_llm_gateway.scoring --set dev                        # 키: GEMINI_API_KEY
python -m humanoid_llm_gateway.scoring --provider anthropic --set dev   # 키: ANTHROPIC_API_KEY
python -m humanoid_llm_gateway.scoring --set all --repeat 3 --resume logs/scoring/<파일>.jsonl
```

- 기본 LLM은 Gemini다. 무료 등급은 분당·하루 요청 수에 한도가 있다.
- 그래서 실행기는 시나리오 사이에 쉬고, 한도에 걸리면 기다린다. 끊긴 로그는 `--resume`으로 이어서 한다.
- 로그: `logs/scoring/<시각>_<API>_<세트>.jsonl`. 시나리오 실행마다 한 줄이고 API와 모델 이름이 들어간다.

## Zenoh로 로봇 연결 (2단계부터)

`config/gateway.yaml`에서 `robot.kind: zenoh`로 바꾼다.

- 게이트웨이는 `robot.link.connect` 주소로 연결한다.
- 조이스틱 형식 명령과 생존 신호(10 Hz)를 보내고, 로봇 상태를 보고 작업을 끝낸다.
- `say`는 검사를 통과한 문장을 글로 보낸다(`humanoid/speech`). 소리는 로봇 쪽 말하기 프로그램(`humanoid-behavior`의 `humanoid-speech`)이 낸다. 그 프로그램이 없으면 소리가 나지 않는다.
- 시뮬레이터와 실제 로봇은 주소만 다르다.

물리 없는 시뮬레이션 로봇(humanoid-sim):

```
.venv/bin/pip install -e ../humanoid-sim/source/humanoid_sim_link
.venv/bin/humanoid-sim-robot --backend kinematic --listen tcp/127.0.0.1:7447
```

`tests/test_zenoh_sim.py`가 게이트웨이를 이 로봇에 붙여 시험한다. `humanoid_sim_link`가 없으면 건너뛴다.

## 다른 PC의 시뮬레이터에 연결

게이트웨이와 시뮬레이터가 서로 다른 PC에 있으면 SSH 터널로 잇는다. 시뮬레이터 연결에는 인증과 암호화가 없으므로 포트를 밖으로 열지 않는다.

시뮬레이터 PC에서:

```
ssh -N -R 127.0.0.1:7447:127.0.0.1:7447 <사용자>@<게이트웨이 PC>
```

게이트웨이 PC의 설정은 `connect: tcp/127.0.0.1:7447` 그대로 둔다.
