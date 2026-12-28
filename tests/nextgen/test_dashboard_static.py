"""新看板的静态边界和浏览器行为。浏览器所有请求均在本地拦截，绝不访问运行中的服务。"""

import asyncio
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest

from predictor.nextgen import events, views
from predictor.nextgen.common import Config
from predictor.nextgen.db import Ledger
from predictor.nextgen.evidence import EvidenceStore, Source
from predictor.nextgen.forecasting import freeze
from predictor.nextgen.research import Study
from predictor.nextgen.rules import Rule
from predictor.web import server

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src/predictor/web/static"


class _Markup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.elements = []

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


def test_single_server_injection_point_and_self_hosted_assets():
    markup = (STATIC / "next.html").read_text(encoding="utf-8")
    assert markup.count('<main id="app"></main>') == 1
    assert "alert-banner" not in markup  # 无告警时不生成假横幅
    parsed = _Markup()
    parsed.feed(markup)
    attrs = parsed.elements
    assert ("html", {"lang": "zh-CN"}) in attrs
    assert any(a.get("href") == "/legacy" for _, a in attrs)
    paths = {a.get("src") or a.get("href") for tag, a in attrs if tag in {"img", "link", "script"}}
    assert paths == {"/static/next.js", "/static/next.css", "/static/next-mark.svg"}
    for path in paths:
        assert (STATIC / Path(path).name).is_file()
    assert all(
        tag != "style" and not any(k == "style" or k.startswith("on") for k in a)
        for tag, a in attrs
    )
    assert all(a.get("src") for tag, a in attrs if tag == "script")
    policy = next(
        a["content"]
        for tag, a in attrs
        if tag == "meta" and a.get("http-equiv") == "Content-Security-Policy"
    )
    directives = dict(chunk.strip().split(maxsplit=1) for chunk in policy.split(";"))
    for key in ("script-src", "style-src", "img-src", "connect-src", "form-action"):
        assert directives[key] == "'self'"
    for key in ("default-src", "base-uri", "object-src"):
        assert directives[key] == "'none'"


def test_untrusted_data_never_becomes_markup_or_executable_code():
    script = (STATIC / "next.js").read_text(encoding="utf-8")
    for sink in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function(",
    ):
        assert sink not in script
    assert "/api/v2/overview" in script and "/api/v2/questions/" in script
    assert "/api/ops/" not in script
    assert "encodeURIComponent(id)" in script
    css = (STATIC / "next.css").read_text(encoding="utf-8")
    assert "@import" not in css and "url(" not in css
    assert "prefers-reduced-motion" in css and ":focus-visible" in css
    assert "#alert-banner" in css


@pytest.fixture
def snapshots(tmp_path, monkeypatch):
    """仅在临时 SQLite 中登记测试题并封存离线输入，不触发外部研究。"""
    clock = datetime.now(UTC)
    db = Ledger(
        Config.model_construct(
            home=tmp_path / "ledger", database_url=None, offline=True, model_enabled=False
        ),
        clock=lambda: clock,
    )
    assert not db.pg and db.init()
    no_data = views.overview(db, cohort="benchmark", horizon="7d")
    assert no_data["metrics"]["n"] == 0
    with db.tx(write=True) as t:
        eid = events.event(
            t,
            db.now(),
            entity=events.Identity("test", "one", "隔离主体"),
            subject_key="test",
            title="隔离事件",
            domain="tech",
            summary="测试摘要",
            topics=["隔离主题"],
        )
    rule = Rule(
        subject="隔离主体",
        metric="发布",
        unit="次",
        measurement="event",
        operator="occurs",
        claim="测试窗口内能否发布？",
        window_start=clock,
        window_end=clock + timedelta(days=12),
        source="https://example.org/release",
        exceptions=("材料冲突时复核",),
    )
    qid = events.register(
        db, eid, rule, deadline=rule.window_end, adapter="test", params={}, cohort="benchmark"
    )
    q, _, _ = events.question(db, qid)
    doc = EvidenceStore(db).collect(
        Source(
            url=rule.source,
            title="隔离公告",
            summary="只读测试证据",
            source="测试来源",
            fetched_at=clock,
            retention="facts",
            trust="primary",
            content="演示数据",
        ),
        structured=True,
    )
    study = Study(q, rule, clock, "测试触发", decision="forecast", cutoff=clock)
    study.readings[(doc["id"], "test")] = {"count": 1}
    study.claims.append(
        {"statement": "可追溯的测试论据", "stance": "context", "evidence_id": doc["id"]}
    )
    study.hypotheses.append(
        {
            "title": "测试假设",
            "falsifier": "测试反例",
            "scenario": {"h": 0.4, "yes_if_h": 0.75, "yes_other": 0.21, "unknown": "测试未知量"},
        }
    )
    study.arms = {
        name: {
            "probability": p,
            "method": "fixture-method",
            "version": "1.0",
            "rationale": "隔离验证",
            "parameters": {},
        }
        for name, p in (("baseline", 0.5), ("specialist", 0.62))
    }
    freeze(db, study, "test-only")
    before = db.integrity()
    # 通过 ASGI 在进程内处理请求。阻止应用构造时读取项目 .env 或生产账本。
    settings = server.Settings.model_construct(db_path=str(tmp_path / "archive.db"))
    monkeypatch.setattr(server, "Settings", lambda: settings)
    responses = asyncio.run(_private_and_public(db, qid))
    assert before == db.integrity()
    return no_data, *responses


