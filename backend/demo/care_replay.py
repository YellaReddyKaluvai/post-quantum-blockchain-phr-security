"""Run from backend with PYTHONPATH=. python demo/care_replay.py."""

import json
from pathlib import Path
from app.care_demo import report

if __name__ == "__main__":
    result = report()
    page = (
        Path(__file__)
        .with_suffix(".html")
        .read_text()
        .replace("__RESULTS__", json.dumps(result))
    )
    output = Path("QuantumCare-CARE-MW.html")
    output.write_text(page, encoding="utf-8")
    print(output.resolve())
