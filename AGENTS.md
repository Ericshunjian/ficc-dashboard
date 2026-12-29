# AI 协作规范（Codex / ChatGPT / Workbuddy）

本仓库以 GitHub 为共同工作空间。各 AI 可独立工作，通过版本化的代码、结果和研究交接记录同步信息，而非依赖任何单一 AI 的聊天历史。

## 开工前
- 确认仓库、远端、默认分支和当前工作区状态；先 fetch，检查最新提交、现有规范、README、WORKLOG.md 与相关研究报告。工作区干净且无分歧时再 fast-forward 更新；有未提交修改或分歧时保留原状，不覆盖、重置或强行合并。
- 从交接记录确认当前有效策略、数据日期、已完成工作、未解决问题与下一步。把仓库中已存在的工作作为起点，不重复建设；过期结论不能当作事实。
- 独立任务使用独立分支，先明确影响范围。既有 AGENTS.md、局部规则和用户当前指令继续有效；冲突或重大策略口径改变先向 Eric 确认。

## 工作与研究
- 保留可复现性：记录数据来源、日期、频率、单位、收益口径、样本内/外边界、参数、交易执行规则、费用与假设；区分研究期、回测期和真实观察期。避免未来数据、泄露与过拟合。
- 对比旧版本及合理基准，报告收益、风险、稳健性及失败案例，不仅报告最优参数。未验证的结果标注为研究假设，不得当成生产信号。
- 修改只限于任务范围；不擅自更改默认策略、自动发布计划、历史记录或用户实际仓位。处理交易信号与模拟结果时明确其非实盘成交属性。
- 先核查数据与运行测试，再检查生成网页、入口和关键数值；具体说明已验证与未验证之处。
- 不将密钥、账户、个人资金与持仓、未公开的公司/客户资料、受限原始数据或访问凭证提交至公开仓库；对输入数据的访问及发布权限保持最小化。

## 收工与交接
- 更新根目录 WORKLOG.md（新记录放在顶部，已有记录保留），注明日期、AI/任务名、分支与基线提交、改动文件/报告、研究结论及核心指标、验证命令和结果、未解决问题、下一步。
- 大型研究报告与可复现结果放在仓库已有的对应目录；WORKLOG.md 只保存摘要和相对路径。已弃用方案说明原因，不删历史。
- 查看 git status 与 diff，避免带入无关文件；使用准确提交信息。推送前再次 fetch，如果远端有新工作先检查冲突。禁止 force push、覆盖对方未提交工作、删分支或重写他人的历史。按用户授权和仓库既有流程推送/合并，必要时走 PR；只有经验证的版本进入生产分支。
- 没有写入权限、出现冲突或无法测试时，明确说明，保留草稿和待交接事项，不声称已经同步。下一个 AI 从最新远端和 WORKLOG.md 接续。
- 如本仓库存放的是自动生成的 GitHub Pages，发布前须保留远端最新版 AGENTS.md 与 WORKLOG.md，并确认发布不会覆盖或删除它们。源代码和未公开研究仍留在相应授权仓库或本地目录，仅发布允许公开的摘要。

## WORKLOG.md 单次交接模板
```markdown
### YYYY-MM-DD HH:mm（时区） | AI / 任务名
- 基线与分支：<commit> / <branch>
- 本次目标与状态：已完成 / 研究中 / 阻塞
- 改动与产物：<相对路径>
- 结论与核心指标：<对比基准、样本期、假设>
- 验证：<命令、结果、数据截至日；未验证事项>
- 遗留问题与风险：<具体问题>
- 下一步：<可接续的动作>
```

## FICC 项目专用约束
- 重点维护机构行为、收益率曲线和个券分析、因子库/因子体检、量化策略与每日信号。遵循已发布的策略版本及既有测试口径。
- 机构行为因子保留实际可得时间（包括 T+1 发布）、滞后和执行；价差策略区分点数、合约乘数、名义及 DV01，妥善处理换月。对 3T−TL 等策略分别记录信号、目标仓位、模拟成交、交易成本，并避免将后验方向概率解释为已校准胜率。
- 参数研究应保留样本外、滚动验证及多重检验等现有规则，不能因一次回测更优直接替换日常生产模型；新版本明确基准和采用理由。
- 本仓库的 main 是共用交接记录的权威位置；任何自动发布都应保留这两个文件。

