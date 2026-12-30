# MAI-OS 기술 아키텍처 (v0.1)

작성 2026-12-08 · 대상: 창업자, 협력 엔지니어, Claude Code

---

## 1. 설계 원칙

1. **끊김이 기본이다.** 모든 기능은 기체와 몇 분씩 연락이 안 되는 상황에서도 동작해야 한다. 관제소 자체도 인터넷 없이 배 위 노트북 한 대에서 돈다.
2. **값은 사실이 아니라 관측이다.** 위치, 배터리, 수심은 모두 관측(Observation)으로 저장하고 시각·출처·불확실성을 붙인다. "현재 상태"는 관측에서 계산한 추정이다.
3. **사람이 결정한다.** 시스템은 제안하고, 영향이 큰 명령은 사람이 승인한 뒤에 실행한다. 누가 어떤 정보를 보고 승인했는지 기록한다.
4. **제조사 중립.** 기체는 어댑터로 연결한다. 코어는 특정 기체를 모른다.
5. **모든 변화는 기록된다.** 이벤트는 추가만 하고 고치거나 지우지 않는다(append-only). 언제 무엇을 알았고 무엇을 결정했는지 그대로 재생할 수 있다.
6. **시뮬레이션과 실제는 같은 입구로 들어온다.** 시뮬레이터도 어댑터 중 하나다. 시뮬레이션에서 통과한 시나리오를 실장비에 그대로 적용한다.

---

## 2. 전체 구조

```
┌──────────────────── MAI Command (웹 콘솔) ────────────────────┐
│  3D 상황도 · 기체 상세 · 임무 타임라인 · 승인함 · 이벤트 기록  │
└───────────────────────── REST / WebSocket ────────────────────┘
┌────────────────────────── MAI Core ───────────────────────────┐
│  State Engine │ Fleet │ Mission │ Command Gate │ Audit Log    │
│  ─────────────────── 내부 이벤트 버스 ───────────────────────  │
└────────────────────────────────────────────────────────────────┘
┌──────────────────── Platform Integration Layer ───────────────┐
│  SimAdapter │ MAVLinkAdapter │ (ROS 2 Bridge) │ (제조사별)     │
└────────────────────────────────────────────────────────────────┘
        │                    │
   MAI Sim (가상 해양)    실제 기체 (ROV / AUV / USV / 부이)

저장소: PostgreSQL + PostGIS (이벤트 로그, 상태 스냅샷, 공간 데이터)
```

### 전략서의 6개 엔진과의 대응

| 전략서 엔진 | 코드 모듈 | MVP 범위 |
|---|---|---|
| Ocean State Engine | `core/state` | 기체 상태 추정, 신선도, 손실 판정. 해양 환경은 해류 1종 |
| Sensor Intelligence | `core/sense` | 관측 표준화, 값 범위 검사. 텔레메트리 + 부이 센서 |
| Autonomy Engine | 기체 쪽 (어댑터 너머) | MVP 범위 밖. 기체 자율은 기존 펌웨어(ArduPilot 등)를 쓴다 |
| Fleet Intelligence | `core/fleet` | 레인 배정, 재배정 제안 |
| Mission Management | `core/mission` | 조사 구역 → 레인 분할, 진행 관리 |
| Simulation & Validation | `sim/`, `scenarios/` | 시나리오 실행, 자동 판정 |

---

## 3. 데이터 모델 (해양 온톨로지 v0)

