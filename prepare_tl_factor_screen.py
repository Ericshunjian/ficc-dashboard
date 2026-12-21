# -*- coding: utf-8 -*-
"""TL 日频纯做多策略：全库因子统一口径体检 + 综合筛选。

口径 100% 对齐 prepare_factor_checkup.py（直接 import 其常量与统计函数）：
  LAG=1（机构行为当日收盘后可得，下一期货交易日才能用）
  ic    = Spearman(因子, TL 未来 N 日价格变动)
  icir  = 滚动 60 日 Pearson IC 序列的 mean/std(ddof=1)
  五分组 = 因子形态值的滚动 250 日 Z-score，切点 ±0.8416/±0.2533（正态五等分），
           q1..q5 为各组未来 N 日平均收益（点），qd=q5-q1，qt=Q5-Q1 的 NW-t，mono=单调性
  t     = Newey-West t；ti/pind = 非重叠抽稀独立样本 t / p；p = 循环移位置换 p
  sig   = 块内按因子大类分层 BH-FDR（alpha=0.05），另要求 |IC|>=0.05
  形态  = raw / pct(MA10→60日百分位) / diff(5日差分)，只作用于因子，目标不做形态

与本仓原体检的唯一差别：
  目标由 3T−TL 等价差改为 **TL 单边未来 N 日价格变动（点）**，
  交易日投影由「有 T 主力价格」改为「有 TL 价格」（TL 2023-04-21 上市，样本 888 天）；
  因子池增加 tl_tech_factors.json 的 50 条技术指标（独立 group=tech）。

输出：
  tl_factor_screen.json  完整指标表（cols + rows，每行 = 形态×周期×因子）
  tl_factor_rank.json    raw/N=1 主口径综合排名 + 点名池 + 循环移位刻度
"""
import json
import os
import sys
import time
from collections import Counter, defaultdict

import numpy as np
from scipy.stats import rankdata

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import prepare_factor_checkup as ck  # noqa: E402  统一口径来源

SCREEN_OUT = os.path.join(ROOT, "tl_factor_screen.json")
RANK_OUT = os.path.join(ROOT, "tl_factor_rank.json")
TECH_PATH = os.path.join(ROOT, "tl_tech_factors.json")
LIB_PATH = ck.LIB_PATH

HORIZONS = [1, 5, 10, 20]       # TL 单边：主口径 N=1，其余作对照
LAG = ck.LAG                    # 1
MIN_OBS = ck.MIN_OBS            # 200
Z_WIN = ck.Z_WIN                # 250
ICIR_WIN = ck.ICIR_WIN          # 60
SIGNAL_Z = ck.SIGNAL_Z
TAIL_Z = ck.TAIL_Z
RECENT6 = ck.RECENT6
MIN_IC_STRONG = ck.MIN_IC_STRONG

# 用户点名的三家机构 × 20-30年（现券净买入，干净的方向性配置行为）
NOMINATED_INST = ("基金公司及产品", "保险公司", "证券公司")
NOMINATED_MAT = "20-30年"
NOMINATED_LABEL_HINT = ("基金", "保险", "券商")

COLS = ["form", "N", "g", "k", "label", "n", "ic", "icp", "icir", "t", "ti", "pind",
        "win", "wl", "ws", "pl", "tail", "q1", "q2", "q3", "q4", "q5", "qd", "qt",
        "mono", "turn", "p", "sig", "h6", "yr23", "yr24", "yr25", "yr26",
        "nominated"]


def _r(x, nd=6):
    return ck._r(x, nd)