async def _private_and_public(db, qid):
    def local(app):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver", trust_env=False
        )

    app = server.create_app()
    app.state.next_config = db.config
    async with local(app) as client:
        home = (await client.get("/")).raise_for_status().text
        assert "/static/next.js" in home and "/static/next.css" in home
        assert "/static/next.js" not in (await client.get("/legacy")).raise_for_status().text
        assert (await client.get("/static/next-mark.svg")).status_code == 200
        overview = (await client.get("/api/v2/overview")).raise_for_status().json()
        detail = (await client.get(f"/api/v2/questions/{qid}")).raise_for_status().json()
        freeze_id = detail["forecasts"][0]["freeze_id"]
        playback = (await client.get(f"/api/v2/replay/{freeze_id}")).raise_for_status().json()
        assert (await client.get("/api/v2/overview?cohort=benchmark&horizon=7d")).status_code == 200
    async with local(server.create_app("public")) as public:
        assert "/static/next.js" not in (await public.get("/")).raise_for_status().text
        assert (await public.get("/api/v2/overview")).status_code == 404
        assert (await public.get(f"/api/v2/questions/{qid}")).status_code == 404
        assert (await public.get(f"/api/v2/replay/{freeze_id}")).status_code == 404
    return overview, detail, playback, home


def test_sqlite_read_models_preserve_identity_and_nulls(snapshots):
    empty, overview, detail, playback, _ = snapshots
    assert not empty["events"] and empty["metrics"]["brier"] is None
    row = overview["events"][0]["questions"][0]
    assert row["id"] == detail["id"]
    assert row["probability"] == detail["forecasts"][0]["probability"] == 0.62
    assert row["previous"] is None and detail["resolution"]["outcome"] is None
    assert overview["metrics"]["n"] == 0
    assert detail["forecasts"][0]["evidence_ids"] == [detail["evidence"][0]["id"]]
    assert playback["inputs"][0]["payload"] == {"count": 1}
    json.dumps(snapshots, allow_nan=False)


