"""Write JSON Schema files for every data contract into schema-json/."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from maios.schema import ALL_MODELS  # noqa: E402


def main() -> None:
    out = Path(__file__).resolve().parents[1] / "schema-json"
    out.mkdir(exist_ok=True)
    for name, model in ALL_MODELS.items():
        path = out / f"{name}.schema.json"
        path.write_text(json.dumps(model.model_json_schema(), indent=2, ensure_ascii=False) + "\n")
        print(path.relative_to(out.parent))


if __name__ == "__main__":
    main()