# ---------------- 数据装载 ----------------
def load_all():
    with open(LIB_PATH, encoding="utf-8") as f:
        lib = json.load(f)
    with open(TECH_PATH, encoding="utf-8") as f:
        tech = json.load(f)
    lib_dates = lib["dates"]
    D = len(lib_dates)

    def expand(s):
        v = np.full(D, np.nan)
        i0, arr = s["i0"], np.asarray([np.nan if q is None else q for q in s["v"]], dtype=float)
        v[i0:i0 + len(arr)] = arr
        return v

    cmap = {s["name"]: expand(s) for s in lib["curve"]}
    series = []
    for s in lib["cash"]:
        series.append(("cash", f"{s['bt']}|{s['inst']}|{s['mat']}",
                       f"现券·{s['bt']}·{s['inst']}·{s['mat']}", expand(s)))
    for s in lib["repo"]:
        series.append(("repo", f"{s['inst']}|{s['field']}", f"回购·{s['inst']}·{s['label']}", expand(s)))
    for s in lib["curve"]:
        series.append(("curve", s["name"], f"{s['cat']}·{s['name']}", cmap[s["name"]]))
    for s in lib["derived"]:
        series.append(("derived", f"{s['op']}|{s['inst']}|{s['tenor']}|{s['cls']}",
                       s["name"], expand(s)))
    for s in lib.get("carry", []):
        series.append(("carry", f"{s['cat']}|{s['key']}", s["name"], expand(s)))

    # 技术因子：按日期 join 到 lib_dates（TL.CFE 特有的 12-21 不进体检主索引）
    tidx = {d: i for i, d in enumerate(lib_dates)}
    for s in tech["factors"]:
        v = np.full(D, np.nan)
        for j, val in enumerate(s["v"]):
            dt = tech["dates"][s["i0"] + j]
            i = tidx.get(dt)
            if i is not None and val is not None:
                v[i] = val
        series.append(("tech", f"{s['op']}|{s['cls']}", s["name"], v))

    # 投影到有 TL 价格的交易日；价格优先用 tech 里的 OHLC 收盘（2 位小数），
    # 与 yield_curve TL主力 同源（corr=1.0），避免四舍五入差异。
    tl_price = cmap["TL主力"]
    sessions = np.flatnonzero(np.isfinite(tl_price) & (np.array(lib_dates) >= tech["dates"][0]))
    dates = [lib_dates[i] for i in sessions]
    price = tl_price[sessions].copy()
    # 覆盖为 Wind 原始收盘价（同样的值，精度更高，便于核对）
    for j, dt in enumerate(tech["dates"]):
        i = tidx.get(dt)
        if i is not None:
            loc = np.searchsorted(dates, dt)
            if loc < len(dates) and dates[loc] == dt and tech["ohlc"]["c"][j] is not None:
                price[loc] = tech["ohlc"]["c"][j]
    series = [(g, k, label, v[sessions]) for g, k, label, v in series]
    return dates, price, series


def target_change(price, N):
    D = len(price)
    out = np.full(D, np.nan)
    if D > N:
        out[:D - N] = price[N:] - price[:D - N]
    return out


def is_nominated(g, k, label):
    """点名池：三家机构 × 20-30年 的现券净买入及其衍生因子。"""
    if g == "cash":
        parts = k.split("|")
        return len(parts) == 3 and parts[1] in NOMINATED_INST and parts[2] == NOMINATED_MAT
    if g == "derived":
        return ("20-30年" in k and any(h in label for h in NOMINATED_LABEL_HINT))
    return False


