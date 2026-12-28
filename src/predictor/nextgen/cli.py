"""Foresight private application. Machine commands write exactly one JSON object to stdout."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import PROTOCOL
from .common import Config, dumps, safe_error
from .db import Ledger


class _SingleValue(argparse.Action):
    """Avoid silently changing the target or operation when composing commands."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            namespace.ambiguous = True
        setattr(namespace, self.dest, values)


def parser():
    p = argparse.ArgumentParser(prog="foresight-lab", allow_abbrev=False, description=__doc__)
    p.add_argument("--home", type=Path, help="私有数据目录，默认 data/nextgen")
    s = p.add_subparsers(dest="command", required=True)
    s.add_parser("audit", help="在只读快照里复验签发、揭晓和损失")
    s.add_parser("research-check", help="从实际读取记录核对研究引文与数值方向")
    s.add_parser("reviews", help="列出新协议待复核记录和原始编号")
    s.add_parser("triage", help="按问题归并待办，优先列出需要人工处理的正式争议")
    old = s.add_parser("legacy-review", allow_abbrev=False, help="核查旧档或确认已读，不改标签")
    old.add_argument("question_id")
    mark = old.add_mutually_exclusive_group()
    mark.add_argument("--checked", metavar="TICKET", action=_SingleValue, help="记录已核查该版本")
    mark.add_argument(
        "--reopen", metavar="TICKET", action=_SingleValue, help="让该版本重新进入待办"
    )
    effort = s.add_parser(
        "maintenance", allow_abbrev=False, help="查看或记录自报的月累计人工维护时间"
    )
    effort.add_argument("--month", action=_SingleValue, help="UTC 月份 YYYY-MM，默认本月")
    effort.add_argument("--minutes", type=int, action=_SingleValue, help="本月累计分钟数")
    effort.add_argument("--ticket", action=_SingleValue, help="同一月份上次读取的回执")
    s.add_parser("connections", help="只读查看仍有效的事件关联与证据")
    s.add_parser("sync-connections", help="在本机按已封存的研究与日程核对事件关联")
    s.add_parser("recheck-reviews", help="按原始判据和原件重新核查全部待办")
    for action in ("review", "review-note"):
        review = s.add_parser(action, help="读取本机复核档案或添加单行意见")
        review.add_argument("question_id")
        review.add_argument("review_id")
        if action == "review-note":
            review.add_argument(
                "--evidence", action="append", default=[], help="待办已有的证据编号"
            )
            review.add_argument(
                "--handoff", action="store_true", help="登记本机转交标志，不发送消息"
            )
            review.description = "从标准输入接收一行复核说明，最多 1000 字，不得包含凭据。"
    s.add_parser("ablations", help="只读查看局部研究方法消融对照")
    s.add_parser("challengers", help="只读核对候选方法与同题专业模型")
    s.add_parser("feasibility", help="只读核对七天检验的样本缺口、时钟风险和统计边界")
    s.add_parser("register-delivery", help="在本机一次性登记未来周软件交付诊断实验")
    s.add_parser("delivery", help="只读复算未来周交付对照，单独查看某个观察周").add_argument(
        "--slot", help="观察编号 week_…"
    )
    s.add_parser("calendar-status", help="只读查看 FRED 日期交叉核对及未确定项")
    s.add_parser("checkpoints", help="核对未决评测题的签发截面及同轮对照").add_argument(
        "--horizon", default="7d", choices=["30d", "7d", "1d"]
    )
    for name in (
        "init",
        "health",
        "check",
        "digest",
        "evolve",
        "demo",
        "watchlist",
        "calendars",
        "hypotheses",
        "load-calendar-2027",
    ):
        s.add_parser(name)
    s.add_parser("dashboard").add_argument(
        "--port", type=int, help="只允许本机，默认重用项目已确认的看板端口"
    )
    s.add_parser("reader-id", help="在常在线主机上读取账本标识")
    query = s.add_parser("ask", allow_abbrev=False)
    query.add_argument("--json", required=True, action=_SingleValue, help="单个 JSON 对象")
    query.add_argument(
        "--reader",
        action=_SingleValue,
        metavar="PORT/ID",
        help="通过本机回环转发端口只读查询指定主机",
    )
    cycle = s.add_parser("cycle")
    cycle.add_argument("--existing", action="store_true")
    cycle.add_argument("--limit", type=int, default=32)
    cycle.add_argument("--seconds", type=int, default=600)
    for name in ("settle", "detail", "replay", "quote", "compensate", "issue"):
        s.add_parser(name).add_argument("id")
    for name in ("backup", "export"):
        s.add_parser(name).add_argument("--dest", type=Path)
    for name in ("verify", "restore"):
        cmd = s.add_parser(name)
        cmd.add_argument("archive", type=Path)
        cmd.add_argument("--sha256")
        if name == "restore":
            cmd.add_argument("--target", required=True, type=Path, help="独立空目录")
    cmd = s.add_parser("report")
    cmd.add_argument("--cohort", default="benchmark", choices=["benchmark", "autonomous", "user"])
    cmd.add_argument("--horizon", default="7d", choices=["first", "30d", "7d", "1d", "final"])
    cmd.add_argument("--reference", default="baseline")
    cmd.add_argument("--arm", default="official")
    cmd.add_argument("--all-inputs", action="store_true", help="纳入非严格盲测，仅供探索分析")
    cmd = s.add_parser("discover")
    cmd.add_argument("domain", choices=["tech", "macro", "supply", "price", "corporate"])
    cmd = s.add_parser("panel")
    cmd.add_argument("adapter")
    return p


