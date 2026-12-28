# 自我进化预测 Agent 闭环 — 设计文档

日期：2026-08-12 | 状态：v1.0（已通过对抗性审查，8 处修正已吸收）

## 1. 背景与目标

Foresight 现有"单题预测管线"已成型（搜索词→检索→过滤→摘要→预测×3→集成→校准→入库→报告），但**闭环从未转起来**：42 题 0 揭晓，揭晓全靠人工 CSV，无错误分析、无经验库、无自动选题、无自动回测。

目标：实现**无人值守 + 异常唤醒**的自我进化闭环——agent 自己选题族、收集、预测、揭晓、计分、归因、提假设、验证、续题；数字杠杆按自身积累证据自动生效；人月均干预 ≤2 小时。

**边界（对抗性审查修正，写死）**：
- 进化 = 出题域内变准；跨域进化无信号，唯一检验 = ForecastBench 外部队列（两周一期，慢）
- 配对验证周期按 1 年+ 规划；第一年预计只验证 2-3 个杠杆
- 预测引擎上限 = 模型+数据上限，不承诺"越用越准"；对外叙事只讲"可验证战绩"

## 2. 总架构

```
cron 09:05 预测轮 ──┐
                    ├─→ scripts/evolve.py（单入口，文件锁防并发）
cron 16:30 揭晓轮 ──┘
  ├─ ① 题族生成（四时间档配额，Level1 确定性 + Level2 LLM 提案过 6 闸门）
  ├─ ② 检索+存证（现有 pipeline 复用，不动）
  ├─ ③ 价值筛选（curation 四信号 → curated_documents）
  ├─ ④ 预测（配对双臂：臂A=现系统对外 / 臂B=臂A+候选杠杆，参数化 prior）
  ├─ ⑤ 自动揭晓（A/B 类自动，C 类人工 CSV）
  ├─ ⑥ 归因（规则式 v0 + LLM 案例卡人读，周批）
  ├─ ⑦ 经验库（draft→validating→validated/retired，只存可证伪假设）
  └─ ⑧ 退化监控（4 指标，触发自动冻结 Level2）
```

原则：
1. **可溯源纪律**：一切进化产物可回放原始数据；预测的 `evidence_ids`/`model_runs` 已具备
2. **反退化优先于进化**：选择偏差/自证题/事后合理化三重防御，闸门先于能力
3. **复用不重写**：`pipeline.run_prediction` 只参数化，不 fork；`Storage` 为唯一数据入口
4. **经验是草稿本不是知识库**：draft 永不生效，验证过才配叫知识

## 3. 数据模型变更（DuckDB，storage.py）

- `questions` + `resolution_class`（A/B/C）+ `resolution_spec`（JSON）
- `predictions` + `arm`（baseline/experiment）+ `arm_group`（配对组 id）
- 新表：
  - `curated_documents(id, document_id FK, value_score, impact_dir, impact_strength, curated_at, reason)`
  - `attributions(id, question_id FK, outcome_match, primary_cause, cause_detail, key_missed_info, key_misjudged, counterfactual, confidence, self_check, created_at)`
  - `lessons(id, created_at, question_type, question_id FK NULL, precondition, prediction_summary, outcome, attribution, confidence, scope, status, testable_criteria NOT NULL, hits, misses, evidence_refs, retired_at)`
  - `lever_registry(id, lever_key, lever_type, status, effect_size, n_validated, pre_registered_threshold, activated_at)`
  - `evolution_log(id, ts, event_type, detail)`
- 口径修正（对抗性审查修正）：显式三个计分函数 `brier_latest` / `brier_first` / `brier_avg`，互不打架；技能桶只用 latest，首末差值（信息获取能力）单独报告；存量 21 条预测迁移：arm='baseline'，arm_group=NULL

**揭晓规格 resolution_spec JSON（出题即写，机器可读，永不修订）**：
```json
{
  "class": "A",
  "instrument": "标普500", "source_primary": "sina", "source_backup": "tencent",
  "close_timezone": "America/New_York", "close_clock": "16:00 regular",
  "price_type": "regular_session_close",
  "adjustment": "none", "revision": "first_release_only",
  "condition": "close_today > close_yesterday",
  "grace_days": 3, "degrade_to": "C"
}
```

## 4. 题族 × 四时间档

