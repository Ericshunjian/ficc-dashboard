# AI 研究与开发交接记录

### 2026-12-29 09:09（UTC+8） | WorkBuddy / 超长债情绪温度计独立页上线并接入一键管线
- 基线与分支：6f744a4 / main
- 本次目标与状态：已完成（参考东方财富固收《如何感知30Y国债的温度？》（2026-09-11）本地因果复刻三锚温度计，独立页面 + 期货端即时副卡 + 择时回测模块上线，接入每日一键管线日更）
- 改动与产物：`prepare_ultralong_thermometer.py`（新建，Wind Alice MCP 增量拉 20-30Y CFETS 成交额/成交量、发行/续发批次上市余额与 CBA21803.CS，Wind 异常自动降级本地缓存不阻断主管线）、`ultralong_thermometer.html`（新建）、`ultralong_thermometer.json`（约 322KB）、`ultralong_bond_trade_cache.json`（约 1.1MB 持久化底库，68 只母券，2019 年起）、`index.html`（新增首页入口卡）、`scripts/update_ficc_pipeline.py`（同步 Temp 工作副本 `update_ficc.py`：新增非阻断 `run_ultralong_thermometer()`，commit 白名单 +2 JSON，不动 25 项 `data_version.json`）、`AGENTS.md`（管线步骤说明）、`WORKLOG.md`
- 口径与核心指标：①三锚=换手率 MA30（负向）+ 四机构共识 MA10（保险 0.384/券商 0.232/中小行 -0.205/基金 0.179）+ 当日成交量前二券占比 MA30（负向）；共识单因子层 125 交易日滚动 Z（minp=60），合成层截至当日全历史扩展 Z（minp=20，无前视），温区取近 250 个有效信号日 P10/P30/P70/P90；综合信号只在有新鲜机构 C 的日子输出（T+1）。②起点 2021-10-26（完整覆盖 2022 年起），报告 5 锚点（2026-08-31~09-04）复刻值 [-0.1785,-0.1554,-0.1714,-0.1081,-0.0294] vs 报告 [-0.116,-0.097,-0.100,-0.042,0.013]，RMSE=0.061、分位 MAE=8.04pct、4/4 日变动方向一致，参数校准一次后已锁死。③主读数 2026-12-25：comp=-0.4195、温区「观望」（分位 18.0%），先行市场端 2026-12-28 换手率 MA30=5.99%、拥挤度 MA30=62.45%；30Y 期货 IRR 1.0557%（近一年分位 40%，较 20 日前 +117.5bp）。④20-30Y 债券余额硬校验：2026-12-25 本地聚合 51052.4 亿元，与 Wind 截面真值完全一致。⑤回测（2021-10-26~2026-12-25，30Y 全价指数）：买入持有年化 5.33%、MDD -10.66%、夏普 1.06；报告规则 T 收盘 0/5bp 年化 3.12%/2.68%（MDD -4.70%/-5.02%，年均调仓 15.9 次），严格 T+1 收盘 0/5bp 年化 3.34%/2.90%——择时主要压回撤，样本内扣成本年化跑输买入持有，页面显著标注非买卖指令。
- 验证：脚本在线连跑幂等（第二次 changed=False）、温区与分位阈值一致性断言 0 冲突、--offline 降级通过；直接调用管线函数 `run_ultralong_thermometer()` 实测返回 ok=True（增量刷新约 19s）；playwright-core + 系统 Edge E2E 20+ 项断言全过（首页入口跳转、SVG 指针与色带、5 KPI、期货副卡 4 项、机构 MA5 列、近 20 日表、3 图表标签/区间/收益率叠加/T+1 曲线开关、回测 7 行汇总与分年表、校准展开、CSV UTF-8 BOM 下载、桌面 1440px 与手机 390px 横向溢出均为 0、0 JS/console 报错）；桌面/手机/全页截图目检排版正常。
- 遗留问题与风险：①本地因果复刻非报告原版数值（对前半年换手偏热与平滑窗口不同产生温和偏移，页面折叠卡已披露 5 锚点逐项误差）；②期货副卡取自 yield_curve_data.json（30Y 期货 IRR 单券/主连口径波动较大），与现券 T+1 综合信号分开显示不混算；③回测基于全价指数与固定 ±0.25 阈值，未计滑点外冲击与期货保证金杠杆；④本机原目录受沙箱禁写未回写，Temp 管线脚本与仓库 `scripts/update_ficc_pipeline.py` 已字节级同步。
- 下一步：日常「更新FICC」直接运行 `Temp\ficc_pipeline\update_ficc.py` 即可自动刷新温度计并提交；推送后复核 GitHub Pages 线上页面与 JSON。

