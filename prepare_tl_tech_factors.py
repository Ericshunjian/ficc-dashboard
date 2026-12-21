# -*- coding: utf-8 -*-
"""构造 TL（30年国债期货主连）技术指标因子池。

数据源：Wind 导出的 TL.CFE.xlsx（OHLC + 成交额/成交量），路径由 ficc_paths.TL_OHLC_FILE
给出，可用环境变量 FICC_TL_OHLC_FILE 覆盖；缺省为当前用户桌面 TL.CFE.xlsx。

输出：tl_tech_factors.json
  - dates：TL 有效交易日（YYYY-MM-DD，升序）
  - ohlc：原始 OHLC + 量额快照（保证换机/无 Wind 文件时也能复现因子）
  - factors：[{name, cls, op, n, unit, i0, v}]，与 factor_library.json 的压缩格式一致
             （末值 = dates[i0 + len(v) - 1]，缺失写 null）

★ 无前视纪律：所有因子在 t 日只使用 t 及之前的信息；滚动窗口严格 min_periods=窗口，
  KDJ/RSI/MACD 等递推量只用 t-1 的递推状态。因子**不在此处滞后**，
  LAG=1 由下游体检/信号流水线统一施加（与 prepare_factor_checkup.py 一致）。

★ 独立文件：不并入 factor_library.json，避免触发 3T-TL 信号链的冻结系数 hash 校验。
"""
import json
import os
import sys

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import ficc_paths  # noqa: E402

OUTPUT = os.path.join(ROOT, "tl_tech_factors.json")
OHLC_FILE = os.environ.get("FICC_TL_OHLC_FILE", getattr(ficc_paths, "TL_OHLC_FILE", None))


# ---------------- 基础工具 ----------------
def _sma(a, n):
    return pd.Series(a).rolling(n, min_periods=n).mean().to_numpy()


def _std(a, n):
    return pd.Series(a).rolling(n, min_periods=n).std(ddof=0).to_numpy()


def _rmax(a, n):
    return pd.Series(a).rolling(n, min_periods=n).max().to_numpy()


def _rmin(a, n):
    return pd.Series(a).rolling(n, min_periods=n).min().to_numpy()


def _lag(a, k=1):
    out = np.full(len(a), np.nan)
    if len(a) > k:
        out[k:] = a[:-k]
    return out


def _diff(a, k):
    out = np.full(len(a), np.nan)
    if len(a) > k:
        out[k:] = a[k:] - a[:-k]
    return out


def _ema(a, span):
    return pd.Series(a).ewm(span=span, adjust=False, min_periods=span).mean().to_numpy()


def _safe_div(a, b):
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(np.isfinite(b) & (np.abs(b) > 1e-12), a / b, np.nan)


def _pack(v, name, cls, op, n, unit):
    """压缩成 i0 + v（与 factor_library 一致）。"""
    v = np.asarray(v, dtype=float)
    idx = np.flatnonzero(np.isfinite(v))
    if len(idx) == 0:
        return None
    i0, i1 = int(idx[0]), int(idx[-1])
    arr = v[i0:i1 + 1]
    return {
        "name": name, "cls": cls, "op": op, "n": n, "unit": unit,
        "i0": i0,
        "v": [None if not np.isfinite(x) else round(float(x), 6) for x in arr],
    }


# ---------------- 数据装载 ----------------
def load_ohlc():
    if not OHLC_FILE or not os.path.isfile(OHLC_FILE):
        raise FileNotFoundError(f"TL OHLC 文件不存在：{OHLC_FILE}")
    df = pd.read_excel(OHLC_FILE, sheet_name="file")
    need = ["日期", "开盘价(元)", "最高价(元)", "最低价(元)", "收盘价(元)", "成交额(百万)", "成交量(股)"]
    miss = [c for c in need if c not in df.columns]
    if miss:
        raise ValueError(f"TL.CFE.xlsx 缺列：{miss}")
    df = df[need].copy()
    df["日期"] = pd.to_datetime(df["日期"], errors="coerce")
    df = df.dropna(subset=["日期", "收盘价(元)"]).sort_values("日期").drop_duplicates("日期")
    df = df.reset_index(drop=True)
    for c in need[1:]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    o = df["开盘价(元)"].to_numpy(float)
    h = df["最高价(元)"].to_numpy(float)
    l = df["最低价(元)"].to_numpy(float)
    c = df["收盘价(元)"].to_numpy(float)
    amt = df["成交额(百万)"].to_numpy(float)
    vol = df["成交量(股)"].to_numpy(float)
    dates = [d.strftime("%Y-%m-%d") for d in df["日期"]]
    return dates, dict(o=o, h=h, l=l, c=c, amt=amt, vol=vol)