| 档 | 揭晓窗口 | 族 | 出题 |
|---|---|---|---|
| 超短 | ≤3 天 | 标普次日/上证次日/布伦特次日/黄金次日（阈值网格） | 每日 2-4 道 |
| 短 | ≤7 天 | 标普新高/EIA 库存/离岸人民币 | 每周族滚动 |
| 中 | 7-30 天 | 汇率破位/金价破位/布伦特破位 | 每周 2-3 道 |
| 长 | 30-90 天+ | 美国 CPI（FRED）/FOMC/新能源销量 | 月度 |

- 每族 = 同类型 × 阈值网格 × 错峰揭晓
- 族配额 ≤30% 题量；难度三档（易/中/盲）各 ≥25%——**模型不允许选档位，配额决定**；难度分档数据来源 = 族内滚动 base_rate，无样本标盲档（初始阶段接受分层失真，随揭晓积累）
- 现有模板（_ULTRA_SHORT/每周 4 题）迁移进题族生成器
- 学习样本主力 = 超短+短档（长档题一年仅 ~12-24 道，价值在对外战绩而非学习样本）

## 5. 自动揭晓（A/B/C）

- **A 类（行情）**：腾讯=A股港股，新浪=美股黄金原油外汇。双源可用→一致性校验；单源→合理性检查兜底（价格突变检测、偏离昨收 >X% 告警）。T+1 确认，3 天重试窗口，失败降级人工
- **B 类（官方数据，按"有 key 先做"排序）**：EIA 库存（key✓）→ 美国 CPI（FRED key✓）→ FOMC 网页抓取；中国 CPI/PMI 统计局无 API → 先标 C/半自动（LLM 查证+人工确认）
- **C 类（人工）**：保留 `resolutions.template.csv` + `resolve.py`，配额 ≤20%
- 揭晓后即时回填 Brier（只计最后一条预测，现有语义）；**延迟 >7 天 → 独立归档，不进技能桶**
- 换手纪律：揭晓前 24h 禁更新；首条/末条分开计分

## 6. 配对双臂（进化实验场）

- 每题 2 次预测：臂 A（对外）+ 臂 B（臂 A + 候选杠杆，经 `run_prediction(prior=baseline+offset)` 参数化，不 fork 管线）
- **实验调度（对抗性审查修正）：贪心串行**——臂 B 永远只测**一个**最高优先级候选杠杆，全题量喂它，验证完（晋升/淘汰）才换下一个；候选池 ≤3。禁止多杠杆轮换（轮换 × 同族限制 = 15 倍 n 稀释，会让实验引擎空转数年）
- **杠杆分两类**：通用杠杆（prior offset 类，跨族聚合，n≥500）vs 族内杠杆（族内 n≥300）——通用杠杆的全题量就是它的实验池，速度比族内快一个量级
- **后处理杠杆不走臂 B**：杠杆②作用于 extremize/isotonic 输出，同一条预测换参数**离线重算 Brier 即可**，零额外推理；在全部历史预测上立即可验证
- 基线矩阵每期必报：常数 base rate / 族内 base rate / 简单启发式 / 臂 A
- 回归测试：配对 ΔBrier 显著差 → 候选杠杆晋升/淘汰

## 7. 数字杠杆（收缩后 3 个，全部可精确数值化）

| 杠杆 | 机制 | 归因性 |
|---|---|---|
| prior offset | 基线偏移注入 `run_prediction(prior=...)` | 精确 |
| 后处理偏移 | extremize/isotonic 输入偏移 | 精确 |
| 选题分配 | 族配额/难度配额调整 | 出题侧，独立 |

"证据权重"（prompt 软机制）**删除**——无法精确归因，违背"经验不进 prompt"纪律。

**生效门（全自动）**：配对 ΔBrier ≥ 0.015、n ≥ 300-500（效应 ≤0.01 时按 2000-4000 规划）、同族、Bonferroni 校正（季度检验的杠杆数计入）。

## 8. 归因 + 经验库

- **归因 v0**：规则式失败模式分类（检索量/源构成/基线偏离/模型内分歧 → primary_cause 枚举），LLM 只产人读案例卡，**禁入系统链路**；揭晓延迟 >7 天归档题只做规则式归因，不做 LLM 案例卡（省钱）
- 防事后合理化：时间戳隔离（counterfactual 限预测时可得信息）、随机性出口（近随机题强制 primary_cause=随机性，lesson_candidate=null）、跨题聚合（≥2 同构才 draft）
- **经验库**：`testable_criteria` NOT NULL（可证伪条件预测，校验器查格式，语义靠 Level2 题族生成消费）；单例不沉淀；draft 永不进预测上下文；容量 ≤30 条，180 天无验证自动 retired；**经验禁引用其他经验为证据，只许引用原始数据**

