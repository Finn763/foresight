# EIA-912 四区工作气量条件

仅对未来的 `supply:gas` 研究提供 `gas_regions_v1`。登记标题固定为「下期 EIA-912 周报中，中西部、山区、太平洋、南中部四区至少两区天然气工作气量低于本期」。反向假设沿用复核器的 `未满足条件「原登记标题」` 模板。旧 `flow`、`production` 等登记保持原义，缺少新协议的记录不能补录成这个条件。

## 判断和反证

设本期周五为 B，主问题的目标周五必须是 B + 7 天。用目标周报的本周列与冻结时 B 周的工作气量逐区比较。每区严格下降计 1，持平或增加计 0。四区数据均有效时，2 至 4 区下降为真，0 或 1 区下降为假。出现缺报、冲突或修订时，正反两方均保持未决。

| 区域 | JSON `series_id` | CSV 行名 | 2026-12-11 → 2026-12-18，Bcf |
| --- | --- | --- | ---: |
| 中西部 | `png.nw2_epg0_swo_r32_bcf.w` | Midwest | 1,064 → 1,025 |
| 山区 | `png.nw2_epg0_swo_r34_bcf.w` | Mountain | 247 → 239 |
| 太平洋 | `png.nw2_epg0_swo_r35_bcf.w` | Pacific | 290 → 281 |
| 南中部 | `png.nw2_epg0_swo_r33_bcf.w` | South Central | 1,260 → 1,238 |

只用地下工作气量存量，单位 Bcf（十亿立方英尺）。不计 East、Total、Salt 和 Nonsalt，不把净变动或隐含流量当作存量。假如全国总量下降，四区中只有中西部下降，条件仍为假。反过来，两区小幅下降、其余地区大幅增加时，条件仍可为真。该计数仅用于解释和检验研究假设，归因范围为 `driver_only`。它不决定全国库存阈值题的真值，不参与正式评分、训练或经验晋升。

## 来源与时间边界

- 测量只请求 EIA 的 [WNGSR JSON](https://ir.eia.gov/ngs/wngsr.json) 和 [WNGSR CSV](https://ir.eia.gov/ngs/wngsr.csv)。两者来自同一周报，可核对转录和口径，不能当作两个独立调查。有关调查范围见 [EIA 天然气库存](https://www.eia.gov/naturalgas/storage/) 和 [周报方法](https://ir.eia.gov/ngs/methodology.html)。
- JSON 核对周报名称、能源、存储口径、周频、两周日期、发布日期、四条唯一的地区序列、单位与来源。拒绝重复键、重复序列、非正整数和布尔值。两周的 `revision_flag`、`reclassification_flag` 及净变动对应标记必须明确为字符串 `false`。年同期一列不参与比较。
- CSV 按 UTF-8（允许 BOM）严格解析。核对表头、单位、两个周五、实际发布日及时分、下期日期和唯一地区行。B、E 列分别是本周、前周存量，H 列净变动须等于两者之差并与 JSON 相符。目标报告回列的四个前周值须与冻结值逐个一致。同一投影同一发布日期曾出现不同摘要，即使降幅方向不变也拒绝判定。
- 采用现有 `gas_release` 的纽约时区日程和节假日例外，目标周限现有 2025 至 2027 年日历。冻结时要求本期已发布、下期未发布。只在目标发布时间至再下一期发布时间之间核验，含左端、不含右端。过早不发请求，旧文件仍在时保持未决并允许窗口内重试。报告已滚动、发布时间与日程不符或双表跨期时不从历史表倒推初值。
- 两个 HTTP Date 都须晚于或等于实际发布时刻，距联合核对不超过 15 分钟。本机时钟略慢时沿用复核器至多两秒的等待，联合投影以本机实际完成核对的时刻入账，不能提前到 JSON 到达时。原主材料保留接收时刻，两秒内的时差也不得越过研究截止时间。

2026-12-27 核对的公开文件给出上表两周。2026-12-18 当周实际于 12 月 23 日美东中午 12 点发布，CSV 预告下期为 12 月 31 日。对应的目标调查周结束于 12 月 25 日，计划核验窗口为 2026-12-31 15:30 至 2027-01-07 15:30 UTC。上表是已发布的基准，离线测试中的目标周数字是构造数据。

## 主线接口

| 接口 | 调用约定 |
| --- | --- |
| `supports(adapter: str, driver: str) -> bool` | 仅上述组合为真。`TITLES: dict[str, str]` 提供固定标题。 |
| `capture(study: Study, feed: Feed, feeds: Feeds) -> dict \| None` | 主材料同时由 specialist、agent 读取后调用。其他适配器返回 None。双表通过后才写两条 `study.readings[eid, "driver"]`，各含 name、rows、digest。返回 name、rows、evidence_ids。仅把 name 和 rows 送给模型，首个 ID 用于引文。采集失败抛出 DataError。 |
| `options(study: Study) -> dict[str, str]` | 截止时间和双表基准完整时返回可选标题，否则返回空字典。 |
| `bind(spec: dict, study: Study, cutoff: datetime) -> None` | 原位绑定 driver-v2、地区、比较方向、阈值、时钟、三份主证据及两份基准。只依赖冻结记录能重建的字段，缺项写入 missing。 |
| `anchors(db: Ledger, row: dict, spec: dict) -> list[str]` | 请求前只读核对五份冻结原件、回执、引用、官方身份和基准。已有历史表仅供核对本期主材料，无新增下载。 |
| `verify(db: Ledger, feeds: Feeds, row: dict, rule: Rule) -> tuple[bool, str, dict, list[str]]` | 返回正向条件是否成立、理由、事实、两份目标周证据 ID。由复核器统一应用 inverse。 |
| `observed(spec: dict, facts: dict, met: bool, refs: list[dict], stamp: str) -> None` | 离线重算四区、摘要、凭证和时窗，七份证据必须齐全且互异。不符抛出 ValueError。 |
| `audit(t: Tx, hid: str, data: dict, stamp: str) -> None` | 在历史读取事务内紧接 observed，复核假设与冻结记录的关联、官方对象签名及对应的 checks 回执。 |

两份投影仅在账本 URL 上加 `?view=gas_regions_v1`，分别保存 JSON 序列与修订核对结果、CSV 净变动核对结果。每份投影都引用两个公开原始 URL。原始 URL 的版本链不写入新投影。内容相同的查询复用证据 ID，按本次时间另核对回执。留存范围是经过核验的结构化事实，不含完整响应或网页附注。

## 原油条件的证据缺口

同日检查的 [WPSR JSON](https://ir.eia.gov/wpsr/psw00.json) 标明数据为不含战略储备的商业原油库存。[CSV](https://ir.eia.gov/wpsr/psw00.csv) 的 1,884 条数据只有全国 `WCESTUS1` 和五个 PADD 库存序列。两表没有同周美国国内原油产量、产量单位和原始发布版本。库存、进口量及二者的变动都不能替代产量。因此本模块不给 `supply:eia:crude` 或 `supply:eia:crude_imports` 注册产量条件。
