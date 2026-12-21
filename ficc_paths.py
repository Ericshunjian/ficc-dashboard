# -*- coding: utf-8 -*-
"""FICC 路径配置统一入口。

换电脑迁移时，**只需修改本目录的 ficc_config.json**（或设置环境变量），
无需改动任何 .py 代码。所有数据脚本（daily_update.py / prepare_*.py /
repo_data_update.py / scripts/preprocess_bond_data.py）都从这里取路径。

四个根配置项（ficc_config.json）：
  docs_work_dir   文档工作根目录，其下应有「现券交易」「质押式回购」两个子目录
  wind_curve_dir  Wind 导出目录，其下应有 FICC原始数据（现券）.xlsx 等两个 Excel
  python_exe      Python 解释器完整路径（用于子进程调用预处理脚本）
  year            数据年份；省略/null 时自动取当前年份（决定「{year}年交易」「{year}年」子目录）

覆盖优先级：环境变量 > ficc_config.json > 本文件默认值（= 办公室本机当前路径）。

环境变量：
  根配置：FICC_DOCS_WORK_DIR / FICC_WIND_CURVE_DIR / FICC_PYTHON_EXE / FICC_YEAR
  派生路径（高级，测试或临时重定向用）：
    FICC_BOND_DATA_EXCEL / FICC_OLD_BOND_DATA_EXCEL / FICC_FICC_EXCEL /
    FICC_CURVE_EXCEL / FICC_REPO_BASE / FICC_USER_PREPROCESS_SCRIPT /
    FICC_USER_PREPROCESS_CWD
"""
import json
import os
import sys
from datetime import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_CONFIG_PATH = os.path.join(SCRIPT_DIR, "ficc_config.json")

# 默认值 = 办公室本机当前路径。换机后用 ficc_config.json 覆盖，本文件无需改动。
_DEFAULTS = {
    "docs_work_dir": r"C:\Users\lihaoran\Documents\工作",
    "wind_curve_dir": r"D:\工作1\研究课题\收益率曲线",
    "python_exe": r"C:\Users\lihaoran\AppData\Local\Programs\Python\Python313\python.exe",
    "tl_ohlc_file": None,  # None → 当前用户桌面 TL.CFE.xlsx（Wind 导出的 TL 主连 OHLC）
    "year": None,  # None → 自动取当前年份
}

_ENV_ROOT = {
    "docs_work_dir": "FICC_DOCS_WORK_DIR",
    "wind_curve_dir": "FICC_WIND_CURVE_DIR",
    "python_exe": "FICC_PYTHON_EXE",
    "tl_ohlc_file": "FICC_TL_OHLC_FILE",
    "year": "FICC_YEAR",
}


def _load_config():
    cfg = dict(_DEFAULTS)
    if os.path.isfile(_CONFIG_PATH):
        try:
            with open(_CONFIG_PATH, encoding="utf-8") as f:
                user = json.load(f)
            for k in _DEFAULTS:
                if k in user and user[k] not in (None, ""):
                    cfg[k] = user[k]
        except Exception as e:  # 配置损坏不致命，回退默认并提示
            print(f"[ficc_paths] 警告：ficc_config.json 读取失败（{e}），回退默认值/环境变量",
                  file=sys.stderr)
    for key, env_name in _ENV_ROOT.items():
        v = os.environ.get(env_name)
        if v:
            cfg[key] = v
    return cfg


_CFG = _load_config()

DOCS_WORK_DIR = _CFG["docs_work_dir"]
WIND_CURVE_DIR = _CFG["wind_curve_dir"]
PYTHON_EXE = _CFG["python_exe"]
YEAR = int(_CFG["year"]) if _CFG["year"] else datetime.now().year


def _ov(name, current):
    """派生路径的环境变量覆盖。"""
    return os.environ.get("FICC_" + name, current)


