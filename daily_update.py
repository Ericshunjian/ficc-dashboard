"""
每日定时更新债券交易数据 + FICC 现券收益率数据 + 收益率曲线数据 + 因子数据
- bond_data.xlsx → bond_trading_data.json（机构行为）
- FICC原始数据（现券）.xlsx → bond_yield_data.json（个券收益率）
- FICC原始数据（衍生品、收益率曲线）.xlsx → yield_curve_data.json（收益率曲线走势）
- 增量更新合并数据 → bond_trading_data_merged.json
- 因子计算 → factor_data.json

执行顺序：
  [0] 先运行用户的 现券数据处理_2026.py，从原始日报生成 bond_data.xlsx
  [1] 机构行为数据
  [2] FICC 现券收益率
  [3] 收益率曲线
  [4] 增量更新合并数据
  [5] 因子计算
"""
import pandas as pd
import json
import os
import sys
import re
import subprocess
import logging
import glob
import warnings as _warnings
import time
from datetime import datetime, date
from pathlib import Path

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
import jsonio  # JSON 幂等写入（无实质变化则跳过重写）
import ficc_paths as _fp  # 路径配置统一入口（换机改 ficc_config.json）

# ── PATH 兜底：某些 shell 环境（WorkBuddy shim 异常时）PATH 会丢失 Git Bash 的
#    /mingw64/bin，导致 subprocess 调 git 报 "command not found" / 静默失败。
#    2026-09-11 实测：check_update_status.py 因此误报“.git 损坏”，push 步骤也失败。
#    这里把 PortableGit 目录补进 PATH，保证 git 始终可用。
def _ensure_git_in_path():
    if os.environ.get('_FICC_GIT_PATH_FIXED'):
        return
    try:
        import shutil
        if shutil.which('git'):
            os.environ['_FICC_GIT_PATH_FIXED'] = '1'
            return
    except Exception:
        pass
    cands = [
        r'C:\Users\lihaoran\.workbuddy\binaries\PortableGit\versions\1.2.0\mingw64\bin',
        r'C:\Users\lihaoran\.workbuddy\binaries\PortableGit\versions\1.2.0\cmd',
        r'C:\Program Files\Git\mingw64\bin',
        r'C:\Program Files\Git\cmd',
    ]
    for c in cands:
        if os.path.isfile(os.path.join(c, 'git.exe')):
            os.environ['PATH'] = c + os.pathsep + os.environ.get('PATH', '')
            os.environ['_FICC_GIT_PATH_FIXED'] = '1'
            return

_ensure_git_in_path()

BOND_DATA_EXCEL = _fp.BOND_DATA_EXCEL
OLD_BOND_DATA_EXCEL = _fp.OLD_BOND_DATA_EXCEL
BOND_DATA_OUTPUT = os.path.join(SCRIPT_DIR, "bond_trading_data.json")
FICC_EXCEL = _fp.FICC_EXCEL
FICC_OUTPUT = os.path.join(SCRIPT_DIR, "bond_yield_data.json")
CURVE_EXCEL = _fp.CURVE_EXCEL
CURVE_OUTPUT = os.path.join(SCRIPT_DIR, "yield_curve_data.json")
FACTOR_OUTPUT = os.path.join(SCRIPT_DIR, "factor_data.json")
FACTOR_MERGED_DATA = os.path.join(SCRIPT_DIR, "bond_trading_data_merged.json")
LOG_PATH = os.path.join(SCRIPT_DIR, "daily_update.log")

# 线上数据文件清单：data_version.json 供前端做「版本比对 → 未变更则零下载」
DATA_FILES_FOR_VERSION = [
    "bond_trading_data.json",
    "bond_yield_data.json",
    "yield_curve_data.json",
    "factor_data.json",
    "curve_deviation.json",
    "hs300_volatility_data.json",
    "repo_trading_data.json",
    "stock_bond_data.json",
    "factor_library.json",
    "factor_checkup.json",
    "strategy_model.json",
    "strategy_model_v2.json",
    "direction_screen.json",
    "direction_screen_inputs.json",
    "curve_timing_walkforward.json",
    "curve_timing_percentile.json",
    "curve_timing_capacity.json",
    "curve_timing_nonlinear.json",
    "curve_timing_nonlinear_models.json",
    "curve_timing_capacity_factor_sets.json",
    "curve_timing_factor_set.json",
    "omo_policy_7d.json",
    "ridge_daily_models.json",
    "ridge_daily_signals.json",
    # 体检的 36 个分片（checkup_b/）不入版本清单：页面按块按需 fetch 并带时间戳，
    # 只需保证被 commit/push 即可（见 git_push 里的 json_files）
]
VERSION_OUTPUT = os.path.join(SCRIPT_DIR, "data_version.json")

# 用户预处理脚本：从原始日报生成 bond_data.xlsx
USER_PREPROCESS_SCRIPT = _fp.USER_PREPROCESS_SCRIPT
USER_PREPROCESS_CWD = _fp.USER_PREPROCESS_CWD
PYTHON_EXE = _fp.PYTHON_EXE

# ── 源文件写入稳定性等待（2026-08-31 新增）──
# 自动化 9:15 触发，而用户下载日报 / 从 Wind 导出 FICC 两个 Excel 的时间在 9:00~9:25 之间
# 波动。若脚本跑在源文件落盘完成之前，当天数据就进不去。实测 08-31 一天内踩两次：
#   ① 日报 09:20 落盘、预处理 09:19:42 已跑完 → 机构行为少一天（只到 08-27）
#   ② 曲线 Excel 09:25:41 落盘、脚本 09:24:59 判"不是今天下载的"跳过 → 曲线停在 08-27
# 策略：跑更新前，对"刚被写过"的源文件轮询等待 mtime+size 稳定后再继续。
STABLE_FRESH_WINDOW = 300   # 源文件在最近 N 秒内被修改过 → 认为可能还在写，需要等待
STABLE_QUIET = 30           # mtime+size 连续 N 秒不变 → 认为写完了
STABLE_TIMEOUT = 240        # 单个文件最长等待秒数，超时则按当前状态继续
STABLE_POLL = 5             # 轮询间隔秒数

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger(__name__)

# ── 机构行为数据相关 ──
INSTITUTIONS = [
    "大型银行", "中小型银行", "证券公司", "保险公司",
    "基金公司及产品", "货币市场基金", "理财子公司及理财类产品", "其他",
]
INSTITUTIONS_SUMMARY = [
    "大型银行", "中小型银行", "证券公司", "保险公司",
    "基金公司及产品", "理财子公司及理财类产品", "货币市场基金", "其他",
]
# bond_data.xlsx sheet 11 列顺序由 scripts/preprocess_bond_data.py 的 INVESTOR 决定
# （理财在货基之前）。此前 build_detail 误用 INSTITUTIONS（货基在理财前）读列，
# 导致 2026 年起 detail 中货币市场基金与理财子公司及理财类产品被对调。
BOND_DATA_DETAIL_INSTITUTIONS = [
    "大型银行", "中小型银行", "证券公司", "保险公司",
    "基金公司及产品", "理财子公司及理财类产品", "货币市场基金", "其他",
]
MATURITIES = ["≤1年", "1-3年", "3-5年", "5-7年", "7-10年",
              "10-15年", "15-20年", "20-30年", ">30年"]
BOND_TYPES_DETAIL = ["国债", "政金债", "地方债", "同业存单", "信用债"]
BOND_TYPES_SUMMARY = ["国债", "政金债", "地方债", "同业存单", "信用债", "利率债"]

# ── 旧文件（备份截至2025年）机构映射 ──
# 旧文件明细sheet(11)有13个机构，汇总sheet(0-5)有12个机构（无境外机构）
# 映射到新口径8个机构，其他产品类/境外机构忽略
OLD_INSTITUTIONS_DETAIL = [
    "大型商业银行/政策性银行",  # → 大型银行
    "股份制商业银行",            # → 中小型银行
    "城市商业银行",              # → 中小型银行
    "外资银行",                  # → 中小型银行
    "农村金融机构",              # → 中小型银行
    "证券公司",                  # → 证券公司
    "保险公司",                  # → 保险公司
    "基金公司及产品",            # → 基金公司及产品
    "理财子公司及理财类产品",    # → 理财子公司及理财类产品
    "其他产品类",                # → 其他
    "境外机构",                  # → 其他
    "货币市场基金",              # → 货币市场基金
    "其他",                      # → 其他
]
# ★ 2026-09-03 修正为官方口径（原把股份行归中小型银行、并丢弃其他产品类/境外机构）
# 依据：现券&回购新格式日报尾部注释——
#   （1）大型银行 = 大型商业银行 + 政策性银行 + 股份制银行
#   （2）中小型银行 = 城商行、农商行和合作银行、农信社、村镇银行、外资银行、民营银行
#   （5）其他 = 财务公司、**其他**、信托投资公司、资管公司、金融租赁、期货、
#        券商资管、信托产品、企业年金、期货资管产品、**其他投资产品**、社保、养老基金等
# 另：不丢弃任何类别——13 类净买入加总≈0（双边记账），丢弃会破坏零和性
#     （其他产品类+境外机构 合计日均 +147.9 亿，占全市场绝对量 10.2%）
OLD_TO_NEW_MAP = {
    "大型商业银行/政策性银行": "大型银行",
    "股份制商业银行": "大型银行",
    "城市商业银行": "中小型银行",
    "外资银行": "中小型银行",
    "农村金融机构": "中小型银行",
    "证券公司": "证券公司",
    "保险公司": "保险公司",
    "基金公司及产品": "基金公司及产品",
    "理财子公司及理财类产品": "理财子公司及理财类产品",
    "货币市场基金": "货币市场基金",
    "其他": "其他",
    "其他产品类": "其他",
    "境外机构": "其他",
}
# 旧文件汇总sheet(0-5)机构列顺序（12个，无境外机构）
OLD_INSTITUTIONS_SUMMARY = [
    "大型商业银行/政策性银行",  # col 1 → 大型银行
    "股份制商业银行",            # col 2 → 大型银行（★官方口径，2026-09-03 修正）
    "城市商业银行",              # col 3 → 中小型银行
    "外资银行",                  # col 4 → 中小型银行
    "农村金融机构",              # col 5 → 中小型银行
    "证券公司",                  # col 6 → 证券公司
    "保险公司",                  # col 7 → 保险公司
    "基金公司及产品",            # col 8 → 基金公司及产品
    "理财子公司及理财类产品",    # col 9 → 理财子公司及理财类产品
    "其他产品类",                # col 10 → 其他（★原丢弃，2026-09-03 修正）
    "货币市场基金",              # col 11 → 货币市场基金
    "其他",                      # col 12 → 其他
]


def is_file_today(file_path):
    if not os.path.exists(file_path):
        return False
    mtime = os.path.getmtime(file_path)
    mdate = datetime.fromtimestamp(mtime).date()
    today = date.today()
    log.info(f"  {os.path.basename(file_path)} 修改时间: {mdate}, 今天: {today}")
    return mdate == today


def format_date(val):
    s = str(int(val))
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}"


# ── 机构行为数据处理 ──
def build_detail():
    df = pd.read_excel(BOND_DATA_EXCEL, sheet_name=11)
    date_counts = df.iloc[:, 0].value_counts().sort_index()
    records = []
    for day_offset, date_val in enumerate(date_counts.index):
        start_idx = day_offset * 5
        for bond_offset in range(5):
            row_idx = start_idx + bond_offset
            if row_idx >= len(df):
                break
            row = df.iloc[row_idx]
            date_str = format_date(date_val)
            bond_type = BOND_TYPES_DETAIL[bond_offset]
            for inst_idx, inst_name in enumerate(BOND_DATA_DETAIL_INSTITUTIONS):
                col_start = inst_idx * 10 + 1
                for mat_idx, mat_name in enumerate(MATURITIES):
                    val = row.iloc[col_start + mat_idx]
                    if pd.notna(val) and float(val) != 0:
                        records.append({
                            "date": date_str, "bond_type": bond_type,
                            "institution": inst_name, "maturity": mat_name,
                            "value": round(float(val), 4),
                        })
                total_val = row.iloc[col_start + 9]
                if pd.notna(total_val):
                    records.append({
                        "date": date_str, "bond_type": bond_type,
                        "institution": inst_name, "maturity": "合计",
                        "value": round(float(total_val), 4),
                    })
    return pd.DataFrame(records)