# ---------------- 指标计算 ----------------
def metrics(x, z, pctl, y, years, N, group, label, key, form):
    m = np.isfinite(x) & np.isfinite(y)
    n = int(m.sum())
    if n < MIN_OBS:
        return None
    xs, ys = x[m], y[m]
    yr = years[m]
    zz, pp = z[m], pctl[m]

    ic = ck.spearman(xs, ys)
    icp = ck.pearson(xs, ys)
    icseq = ck.rolling_ic(xs, ys, ICIR_WIN)
    icir = float(icseq.mean() / icseq.std(ddof=1)) if len(icseq) > 10 and icseq.std(ddof=1) > 0 else np.nan
    autoL = int(np.floor(4 * (n / 100.0) ** (2.0 / 9.0)))
    tval = ck.nw_t(xs, ys, max(N - 1, autoL, 1))

    # 五分组（滚动 250 日 Z-score 切点，与体检逐项一致）
    qb = [-0.8416, -0.2533, 0.2533, 0.8416]
    edges = [-np.inf] + qb + [np.inf]
    qs, mono = [], 0
    for qi in range(5):
        sel = (zz > edges[qi]) & (zz <= edges[qi + 1]) & np.isfinite(zz)
        qs.append(float(ys[sel].mean()) if sel.sum() >= 20 else np.nan)
    qarr = np.array(qs, dtype=float)
    if np.isfinite(qarr).all():
        d = np.diff(qarr)
        if (d < 0).all():
            mono = -1
        elif (d > 0).all():
            mono = 1
    qd = float(qarr[4] - qarr[0]) if np.isfinite(qarr[4]) and np.isfinite(qarr[0]) else np.nan
    selA = (zz > qb[3]) & np.isfinite(zz)
    selB = (zz <= qb[0]) & np.isfinite(zz)
    qt = np.nan
    if selA.sum() >= 20 and selB.sum() >= 20:
        yy = np.concatenate([ys[selA], ys[selB]])
        xx = np.concatenate([np.ones(selA.sum()), np.zeros(selB.sum())])
        qt = ck.nw_t(xx, yy, max(N - 1, 1))

    pos = np.where(zz > SIGNAL_Z, 1.0, np.where(zz < -SIGNAL_Z, -1.0, 0.0))
    on = pos != 0
    win = float(((pos[on] * ys[on]) > 0).mean()) if on.sum() >= 20 else np.nan
    wl = float((ys[pos > 0] > 0).mean()) if (pos > 0).sum() >= 20 else np.nan
    ws = float((ys[pos < 0] < 0).mean()) if (pos < 0).sum() >= 20 else np.nan
    pnl_on = pos[on] * ys[on]
    gp, gl = pnl_on[pnl_on > 0], pnl_on[pnl_on < 0]
    pl = float(gp.mean() / abs(gl.mean())) if len(gp) >= 5 and len(gl) >= 5 and gl.mean() != 0 else np.nan
    tz = np.abs(zz) > TAIL_Z
    tp = pos[tz] * ys[tz]
    tgp, tgl = tp[tp > 0], tp[tp < 0]
    tail = float(tgp.mean() / abs(tgl.mean())) if len(tgp) >= 5 and len(tgl) >= 5 and tgl.mean() != 0 else np.nan
    turn = float((np.diff(pos) != 0).mean()) if n > 2 else np.nan
    _, pv = ck.circ_perm_p(rankdata(xs), rankdata(ys))
    h6 = ck.spearman(xs[-RECENT6:], ys[-RECENT6:]) if n >= RECENT6 else np.nan
    yrd = {}
    for yy_ in range(2023, 2027):
        sel = yr == yy_
        yrd[yy_] = ck.spearman(xs[sel], ys[sel]) if sel.sum() >= 40 else np.nan
    tind, m_ind = ck.indep_t(xs, ys, N)
    from scipy.stats import t as tdist
    pind = float(2 * tdist.sf(abs(tind), max(m_ind - 2, 1))) if np.isfinite(tind) else np.nan

    return {
        "form": form, "N": N, "g": group, "k": key, "label": label, "n": n,
        "ic": _r(ic), "icp": _r(icp), "icir": _r(icir), "t": _r(tval), "ti": _r(tind),
        "pind": _r(pind), "win": _r(win), "wl": _r(wl), "ws": _r(ws), "pl": _r(pl),
        "tail": _r(tail),
        "q1": _r(qs[0]), "q2": _r(qs[1]), "q3": _r(qs[2]), "q4": _r(qs[3]), "q5": _r(qs[4]),
        "qd": _r(qd), "qt": _r(qt), "mono": mono, "turn": _r(turn), "p": _r(pv),
        "sig": 0, "h6": _r(h6),
        "yr23": _r(yrd[2023]), "yr24": _r(yrd[2024]), "yr25": _r(yrd[2025]), "yr26": _r(yrd[2026]),
        "nominated": bool(is_nominated(group, key, label)),
    }


