# MAI-OS

해양 무인체 선단 운용 코어. 설계 문서: [`../docs/mai-os/`](../docs/mai-os/) · 개발 지시서: [`03-mvp-spec.md`](../docs/mai-os/03-mvp-spec.md)

## 진행 상황

| 마일스톤 | 상태 |
|---|---|
| M0 뼈대 (Clock, /health, CI, Docker Compose) | ✅ |
| M1 데이터 정의, 추가 전용 이벤트 기록, 재생 | ✅ |
| M2 시뮬레이터 + SimAdapter | ✅ |
| M3 상태 엔진 | ✅ |
| M4 임무, 선단, 승인 | ✅ |
| M5 API와 콘솔 | ✅ |
| M6 MAVLink 어댑터 | ✅ (ArduPilot 4.7.3 SITL Rover·Sub로 실제 확인, 자동 테스트는 가짜 기체) |

## 실행

```bash
pip install -e ".[dev]"
pytest -q                      # PostgreSQL 테스트는 MAIOS_TEST_DATABASE_URL이 있을 때 실행
python scripts/export_schema.py  # schema-json/ 갱신
```

### 콘솔 띄우기 (M5)

```bash
cd console && npm ci && npx vite build && cd ..   # 콘솔을 console/dist 로 빌드
uvicorn maios.api.app:app --port 8000              # http://localhost:8000
node console/e2e/smoke.mjs http://localhost:8000   # 브라우저 스모크 테스트 (새로 띄운 서버 기준)
```

개발 중에는 `npm run dev` (포트 5173)가 `/api`, `/ws`를 8000으로 넘긴다.
시뮬레이션은 **일시정지 상태로 시작**한다. 화면 아래 "재개"를 누르거나 `MAIOS_AUTOPLAY=1`로 바로 시작한다.

| 환경변수 | 뜻 |
|---|---|
| `MAIOS_SCENARIO` | 시나리오 파일 (기본 `scenarios/auv2_failure.yaml`) |
| `MAIOS_DATABASE_URL` | 있으면 이벤트를 PostgreSQL에 기록한다. 서버를 띄울 때마다 새 스키마(`run_날짜_시각`)를 쓴다 |
| `MAIOS_USERS` | `이름:권한:토큰` 목록 (토큰이 비었거나 겹치면 서버가 뜨지 않는다). 기본값은 **로컬 시연용** 계정(열람·운용자·감독자) — 배포 시 반드시 바꾼다 |
| `MAIOS_CONSOLE_DIST` | 콘솔 빌드 위치 |
| `MAIOS_LIVE_CONFIG` | 있으면 시뮬레이터 대신 **MAVLink 기체**로 운용한다 (아래 M6). 예: `scenarios/live_sitl.yaml` |

`docker compose up`은 콘솔까지 빌드해서 http://localhost:8000 에 올린다.

### API

모든 `/api` 경로는 `Authorization: Bearer <토큰>`이 필요하고 (WebSocket은 `?token=`), 권한은 서버가 토큰으로 정한다.

| 경로 | 권한 | 내용 |
|---|---|---|
| `GET /api/state` | 열람 | 현재 화면 전체 (기체, 임무, 제안, 최근 이벤트). `?truth=true`는 시뮬레이터의 실제 위치도 포함 |
| `GET /api/events?from_seq=&limit=` | 열람 | 이벤트 기록 |
| `GET /api/replay?until_seq=` | 열람 | 그 시점까지의 기록으로 되살린 화면 |
| `GET /api/seabed` | 열람 | 해저 지형 격자 (3D용) |
| `POST /api/proposals/{id}/decision` | 운용자 이상 | `{decision: APPROVE\|REJECT, seen_state_ref}`. 위험도별 결정 권한은 명령 게이트가 다시 검사한다 (409) |
| `POST /api/assets/{id}/reassign` | 운용자 이상 | 해당 기체의 남은 측선을 다른 기체에 넘기는 제안 만들기 |
| `POST /api/assets/{id}/order` | 운용자 이상 | `{type: HOLD\|RETURN_HOME\|RESUME}`. 정지는 바로 나가고, 재개는 운용자 승인(L2), 귀환은 감독자 승인(L3)을 기다린다. 멈춰 있지 않은 기체의 재개는 409 |
| `POST /api/plan/propose` | 운용자 이상 | 초기 배정이 반려되거나 만료됐을 때 배정 안 된 측선을 다시 제안 |
| `POST /api/sim/control` | 운용자 이상 | `{speed, paused}` |
| `WS /ws` | 열람 | 약 5 Hz로 `state` 전송 |

`seen_state_ref`는 승인하는 사람의 화면이 보여 주던 이벤트 번호이고, 감사 기록에 남는다.

## M3 시나리오 결과 (`scenarios/auv2_failure.yaml`, 3,600초)

