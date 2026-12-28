"""兼容 pi 的 --sample 入口。仅回放公开历史数据，不调用付费模型或写入数据库。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from predictor.nextgen.benchmark import main

if __name__ == "__main__":
    raise SystemExit(main())
