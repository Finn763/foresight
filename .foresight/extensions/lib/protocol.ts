/** pi → Python：固定 JSON 协议。无论宿主如何处理类型或额外字段，执行前都要复核。 */
import { Type } from "typebox";

export const READS = ["overview", "events", "question", "performance", "experiments", "health", "scenario"];
const WRITES = ["predict", "discover", "research"];
export const actionIsWrite = (action: string) => WRITES.includes(action);

export function isReadRequest(input: unknown): boolean {
  return !!input && typeof input === "object" && "action" in input
    && typeof input.action === "string" && READS.includes(input.action) && !("reader" in input);
}

/** 仅解析会话标志。端口指向本机回环转发，指纹须由调用人事先核对。 */
export function readerTarget(value: unknown): string | undefined {
  if (value === undefined) return;
  const match = typeof value === "string" && /^([1-9][0-9]{3,4})\/[0-9a-f]{32}$/.exec(value);
  if (!match || Number(match[1]) < 1024 || Number(match[1]) > 65535) {
    throw new Error("--foresight-reader 需要本机端口和已核对的账本指纹 PORT/IDENTITY");
  }
  return match[0];
}

const choices = {
  action: [...READS, ...WRITES],
  domain: ["tech", "macro", "corporate", "supply", "price"],
  cohort: ["benchmark", "autonomous", "user"],
  horizon: ["first", "30d", "7d", "1d", "final"],
  operator: ["gt", "ge", "lt", "le", "eq"],
  measurement: ["close", "touch", "settlement", "event", "first_release", "value"],
};
const limits = { q: 500, question_id: 128, adapter: 128 };
const optional = (values: string[]) => Type.Optional(Type.String({ enum: values }));

export const parameters = Type.Object({
  action: Type.String({ enum: choices.action }),
  q: Type.Optional(Type.String({ maxLength: limits.q, description: "标题或关键词" })),
  question_id: Type.Optional(Type.String({ maxLength: limits.question_id })),
  domain: optional(choices.domain),
  cohort: optional(choices.cohort),
  horizon: optional(choices.horizon),
  threshold: Type.Optional(Type.Number()),
  driver_probability: Type.Optional(Type.Number({ minimum: 0, maximum: 1, description: "仅情景试算，假设成立概率" })),
  adapter: Type.Optional(Type.String({
    maxLength: limits.adapter,
    description: "如 tech:transformers、macro:UNRATE、macro:CPI_MOM、macro:PAYEMS_CHANGE、corporate:0000051143:2.02、corporate:0001045810:gaap_margin_guidance、supply:gas、supply:bis、supply:stb:bnsf_oeta（铁路交付率）、price:BTC-USD:86400、price:shfe:ag2706:settlement",
  })),
  days: Type.Optional(Type.Integer({ minimum: 1, maximum: 365, description: "实验经验的回顾天数（过去一个月为 30 天），或新预测与试算的窗口" })),
  operator: optional(choices.operator),
  measurement: optional(choices.measurement),
}, { additionalProperties: false });

export const readParameters = Type.Object({
  ...parameters.properties,
  action: Type.String({ enum: READS }),
}, { additionalProperties: false });