# ---------------- 因子构造 ----------------
def build_factors(x):
    o, h, l, c = x["o"], x["h"], x["l"], x["c"]
    vol, amt = x["vol"], x["amt"]
    N = len(c)
    F = []

    def add(v, name, cls, op, n, unit):
        p = _pack(v, name, cls, op, n, unit)
        if p is not None:
            F.append(p)

    # ===== 1. 用户点名：KDJ(14,3,3) =====
    hh14, ll14 = _rmax(h, 14), _rmin(l, 14)
    rsv = _safe_div((c - ll14) * 100.0, hh14 - ll14)
    K = np.full(N, np.nan)
    D = np.full(N, np.nan)
    kp, dp = 50.0, 50.0
    for t in range(N):
        if np.isfinite(rsv[t]):
            kp = (2.0 * kp + rsv[t]) / 3.0
            dp = (2.0 * dp + kp) / 3.0
            K[t], D[t] = kp, dp
    J = 3.0 * K - 2.0 * D
    add(rsv, "TL技术·RSV14", "摆动·KDJ", "rsv", 14, "%")
    add(K, "TL技术·KDJ_K(14,3,3)", "摆动·KDJ", "kdj_k", 14, "%")
    add(D, "TL技术·KDJ_D(14,3,3)", "摆动·KDJ", "kdj_d", 14, "%")
    add(J, "TL技术·KDJ_J(14,3,3)", "摆动·KDJ", "kdj_j", 14, "%")
    add(K - D, "TL技术·KDJ_K−D", "摆动·KDJ", "kdj_kd", 14, "%")
    add(_diff(J, 5), "TL技术·KDJ_J五日变化", "摆动·KDJ", "kdj_j_d5", 14, "%")

    # ===== 2. 用户点名：MA5 / MA20 / MA60 及价差 =====
    ma5, ma20, ma60 = _sma(c, 5), _sma(c, 20), _sma(c, 60)
    add(ma5, "TL技术·MA5", "均线·趋势", "ma", 5, "点")
    add(ma20, "TL技术·MA20", "均线·趋势", "ma", 20, "点")
    add(ma60, "TL技术·MA60", "均线·趋势", "ma", 60, "点")
    add(ma20 - ma60, "TL技术·MA20−MA60", "均线·趋势", "ma_gap", 60, "点")
    add(ma5 - ma20, "TL技术·MA5−MA20", "均线·趋势", "ma_gap", 20, "点")
    # 归一化版本（消除价格水平漂移，便于跨期比较）
    add(_safe_div((ma20 - ma60) * 100.0, c), "TL技术·(MA20−MA60)/C", "均线·趋势", "ma_gap_pct", 60, "%")
    add(_safe_div((ma5 - ma20) * 100.0, c), "TL技术·(MA5−MA20)/C", "均线·趋势", "ma_gap_pct", 20, "%")
    add(_safe_div((c - ma20) * 100.0, c), "TL技术·收盘偏离MA20", "均线·趋势", "ma_dev", 20, "%")
    add(_safe_div((c - ma60) * 100.0, c), "TL技术·收盘偏离MA60", "均线·趋势", "ma_dev", 60, "%")
    add(_diff(ma5, 5), "TL技术·MA5斜率5", "均线·趋势", "ma_slope", 5, "点")
    add(_diff(ma20, 5), "TL技术·MA20斜率5", "均线·趋势", "ma_slope", 20, "点")
    add(_diff(ma60, 20), "TL技术·MA60斜率20", "均线·趋势", "ma_slope", 60, "点")
    add(ma10 := _sma(c, 10), "TL技术·MA10", "均线·趋势", "ma", 10, "点")
    add(_sma(c, 120), "TL技术·MA120", "均线·趋势", "ma", 120, "点")
    add((ma5 > ma20).astype(float) * (ma20 > ma60).astype(float),
        "TL技术·均线多头排列", "均线·趋势", "ma_align", 60, "0/1")

    # ===== 3. 动量 / 变动率 =====
    for n in (1, 5, 10, 20, 60):
        add(_diff(c, n), f"TL技术·动量N{n}（点数）", "动量·速率", "roc_pts", n, "点")
    for n in (5, 20, 60):
        add(_safe_div(_diff(c, n) * 100.0, _lag(c, n)), f"TL技术·收益率N{n}", "动量·速率", "roc_pct", n, "%")
    # 收盘价在过去 60 日的经验分位（滚动，无前视）
    pct60 = np.full(N, np.nan)
    for t in range(59, N):
        w = c[t - 59:t + 1]
        if np.isfinite(w).all():
            pct60[t] = (np.sum(w < c[t]) + 0.5 * np.sum(w == c[t])) / len(w) * 100.0
    add(pct60, "TL技术·收盘60日分位", "动量·速率", "roll_pct", 60, "%")
    add(_sma(np.sign(_diff(c, 1)), 5) * 50 + 50, "TL技术·5日上涨天数占比", "动量·速率", "up_days", 5, "%")

    # ===== 4. 摆动指标 =====
    chg = _diff(c, 1)
    for n in (6, 14):
        up = _sma(np.where(chg > 0, chg, 0.0), n)
        dn = _sma(np.where(chg < 0, -chg, 0.0), n)
        add(_safe_div(up * 100.0, up + dn), f"TL技术·RSI{n}", "摆动·强弱", "rsi", n, "%")
    hh20, ll20 = _rmax(h, 20), _rmin(l, 20)
    add(_safe_div((c - ll20) * 100.0, hh20 - ll20), "TL技术·随机指标%K20", "摆动·强弱", "stoch_k", 20, "%")
    add(_safe_div((hh14 - c) * 100.0, hh14 - ll14), "TL技术·威廉指标W%R14", "摆动·强弱", "willr", 14, "%")
    dif = _ema(c, 12) - _ema(c, 26)
    dea = _ema(dif, 9)
    add(dif, "TL技术·MACD_DIF", "摆动·MACD", "macd_dif", 26, "点")
    add(dea, "TL技术·MACD_DEA", "摆动·MACD", "macd_dea", 26, "点")
    add(2.0 * (dif - dea), "TL技术·MACD柱", "摆动·MACD", "macd_hist", 26, "点")

    # ===== 5. 波动 / 区间 / 位置 =====
    tr = np.maximum.reduce([h - l, np.abs(h - _lag(c)), np.abs(l - _lag(c))])
    atr14 = _sma(tr, 14)
    add(atr14, "TL技术·ATR14", "波动·区间", "atr", 14, "点")
    add(_safe_div(atr14 * 100.0, c), "TL技术·ATR14/C", "波动·区间", "atr_pct", 14, "%")
    sd20 = _std(c, 20)
    upper, lower = ma20 + 2 * sd20, ma20 - 2 * sd20
    add(_safe_div((c - lower) * 100.0, upper - lower), "TL技术·布林位置20", "波动·区间", "boll_pos", 20, "%")
    add(_safe_div((upper - lower) * 100.0, c), "TL技术·布林带宽20", "波动·区间", "boll_width", 20, "%")
    add(_std(chg, 20), "TL技术·20日波动率", "波动·区间", "hv", 20, "点")
    add(_safe_div((c - hh20) * 100.0, c), "TL技术·距20日高点", "波动·区间", "hh_dist", 20, "%")
    add(_safe_div((c - ll20) * 100.0, c), "TL技术·距20日低点", "波动·区间", "ll_dist", 20, "%")
    add(_safe_div((h - l) * 100.0, c), "TL技术·日内振幅", "波动·区间", "range", 1, "%")

    # ===== 6. 量能 =====
    v5, v20 = _sma(vol, 5), _sma(vol, 20)
    a5, a20 = _sma(amt, 5), _sma(amt, 20)
    add(_safe_div(v5, v20), "TL技术·量比5/20", "量能", "vol_ratio", 20, "倍")
    add(_safe_div(a5, a20), "TL技术·额比5/20", "量能", "amt_ratio", 20, "倍")
    add(_safe_div(_diff(vol, 5) * 100.0, _lag(vol, 5)), "TL技术·成交量5日变化", "量能", "vol_chg", 5, "%")
    add(_safe_div((c - o) * 100.0, c), "TL技术·日内实体", "量能", "body", 1, "%")

    return F