FLOW_BOND_TYPES = ["国债", "政金债", "地方债", "同业存单", "信用债"]
FLOW_MATURITIES = ["≤1年", "1-3年", "3-5年", "5-7年", "7-10年",
                   "10-15年", "15-20年", "20-30年", ">30年", "合计"]
FLOW_OLD_INST_MAP = {
    "大型商业银行/政策性银行": "大型银行", "股份制商业银行": "大型银行",
    "城市商业银行": "中小型银行", "外资银行": "中小型银行", "农村金融机构": "中小型银行",
    "证券公司": "证券公司", "保险公司": "保险公司", "基金公司及产品": "基金公司及产品",
    "理财子公司及理财类产品": "理财子公司及理财类产品", "货币市场基金": "货币市场基金",
    "其他": "其他", "其他产品类": "其他", "境外机构": "其他",
}


def _flow_inst_norm(value):
    if not isinstance(value, str):
        return None
    s = value.strip().split("\n")[0]
    s = re.split(r"[（(]", s)[0].strip()
    if s in FLOW_OLD_INST_MAP:
        return FLOW_OLD_INST_MAP[s]
    return s if s in INSTITUTIONS else None


def _flow_ten_norm(value):
    if not isinstance(value, str):
        return None
    t = value.strip().replace(" ", "")
    if t.startswith("合计"):
        return "合计"
    if t.startswith(("1年及1年以下", "≦1Y", "≤1Y", "<=1Y")):
        return "≤1年"
    if t.startswith(("30年以上", ">30Y")):
        return ">30年"
    for s in FLOW_MATURITIES[1:9]:
        if t.startswith(s):
            return s
    m = re.match(r"^(\d+(?:-\d+)?)Y", t, re.I)
    if m and m.group(1) + "年" in FLOW_MATURITIES:
        return m.group(1) + "年"
    return None


def _flow_sheet_name(sheet_names, keyword):
    for s in sheet_names:
        if "机构" in s and keyword in s and "统计" in s:
            return s
    for s in sheet_names:
        if "机构" in s and keyword in s:
            return s
    raise ValueError(f"找不到机构{keyword}工作表: {sheet_names}")


def parse_flow_report(path, bond_types_order=None):
    """解析一份机构日报的买入、卖出两张表。

    返回 (buy_list, sell_list)：长度均为 len(FLOW_BOND_TYPES)*len(INSTITUTIONS)*len(FLOW_MATURITIES)，
    索引 = (bi * 8 + ii) * 10 + mi（ii 为 INSTITUTIONS 下标）。
    买入为正成交额；卖出存为负值（源表为正数成交额，此处取负）。单位：亿元。
    """
    xl = pd.ExcelFile(path)
    try:
        b_name = _flow_sheet_name(xl.sheet_names, "机构买入")
        s_name = _flow_sheet_name(xl.sheet_names, "机构卖出")
        raws = [pd.read_excel(xl, sheet_name=n, header=None) for n in (b_name, s_name)]
    finally:
        xl.close()

    if bond_types_order is None:
        bond_types_order = FLOW_BOND_TYPES
    n_b = len(bond_types_order)
    n_i = len(INSTITUTIONS)
    n_m = len(FLOW_MATURITIES)
    inst_pos = {k: i for i, k in enumerate(INSTITUTIONS)}
    mat_pos = {k: i for i, k in enumerate(FLOW_MATURITIES)}
    results = []
    for raw in raws:
        if raw.shape[1] < 14:
            raise ValueError(f"{os.path.basename(path)} 表列数不足: {raw.shape}")
        header = None
        for i in range(min(20, len(raw))):
            if str(raw.iat[i, 1]).strip() == "期限":
                header = i
                break
        if header is None:
            raise ValueError(f"{os.path.basename(path)} 找不到『期限』表头行")
        with _warnings.catch_warnings():
            _warnings.simplefilter("ignore", FutureWarning)
            amounts = raw.iloc[header + 1:, 2:14].replace(
                {"-": 0, "--": 0, "—": 0, "": 0}).apply(pd.to_numeric, errors="coerce").fillna(0.0).values
        arr = [0.0] * (n_b * n_i * n_m)
        cur_inst = None
        n_rows = 0
        for k in range(len(amounts)):
            row_i = header + 1 + k
            ni = _flow_inst_norm(raw.iat[row_i, 0])
            if ni is not None:
                cur_inst = ni
            mt = _flow_ten_norm(raw.iat[row_i, 1])
            if cur_inst is None or mt is None:
                continue
            n_rows += 1
            v = amounts[k]
            bv = (v[0] + v[1], v[2] + v[3], v[7], v[8], v[10] + v[4] + v[5])
            ii = inst_pos[cur_inst]
            mi = mat_pos[mt]
            base = ii * n_m + mi
            for bi, bname in enumerate(bond_types_order):
                bval = {"国债": bv[0], "政金债": bv[1], "地方债": bv[2], "同业存单": bv[3], "信用债": bv[4]}[bname]
                arr[bi * n_i * n_m + base] += float(bval)
        if n_rows < 70:
            raise ValueError(f"{os.path.basename(path)} 有效行数异常: {n_rows}")
        results.append(arr)

    buy_arr, raw_sell_arr = results
    buy_arr = [round(v, 2) for v in buy_arr]
    # 源表卖出为正数成交额，统一存为负数（保留两位小数）
    sell_arr = [round(-v, 2) for v in raw_sell_arr]
    return buy_arr, sell_arr


def _extract_report_date(filename):
    m = re.match(r"^现券市场交易情况总结日报_(\d{8})\.(?:xlsx|xls)$", filename, re.I)
    if m:
        return m.group(1)
    m = re.match(r"^现券成交分机构统计(\d{8})\s*-\s*(\d{8})\.xlsx$", filename, re.I)
    if m:
        return m.group(1)
    return None


def find_flow_report_files():
    """建立 YYYYMMDD -> 原始日报路径 的索引（不读文件内容，只扫目录名）。

    搜索位置：环境变量覆盖目录、bond_work/预处理目录、Documents\\工作\\现券交易 根目录与各年度子目录。
    同日同时存在新旧文件时优先「现券成交分机构统计」。
    """
    roots = []
    if os.environ.get("FICC_FLOW_SOURCE_DIR"):
        roots.append(os.environ["FICC_FLOW_SOURCE_DIR"])
    for r in (os.environ.get("FICC_USER_PREPROCESS_CWD"), _fp.USER_PREPROCESS_CWD, _fp.BOND_TRADING_DIR):
        if r and r not in roots:
            roots.append(r)
    dirs = []
    for r in roots:
        if os.path.isdir(r):
            dirs.append(r)
            for sub in os.listdir(r):
                full = os.path.join(r, sub)
                if os.path.isdir(full) and re.match(r"^20\d{2}年交易$", sub) and full not in dirs:
                    dirs.append(full)

    found = {}
    for d in dirs:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for name in names:
            if name.startswith("~$"):
                continue
            ds = _extract_report_date(name)
            if not ds:
                continue
            prev = found.get(ds)
            # 优先新版「现券成交分机构统计」，其次旧版日报
            if prev is None or ("现券成交分机构统计" in name and "现券成交分机构统计" not in os.path.basename(prev)):
                found[ds] = os.path.join(d, name)
    return found


def build_cash_flows(existing_flows, dates_list, bond_types_list, institutions_list, maturities_list):
    """增量维护买入/卖出紧凑数组（卖出为负），避免每天重读 1300+ 份历史日报。

    存储为 dense_v1：长度 = D * B * I * M，索引 = ((di*B + bi)*I + ii)*M + mi。
    dates 为 flows 自带日期序列（只含成功解析原始买卖表的交易日）。
    """
    n_d = len(dates_list)
    n_b, n_i, n_m = len(bond_types_list), len(institutions_list), len(maturities_list)
    if (set(bond_types_list) != set(FLOW_BOND_TYPES) or institutions_list != INSTITUTIONS
            or maturities_list != FLOW_MATURITIES):
        raise RuntimeError(f"flows 维度顺序与解析器不一致: {bond_types_list}, {institutions_list}, {maturities_list}")

    stride_d = n_b * n_i * n_m
    cache = {}
    valid_old = (
        isinstance(existing_flows, dict)
        and existing_flows.get("institutions") == institutions_list
        and existing_flows.get("bond_types") == bond_types_list
        and existing_flows.get("maturities") == maturities_list
        and isinstance(existing_flows.get("dates"), list)
        and len(existing_flows.get("buy", [])) == len(existing_flows["dates"]) * stride_d
        and len(existing_flows.get("sell", [])) == len(existing_flows["dates"]) * stride_d
    )
    if valid_old:
        for di, ds in enumerate(existing_flows["dates"]):
            cache[ds] = (
                existing_flows["buy"][di * stride_d:(di + 1) * stride_d],
                existing_flows["sell"][di * stride_d:(di + 1) * stride_d],
            )

    want_dates = sorted(dates_list)
    missing_dates = [d for d in want_dates if d not in cache]
    if missing_dates:
        files = find_flow_report_files()
        absent = []
        for ds in missing_dates:
            fp = files.get(ds.replace("-", ""))
            if not fp or not os.path.exists(fp):
                absent.append(ds)
                continue
            b_arr, s_arr = parse_flow_report(fp, bond_types_list)
            cache[ds] = (b_arr, s_arr)
        log.info(f"  买入/卖出流量: 复用缓存 {len(want_dates) - len(missing_dates)} 天，"
                 f"本次新解析 {len(missing_dates) - len(absent)} 天")
        if absent:
            raise RuntimeError(f"以下交易日找不到原始买入/卖出日报（共 {len(absent)} 天）: {absent[:10]}")
    else:
        log.info(f"  买入/卖出流量: 全部 {n_d} 天命中缓存，0 份新解析")

    flow_dates = [d for d in want_dates if d in cache]
    out_b, out_s = [], []
    for ds in flow_dates:
        b_arr, s_arr = cache[ds]
        out_b.extend(b_arr)
        out_s.extend(s_arr)
    return {
        "format": "dense_v1",
        "sign_convention": "买入为正，卖出为负（源表卖出为正成交额，此处取负）；单位亿元",
        "dates": flow_dates,
        "bond_types": list(bond_types_list),
        "institutions": list(institutions_list),
        "maturities": list(maturities_list),
        "buy": out_b,
        "sell": out_s,
    }

def build_summary():
    records = []
    for sheet_idx, bond_type in enumerate(BOND_TYPES_SUMMARY):
        df = pd.read_excel(BOND_DATA_EXCEL, sheet_name=sheet_idx, header=None)
        for _, row in df.iloc[1:].iterrows():
            date_str = format_date(row.iloc[0])
            for inst_idx, inst_name in enumerate(INSTITUTIONS_SUMMARY):
                val = row.iloc[inst_idx + 1]
                if pd.notna(val):
                    records.append({
                        "date": date_str, "bond_type": bond_type,
                        "institution": inst_name, "maturity": "合计",
                        "value": round(float(val), 4),
                    })
    return pd.DataFrame(records)


