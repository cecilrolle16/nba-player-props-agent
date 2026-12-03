"""Run the HOU/OKC research-only smoke from the repository root."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from pipeline.live_research import main

if __name__ == "__main__":
    raise SystemExit(main())
