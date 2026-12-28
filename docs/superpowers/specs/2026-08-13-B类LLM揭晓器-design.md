# B 类 LLM 揭晓器（Responses API web_search）— 设计文档

日期：2026-08-13
状态：已获批（方案 A + 对抗性自查修正后版本）

## 1. 背景与目标

揭晓（判定 outcome）目前只有 A 类（行情数值条件）有自动路径（双源行情比对）；B 类题（气温/FOMC/CPI/PMI/票房等事件类）到期后无自动判定器，进人工清单，人肉查官方结果填表——#68（北京气温）已于 8-13 到期滞留在人工清单。

DeepSeek Responses API（官方，base_url=https://api.deepseek.com，OpenAI 兼容格式）内置**服务端执行的 `web_search` 工具**（`{"type": "web_search"}`，模型 deepseek-v4-flash/v4-pro 均支持，2026-08 官方文档 zh-cn/guides/responses_api 已核实）。搜索结果返回 `web_search_call` 条目（自带 URL 引用）。

**目标**：B 类题到期后由 LLM 自动揭晓——服务端搜索证据 → 模型判定 outcome + 置信度 + 引用 URL，护栏兜底（证据强制/置信阈值/双采样一致/宽限重试），护栏不满足则降级人工。提高揭晓自动化率与时效，判定全程可溯源可审计。

## 2. 现状（改动落点）

- `src/predictor/llm/client.py`：LLMClient（OpenAI 兼容 chat completions，重试+截断倍增已就绪）——需新增 responses 方法
- `src/predictor/resolution/registry.py`：`get_resolver("A") → MarketResolver`；B/C → None——B 分支改为 LLMResolver
- `src/predictor/resolution/auto_resolve.py`：按 class 分派；resolver None → pending——B 类接入后自然走判定
- `scripts/evolve.py` resolve_round 超时降级分支：仅处理 class A——需扩展到 B（grace 缺省 3 天同语义）
- `src/predictor/data/storage.py` resolve_question：outcome/resolution_source 已支持任意字符串——B 类写 `llm_websearch` 无需改表
- 存量 18 道 B 题 spec 为 `{"class": "B"}` 空壳——判定依据 = 题目标题文本，**无需回填**

## 3. 非目标

- 预测管线接 web_search 检索源（**下一个 spec**：预测侧有防泄漏铁律（仅用预测时点前公开信息），需先实测 Responses API 返回结构是否带可信时间戳/recency 再设计；本 spec 的试点任务顺手实测并记录输出物）
- A 类揭晓判定不改（行情双源数值比对确定性最强，换 LLM 反而降准确率）
- A 类双源分歧的 LLM 裁决（第三个候选小特性，本 spec 不做）
- C 类仍人工；pi-web-access 手动兜底工具不做（Pi 交互层另议）

## 4. 设计

### 4.1 架构

**① LLMClient 新增 `responses_create`**（client.py）：

```python
def responses_create(self, *, input: str, instructions: str, tools: list[dict],
                     tool_choice: dict | str, max_output_tokens: int = 4096,
                     temperature: float = 0.0, json_format: bool = False) -> dict:
    # POST {base_url}/v1/responses（OpenAI 兼容惯例路径；404 → LLMError → 调用方降级，试点实证）
    # json_format=True → text={"format": {"type": "json_object"}}
    # 独立超时 120s（服务端搜索慢），复用现有重试/退避/截断倍增机制
    # 返回完整响应 JSON（含 output items，调用方解析）
```

**② 新模块 `src/predictor/resolution/llm_resolver.py`**：

```python
class LLMResolver:
    def __init__(self, client: LLMClient): ...
    def resolve(self, question, spec, now) -> tuple[bool, str] | None:
        # 接口与 MarketResolver 同构（auto_resolve 无感接入）
        # ① now < closes → None；now > closes + grace_days(缺省3) → None（超时降级分支接管）
        # ② 双采样判定（见 4.2）；任一采样失败 → None（记分类 detail）
        # ③ 两采样 outcome 一致 → (outcome, "llm_websearch")；不一致 → None
```

**③ registry**：`get_resolver("B") → LLMResolver(_default_client())`——模块级惰性构造 LLMClient(**Settings().llm_client_kwargs)（stateless，缓存复用）；构造失败（.env 无 key 等）→ 返回 None（退化为 pending，不崩轮）。

**④ resolve_round 超时降级扩展**：超时分支的 `spec.get("class") != "A"` 改为 `not in ("A", "B")`——B 类宽限（grace_days 缺省 3 天）过期仍未揭晓 → 降级 C + resolution_timeout/archived（复用现有幂等去重），随后 _manual_candidates 自然收录。

**⑤ 人工清单交互（保守保留）**：B 类在自动判定进行中**仍列在人工清单**（`_manual_candidates` 现状不变）——若自动判定功能故障（试点 No-Go 或 API 长期异常），B 题不至于既不自动又不可见（永久悬挂复活）。daily/evolve 打印处文案注明："B 类：LLM 自动判定进行中（宽限 3 天），也可人工提前揭晓"。自动判定成功后题目从清单自然消失。