def build_detail_old():
    """解析旧文件 sheet 11（13 机构 × 10 列，映射到新口径 8 机构）"""
    df = pd.read_excel(OLD_BOND_DATA_EXCEL, sheet_name=11)
    date_counts = df.iloc[:, 0].value_counts().sort_index()
    records = []
    for day_offset, date_val in enumerate(date_counts.index):
        start_idx = day_offset * 5
        for bond_offset in range(5):
            row_idx = start_idx + bond_offset
            if row_idx >= len(df):
                break
            row = df.iloc[row_idx]
            date_str = format_date(date_val)
            bond_type = BOND_TYPES_DETAIL[bond_offset]
            # 按新口径机构聚合（加总）
            new_inst_values = {inst: [0.0] * 10 for inst in INSTITUTIONS}
            for old_idx, old_inst in enumerate(OLD_INSTITUTIONS_DETAIL):
                new_inst = OLD_TO_NEW_MAP.get(old_inst)
                if new_inst is None:
                    continue
                col_start = old_idx * 10 + 1
                for mat_idx in range(10):  # 9 期限 + 合计
                    val = row.iloc[col_start + mat_idx]
                    if pd.notna(val):
                        new_inst_values[new_inst][mat_idx] += float(val)
            for inst_name in INSTITUTIONS:
                vals = new_inst_values[inst_name]
                for mat_idx, mat_name in enumerate(MATURITIES):
                    v = vals[mat_idx]
                    if v != 0:
                        records.append({
                            "date": date_str, "bond_type": bond_type,
                            "institution": inst_name, "maturity": mat_name,
                            "value": round(v, 4),
                        })
                total_v = vals[9]
                if total_v != 0:
                    records.append({
                        "date": date_str, "bond_type": bond_type,
                        "institution": inst_name, "maturity": "合计",
                        "value": round(total_v, 4),
                    })
    return pd.DataFrame(records)


def build_summary_old():
    """解析旧文件 sheets 0-5（12 机构，映射到新口径 8 机构）"""
    records = []
    for sheet_idx, bond_type in enumerate(BOND_TYPES_SUMMARY):
        df = pd.read_excel(OLD_BOND_DATA_EXCEL, sheet_name=sheet_idx, header=None)
        for _, row in df.iloc[1:].iterrows():
            date_str = format_date(row.iloc[0])
            # 按新口径机构聚合（加总）
            new_inst_values = {inst: 0.0 for inst in INSTITUTIONS_SUMMARY}
            for col_offset, old_inst in enumerate(OLD_INSTITUTIONS_SUMMARY):
                new_inst = OLD_TO_NEW_MAP.get(old_inst)
                if new_inst is None:
                    continue
                val = row.iloc[col_offset + 1]
                if pd.notna(val):
                    new_inst_values[new_inst] += float(val)
            for inst_name in INSTITUTIONS_SUMMARY:
                v = new_inst_values[inst_name]
                if v != 0:
                    records.append({
                        "date": date_str, "bond_type": bond_type,
                        "institution": inst_name, "maturity": "合计",
                        "value": round(v, 4),
                    })
    return pd.DataFrame(records)


def update_bond_trading_data():
    """更新机构行为数据（合并旧文件历史数据 + 新文件当日数据）"""
    if not os.path.exists(BOND_DATA_EXCEL):
        log.warning(f"机构行为数据文件不存在: {BOND_DATA_EXCEL}")
        return False
    if not is_file_today(BOND_DATA_EXCEL):
        log.warning("  bond_data.xlsx 不是今天下载的，跳过")
        return True

    log.info("  开始处理机构行为数据...")
    # 新文件（当日数据）
    df_detail_new = build_detail()
    df_summary_new = build_summary()
    log.info(f"  新文件明细: {len(df_detail_new)} 条, 汇总: {len(df_summary_new)} 条")

    # 旧文件（历史数据 2021-06-03 ~ 2025-12-30，机构映射 13→8）
    df_detail_old = pd.DataFrame()
    df_summary_old = pd.DataFrame()
    if os.path.exists(OLD_BOND_DATA_EXCEL):
        log.info(f"  合并旧文件历史数据: {os.path.basename(OLD_BOND_DATA_EXCEL)}")
        df_detail_old = build_detail_old()
        df_summary_old = build_summary_old()
        log.info(f"  旧文件明细: {len(df_detail_old)} 条, 汇总: {len(df_summary_old)} 条")
        if len(df_detail_old) > 0:
            log.info(f"  旧文件日期范围: {df_detail_old['date'].min()} ~ {df_detail_old['date'].max()}")
    else:
        log.warning(f"  旧文件不存在: {OLD_BOND_DATA_EXCEL}")

    # 合并（旧 + 新），去重（如有重叠保留新文件数据）
    df_detail = pd.concat([df_detail_old, df_detail_new], ignore_index=True)
    if len(df_detail) > 0:
        df_detail = df_detail.drop_duplicates(
            subset=['date', 'bond_type', 'institution', 'maturity'], keep='last')
        df_detail = df_detail.sort_values(
            ['date', 'bond_type', 'institution', 'maturity']).reset_index(drop=True)

    df_summary = pd.concat([df_summary_old, df_summary_new], ignore_index=True)
    if len(df_summary) > 0:
        df_summary = df_summary.drop_duplicates(
            subset=['date', 'bond_type', 'institution', 'maturity'], keep='last')
        df_summary = df_summary.sort_values(
            ['date', 'bond_type', 'institution', 'maturity']).reset_index(drop=True)

    log.info(f"  合并后明细: {len(df_detail)} 条, 汇总: {len(df_summary)} 条")
    if len(df_detail) > 0:
        log.info(f"  日期范围: {df_detail['date'].min()} ~ {df_detail['date'].max()}")

    # 索引化压缩输出（54MB → ~6MB）
    dates_list = sorted(df_detail['date'].unique().tolist()) if len(df_detail) > 0 else []
    bond_types_list = sorted(df_detail['bond_type'].unique().tolist()) if len(df_detail) > 0 else []
    institutions_list = INSTITUTIONS
    maturities_list = MATURITIES + ["合计"]
    date_idx = {d: i for i, d in enumerate(dates_list)}
    bt_idx = {b: i for i, b in enumerate(bond_types_list)}
    inst_idx = {i: idx for idx, i in enumerate(institutions_list)}
    mat_idx = {m: i for i, m in enumerate(maturities_list)}

    compact_detail = []
    for _, r in df_detail.iterrows():
        compact_detail.append([date_idx[r['date']], bt_idx[r['bond_type']],
                               inst_idx[r['institution']], mat_idx[r['maturity']],
                               round(float(r['value']), 2)])
    compact_summary = []
    for _, r in df_summary.iterrows():
        compact_summary.append([date_idx.get(r['date'], -1), bt_idx.get(r['bond_type'], -1),
                                inst_idx.get(r['institution'], -1), mat_idx.get(r['maturity'], -1),
                                round(float(r['value']), 2)])

    output = {
        "meta": {
            "data_source": "bond_data.xlsx + bond_data_备份截至2025年.xlsx (merged)",
            "date_range": [df_detail['date'].min(), df_detail['date'].max()] if len(df_detail) > 0 else ["", ""],
            "bond_types": bond_types_list,
            "institutions": institutions_list,
            "maturities": maturities_list,
            "total_records": len(df_detail),
            "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "note": "合并数据：旧文件(2021-2025)机构13→8映射按官方口径（大型银行含股份制银行，其他产品类/境外机构归入其他，不丢弃），新文件(2026-)原样保留（2026年detail已修正货基/理财列映射）",
            "format": "compact_v1",  # 标记压缩格式版本
        },
        "idx": {
            "dates": dates_list,
            "bond_types": bond_types_list,
            "institutions": institutions_list,
            "maturities": maturities_list,
        },
        "detail": compact_detail,
        "summary": compact_summary,
    }
    existing_json = {}
    if os.path.exists(BOND_DATA_OUTPUT):
        try:
            with open(BOND_DATA_OUTPUT, "r", encoding="utf-8") as _f:
                existing_json = json.load(_f)
        except Exception as _e:
            log.warning(f"  读取旧 bond_trading_data.json 失败（将全量重建 flows）: {_e}")
    output["flows"] = build_cash_flows(
        existing_json.get("flows"), dates_list, bond_types_list, institutions_list, maturities_list)
    output["meta"]["flow_note"] = (
        "flows 含买入(buy，正值)与卖出(sell，负值)成交额（亿元），"
        "机构维度与 idx.institutions 一致（已修正 2026 年 detail 货基/理财对调问题）"
    )
    # 无新交易日数据时跳过重写，避免虚假 commit 与前端重新下载 6MB+
    jsonio.write_json_skip_unchanged(BOND_DATA_OUTPUT, output, log)
    return True


