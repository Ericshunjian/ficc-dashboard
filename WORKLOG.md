# AI 研究与开发交接记录

按照 AGENTS.md 维护：每次完成有实质进展的任务后新增一条，最新在前，保留历史。这里不记录个人账户、实际持仓或受限数据。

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