def execute(args, db: Ledger):
    k = args.command
    if getattr(args, "ambiguous", False):
        raise ValueError("请勿重复指定同一选项。")
    if k in ("legacy-review", "maintenance"):
        from . import maintenance

        if k == "legacy-review":
            return maintenance.legacy_review(
                db, args.question_id, checked=args.checked, reopen=args.reopen
            )
        return maintenance.month(db, args.month, minutes=args.minutes, ticket=args.ticket)
    if k == "reader-id":
        from .reader import identity

        return dict(identity=identity(db), protocol=PROTOCOL)
    if k == "feasibility":
        from .feasibility import report

        return report(db)
    if k == "checkpoints":
        from .checkpoints import report

        return report(db, args.horizon)
    if k == "register-delivery":
        from .delivery_cohort import register

        return register(db)
    if k == "delivery":
        from .delivery_weeks import report

        return report(db, slot_id=args.slot)
    if k == "triage":
        from .triage import summary

        with db.tx() as t:
            return summary(t, db.now())
    if k in ("reviews", "review", "review-note", "recheck-reviews"):
        from . import review

        if k == "reviews":
            with db.tx() as t:
                return review.list_reviews(t)
        if k == "review":
            return review.review_detail(db, args.question_id, args.review_id)
        if k == "recheck-reviews":
            return review.recheck_reviews(db)
        if hasattr(sys.stdin, "reconfigure") and not sys.stdin.isatty():
            sys.stdin.reconfigure(encoding="utf-8-sig", errors="strict")
        note = sys.stdin.readline(1003)
        if not sys.stdin.isatty() and sys.stdin.read(1):
            raise ValueError("复核说明仅允许一行")
        return review.add_note(
            db,
            args.question_id,
            args.review_id,
            note=note.removesuffix("\n").removesuffix("\r"),
            evidence_ids=args.evidence,
            action="handoff" if args.handoff else "note",
        )
    if k == "research-check":
        from .grounding import audit as research_check

        return research_check(db)
    if k in ("connections", "sync-connections"):
        from . import connections

        return connections.report(db) if k == "connections" else connections.refresh(db)
    if k == "challengers":
        from .shadow import report

        return report(db)
    if k == "calendar-status":
        from .calendar_crosscheck import status

        return status(db)
    if k == "ablations":
        from .ablations import report

        return report(db)
    if k == "audit":
        from .audit import audit

        return audit(db)
    if k == "init":
        new = db.init()
        return dict(
            installed=new,
            protocol=PROTOCOL,
            engine="postgresql" if db.pg else "sqlite",
            tables=db.integrity(),
        )
    if k == "health":
        from .views import status

        return status(db)
    if k == "check":
        from .evidence import EvidenceStore

        counts = db.integrity()
        with db.tx() as t:
            for row in t.all("SELECT DISTINCT digest FROM evidence"):
                EvidenceStore(db).body(row)
        return {"verified": True, "counts": counts}
    if k == "watchlist":
        from .carry import import_watchlist

        return import_watchlist(db)
    if k == "cycle":
        from .operations import cycle

        if args.seconds < 1 or not 1 <= args.limit <= 1000:
            raise ValueError("invalid cycle limits")
        return cycle(db, new=not args.existing, limit=args.limit, seconds=args.seconds)
    if k == "ask":
        from .interaction import Request, ask

        if getattr(args, "reader", None) is not None:
            raise ValueError("不允许把只读主机请求转入本地账本")
        return ask(db, Request.model_validate_json(args.json))
    if k == "issue":
        from .events import question
        from .forecasting import issue

        q, _, params = question(db, args.id)
        if params.get("operational_validation") or q["cohort"] == "benchmark":
            raise ValueError("固定评测题不接受手动改报")
        return issue(db, args.id, reason="人工触发研究", manual=True)
    if k == "quote":
        from .market import observe

        return observe(db, args.id)
    if k == "panel":
        from .discovery import panel_one

        return panel_one(db, args.adapter)
    if k == "discover":
        from .discovery import discover

        return discover(db, args.domain, widen=True)
    if k == "settle":
        from .settlement import settle

        return settle(db, args.id)
    if k == "detail":
        from .views import detail

        return detail(db, args.id)
    if k == "replay":
        from .evidence import replay

        return replay(db, args.id)
    if k == "evolve":
        from .science import evolve

        return evolve(db)
    if k == "demo":
        from .evolution import run_demo

        return run_demo()
    if k == "compensate":
        from .jobs import compensate

        return {"queued": compensate(db, args.id)}
    if k == "digest":
        from .operations import digest

        return digest(db)
    if k == "report":
        from .science import report

        return report(
            db, args.cohort, args.horizon, args.reference, strict=not args.all_inputs, arm=args.arm
        )
    if k in ("backup", "verify", "export", "restore"):
        from .backup import analytics, backup, restore, verify

        if k == "verify":
            return verify(args.archive, expected_sha256=args.sha256)
        if k == "restore":
            if args.target.resolve() == db.home:
                raise ValueError("禁止覆盖原库，请使用新的独立目录")
            config = Config.model_construct(home=args.target, database_url=None)
            return restore(args.archive, Ledger(config), expected_sha256=args.sha256)
        return (backup if k == "backup" else analytics)(db, args.dest)
    if k == "dashboard":
        import http.client
        import os
        import socket

        import uvicorn

        from predictor.web.server import create_app, serve_private

        from .common import dashboard_instance

        app = create_app()
        app.state.next_config = db.config
        if args.port is None and os.name != "nt":
            # systemd owns this port. A collision must fail the unit instead of
            # treating a different process as an already running service.
            uvicorn.run(app, host="127.0.0.1", port=8765, log_level="warning", access_log=False)
            return {"status": "stopped"}

        if args.port is None:
            try:
                args.port = int((db.home / "dashboard.port").read_text(encoding="ascii"))
            except (OSError, ValueError):
                args.port = 8765
        if not 1024 <= args.port <= 65535:
            raise ValueError("invalid loopback port")
        # Windows may time out rather than promptly reject a request to an
        # unused loopback port. Only contact an existing listener on collision.
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                if os.name == "nt":
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                probe.bind(("127.0.0.1", args.port))
        except OSError:
            connection = http.client.HTTPConnection("127.0.0.1", args.port, timeout=2)
            try:
                connection.request("GET", "/api/health")
                response = connection.getresponse()
                if (
                    response.status == 200
                    and response.getheader("X-Foresight") == "private-v2"
                    and response.getheader("X-Foresight-Instance") == dashboard_instance(db.home)
                ):
                    return dict(status="running", url=f"http://127.0.0.1:{args.port}/")
            except (OSError, http.client.HTTPException):
                raise ValueError("本机端口不可用或无法确认服务身份，请检查 --port") from None
            finally:
                connection.close()
            raise ValueError("端口已被其他服务占用，请使用 --port 选择本机端口")
        serve_private(app, args.port)
        return {"status": "stopped"}
    if k == "calendars":
        from .calendars import refresh

        return refresh(db)
    if k == "load-calendar-2027":
        from .calendars import install_reference

        return {"reference": install_reference(db)}
    if k == "hypotheses":
        from .hypothesis_review import review
        from .sources import Feeds

        return review(db, feeds=Feeds(db))
    raise ValueError("unsupported command")