## 9. 退化监控（4 指标）

1. 难度漂移：近 30 天新题 |base_rate−0.5| 均值 >0.35 → 告警
2. 配额偏离：档位/族配额偏差 >20% → 告警
3. 揭晓异常：连续同结果率、base rate 突变（毒化信号）→ 告警
4. 重复率：相似题 >30% → 告警

触发任一：Level2 冻结一周、退回纯 Level1、写 `data/evolution_log.md`。

## 10. LLMClient 适配（实测发现，必修）

`deepseek-v4-flash` 为推理模型（`content` + `reasoning_content`）：
- 默认 `max_tokens=2048` 会被 reasoning 吃光 → content 空串静默截断（实测复现）
- 改：默认 max_tokens=4096；content 为空且存在 reasoning_content → 报错重试而非静默返回空；reasoning_content 可选捕获存 `model_runs` 供归因
- 模型配置：`.env` 已设 `DEEPSEEK_MODEL=deepseek-v4-flash`（key 已在 .env，gitignore 覆盖）

## 11. 错误处理与降级

| 故障 | 降级链 |
|---|---|
| 数据源挂 | 备用源 → 禁源（FORESIGHT_DISABLE_SOURCES）→ 题标 inactive |
| LLM 失败 | 重试+退避（现有）→ 跳过该题该轮 |
| 揭晓失败 | 3 天重试 → 降级人工 → 7 天未揭晓独立归档 |
| 实例重叠 | evolve.py 文件锁 + stale 检测 |
| 预算超限 | 每日 LLM 调用预算帽 → 跳过非关键环节（归因批/案例卡） |

## 12. 测试策略

- 现有测试（tests/ 20+ 文件）保持绿
- 新增单测：resolution（全部 mock 行情源）、curation 评分、lessons 校验器、gates、配对双臂集成
- 揭晓正确性：mock 双源数据 → 一致性/合理性分支全覆盖

## 13. 实施阶段（多 agent 并行，接口先定死，工作树隔离）

- **P0（2-3 周）**：**首任务 = 标普 resolver 24h 内上线**（存量 #67 标普次日题 8-13 到期，第一道自动揭晓机会）+ LLMClient 适配 + 数据模型迁移 + 存量题补规格 + A 类 resolver + 题族生成器（四档）+ 配对双臂 + evolve.py 骨架 + 文件锁
- **P0 第一周并行项**：ForecastBench 官方渠道注册邮件发出（审批周期可能数周，外部依赖前置启动，不等 P2）
- **P1（4-8 周）**：归因 v0 + 经验库 + lever_registry + 退化监控 + B 类揭晓（EIA/FRED/FOMC）+ 周报
- **P2（并行/外部依赖）**：ForecastBench 外部队列接入（邮件注册 bucket 后激活）+ 杠杆生效 + 案例卡自动周报

**存量 42 题处理**：A 类 ~15 题（标普/布伦特/金价/离岸人民币/比特币）补行情规格；B 类按"有 key 先做"补规格（EIA 5 题/美国 CPI 1 题/FOMC 4 题/离岸汇率归 A），中国 CPI/PMI/票房/气温/新能源销量（无 API）先标 C/半自动；C 类余下（苹果发布会/微博热搜/双11/春节档）标 C。21 条预测全部保留。

## 14. 运营承诺与安全

- 人月均干预 ≤2 小时：C 类揭晓（周报清单）+ 月度抽查审计 20 题（可降为异常触发）+ 季度杠杆清单审阅（可选）
- API key 只在 `.env`（gitignore 覆盖），文档/代码不出现；spec 不含任何密钥
- 对外叙事边界：只讲"可验证战绩"，不承诺"越用越准"

## 15. 待确认（writing-plans 前）

- 候选杠杆池初始 5 个的具体定义（P0 后从归因统计定）
- 行情源连通性实测（腾讯/新浪美股支持范围）——P0 首个任务验证
- 比特币价格源选型（CoinGecko API 免费 / 币安 public）——P0 首个任务验证