### 2026-12-25 16:57（UTC+8） | WorkBuddy / 机构交易子页面新增买入/卖出数据与口径切换
- 基线与分支：f8be88e / main
- 本次目标与状态：已完成（2021-06-03 以来买入、卖出、净买入三口径入库并上线；默认净买入）
- 改动与产物：`daily_update.py`（新增 parse_flow_report / build_cash_flows 增量 flows 生成；修复 build_detail 货基/理财列映射）、`bond_trading_dashboard.html`（左侧「买卖口径（现券）」切换、KPI/四图/异动/Excel 全联动）、`bond_trading_data.json`（新增顶层 `flows` dense_v1，buy 正值、sell 负值，1372 天×5券种×8机构×10期限=548,800 点/项）、`data_version.json`
- 结论与核心指标：1372 个交易日全量回填耗时约 107s，JSON 7MB→12.8MB；日常增量仅解析缺失日期（缓存命中时 0.045s、0 文件重读）。324,173 条 detail 净买入与 buy+sell(负) 最大差 0.05 亿（两位小数舍入），>0.06 亿为 0 条；货基/理财 12-24 国债≤1年修正为 -0.94 / -2.09 亿。factor 用 `bond_trading_data_merged.json` 不在本次页面范围内、未改动
- 验证：Python 全量恒等式/缓存幂等/缺失1天增量精确复现校验通过；playwright-core + Edge E2E 17 项断言全部通过（默认净买入、买卖正负号、回购切换保留与隐藏、重置恢复净买入、刷新恢复净买入、导出负值与命名、0 JS 报错）；截图目视排版正常
- 遗留问题与风险：① 原页面既有规则——期限标签单选且初始为空时 buildSeries 同时累加 9 个期限档与「合计」档（默认视图金额约为单档合计两倍）；本次买/卖/净三口径保持同一规则未擅改，待用户确认是否另修；② 本机原目录 `WorkBuddy/2026-06-22-11-07-40` 受会话沙箱禁写未直接回写，代码已通过 GitHub main 同步（其他机器拉取即得）
- 下一步：运行 Temp 一键管线 `update_ficc.py` 验证日常全流程（flows 0 重读）与 GitHub Pages 线上生效

按照 AGENTS.md 维护：每次完成有实质进展的任务后新增一条，最新在前，保留历史。这里不记录个人账户、实际持仓或受限数据。

### 2026-12-30 08:51（UTC+8） | WorkBuddy / FICC 每日数据更新与3T-TL信号推进（一键管线）
- 基线与分支：f698f4e / main
- 本次目标与状态：已完成（数据推进至 2026-12-29，曲线信号推进至 2026-12-29，healthy=true）
- 改动与产物：数据 JSON（含 curve_signal_daily.json、data_version.json、factor_data.json）与 omo_policy_7d.json、WORKLOG.md
- 结论与核心指标：OMO 无新公告（verified_through 维持 2026-12-29）；3T-TL 价差 260.6774，贝叶斯预测 0.0144 点、信号 1（up_prob 0.5106），ridge_original 0.2892、ridge_temporal -0.0062
- 超长债温度计：asof 2026-12-29，综合信号 -0.2605（温区 温和），Wind 增量刷新 ok=True
- Wind MCP 源数据：现券末 2026-12-29、10Y末 2026-12-29、DR001末 2026-12-29、IRS-1Y末 2026-12-29、TL日线末 2026-12-29、1分钟末 2026-12-29 15:15:00（累计15639根）
- 验证：零和勾稽通过；python -m unittest tests.test_curve_signal_daily -v（7/7 通过）；data_version.json 含 25 个文件；AGENTS.md 保留
- 遗留问题与风险：信号为刻度非实盘指令；本机原项目目录受会话沙箱写限制未直接回写（本管线在 Temp 工作仓库执行并推送 GitHub）
- 下一步：后续「更新FICC」继续运行本管线脚本