def apply_fdr(rows):
    """块内按 (形态, N, 因子大类) 分层 BH-FDR，与体检一致；强 IC 门槛亦同。"""
    buckets = defaultdict(list)
    for r in rows:
        buckets[(r["form"], r["N"], r["g"])].append(r)
    for key, group in buckets.items():
        pv = np.array([r["pind"] if r["pind"] is not None else np.nan for r in group])
        glist = np.array([r["g"] for r in group])
        sig, _ = ck.bh_fdr_by_group(pv, glist)
        for r, s in zip(group, sig):
            r["sig"] = int(bool(s) and r["ic"] is not None and abs(r["ic"]) >= MIN_IC_STRONG)


# ---------------- 综合排名 ----------------
def pct_rank(values):
    """全库分位（0~1），忽略 nan。"""
    v = np.array([np.nan if x is None else x for x in values], dtype=float)
    ok = np.isfinite(v)
    out = np.full(len(v), np.nan)
    if ok.sum() < 2:
        return out
    order = np.argsort(v[ok])
    ranks = np.empty(ok.sum())
    ranks[order] = np.arange(ok.sum())
    out[ok] = ranks / max(ok.sum() - 1, 1)
    return out


def rank_rows(rows, n_keep=40):
    """主口径 raw/N=1 的综合打分：IC + ICIR + 分组收益（含单调性与多空差 t）。"""
    pool = [r for r in rows if r["form"] == "raw" and r["N"] == 1]
    p_ic = pct_rank([abs(r["ic"]) if r["ic"] is not None else None for r in pool])
    p_ir = pct_rank([abs(r["icir"]) if r["icir"] is not None else None for r in pool])
    p_qd = pct_rank([abs(r["qd"]) if r["qd"] is not None else None for r in pool])
    p_qt = pct_rank([abs(r["qt"]) if r["qt"] is not None else None for r in pool])
    p_t = pct_rank([abs(r["t"]) if r["t"] is not None else None for r in pool])

    def f(x, d=0.0):
        return x if np.isfinite(x) else d

    enhanced = []
    for i, r in enumerate(pool):
        # 方向一致性：IC 与 ICIR 同号；分组单调方向与 IC 一致
        same_sign = (r["ic"] is not None and r["icir"] is not None
                     and np.sign(r["ic"]) == np.sign(r["icir"]))
        qd_sign_ok = (r["ic"] is not None and r["qd"] is not None
                      and np.sign(r["qd"]) == np.sign(r["ic"]))
        mono_ok = (r["mono"] != 0 and r["ic"] is not None
                   and r["mono"] == np.sign(r["ic"]))
        score = (0.28 * f(p_ic[i]) + 0.28 * f(p_ir[i]) + 0.22 * f(p_qd[i])
                 + 0.10 * f(p_qt[i]) + 0.07 * f(p_t[i])
                 + 0.05 * float(same_sign))
        gates = {
            "n_ge_200": r["n"] >= MIN_OBS,
            "ic_floor": r["ic"] is not None and abs(r["ic"]) >= MIN_IC_STRONG,
            "sign_agree": bool(same_sign),
            "group_trend": bool(mono_ok),
            "qd_sign": bool(qd_sign_ok),
            "groups_valid": all(r[f"q{j}"] is not None for j in range(1, 6)),
        }
        e = dict(r)
        e.update({"score": round(float(score), 4),
                  "pct_ic": _r(p_ic[i], 3), "pct_icir": _r(p_ir[i], 3),
                  "pct_qd": _r(p_qd[i], 3), "pct_qt": _r(p_qt[i], 3), "pct_t": _r(p_t[i], 3),
                  "same_sign": bool(same_sign), "mono_ok": bool(mono_ok),
                  "qd_sign_ok": bool(qd_sign_ok),
                  "gates": gates,
                  "qualified": all(gates.values())})
        enhanced.append(e)
    enhanced.sort(key=lambda r: (-r["score"], -abs(r["ic"] or 0), r["label"]))

    def top(pool_, n):
        return [{"rank": i + 1, "label": r["label"], "g": r["g"], "k": r["k"],
                 "ic": r["ic"], "icir": r["icir"], "q1": r["q1"], "q5": r["q5"],
                 "qd": r["qd"], "qt": r["qt"], "mono": r["mono"], "sig": r["sig"],
                 "p": r["p"], "score": r["score"], "qualified": r["qualified"],
                 "nominated": r["nominated"], "n": r["n"]}
                for i, r in enumerate(pool_[:n])]

    nom = [r for r in enhanced if r["nominated"]]
    return {
        "pool_n": len(pool),
        "qualified_n": sum(1 for r in enhanced if r["qualified"]),
        "sig_n": sum(1 for r in enhanced if r["sig"]),
        "top_all": top(enhanced, n_keep),
        "top_qualified": top([r for r in enhanced if r["qualified"]], n_keep),
        "top_nominated": top(nom, len(nom)),
        "top_tech": top([r for r in enhanced if r["g"] == "tech"], 20),
    }, enhanced