- AUV-2 고장(300초) → **358초에 손실 의심 판정** (마지막 수신 후 60초). 정상 기체 오판 0건.
- 연락이 끊긴 동안(최대 800초) 실제 위치가 불확실성 원 안에 있던 비율: **100%** (표본 3,409개, 최대 오차 14.9 m)
- 주의: 시뮬레이터의 기체는 자기 위치를 완벽히 알고 움직인다. 실제 AUV는 관성항법 오차가 쌓이므로,
  다음 단계에서 시뮬레이터에 항법 오차를 넣고 불확실성 증가율(`k_mps`)을 다시 맞춘다.

## M4 시나리오 결과 (같은 시나리오, 승인 자동 처리)

- 초기 레인 20개 배정은 **운용자 승인(L2) 뒤에만** 기체로 전달된다. 승인 전에는 아무것도 나가지 않는다.
- 358초 AUV-2 손실 의심 → 남은 레인 5개 **재배정 제안 1건** (AUV-1 2개, AUV-3 2개, AUV-4 1개, 끝나는 시각이 가장 빠른 기체 우선. 지금 통신 중인 기체를 먼저 고른다).
  같은 제안에 AUV-2용 레인 취소 명령도 들어 있어, AUV-2가 나중에 살아나도 같은 레인을 두 번 하지 않는다.
- 승인된 명령은 기체별 대기열에서 기다리다 **그 기체의 보고를 받은 순간에** 전달되고, 기체의 수신 확인(ACK)으로 닫힌다.
- 결과: **레인 20개 모두 완료, 중복 0건**, 5,260초에 임무 종료. 이벤트 34,224건을 재생하면 같은 임무 상태가 나온다. 같은 조건으로 두 번 돌리면 이벤트 기록이 한 글자도 다르지 않다.
- 결정 전에 기체가 다시 연락되면 재배정 제안은 자동 만료되고 레인은 원래 기체로 돌아간다. 운용자가 거절한 뒤에 돌아와도 마찬가지다.
- 넘겨받을 기체가 없으면 포기하지 않고, 통신 중인 기체가 생기는 즉시 다시 제안한다.
- 형식이 잘못된 메시지는 기록(`INPUT_REJECTED`)만 남기고 운용을 멈추지 않는다.
- 기체는 일이 끝나면 출발점으로 돌아와 완료를 보고한다. 위치 추정도 이 복귀 경로를 따른다.

### 실제 기체·SITL 연결 (M6)

`adapters/mavlink/`가 ArduPilot 기체(SITL 또는 실기체)를 같은 코어에 붙인다. 설정은 `scenarios/live_sitl.yaml` 참고.

```bash
# 1) ArduPilot SITL (예: 소형 선박 Rover). ardupilot 소스에서:
sim_vehicle.py -v Rover --out udp:127.0.0.1:14550
# 2) 콘솔 서버를 실시간 모드로
MAIOS_LIVE_CONFIG=scenarios/live_sitl.yaml uvicorn maios.api.app:app --port 8000
```

SITL 바이너리만 있으면 소스 빌드 없이도 된다 (`firmware.ardupilot.org/Rover/stable/SITL_x86_64_linux_gnu/ardurover`).
`./ardurover --model rover --home 35.0777,129.0836,0,0 -I0` 로 띄우면 `tcp:127.0.0.1:5760`에 붙는다
(설정의 `connection`을 `tcp:127.0.0.1:5760`으로 바꾼다).

SITL이 없을 때는 프로토콜만 흉내 내는 가짜 기체로 같은 흐름을 볼 수 있다 (물리 시뮬레이터가 아니다):

```bash
python -m sim.mavlink_fake --connection udpout:127.0.0.1:14550 --start 0,-120
```

| MAVLink | MAI-OS |
|---|---|
| `GLOBAL_POSITION_INT` | 위치 (로컬 ENU, `origin` 기준), AUV/ROV는 수심 |
| `VFR_HUD` | 속도, 방위 |
| `SYS_STATUS`, `BATTERY_STATUS` | 배터리 (-1 = 모름은 보고하지 않음) |
| `HEARTBEAT` | 비행 모드·시동 상태 → 임무 상태 (AUTO+시동 = 수행 중, HOLD, RTL = 복귀) |
| `MISSION_CURRENT`, `MISSION_ITEM_REACHED` | 현재 측선·웨이포인트, 측선 완료 (기체가 그 자리에 있고 다음 하트비트도 시동 상태일 때만 인정) |
| 승인된 `ASSIGN_TASK`/`CANCEL_TASK` | `MISSION_COUNT` → `MISSION_ITEM_INT` → `MISSION_ACK` 로 **미션 전체를 다시 업로드** |
| `HOLD`, `RETURN_HOME`, `RESUME` | `DO_SET_MODE` (HOLD 또는 Sub의 POSHOLD, RTL, AUTO). ArduSub에는 RTL이 없어 GUIDED와 `DO_REPOSITION`으로 데려온다 |