### 2026-12-29 09:36（UTC+8） | WorkBuddy / FICC 每日数据更新与3T-TL信号推进（一键管线）
- 基线与分支：8fa47cd / main
- 本次目标与状态：已完成（数据推进至 2026-12-28，曲线信号推进至 2026-12-28，healthy=true）
- 改动与产物：数据 JSON（含 curve_signal_daily.json、data_version.json、factor_data.json）与 omo_policy_7d.json、WORKLOG.md
- 结论与核心指标：OMO verified_through 2026-12-28 -> 2026-12-29（第254号 隔夜1030亿 利率1.25%，7天锚1.4%）；3T-TL 价差 260.6238，贝叶斯预测 0.1183 点、信号 1（up_prob 0.585），ridge_original 0.4058、ridge_temporal 0.1262
- 超长债温度计：asof 2026-12-28，综合信号 -0.3524（温区 观望），Wind 增量刷新 ok=True
- Wind MCP 源数据：现券末 2026-12-28、10Y末 2026-12-28、DR001末 2026-12-28、IRS-1Y末 2026-12-28、TL日线末 2026-12-29、1分钟末 2026-12-29 09:33:00（累计15386根）
- 验证：零和勾稽通过；python -m unittest tests.test_curve_signal_daily -v（7/7 通过）；data_version.json 含 25 个文件；AGENTS.md 保留
- 遗留问题与风险：信号为刻度非实盘指令；本机原项目目录受会话沙箱写限制未直接回写（本管线在 Temp 工作仓库执行并推送 GitHub）
- 下一步：后续「更新FICC」继续运行本管线脚本

### 2026-12-28 16:33（UTC+8） | WorkBuddy / FICC 每日数据更新与3T-TL信号推进（一键管线）
- 基线与分支：9f90320 / main
- 本次目标与状态：已完成（数据推进至 2026-12-25，曲线信号推进至 2026-12-25，healthy=true）
- 改动与产物：数据 JSON（含 curve_signal_daily.json、data_version.json、factor_data.json）与 omo_policy_7d.json、WORKLOG.md
- 结论与核心指标：OMO 无新公告（verified_through 维持 2026-12-28）；3T-TL 价差 260.7054，贝叶斯预测 0.1394 点、信号 1（up_prob 0.599），ridge_original 0.5461、ridge_temporal 0.1355
- Wind MCP 源数据：现券末 2026-12-25、10Y末 2026-12-25、DR001末 2026-12-25、IRS-1Y末 2026-12-25、TL日线末 2026-12-28、1分钟末 2026-12-28 15:15:00（累计15382根）
- 验证：零和勾稽通过；python -m unittest tests.test_curve_signal_daily -v（7/7 通过）；data_version.json 含 25 个文件；AGENTS.md 保留
- 遗留问题与风险：信号为刻度非实盘指令；本机原项目目录受会话沙箱写限制未直接回写（本管线在 Temp 工作仓库执行并推送 GitHub）
- 下一步：后续「更新FICC」继续运行本管线脚本