export function requestJson(input: Record<string, unknown>): string {
  if (!input || Object.getPrototypeOf(input) !== Object.prototype || !Object.hasOwn(input, "action")) {
    throw new Error("请指定 foresight 的 action");
  }
  if (input.measurement !== undefined && input.action !== "scenario" && input.action !== "predict") {
    throw new Error("统计口径仅用于建题或试算，已有问题的判据已经冻结");
  }
  for (const [name, value] of Object.entries(input)) {
    if (Object.hasOwn(choices, name)) {
      if (typeof value === "string" && choices[name as keyof typeof choices].includes(value)) continue;
    } else if (Object.hasOwn(limits, name)) {
      if (typeof value === "string" && value.trim() && value.length <= limits[name as keyof typeof limits]
          && !/[\p{Cc}\p{Cf}]/u.test(value)) {
        if (name === "adapter" && !/^(tech|macro|corporate|supply|price):[A-Za-z0-9_.-]+(:[A-Za-z0-9_.-]+)?$/.test(value)
            && !/^tech:github:[A-Za-z0-9_-]+\/[A-Za-z0-9_.-]+$/.test(value)
            && value !== "price:shfe:ag2706:settlement") {
          throw new Error("请使用支持的数据适配器编号");
        }
        continue;
      }
    } else if (name === "days") {
      if (typeof value === "number" && Number.isInteger(value) && value >= 1 && value <= 365) continue;
    } else if (name === "threshold" && typeof value === "number" && Number.isFinite(value)) {
      continue;
    } else if (name === "driver_probability" && input.action === "scenario"
        && typeof value === "number" && value >= 0 && value <= 1) {
      continue;
    }
    throw new Error("请求包含未知参数或无效值，请检查工具字段");
  }
  if (input.action === "scenario" && input.days === undefined && input.threshold === undefined && !input.operator && input.driver_probability === undefined) {
    throw new Error("情景试算需要给出新阈值、比较方式、期限或假设概率");
  }
  if (input.action === "predict" && !input.adapter) throw new Error("预测需要给出数据源 adapter");
  if (input.action === "discover" && !input.domain) throw new Error("发现新问题需要指定领域 domain");
  if (input.action === "research" && !input.question_id && !input.q && !input.adapter) {
    throw new Error("请明确要重新研究的问题");
  }
  return JSON.stringify(input);
}

function clean(text: string): string {
  const localKey = process.env.FORESIGHT_LOCAL_KEY;
  const redacted = localKey && localKey.length >= 16 ? text.replaceAll(localKey, "[已隐藏]") : text;
  return redacted
    .replace(/[\p{Cc}\p{Cf}]/gu, " ")
    .replace(/(?:postgres(?:ql)?:\/\/|https?:\/\/[^\s/]+@|bearer\s+|\bsk-)\S+/gi, "[已隐藏]")
    .replace(/((?:api[_-]?key|access[_-]?token|secret|password|token|authorization)\s*[:=]\s*)[^\s&]+/gi, "$1[已隐藏]");
}

function parseLine(stdout: string): unknown {
  const line = stdout.replace(/\r?\n$/, "");
  if (!line || /[\r\n]/.test(line)) throw new Error("引擎未返回单行 JSON");
  try {
    return JSON.parse(line);
  } catch {
    throw new Error("预测引擎返回了无效 JSON");
  }
}

export function safeReason(stdout: string): string | undefined {
  const reply = parseLine(stdout);
  if (reply && typeof reply === "object" && "ok" in reply && reply.ok === false
      && "reason" in reply && typeof reply.reason === "string") {
    const reason = clean(reply.reason).slice(0, 240).trim();
    return reason ? "引擎拒绝了请求（" + reason + "）" : "预测引擎拒绝了请求";
  }
}

export function verifiedText(stdout: string): string | undefined {
  const reply = parseLine(stdout);
  if (reply && typeof reply === "object" && "ok" in reply && reply.ok === true
      && "display" in reply && typeof reply.display === "string" && reply.display.trim()) {
    return reply.display.split("\n").map(clean).join("\n");
  }
}

/** Whole-ledger event summaries are not title searches. Any unrecognized
 * word (including a company, date, exclusion or subject) leaves filters alone. */
export function overviewInquiry(prompt: string): boolean {
  const text = prompt.normalize("NFKC").toLowerCase().trim();
  if (/^(what|which) (recent |current )?(events|developments) (are worth (watching|following)|should i (watch|follow))( right now| currently)?[?.!]*$/.test(text)) return true;
  if (!/(事件|动态|大事|动向)/.test(text) || !/(关注|留意|总览|概览|重点|重要)/.test(text)) return false;
  const rest = text.replace(/[\s?！!。.,、]+/gu, "")
    .replace(/给我|告诉我|帮我|请问|请|列出|看看|说说|概括|总结|介绍|一下|最近|近期|当前|现在|目前|重要|值得|需要|关注|留意|重点|哪些|什么|事件|动态|大事|动向|总览|概览|未决|还没揭晓|待揭晓|判断|已经|发生|变化|改变|以及|同时|分别|有|和|的|还|是|在|了|吗|呢/g, "");
  return rest === "";
}