# ── FICC 现券收益率处理 ──
def update_ficc_yield_data():
    """更新 FICC 现券收益率数据"""
    if not os.path.exists(FICC_EXCEL):
        log.warning(f"FICC 数据文件不存在: {FICC_EXCEL}")
        return False
    if not is_file_today(FICC_EXCEL):
        log.warning("  FICC原始数据（现券）.xlsx 不是今天下载的，跳过")
        return True

    log.info("  开始处理 FICC 现券收益率数据...")
    df = pd.read_excel(FICC_EXCEL, sheet_name=0, header=None)
    # Wind 现券表偶发局部未刷新：历史数据区出现 'Fetching...' 字符串（不止期限行）。
    # 按缺失处理，并只用上一版产物回填「确实被 Fetching 覆盖的日期」，避免坏源抹掉历史。
    _is_fetch = df.astype(str).eq('Fetching...')
    _fetch_count = int(_is_fetch.to_numpy().sum())
    _fetch_dates = set()
    if _fetch_count:
        _rows_fetch = _is_fetch.iloc[3:, 1:].any(axis=1)
        for _dt in pd.to_datetime(df.iloc[3:, 0][_rows_fetch.to_numpy()], errors='coerce'):
            if pd.notna(_dt):
                _fetch_dates.add(_dt.strftime('%Y-%m-%d'))
        df = df.mask(_is_fetch, float('nan'))
        log.warning(f'  源表存在 {_fetch_count} 个 Fetching... 单元格（{len(_fetch_dates)} 个历史日期），按缺失处理，稍后从上一版回填')

    # Excel 结构：row 0=分类(期限分组), row 1=期限(数值), row 2=代码, row 3+=数据
    category_row = df.iloc[0].values
    duration_row = df.iloc[1].values
    code_row = df.iloc[2].values

    cur_cat = None
    col_category = {}
    for c in range(1, df.shape[1]):
        v = category_row[c]
        if pd.notna(v) and v != '分类':
            cur_cat = str(v).strip()
        col_category[c] = cur_cat

    terms = {}
    col_info = {}
    seen_codes = set()  # 同一 code 跨多个分组时，保留首次出现的分类（按 Excel 列顺序）
    for c in range(1, df.shape[1]):
        code = code_row[c]
        if pd.notna(code):
            code_str = str(code).strip()
            if code_str in seen_codes:
                log.warning(f"  跳过重复券 {code_str} (col{c})，已归入更早的分类 [{col_category[c]}]")
                continue
            seen_codes.add(code_str)
            category = col_category[c]
            try:
                duration = float(duration_row[c]) if pd.notna(duration_row[c]) else None
            except (TypeError, ValueError):
                duration = None  # Wind 期限公式未刷新，稍后由上一版递推
            terms.setdefault(category, []).append(code_str)
            col_info[c] = {'code': code_str, 'duration': duration, 'category': category}

    # 数据从 row 3 开始，过滤未来日期
    data = df.iloc[3:].copy()
    data.columns = ['date'] + [f'c{c}' for c in range(1, df.shape[1])]
    data['date'] = pd.to_datetime(data['date'])
    today = pd.Timestamp.now().normalize()
    # Wind 文件是「前一交易日收盘、当天导出」：当日行属未收盘占位，严格剔除（< today）。
    data = data[data['date'] < today].copy()
    log.info(f"  过滤到前一交易日 ({today.date()}) 后行数: {len(data)}")

    # 构建每只债券时间序列，过滤 0/NaN
    series = {}
    for c, info in col_info.items():
        col_name = f'c{c}'
        sub = data[['date', col_name]].copy()
        sub = sub[sub[col_name].notna() & (sub[col_name] != 0)]
        if len(sub) == 0:
            continue
        dates = sub['date'].dt.strftime('%Y-%m-%d').tolist()
        yields = [round(float(v), 4) for v in sub[col_name].tolist()]
        series[info['code']] = {
            'category': info['category'],
            'duration': round(info['duration'], 4) if info['duration'] is not None else None,
            'dates': dates,
            'yields': yields,
        }

    # Fetching 缺口回填：仅补回上一版已入库、且本次确被 Fetching 抹掉的历史点
    if _fetch_count and _fetch_dates and os.path.exists(FICC_OUTPUT):
        try:
            with open(FICC_OUTPUT, encoding='utf-8') as _f:
                _prev = json.load(_f)
            _filled = 0
            for _code, _s in series.items():
                _p = _prev.get('series', {}).get(_code)
                if not _p:
                    continue
                _have = dict(zip(_s['dates'], _s['yields']))
                for _dt, _y in zip(_p.get('dates', []), _p.get('yields', [])):
                    if _dt in _fetch_dates and _dt not in _have:
                        _have[_dt] = _y
                        _filled += 1
                _pairs = sorted(_have.items())
                _s['dates'] = [x[0] for x in _pairs]
                _s['yields'] = [x[1] for x in _pairs]
            log.warning(f'  已从上一版回填 {_filled} 个被 Fetching 覆盖的历史收益率点；'
                        f'下次导出请等 Wind 刷新完再保存（否则每天都会重复回填）。')
        except Exception as _e:
            log.warning(f'  Fetching 历史回填失败，保持新源有效点: {_e}')

    # 期限分组：按 Excel 中出现的顺序保留所有分类（不再硬编码）
    terms_sorted = {}
    for c in range(1, df.shape[1]):
        cat = col_category.get(c)
        if cat and cat not in terms_sorted:
            terms_sorted[cat] = terms.get(cat, [])

    # Wind 期限行偶发未刷新（整行 Fetching...）：用上一版 duration 按日历天数递推
    missing_dur = [c for c, s in series.items() if s['duration'] is None]
    if missing_dur and os.path.exists(FICC_OUTPUT):
        try:
            with open(FICC_OUTPUT, encoding='utf-8') as _f:
                _prev = json.load(_f)
            _d0 = _prev['meta']['date_range'][1]
            _d1 = max(s['dates'][-1] for s in series.values())
            _delta = (pd.Timestamp(_d1) - pd.Timestamp(_d0)).days / 365.0
            _recovered = 0
            for _code, _s in series.items():
                if _s['duration'] is None:
                    _pv = _prev.get('series', {}).get(_code, {}).get('duration')
                    if _pv is not None:
                        _s['duration'] = round(float(_pv) - _delta, 4)
                        _recovered += 1
            log.warning(f'  期限行未刷新：{len(missing_dur)} 只券 duration 由上一版({_d0})递推至 {_d1}，'
                        f'递减 {_delta:.6f} 年，成功 {_recovered} 只。下次导出请等 Wind 刷新完再保存。')
        except Exception as _e:
            log.warning(f'  期限行递推失败，缺失 duration 保持 None: {_e}')

    # meta.date_range 用实际序列日期（已过滤 0/NaN），避免最新一天值未填入时范围虚高
    if series:
        meta_d0 = min(s['dates'][0] for s in series.values())
        meta_d1 = max(s['dates'][-1] for s in series.values())
    else:
        meta_d0 = meta_d1 = ''

    output = {
        'meta': {
            'data_source': 'FICC原始数据（现券）.xlsx',
            'last_updated': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'date_range': [meta_d0, meta_d1],
            'terms': terms_sorted,
            'bond_count': len(series),
            'total_records': sum(len(s['dates']) for s in series.values()),
        },
        'series': series,
    }

    tmp = FICC_OUTPUT + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(output, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, FICC_OUTPUT)
    log.info(f"  输出: {FICC_OUTPUT} ({os.path.getsize(FICC_OUTPUT)/1024:.1f} KB)")
    log.info(f"  债券数: {len(series)}, 总记录: {output['meta']['total_records']}")
    return True


# ── 收益率曲线数据处理 ──
def _simplify_name(raw):
    """将 Wind 指标名称简化为短名"""
    s = str(raw).strip()
    m = re.match(r'^中债国债到期收益率:(\d+)年$', s)
    if m: return f'{m.group(1)}年国债'
    m = re.match(r'^中债国开债到期收益率:(\d+)年$', s)
    if m: return f'{m.group(1)}年国开'
    m = re.match(r'^财政部-中国地方政府债券收益率曲线:(\d+)年$', s)
    if m: return f'{m.group(1)}年地方债'
    m = re.match(r'^中国:(\d+)年期国债期货隐含利率:主连$', s)
    if m: return f'{m.group(1)}年期货隐含利率'
    m = re.match(r'^中国:(\d+)年期国债期货IRR:主连$', s)
    if m: return f'{m.group(1)}年期货IRR'
    if s == '中国:回购定盘利率:7天(FR007)': return 'FR007'
    m = re.match(r'^中国:回购定盘利率:7天\(FR007\):(\d+)日移动平均:算术平均$', s)
    if m: return f'FR007-MA{m.group(1)}'
    if s == '中国:存款类机构质押式回购加权利率:1天': return 'DR001'
    m = re.match(r'^中国:存款类机构质押式回购加权利率:1天:(\d+)日移动平均:算术平均$', s)
    if m: return f'DR001-MA{m.group(1)}'
    m = re.match(r'^(\d+)YREPO$', s)
    if m: return f'IRS-{m.group(1)}Y'
    # 期货主力合约价格（后复权）
    if s == 'T.CFE': return 'T主力'
    if s == 'TF.CFE': return 'TF主力'
    if s == 'TS.CFE': return 'TS主力'
    if s == 'TL.CFE': return 'TL主力'
    return s


def _parse_curve_sheet(df):
    """解析收益率曲线 sheet，返回 (series_dict, date_min, date_max)"""
    first_cell = str(df.iloc[0, 0]).strip() if pd.notna(df.iloc[0, 0]) else ''
    if first_cell == 'Wind':
        header_row = 1
        data_start = 2
    elif first_cell == '日期' or '日期' in first_cell:
        header_row = 0
        data_start = 1
    else:
        header_row = 1 if pd.notna(df.iloc[1, 0]) and df.iloc[1, 0] == '指标名称' else 0
        data_start = header_row + 1

    col_names = {}
    for c in range(1, df.shape[1]):
        raw = df.iloc[header_row, c]
        if pd.notna(raw):
            col_names[c] = _simplify_name(raw)

    data = df.iloc[data_start:].copy()
    data.columns = ['date'] + [f'c{c}' for c in range(1, df.shape[1])]
    data['date'] = pd.to_datetime(data['date'], errors='coerce')
    data = data[data['date'].notna()].copy()
    today = pd.Timestamp.now().normalize()
    # 中午导出时「基准」sheet 会带当日占位行（FR007/SHIBOR 已有值、10年国债/DR001 仍为 0），
    # 保留会把曲线 JSON 末日推到今天并造成序列日期不对齐；严格剔除 >= 运行日的数据。
    data = data[data['date'] < today].copy()

    series = {}
    for c, short in col_names.items():
        col_name = f'c{c}'
        sub = data[['date', col_name]].copy()
        sub = sub[sub[col_name].notna() & (sub[col_name] != 0)]
        # 过滤说明行（值非数值，如"当前日期"等）
        try:
            sub[col_name] = sub[col_name].astype(float)
        except (ValueError, TypeError):
            continue
        if len(sub) == 0:
            continue
        dates = sub['date'].dt.strftime('%Y-%m-%d').tolist()
        vals = [round(float(v), 4) for v in sub[col_name].tolist()]
        series[short] = {'dates': dates, 'values': vals}

    # dmin/dmax 用实际序列日期（已过滤 0/NaN），避免最新一天值未填入时 meta 虚高
    if not series:
        return series, None, None
    d0 = min(pd.to_datetime(s['dates'][0]) for s in series.values())
    d1 = max(pd.to_datetime(s['dates'][-1]) for s in series.values())
    return series, d0, d1


FUTURES_BACKUP_SHEET = '价格数据'
FUTURES_BACKUP_CODES = {
    'T.CFE': 'T主力',
    'TF.CFE': 'TF主力',
    'TS.CFE': 'TS主力',
    'TL.CFE': 'TL主力',
}


def _load_futures_backup(path):
    """读取「价格数据」sheet，作为期货主力合约价格的备用源。

    背景：「期货」sheet 的 T/TF/TS/TL.CFE 四列依赖 Wind 取数公式，
    历史上多次出现整段失效（如 2026-08-24 起连续缺失），而同文件的
    「价格数据」sheet 始终完好。两者在重叠期间数值完全一致（已验证
    1366 个交易日零差异），因此可安全用于补齐空缺。

    返回 {date_str: {'T主力': float, ...}}
    """
    try:
        df = pd.read_excel(path, sheet_name=FUTURES_BACKUP_SHEET, header=None)
    except Exception as e:
        log.warning(f"    读取备用源 [{FUTURES_BACKUP_SHEET}] 失败: {e}")
        return {}

    hdr = None
    for i in range(min(8, len(df))):
        if any(str(x).strip() in FUTURES_BACKUP_CODES for x in df.iloc[i].tolist()):
            hdr = i
            break
    if hdr is None:
        log.warning(f"    [{FUTURES_BACKUP_SHEET}] 未找到 T/TF/TS/TL.CFE 表头，跳过备用源")
        return {}

    colmap = {}
    for j in range(df.shape[1]):
        code = str(df.iat[hdr, j]).strip()
        if code in FUTURES_BACKUP_CODES:
            colmap[FUTURES_BACKUP_CODES[code]] = j
    if not colmap:
        return {}

    out = {}
    for i in range(hdr + 1, len(df)):
        d = pd.to_datetime(df.iat[i, 0], errors='coerce')
        if pd.isna(d):
            continue
        rec = {}
        for name, j in colmap.items():
            v = pd.to_numeric(df.iat[i, j], errors='coerce')
            if pd.notna(v) and v != 0:
                rec[name] = round(float(v), 4)
        if rec:
            out[d.strftime('%Y-%m-%d')] = rec
    return out


def _patch_futures_series(series, backup, lo, hi):
    """用备用源补齐期货主力序列的缺失日期。

    只填补「期货」sheet 已覆盖日期区间内的空缺，不新增区间外的日期
    （避免引入 Wind 模板预填但未收盘的占位行）。
    返回 {序列名: 补入天数}
    """
    if not backup:
        return {}
    added = {}
    for name in FUTURES_BACKUP_CODES.values():
        s = series.get(name)
        if not s:
            continue
        have = set(s['dates'])
        miss = [
            d for d in sorted(backup)
            if d not in have and name in backup[d]
            and (lo is None or d >= lo)
            and (hi is None or d <= hi)
        ]
        if not miss:
            continue
        pairs = list(zip(s['dates'], s['values'])) + [(d, backup[d][name]) for d in miss]
        pairs.sort(key=lambda x: x[0])
        series[name] = {'dates': [p[0] for p in pairs], 'values': [p[1] for p in pairs]}
        added[name] = len(miss)
    return added