### 2026-12-28 11:40（UTC+8） | WorkBuddy / 因子库新增「交易共识度」分组（7机构×4变体，28条）
- 基线与分支：1555f01 / main
- 本次目标与状态：已完成（交易共识度入库并接入因子库页面，每日随一键管线自动更新）
- 改动与产物：`prepare_factor_library.py`（新增 `build_consensus` 与 `consensus` 组，追加于 groups 末尾下标5，不动 groups[0..4]）、`factor_library.html`（新增「交易共识度」标签页、机构/变体筛选、公式卡与说明）、`factor_library.json`（+28 条）、`data_version.json`（同步 size/last_updated）、WORKLOG.md
- 公式与口径：C = 净买入 / (|买入|+|卖出|)，区间 [-1,1]，+1 做多一致、-1 做空一致、0 分歧；标的为国债 20-30年；数据源 `bond_trading_data.json` 的 `flows`（买入正、卖出负，2021-06-03 起，T+1）。成交额=0 记缺失不当 0；变体事前锁定为 日度C / C_MA5（窗口有效值≥3）/ C_chg5（MA5 的5日变动）/ 成交额（辅助参考），货币基金 20-30年国债历史成交额全为 0 故整组跳过，7家×4=28 条
- 结论与核心指标：12-25 基金 C=-0.0035、C_MA5=0.0692、C_chg5=+0.0325、成交额 436.97 亿；既有 5 组（cash/repo/curve/derived/carry 共 816 条）逐项断言零变化；未混入 `load_library` 的候选筛选池与因子体检
- 验证：信号回归 `python -m unittest tests.test_curve_signal_daily -v` 7/7 通过；`prepare_curve_signal_daily.py` 实测 healthy=true、changed=false、library_changed=false（幂等）；playwright-core+Edge E2E 全过（28候选、7机构筛选、4变体筛选、卡片公式与双图渲染、现券组219回归、0 JS 报错）并目检截图
- 遗留问题与风险：共识度单因子对未来5-10日30Y收益率方向 LAG=1 非重叠 Spearman IC 约 -0.08~-0.11（方向对、未显著），定位为状态刻度而非独立强信号
- 下一步：若后续想纳入因子体检或筛选候选池，在 prepare_factor_checkup.load_library 增加该组并跑 FICC_UPDATE_CHECKUP=1 即可

### 2026-12-28 09:50（UTC+8） | WorkBuddy / FICC 每日数据更新与3T-TL信号推进（一键管线）
- 基线与分支：ddede24 / main
- 本次目标与状态：已完成（数据推进至 2026-12-25，曲线信号推进至 2026-12-25，healthy=true）
- 改动与产物：数据 JSON（含 curve_signal_daily.json、data_version.json、factor_data.json）与 omo_policy_7d.json、WORKLOG.md
- 结论与核心指标：OMO verified_through 2026-12-25 -> 2026-12-28（第253号 隔夜560亿 利率1.25%，7天锚1.4%；另用CFETS官方DR001=1.2335%修正Wind 0占位）；3T-TL 价差 260.7054，贝叶斯预测 0.1394 点、信号 1（up_prob 0.599），ridge_original 0.5461、ridge_temporal 0.1355
- 验证：零和勾稽通过；python -m unittest tests.test_curve_signal_daily -v（7/7 通过）；data_version.json 含 25 个文件；AGENTS.md 保留
- 遗留问题与风险：信号为刻度非实盘指令；本机原项目目录受会话沙箱写限制未直接回写（本管线在 Temp 工作仓库执行并推送 GitHub）
- 下一步：后续「更新FICC」继续运行本管线脚本

### 2026-12-25 16:59（UTC+8） | WorkBuddy / FICC 每日数据更新与3T-TL信号推进（一键管线）
- 基线与分支：770ca76 / main
- 本次目标与状态：已完成（数据推进至 2026-12-24，曲线信号推进至 2026-12-24，healthy=true）
- 改动与产物：数据 JSON（含 curve_signal_daily.json、data_version.json、factor_data.json）与 omo_policy_7d.json、WORKLOG.md
- 结论与核心指标：OMO 无新公告（verified_through 维持 2026-12-25）；3T-TL 价差 260.7885，贝叶斯预测 0.0232 点、信号 1（up_prob 0.5167），ridge_original 0.4808、ridge_temporal -0.0165
- 验证：零和勾稽通过；python -m unittest tests.test_curve_signal_daily -v（7/7 通过）；data_version.json 含 25 个文件；AGENTS.md 保留
- 遗留问题与风险：信号为刻度非实盘指令；本机原项目目录受会话沙箱写限制未直接回写（本管线在 Temp 工作仓库执行并推送 GitHub）
- 下一步：后续「更新FICC」继续运行本管线脚本