# ── 现券交易（机构行为）──
BOND_TRADING_DIR = os.path.join(DOCS_WORK_DIR, "现券交易")
BOND_DATA_EXCEL = _ov("BOND_DATA_EXCEL", os.path.join(BOND_TRADING_DIR, "bond_data.xlsx"))
OLD_BOND_DATA_EXCEL = _ov("OLD_BOND_DATA_EXCEL",
                          os.path.join(BOND_TRADING_DIR, "bond_data_备份截至2025年.xlsx"))
USER_PREPROCESS_CWD = _ov("USER_PREPROCESS_CWD",
                          os.path.join(BOND_TRADING_DIR, f"{YEAR}年交易"))

# 预处理脚本：优先用仓库内 scripts/preprocess_bond_data.py（随仓库迁移，不丢）；
# 不存在时回退 Documents 旧路径「现券数据处理_{year}.py」。
_REPO_PREPROCESS = os.path.join(SCRIPT_DIR, "scripts", "preprocess_bond_data.py")
USER_PREPROCESS_SCRIPT = _ov(
    "USER_PREPROCESS_SCRIPT",
    _REPO_PREPROCESS if os.path.isfile(_REPO_PREPROCESS)
    else os.path.join(USER_PREPROCESS_CWD, f"现券数据处理_{YEAR}.py"),
)

# ── 质押式回购 ──
REPO_BASE = _ov("REPO_BASE", os.path.join(DOCS_WORK_DIR, "质押式回购"))

# ── Wind 导出（现券收益率 + 收益率曲线）──
FICC_EXCEL = _ov("FICC_EXCEL", os.path.join(WIND_CURVE_DIR, "FICC原始数据（现券）.xlsx"))
CURVE_EXCEL = _ov("CURVE_EXCEL",
                  os.path.join(WIND_CURVE_DIR, "FICC原始数据（衍生品、收益率曲线）.xlsx"))

# ── TL 主连 OHLC（Wind 导出，构造技术指标因子用；换机时放到桌面或改配置）──
TL_OHLC_FILE = _CFG["tl_ohlc_file"] or os.path.join(
    os.path.expanduser("~"), "Desktop", "TL.CFE.xlsx")


def describe():
    """返回当前生效的全部路径（新机自检用）。"""
    return {
        "config_file": _CONFIG_PATH + ("（存在）" if os.path.isfile(_CONFIG_PATH) else "（不存在，用默认值）"),
        "year": YEAR,
        "docs_work_dir": DOCS_WORK_DIR,
        "wind_curve_dir": WIND_CURVE_DIR,
        "python_exe": PYTHON_EXE,
        "BOND_DATA_EXCEL": BOND_DATA_EXCEL,
        "OLD_BOND_DATA_EXCEL": OLD_BOND_DATA_EXCEL,
        "USER_PREPROCESS_SCRIPT": USER_PREPROCESS_SCRIPT,
        "USER_PREPROCESS_CWD": USER_PREPROCESS_CWD,
        "REPO_BASE": REPO_BASE,
        "FICC_EXCEL": FICC_EXCEL,
        "CURVE_EXCEL": CURVE_EXCEL,
        "TL_OHLC_FILE": TL_OHLC_FILE,
    }


def check_paths():
    """自检：返回 [(名称, 路径, 是否存在)]，供新机迁移后逐项核对。"""
    items = describe()
    rows = []
    for name in ("BOND_DATA_EXCEL", "OLD_BOND_DATA_EXCEL", "USER_PREPROCESS_SCRIPT",
                 "USER_PREPROCESS_CWD", "REPO_BASE", "FICC_EXCEL", "CURVE_EXCEL",
                 "TL_OHLC_FILE", "python_exe"):
        p = items[name]
        rows.append((name, p, os.path.exists(p)))
    return rows


if __name__ == "__main__":
    print("FICC 路径自检：")
    for name, p, ok in check_paths():
        print(f"  [{'OK' if ok else '缺失'}] {name}: {p}")