def update_yield_curve_data():
    """更新收益率曲线数据（4 个 sheet 合并）"""
    if not os.path.exists(CURVE_EXCEL):
        log.warning(f"收益率曲线数据文件不存在: {CURVE_EXCEL}")
        return False
    if not is_file_today(CURVE_EXCEL):
        log.warning("  FICC原始数据（衍生品、收益率曲线）.xlsx 不是今天下载的，跳过")
        return True

    log.info("  开始处理收益率曲线数据...")
    xl = pd.ExcelFile(CURVE_EXCEL)
    all_series = {}
    categories = {}
    date_min = None
    date_max = None

    # 「价格数据」sheet 作为期货主力合约价格的备用源，不参与常规曲线解析
    fut_backup = _load_futures_backup(CURVE_EXCEL)
    if fut_backup:
        log.info(f"    备用源 [{FUTURES_BACKUP_SHEET}]: 已加载 {len(fut_backup)} 天")

    for i, sn in enumerate(xl.sheet_names):
        if '价格' in sn:
            log.info(f"    Sheet [{sn}]: 仅作期货价格备用源（不解析为曲线）")
            continue
        df = pd.read_excel(CURVE_EXCEL, sheet_name=i, header=None)
        series, dmin, dmax = _parse_curve_sheet(df)
        # 「期货」sheet：T/TF/TS/TL.CFE 四列偶发整段失效，用备用源补齐空缺日期
        if '期货' in sn and fut_backup:
            lo = dmin.strftime('%Y-%m-%d') if dmin is not None else None
            hi = dmax.strftime('%Y-%m-%d') if dmax is not None else None
            added = _patch_futures_series(series, fut_backup, lo, hi)
            if added:
                detail = ", ".join(f"{k} +{v}天" for k, v in added.items())
                log.info(f"    Sheet [{sn}]: 备用源补入空缺 → {detail}")
        categories[sn] = list(series.keys())
        for name, s in series.items():
            all_series[name] = s
        if dmin and (date_min is None or dmin < date_min):
            date_min = dmin
        if dmax and (date_max is None or dmax > date_max):
            date_max = dmax
        log.info(f"    Sheet [{sn}]: {len(series)} 条曲线")

    output = {
        'meta': {
            'data_source': 'FICC原始数据（衍生品、收益率曲线）.xlsx',
            'last_updated': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'date_range': [
                date_min.strftime('%Y-%m-%d') if date_min else '',
                date_max.strftime('%Y-%m-%d') if date_max else '',
            ],
            'categories': categories,
            'series_count': len(all_series),
        },
        'series': all_series,
    }

    tmp = CURVE_OUTPUT + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(output, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, CURVE_OUTPUT)
    log.info(f"  输出: {CURVE_OUTPUT} ({os.path.getsize(CURVE_OUTPUT)/1024:.1f} KB)")
    log.info(f"  总曲线数: {len(all_series)}")
    return True


# ── 因子数据处理 ──
FACTOR_BOND_TYPE = "国债"  # legacy, 实际 bond_type 在 FACTOR_DEFS 中定义
FACTOR_MATURITY = "20-30年"  # legacy
FACTOR_MA_WINDOW = 10
# ★★ 以下三个参数必须与 prepare_factor_data.py 中的 PERC_WINDOW / PERC_MIN_PERIODS / FINAL_MA
# 逐字保持一致。两处是各自独立的副本，每日自动更新走的是本文件这套逻辑。
# 2026-08-28 两边同步改为 60 / 40 / 1（百分位窗口 100→60，去掉末尾的再 MA10）。
# 实测依据（vs 未来5日30年国债）：60日百分位 IC=-0.116(t=-4.05)；
# 旧口径 100日+再MA10 IC 仅 -0.030(t=-1.01) 不显著。
# ⚠ 改参数时两边都要改！2026-08-29/30 因只改了 prepare_factor_data.py，
#    本文件仍是旧值，每日更新把新口径静默覆盖回旧口径，线上因子页两天数据错误。
FACTOR_PERC_WINDOW = 60
FACTOR_PERC_MIN_PERIODS = 40
FACTOR_FINAL_MA = 1
FACTOR_MERGED_DATA = os.path.join(SCRIPT_DIR, "bond_trading_data_merged.json")

# 因子定义（使用合并数据，5年历史）
FACTOR_DEFS = [
    {
        "name": "基金公司及产品·超长国债净买入因子",
        "short_name": "基金·超长债因子",
        "category": "机构行为",
        "institution": "基金公司及产品",
        "bond_type": "国债",
        "maturity": "20-30年",
        "description": "基金公司及产品对20-30年国债净买入的MA10在过去60天的百分位",
    },
    {
        "name": "中小型银行·超长国债净买入因子",
        "short_name": "中小银行·超长债因子",
        "category": "机构行为",
        "institution": "中小型银行",
        "bond_type": "国债",
        "maturity": "20-30年",
        "description": "中小型银行对20-30年国债净买入的MA10在过去60天的百分位",
    },
    {
        "name": "基金公司及产品·7-10年国开债净买入因子",
        "short_name": "基金·国开因子",
        "category": "机构行为",
        "institution": "基金公司及产品",
        "bond_type": "政金债",
        "maturity": "7-10年",
        "description": "基金公司及产品对7-10年政金债净买入的MA10在过去60天的百分位",
    },
    {
        "name": "保险公司·超长国债净买入因子",
        "short_name": "保险·超长债因子",
        "category": "机构行为",
        "institution": "保险公司",
        "bond_type": "国债",
        "maturity": "20-30年",
        "description": "保险公司对20-30年国债净买入的MA10在过去60天的百分位",
    },
    {
        "name": "中小型银行·7-10年国债净买入因子",
        "short_name": "中小银行·7-10年国债因子",
        "category": "机构行为",
        "institution": "中小型银行",
        "bond_type": "国债",
        "maturity": "7-10年",
        "description": "中小型银行对7-10年国债净买入的MA10在过去60天的百分位",
    },
    {
        "name": "基金公司及产品·7-10年国债+国开债净买入合力因子",
        "short_name": "基金·买入力量因子",
        "category": "机构行为",
        "institution": "基金公司及产品",
        "bond_types": ["国债", "政金债"],  # 多券种求和
        "maturity": "7-10年",
        "description": "基金公司及产品对7-10年国债+政金债净买入合计的MA10在过去60天的百分位",
    },
]

# ── 基金超长债动能因子（MA5-MA20 及其 125 日百分位）──
# 2026-11-06 新增：检验基金对 20-30 年国债净买入的短期动能与后续 30 年利率的关系。
# 因子 A = MA5-MA20 原始差值（亿元，有正负，raw_value=True，页面 y 轴自适应）；
# 因子 B = 该差值在过去 125 个交易日（约半年）的百分位（0-100）。
# 与现有「基金·超长债因子」（净买入→MA10→60天百分位）并列，构造口径相互独立。
# ⚠ 两处独立副本（daily_update.py / prepare_factor_data.py），改参数必须同步。
MA_SPREAD_SHORT = 5
MA_SPREAD_LONG = 20
MA_SPREAD_PERC_WINDOW = 125
MA_SPREAD_PERC_MIN_PERIODS = 60
MA_SPREAD_FACTOR_DEFS = [
    {
        "name": "基金公司及产品·超长国债净买入MA5-MA20动能因子",
        "short_name": "基金·超长债MA5-MA20",
        "category": "机构行为",
        "institution": "基金公司及产品",
        "bond_type": "国债",
        "maturity": "20-30年",
        "raw_value": True,
        "description": "基金公司及产品对20-30年国债净买入的MA5减MA20（亿元，原始值）；正=近5日买盘强于近20日均值、买盘加速",
    },
    {
        "name": "基金公司及产品·超长国债净买入MA5-MA20动能125日百分位因子",
        "short_name": "基金·超长债动能·125日分位",
        "category": "机构行为",
        "institution": "基金公司及产品",
        "bond_type": "国债",
        "maturity": "20-30年",
        "description": "基金公司及产品对20-30年国债净买入的MA5-MA20在过去125个交易日（约半年）的百分位（0-100）",
    },
]

# 技术指标因子定义（数据源：yield_curve_data.json 期货主力后复权价，原始值，不做百分位标准化）
TECHNICAL_FACTOR_DEFS = [
    {
        "name": "3T-TL组合价差MACD柱因子",
        "short_name": "3T-TL·MACD柱因子",
        "category": "技术指标因子",
        "underlying": "3T-TL",
        "indicator": "macd_hist",
        "raw_value": True,
        "description": "3T-TL组合价差（3×T主力−1×TL主力，后复权价）的MACD柱（DIF−DEA，参数12/26/9），原始值，0轴以上=多头动能增强，上穿0轴≈金叉",
    },
]

# 估值因子定义（数据源：yield_curve_data.json，利差→MA10→60天百分位）
VALUATION_FACTOR_DEFS = [
    {
        "name": "资金利差因子（10年国债-DR001-MA10）",
        "short_name": "资金利差因子",
        "category": "估值因子",
        "spread_components": ["10年国债", "DR001-MA10"],
        "description": "10年国债收益率与DR001-MA10之差的MA10在过去60天的百分位，反映长债相对隔夜资金中枢的carry空间，百分位越高=长债相对资金面越便宜",
    },
    {
        "name": "期限利差因子（10年国债-SHIBOR3M）",
        "short_name": "期限利差因子",
        "category": "估值因子",
        "spread_components": ["10年国债", "SHIBOR:3个月"],
        "description": "10年国债收益率与SHIBOR3M之差的MA10在过去60天的百分位，反映10Y-3M期限结构估值，百分位越高=期限利差处于历史高位",
    },
]


def _percentile_rank(series):
    if len(series) < 2:
        return 50.0
    current = series.iloc[-1]
    rank = (series < current).sum()
    return rank / (len(series) - 1) * 100


def _compute_factor_series(df_detail, factor_def):
    inst = factor_def["institution"]
    mat = factor_def.get("maturity", "20-30年")
    # 支持单券种（bond_type）和多券种求和（bond_types）
    bond_types = factor_def.get("bond_types")
    if bond_types:
        mask = (
            (df_detail["institution"] == inst) &
            (df_detail["bond_type"].isin(bond_types)) &
            (df_detail["maturity"] == mat)
        )
    else:
        bt = factor_def.get("bond_type", "国债")
        mask = (
            (df_detail["institution"] == inst) &
            (df_detail["bond_type"] == bt) &
            (df_detail["maturity"] == mat)
        )
    sub = df_detail[mask].copy()
    if len(sub) == 0:
        return {"dates": [], "values": [], "net_buys": [], "ma10": [], "percentile": []}

    daily = sub.groupby("date")["value"].sum().sort_index()
    ma10 = daily.rolling(window=FACTOR_MA_WINDOW, min_periods=FACTOR_MA_WINDOW).mean()
    perc = ma10.rolling(window=FACTOR_PERC_WINDOW, min_periods=FACTOR_PERC_MIN_PERIODS).apply(_percentile_rank, raw=False)
    factor = perc.rolling(window=FACTOR_FINAL_MA, min_periods=1).mean()

    valid = factor.dropna()
    if len(valid) == 0:
        return {"dates": [], "values": [], "net_buys": [], "ma10": [], "percentile": []}

    df_all = pd.concat([daily, ma10, perc, factor], axis=1)
    df_all.columns = ["net_buy", "ma10", "percentile", "factor"]
    df_valid = df_all.loc[valid.index]

    return {
        "dates": valid.index.tolist(),
        "values": [round(float(v), 4) for v in valid.values],
        "net_buys": [round(float(v), 4) if pd.notna(v) else None for v in df_valid["net_buy"].tolist()],
        "ma10": [round(float(v), 4) if pd.notna(v) else None for v in df_valid["ma10"].tolist()],
        "percentile": [round(float(v), 4) if pd.notna(v) else None for v in df_valid["percentile"].tolist()],
    }


