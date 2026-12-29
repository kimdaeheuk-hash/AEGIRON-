# MAI-OS MVP v0.1 개발 지시서 (Claude Code용)

작성 2026-12-08 · 근거 문서: `01-strategy.md`, `02-architecture.md`

이 문서는 Claude Code가 그대로 따라 개발할 수 있게 쓴 지시서다. 새 저장소(`mai-os`)를 만들면 루트의 `docs/SPEC.md`로 복사하고, 마일스톤을 하나씩 맡긴다.

---

## 0. 완료의 정의: 시연 시나리오

아래 7단계가 실제 코드로 동작하면 MVP 완료다.

1. 조사 구역(1,200 m × 800 m)을 지정하면 레인으로 나뉘어 수중드론 4대(AUV-1~4)에 배정된다.
2. 수상정 1대(USV-1)는 구역 가장자리를 순찰하고, 해양 센서 부이 1개(BUOY-1)는 수온과 해류를 보고한다.
3. 기체는 관제 부이에서 통신 범위(800 m) 안에 있을 때만 5초마다 보고한다. 범위 밖에서는 보고하지 않는다.
4. 콘솔은 기체마다 추정 위치, 불확실성 원, 신선도(LIVE / STALE / OUT_OF_RANGE / LOST_SUSPECT)를 보여준다.
5. 시나리오에서 AUV-2가 t = 300 s에 고장 난다(보고 중단). 약 t = 360 s에 LOST_SUSPECT로 판정되고, 남은 레인의 재배정 제안이 만들어진다.
6. 운용자가 승인함에서 승인하면, 받을 기체가 다음 보고 때 명령을 받고 ACK를 보낸 뒤 레인을 수행한다.
7. 모든 과정이 이벤트 로그에 남고, 로그만으로 같은 화면을 처음부터 재생할 수 있다.

---

## 1. 범위 밖 (만들지 않는다)

- 무장, 표적, 교전 기능과 관련 명령 타입
- 기체 자체의 자율 제어 알고리즘 (기체 펌웨어의 몫)
- 다중 사용자 동시 편집, 클라우드 배포, Kafka, Kubernetes

---

## 2. 저장소 구조

```
mai-os/
├── pyproject.toml
├── docker-compose.yml        # postgres+postgis, api
├── docs/SPEC.md              # 이 문서
├── maios/
│   ├── clock.py              # SimClock / WallClock (공용 인터페이스)
│   ├── schema/               # Pydantic 모델 (§4)
│   ├── bus.py                # asyncio 이벤트 버스
│   ├── audit/                # 이벤트 저장소 (메모리, Postgres), 재생
│   ├── state/                # 추정기, 신선도, 손실 규칙
│   ├── mission/              # 구역 → 레인 분할, 진행 관리
│   ├── fleet/                # 배정, 재배정 제안
│   ├── command/              # 위험 등급, 승인 게이트, 기체별 발송 대기열
│   └── api/                  # FastAPI (REST + WebSocket)
├── adapters/
│   ├── sim/                  # SimAdapter
│   └── mavlink/              # MAVLinkAdapter (M6)
├── sim/                      # 지형, 해류, 음향 통신 모델, 기체 운동, 고장 주입
├── scenarios/                # 시나리오 YAML (예: auv2_failure.yaml)
├── console/                  # 웹 콘솔 (TypeScript + three.js)
└── tests/
```

---

## 3. 개발 규칙 (반드시 따른다)

- Python 3.12, 타입 힌트 필수. `ruff`, `mypy --strict`(`maios/`만), `pytest`.
- 마일스톤 하나 = 브랜치 하나 + PR 하나. 그 마일스톤의 **완료 조건 테스트가 모두 통과해야** 완료다.
- 의존성은 아래 목록에서만 쓴다. 더 필요하면 PR 설명에 이유를 적는다.
  `pydantic`, `fastapi`, `uvicorn`, `asyncpg`, `numpy`, `shapely`, `pyyaml`, `pytest`, `pytest-asyncio`, `pymavlink`(M6)