| 개체 | 뜻 | 주요 필드 |
|---|---|---|
| Asset | 기체·부이·관제소 | `asset_id`, `kind` (AUV, ROV, USV, BUOY, STATION), `adapter_id`, `capabilities` |
| Sensor | 기체에 달린 센서 | `sensor_id`, `asset_id`, `kind`, `accuracy` |
| Observation | 한 번의 관측 | `obs_id`, `asset_id`, `kind`, `value`, `sigma`, `t_observed`, `t_received`, `source` |
| StateEstimate | 관측으로 계산한 현재 추정 | `asset_id`, `t`, `position_enu_m`, `radius95_m`, `freshness`, `based_on_obs` |
| CommsLink | 통신 경로 상태 | `asset_id`, `medium` (ACOUSTIC, RF, TETHER, SAT), `last_contact`, `quality` |
| Mission | 임무 하나 | `mission_id`, `area`, `kind` (SURVEY, PATROL, TRANSIT), `status` |
| Task | 기체가 수행할 단위 작업 | `task_id`, `mission_id`, `assignee`, `geometry`, `status` |
| Proposal | 시스템이 만든 제안 | `proposal_id`, `reason`, `risk_level`, `commands`, `status` |
| Command | 기체로 보낼 명령 | `command_id`, `target`, `type`, `params`, `delivery_status` |
| Approval | 사람의 판단 | `approval_id`, `proposal_id`, `user`, `decision`, `seen_state_ref` |
| Event | 모든 변화의 기록 | `seq`, `t`, `type`, `payload`, `actor` |

두 가지 시각을 반드시 구분한다. `t_observed`(기체가 잰 시각)와 `t_received`(관제소가 받은 시각)다. 수중에서는 이 둘이 수십 초씩 차이 난다.

---

## 4. 상태 엔진

```
Observation ─▶ 검증 (시각, 단위, 값 범위) ─▶ 기체별 추정기 갱신
           ─▶ 신선도 분류 ─▶ 규칙 평가 ─▶ Event / Proposal
```

### 신선도 분류 (MVP 기본값, 설정으로 변경 가능)

| 상태 | 조건 | 화면 표시 |
|---|---|---|
| LIVE | 마지막 보고 후 15초 이하 | 실선, 기본색 |
| STALE | 15초 초과 60초 이하 | 추정 위치 + 불확실성 원 |
| OUT_OF_RANGE | 60초 초과, 추정 위치가 통신 범위 **밖** | 주황. 예정된 단절이므로 대기 |
| LOST_SUSPECT | 60초 초과, 추정 위치가 통신 범위 **안** | 빨강. 재배정 제안 생성 |

"범위 안에 있어야 할 기체가 조용하다"가 손실 의심의 핵심 신호다. 범위 밖에 있어서 조용한 것은 정상이다.

### 추정기

- **v0 (MVP):** 추측 항법(dead reckoning). 마지막 확인 위치에서 계획 경로를 따라 속도 × 시간만큼 이동시킨다. 불확실성 반경은 `r(t) = r0 + k · Δt`이고, `k`는 속도 오차와 해류 불확실성에서 정한다.
- **v1:** 칼만 필터, 해류 추정 반영.
- **v2:** 음향 거리 측정(USBL 등), 기체 간 상대 거리 융합.

---

## 5. 명령과 승인

```
Proposal ─▶ 위험 등급 판정 ─▶ (필요하면) 사람 승인 ─▶ 기체별 발송 대기열
        ─▶ 다음 통신 때 전달 ─▶ 수신 확인(ACK) ─▶ 완료 / 실패 / 만료
```

| 등급 | 예 | 승인 |
|---|---|---|
| L0 정보 | 상태 변화 알림 | 없음 (표시만) |
| L1 자동 허용 | 보고 주기 변경, 기체 정지(`HOLD`) | 없음 (기록만). 정지는 승인을 기다리지 않는다 |
| L2 운용자 승인 | 레인 재배정, 임무 변경, 정지한 기체의 재개(`RESUME`) | 운용자 |
| L3 책임자 승인 | 임무 중단, 복귀, 시동을 걸고 재개, 구역 경계 변경 | 책임자 |

- 승인 기록에는 승인자가 **그때 본 상태**의 참조(`seen_state_ref`)를 남긴다. "오래된 정보를 보고 승인했다"는 것도 나중에 확인할 수 있어야 한다.
- 명령은 **만료 시각**을 가진다. 기체가 너무 늦게 받은 명령은 실행하지 않는다.
- 무장·표적·교전 관련 명령 타입은 스키마에 **존재하지 않는다.**