def circ_shift_scale(rows, series_map, dates, ys, n_shift=200):
    """诚实刻度：对全库最优因子做循环移位零假设，看真实 IC/ICIR/|Q5-Q1| 的分位。"""
    best = [r for r in rows if r["form"] == "raw" and r["N"] == 1]
    if not best:
        return {}
    out = {}
    for tag, r in [("top_score", best[0])] + ([("top_nominated",
                                                next((q for q in best if q["nominated"]), None))]
                                              if any(q["nominated"] for q in best) else []):
        if r is None:
            continue
        key = (r["g"], r["k"])
        v = series_map.get(key)
        if v is None:
            continue
        x = v.copy()
        # 施加 LAG=1（与体检一致）
        xl = np.full(len(x), np.nan)
        xl[LAG:] = x[:-LAG]
        m = np.isfinite(xl) & np.isfinite(ys)
        xs, yy = xl[m], ys[m]
        real_ic, real_p = ck.circ_perm_p(rankdata(xs), rankdata(yy))
        seq = ck.rolling_ic(xs, yy, ICIR_WIN)
        real_ir = float(seq.mean() / seq.std(ddof=1)) if len(seq) > 10 and seq.std(ddof=1) > 0 else np.nan
        z = ck.rolling_z(xl, Z_WIN)
        zz = z[m]
        selA = (zz > 0.8416) & np.isfinite(zz)
        selB = (zz <= -0.8416) & np.isfinite(zz)
        real_qd = (float(yy[selA].mean()) - float(yy[selB].mean())
                   if selA.sum() >= 20 and selB.sum() >= 20 else np.nan)
        n = len(xs)
        rnd_ic, rnd_ir, rnd_qd = [], [], []
        for k in range(1, n_shift + 1):
            s = np.roll(yy, k)
            rnd_ic.append(ck.pearson(rankdata(xs), rankdata(s)))
            sq = ck.rolling_ic(xs, s, ICIR_WIN)
            rnd_ir.append(float(sq.mean() / sq.std(ddof=1))
                          if len(sq) > 10 and sq.std(ddof=1) > 0 else np.nan)
            rnd_qd.append(float(s[selA].mean()) - float(s[selB].mean())
                          if selA.sum() >= 20 and selB.sum() >= 20 else np.nan)
        def frac(a, real, abs_=True):
            a = np.array([q for q in a if np.isfinite(q)])
            if len(a) == 0 or not np.isfinite(real):
                return None
            return round(float((np.abs(a) >= abs(real) - 1e-12).mean() if abs_
                               else (a >= real - 1e-12).mean()), 4)
        out[tag] = {
            "label": r["label"], "score": r["score"], "n": n,
            "real_ic": _r(real_ic), "real_icir": _r(real_ir), "real_qd": _r(real_qd),
            "circ_p": _r(real_p),
            "p_circshift_ic": frac(rnd_ic, real_ic),
            "p_circshift_icir": frac(rnd_ir, real_ir),
            "p_circshift_qd": frac(rnd_qd, real_qd),
            "note": "p = P(循环移位零假设下 |统计量| ≥ 真实值)，越小越不像随机；保留信号成簇与重叠结构",
        }
    return out