def main():
    dates, x = load_ohlc()
    factors = build_factors(x)
    payload = {
        "meta": {
            "generated": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
            "source": OHLC_FILE,
            "source_sheet": "file",
            "date_range": [dates[0], dates[-1]],
            "n_dates": len(dates),
            "n_factors": len(factors),
            "symbol": "TL.CFE（CFFEX 30年期国债期货主连）",
            "price_unit": "点（Wind 主连收盘价，与 yield_curve_data.json 的 TL主力 同源，corr=1.0）",
            "format": "i0 + v 压缩；末值 = dates[i0+len(v)-1]；null = 缺失；与 factor_library.json 一致",
            "lookahead": "所有因子只用 t 及之前信息；不在此处滞后，LAG=1 由下游体检/信号统一施加",
            "independent": "独立文件，不并入 factor_library.json（避免触发 3T-TL 冻结系数 hash 校验）",
            "note": "用户点名构造：KDJ(14,3,3)、MA5/MA20/MA60、MA20−MA60、MA5−MA20；其余为常规扩展。",
        },
        "dates": dates,
        "ohlc": {k: [None if not np.isfinite(v) else round(float(v), 4) for v in arr]
                 for k, arr in x.items()},
        "factors": factors,
    }
    with open(OUTPUT, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    print(f"写出 {OUTPUT}")
    print(f"  日期 {dates[0]} ~ {dates[-1]}（{len(dates)} 天），因子 {len(factors)} 条")
    from collections import Counter
    for k, v in Counter(p["cls"] for p in factors).items():
        print(f"    {k}: {v}")
    return payload


if __name__ == "__main__":
    main()