def _compute_valuation_factors():
    """从 yield_curve_data.json 计算估值因子（利差→MA10→60天百分位）
    返回 (factors_dict, factor_defs_used)
    """
    if not os.path.exists(CURVE_OUTPUT):
        log.warning(f"  收益率曲线数据不存在，跳过估值因子: {CURVE_OUTPUT}")
        return {}, []
    with open(CURVE_OUTPUT, "r", encoding="utf-8") as f:
        curve = json.load(f)
    series = curve.get("series", {})

    factors = {}
    defs_used = []
    for fd in VALUATION_FACTOR_DEFS:
        comps = fd["spread_components"]
        a_name, b_name = comps[0], comps[1]
        a = series.get(a_name)
        b = series.get(b_name)
        if not a or not b:
            log.warning(f"    {fd['short_name']}: 缺少序列 {a_name}/{b_name}，跳过")
            continue
        a_s = pd.Series(a["values"], index=pd.to_datetime(a["dates"]))
        b_s = pd.Series(b["values"], index=pd.to_datetime(b["dates"]))
        # 按日期对齐取交集
        spread = (a_s - b_s).dropna()
        if len(spread) == 0:
            log.warning(f"    {fd['short_name']}: 利差为空，跳过")
            continue
        ma10 = spread.rolling(window=FACTOR_MA_WINDOW, min_periods=FACTOR_MA_WINDOW).mean()
        perc = ma10.rolling(window=FACTOR_PERC_WINDOW, min_periods=FACTOR_PERC_MIN_PERIODS).apply(_percentile_rank, raw=False)
        factor = perc.rolling(window=FACTOR_FINAL_MA, min_periods=1).mean()
        valid = factor.dropna()
        if len(valid) == 0:
            log.warning(f"    {fd['short_name']}: 因子无有效值，跳过")
            continue
        df_all = pd.concat([spread, ma10, perc, factor], axis=1)
        df_all.columns = ["spread", "ma10", "percentile", "factor"]
        df_valid = df_all.loc[valid.index]
        factors[fd["short_name"]] = {
            "dates": [d.strftime("%Y-%m-%d") for d in valid.index],
            "values": [round(float(v), 4) for v in valid.values],
            "spreads": [round(float(v), 4) if pd.notna(v) else None for v in df_valid["spread"].tolist()],
            "ma10": [round(float(v), 4) if pd.notna(v) else None for v in df_valid["ma10"].tolist()],
            "percentile": [round(float(v), 4) if pd.notna(v) else None for v in df_valid["percentile"].tolist()],
        }
        defs_used.append(fd)
        log.info(f"    估值因子 {fd['short_name']}: 有效天数 {len(valid)}, 日期 {valid.index[0].strftime('%Y-%m-%d')} ~ {valid.index[-1].strftime('%Y-%m-%d')}")
    return factors, defs_used


def _compute_technical_factors():
    """从 yield_curve_data.json 计算技术指标因子（原始值，不做百分位标准化）
    目前支持：3T-TL 组合价差（3×T主力−1×TL主力）的 MACD 柱（DIF−DEA，12/26/9）
    返回 (factors_dict, factor_defs_used)
    """
    if not os.path.exists(CURVE_OUTPUT):
        log.warning(f"  收益率曲线数据不存在，跳过技术指标因子: {CURVE_OUTPUT}")
        return {}, []
    with open(CURVE_OUTPUT, "r", encoding="utf-8") as f:
        curve = json.load(f)
    series = curve.get("series", {})

    factors = {}
    defs_used = []
    for fd in TECHNICAL_FACTOR_DEFS:
        if fd.get("underlying") == "3T-TL" and fd.get("indicator") == "macd_hist":
            t = series.get("T主力")
            tl = series.get("TL主力")
            if not t or not tl:
                log.warning(f"    {fd['short_name']}: 缺少 T主力/TL主力 序列，跳过")
                continue
            t_s = pd.Series(t["values"], index=pd.to_datetime(t["dates"]))
            tl_s = pd.Series(tl["values"], index=pd.to_datetime(tl["dates"]))
            # 3手T − 1手TL，按日期交集对齐（TL 2023-04-21 上市，序列自该日起）
            spread = (3 * t_s - tl_s).dropna()
            if len(spread) < 40:
                log.warning(f"    {fd['short_name']}: 3T-TL 价差数据过少（{len(spread)}天），跳过")
                continue
            ema_fast = spread.ewm(span=12, adjust=False).mean()
            ema_slow = spread.ewm(span=26, adjust=False).mean()
            dif = ema_fast - ema_slow
            dea = dif.ewm(span=9, adjust=False).mean()
            hist = dif - dea
            factors[fd["short_name"]] = {
                "dates": [d.strftime("%Y-%m-%d") for d in hist.index],
                "values": [round(float(v), 4) for v in hist.values],
                "spreads": [round(float(v), 4) for v in spread.values],
                "dif": [round(float(v), 4) for v in dif.values],
                "dea": [round(float(v), 4) for v in dea.values],
            }
            defs_used.append(fd)
            log.info(f"    技术指标因子 {fd['short_name']}: 有效天数 {len(hist)}, "
                     f"{hist.index[0].strftime('%Y-%m-%d')} ~ {hist.index[-1].strftime('%Y-%m-%d')}, "
                     f"最新值 {round(float(hist.iloc[-1]), 4)}")
        else:
            log.warning(f"    未知技术指标因子定义: {fd.get('short_name')}，跳过")
    return factors, defs_used


def _compute_ma_spread_factors(df_detail):
    """基金·20-30年国债净买入 → MA5 / MA20 → 差值(原始值) 与 125日百分位。

    返回 (factors_dict, defs_used)。两条序列各按自身有效起点输出：
      原始差值自第 MA_SPREAD_LONG 个交易日起；
      百分位自差值序列第 MA_SPREAD_PERC_MIN_PERIODS 个有效值起。
    """
    mask = (
        (df_detail["institution"] == "基金公司及产品") &
        (df_detail["bond_type"] == "国债") &
        (df_detail["maturity"] == "20-30年")
    )
    sub = df_detail[mask]
    if len(sub) == 0:
        log.warning("  MA5-MA20 因子: 基金/国债/20-30年 无数据，跳过")
        return {}, []
    daily = sub.groupby("date")["value"].sum().sort_index()
    ma5 = daily.rolling(window=MA_SPREAD_SHORT, min_periods=MA_SPREAD_SHORT).mean()
    ma20 = daily.rolling(window=MA_SPREAD_LONG, min_periods=MA_SPREAD_LONG).mean()
    spread = (ma5 - ma20).dropna()
    if len(spread) == 0:
        log.warning("  MA5-MA20 因子: 差值序列为空，跳过")
        return {}, []
    perc = spread.rolling(
        window=MA_SPREAD_PERC_WINDOW, min_periods=MA_SPREAD_PERC_MIN_PERIODS
    ).apply(_percentile_rank, raw=False)
    pvalid = perc.dropna()

    def _pack(idx, values):
        return {
            "dates": list(idx),
            "values": [round(float(v), 4) for v in values],
            "net_buys": [round(float(v), 4) if pd.notna(v) else None for v in daily.reindex(idx).tolist()],
            "ma5": [round(float(v), 4) if pd.notna(v) else None for v in ma5.reindex(idx).tolist()],
            "ma20": [round(float(v), 4) if pd.notna(v) else None for v in ma20.reindex(idx).tolist()],
            "ma_spread": [round(float(v), 4) if pd.notna(v) else None for v in spread.reindex(idx).tolist()],
        }

    factors = {
        "基金·超长债MA5-MA20": _pack(spread.index, spread.values),
        "基金·超长债动能·125日分位": _pack(pvalid.index, pvalid.values),
    }
    for fd in MA_SPREAD_FACTOR_DEFS:
        log.info(f"  {fd['short_name']}: 有效天数 {len(factors[fd['short_name']]['dates'])}, "
                     f"最新值 {factors[fd['short_name']]['values'][-1]}")
    return factors, MA_SPREAD_FACTOR_DEFS


