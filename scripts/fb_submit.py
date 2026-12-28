"""生成 ForecastBench 本地草稿。上传及官方接收均需另行确认。

--dry-run --sample FILE 仅把指定的预测数组转换为临时草稿，不联网、开库或记账。
"""

import argparse
import json
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from predictor.config import Settings
from predictor.data.forecastbench_official import (
    LEDGER_SOURCE_TAG,
    fetch_open_questions,
    load_ledger,
    record_submissions,
    resolve_api_token,  # noqa: F401 旧脚本导入接口，草稿不需要提交凭据
    submit_predictions,
)
from predictor.data.gdelt_source import GDELTSource
from predictor.data.newsapi_source import NewsAPISource
from predictor.data.storage import Storage
from predictor.llm.client import LLMClient, require_legacy_network
from predictor.pipeline import run_prediction

try:
    from predictor.data.crawler_source import CrawlerSource
except ImportError:
    CrawlerSource = None  # 未实现时降级，同 daily.py


def main() -> None:
    ap = argparse.ArgumentParser(description="生成 ForecastBench 本地草稿")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--dry-run", action="store_true", help="仅用显式样本离线验证草稿")
    ap.add_argument("--sample", type=Path, help="试跑专用的预测 JSON 数组")
    ap.add_argument("--db")
    ap.add_argument("--ledger", type=Path, help="草稿记录文件（默认与数据库同目录）")
    args = ap.parse_args()

    if args.dry_run:
        if args.sample is None:
            print("[fb_submit] dry-run 未提供 --sample，未执行预测或生成草稿")
            return
        sample = json.loads(args.sample.read_text(encoding="utf-8"))
        if not isinstance(sample, list) or not all(isinstance(p, dict) for p in sample):
            ap.error("--sample 需要预测 JSON 数组")
        with TemporaryDirectory() as tmp:
            count = submit_predictions(sample[: args.limit], api_token="", out_dir=tmp)
        print(f"[fb_submit] dry-run 已验证 {count} 条临时草稿，未上传、未记账")
        return
    if args.sample is not None:
        ap.error("--sample 只能与 --dry-run 一起使用")

    require_legacy_network()
    settings = Settings()
    db = args.db or settings.db_path
    directory = Path(db).parent
    ledger_path = args.ledger or directory / "forecastbench_ledger.json"
    out_dir = directory / "forecast_sets"

    # ① 拉官方未解决题（本地 fb_seed 最新一期；网络恢复后可走 raw 降级）
    try:
        questions = fetch_open_questions(limit=args.limit)
    except Exception as e:
        print(f"[fb_submit] 拉题失败：{e}", file=sys.stderr)
        print("[fb_submit] 提示：端点/字段见 docs/forecastbench提交渠道调研.md", file=sys.stderr)
        sys.exit(1)
    if not questions:
        print("[fb_submit] 当前没有可提交的未解决题")
        return

    # ② 本地生成记录也用于去重，不能由此推断上传或接收状态。
    ledger = load_ledger(ledger_path)
    recorded_ids = {
        str(e.get("question_id")) for e in ledger if e.get("question_id") and not e.get("resolved")
    }
    todo = [q for q in questions if q.id not in recorded_ids]
    skipped = len(questions) - len(todo)
    if skipped:
        print(f"[fb_submit] 已有本地记录，跳过 {skipped} 题")
    if not todo:
        return

    # ③ 入本地题池（is_public=FALSE）+ 跑管线
    require_legacy_network()
    client = LLMClient(**settings.llm_client_kwargs)
    sources = [GDELTSource(), NewsAPISource()]
    if CrawlerSource is not None:
        sources.append(CrawlerSource())
    predictions = []
    with closing(Storage(db)) as st:
        st.create_schema()
        for q in todo:
            require_legacy_network()
            local_id = st.add_question(q.title, q.closes_at, is_public=False)
            pred = run_prediction(local_id, st, client, sources, calibrator=None)
            if pred is None:
                print(f"  跳过(无证据): {q.title}")
                continue
            predictions.append(
                {
                    "question_id": q.id,
                    "probability": pred.probability,
                    "local_question_id": local_id,
                    "title": q.title,
                    "closes_at": q.closes_at.isoformat(),
                }
            )
            print(f"  #{q.id} p={pred.probability:.3f}  {q.title}")

    if not predictions:
        print("[fb_submit] 无题可提交")
        return

    # ④ 仅生成本地草稿。
    require_legacy_network()
    try:
        generated = submit_predictions(predictions, api_token="", out_dir=out_dir)
    except Exception as e:
        print(f"[fb_submit] 生成 forecast set 失败：{e}", file=sys.stderr)
        sys.exit(1)

    # ⑤ 本地记账
    now = datetime.now(UTC).isoformat()
    entries = [
        {
            "question_id": str(p["question_id"]),
            "local_question_id": p["local_question_id"],
            "title": p["title"],
            "probability": p["probability"],
            "closes_at": p["closes_at"],
            "generated_at": now,
            "status": "generated",
            "source": LEDGER_SOURCE_TAG,
            "resolved": False,
            "outcome": None,
        }
        for p in predictions
    ]
    n = record_submissions(entries, path=ledger_path)
    print(
        f"[fb_submit] 本地草稿 {generated} 条 → {out_dir}；记账 {n} 条 → {ledger_path}。"
        "未上传，未确认官方接收。"
    )


if __name__ == "__main__":
    main()
