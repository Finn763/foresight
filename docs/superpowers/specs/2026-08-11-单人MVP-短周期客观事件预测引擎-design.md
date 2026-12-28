# 设计文档：Foresight 单人 MVP —— 短周期客观事件预测引擎

> 日期：2026-08-11 ｜ 作者：单人创始人 ｜ 状态：v1 待审
> 定位：从 `docs/预测Agent-完整实现方案.md`（22 任务，3 人版）裁剪 + 重新锚定后的单人可执行版。

---

## 0. 一句话

一个能对"数据可得、客观揭晓、反馈 ≤30 天"的事件出概率预测、并持续累计**可验证 Brier 战绩**的最小系统。**引擎先行**——产品锚点用 1–2 个月战绩来挑，不提前赌领域。

## 1. 为什么重新构思（依据）

基于对既有 9 份文档的批判审查（59 条发现，9 条对抗验证，8 条 survive）。决定性的四条：

1. **"中文舆情预测"定位 4 重劣势全中**：数据最封闭（微博热搜不可得）、揭晓最主观（战绩不可审计）、合规最敏感（舆情公开预测踩线）、巨头最强（中科闻歌 650+ 客户几周可复刻）。作为单人起步的卖点 = 死亡组合。
2. **M3 门禁统计上不可靠**：区分 Brier 0.10 vs 0.11 需 1700–4900 道已揭晓题，12 周不可得；且 ForecastBench（英文全球题）通过 ≠ 中文舆情能打。
3. **数据供应链命门**：中文舆情数据要向直接竞对（清博/人民众云）采购，且自研爬虫违反自家合规红线 + 授信卖点崩。
4. **真资产是引擎 + 数据资产，不是算法**：Halawi RAG + 多模型集成 + 校准是公共开源方法论（实证：Halawi Brier 0.179 / 硅谷人群 0.20），唯一能建的护城河是**证据语料库 + 历史事件可回测题集**。

## 2. 关键决策（与用户确认）

| 决策 | 内容 |
|---|---|
| LLM | **deepseek** 主力（OpenAI 兼容，`base_url=https://api.deepseek.com`）。LLMClient 保持多模型可配，集成是配置级加分项，起步单模型先跑通 |
| 存储 | **可替换后端**：开发期 DuckDB + JSON；商用期换 PostgreSQL + 对象存储（S3/MinIO），改配置不重写 |
| 证据存档 | 每次检索原文 **append-only 快照**，按"题目+时间戳"分区。这是数据资产，永不修改/删除 |
| 历史数据用法 | 只用于**建基准率库 + 校准管线**（越多越好）；**永不计入公开战绩**（防泄漏，见 §6 铁律） |
| 审核 | 单人 = 人工把关每题后发布；不建审核流模块 |
| 评分口径 | 分桶原始 Brier（按揭晓前天数分桶，每桶 n≥30 才发布）；ForecastBench 用官方难度调整 Brier（同期同轮对比）——两口径永不混排 |

## 3. 技术栈

- Python 3.12 + uv；pytest + Ruff（沿用文档纪律）
- LLM：deepseek（主力），LLMClient 抽象（OpenAI 兼容 /v1/chat/completions）
- 数据：ForecastBench / Metaculus 公开题集（回测 + 题目来源）；GDELT（免费检索）+ NewsAPI 商用档（检索）；FRED / 央行决议日程 / 行业周数据（短周期客观题素材）
- 存储：DuckDB + JSON（开发）；SQL 访问层抽象，预留 PG + S3
- 引擎：Halawi 五步管线（搜索词生成 → 检索 → 相关性过滤 → 摘要 → 基准率+预测）+ 集成取中位数 + 校准（极端化 / 保序回归 / Brier）
- 前端：单静态 HTML 榜单页 + FastAPI 只读端点（MVP 不做 React）
- **外壳（最终形态）**：独立 CLI 对话 agent = 开源 Pi agent（经核实的官方仓库/安装/配置见实施计划）当外壳 + 预测引擎做成其可调用的工具（MCP / extensions），系统提示词把人设改成"Foresight 预测 agent"，可 fork 改名
- 明确**不引入**：Polymarket/Kalshi（合规 + 对短周期题无用）、中文舆情 API（占位）、Docker 全家桶（PG/Qdrant/Redis）、LangGraph

## 4. 架构与数据流

```
题目（自建短周期客观题 + ForecastBench 题）
   → 搜索词生成（LLM）
   → 检索（GDELT / NewsAPI，硬过滤：只取揭晓前文档）
   → 相关性过滤（嵌入，top_k）
   → 摘要（LLM，每篇 ≤80 字）
   → 基准率 + 预测（LLM，JSON mode，含证据引用）
   → 多模型 × 采样 → 中位数集成
   → 校准（极端化 → 保序回归 → clamp[0.01, 0.99]）
   → 概率 + 证据链 → 入库（append-only）→ 揭晓自动打分 → 更新战绩
```

模块布局（`src/predictor/`）：

```
llm/client.py        # LLMClient：deepseek 配置 + 重试 + JSON mode
llm/prompts.py       # 超级预测者提示词包
data/sources.py      # BaseSource 协议 + GDELT/NewsAPI 适配器
data/storage.py      # 存储抽象（DuckDB 实现；接口兼容 PG）
inference/search_terms.py / retrieve.py / summarize.py / forecast.py / ensemble.py / priors.py
calibration/scoring.py / postprocess.py / isotonic.py
report/generator.py  # 可解释报告（Markdown）
api/app.py           # FastAPI：POST /v1/questions, GET /v1/leaderboard
scripts/backtest.py  # 泄漏受控历史回测 → 基线 Brier
scripts/backfill_priors.py  # 建基准率库（数据资产，不计入战绩）
```

