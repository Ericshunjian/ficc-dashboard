# FICC 看板 · 换电脑迁移指南

每日更新 = **本地读原始数据 → 生成 JSON → push 到 GitHub → GitHub Pages 展示**。
历史 JSON、全部页面、所有脚本都在仓库里，**换机不需要重建历史**，只需把「数据入口 + 运行环境 + 推送权限」在新机搭好。

2026-12-21 起，所有本机绝对路径已抽到 **`ficc_config.json`**（由 `ficc_paths.py` 统一读取），
换机**只需改这一个配置文件**，不用再动任何 `.py` 代码。

---

## 一、迁移清单（需要带过去的东西）

| 类别 | 内容 | 换机后是否必须 |
|---|---|---|
| 仓库 | `git clone git@github.com:Ericshunjian/ficc-dashboard.git` | ✅ 含全部历史 JSON/页面/脚本 |
| 路径配置 | 改仓库根的 `ficc_config.json`（见下） | ✅ 唯一要改的文件 |
| 原始数据·机构 | `现券交易\` 目录（含 `{year}年交易\` 日报、年初模板 `bond_data.xlsx`、`bond_data_备份截至2025年.xlsx`） | ✅ 预处理「读年初模板+全量重放当年日报」 |
| 原始数据·回购 | `质押式回购\` 目录（根目录旧 .xls + `2025年\` + `{year}年\`） | ✅ 每次扫三目录重建，**缺历史会丢 2021~2025** |
| 原始数据·Wind | 两个 `FICC原始数据*.xlsx`（全量滚动，每天重导即自含历史） | ✅ 现券收益率 + 收益率曲线 |
| TL 日线 OHLC（可选） | `TL.CFE.xlsx`（Wind 导出的 TL 主连 OHLC），默认放桌面或填 `tl_ohlc_file` | 仅重建 TL 技术因子时需要；`tl_tech_factors.json` 已内嵌 OHLC 快照，不重导也能复现 |
| 预处理脚本 | 已收进仓库 `scripts/preprocess_bond_data.py` | ✅ 随仓库走，不用单独拷 |
| 运行环境 | Python 3.13 + pandas/numpy/openpyxl/xlrd/requests | ✅ |
| 推送权限 | SSH key（`~/.ssh/id_ed25519`）+ git user.name/email | ✅ |
| 定时任务 | Windows 任务计划 9:15 跑 `daily_update.py` | ✅ 机器本地，需重建 |
| TS 蜘蛛网（可选） | 整个 `机构蜘蛛网策略\` 目录 | 仅做蜘蛛网策略时需要 |

---

## 二、新机迁移步骤

```bash
# 1. 克隆仓库（含全部历史数据与脚本）
git clone git@github.com:Ericshunjian/ficc-dashboard.git
cd ficc-dashboard