## FICC 每日数据更新一键管线（本机沙箱环境必读）
- 本机（办公室电脑）当前会话沙箱规则：**子进程不能改写、删除、rename `C:\Users\lihaoran\WorkBuddy\2026-06-22-11-07-40` 与 `Documents\工作` 下的已存在文件**（报 Permission denied / Invalid argument / unlink failed；只允许新建文件），**但 `C:\Users\lihaoran\AppData\Local\Temp` 下完全自由读写删改**。
- 因此在本机收到用户「更新FICC」指令时，**不要**直接在原项目目录跑 `git reset --hard` 或 `daily_update.py`（会卡在 unlink / 权限拒绝）。**直接运行一键管线脚本**（一条命令完成全部 SOP 并推送到线上）：
  ```
  C:\Users\lihaoran\AppData\Local\Programs\Python\Python313\python.exe C:\Users\lihaoran\AppData\Local\Temp\ficc_pipeline\update_ficc.py
  ```
- 若 Temp 下脚本不存在，先从本地原目录 `scripts/update_ficc_pipeline.py`（或 GitHub 仓库 `scripts/update_ficc_pipeline.py`）复制到 `C:\Users\lihaoran\AppData\Local\Temp\ficc_pipeline\update_ficc.py` 再运行；脚本内部全部使用绝对路径（持久工作仓库在 `Temp\ficc_pipeline\repo`），从哪运行效果相同。
- **前置 Wind MCP 自动刷源（2026-12-28 起默认开启）**：管线先运行 `wind_excel_updater.py` 直连 Wind Alice HTTP MCP，把纯数值版源文件写到 `C://Users//lihaoran//AppData//Local//Temp//ficc_pipeline//wind_excel//`（`FICC原始数据（现券）.xlsx`、`FICC原始数据（衍生品、收益率曲线）.xlsx`、`TL.CFE.xlsx`、持续累积的 `TL_1min.csv`），并通过 `FICC_FICC_EXCEL` / `FICC_CURVE_EXCEL` / `FICC_TL_OHLC_FILE` 环境变量交给 `daily_update.py` 读取。**不再依赖手动刷新 D 盘 Wind 插件公式，也不直接覆盖 D 盘原件**。
  - D 盘与桌面回写：用户双击桌面 `同步FICC到D盘和桌面.bat` 可把上述纯数值文件同步到 `D://工作1//研究课题//收益率曲线//` 和桌面（首次自动把原公式版备份到 `D://工作1//研究课题//收益率曲线//备份_Wind插件原件//`，备份永不覆盖）；`打开FICC纯数值数据文件夹.bat` 直接打开工作目录。
  - Wind 密钥存放于 `C://Users//lihaoran//.windalice_key`（严禁提交进 git）；脚本与 EDB 固定代码配置备份在仓库 `scripts/wind_mcp/`。
  - 各序列按 Wind 实际已发布最新交易日对齐（如期货/SHIBOR 有当日值、中债估值 T 日傍晚才出则仍末于前一交易日），不用 0 或前值凑数；汇报时说明各序列末日。
  - **用户说「添加债券代码 XXXX」**：直接运行 `python ...\update_ficc.py --add-bond XXXX`（可多次 `--add-bond`；可加 `:分类` 如 `250011.IB:7-10年国债`，不指定则老券保持原分类、新券按国债/国开与剩余期限自动推断分组），脚本会回填该券当年全部中债估值历史并随管线更新上线。单独刷源不加仓可用 `wind_excel_updater.py --add-bond XXXX`。
  - 排障可选 `--skip-wind`（跳过 Wind 预刷新，仅离线调试用，正常每日更新禁用）。
- 管线内置：自愈建仓/ff-only 对齐远程（含并发检测）→ 增量预处理与数据更新（自动处理 merged 基线）→ 机构/回购零和勾稽硬闸门 → 央行官网公告自动抓取与 OMO 核验维护（隔夜下调自动同步7天锚、上调中止转人工）→ 3T-TL 信号推进与 `unittest` 测试 → `data_version.json`（25项）一致性 → 超长债情绪温度计日更（`prepare_ultralong_thermometer.py`，非阻断降级）→ 语义幂等（仅时间戳变化不空推、无实质变化不空 commit）→ 按本规范更新 WORKLOG → push → GitHub Pages 线上生效轮询。
- 脚本运行完会输出 `===RESULT_JSON_BEGIN=== ... ===RESULT_JSON_END===`，直接向用户汇报其中的数据末日、勾稽、OMO、贝叶斯/Ridge 信号、`pushed` 与 `online_verified` 即可。若报隔夜上调或勾稽失败/信号 healthy=false（如曲线源未导出），按提示转告用户处理，不要强行绕过。