### 2026-12-25 09:29（UTC+8） | WorkBuddy / FICC 每日数据更新与3T-TL信号推进（一键管线）
- 基线与分支：43387b9 / main
- 本次目标与状态：已完成（数据推进至 2026-12-24，曲线信号推进至 2026-12-24，healthy=true）
- 改动与产物：数据 JSON（含 curve_signal_daily.json、data_version.json、factor_data.json）与 omo_policy_7d.json、WORKLOG.md
- 结论与核心指标：OMO verified_through 2026-12-24 -> 2026-12-25（第252号 隔夜180亿 利率1.25%，7天锚1.4%）；3T-TL 价差 260.7885，贝叶斯预测 0.0232 点、信号 1（up_prob 0.5167），ridge_original 0.4808、ridge_temporal -0.0165
- 验证：零和勾稽通过；python -m unittest tests.test_curve_signal_daily -v（7/7 通过）；data_version.json 含 25 个文件；AGENTS.md 保留
- 遗留问题与风险：信号为刻度非实盘指令；本机原项目目录受会话沙箱写限制未直接回写（本管线在 Temp 工作仓库执行并推送 GitHub）
- 下一步：后续「更新FICC」继续运行本管线脚本

### 2026-12-24 13:41（UTC+8） | WorkBuddy / 上传10年国债期货T主连IRR历史Excel供远程读取
- 基线与分支：main（ff-only 对齐远程）
- 本次目标与状态：已完成（上传源文件并推送 GitHub）
- 改动与产物：data_source/中国_10年期国债期货IRR_主连.xlsx（Wind 原始导出，约120KB，指标ID W6238867，单位%，2016-01-18 至 2026-12-23，共 2650 个交易日，日期倒序）
- 结论与核心指标：最新交易日 2026-12-23 IRR=1.1939%（Wind 格式前6行为表头说明：第1行Wind、第2行指标名称、第3行频率、第4行单位%、第5行指标ID、第6行来源，第7行起为数据，日期倒序）
- 验证：文件字节级复制自桌面原文件，已推送到 main，raw 下载链接可访问
- 遗留问题与风险：静态历史快照，不随每日一键管线自动刷新
- 下一步：远程 Codex 通过 raw.githubusercontent.com 对应 URL 直接下载读取


### 2026-12-24 09:59（UTC+8） | WorkBuddy / 固化 FICC 一键更新管线脚本
- 基线与分支：382920a / main
- 本次目标与状态：已完成（解决本机沙箱禁写导致更新卡死问题，形成可重复执行的一键工作流）
- 改动与产物：scripts/update_ficc_pipeline.py（一键管线）、AGENTS.md（新增一键管线必读说明）、WORKLOG.md
- 验证：端到端连跑三次：第1次数据/推送/线上验证通过（commit 85d5742）；第2次央行第251号公告自动核验并推进 OMO verified_through 12-23->12-24（隔夜585亿 1.25%，7天锚1.4%），纯时间戳文件自动还原，仅提交 OMO（commit d4e8249），线上验证通过；第3次无实质变化，pushed=false 零空提交通过（单次运行约2分钟，线上轮询另计约1分钟）
- 遗留问题与风险：本地原目录 `2026-06-22-11-07-40` 仍有12-17旧工作区残留（已 git stash 备份），因沙箱禁写未回写本地原目录，线上 GitHub Pages 已是最新；原目录已另存脚本副本 `scripts/update_ficc_pipeline.py`
- 下一步：本机后续「更新FICC」直接运行一键脚本（用法见 AGENTS.md「FICC 每日数据更新一键管线」）


