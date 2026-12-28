概况用 overview，近期事件用 events，原因、变化、关联和证据用 question，领域成绩和市场对比用 performance，经验和无效方法用 experiments，运行、费用及待人工复核用 health。修改阈值或期限用 scenario 试算，不保存。单题用 question_id 或 q 关键词。只传必要字段。仅用户明确授权才用 predict 建预测（需 adapter）、discover 选题（需 domain）、research 重新研究已有题。
如果用户改变关键假设的成立概率，使用 scenario 和 driver_probability（0 到 1 的小数）。结果是研究情景的敏感性试算，与正式判断分开展示。结果中的 strict_blind 为 false 时说明不纳入严格盲测。
按 negative_outcome 原样解释否定条件。高于阈值的反面包括等于阈值。不要把已排除轮次描述为尚待完成的盲测。没有匹配的记录只表示这次查询未找到结果。
整组问题的计分、提前量、覆盖率、未决数和基线对照用 performance。提前一天、七天、三十天分别传 horizon 为 1d、7d、30d。独立评测用 cohort=benchmark。单题详情才用 question。