def main(argv=None):
    p = parser()
    args = p.parse_args(argv)
    try:
        if getattr(args, "ambiguous", False):
            raise ValueError("请勿重复指定同一选项。")
        remote = getattr(args, "reader", None)
        if remote is not None:
            from .reader import read_packet

            if args.home or args.command != "ask":
                raise ValueError("只读主机查询不能同时指定本地账本或写操作")
            packet = read_packet(remote, args.json)
            result = packet["result"]
        else:
            config = Config(home=args.home) if args.home else Config()
            if args.home:
                # An explicit --home selects an isolated target, never an inherited production DSN.
                config.database_url = None
            result = execute(args, Ledger(config))
        ok = True
        if args.command == "health":
            ok = result["status"] == "ok"
        if args.command == "calendars":
            ok = not result.get("errors")
        if args.command == "cycle":
            ok = not any(job["status"] in ("failed", "retry") for job in result["jobs"])
        if args.command == "research-check":
            clocks = result["request_clocks"]
            ok = not (
                clocks["late"]
                or clocks["unconfirmed"]
                or result["delivery"]["unconfirmed"]
                or result["zero_shot"]["unconfirmed"]
            )
        reply = {"ok": ok, "result": result}
        if remote is not None:
            reply.update(
                reader=remote,
                read_only=True,
                as_of=packet["as_of"],
                request_sha256=packet["request_sha256"],
            )
        if args.command == "ask":
            from .interaction import Request
            from .presentation import grounded_answer

            text = grounded_answer([Request.model_validate_json(args.json).action], [reply], "")
            if text:
                reply["display"] = text
        output = dumps(reply)
    except Exception as exc:
        from pydantic import ValidationError

        message = (
            "请求参数或配置无效，请检查操作、字段、时间和数据源。"
            if isinstance(exc, ValidationError)
            else safe_error(exc)
        )
        ok = False
        output = dumps({"ok": False, "reason": message})
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    print(output)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