- **시간은 항상 `Clock`으로.** `time.time()`, `datetime.now()`를 직접 부르지 않는다 (재생과 테스트를 위해).
- **좌표:** 내부는 로컬 ENU 미터(원점 = 운용 기준점). WGS84 변환은 입출력에서만.
- **단위:** SI. 필드 이름에 단위를 붙인다 (`depth_m`, `speed_mps`, `heading_deg`).
- **이벤트는 수정·삭제하지 않는다.**
- 콘솔 패널 UI는 저장소 CLAUDE.md(Astryx) 규칙을 따른다. 3D 캔버스는 기존 `swarm-sim/index.html`의 렌더링 코드를 모듈로 옮겨 재사용한다.
- 시뮬레이터의 "실제 위치(truth)"는 테스트와 시뮬레이터 내부에서만 쓴다. `maios/`는 truth를 절대 읽지 않는다.

---

## 4. 데이터 계약 (Pydantic, 초안)

```python
class Freshness(StrEnum):
    LIVE = "LIVE"; STALE = "STALE"
    OUT_OF_RANGE = "OUT_OF_RANGE"; LOST_SUSPECT = "LOST_SUSPECT"

class Observation(BaseModel):
    schema_version: Literal[1] = 1
    obs_id: UUID
    asset_id: str
    kind: Literal["position", "heading", "speed", "depth", "battery",
                  "water_temp", "current", "task_progress", "ack"]
    value: dict[str, float | str]
    sigma: dict[str, float] = {}
    t_observed: float          # 기체 시각 (s)
    t_received: float          # 관제소 시각 (s)
    source: str                # adapter_id

class StateEstimate(BaseModel):
    asset_id: str
    t: float
    position_enu_m: tuple[float, float, float]
    radius95_m: float
    freshness: Freshness
    last_contact_t: float
    based_on_obs: list[UUID]

class Task(BaseModel):
    task_id: str
    mission_id: str
    assignee: str | None
    lane: list[tuple[float, float]]   # ENU 폴리라인
    status: Literal["PLANNED", "ASSIGNED", "ACTIVE", "DONE", "ORPHANED"]

class Proposal(BaseModel):
    proposal_id: UUID
    reason: str                       # 예: "AUV-2 LOST_SUSPECT"
    risk_level: Literal["L0", "L1", "L2", "L3"]
    commands: list["Command"]
    status: Literal["OPEN", "APPROVED", "REJECTED", "EXPIRED"]

class Command(BaseModel):
    command_id: UUID
    target: str
    type: Literal["ASSIGN_TASK", "CANCEL_TASK", "SET_REPORT_INTERVAL",
                  "RETURN_HOME", "HOLD", "RESUME"]
    params: dict[str, Any]
    expires_t: float
    delivery: Literal["QUEUED", "SENT", "ACKED", "FAILED", "EXPIRED"]

class Approval(BaseModel):
    approval_id: UUID
    proposal_id: UUID
    user: str
    role: Literal["viewer", "operator", "supervisor"]
    decision: Literal["APPROVE", "REJECT"]
    seen_state_ref: int               # 승인 시점 이벤트 seq

class Event(BaseModel):
    seq: int
    t: float
    type: str
    actor: str                        # "system" 또는 사용자
    payload: dict[str, Any]
```

---

## 5. 기본 파라미터

| 이름 | 값 | 비고 |
|---|---|---|
| `report_interval_s` | 5 | 통신 범위 안에서 |
| `comms_range_m` | 800 | 관제 부이 기준 |
| `stale_after_s` | 15 | 보고 3번 놓침 |
| `lost_after_s` | 60 | 추정 위치가 범위 안일 때만 |
| `r0_m` | 5 | 보고 직후 불확실성 |
| `k_mps` | 0.25 | 불확실성 증가율 |
| `auv_speed_mps` | 1.5 | |
| `survey_altitude_m` | 12 | 해저 위 고도 |
| `lane_spacing_m` | 60 | |
| `command_ttl_s` | 600 | 명령 만료 |

---

## 6. 마일스톤

### M0. 뼈대
- `pyproject.toml`, ruff/mypy/pytest 설정, GitHub Actions(ruff + mypy + pytest)
- `docker-compose.yml`: postgres + postgis, api
- `Clock` 인터페이스 (`SimClock`: 수동 진행, `WallClock`)
- **완료 조건:** CI 통과. `docker compose up` 후 `GET /health`가 200.

### M1. 스키마, 이벤트 저장소, 재생
- §4의 모델, JSON Schema 자동 생성 스크립트
- 이벤트 저장소: 메모리 구현 + Postgres 구현 (같은 테스트를 둘 다 통과)
- 재생기: 이벤트 로그 → 임의 시각의 상태 재구성
- **완료 조건 테스트:** 이벤트 수정·삭제 API가 없다. 같은 로그를 두 번 재생하면 결과가 같다. seq는 빈틈없이 증가한다.