## 5. 数据模型（核心表，DuckDB SQL）

```sql
-- 题目（append-only；outcome 揭晓后回填）
CREATE TABLE questions (
    id            BIGSERIAL PRIMARY KEY,
    title         TEXT NOT NULL,            -- 自然语言问题
    opens_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    closes_at     TIMESTAMPTZ NOT NULL,     -- 揭晓时间（短周期 ≤30 天）
    outcome_type  TEXT NOT NULL DEFAULT 'binary',
    outcome       BOOLEAN,                  -- 揭晓后回填
    resolved_at   TIMESTAMPTZ,
    resolution_source TEXT,                 -- 客观判定依据（官方数字/链接）
    is_public     BOOLEAN NOT NULL DEFAULT TRUE,  -- 计入公开战绩的题
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 预测记录（不可变）
CREATE TABLE predictions (
    id            BIGSERIAL PRIMARY KEY,
    question_id   BIGINT NOT NULL REFERENCES questions(id),
    probability   DOUBLE PRECISION NOT NULL CHECK (probability BETWEEN 0.01 AND 0.99),
    brier_score   DOUBLE PRECISION,          -- 揭晓后回填
    evidence_ids  JSONB NOT NULL,            -- 证据文档 id 列表（必填）
    model_runs    JSONB,                     -- {model: prob} 快照
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 证据快照（append-only，数据资产，按 question_id + fetched_at 分区）
CREATE TABLE source_documents (
    id            BIGSERIAL PRIMARY KEY,
    question_id   BIGINT REFERENCES questions(id),
    source        TEXT NOT NULL,
    url           TEXT,
    title         TEXT,
    content       TEXT,
    fetched_at    TIMESTAMPTZ NOT NULL DEFAULT now(),  -- 检索时点（防泄漏依据）
    published_at  TIMESTAMPTZ                            -- 原文发布时间
);

-- 模型战绩（在线权重依据）
CREATE TABLE model_stats (
    model_name    TEXT PRIMARY KEY,
    predictions   INT NOT NULL DEFAULT 0,
    brier_ema     DOUBLE PRECISION,
    last_updated  TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

## 6. 两条铁律（第一天内建）

1. **防泄漏纪律**：检索硬过滤 `published_at ≤ prediction time`；**历史回填只用于调试基线与建基准率库，永不计入公开战绩**；任何"追平基线"声明须同时给置信区间。
2. **揭晓客观性**：只发"官方数字 / 明确日期"可判定的题（CPI / 央行决议 / 科技发布 / 行业周数据 / 体育赛果），不发"情绪/走势"类自说自话题。公开战绩只记 `is_public=TRUE` 的题。

## 7. 里程碑

- **M1（第 1–2 周）**：脚手架 + LLMClient + 泄漏受控回测脚本 → 在 100–200 道已揭晓题上拿到首个 Brier + 证明比零样本基线强。
- **M2（第 3–8 周）**：每周发 5–10 道新短周期客观题滚进榜单 → 第 4–6 周首批揭晓 → 第一份诚实正向战绩。**战绩最好的题材 + 最易触达的买家 → 成为产品锚点**。

## 8. 使用形态（最终确认）

**独立 CLI 对话 agent**，像 Claude Code / Pi / opencode 一样：输入项目名启动，对话框输入问题。

```
你敲：预测一下 9 月美联储会不会加息
  ↓
Pi 外壳（开源，fork 改名 foresight）── 提供对话 TUI / 上下文 / 工具调用
  ↓ 调用
预测引擎（Python + deepseek + DuckDB）── 暴露为工具：
   predict(问题) → {概率, 依据, 置信区间}
   resolve()     → 到点揭晓打分
   leaderboard() → 战绩
   backtest()    → 基线
```

- 外壳 = 现成开源 Pi，**不 fork 深改**，用官方扩展/人设机制挂引擎 + 改品牌
- 引擎 = 本项目主代码，跨外壳可复用（MCP 协议）
- FastAPI/HTML 榜单页降级为"战绩展示皮肤"，不是产品本体

## 9. 明确不做（延期，含返回触发）

| 线 | 返回触发 |
|---|---|
| 一键投票（众包先验） | 榜单有真实月活后 |
| 审核流模块化 | 发布量手动成瓶颈，或 B2B/政务要求审计留痕 |
| 部署监控（compose/健康检查/日志） | 有客户要上线时 |
| 媒体供稿 | 有 3 个月公开战绩值得换署名时 |
| 政务线 | 有稳定战绩 + 有渠道伙伴时，作第二增长线 |
| 多模型集成 | 单模型跑通后，配置级加入 |
| 中文舆情数据 | 数据可得性验证 + 合规路径确认后另行立项 |

## 10. 验收标准（M2 结束）

- [ ] 管线端到端：题目 → 概率 + 证据链 → 揭晓自动打分，全链路可复现
- [ ] 回测基线报告存在，含置信区间，且优于零样本 deepseek 基线
- [ ] 公开榜单页展示 ≥20 道已揭晓题的真实战绩（分桶 Brier）
- [ ] 证据库 append-only 存档可追溯（重跑同一题可还原证据集）
- [ ] 无任何历史回填数字混入公开战绩