# ---------------- 主流程 ----------------
def main():
    t0 = time.time()
    dates, price, series = load_all()
    D = len(dates)
    years = np.array([int(d[:4]) for d in dates])
    print(f"投影 {D} 个 TL 交易日：{dates[0]} ~ {dates[-1]}")
    print("因子池：", dict(Counter(g for g, _, _, _ in series)))
    series_map = {(g, k): v for g, k, _, v in series}

    ys = {N: target_change(price, N) for N in HORIZONS}
    # 形态预计算（含滚动 Z 与滚动分位），逐项复用体检实现
    forms_cache = {}
    for fid, _ in ck.FORMS:
        lst = []
        for g, k, label, v in series:
            xf = ck.make_form(v, fid)
            zf = ck.rolling_z(xf, Z_WIN)
            pf = ck.rolling_pct(xf, Z_WIN)
            xl = np.full(D, np.nan); xl[LAG:] = xf[:-LAG]
            zl = np.full(D, np.nan); zl[LAG:] = zf[:-LAG]
            pl = np.full(D, np.nan); pl[LAG:] = pf[:-LAG]
            lst.append((xl, zl, pl))
        forms_cache[fid] = lst
        print(f"  形态 {fid} 预计算完成")

    rows = []
    for fid, _ in ck.FORMS:
        xlist = forms_cache[fid]
        for N in HORIZONS:
            y = ys[N]
            for si, (g, k, label, _v) in enumerate(series):
                x, z, pctl = xlist[si]
                r = metrics(x, z, pctl, y, years, N, g, label, k, fid)
                if r is not None:
                    rows.append(r)
        print(f"  形态 {fid} 检验完成，累计 {len(rows)} 行，{time.time()-t0:.1f}s")
    apply_fdr(rows)

    payload = {
        "meta": {
            "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
            "purpose": "TL 日频纯做多策略 · 全库因子统一口径体检",
            "target": "TL 主连未来 N 日价格变动（点）：P[t+N]−P[t]",
            "target_unit": "点",
            "date_range": [dates[0], dates[-1]],
            "n_sessions": D,
            "horizons": HORIZONS,
            "forms": [f for f, _ in ck.FORMS],
            "lag": LAG, "min_obs": MIN_OBS, "z_win": Z_WIN, "icir_win": ICIR_WIN,
            "signal_z": SIGNAL_Z, "min_ic_strong": MIN_IC_STRONG,
            "quintile_cuts": [-0.8416, -0.2533, 0.2533, 0.8416],
            "ic_def": "Spearman(因子, 未来N日TL价格变动)，全样本一个数",
            "icir_def": "滚动60日 Pearson IC 序列的 mean/std(ddof=1)（与原体检一致：ic 是 Spearman、icir 是 Pearson IC 序列）",
            "quintile_def": "因子形态值的滚动250日 Z-score 五分组（正态五等分切点）；q1..q5 为各组未来N日平均收益（点），qd=q5−q1，qt=Q5−Q1 的 NW-t，mono=单调性",
            "p_def": "循环移位置换 p（保留 y 自相关结构）",
            "sig_def": "按 (形态, N, 因子大类) 分层 BH-FDR(alpha=0.05) 且 |IC|>=0.05",
            "pool": dict(Counter(g for g, _, _, _ in series)),
            "tech_source": "tl_tech_factors.json（Wind TL.CFE.xlsx OHLC 构造，独立入库）",
            "nominated": "用户点名：基金公司及产品 / 保险公司 / 证券公司 × 20-30年 现券净买入及其衍生因子",
            "cost": "用户指定不考虑滑点；本表所有收益均为毛收益、零成本",
            "caveat": "全样本筛选再全样本回测必然虚高；本表是候选名单与刻度，不是样本外有效性证明。TL 2023-04-21 上市，有效样本约 888 天，日频重叠标签使独立观测数远小于 n。",
        },
        "cols": COLS,
        "rows": [[r[c] for c in COLS] for r in rows],
    }
    with open(SCREEN_OUT, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    print(f"写出 {SCREEN_OUT}（{len(rows)} 行，{os.path.getsize(SCREEN_OUT)/1e6:.2f} MB）")

    rank, enhanced = rank_rows(rows)
    scale = circ_shift_scale(enhanced, series_map, dates, ys[1])

    # —— 技术因子专属口径对照 ——
    # 机构日报 T+1 才发布，故全库统一 LAG=1；但技术指标由当日收盘价算出，
    # 收盘后立即可得，强制 LAG=1 等于白丢一天信息（过保守）。
    # 口径不变（5组/IC/ICIR/分组收益），只把 tech 组的滞后改为 0 作对照。
    tech_rows = []
    for si, (g, k, label, v) in enumerate(series):
        if g != "tech":
            continue
        xf = ck.make_form(v, "raw")
        zf, pf = ck.rolling_z(xf, Z_WIN), ck.rolling_pct(xf, Z_WIN)
        r = metrics(xf, zf, pf, ys[1], years, 1, g, label, k, "raw")
        if r is not None:
            r["lag"] = 0
            tech_rows.append(r)
    apply_fdr(tech_rows)
    tech_view, _ = rank_rows([dict(r, N=1, form="raw") for r in tech_rows], n_keep=50)
    tech_view["meta"] = {
        "lag": 0,
        "note": "技术因子由当日收盘 OHLC 算出、收盘后即可得，故用 LAG=0；机构日报 T+1 仍用 LAG=1。指标口径（滚动250日Z-score五分组/Spearman IC/滚动60日ICIR/NW-t/循环移位p）与全库完全一致。",
        "compare": "与 top_tech（LAG=1）对照，看统一滞后是否吃掉信息",
        "caution": "score 是 tech 组内 50 条的分位，不与全库 802 条横向比",
    }

    rank.update({
        "meta": {"generated": time.strftime("%Y-%m-%d %H:%M:%S"),
                 "main_view": "form=raw, N=1（TL 次日价格变动）",
                 "score_def": "0.28·分位|IC| + 0.28·分位|ICIR| + 0.22·分位|Q5−Q1| + 0.10·分位|qt| + 0.07·分位|NW-t| + 0.05·(IC与ICIR同号)",
                 "gates_def": "n>=200 / |IC|>=0.05 / IC与ICIR同号 / 五分组单调且方向与IC一致 / qd与IC同号 / 五组均可计算",
                 "note": "点名池与全库榜并列给出，不参与相互排名覆盖；是否把点名池设为强制占位待用户拍板"},
        "circshift_scale": scale,
        "tech_lag0": tech_view,
    })
    with open(RANK_OUT, "w", encoding="utf-8") as f:
        json.dump(rank, f, ensure_ascii=False, indent=1)
    print(f"写出 {RANK_OUT}")
    print(f"  主口径池 {rank['pool_n']}，过全部关 {rank['qualified_n']}，FDR显著 {rank['sig_n']}")
    print("  综合得分前 10：")
    for r in rank["top_all"][:10]:
        print(f"    {r['rank']:2d}. {r['label'][:44]:<44} ic={r['ic']} icir={r['icir']} qd={r['qd']} score={r['score']} sig={r['sig']}")
    print("  点名池前 8：")
    for r in rank["top_nominated"][:8]:
        print(f"    {r['rank']:2d}. {r['label'][:44]:<44} ic={r['ic']} icir={r['icir']} qd={r['qd']} score={r['score']}")
    print("  技术因子 LAG=0 对照前 10：")
    for x in rank["tech_lag0"]["top_all"][:10]:
        print(f"    {x['rank']:2d}. {x['label'][:40]:<40} ic={x['ic']} icir={x['icir']} qd={x['qd']} mono={x['mono']} score={x['score']}")
    print(f"总耗时 {time.time()-t0:.1f}s")


if __name__ == "__main__":
    main()