### M2. 시뮬레이터 + SimAdapter
- 지형(해저 수심 함수), 일정 해류 + 잡음, 음향 통신 모델(거리 기준 범위 + 패킷 손실률), 기체 운동(레인 추종), 고장 주입
- 시나리오 YAML: 기체 목록, 구역, 고장 시각
- SimAdapter는 범위 안일 때만 Observation을 내보낸다
- **완료 조건 테스트:** 같은 seed면 결과가 같다. 범위 밖 기체는 Observation을 내지 않는다. 고장 시각 이후 해당 기체 Observation이 0개다.

### M3. 상태 엔진
- 추측 항법 추정기, 불확실성 반경, 신선도 분류, 손실 규칙
- **완료 조건 테스트:**
  - 범위 안에서 계속 보고 → LIVE
  - 보고가 끊긴 지 20초 → STALE, 불확실성 반경이 단조 증가
  - 추정 위치가 범위 안인데 60초 무보고 → `LOST_SUSPECT` 이벤트가 **정확히 한 번**
  - 추정 위치가 범위 밖 → OUT_OF_RANGE, LOST_SUSPECT 아님
  - 고장 없는 기체가 STALE인 30초 동안, 시뮬레이터 truth가 불확실성 원 안에 있는 비율 ≥ 95%

### M4. 임무, 선단, 승인
- 구역 → 레인 분할(잔디깎기 패턴), 최초 배정(거리 + 부하 기준 탐욕 배정)
- LOST_SUSPECT 시 해당 기체의 남은 레인을 ORPHANED로 → 재배정 Proposal(L2) 생성
- 승인 게이트(역할 검사), 기체별 발송 대기열, ACK 처리, 만료
- **완료 조건 테스트:**
  - 승인 전에는 대기열에 아무것도 들어가지 않는다
  - L3 제안은 operator 역할로 승인할 수 없다
  - 범위 밖 기체에 보낼 명령은 QUEUED로 기다리다가 다음 보고 때 SENT가 된다
  - 만료된 명령은 전달되지 않는다
  - 시나리오 `auv2_failure.yaml` 전체 실행: 모든 레인이 DONE, 같은 레인을 두 기체가 하지 않음

### M5. API와 콘솔
- REST: 기체, 상태, 임무, 제안, 승인, 이벤트 조회. 승인·거절 POST
- WebSocket: 상태 추정과 이벤트 스트림
- 콘솔: 기존 3D 상황도 + 기체 상세 + 임무 타임라인 + **승인함** + 이벤트 기록. 재생 모드(시간 슬라이더)
- **완료 조건:** §0의 시연 시나리오 1~7을 콘솔에서 수동으로 확인. Playwright 스모크 테스트(페이지 로드, 오류 없음, 승인 버튼 동작).

### M6. MAVLink 어댑터 (실장비 준비)
- pymavlink로 ArduPilot SITL에 연결, `02-architecture.md` §6의 메시지 → Observation 변환
- 레인을 MAVLink 미션으로 업로드
- **완료 조건:** SITL 기체가 콘솔에 LIVE로 나타난다. SITL을 멈추면 STALE → 규칙에 따라 OUT_OF_RANGE 또는 LOST_SUSPECT로 바뀐다.

---

## 7. 마일스톤 시작 프롬프트 (Claude Code에 붙여넣기)

```
docs/SPEC.md를 읽고 마일스톤 M<번호>를 구현해줘.
- §3 개발 규칙을 지켜.
- 먼저 M<번호>의 완료 조건을 테스트로 작성하고, 그다음 구현해.
- 범위(§1)와 마일스톤 범위를 넘는 기능은 만들지 마.
- 끝나면 테스트 결과 전체와, 지시서와 다르게 한 부분이 있으면 그 이유를 알려줘.
```

---

## 8. 열린 결정 (진행하면서 정함)

- 관제 부이 1개 기준 통신 모델을 다중 중계(기체 간 릴레이)로 확장할지 — M4 이후
- 재배정 알고리즘을 경매 방식으로 바꿀지 — 탐욕 배정의 한계가 시나리오에서 드러나면
- 콘솔을 단일 HTML에서 빌드 도구(Vite)로 옮기는 시점 — M5 시작 시 결정