**⑥ 写窗口副作用（接受）**：B 判定使 16:30 揭晓轮变长（每 B 题最坏 2 采样 × 120s × 3 重试 ≈ 12 分钟；任务超时 2h 兜底），面板 503 写窗口随之变长——既有横幅重试机制覆盖，接受。

### 4.2 判定流程与护栏（每题每次尝试）

1. **窗口**：closes 后首个 16:30 揭晓轮尝试；宽限 3 天内每日重试；超宽限由 4.1④ 降级 C
2. **搜索请求**：tools=`[{"type": "web_search"}]`、tool_choice=`{"type": "web_search"}`（强制搜索）；instructions 含：
   - 题面（title）+ closes 时间 + 事件窗口语义（"未来 N 天内…"类题按 closes 前窗口判定，禁止拿当前状态判）
   - "只依据搜索返回的引用证据判定；输出 JSON：{"outcome": true/false, "confidence": 0-1, "citations": ["url..."]}"（prompt 含 JSON 字样，规避 DeepSeek json_object 的 400 要求，8-13 实测）
3. **解析**：从响应 output items 中找**最后一个** `output_text` 条目的 content 解析 JSON（响应可能含多个条目，判定文本恒为最终输出）；从 `web_search_call` 条目**容错提取** URL 列表（字段名以试点实测定稿；提取不到 → citations 空）
4. **护栏（任一不满足 → 本轮降级 None，detail 分类记录）**：
   - `no_evidence`：web_search 无结果条目 或 citations 为空（引用强制——判了没引用不许入账）
   - `low_confidence`：**任一采样** confidence < 0.7（两采样各自输出置信度，均须 ≥0.7）
   - `disagreement`：双采样 outcome 不一致
   - `api_error`：responses_create 抛 LLMError（含 404/429/超时）或 output 解析失败
5. **通过 → 判定入账**：`resolve_question(qid, outcome, "llm_websearch")` + `resolution_ok` 事件 detail 附 `{"qid", "source": "llm_websearch", "confidence": 两采样较低者, "citations": 两采样引用 URL 去重合并}`（时间线可展开查引用审计）

### 4.3 双采样

每次尝试跑两次独立判定（temperature 0.3，两次调用各自独立搜索+判定），一致才入账——与 A 类双源一致性同一哲学（单一判定错一次永久污染对外 Brier 战绩）。成本：每题每次尝试 2 次调用，B 类题量低（每周几道），可接受。

### 4.4 错误处理

- responses_create 任何异常 → 该题记 `resolution_failed`（detail 分类见 4.2④）→ 次日宽限重试 → 超时降级人工——与 A 类同款路径，永不误判、永不击垮轮次
- 引用提取异常 → citations 空 → no_evidence 降级（fail-safe）
- 解析 output 失败（非法 JSON/缺字段）→ 计 `api_error` 类 detail（"parse failed"）→ 降级

### 4.5 成本

每题每次尝试 2 次 Responses 调用（含服务端搜索）。B 类题量低；web_search 若有独立计费，**试点前查价目表确认**（写入验收清单待办）。

## 5. 试点与验收（#68 实机 Go/No-Go）

1. **试点**：#68（北京气温，已到期）跑一次真实判定——验证：中文官方数据覆盖（8-13 北京最高温）、引用质量、判定合理性。**结果交用户人工审阅后才决定入库与否**
2. **Go/No-Go 门槛**：试点搜不到可用证据/引用为空 → B 类自动判定功能上线价值存疑，退化为人工路径（完整性不受损），是否继续由用户拍板
3. **顺手产出（给下一个 spec 的输入）**：记录 Responses API 实测返回结构样本——web_search_call 字段、结果是否带时间戳/recency（预测侧防泄漏设计的依据），写入 docs/research 或验收清单

## 6. 测试计划

- `tests/resolution/test_llm_resolver.py`（新，mock client 注入，零网络）：四类护栏降级（no_evidence/low_confidence/disagreement/api_error）、双采样一致通过、窗口边界（closes 前 None / 超宽限 None）、title 含窗口语义的 prompt 断言
- `tests/resolution/test_auto_resolve.py` 增：B 类走 LLMResolver（monkeypatch get_resolver）判定入账 + detail 含 citations
- `tests/test_evolve.py` 增：B 类超宽限降级 C（grace 缺省 3 天）
- `tests/test_llm_client.py`（新建，仓库尚无 LLM 客户端测试文件）：responses_create 用 _transport mock 测端点路径/请求参数/重试/超时

## 7. 验收标准

1. #68 试点判定结果（含引用）交用户审阅，Go/No-Go 结论明确
2. 全量测试绿（现有 235+ 新增）
3. B 类到期题在 16:30 揭晓轮自动判定：通过 → outcome+citations 入账；护栏不满足 → detail 分类 + 次日重试 → 超宽限降级 C 进人工清单
4. 对外榜 B 类揭晓题 resolution_source = "llm_websearch"，时间线可展开引用
