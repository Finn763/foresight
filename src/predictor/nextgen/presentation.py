"""Render exact ledger values for both TUI and single-request answers."""


def _archive_result(row: dict) -> list[str]:
    def value(x):
        return "是" if x is True else "否" if x is False else "未确认"

    case = row.get("archive_case") or {}
    lines = [
        f"**{row['title']}**　`{row['id']}`",
        "仅供旧档复核，不用作新协议真值、成绩或训练样本。",
    ]
    if not case.get("available"):
        return [*lines, "无法核对原导入批次，暂不显示旧标签和分数。"]
    sources = {
        "manual_or_other": "人工或其他旧途径",
        "llm": "旧模型判定",
        "llm_fallback": "旧模型兜底",
        "pending": "未判定",
        "missing": "来源缺失",
        "legacy_gamma": "旧市场解析",
        "quote": "旧报价",
    }
    lines.append(f"旧标签为{value(case['legacy_outcome'])}，来源为{sources[case['basis']]}。")
    if "no_logged_citations" in case.get("flags", ()):
        lines.append("旧判定日志未记录引文，无法从该日志还原判定证据。")
    if market := case.get("polymarket"):
        info = f"合约 {market['market_id']} 的结算结果为{value(market.get('market_outcome'))}。"
        if market.get("comparison") == "mismatch":
            info += "与旧标签相反，须核对原判据和时间窗。"
        lines.append(info)
    s = case["scores"]
    lines.append(
        f"旧档共 {s['prediction_count']} 条预测，保存 {s['stored_score_count']} 个分数。按旧标签复算，{s['mismatch_count']} 个不符，{s['uncheckable_count']} 个无法复算。"
    )
    for p in s["samples"]:
        if p["check"] == "mismatch":
            lines.append(
                f"旧预测 {p['prediction_id']} 当时为 {p['legacy_probability']:.2%}，旧 Brier {p['legacy_brier']:.6f}，复算 {p['recomputed_brier']:.6f}。"
            )
    return lines


def _window_name(selection: str | None) -> str:
    from .events import PANEL_PLAN, PLAN

    return {PLAN["selection"]: "首批窗口", PANEL_PLAN["selection"]: "扩展窗口"}.get(selection, "")


def _domain_result(name: str, row: dict) -> str:
    text = f"{name}有 {row['n']} 个评分样本"
    if row.get("coverage") is not None:
        text += (
            f"，实际作答 {row['answered']} 题（覆盖率 {row['coverage']:.2%}），"
            f"按预登记规则替代 {row['substituted']} 题"
        )
        reasons = [
            f"{label} {row[key]} 题"
            for key, label in (
                ("refused", "拒答"),
                ("missing", "缺答"),
                ("disqualified", "资格不符"),
            )
            if row.get(key)
        ]
        if reasons:
            text += "（" + "、".join(reasons) + "）"
    text += f"。服务 Brier 为 {row['brier']:.4f}。"
    if row.get("answered_brier") is not None:
        text += f"仅实际作答的 Brier 为 {row['answered_brier']:.4f}。"
    return text


def _comparison_result(label: str, row: dict) -> str:
    independent = row.get("test_kind") == "independent"
    name = label
    if independent:
        name = f"{_window_name(row.get('selection'))}独立检验 · {label}"
        if row.get("scope") == "registered_unrate_gt":
            name += "（扩展登记后原面板新增的“美国失业率 UNRATE 首发值是否高于阈值”题）"
    elif row.get("test_kind") == "descriptive":
        name += "（描述性对照）"
    denominator = row.get("denominator")
    if denominator == 0:
        return name + "暂无可评分的适用题。"
    count = f"{row['n']}/{denominator}" if denominator else str(row["n"])
    basis = "适用题" if independent else "本组已评分题"
    text = f"{name}，{basis}中配对 {count} 题"
    if row.get("coverage") is not None:
        text += f"（覆盖率 {row['coverage']:.2%}）"
    if not row["n"] or row.get("brier") is None or row.get("service_brier") is None:
        return text + "，暂无有效配对。"
    system = "本系统实际作答" if independent else "本系统服务"
    text += f"。同题 Brier 为{system} {row['service_brier']:.4f}，{label} {row['brier']:.4f}。"
    claim = "can_claim_market" if row["arm"] == "market" else "can_claim"
    if independent and not row.get(claim):
        text += "本项尚不能证明优势。"
    return text