- 명령은 기체가 **실제로 받아들였을 때만** ACKED가 된다. 기체가 거부하면 사유와 함께 **FAILED**가 되어 승인함과 이벤트 목록에 보인다.
  전달 중에 연결이 끊기거나 조용해진 명령은 다시 들릴 때 재시도하고, 유효 시간이 지나면 EXPIRED가 된다.
- 기체가 받지 못한 측선(FAILED, EXPIRED)은 "담당 없음"이 되고 다시 제안된다. 승인 없이는 다시 나가지 않는다.
- **운용자의 정지(`HOLD`, `RETURN_HOME`)는 유지된다.** 그 뒤에 계획이 바뀌면 업로드만 하고 출발하지 않는다.
  `RESUME`이나 조종기·지상국의 AUTO 전환으로 풀린다. 측선 취소 때문에 멈춰 있던 기체가 출발하는 일도 없다.
- 정지·귀환은 대기 중인 다른 명령보다 먼저 나간다. 새로 내리면 아직 전달되지 않은 이전 정지·귀환·재개는 취소된다.
- **재개(`RESUME`)**: 정지했던 기체는 가던 웨이포인트로 이어 간다. 귀환했던 기체는 빈 구간이 남지 않게 하던 측선을 처음부터 다시 간다.
  시동이 꺼져 있으면 `auto_start` 기체만 시동을 걸고, 아니면 사유와 함께 FAILED. 재개를 요청한 뒤 새로 정지시키면 그 요청은 취소된다.
- **잠수정의 귀환**: 제자리에서 `return_alt_m`(기본 -1 m)까지 떠오른 뒤 기체의 홈(시동을 건 자리)으로 수평 이동하고 거기서 위치를 유지한다.
  비스듬히 오면 해저 경사면에 닿을 수 있어서다. 상승이 끝난 뒤의 이동은 링크가 살아 있어야 시작되며, 끊기면 떠오른 자리에서 기다린다.
  수면 가까이로 오므로 **다른 배가 다니는 곳에서는 `return_alt_m`을 그에 맞게 정한다.**
- 같은 시스템 번호를 쓰는 짐벌, 보조 컴퓨터의 메시지는 무시한다 (`component_id`의 자동조종장치만 듣는다).
- **시동·AUTO 전환은 자동으로 하지 않는다.** 기체 설정에 `auto_start: true`를 줘야 업로드 직후 시동을 걸고 AUTO로 바꾼다.
- ArduPilot의 사전 점검(pre-arm)이 시동을 거부하면 이벤트 목록에 기체가 준 사유가 보인다
  (예: `auto_start: the vehicle refused to arm: PreArm: 3D Accel calibration needed`). 미션 업로드는 이미 끝난 뒤라 명령은 ACKED다.
  기본 파라미터 없이 띄운 SITL은 가속도계 보정이 없어 이 점검에 걸린다: `MAV_CMD_PREFLIGHT_CALIBRATION`(param5=4)로 한 번 보정하거나
  ArduPilot의 `Tools/autotest/default_params/rover.parm`을 `--defaults`로 준다.
- 주행 중에 계획이 바뀌면 **정지 → 업로드 → 첫 측선부터 → AUTO 재개** 순서로 한다. ArduPilot은 업로드 뒤에도 현재 번호를 유지해서
  그대로 두면 다른 측선을 가리킨다. 끝난 측선은 빼고 올리며, 진행 중이던 측선은 그 측선의 처음부터 다시 간다. 업로드가 실패하면 정지한 채로 둔다.
- ArduSub는 시동이 꺼지는 순간(통신 두절 안전장치 등) 남은 웨이포인트를 전부 "도달"로 보고한다. 그래서 도달 보고만으로는 측선을 완료로 치지 않는다.
- SITL을 `--speedup 5`처럼 빠르게 돌리면 1초마다 보내는 하트비트가 기체 시간으로 5초 간격이 되어 이 안전장치가 걸린다. 2배속 이하로 쓴다.
- 기체 연결(TCP 등)이 끊기거나 아직 없으면 1초 간격으로 계속 다시 연결한다.
- 이벤트 저장소(PostgreSQL)가 끊겨도 운용은 계속된다. 못 쓴 이벤트는 순서대로 기다렸다가 복구되면 저장되고, 그동안 콘솔에 표시된다.
- 하트비트가 5초 없으면 명령은 UNREACHABLE이 되어 대기하고, 다시 들리면 전달된다. 상태는 기존 규칙대로 STALE → LOST_SUSPECT/OUT_OF_RANGE 로 바뀐다.
- 실시간 모드에는 배속, 일시정지, 시뮬레이터 실제 위치가 없다 (`POST /api/sim/control`은 409).
- 해저 지형은 아직 연결하지 않아 콘솔은 평평한 바닥(`flat_depth_m`)을 그린다.
- 하트비트만 오고 위치가 없는 기체(수중 항법 센서가 없는 ROV 등)는 관측이 없어 LIVE가 되지 않는다.