/** Bind a single explicit rolling period to a read-only experiment request. */
export function rollingDays(prompt: string): number | undefined {
  const periods = new Set<number>();
  const text = prompt.normalize("NFKC").toLowerCase();
  if (/不要|不看|排除|并非|不是|不限|除了|对比|相比|\b(?:except|not|exclude|compare|versus)\b/.test(text)) return;
  for (const match of text.matchAll(/(?:最近|过去|近)\s*(?:([1-9][0-9]{0,2})\s*(?:个自然日|天|日)|(?:一个|1个|一|1)\s*月|(三十|七|一)\s*天|(?:一|1)\s*周)|\b(?:last|past)\s+(?:([1-9][0-9]{0,2})\s+days?|week|month)\b/g)) {
    const days = Number(match[1] || match[3]) ||
      (match[2] === "一" ? 1 : /周|week|七/.test(match[0]) ? 7 : 30);
    if (days > 365) throw new Error("实验的回顾范围须为 1 至 365 天");
    periods.add(days);
  }
  return periods.size === 1 ? [...periods][0] : undefined;
}

/** A lead is measured before the deadline, never backwards from today's date.
 * Only an unambiguous group-level scoring request may narrow a read schema. */
export function leadInquiry(prompt: string): { horizon: string; cohort?: string; domain?: string } | undefined {
  const q = prompt.normalize("NFKC").toLowerCase();
  if (/(?:q_[0-9a-f]+|legacy-\d+|这道|该题|这题|那道|题号|如果|假设|试算|重新|建题|请预测|生成预测|更新预测|方法|实验|策略|最近|过去|不要|排除|不是|不看|而非|个别|首次|最终)|\b(?:if|suppose|which method|experiment|scenario|not|except|exclude|first|final|past|last)\b/.test(q)) return;
  if (!/(?:评分|计分|战绩|评测|成绩|覆盖率|得分|与市场相比|相对市场|未决题|预测表现|准确率|拒答率)|\b(?:score[ds]?|scoring|eligible|coverage|accuracy|brier|log loss|performance|unresolved forecasts?)\b/.test(q)) return;
  const matches = [...q.matchAll(/提前\s*([0-9]+|三十|七|一)\s*(?:个自然日|天|日)|\b([0-9]+)[\s-]*days?[\s-]*(?:ahead|lead|horizon)\b/g)];
  if (matches.length !== 1 || /(?:、|和|还是|或|与|以及|及|对比|相比|至|到|[-–~])\s*(?:提前\s*)?(?:[0-9]+|三十|七|一)\s*(?:天|日)|\b(?:and|or|vs)\s*\d+/i.test(q)) return;
  const value = matches[0][1] || matches[0][2];
  const days = ({ "一": 1, "七": 7, "三十": 30 } as Record<string, number>)[value] ?? Number(value);
  if (![1, 7, 30].includes(days)) return;
  const buckets = [
    [/独立评测|独立题单|独立面板|\bbenchmark\b/.test(q), "benchmark"],
    [/自主选题|自主发现|\bautonomous\b/.test(q), "autonomous"],
    [/用户问题|用户提问|用户题|\buser questions?\b/.test(q), "user"],
  ] as const;
  const selected = buckets.filter(([active]) => active);
  if (selected.length > 1) return;
  const domains = [
    [/科技|人工智能|软件|技术领域|\b(?:tech|technology|ai)\b/.test(q), "tech"],
    [/宏观|非农|就业|通胀|利率|\b(?:macro|macroeconomic|inflation|payrolls?)\b/.test(q), "macro"],
    [/企业|监管|并购|财报|\b(?:corporate|mergers?|regulatory)\b/.test(q), "corporate"],
    [/供应链|国际事件|原油|天然气|铁路|\b(?:supply chain|inventory|railway)\b/.test(q), "supply"],
    [/价格|行情|比特币|以太坊|白银|\b(?:price|prices|bitcoin|btc|eth)\b/.test(q), "price"],
  ] as const;
  const sectors = domains.filter(([active]) => active);
  if (sectors.length > 1) return;
  return {
    horizon: String(days) + "d",
    ...(selected.length ? {cohort: selected[0][1]} : {}),
    ...(sectors.length ? {domain: sectors[0][1]} : {}),
  };
}