def test_dashboard_browser(tmp_path, snapshots):
    """有现成 Node + Playwright + Chrome 时运行，无需安装浏览器或测试服务。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("未安装 Node，无法运行可选的离线浏览器验证")
    payload = (
        "const [emptyOverview,sqlOverview,sqlDetail,sqlReplay,home] = "
        + json.dumps(snapshots, allow_nan=False)
        + ";\n"
    )
    try:
        result = subprocess.run(
            [node, "-"],
            input=payload + _BROWSER + _ACTIONS,
            cwd=ROOT,
            env={
                **os.environ,
                "TEMP": str(tmp_path),
                "TMP": str(tmp_path),
                "TMPDIR": str(tmp_path),
            },
            capture_output=True,
            encoding="utf-8",
            timeout=70,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        pytest.fail(
            "Chrome fixture exceeded 70 seconds. "
            f"Last stage {exc.stdout!r}. Diagnostics {(exc.stderr or '')[-800:]!r}"
        )
    if result.returncode == 77:
        pytest.skip("无现成的 Playwright 或 Chrome，未请求下载")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "browser checks passed" in result.stdout


# 独立测试夹具。预置极值、空值、非数字 ID 与恶意文本用于验证渲染，产品资源不含样例数据。
_BROWSER = r"""
const assert = require("node:assert/strict");
try { require.resolve("playwright"); } catch { process.exit(77); }
const { chromium } = require("playwright");
const root = "src/predictor/web/static/";
const origin = "http://127.0.0.1:18273";
const stamp = "2026-01-06T09:10:12.123456Z";
const previous = "2026-01-03T18:00:00+00:00";
const names = ["人工智能推理芯片交付", "通胀初值", "大型并购审批", "天然气库存周报", "收盘价突破"];
const titles = [
  "新一代推理芯片能否在第一季度结束前向公众正式交付？",
  "本月消费者价格指数的首次公布值会超过上月吗？",
  "监管机构是否会在约定期限前正式批准这笔交易？",
  "美国本土 48 州地下天然气工作气量初值能否超过预设阈值？",
  "本周最后一个交易日的结算价格会高于上周收盘价吗？",
];
const payload = '<img src=x onerror="window.untrusted=true">';
const key = "问#1 ?%";
const events = ["tech", "macro", "corporate", "supply", "price"].map((domain, i) => ({
  id: "e" + i, title: names[i], summary: i ? names[i] : payload, entity: "主体" + i, domain,
  updated_at: stamp, topics: [["算力供应","交付风险"],["物价"],["审批"],["能源"],["日线"]][i],
  questions: [{
    id: i ? "q" + i : key, title: titles[i], deadline: "2026-02-1" + i + "T14:30:00Z",
    status: "open", probability: [0.675, 0.28, 0.83, 0, 1][i], previous: [0.4, 0.5, 0.81, null, 1][i],
    cohort: ["autonomous", "benchmark", "user", "autonomous", "user"][i], reason: "新资料", strict_blind: !i,
  }],
}));
const overview = {
  as_of: stamp, protocol:"test-only",
  health: { status:"warn", updated_at:stamp, last_success_at:previous, failed_jobs:1,
    completion_rate:0.9, freshness_hours:0, coverage:null, spent:0.000021, cap:2, currency:"CNY",
    jobs:[{ kind:"predict", status:"failed", updated_at:stamp, attempts:2, error:"超时" + "x".repeat(190) }] },
  events, alerts:[{level:"important", title:"预测发生变化", detail:"依据已变", created_at:stamp, question_id:key}],
  reviews:[{question_id:key,title:"待核验的问题",reason:"证据冲突",created_at:stamp}],
  metrics:{n:3,events:2,brier:0.12,log_loss:0.21,skill:0.16,coverage:1,refusal_rate:0,
    bins:[{predicted:0,observed:0,n:1},{predicted:0.4,observed:0.75,n:2},{predicted:0.8,observed:null,n:0}],
    comparisons:[{arm:"market",n:3,brier:0.16,delta:0.04,ci:[-0.1,0.12],can_claim:false,events:2}],
    by_domain:[{domain:"tech",n:3,brier:0.12}],by_horizon:[{horizon:"1d",n:3,brier:0.12}],
    answered:3,refused:0,missing:0,pending:2,can_claim:false,reasons:["样本不足"]},
  experiments:[{id:"a",hypothesis:"替代预测",strategy:"study-v1",status:"retired",n:4,delta:-0.005,
    reason:"未达到晋升条件",created_at:stamp}],
  lessons:[{title:"未经验证",status:"candidate",created_at:previous}],
  errors:[{cause:"data_missing",n:3}],
  legacy:{questions:4,predictions:5,resolved:2,brier:0.214},
  benchmark:{n:8,brier:0.234,reference:0.201,label:"回放对照"},
};
function question(id) {
  const q = events.flatMap(e => e.questions).find(item => item.id === id);
  const latest = { created_at:stamp, cutoff:previous, probability:q.probability, previous:q.previous,
    arms:{baseline:0.5,official:q.probability,specialist:0.6},reason:"收到新公告",method:"policy-test",
    evidence_ids:["d1","missing"],strict_blind:true,changes:["重新估计剩余时间"] };
  return {...q, event_id:"e0", domain:"tech",rule:{subject:"主体",source:"https://example.org/rule",
      threshold:0,claim:payload,exceptions:["不作修订"],timezone:"UTC"},
    resolution:{status:"pending",outcome:false,reason:"等待核验",evidence_ids:["d2"]},
    forecasts:[latest,{...latest,created_at:previous,probability:0.4,previous:null,evidence_ids:[],strict_blind:false}],
    evidence:[
      {id:"d1",url:"https://example.org/notice",title:"首份公告",summary:"材料一",published_at:previous,
        available_at:previous,fetched_at:stamp,version:2,retention:"summary"},
      {id:"d2",url:"javascript:alert(1)",title:"危险链接",summary:payload,version:1,retention:"metadata"}],
    hypotheses:[{title:"供应稳定",status:"open",falsifier:"取消交付"}],
    relationships:[{target:"e2",kind:"correlation",basis:"共同变化",invalidation:"同期不再相关"}],
    timeline:[{at:previous,kind:"registered",detail:"新问题"}]};
}
async function run() {
  // Keep teardown inside the 70s test budget. On Windows the installed
  // Chrome sometimes hangs after closing its last context. Own exactly one
  // disposable process, reachable only through a random loopback endpoint.
  const server = await chromium.launchServer({
    channel:"chrome",headless:true, host:"127.0.0.1", port:0,
  }).catch(e => {
    if (/not found|doesn't exist/i.test(e.message)) process.exit(77);
    throw e;
  });
  let browser, context;
  try {
    const endpoint = server.wsEndpoint();
    assert.equal(new URL(endpoint).hostname, "127.0.0.1");
    browser = await chromium.connect(endpoint);
    context = await browser.newContext({viewport:{width:1440,height:990}, colorScheme:"light",
      reducedMotion:"reduce", timezoneId:"America/Los_Angeles"});
    const p = await context.newPage();
    // Check that the disposable browser context has finished initializing
    // its cookie store and is isolated before starting the navigation clock.
    console.log("Checking empty test profile",Math.round(performance.now()));
    assert.deepEqual(await context.cookies(origin), []);
    console.log("Test profile ready",Math.round(performance.now()));
    const paths = [], errors = [];
    let data = overview, fail = 0, mismatched = false, slow = false, banner = false, verified = false;
    p.setDefaultTimeout(4500);
    p.on("pageerror", e => errors.push(String(e)));
    p.on("console", m => { if (/Content Security Policy|violates|Refused to/i.test(m.text())) errors.push(m.text()); });
    await p.route("**/*", async route => {
      const url = new URL(route.request().url());
      const path = url.pathname;
      paths.push(path + url.search);
      if (url.origin !== origin || route.request().method() !== "GET") {
        errors.push("unexpected request " + path);
        return route.abort();
      }
      if (path === "/") {
        const target = '<main id="app"></main>';
        const alert = '<div id="alert-banner" role="alert"><div class="alert-body"><div class="alert-title">健康告警</div>'
          + '<ul class="alert-list"><li>需要确认的任务</li></ul></div>'
          + '<form method="post" action="/api/ops/alerts/ack"><button>确认</button></form></div>';
        const html = home;
        return route.fulfill({contentType:"text/html; charset=utf-8",body:banner ? html.replace(target,alert+target) : html});
      }
      if (["/static/next.css","/static/next.js","/static/next-mark.svg"].includes(path))
        return route.fulfill({path:root + path.slice(8)});
      if (path === "/api/v2/overview") {
        if (fail === "offline") return route.abort("internetdisconnected");
        if (fail) return route.fulfill({status:fail,body:""});
        if (slow && url.searchParams.get("horizon") === "30d") {
          await new Promise(resolve => setTimeout(resolve,250));
          return route.fulfill({json:emptyOverview}).catch(()=>{});
        }
        return route.fulfill({json:data});
      }
      if (path.startsWith("/api/v2/replay/") && data === sqlOverview && path.endsWith(sqlReplay.freeze.id))
        return route.fulfill({json:sqlReplay});
      if (path.startsWith("/api/v2/questions/")) {
        if (data === sqlOverview && path.endsWith(sqlDetail.id)) return route.fulfill({json:sqlDetail});
        const result = question(decodeURIComponent(path.split("/").at(-1)));
        if (mismatched) result.id = "another";
        if (verified) result.status = result.resolution.status = "verified";
        return route.fulfill({json:result});
      }
      errors.push("unexpected path " + path);
      return route.abort();
    });
    const mainText = () => p.locator("main").innerText();
    const ready = () => p.locator(".output:not([aria-busy])").waitFor({state:"attached"});
    const goto = async name => {
      await p.locator('#pages a[href="#' + name + '"]').click();
      await p.locator('#pages a[aria-current][href="#' + name + '"]').waitFor();
      await ready();
    };
    const fit = async () => {
      const widths = await p.evaluate(() => [document.documentElement.scrollWidth, innerWidth]);
      assert.equal(widths[0], widths[1], "page overflows " + widths.join("/"));
    };
    try {
      await p.goto(origin);
      console.log("Fixture loaded",Math.round(performance.now()));
    } catch (error) {
      console.error("Local fixture requests before navigation failure:", paths.map(path => path.split("?")[0]));
      throw error;
    }
    await ready();
"""

_ACTIONS = r"""
    assert.equal(await p.locator(".plotted").count(),5);
    assert.equal(await p.locator(".question").count(),5);
    assert.match(await mainText(), /2026-01-06 09:10 UTC/);
    assert.match(await p.locator(".question").nth(3).innerText(), /\b0%/);
    assert.match(await p.locator(".question").nth(4).innerText(), /100%/);
    assert.equal(await p.locator(".schedule button").count(),3);
    await p.locator(".event-summary summary").first().click();
    assert.ok((await mainText()).includes(payload));
    assert.equal(await p.locator("main img, main script").count(),0);
    await p.getByRole("searchbox").fill("天然气");
    assert.equal(await p.locator(".question").count(),1);
    await p.getByRole("searchbox").fill(payload);
    assert.equal(await p.locator(".question").count(),1);
    await p.locator(".filters .plain").click();
    await p.getByLabel("筛选领域").selectOption("price");
    assert.equal(await p.locator(".question").count(),1);
    await p.getByLabel("问题状态").selectOption("review");
    assert.match(await mainText(), /没有匹配的事件/);
    await p.locator(".filters .plain").click();
    await p.getByLabel("关注主题").selectOption("交付风险");
    assert.equal(await p.locator(".question").count(),1);
    await p.locator(".filters .plain").click();
    await p.getByLabel("概率图排序").selectOption("change");
    assert.equal(await p.locator(".plotted").count(),4);

    const first = p.locator(".question").first();
    await first.focus();
    await p.keyboard.press("Enter");
    await p.locator("dialog[open] .forecast").first().waitFor();
    assert.ok(paths.includes("/api/v2/questions/" + encodeURIComponent(key)));
    assert.equal(await p.locator(".forecast").count(),2);
    assert.equal(await p.locator(".history circle").count(),2);
    const dialogText = () => p.locator("dialog").innerText();
    assert.match(await dialogText(),/信息截止/);
    assert.match(await dialogText(),/重新估计/);
    assert.match(await dialogText(),/领域模型/);
    await p.locator(".references summary").first().click();
    assert.match(await dialogText(),/首份公告/);
    assert.match(await dialogText(),/晚于本轮/);
    assert.match(await dialogText(),/未返回证据记录 missing/);
    assert.doesNotMatch(await dialogText(),/危险链接/);
    await p.getByRole("button",{name:/原始证据/}).click();
    assert.equal(await p.locator("dialog a").count(),1);
    assert.equal(await p.locator("dialog a").getAttribute("href"),"https://example.org/notice");
    assert.equal(await p.locator("dialog a").getAttribute("rel"),"noopener noreferrer");
    assert.ok((await dialogText()).includes(payload));
    assert.equal(await p.locator("dialog img").count(),0);
    await p.getByRole("button",{name:"假设与关联"}).click();
    for (const word of ["证伪条件","统计相关","失效条件","事件时间线"]) assert.ok((await dialogText()).includes(word));
    await p.getByRole("button",{name:"规则与揭晓"}).click();
    assert.match(await dialogText(),/未形成正式真值/);
    assert.equal(await p.locator("dialog img").count(),0);
    await p.keyboard.press("Escape");
    await p.locator("dialog").waitFor({state:"hidden"});
    assert.ok(await first.evaluate(node => document.activeElement === node));
    mismatched = true;
    await first.click();
    await p.locator("dialog .failure").waitFor();
    mismatched = false;
    verified = true;
    await p.locator("dialog .failure button").click();
    await p.locator(".forecast").first().waitFor();
    await p.getByRole("button",{name:"规则与揭晓"}).click();
    assert.match(await dialogText(),/核验结果\s*否/);
    verified = false;
    await p.locator("#close").click();

    await goto("scores");
    assert.ok(paths.includes("/api/v2/overview?cohort=benchmark&horizon=7d"));
    assert.match(await mainText(),/\+0.0400/);
    assert.match(await mainText(),/0.2010/);
    assert.match(await mainText(),/含零/);
    assert.match(await mainText(),/仅作描述/);
    assert.equal(await p.locator(".calibration circle").count(),2);
    await p.getByLabel("评测队列").selectOption("autonomous");
    await ready();
    slow = true;
    await p.locator("#horizon").selectOption("30d");
    await p.locator("#horizon").selectOption("1d");
    await ready();
    await p.waitForTimeout(300);
    assert.equal(await p.locator(".calibration circle").count(),2);
    assert.ok(paths.includes("/api/v2/overview?cohort=autonomous&horizon=1d"));
    fail = 503;
    await p.locator("#cohort").selectOption("user");
    await ready();
    assert.doesNotMatch(await mainText(),/0.1200/);
    assert.match(await mainText(),/暂不可用/);
    fail = 0;
    data = emptyOverview;
    await p.locator(".failure button").click();
    await ready();
    assert.match(await mainText(),/没有可靠的评分样本/);
    assert.equal(await p.locator(".chart").count(),0);
    assert.doesNotMatch(await mainText(),/0\.0000|NaN|undefined|Invalid Date/);
    await goto("events");
    assert.match(await mainText(),/尚未记录事件/);
    assert.equal(await p.locator(".track").count(),0);
    data = sqlOverview;
    await p.locator("#refresh").click();
    await ready();
    assert.match(await mainText(),/隔离事件/);
    assert.equal(await p.locator(".plotted").count(),1);
    await p.locator(".plotted").click();
    await p.locator(".forecast").waitFor();
    assert.match(await dialogText(),/62%/);
    assert.match(await dialogText(),/fixture-method@1.0/);
    await p.locator(".forecast .references summary").first().click();
    assert.match(await dialogText(),/隔离公告/);
    assert.match(await dialogText(),/本轮新增/);
    assert.match(await dialogText(),/结构化隔离/);
    assert.equal(paths.filter(path => path.includes("/api/v2/replay/")).length,0);
    await p.getByText("回放本轮实际读取的资料",{exact:true}).click();
    await p.getByText("读取内容",{exact:true}).click();
    assert.match(await dialogText(),/"count": 1/);
    await p.getByText("留存原件",{exact:true}).click();
    assert.match(await dialogText(),/演示数据/);
    assert.equal(paths.filter(path => path.includes("/api/v2/replay/")).length,1);
    await p.getByRole("button",{name:"假设与关联"}).click();
    assert.match(await dialogText(),/成立时目标概率\s*75%/);
    assert.match(await dialogText(),/不成立时目标概率\s*21%/);
    await p.locator(".detail-panel section .references summary").click();
    assert.match(await dialogText(),/可追溯的测试论据/);
    await p.getByRole("button",{name:"规则与揭晓"}).click();
    assert.match(await dialogText(),/材料冲突时复核/);
    await p.getByText("评测预登记",{exact:true}).click();
    assert.match(await dialogText(),/主提前量\s*提前 7 天/);
    await p.keyboard.press("Escape");
    data = structuredClone(overview);
    data.events[0].questions[0].cohort = "replay";
    data.events[1].questions[0].kind = "prior";
    data.events[2].questions[0].kind = "experiment";
    data.events[3].questions[0].probability = null;
    data.events[4].questions[0].deadline = "2026-10-10T12:00:00";
    await p.locator("#refresh").click();
    await ready();
    assert.equal(await p.locator(".track").count(),0);
    for (const word of ["历史回放","候选先验","实验预测","暂无正式预测"]) assert.ok((await mainText()).includes(word));
    data = {...overview, reviews:null};
    await goto("reviews");
    assert.match(await mainText(),/格式错误/);
    assert.doesNotMatch(await mainText(),/当前没有待复核/);
    fail = "offline";
    await p.locator("#refresh").click();
    await ready();
    assert.match(await mainText(),/无法连接/);
    fail = 0;
    data = overview;
    await goto("experiments");
    assert.match(await mainText(),/已淘汰/);
    assert.match(await mainText(),/数据缺失/);
    await p.getByLabel("经验时间范围").selectOption("month");
    assert.match(await mainText(),/未经验证/);
    await goto("reviews");
    assert.match(await mainText(),/证据冲突/);
    data = structuredClone(overview);
    data.reviews.push(...Array.from({length:27}, (_,i) => ({
      question_id:"legacy-"+i,origin:"legacy",title:"历史条目"+i,reason:"旧判据",created_at:previous,
    })));
    await p.locator("#refresh").click();
    await ready();
    assert.equal(await p.locator(".review").count(),1);
    await p.getByLabel("复核来源").selectOption("legacy");
    assert.equal(await p.locator(".review").count(),25);
    await p.locator(".more").click();
    assert.equal(await p.locator(".review").count(),27);
    await p.getByLabel("复核来源").selectOption("current");
    data = overview;
    await p.locator(".review").click();
    await p.locator(".forecast").first().waitFor();
    await p.keyboard.press("Escape");
    await goto("health");
    assert.match(await mainText(),/0\.000021 CNY/);
    assert.match(await mainText(),/已失败/);
    assert.match(await mainText(),/预测发生变化/);
    fail = 503;
    await p.locator("#refresh").click();
    await ready();
    assert.match(await mainText(),/上次读取的快照/);
    assert.match(await mainText(),/0\.000021 CNY/);
    fail = 0;
    banner = true;
    await p.reload();
    await ready();
    assert.equal(await p.locator("#alert-banner + main").count(),1);
    assert.equal(await p.locator("#alert-banner form").getAttribute("method"),"post");
    await p.locator("#theme").click();
    assert.equal(await p.locator("html").getAttribute("data-theme"),"dark");
    for (const view of ["health","scores","experiments","reviews","events"]) {
      if (view !== "health") await goto(view);
      await p.setViewportSize({width:320,height:700});
      await fit();
      if (["scores","health"].includes(view)) {
        assert.ok(await p.locator(".wide-table").evaluate(el => el.clientWidth === el.scrollWidth));
        await p.locator(".mobile-key").first().waitFor();
      }
      assert.equal(await p.locator("#alert-banner").count(),1);
    }
    for (const width of [375,768,961,1280]) {
      await p.setViewportSize({width,height:900});
      await fit();
    }
    await p.setViewportSize({width:320,height:768});
    await p.locator(".question").first().click();
    await p.locator("dialog[open] .forecast").first().waitFor();
    assert.ok(await p.locator("dialog").evaluate(el=>el.scrollWidth === el.clientWidth));
    await p.keyboard.press("Escape");
    assert.equal(await p.evaluate(() => Boolean(window.untrusted)),false);
    assert.deepEqual(errors,[]);
    console.log("browser checks passed");
  } finally {
    console.log("Closing test profile",Math.round(performance.now()));
    try {
      await context?.close();
      await browser?.close();
    }
    finally {
      console.log("Closing browser",Math.round(performance.now()));
      const child = server.process();
      // Give the disposable browser time to release its own subprocess handles.
      // Killing the parent first can leave pending profile I/O on Windows.
      if (process.platform === "win32" && child.exitCode === null && child.signalCode === null) {
        // Node's 'close' also waits for inherited pipe handles. After the
        // disposable server itself exits, no fixture output remains to read.
        child.once("exit", () => {
          console.log("Chrome process exited",Math.round(performance.now()));
          for (const pipe of child.stdio) pipe?.destroy();
        });
        const exited = require("node:events").once(server,"close");
        // chromium.launchServer owns every descendant of this disposable
        // browser. Killing only its parent can leave handles open on Windows.
        let timer;
        const grace = new Promise(resolve => { timer = setTimeout(() => resolve(false), 5000); });
        try {
          const closed = Promise.all([server.close(), exited]);
          const clean = await Promise.race([closed.then(() => true), grace]);
          if (!clean && child.exitCode === null && child.signalCode === null) {
            console.log("Closing unresponsive test server",Math.round(performance.now()));
            await server.kill();
          }
          await closed;
        } finally {
          clearTimeout(timer);
        }
      } else {
        await server.close();
      }
      console.log("Test process exited",Math.round(performance.now()));
      assert.ok(child.exitCode !== null || child.signalCode !== null, "fixture still running");
    }
  }
}
run().catch(e => {console.error(e); process.exitCode = 1;});
"""