def update_merged_data():
    """追加新数据到合并后的 JSON（增量更新，不重新解析旧文件）"""
    if not os.path.exists(FACTOR_MERGED_DATA):
        log.warning("  合并数据不存在，请先运行 prepare_merged_data.py 生成")
        return False
    if not os.path.exists(BOND_DATA_EXCEL):
        log.warning("  新文件不存在，跳过合并数据更新")
        return False

    with open(FACTOR_MERGED_DATA, "r", encoding="utf-8") as f:
        merged = json.load(f)
    existing_dates = set(r["date"] for r in merged["detail"])
    log.info(f"  现有合并数据: {len(merged['detail'])} 条, 日期到 {merged['meta']['date_range'][1]}")

    df = pd.read_excel(BOND_DATA_EXCEL, sheet_name=11)
    date_counts = df.iloc[:, 0].value_counts().sort_index()
    new_records = []

    for day_offset, date_val in enumerate(date_counts.index):
        date_str = format_date(date_val)
        if date_str in existing_dates:
            continue
        start_idx = day_offset * 5
        for bond_offset in range(5):
            row_idx = start_idx + bond_offset
            if row_idx >= len(df):
                break
            row = df.iloc[row_idx]
            bond_type = BOND_TYPES_DETAIL[bond_offset]
            for inst_idx, inst_name in enumerate(INSTITUTIONS):
                col_start = inst_idx * 10 + 1
                for mat_idx, mat_name in enumerate(MATURITIES):
                    val = row.iloc[col_start + mat_idx]
                    if pd.notna(val) and float(val) != 0:
                        new_records.append({
                            "date": date_str, "bond_type": bond_type,
                            "institution": inst_name, "maturity": mat_name,
                            "value": round(float(val), 4),
                        })
                total_val = row.iloc[col_start + 9]
                if pd.notna(total_val):
                    new_records.append({
                        "date": date_str, "bond_type": bond_type,
                        "institution": inst_name, "maturity": "合计",
                        "value": round(float(total_val), 4),
                    })

    if not new_records:
        log.info("  无新日期数据，合并数据无需更新")
        return True

    log.info(f"  新增 {len(new_records)} 条记录（{len(set(r['date'] for r in new_records))} 天）")
    merged["detail"].extend(new_records)
    merged["detail"].sort(key=lambda r: (r["date"], r["bond_type"], r["institution"], r["maturity"]))
    all_dates = sorted(set(r["date"] for r in merged["detail"]))
    merged["meta"]["date_range"] = [all_dates[0], all_dates[-1]]
    merged["meta"]["total_records"] = len(merged["detail"])
    merged["meta"]["last_updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    tmp = FACTOR_MERGED_DATA + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(merged, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, FACTOR_MERGED_DATA)
    log.info(f"  合并数据已更新: {all_dates[0]} ~ {all_dates[-1]}, 共 {len(merged['detail'])} 条")
    return True


def update_factor_data():
    """计算机构行为因子（依赖合并后的 bond_trading_data_merged.json）"""
    if not os.path.exists(FACTOR_MERGED_DATA):
        log.warning(f"合并数据不存在，跳过因子计算: {FACTOR_MERGED_DATA}")
        log.warning("  请先运行 prepare_merged_data.py 生成合并数据")
        return False

    log.info("  开始计算因子数据...")
    with open(FACTOR_MERGED_DATA, "r", encoding="utf-8") as f:
        data = json.load(f)
    df = pd.DataFrame(data["detail"])

    factors = {}
    categories = {}
    all_factor_defs = []
    for fd in FACTOR_DEFS:
        log.info(f"    计算: {fd['short_name']} ({fd['institution']})")
        result = _compute_factor_series(df, fd)
        factors[fd["short_name"]] = result
        categories.setdefault(fd["category"], []).append(fd["short_name"])
        all_factor_defs.append(fd)
        log.info(f"      有效天数: {len(result['dates'])}")

    # 基金超长债 MA5-MA20 动能因子（原始差值 + 125日百分位）
    log.info("    计算基金超长债 MA5-MA20 动能因子...")
    ma_factors, ma_defs = _compute_ma_spread_factors(df)
    for fd in ma_defs:
        factors[fd["short_name"]] = ma_factors[fd["short_name"]]
        categories.setdefault(fd["category"], []).append(fd["short_name"])
        all_factor_defs.append(fd)

    # 估值因子（数据源：yield_curve_data.json）
    log.info("    计算估值因子（利差百分位）...")
    val_factors, val_defs = _compute_valuation_factors()
    for fd in val_defs:
        factors[fd["short_name"]] = val_factors[fd["short_name"]]
        categories.setdefault(fd["category"], []).append(fd["short_name"])
        all_factor_defs.append(fd)

    # 技术指标因子（数据源：yield_curve_data.json，原始值不标准化）
    log.info("    计算技术指标因子（MACD 原始值）...")
    tech_factors, tech_defs = _compute_technical_factors()
    for fd in tech_defs:
        factors[fd["short_name"]] = tech_factors[fd["short_name"]]
        categories.setdefault(fd["category"], []).append(fd["short_name"])
        all_factor_defs.append(fd)

    all_dates = set()
    for f in factors.values():
        all_dates.update(f["dates"])
    all_dates = sorted(all_dates)

    output = {
        "meta": {
            "data_source": "bond_trading_data_merged.json + yield_curve_data.json",
            "last_updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "date_range": [all_dates[0] if all_dates else "", all_dates[-1] if all_dates else ""],
            "categories": categories,
            "factor_defs": all_factor_defs,
            "params": {
                "target_bond_type": FACTOR_BOND_TYPE,
                "target_maturity": FACTOR_MATURITY,
                "ma_window": FACTOR_MA_WINDOW,
                "percentile_window": FACTOR_PERC_WINDOW,
                "percentile_min_periods": FACTOR_PERC_MIN_PERIODS,
                "final_ma": FACTOR_FINAL_MA,
                "ma_spread_short": MA_SPREAD_SHORT,
                "ma_spread_long": MA_SPREAD_LONG,
                "ma_spread_percentile_window": MA_SPREAD_PERC_WINDOW,
                "ma_spread_percentile_min_periods": MA_SPREAD_PERC_MIN_PERIODS,
            },
        },
        "series": factors,
    }

    jsonio.write_json_skip_unchanged(FACTOR_OUTPUT, output, log)
    log.info(f"  因子数: {len(factors)}（机构行为 {len(FACTOR_DEFS)} + 动能 {len(ma_defs)} + 估值 {len(val_defs)} + 技术 {len(tech_defs)}）")
    return True


def _latest_repo_report():
    """返回 USER_PREPROCESS_CWD 同级质押式回购目录下最新的一份日报，没有则 None。

    质押式回购日报分布在三个目录：
      父目录（2021-01~2025-04 旧格式）、2025年/（待补）、2026年/（新格式）。
    """
    try:
        candidates = []
        for d in (
            r"C:\Users\lihaoran\Documents\工作\质押式回购",
            r"C:\Users\lihaoran\Documents\工作\质押式回购\2025年",
            r"C:\Users\lihaoran\Documents\工作\质押式回购\2026年",
        ):
            if not os.path.isdir(d):
                continue
            candidates.extend(glob.glob(os.path.join(d, "质押式回购市场交易情况总结日报_*.xlsx")))
            candidates.extend(glob.glob(os.path.join(d, "质押式回购市场交易情况总结日报_*.xls")))
            candidates.extend(glob.glob(os.path.join(d, "分机构日资金流向分析（质押）*.xlsx")))

            candidates.extend(glob.glob(os.path.join(d, "分机构日资金流向分析（质押）*.xls")))

        candidates = [p for p in candidates if os.path.isfile(p)]
        return max(candidates, key=os.path.getmtime) if candidates else None
    except Exception:
        return None


def _latest_daily_report():
    """返回 USER_PREPROCESS_CWD 下最新的一份机构行为日报 xlsx，没有则 None"""
    try:
        files = []

        for pattern in ("现券市场交易情况总结日报_*.xlsx", "现券成交分机构统计*.xlsx"):

            files.extend(f for f in glob.glob(os.path.join(USER_PREPROCESS_CWD, pattern))

                         if os.path.isfile(f))

        return max(files, key=os.path.getmtime) if files else None
    except Exception:
        return None


def _wait_file_stable(tag, path):
    """若文件刚被写过（可能仍在下载/导出中），等它 mtime+size 稳定后再返回。

    只在文件"最近被修改过"时才等待；老文件直接放行，不影响正常路径耗时。
    """
    try:
        age = time.time() - os.path.getmtime(path)
    except OSError:
        return
    if age > STABLE_FRESH_WINDOW:
        return

    log.info(f"  {tag} 于 {age:.0f} 秒前被修改，可能仍在写入，等待其稳定…")
    deadline = time.time() + STABLE_TIMEOUT
    last_sig, stable_since = None, None
    while time.time() < deadline:
        try:
            st = os.stat(path)
            sig = (round(st.st_mtime, 3), st.st_size)
        except OSError:
            time.sleep(STABLE_POLL)
            continue
        now = time.time()
        if sig == last_sig:
            if stable_since is None:
                stable_since = now
            elif now - stable_since >= STABLE_QUIET:
                log.info(f"  {tag} 已稳定 (大小 {st.st_size / 1024:.0f} KB)，继续")
                return
        else:
            last_sig = sig
            stable_since = now
        time.sleep(STABLE_POLL)

    log.warning(f"  {tag} 等待稳定超时 ({STABLE_TIMEOUT}s)，按当前状态继续")


def wait_sources_stable():
    """跑更新前统一等待三个源文件写完，规避"脚本跑在下载/导出完成之前"的竞态。"""
    watch = []
    report = _latest_daily_report()
    if report:
        watch.append(("机构行为日报", report))
    if os.path.exists(FICC_EXCEL):
        watch.append(("FICC现券Excel", FICC_EXCEL))
    if os.path.exists(CURVE_EXCEL):
        watch.append(("FICC曲线Excel", CURVE_EXCEL))
    repo_report = _latest_repo_report()
    if repo_report:
        watch.append(("质押式回购日报", repo_report))

    for tag, path in watch:
        try:
            _wait_file_stable(tag, path)
        except Exception as e:
            log.warning(f"  等待 {tag} 稳定时出错（忽略）: {e}")


def run_user_preprocess():
    """运行用户的预处理脚本，从原始日报生成 bond_data.xlsx"""
    if not os.path.exists(USER_PREPROCESS_SCRIPT):
        log.warning(f"用户预处理脚本不存在: {USER_PREPROCESS_SCRIPT}")
        return False
    if not os.path.exists(PYTHON_EXE):
        log.warning(f"Python 解释器不存在: {PYTHON_EXE}")
        return False

    log.info(f"  运行用户预处理脚本: {os.path.basename(USER_PREPROCESS_SCRIPT)}")
    log.info(f"  工作目录: {USER_PREPROCESS_CWD}")
    try:
        result = subprocess.run(
            [PYTHON_EXE, USER_PREPROCESS_SCRIPT],
            cwd=USER_PREPROCESS_CWD,
            capture_output=True,
            text=True,
            timeout=300,  # 5 分钟超时
            encoding='utf-8',
            errors='replace',
        )
        if result.returncode == 0:
            log.info("  用户预处理脚本执行成功")
            # 打印最后几行输出
            if result.stdout:
                lines = result.stdout.strip().split('\n')
                for line in lines[-5:]:
                    log.info(f"    [用户脚本] {line}")
            return True
        else:
            log.error(f"  用户预处理脚本失败 (返回码 {result.returncode})")
            if result.stderr:
                log.error(f"  错误输出: {result.stderr[-2000:]}")
            return False
    except subprocess.TimeoutExpired:
        log.error("  用户预处理脚本超时（5分钟）")
        return False
    except Exception as e:
        log.exception(f"  运行用户预处理脚本异常: {e}")
        return False


def write_data_version():
    """生成 data_version.json：列出各数据文件的 last_updated + 字节数。
    前端先拉这个几 KB 的小文件与本地缓存比对，未变更就不重复下载大 JSON。"""
    files = {}
    for name in DATA_FILES_FOR_VERSION:
        p = os.path.join(SCRIPT_DIR, name)
        if not os.path.exists(p):
            continue
        stamp = ""
        try:
            with open(p, 'r', encoding='utf-8') as f:
                head = f.read(4096)
            m = re.search(r'"last_updated"\s*:\s*"([^"]+)"', head)
            if m:
                stamp = m.group(1)
        except Exception:
            pass
        if not stamp:  # 取不到 meta 里的 last_updated 就用 mtime 兜底
            stamp = datetime.fromtimestamp(os.path.getmtime(p)).strftime("%Y-%m-%d %H:%M:%S")
        files[name] = {"last_updated": stamp, "size": os.path.getsize(p)}
    out = {
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "files": files,
    }
    jsonio.write_json_skip_unchanged(VERSION_OUTPUT, out, log)
    log.info(f"数据版本清单已更新: data_version.json（{len(files)} 个文件）")


def main():
    log.info("=" * 50)
    log.info("每日数据更新任务启动")

    # 先等源文件写完（自动化 9:15 触发，用户下载/导出时间有波动，见 STABLE_* 常量注释）
    try:
        wait_sources_stable()
    except Exception as e:
        log.warning(f"源文件稳定性等待异常（不阻断更新）: {e}")

    ok0 = True
    try:
        log.info("[0/5] 运行用户预处理脚本 (现券数据处理_2026.py)")
        ok0 = run_user_preprocess()
    except Exception as e:
        log.exception(f"用户预处理脚本异常: {e}")
        ok0 = False

    ok1 = True
    try:
        log.info("[1/5] 机构行为数据 (bond_data.xlsx)")
        ok1 = update_bond_trading_data()
    except Exception as e:
        log.exception(f"机构行为数据处理失败: {e}")
        ok1 = False

    ok2 = True
    try:
        log.info("[2/5] FICC 现券收益率 (FICC原始数据（现券）.xlsx)")
        ok2 = update_ficc_yield_data()
    except Exception as e:
        log.exception(f"FICC 数据处理失败: {e}")
        ok2 = False

    ok3 = True
    try:
        log.info("[3/5] 收益率曲线 (FICC原始数据（衍生品、收益率曲线）.xlsx)")
        ok3 = update_yield_curve_data()
    except Exception as e:
        log.exception(f"收益率曲线数据处理失败: {e}")
        ok3 = False

    ok4 = True
    try:
        log.info("[4/5] 增量更新合并数据 (追加新日期)")
        ok4 = update_merged_data()
    except Exception as e:
        log.exception(f"合并数据更新失败: {e}")
        ok4 = False

    ok5 = True
    try:
        log.info("[5/5] 因子数据 (依赖合并数据)")
        ok5 = update_factor_data()
    except Exception as e:
        log.exception(f"因子数据处理失败: {e}")
        ok5 = False

    ok6 = True
    try:
        log.info("[6/6] 曲线偏离度 (依赖现券+曲线数据)")
        import curve_deviation
        curve_deviation.main()
    except Exception as e:
        log.exception(f"曲线偏离度处理失败: {e}")
        ok6 = False

    ok7 = True
    try:
        log.info("[7/9] 沪深300 HV20/40/60 波动率数据")
        import update_hs300_volatility
        ok7 = update_hs300_volatility.main()
    except Exception as e:
        log.warning(f"沪深300波动率更新失败，保留现有数据: {e}")
        ok7 = False

    ok8 = True
    try:
        log.info("[8/9] 质押式回购数据 (repo_trading_data.json)")
        import repo_data_update
        ok8 = repo_data_update.main()
    except Exception as e:
        log.warning(f"质押式回购数据更新失败，保留现有数据: {e}")
        ok8 = False

    ok9 = True
    try:
        log.info("[9/9] 股债相关性数据 (stock_bond_data.json)")
        import stock_bond_update
        ok9 = stock_bond_update.main()
    except Exception as e:
        log.warning(f"股债相关性数据更新失败，保留现有数据: {e}")
        ok9 = False

    # ---- 因子层（L1 因子库 / L2 因子体检）----
    # 2026-09-28 起**默认都不跑**：日常更新只要「机构行为 / 质押式回购 / 现券 / 收益率曲线 /
    # 个券 / 偏离度」这些行情数据，因子层是研究性质、且体检很慢（802 条×3 形态×6 目标×周期
    # ≈ 5 万套、约 5 分钟），没必要每天占时间。
    # 需要时临时打开（不用改代码）：
    #     FICC_UPDATE_LIBRARY=1 python daily_update.py      # 因子库（约 5 秒）
    #     FICC_UPDATE_CHECKUP=1 python daily_update.py      # 因子体检（约 5 分钟，仅周一生效）
    RUN_LIBRARY = os.environ.get("FICC_UPDATE_LIBRARY", "0") == "1"
    RUN_CHECKUP = os.environ.get("FICC_UPDATE_CHECKUP", "0") == "1"

    ok10, st10 = True, "跳过"
    if not RUN_LIBRARY:
        log.info("[10/12] 因子库原始序列池：跳过（研究性质，按需手动跑 prepare_factor_library.py）")
    else:
        try:
            log.info("[10/12] 因子库原始序列池 (factor_library.json)")
            import prepare_factor_library
            prepare_factor_library.main()
            st10 = "成功"
        except Exception as e:
            log.warning(f"因子库生成失败，保留现有数据: {e}")
            ok10, st10 = False, "保留旧数据"

    ok11, st11 = True, "跳过"
    if not RUN_CHECKUP:
        log.info("[11/12] 因子体检：跳过（研究性质，按需手动跑 prepare_factor_checkup.py）")
    else:
        try:
            import datetime as _dt
            if _dt.datetime.now().weekday() != 0:
                log.info("[11/12] 因子体检：非周一，跳过（每周一全量重算）")
            else:
                log.info("[11/12] 因子体检 (factor_checkup.json + checkup_b/)")
                import prepare_factor_checkup
                prepare_factor_checkup.main()
                st11 = "成功"
        except Exception as e:
            log.warning(f"因子体检生成失败，保留现有数据: {e}")
            ok11, st11 = False, "保留旧数据"

    # 策略研究页按需刷新。其因子名单固定，沿用最近一次因子体检的筛选统计。
    RUN_STRATEGY = os.environ.get("FICC_UPDATE_STRATEGY", "0") == "1"
    ok12, st12 = True, "跳过"
    if RUN_STRATEGY:
        try:
            log.info("[12/12] 多因子时序策略研究 (strategy_model.json)")
            import prepare_strategy_model
            prepare_strategy_model.main()
            st12 = "成功"
        except Exception as e:
            log.warning(f"策略研究更新失败，保留现有数据: {e}")
            ok12, st12 = False, "保留旧数据"

    log.info("=" * 50)
    log.info(f"完成: 预处理={'成功' if ok0 else '失败'}, "
             f"机构行为={'成功' if ok1 else '失败'}, "
             f"FICC={'成功' if ok2 else '失败'}, "
             f"曲线={'成功' if ok3 else '失败'}, "
             f"合并={'成功' if ok4 else '失败'}, "
             f"因子={'成功' if ok5 else '失败'}, "
             f"偏离度={'成功' if ok6 else '失败'}, "
             f"沪深300波动率={'成功' if ok7 else '保留旧数据'}, "
             f"质押式回购={'成功' if ok8 else '保留旧数据'}, "
             f"股债相关性={'成功' if ok9 else '保留旧数据'}, "
             f"因子库={st10}, "
             f"因子体检={st11}, "
             f"策略研究={st12}")

    # 更新数据版本清单（前端据此跳过未变更文件的下载）
    try:
        write_data_version()
    except Exception as e:
        log.warning(f"data_version.json 生成失败（不影响数据）: {e}")

    # push 到 GitHub（唯一远程；gitee/gitcode 已于 2026-08-06 废弃，不再同步）
    if ok1 or ok2 or ok3 or ok5 or ok7 or ok8 or ok9 or ok10 or ok11 or ok12:
        if os.environ.get("FICC_SKIP_PUSH") == "1":
            log.info("FICC_SKIP_PUSH=1，跳过推送（数据已在本地生成）")
        else:
            try:
                log.info("推送数据到远程仓库...")
                git_push_data()
            except Exception as e:
                log.warning(f"Git push 失败（不影响本地数据）: {e}")

    return ok0 and ok1 and ok2 and ok3 and ok4 and ok5 and ok6


def _git_env():
    env = os.environ.copy()
    env['GIT_TERMINAL_PROMPT'] = '0'
    # 确保 SSH 使用正确的密钥
    env['GIT_SSH_COMMAND'] = 'ssh -o StrictHostKeyChecking=no -i ~/.ssh/id_ed25519'
    return env


def sync_with_remote(repo_dir, remote='github', branch='main', log=log):
    """推送前先与远程对齐，返回 True 表示可以继续 add/commit/push。

    背景：家里的电脑会改页面并 push，本脚本在这台机器上每天跑数据更新，两边互不通信。
    若只 push 不 pull，远程领先时 push 会被拒 —— 表现为"数据更新看着跑完了，线上却一直没变"。

    三条路径：
      落后 → merge --ff-only 快进（不产生合并节点，不动本地已有 commit）
      分叉 → 返回 False 跳过推送，交给人工（绝不自动 merge/rebase）
      一致 → 什么都不做

    ff-only 唯一的失败原因是"本地有未提交、且远程正好也改到同一文件的改动"。
    此时宁可跳过这次推送。数据文件已在本地写好，第二天会自动补上，不会丢。
    """
    env = _git_env()

    def run_git(*args):
        try:
            r = subprocess.run(['git'] + list(args), cwd=repo_dir,
                               capture_output=True, text=True, env=env, timeout=120)
            if r.returncode != 0:
                log.warning(f"  git {args[0]} 返回码 {r.returncode}: {(r.stderr or '')[:200]}")
            return r.returncode == 0
        except subprocess.TimeoutExpired:
            log.warning(f"  git {args[0]} 超时")
            return False

    def git_out(*args):
        try:
            r = subprocess.run(['git'] + list(args), cwd=repo_dir,
                               capture_output=True, text=True, env=env, timeout=120)
            return (r.returncode == 0), (r.stdout or '').strip()
        except subprocess.TimeoutExpired:
            log.warning(f"  git {args[0]} 超时")
            return False, ''

    for attempt in range(2):
        ok_fetch, _ = git_out('fetch', remote, branch)
        if not ok_fetch:
            log.error(f"  git fetch {remote} 失败，跳过本次推送（数据已在本地生成，明天会自动补）")
            return False
        ok_head, head = git_out('rev-parse', 'HEAD')
        ok_base, mbase = git_out('merge-base', 'HEAD', 'FETCH_HEAD')
        if not (ok_head and ok_base and head and mbase):
            log.error("  本地与远程无法比对，跳过本次推送")
            return False
        ok_bh, behind_s = git_out('rev-list', '--count', f'{head}..FETCH_HEAD')
        ok_ah, ahead_s = git_out('rev-list', '--count', f'FETCH_HEAD..{head}')
        try:
            behind_n = int(behind_s or 0)
            ahead_n = int(ahead_s or 0)
        except ValueError:
            log.error("  无法解析远程差异，跳过本次推送")
            return False

        if behind_n == 0:
            if ahead_n > 0:
                log.info(f"  本地领先远程 {ahead_n} 个提交（此前推送可能被跳过），继续推送")
            else:
                log.info("  与远程一致")
            return True

        if ahead_n > 0:
            log.error(f"  本地与远程分叉（本地领先 {ahead_n} / 落后 {behind_n}），需人工处理")
            log.error("  跳过本次推送：数据已在本地生成，请先确认两边的改动再合并")
            return False

        log.info(f"  本地落后远程 {behind_n} 个提交（远程有新改动），先快进")
        if run_git('merge', '--ff-only', 'FETCH_HEAD'):
            log.info("  已快进到远程最新")
            return True

        log.warning("  快进失败，通常是本地有未提交、且远程正好也改到同一文件的改动")
        if attempt == 0:
            log.warning("  重试一次（远程在此期间可能又有新提交）")
        else:
            log.error("  跳过本次推送：请先处理本地未提交的改动")
            return False
    return False


def git_push_data():
    """commit 并 push 更新的 JSON 数据 + HTML 网页到 GitHub（唯一远程；gitee/gitcode 已废弃）"""
    repo_dir = Path(SCRIPT_DIR)
    today_str = datetime.now().strftime("%Y-%m-%d")

    env = os.environ.copy()
    env['GIT_TERMINAL_PROMPT'] = '0'
    # 确保 SSH 使用正确的密钥
    env['GIT_SSH_COMMAND'] = 'ssh -o StrictHostKeyChecking=no -i ~/.ssh/id_ed25519'

    def run_git(*args):
        try:
            result = subprocess.run(
                ['git'] + list(args),
                cwd=repo_dir,
                capture_output=True,
                text=True,
                env=env,
                timeout=120,
            )
            if result.returncode != 0:
                log.warning(f"  git {args[0]} 返回码 {result.returncode}: {result.stderr[:200]}")
            return result.returncode == 0
        except subprocess.TimeoutExpired:
            log.warning(f"  git {args[0]} 超时")
            return False

    # 推送前先与远程对齐（家里的电脑可能改过页面）
    if not sync_with_remote(repo_dir):
        log.error("  未能与远程对齐，跳过本次推送")
        return False

    # add JSON 数据文件
    json_files = [
        'bond_trading_data.json',
        'bond_yield_data.json',
        'yield_curve_data.json',
        'factor_data.json',
        'curve_deviation.json',
        'hs300_volatility_data.json',
        'repo_trading_data.json',
        'stock_bond_data.json',
        'factor_library.json',
        'factor_checkup.json',
        'strategy_model.json',
        'omo_policy_7d.json',
        'checkup_b',          # 体检分片目录（18 数据 + 18 详情，整体 add）
        'data_version.json',
    ]
    for f in json_files:
        run_git('add', f)

    # add HTML 网页文件（网页代码改动时同步推送）
    html_files = [
        'index.html',
        'bond_trading_dashboard.html',
        'bond_spread_dashboard.html',
        'yield_curve_dashboard.html',
        'factor_dashboard.html',
        'factor_library.html',
        'prepare_factor_library.py',
        'factor_checkup.html',
        'prepare_factor_checkup.py',
        'strategy_model.html',
        'prepare_strategy_model.py',
        'backtest_dashboard.html',
        'bond_curve_deviation.html',
        'hs300_rolling_mdd.html',
        'hs300_put_extra_dd.html',
        'hs300_bs_pricer.html',
        'hs300_volatility_dist.html',
        'hs300_volatility_dist.js',
        'repo_data_update.py',
        'stock_bond_update.py',
        'preview.py',
        'sync_check.py',
        'stock_bond_correlation.html',
    ]
    for f in html_files:
        if (repo_dir / f).exists():
            run_git('add', f)

    # 检查是否有变化
    result = subprocess.run(
        ['git', 'diff', '--cached', '--quiet'],
        cwd=repo_dir, capture_output=True, text=True, env=env,
    )
    if result.returncode == 0:
        log.info("  无数据变化，跳过 push")
        return

    # commit
    if not run_git('commit', '-m', f'data: {today_str} 每日数据更新'):
        log.warning("  commit 失败")
        return

    # push 到 GitHub
    log.info("  推送到 GitHub...")
    if run_git('push', 'github', 'main'):
        log.info("  GitHub 推送成功")
    else:
        log.warning("  GitHub 推送失败")


if __name__ == "__main__":
    success = main()
    sys.exit(0 if success else 1)