---

## 6. 어댑터 인터페이스

```python
class PlatformAdapter(Protocol):
    adapter_id: str

    async def connect(self) -> None: ...
    def observations(self) -> AsyncIterator[Observation]: ...
    async def send(self, cmd: Command) -> DeliveryResult: ...
    def capabilities(self) -> Capabilities: ...
```

### 첫 실장비 어댑터: MAVLink

공개형 소형 기체(예: ArduSub 기반 ROV, ArduRover 기반 소형 USV)는 MAVLink로 말한다. 시험은 실장비 전에 ArduPilot SITL(소프트웨어 시뮬레이터)로 한다.

| MAVLink 메시지 | MAI-OS 관측 |
|---|---|
| `HEARTBEAT` | 링크 생존, 모드, 시스템 상태 |
| `GLOBAL_POSITION_INT` | 위치·고도/수심 (수중에서는 DVL·USBL 같은 별도 위치 센서가 있어야 의미 있음) |
| `VFR_HUD` | 헤딩, 속도 |
| `SYS_STATUS`, `BATTERY_STATUS` | 배터리, 센서 상태 |
| `MISSION_*` 프로토콜 | 경로(레인) 업로드 |

---

## 7. 저장과 메시지

- **MVP:** 단일 프로세스 안의 asyncio 이벤트 버스, PostgreSQL + PostGIS. 이벤트 테이블은 추가만 가능.
- **스키마:** Pydantic 모델이 기준이다. 여기서 JSON Schema를 자동 생성해 콘솔과 외부 연동의 계약으로 쓴다. 모든 메시지에 `schema_version`.
- **확장 시:** 선상·육상 간에는 NATS 또는 MQTT, 시계열이 커지면 TimescaleDB, 육상 데이터센터 규모가 되면 Kafka.

---

## 8. 보안 기본선 (MVP부터)

- 로그인과 역할: 관찰자 / 운용자 / 책임자
- 모든 명령과 승인을 감사 기록 (누가, 언제, 어떤 상태를 보고)
- 어댑터 연결 인증 키, TLS
- 이후: 명령 서명, 망 분리 배포, 방산 보안 요구사항

---

## 9. 기술 스택 결정 (MVP)

| 영역 | 선택 | 이유 | 원래 제안 |
|---|---|---|---|
| 코어·API | Python 3.12, FastAPI, asyncio | 시뮬레이션, AI, 해양 라이브러리, MAVLink(pymavlink)가 모두 파이썬이다. 1인 개발은 언어를 하나로 줄이는 게 유지보수에 가장 크다 | Kotlin / Spring Boot |
| 데이터 | PostgreSQL 16 + PostGIS | 원래 제안과 같음 | 같음 |
| 실시간 | WebSocket | 같음 | 같음 |
| 콘솔 | TypeScript + three.js (기존 콘솔 코드 재사용), 패널 UI는 저장소 CLAUDE.md의 Astryx 규칙 | 이미 만든 3D 화면 활용 | — |
| 배포 | Docker Compose, 노트북 1대 | 배 위 오프라인 운용 | Docker / Kubernetes |
| 테스트 | pytest, 시나리오 자동 판정, Playwright 스모크 | | |

**Kotlin은 언제?** 방산 협력사가 JVM을 요구하거나 코어 성능이 실제 문제가 될 때. 스키마로 경계를 정해 두면 코어만 바꿀 수 있다.

---

## 10. 확장 경로

- ROS 2 브리지 (현장 실증 단계)
- MOOS-IvP 등 해양 자율 프레임워크와의 연동 검토
- 표준 검토: JAUS, NATO STANAG 4817 ⚠(범위 확인 필요), 조사 데이터 출력용 IHO S-100