/** 小上下文只传完整 JSON。先缩短列表和长正文，保留标量，禁止截断半个数字当结论。 */
export function resultJson(stdout: string, archive = false, complete = false): string {
  const reply = parseLine(stdout);
  if (!reply || typeof reply !== "object" || "error" in reply) throw new Error("读取数据失败");
  if (!archive) {
    if (!("ok" in reply) || reply.ok !== true || !("result" in reply) || reply.result == null) {
      throw new Error(safeReason(stdout) || "引擎返回缺少成功标记或结果");
    }
  }
  const source = archive
    ? (Array.isArray(reply) ? { items: reply } : reply)
    : { ok: true, result: (reply as { result: unknown }).result };
  const record = !archive && "result" in source ? source.result : null;
  const question = !!record && typeof record === "object" && "latest" in record && "negative_outcome" in record;
  const limits = complete ? [[Infinity, Infinity]] : [[12, 600], [12, 600], [5, 360], [3, 220], [1, 120]];
  for (const [step, [items, length]] of limits.entries()) {
    if (step === 1 && !question) continue;
    let limited = false;
    const text = JSON.stringify(source, function (name, value) {
      if (/(?:^|_)(?:authorization|cookie|headers?|api_?key|secret|token|password|dsn|database_?url|env|stderr|traceback|file_?path|private_?key|local_?key)$/i.test(name)) {
        return undefined;
      }
      // Drop duplicate metadata before slicing the facts that the terminal uses.
      // A repeated abstract is less important than a second citation warning.
      if (question && step && (
        (name === "summary" && "available_at" in this && "url" in this) ||
        (this === record && (["warnings", "changes"].includes(name) ||
          (name === "attempt_reason" && value == null))) ||
        (["research_id", "trigger", "display_note", "blind_exclusion"].includes(name) && "freeze_id" in this)
      )) {
        limited = true;
        return undefined;
      }
      // 不能把区间截成单个端点，也不能只保留某一组的分母或对比项。
      if (Array.isArray(value) && value.length > items &&
          !["ci", "interval", "confidence_interval", "comparisons", "by_domain", "by_horizon", "research_warnings", "checkpoints"].includes(name)) {
        limited = true;
        return value.slice(0, items);
      }
      if (typeof value === "string") {
        const safe = clean(value);
        if (safe.length <= length) return safe;
        limited = true;
        return /^https?:\/\//i.test(safe) ? "[长链接已略]" : safe.slice(0, length) + "…";
      }
      return value;
    });
    if (complete) return text;
    if (text.length <= 4200) {
      if (!limited) return text;
      const data = JSON.parse(text);
      const marked = JSON.stringify(Array.isArray(data) ? { items: data, truncated: true } : { ...data, truncated: true });
      if (marked.length <= 4200) return marked;
    }
  }
  throw new Error("结果超出模型上下文，请按领域、题号或关键词缩小范围");
}

/** Preserve the complete redacted score report locally. The language model
 * sees the engine's verified explanation, never a partial set of test arms. */
export function scoreResponse(stdout: string, display: string) {
  const full = resultJson(stdout, false, true);
  if (full.length <= 4200) return;
  const report = JSON.parse(full).result;
  if (!report || !Array.isArray(report.comparisons) || !Number.isInteger(report.n)
      || !choices.horizon.includes(report.horizon) || !choices.cohort.includes(report.cohort)) {
    throw new Error("成绩报告字段不完整");
  }
  const text = JSON.stringify({ok:true,result:{summary:clean(display)}});
  if (text.length > 4200) throw new Error("成绩摘要过长，请限定评测领域或提前量");
  return {text, report};
}