### 2026-12-24 09:52（UTC+8） | WorkBuddy / FICC 每日数据更新与3T-TL信号推进（一键管线）
- 基线与分支：85d5742 / main
- 本次目标与状态：已完成（数据推进至 2026-12-23，曲线信号推进至 2026-12-23，healthy=true）
- 改动与产物：数据 JSON（含 curve_signal_daily.json、data_version.json、factor_data.json）与 omo_policy_7d.json、WORKLOG.md
- 结论与核心指标：OMO verified_through 2026-12-23 -> 2026-12-24（第251号 隔夜585亿 利率1.25%，7天锚1.4%）；3T-TL 价差 260.6346，贝叶斯预测 0.019 点、信号 1（up_prob 0.5139），ridge_original 0.4347、ridge_temporal -0.0695
- 验证：零和勾稽通过；python -m unittest tests.test_curve_signal_daily -v（7/7 通过）；data_version.json 含 25 个文件；AGENTS.md 保留
- 遗留问题与风险：信号为刻度非实盘指令；本机原项目目录受会话沙箱写限制未直接回写（本管线在 Temp 工作仓库执行并推送 GitHub）
- 下一步：后续「更新FICC」继续运行本管线脚本

### 2026-12-24 09:48（UTC+8） | WorkBuddy / FICC 每日数据更新与3T-TL信号推进（一键管线）
- 基线与分支：49d620f / main
- 本次目标与状态：已完成（数据推进至 2026-12-23，曲线信号推进至 2026-12-23，healthy=true）
- 改动与产物：数据 JSON（含 curve_signal_daily.json、data_version.json、factor_data.json）与 omo_policy_7d.json、WORKLOG.md
- 结论与核心指标：OMO 无新公告（verified_through 维持 2026-12-23）；3T-TL 价差 260.6346，贝叶斯预测 0.019 点、信号 1（up_prob 0.5139），ridge_original 0.4347、ridge_temporal -0.0695
- 验证：零和勾稽通过；python -m unittest tests.test_curve_signal_daily -v（7/7 通过）；data_version.json 含 25 个文件；AGENTS.md 保留
- 遗留问题与风险：信号为刻度非实盘指令；本机原项目目录受会话沙箱写限制未直接回写（本管线在 Temp 工作仓库执行并推送 GitHub）
- 下一步：后续「更新FICC」继续运行本管线脚本

### 2026-12-24 09:35（UTC+8） | WorkBuddy / FICC 每日数据更新与3T-TL信号推进
- 基线与分支：7f8a629 / main
- 本次目标与状态：已完成（12-23 收盘数据 + OMO 核验 + 3T-TL 信号推进至 12-23）
- 改动与产物：12 个数据 JSON（含 curve_signal_daily / data_version）与 omo_policy_7d.json、WORKLOG.md
- 结论与核心指标：机构/回购 12-23 零和勾稽通过（加总均约 -0.01 亿）；数据末日 2026-12-23；3T-TL 主模型 bayes 预测 +0.019 点、信号 +1（up_prob 51.4%），ridge_original +0.435（+1）、ridge_temporal -0.070（-1）；healthy=true
- 验证：python -m unittest tests.test_curve_signal_daily -v（7/7 通过）；OMO 第249号公告原文核验（12-23 隔夜1170亿，利率1.25%不变，7天锚维持1.40%，verified_through=2026-12-23）；data_version.json 含 25 个文件；AGENTS.md 保留
- 遗留问题与风险：本机原项目目录与 Documents 在会话沙箱内禁止改写已存在文件，本次在 Temp 隔离仓库执行并以环境变量重定向 bond_data.xlsx 完成；本地旧目录未同步（不影响线上）；repo_data_test.xlsx 未在 Documents 刷新（不影响 JSON）
- 下一步：若仍遇沙箱写限制，沿用 Temp 隔离仓库 + FICC_USER_PREPROCESS_CWD / FICC_BOND_DATA_EXCEL 环境变量方式更新


### 2026-12-23（UTC+8） | ChatGPT 小助理 / 初始化协作约定
- 基线与分支：92fa57c5e704 / main
- 本次目标：建立 Codex、ChatGPT 与 Workbuddy 的共享交接规范。
- 改动与产物：AGENTS.md 和 WORKLOG.md；本次不修改策略代码或回测结果。
- 验证：确认 main 当前基线与两个文件均不存在；仅添加文档。
- 遗留问题与风险：自动发布流程须保留 main 协作记录；发布更新不得覆盖或删除这两份文件。
- 下一步：各 AI 开始任务前读取 main 的 AGENTS.md 和 WORKLOG.md，完成后按规则写入交接记录。
