# MAI-OS

해양 무인체 선단 운용 코어. 설계 문서: [`../docs/mai-os/`](../docs/mai-os/) · 개발 지시서: [`03-mvp-spec.md`](../docs/mai-os/03-mvp-spec.md)

## 진행 상황

| 마일스톤 | 상태 |
|---|---|
| M0 뼈대 (Clock, /health, CI, Docker Compose) | ✅ |
| M1 데이터 정의, 추가 전용 이벤트 기록, 재생 | ✅ |
| M2 시뮬레이터 + SimAdapter | ⏳ |
| M3 상태 엔진 | ⏳ |
| M4 임무, 선단, 승인 | — |
| M5 API와 콘솔 | — |
| M6 MAVLink 어댑터 | — |

## 실행

```bash
pip install -e ".[dev]"
pytest -q                      # PostgreSQL 테스트는 MAIOS_TEST_DATABASE_URL이 있을 때 실행
docker compose up              # API: http://localhost:8000/health
python scripts/export_schema.py  # schema-json/ 갱신
```