# 2. 安装 Python 依赖
pip install pandas numpy openpyxl xlrd requests
```

3. **拷原始数据**到新机任意位置（不必和旧机路径一致）。建议保持目录结构：
   ```
   <某目录>\工作\现券交易\{year}年交易\   （放机构日报 + 年初模板 bond_data.xlsx）
   <某目录>\工作\现券交易\bond_data.xlsx
   <某目录>\工作\现券交易\bond_data_备份截至2025年.xlsx
   <某目录>\工作\质押式回购\            （旧 .xls）
   <某目录>\工作\质押式回购\{year}年\
   <Wind目录>\FICC原始数据（现券）.xlsx
   <Wind目录>\FICC原始数据（衍生品、收益率曲线）.xlsx
   <桌面或任意目录>\TL.CFE.xlsx      （可选，重建 TL 技术因子时用）
   ```

4. **改 `ficc_config.json`**，指向新机的实际位置：
   ```json
   {
     "docs_work_dir": "D:\\data\\工作",
     "wind_curve_dir": "D:\\data\\收益率曲线",
     "python_exe": "C:\\Users\\你的用户名\\AppData\\Local\\Programs\\Python\\Python313\\python.exe",
     "tl_ohlc_file": null,
     "year": null
   }
   ```
   - `docs_work_dir` 下应有「现券交易」「质押式回购」两个子目录。
   - `year` 填 `null` 自动取当前年份（决定 `{year}年交易`、`{year}年` 子目录名）。
   - `tl_ohlc_file` 填 `null` 时默认找当前用户桌面 `TL.CFE.xlsx`；也可填完整路径。

5. **自检路径**（不跑更新，只核对每个文件是否存在）：
   ```bash
   python ficc_paths.py
   ```
   全部显示 `[OK]` 即配置正确；显示 `[缺失]` 的逐项检查路径。

6. **配推送权限**：
   ```bash
   git config user.name "Ericshunjian"
   git config user.email "lihaorancu@163.com"
   ```
   把旧机 `~/.ssh/id_ed25519`（及 `.pub`）拷到新机 `~/.ssh\`，或新生成 key 并把公钥加为仓库 **Deploy key（勾写权限）**。

7. **建定时任务**：Windows「任务计划程序」→ 创建基本任务 → 每天 09:15 →
   操作「启动程序」填 `python.exe`，参数填 `daily_update.py`，「起始于」填仓库根目录。

---

## 三、配置优先级与环境变量

路径解析优先级：**环境变量 > ficc_config.json > ficc_paths.py 内默认值**（默认 = 办公室本机路径）。

| 环境变量 | 作用 |
|---|---|
| `FICC_DOCS_WORK_DIR` | 覆盖 docs_work_dir |
| `FICC_WIND_CURVE_DIR` | 覆盖 wind_curve_dir |
| `FICC_PYTHON_EXE` | 覆盖 python_exe |
| `FICC_TL_OHLC_FILE` | 覆盖 tl_ohlc_file（TL.CFE.xlsx 路径） |
| `FICC_YEAR` | 覆盖年份 |
| `FICC_BOND_DATA_EXCEL` 等 | 单独覆盖某条派生路径（测试/临时重定向用） |
| `FICC_SKIP_PUSH=1` | 只生成数据、**不 push**（测试/新机首跑验证用） |

> 注意：设环境变量时路径用**正常 Windows 格式**（`C:\...` 或 `C:/...`），
> 不要写成 `C://...`——双斜杠会被 pandas 误判为 URL 而报 `Missing optional dependency 'fsspec'`。

---

## 四、常见问题

- **报 `Missing optional dependency 'fsspec'`**：路径被写成了 `C://...` 双斜杠。改成正常格式即可，无需装 fsspec。
- **回购历史缺 2021~2025**：`质押式回购\` 根目录的旧 `.xls` 没拷全。该目录每次全量扫描重建，历史文件必须带齐。
- **预处理找不到年初模板**：`{year}年交易\bond_data.xlsx`（年初模板，通常停在 1 月）没拷。它是预处理「全量重放」的基线。
- **跨年（如 2027 年 1 月）**：`year` 自动取当前年，会在 `现券交易\2027年交易\`、`质押式回购\2027年\` 找数据。年初请建好新目录并放入当年日报 + 新的年初模板。
- **腾讯行情接口被 WAF 拦（501）**：沪深300 波动率的数据源问题，与迁移无关。`update_hs300_volatility.py` 可临时改新浪源兜底。
- **家里/第二台电脑只改页面**：不要在那台挂自动更新，也不要 push 数据 JSON，避免与主力机冲突（push 前脚本会 ff-only 对齐，分叉则跳过推送）。

---

## 五、本次配置化改动的文件

- 新增：`ficc_paths.py`（路径统一入口）、`ficc_config.json`（唯一要改的配置）、`scripts/preprocess_bond_data.py`（预处理脚本入库）、`MIGRATION.md`
- 改为读配置：`daily_update.py`、`prepare_bond_data.py`、`prepare_merged_data.py`、`prepare_bond_yield.py`、`prepare_yield_curve.py`、`repo_data_update.py`
- `daily_update.py` 新增 `FICC_SKIP_PUSH=1` 开关（只生成不推送）

本机行为完全不变（默认配置 = 原本机路径），已通过隔离式端到端验证。