def grounded_answer(actions: list[str], results: list[dict], answer: str) -> str:
    """Present probabilities from verified tool fields. A question is never an assertion."""
    if not actions or not results:
        return answer
    action = actions[-1]
    payload = results[-1].get("result")
    if not isinstance(payload, dict):
        return answer
    if action == "question" and payload.get("cohort") == "legacy" and payload.get("archive_case"):
        return "\n".join(_archive_result(payload))
    if action == "health" and "status" in payload and "details" in payload:
        h = payload["details"]
        state = "正常" if payload["status"] == "ok" else "降级，需复核"
        text = [
            f"系统状态　{state}。最近一次业务成功时间为 {payload.get('last_success_at') or '暂无记录'}。",
            f"失败任务 {payload.get('failed_jobs', 0)} 个，逾期 {h.get('overdue', 0)} 个，"
            f"日历异常 {h.get('calendar_errors', 0)} 项，待人工复核 {h.get('pending_review', 0)} 项。",
        ]
        if payload.get("coverage") is not None:
            text.append(f"登记题签发覆盖率 {payload['coverage']:.2%}。")
        if "spent_micro" in payload:
            text.append(
                f"今日已占用 {payload['spent_micro'] / 1e6:.6f} 元，日上限 {payload['cap']:g} 元。"
                f"本月已占用 {payload['month_spent_micro'] / 1e6:.6f} 元，月上限 {payload['month_cap']:g} 元。"
            )
        if payload.get("uncertain_micro"):
            text.append(
                f"其中 {payload['uncertain_micro'] / 1e6:.6f} 元无确定结算回执，按保留金额占用预算。"
            )
        for key, explanation in (
            ("no_source_checks", "尚无官方或一手来源核查记录。新装离线空库也会显示降级。"),
            ("source_clock_error", "来源核查时间晚于系统时钟，需核对时间设置。"),
            ("source_checks_overdue", "已连续 26 小时没有新的来源核查。"),
            ("business_inactive", "近三小时无有效业务成功记录。"),
        ):
            if h.get(key):
                text.append(explanation)
        for key, label in (
            ("calendar_holds", "首发日期冲突"),
            ("calendar_crosscheck_errors", "独立日历核对源异常"),
            ("calendar_unknown", "尚无独立日程证明"),
            ("stalled", "任务连续重试"),
            ("stale_sources", "数据过期"),
            ("stale_exports", "备份或分析快照过期"),
            ("missing_exports", "当前目录缺少已完成的备份或分析快照"),
            ("rotation_skipped", "轮转异常"),
            ("missing_studies", "缺少研究"),
            ("observed_before_study", "首次研究前已有观测，缺答保留在服务分母"),
            ("missing_settlements", "缺少核验"),
            ("invalid_settlements", "核验持续缺少合格来源"),
            ("critical", "关键告警"),
        ):
            if h.get(key):
                text.append(f"{label} {h[key]} 项。")
        if triage := payload.get("triage"):
            counts = triage["counts"]
            text.append(
                f"按题去重后，建议人工核查 {counts['manual_questions']} 道。"
                f"新协议争议 {counts['formal_review_questions']} 道，旧协议复核列表共 {counts['legacy_reviews']} 道。"
            )
            if counts.get("legacy_checked"):
                text.append(f"旧档已有 {counts['legacy_checked']} 道核查过当前版本，仍保持隔离。")
            if effort := triage.get("maintenance"):
                minutes = effort["minutes"]
                note = (
                    "尚未填报，实际投入未知"
                    if minutes is None
                    else f"所有者累计填报 {minutes} 分钟"
                )
                if effort.get("over_by"):
                    note += f"，已超出目标 {effort['over_by']} 分钟"
                text.append(
                    f"{effort['month']} UTC 人工维护目标 {effort['target_minutes']} 分钟。{note}。"
                )
            for row in triage["first_batch"]:
                command = (
                    "review " + row["question_id"] + " " + row["review_id"]
                    if row.get("review_id")
                    else "detail " + row["question_id"]
                )
                text.append(f"· `foresight-lab {command}`　{row['reason']}")
        return "\n".join(text)
    if action == "discover" and "reason" in payload:
        if payload.get("question_id"):
            return f"已登记 `{payload['question_id']}`，等待研究任务完成。\n选题依据　{payload['reason']}"
        return "本轮没有新增问题。" + str(payload["reason"])
    if action == "performance" and "horizon" in payload:
        named = {
            "first": "首次预测",
            "30d": "提前 30 天",
            "7d": "提前 7 天",
            "1d": "提前 1 天",
            "final": "最终有效预测",
        }
        groups = {"benchmark": "独立评测", "autonomous": "自主选题", "user": "用户问题"}
        domains = {
            "tech": "科技与 AI",
            "supply": "供应链与国际事件",
            "price": "行情",
            "macro": "宏观经济",
            "corporate": "企业与监管",
        }
        scope = (
            groups.get(payload.get("cohort"), "前瞻记录")
            + " · "
            + named.get(payload["horizon"], payload["horizon"])
        )
        if payload.get("cohort") == "benchmark":
            if window_name := _window_name(payload.get("selection")):
                scope += " · " + window_name
        if "rows" in payload:
            rows = payload["rows"]
            if not rows or not rows[0].get("n"):
                name = domains.get(payload.get("domain"), "该领域")
                return f"{scope}。{name}尚无可评分样本。"
            row = rows[0]
            return scope + "。" + _domain_result(domains[row["domain"]], row) + "仅供描述。"
        progress = []
        for window in payload.get("checkpoints") or []:
            label = _window_name(window["selection"])
            if window.get("void"):
                progress.append(f"{label}有 {window['void']} 道题已作废，不计分。")
            if not window["pending"]:
                continue
            next_at = window.get("next_at")
            progress.append(
                f"{label}仍有 {window['pending']} 道未决题。{window['locked']} 道已过签发截面，"
                f"其中 {window['locked_pairs']} 道有同轮正式作答及基线。"
                + (f"下一截面为 {next_at[:10]} {next_at[11:19]} UTC。" if next_at else "")
            )
        for trial in payload.get("readiness", ()):
            label = _window_name(trial["selection"])
            needed = trial.get("events_at_gain_03")
            if needed:
                progress.append(
                    f"{label}的条件算例要求至少 {trial['event_floor']} 个独立事件。"
                    f"即使每个事件的误差都改善 0.03，也至少要 {needed} 个才能通过区间检验。"
                )
            if trial["early_risks"]:
                progress.append(
                    f"{label}有 {trial['early_risks']} 道未决题可能提前公开。"
                    "若独立核验确认，七天资格可能失效。停报本身不算揭晓。"
                )
        if payload.get("upcoming"):
            progress.append("接下来到达截面的未决题（最多三道）")
            for item in payload["upcoming"]:
                stamp = item["cutoff"]
                progress.append(
                    f"- {stamp[:10]} {stamp[11:19]} UTC　{item['adapter']}　`{item['question_id']}`"
                )
        if payload.get("n"):
            service = f"服务 Brier 为 {payload['brier']:.4f}。"
            if payload.get("substituted"):
                service += f"其中 {payload['substituted']} 题使用预登记替代值。"
            lines = [
                scope
                + f"。已评分 {payload['n']} 题，实际作答 {payload['answered']} 题，拒答 {payload['refused']} 题。",
                service,
            ]
            if payload.get("answered_brier") is not None:
                lines.append(f"仅实际作答的 Brier 为 {payload['answered_brier']:.4f}。")
            for row in payload.get("by_domain", []):
                if row["n"] and row["brier"] is not None:
                    lines.append(_domain_result(domains[row["domain"]], row))
            covered = {r["domain"] for r in payload.get("by_domain", []) if r["n"]}
            if covered and covered < domains.keys():
                missing = "、".join(name for tag, name in domains.items() if tag not in covered)
                lines.append(f"{missing}在本截面暂无评分样本，不能据此给所有领域排名。")
            if not payload.get("can_claim"):
                lines.append("本组服务成绩尚不能证明稳定优势。")
        else:
            lines = [scope + "。目前没有合格的评分样本，不能判断本组的服务表现。"]
        # Independent tests can have scored pairs before the original panel has any labels.
        by_method = {row["arm"]: row for row in payload.get("comparisons", [])}
        for arm, label in (
            ("baseline", "统计基线"),
            ("zero_shot", "单模型零样本"),
            ("market", "同期市场"),
        ):
            row = by_method.get(arm)
            if row and (payload.get("n") or row.get("denominator") or arm == "market"):
                lines.append(_comparison_result(label, row))
        activity = payload.get("pending_market")
        if activity and activity["pending"]:
            text = (
                f"同一队列跨窗口共有 {activity['pending']} 道未决题（不含已作废和争议题）。"
                f"其中 {activity['with_receipt']} 道有冻结后的同题市场报价回执。"
            )
            if payload.get("cohort") == "benchmark" and activity["with_receipt"]:
                text += f"其中 {activity['registered']} 道属于扩展市场检验题单。"
            lines.append(text + "此处不限提前量，未决不计分。")
            if last := activity.get("latest"):
                lines.append(
                    f"最近一笔未决题报价于 {last['read_at'][:10]} {last['read_at'][11:19]} UTC 取得，"
                    f"合约 {last['contract']}，题号 `{last['question_id']}`。"
                )
        lines.extend(progress)
        return "\n".join(lines)
    if action == "experiments" and "lessons" in payload:
        period = f"最近 {payload['days']} 天" if payload.get("days") else "所选队列"
        studies = payload.get("experiments", [])
        notes = payload["lessons"]
        lines = []
        if not studies and not notes:
            lines.append(
                period + "尚无新策略决定或通过验证的经验，暂无依据认定哪种方法有效或无效。"
            )
        else:
            states = {
                "registered": "已登记",
                "testing": "验证中",
                "promoted": "已晋升",
                "retired": "已淘汰",
                "rolled_back": "已回退",
                "candidate": "候选",
                "revoked": "已撤销",
                "verified": "已验证",
            }
            lines.append(f"{period}有 {len(studies)} 项策略记录和 {len(notes)} 条经验记录。")
            for item in studies[:5]:
                state = (
                    "暂停使用"
                    if item.get("suspended")
                    else states.get(item["status"], item["status"])
                )
                lines.append(f"{item['strategy']}（{state}，{item['n']} 个事件）{item['reason']}")
            for note in notes[:5]:
                lines.append(f"【{states.get(note['status'], note['status'])}】{note['title']}")
        diagnostics = payload.get("attribution") or {}
        if payload.get("days"):
            lines.append("时段只筛选经验和策略决定，以下研究对照与归因按登记后累计统计。")
        if diagnostics.get("insufficient_lead"):
            lines.append(
                f"有 {diagnostics['insufficient_lead']} 道已决题登记时提前量不足七天，"
                "单列展示，不计入策略错误或训练。"
            )
        delivery = payload.get("delivery")
        if delivery and delivery.get("error"):
            lines.append("未来周软件交付实验的记录未能通过核对，暂停展示。")
        elif delivery:
            lines.append(
                f"未来周软件交付对照已登记 {delivery['targets']} 个目标，"
                f"已签发 {delivery['issued']} 个（含拒答 {delivery['refused']} 个），"
                f"漏签 {delivery['missed']} 个，已核验并评分 {delivery['verified']} 个。"
                "该项仅用于诊断，不能单独晋升策略。"
            )
        extra = payload.get("ablations") or {}
        if extra.get("error"):
            lines.append("研究方法对照未通过复核，结果暂不可用。")
        elif extra.get("registered"):
            methods = extra["methods"]
            lines.append(
                f"另有 {len(methods)} 组研究方法对照，累计完成 {sum(m['completed'] for m in methods)} 次，"
                f"已揭晓并配对 {sum(m['paired'] for m in methods)} 个事件。仅供研究，不参与正式评分或策略晋升。"
            )
            invalid = sum(m.get("invalid", 0) for m in methods)
            if invalid:
                lines.append(f"另有 {invalid} 次输出未通过验证，已保留失败记录。")
        challengers = payload.get("challengers") or {}
        if challengers.get("error"):
            lines.append("候选方法材料未通过核查，暂不展示。")
        elif challengers.get("registered"):
            for m in challengers["methods"]:
                lines.append(
                    f"候选方法「{m['title']}」已登记 {m['assigned']} 个事件，完成 {m['completed']} 个，"
                    f"拒答 {m['refused']} 个，超时缺答 {m.get('missing', 0)} 个，"
                    f"已揭晓配对 {m['paired']} 个。只作诊断。"
                )
                if m.get("events"):
                    lines.append(
                        f"可评估 {m['events']} 个事件，候选覆盖率 {m['coverage']:.2%}，"
                        f"现役覆盖率 {m['reference_coverage']:.2%}，服务 Brier 改善 {m['delta']:+.4f}。"
                    )
        return "\n".join(lines)
    if (
        action == "scenario"
        and payload.get("saved") is False
        and all(type(payload.get(k)) in (int, float) for k in ("conditional", "original"))
    ):
        label = "Agent 条件研究" if payload.get("arm") == "agent" else "专业模型"
        lines = []
        if payload.get("driver"):
            lines.append(
                f"把「{payload['driver']}」的假设概率从 {payload['assumptions']['h']:.2%} "
                f"改为 {payload['driver_probability']:.2%}。"
            )
            if payload.get("reviewers_held_fixed"):
                lines.append(f"另有 {payload['reviewers_held_fixed']} 份独立判断保持不变。")
        lines.append(f"{label}试算从 {payload['original']:.2%} 变为 {payload['conditional']:.2%}。")
        if payload.get("official") is not None:
            lines.append(f"该轮正式概率仍为 {payload['official']:.2%}。")
        lines.append("正式预测及历史记录未改变。")
        return "\n".join(lines)
    if action == "question" and "items" in payload and "count" in payload:
        if not payload["items"]:
            return "没有匹配该条件的预测题。请核对指标、参考月份和阈值。"
        return "\n".join(
            [
                f"有 {payload['count']} 道候选题，尚未选定具体问题。可按题号查看判断依据。",
                *(f"- {item['title']}　`{item['question_id']}`" for item in payload["items"]),
            ]
        )
    if (
        action in ("events", "overview")
        and payload.get("count") == 0
        and payload.get("items") == []
    ):
        return "本次没有匹配的事件。可缩短关键词，或直接使用题号查询。"
    if action in ("events", "overview") and payload.get("items"):
        rows = payload["items"]
    elif action in ("predict", "research", "question") and payload.get("title"):
        rows = [payload]
    else:
        return answer
    lines = []
    if action in ("events", "overview") and "count" in payload:
        lines.append(
            f"共匹配 {payload['count']} 道题，展示 {len(rows)} 道。{payload.get('note', '')}"
        )
    for row in rows:
        if not isinstance(row, dict) or not row.get("title"):
            continue
        latest = row.get("latest") or row
        p = latest.get("probability")
        result = row.get("outcome")
        status = row.get("status")
        answer_value = result.get("outcome") if isinstance(result, dict) else result
        state = {
            "void": "已作废",
            "review": "待人工复核",
            "pending": "已停止出报，待核验",
        }.get(status)
        if status == "verified" and answer_value in (0, 1):
            state = "已核验为是" if answer_value else "已核验为否"
        value = (
            ("历史正式概率" if state else "正式概率") + f" {p:.2%}"
            if type(p) in (int, float) and 0 <= p <= 1
            else "本轮拒答"
            if latest.get("decision") == "refuse"
            else "暂无正式预测"
        )
        if state:
            value = state + " · " + value
        deadline = row.get("deadline")
        title = row["title"]
        ident = row.get("question_id") or row.get("id") or ""
        context = ""
        if row.get("attention"):
            from .briefing import DOMAINS

            context = f"{DOMAINS.get(row['domain'], row['domain'])} · {row['attention']}\n"
        lines.append(
            f"{context}**{title}**\n{value}"
            + (f" · 截止 {deadline}" if deadline else "")
            + f"\n`{ident}`"
        )
        if latest.get("strict_blind") is False and p is not None:
            lines.append("此轮不纳入严格盲测。")
        study = (
            "已隔离"
            if row.get("study_excluded")
            else {"refuse": "拒答", "failed": "失败", "defer": "延期"}.get(row.get("decision"))
        )
        if study:
            observed = row.get("finished_at") or latest.get("issued_at") or ""
            notice = f"最近研究 {observed} {study}。"
            if p is not None:
                notice += "显示上一次有效判断。"
            if row.get("attempt_reason") and (p is not None or row.get("study_excluded")):
                label = "拒答说明（未经独立核实）" if study == "拒答" else "原因"
                notice += label + "　" + row["attempt_reason"]
            lines.append(notice)
        if action in ("question", "predict", "research"):
            if row.get("cohort") == "legacy":
                lines.append("旧协议归档，仅用于核查历史材料。")
            issued = latest.get("created_at") or latest.get("issued_at")
            if issued and p is not None:
                cutoff = latest.get("cutoff")
                lines.append(f"签发于 {issued}。" + (f"信息截止 {cutoff}。" if cutoff else ""))
            old = latest.get("previous")
            if type(old) in (int, float) and type(p) in (int, float) and 0 <= old <= 1:
                if f"{old:.2%}" != f"{p:.2%}":
                    lines.append(
                        f"上一次有效签发为 {old:.2%}，本次变化 {(p - old) * 100:+.2f} 个百分点。"
                    )
                    if latest.get("duration_change"):
                        lines.append(latest["duration_change"])
            if row.get("negative_outcome"):
                lines.append("否定条件　" + row["negative_outcome"])
            arms = latest.get("arms") or {}
            paired = []
            for arm, label in (
                ("baseline", "统计基线"),
                ("specialist", "领域模型"),
                ("zero_shot", "零样本"),
                ("agent", "Agent 研究"),
            ):
                prob = arms.get(arm)
                if type(prob) in (int, float) and 0 <= prob <= 1:
                    paired.append(f"{label} {prob:.2%}")
            if paired:
                lines.append("同轮对照　" + "，".join(paired) + "。")
                if latest.get("baseline_reason") and "baseline" in arms:
                    lines.append("基线算法　" + latest["baseline_reason"])
            if quote := row.get("quote"):
                notes = f"同期市场　{quote['provider']} 双边 {quote['bid']:.2%} / {quote['ask']:.2%}，中点 {(quote['bid'] + quote['ask']) / 2:.2%}。"
                blend = latest.get("arms", {}).get("blend")
                if blend is not None:
                    notes += f"融合对照 {blend:.2%}，取价时间 {quote['fetched_at']}。"
                if quote.get("basis") == "normal_release_only":
                    notes += "仅适用于正常首发，交易所另有缺报处理。"
                lines.append(notes)
            elif issue := latest.get("quote_issue"):
                lines.append(f"同期市场未配对，未生成融合对照。{issue['reason']}。")
            if state and isinstance(result, dict):
                when = result.get("verified_at") if status == "verified" else None
                remark = result.get("reason") or ""
                if when or remark:
                    lines.append(
                        ("独立核验　" if when else "判定说明　") + (when or "") + " " + remark
                    )
            if status == "pending" and (observed := row.get("observation")):
                lines.append(
                    f"停报证据　{observed['recorded_at']} 记录。{observed['description']} "
                    f"[{observed['title']}]({observed['url']})。仍待完整核验。"
                )
            reason = latest.get("reason") or latest.get("rationale")
            if reason:
                label = (
                    "拒答说明（未经独立核实）" if latest.get("decision") == "refuse" else "计算依据"
                )
                lines.append(label + "　" + reason)
            if latest.get("research_reason"):
                lines.append("研究判断　" + latest["research_reason"])
            if issues := latest.get("research_warnings"):
                lines.append("引文核查　" + "".join(issues))
            for fact in row.get("claims", []):
                if fact.get("kind") in ("observations", "historical_cases"):
                    lines.append("快照核对　" + fact["statement"])
            if latest.get("changes"):
                lines.append("本轮变化　" + " / ".join(latest["changes"][:3]))
            for relation in row.get("relationships", []):
                kind = {
                    "correlation": "历史相关",
                    "hypothesis": "待验证假设",
                    "fact": "已核对事实",
                }[relation["kind"]]
                lines.append(
                    kind + "　" + relation["basis"] + "　失效条件　" + relation["invalidation"]
                )
            if row.get("evidence"):
                lines.append(
                    "资料　" + "  ".join(f"[{d['title']}]({d['url']})" for d in row["evidence"][:3])
                )
    return "\n\n".join(lines) if lines else answer
