# MAI-OS

해양 무인체 선단 운용 코어. 설계 문서: [`../docs/mai-os/`](../docs/mai-os/) · 개발 지시서: [`03-mvp-spec.md`](../docs/mai-os/03-mvp-spec.md)

## 진행 상황

| 마일스톤 | 상태 |
|---|---|
| M0 뼈대 (Clock, /health, CI, Docker Compose) | ✅ |
| M1 데이터 정의, 추가 전용 이벤트 기록, 재생 | ✅ |
| M2 시뮬레이터 + SimAdapter | ✅ |
| M3 상태 엔진 | ✅ |
| M4 임무, 선단, 승인 | ⏳ 다음 |
| M5 API와 콘솔 | — |
| M6 MAVLink 어댑터 | — |

## 실행

```bash
pip install -e ".[dev]"
pytest -q                      # PostgreSQL 테스트는 MAIOS_TEST_DATABASE_URL이 있을 때 실행
docker compose up              # API: http://localhost:8000/health
python scripts/export_schema.py  # schema-json/ 갱신
```

## M3 시나리오 결과 (`scenarios/auv2_failure.yaml`, 3,600초)

- AUV-2 고장(300초) → **358초에 손실 의심 판정** (마지막 수신 후 60초). 정상 기체 오판 0건.
- 연락이 끊긴 동안(최대 800초) 실제 위치가 불확실성 원 안에 있던 비율: **100%** (표본 3,409개, 최대 오차 14.9 m)
- 주의: 시뮬레이터의 기체는 자기 위치를 완벽히 알고 움직인다. 실제 AUV는 관성항법 오차가 쌓이므로,
  다음 단계에서 시뮬레이터에 항법 오차를 넣고 불확실성 증가율(`k_mps`)을 다시 맞춘다.
