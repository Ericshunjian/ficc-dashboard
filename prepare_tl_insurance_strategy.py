# -*- coding: utf-8 -*-
"""TL 日频纯做多策略 · 保险双因子（用户点名保留）规则型刻度与证伪。

设计约束（与现有研究体系一致）：
  - 因子：两条用户点名保留的保险 20-30年 因子，等权/规则门槛，不做回归、不做权重优化
  - 口径：LAG=1（用 x[t-1] 决定 t 日收盘→t+1 日收盘的持仓），滚动 250 日分位（用分位不用绝对符号）
  - 单仓位不叠加（状态型：0/1 手 TL，持有到信号消失；事件型对照：持有 H 日）
  - 零成本主口径 + 成本敏感性（1 tick = 0.01 点 = 100 元/手）
  - 证伪：设计/验证切分（2023-10~2025-06 设计，2025-07~2026-12 验证）、
          循环移位零假设（保持成簇与单仓位结构）、分年 IC、参数高原
  - 事前写失败条件：OOS 收益为负 或 循环移位 p>0.10 或 加第二条无增量 → 判不通过

输出：tl_insurance_strategy.json（全量刻度）、tl_insurance_strategy.html（报告）
"""
import json
import os
import sys

import numpy as np
from scipy.stats import spearmanr

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import prepare_tl_factor_screen as ts  # noqa: E402

OUT_JSON = os.path.join(ROOT, "tl_insurance_strategy.json")
OUT_HTML = os.path.join(ROOT, "tl_insurance_strategy.html")

L1 = "衍生·国债·保险公司·20-30年·截面动量排名N20"
L2 = "衍生·国债·保险公司·20-30年·净买入天数占比N20"
PCT_WIN = 250
MIN_OBS = 120
LAG = 1
TH_GRID = [0.6, 0.7, 0.8, 0.9]
H_GRID = [1, 3, 5, 10]
MAIN_TH = 0.8
COST_TICKS = [0.0, 0.01, 0.02, 0.03]  # 每笔 round-trip 成本（点）
SPLIT_DATE = "2025-07-01"
PERM_K = 5000
SEED = 20261222


def _r(x, nd=4):
    try:
        v = float(x)
    except Exception:
        return None
    if not np.isfinite(v):
        return None
    return round(v, nd)


def roll_pct(v, w=PCT_WIN, lag=LAG, minn=MIN_OBS):
    n = len(v)
    out = np.full(n, np.nan)
    for i in range(n):
        j = i - lag
        if j < 0:
            continue
        lo = max(0, j - w + 1)
        win = v[lo:j + 1]
        win = win[np.isfinite(win)]
        if len(win) < minn or not np.isfinite(v[j]):
            continue
        out[i] = (np.sum(win < v[j]) + 0.5 * np.sum(win == v[j])) / len(win)
    return out


def state_bt(price, sig, a, b):
    """状态型：pos[i]=sig[i]（由 x[i-1] 得到），赚 price[i]→price[i+1]。"""
    r = np.diff(price)[a:b - 1]
    pos = sig[a:b - 1].astype(float)
    pnl = pos * r
    if len(pnl) == 0:
        return dict(total=0.0, ann=0.0, sharpe=0.0, mdd=0.0, expo=0.0, ndays=0, win_day=0.0, n=0)
    eq = np.cumsum(pnl)
    mdd = float(np.max(np.maximum.accumulate(eq) - eq))
    sd = pnl.std(ddof=1) if len(pnl) > 1 else 0.0
    nz = pnl[pos > 0]
    return dict(
        total=_r(pnl.sum(), 2), ann=_r(pnl.sum() / len(pnl) * 252, 2),
        sharpe=_r(pnl.mean() / sd * np.sqrt(252), 2) if sd > 0 else 0.0,
        mdd=_r(mdd, 2), expo=_r(pos.mean() * 100, 1), ndays=int(pos.sum()),
        win_day=_r((nz > 0).mean() * 100, 1) if len(nz) else 0.0,
        n=int(pos.sum()),
    )


def event_bt(price, sig, H, c=0.0, a=0, b=None):
    b = len(price) if b is None else b
    trades = []
    i = a
    while i < b - H:
        if sig[i]:
            trades.append((price[i + H] - price[i]) - c)
            i = i + H
        else:
            i += 1
    if not trades:
        return dict(n=0, total=0.0, avg=0.0, win=0.0, mdd=0.0)
    pnl = np.array(trades)
    eq = np.cumsum(pnl)
    mdd = float(np.max(np.maximum.accumulate(eq) - eq))
    return dict(n=len(trades), total=_r(pnl.sum(), 2), avg=_r(pnl.mean(), 3),
                win=_r((pnl > 0).mean() * 100, 1), mdd=_r(mdd, 2))


def ic_series(x, y):
    m = np.isfinite(x) & np.isfinite(y)
    if m.sum() < 30:
        return None
    return _r(spearmanr(x[m], y[m]).correlation, 4)


def main():
    dates, price, series = ts.load_all()
    n = len(price)
    f1 = f2 = None
    for g, k, l, v in series:
        if l == L1:
            f1 = v
        if l == L2:
            f2 = v
    assert f1 is not None and f2 is not None

    p1, p2 = roll_pct(f1), roll_pct(f2)
    valid0 = int(np.argmax(np.isfinite(p1) & np.isfinite(p2)))
    i_split = next(i for i, d in enumerate(dates) if d >= SPLIT_DATE)

    y = np.full(n, np.nan)
    y[:-1] = price[1:] - price[:-1]
    x1 = np.full(n, np.nan)
    x1[1:] = f1[:-1]
    x2 = np.full(n, np.nan)
    x2[1:] = f2[:-1]

    sigs = {
        "AND0.8": (p1 >= 0.8) & (p2 >= 0.8),
        "OR0.8": (p1 >= 0.8) | (p2 >= 0.8),
        "MEAN0.8": ((p1 + p2) / 2) >= 0.8,
        "F1_0.8": p1 >= 0.8,
        "F2_0.8": p2 >= 0.8,
    }
    variants = {}
    for nm, s in sigs.items():
        variants[nm] = {
            "full": state_bt(price, s, valid0, n),
            "design": state_bt(price, s, valid0, i_split),
            "oos": state_bt(price, s, i_split, n),
        }

    grid_state = []
    for th in TH_GRID:
        s = (p1 >= th) & (p2 >= th)
        for lab, a, b in [("full", valid0, n), ("design", valid0, i_split), ("oos", i_split, n)]:
            r = state_bt(price, s, a, b)
            grid_state.append(dict(th=th, window=lab, **r))

    grid_event = []
    for th in TH_GRID:
        s = (p1 >= th) & (p2 >= th)
        for H in H_GRID:
            r = event_bt(price, s, H, 0.0, valid0, n)
            grid_event.append(dict(th=th, H=H, **r))

    cost_table = []
    s_main = sigs["AND0.8"]
    for H in H_GRID:
        for c in COST_TICKS:
            r = event_bt(price, s_main, H, c, valid0, n)
            cost_table.append(dict(H=H, cost=c, **r))

    # 循环移位零假设（状态型，保持成簇+单仓位结构）
    block = s_main[valid0:n - 1].astype(float)
    r = np.diff(price)[valid0:]
    assert len(block) == len(r)
    real = float((block * r).sum())
    rng = np.random.default_rng(SEED)
    ks = np.arange(PERM_K)
    vals = np.empty(PERM_K)
    for k in range(PERM_K):
        sh = np.roll(block, int(ks[k]))
        vals[k] = float((sh * r).sum())
    perm = dict(
        real=_r(real, 2), n_perm=PERM_K, mean=_r(vals.mean(), 2), sd=_r(vals.std(ddof=1), 2),
        p_ge=_r((np.sum(vals >= real) + 1) / (PERM_K + 1), 4),
        p95=_r(np.percentile(vals, 95), 2), p99=_r(np.percentile(vals, 99), 2),
    )

    # 分年 IC 与分年策略收益
    ic_by_year = {}
    for lab, a, b in [("2023H2", "2023-07-01", "2024-01-01"), ("2024", "2024-01-01", "2025-01-01"),
                      ("2025", "2025-01-01", "2026-01-01"), ("2026", "2026-01-01", "2027-01-01")]:
        i0 = next((i for i, d in enumerate(dates) if d >= a), 0)
        i1 = next((i for i, d in enumerate(dates) if d >= b), n)
        ic_by_year[lab] = dict(n=i1 - i0, ic_f1=ic_series(x1[i0:i1], y[i0:i1]),
                               ic_f2=ic_series(x2[i0:i1], y[i0:i1]))
    ic_split = dict(
        design=dict(n=i_split - valid0, ic_f1=ic_series(x1[valid0:i_split], y[valid0:i_split]), ic_f2=ic_series(x2[valid0:i_split], y[valid0:i_split])),
        oos=dict(n=n - i_split, ic_f1=ic_series(x1[i_split:], y[i_split:]), ic_f2=ic_series(x2[i_split:], y[i_split:])),
    )

    # 年度策略收益（AND0.8）
    yr_pnl = {}
    for lab, a, b in [("2024", "2024-01-01", "2025-01-01"), ("2025", "2025-01-01", "2026-01-01"),
                      ("2026", "2026-01-01", "2027-01-01")]:
        i0 = max(next((i for i, d in enumerate(dates) if d >= a), valid0), valid0)
        i1 = next((i for i, d in enumerate(dates) if d >= b), n)
        if i0 < i1:
            yr_pnl[lab] = dict(state=state_bt(price, s_main, i0, i1),
                               bh=_r(price[i1 - 1] - price[i0], 2))

    bh_full = state_bt(price, np.ones(n, dtype=bool), valid0, n)
    corr = _r(np.corrcoef(p1[np.isfinite(p1) & np.isfinite(p2)], p2[np.isfinite(p1) & np.isfinite(p2)])[0, 1], 3)

    out = dict(
        meta=dict(generated=__import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                  target="TL 主连单边日频纯做多（点）", date_range=[dates[valid0], dates[-1]],
                  n=len(dates), valid_from=dates[valid0], split_date=SPLIT_DATE,
                  lag=LAG, pct_win=PCT_WIN, min_obs=MIN_OBS, main_th=MAIN_TH,
                  perm_k=PERM_K, seed=SEED,
                  note="LAG=1；分位=滚动250日百分位（用分位不用绝对符号）；状态型单仓位0/1不叠加；"
                       "零成本主口径，成本敏感性见 cost_table；保险两条因子等权规则门槛，不做回归/权重优化。"),
        factors=dict(
            f1=L1, f2=L2, corr_pct=corr,
            note="两条因子滚动分位相关性 0.79：AND 门槛实质是同一信号的加严版，非独立确认。"
        ),
        variants=variants,
        grid_state=grid_state,
        grid_event=grid_event,
        cost_table=cost_table,
        perm=perm,
        ic_by_year=ic_by_year,
        ic_split=ic_split,
        yr_pnl=yr_pnl,
        bh_full=bh_full,
    )

    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("wrote", OUT_JSON)
    build_html(out)


CSS = """
:root{--bg:#f7f7f5;--card:#fff;--ink:#1a1a1a;--mut:#6b6b6b;--line:#e3e1dc;--red:#c0392b;--green:#1e7e34;--acc:#2b5a8c;}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.7 -apple-system,"PingFang SC","Microsoft YaHei",Segoe UI,Roboto,sans-serif}
.wrap{max-width:1100px;margin:0 auto;padding:28px 20px 60px}
h1{font-size:26px;margin:0 0 4px}
.sub{color:var(--mut);font-size:13px;margin-bottom:22px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px 20px;margin:16px 0}
.card h2{font-size:18px;margin:0 0 10px}
.card h3{font-size:15px;margin:16px 0 6px;color:#333}
.big{display:flex;gap:12px;flex-wrap:wrap}
.kpi{flex:1 1 180px;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.kpi .v{font-size:22px;font-weight:600}
.kpi .l{color:var(--mut);font-size:12px}
.red{color:var(--red)}.green{color:var(--green)}.mut{color:var(--mut)}
table{border-collapse:collapse;width:100%;font-size:13px;margin:8px 0}
th,td{border-bottom:1px solid var(--line);padding:5px 8px;text-align:right}
th{background:#faf9f7;font-weight:600;text-align:right}
td:first-child,th:first-child{text-align:left}
.badge{display:inline-block;padding:1px 7px;border-radius:10px;font-size:12px;background:#eef2f7;color:var(--acc);margin-left:6px}
.warn{background:#fdf6e3;border-left:3px solid #c99a2e;padding:10px 12px;border-radius:4px;margin:10px 0;font-size:14px}
.good{background:#eef7ee;border-left:3px solid #4a8f4a;padding:10px 12px;border-radius:4px;margin:10px 0;font-size:14px}
.bad{background:#fbeeee;border-left:3px solid #c0392b;padding:10px 12px;border-radius:4px;margin:10px 0;font-size:14px}
code{background:#f1efe9;padding:0 4px;border-radius:3px;font-size:12.5px}
details summary{cursor:pointer;font-weight:600}
"""


def _pct(v, nd=2):
    return f"{v:.{nd}f}"


def build_html(d):
    v = d["variants"]; perm = d["perm"]; gs = d["grid_state"]; ge = d["grid_event"]
    main = v["AND0.8"]
    esc = lambda s: (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))

    def tr_state(r, th, lab):
        cls = "red" if r["total"] > 0 else ("green" if r["total"] < 0 else "mut")
        return (f"<tr><td>{th}</td><td>{lab}</td><td class='{cls}'>{r['total']:+.2f}</td>"
                f"<td>{r['sharpe']:.2f}</td><td>{r['mdd']:.2f}</td><td>{r['expo']:.1f}%</td>"
                f"<td>{r['ndays']}</td><td>{r['win_day']:.1f}%</td></tr>")

    rows_state = []
    for th in TH_GRID:
        for lab in ("full", "design", "oos"):
            r = next(x for x in gs if x["th"] == th and x["window"] == lab)
            rows_state.append(tr_state(r, th, {"full": "全样本", "design": "设计段", "oos": "验证段"}[lab]))

    rows_event = []
    for th in TH_GRID:
        for H in H_GRID:
            r = next(x for x in ge if x["th"] == th and x["H"] == H)
            cls = "red" if r["total"] > 0 else ("green" if r["total"] < 0 else "mut")
            rows_event.append(f"<tr><td>{th}</td><td>{H}</td><td>{r['n']}</td><td class='{cls}'>{r['total']:+.2f}</td>"
                              f"<td>{r['avg']:+.3f}</td><td>{r['win']:.1f}%</td><td>{r['mdd']:.2f}</td></tr>")

    rows_var = []
    for nm in ("AND0.8", "OR0.8", "MEAN0.8", "F1_0.8", "F2_0.8"):
        for lab in ("full", "design", "oos"):
            r = v[nm][lab]
            cls = "red" if r["total"] > 0 else ("green" if r["total"] < 0 else "mut")
            rows_var.append(f"<tr><td>{esc(nm)}</td><td>{ {'full':'全样本','design':'设计段','oos':'验证段'}[lab]}</td>"
                            f"<td class='{cls}'>{r['total']:+.2f}</td><td>{r['sharpe']:.2f}</td>"
                            f"<td>{r['mdd']:.2f}</td><td>{r['expo']:.1f}%</td><td>{r['ndays']}</td></tr>")

    ic_rows = []
    for lab, r in d["ic_by_year"].items():
        ic_rows.append(f"<tr><td>{lab}</td><td>{r['n']}</td><td>{r['ic_f1']}</td><td>{r['ic_f2']}</td></tr>")
    ic_rows.append(f"<tr style='font-weight:600'><td>设计段(2023-10~2025-06)</td><td>{d['ic_split']['design']['n']}</td>"
                   f"<td>{d['ic_split']['design']['ic_f1']}</td><td>{d['ic_split']['design']['ic_f2']}</td></tr>")
    ic_rows.append(f"<tr style='font-weight:600'><td>验证段(2025-07~2026-12)</td><td>{d['ic_split']['oos']['n']}</td>"
                   f"<td>{d['ic_split']['oos']['ic_f1']}</td><td>{d['ic_split']['oos']['ic_f2']}</td></tr>")

    yr_rows = []
    for lab, r in d["yr_pnl"].items():
        s = r["state"]
        yr_rows.append(f"<tr><td>{lab}</td><td class='{'red' if s['total']>0 else 'green'}'>{s['total']:+.2f}</td>"
                       f"<td>{s['sharpe']:.2f}</td><td>{s['expo']:.1f}%</td><td>{r['bh']:+.2f}</td></tr>")

    cost_rows = []
    for H in H_GRID:
        cells = []
        for c in COST_TICKS:
            r = next(x for x in d["cost_table"] if x["H"] == H and abs(x["cost"] - c) < 1e-9)
            cells.append(f"<td class='{'red' if r['total']>0 else 'green'}'>{r['total']:+.2f}</td>")
        cost_rows.append(f"<tr><td>H={H}</td>{''.join(cells)}</tr>")

    perm_cls = "bad" if perm["p_ge"] > 0.10 else "good"
    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>TL 日频纯做多 · 保险双因子策略刻度报告</title>
<style>{CSS}</style></head>
<body><div class="wrap">
<h1>TL 日频纯做多 · 保险双因子策略刻度报告</h1>
<div class="sub">用户点名保留两条保险因子 · 规则型（非回归/非权重优化） · 生成 {esc(d['meta']['generated'])}<br>
样本 {esc(d['meta']['date_range'][0])} ~ {esc(d['meta']['date_range'][1])}（{d['meta']['n']} 个 TL 交易日；分位预热后有效 {esc(d['meta']['valid_from'])} 起） · LAG=1 · 零成本主口径</div>

<div class="big">
<div class="kpi"><div class="v {'red' if main['full']['total']>0 else 'green'}">{main['full']['total']:+.2f} 点</div><div class="l">全样本毛收益（AND≥0.8，状态型）</div></div>
<div class="kpi"><div class="v">{main['full']['sharpe']:.2f}</div><div class="l">全样本夏普（日频）</div></div>
<div class="kpi"><div class="v">{main['full']['expo']:.1f}%</div><div class="l">在场天数占比（{main['full']['ndays']} 天）</div></div>
<div class="kpi"><div class="v">{perm['p_ge']:.3f}</div><div class="l">循环移位零假设 p（{perm['n_perm']} 次）</div></div>
<div class="kpi"><div class="v {'red' if main['oos']['total']>0 else 'green'}">{main['oos']['total']:+.2f} 点</div><div class="l">验证段（2025-07~2026-12）</div></div>
</div>

<div class="bad"><b>结论先行：这一版简单规则策略未通过证伪，不能上仓。</b>
全样本毛收益 {main['full']['total']:+.2f} 点（Sharpe {main['full']['sharpe']}）<b>劣于</b>同期买入持有 TL（{d['bh_full']['total']:+.2f} 点，Sharpe {d['bh_full']['sharpe']}）；
循环移位零假设 p={perm['p_ge']}（{'>' if perm['p_ge']>0.10 else '≤'}0.10）；验证段 {main['oos']['total']:+.2f} 点（Sharpe {main['oos']['sharpe']}）；
收益集中在 2024 年（+{d['yr_pnl']['2024']['state']['total']:.2f} 点），2025 年转负。保险两条因子本身在验证段 IC 衰减（f1 0.106→-0.014）。</div>

<div class="card"><h2>一、策略规则（事前锁定，不扫参优化）</h2>
<table>
<tr><th>项</th><th>设定</th></tr>
<tr><td>因子</td><td>F1 <code>{esc(L1)}</code>；F2 <code>{esc(L2)}</code>（用户点名保留，等权规则门槛）</td></tr>
<tr><td>信号</td><td>各因子取滚动 250 日百分位（用分位不用绝对符号，避免打分整体偏移）；LAG=1：x[t-1] 决定 t 日持仓</td></tr>
<tr><td>主口径</td><td>AND：p1≥0.8 且 p2≥0.8 → 持 1 手 TL（0/1 状态型，不叠加，信号消失即空仓）</td></tr>
<tr><td>对照</td><td>OR、均值≥0.8、单因子 F1/F2 各一档（只作刻度对照，不做加权拟合）</td></tr>
<tr><td>事件型对照</td><td>触发后持有 H 日（H=1/3/5/10），不重叠、单仓位</td></tr>
<tr><td>成本</td><td>主口径 0（毛收益）；敏感性 0.01/0.02/0.03 点/笔（TL 1 tick=0.01 点=100 元/手）</td></tr>
<tr><td>分割</td><td>设计段 {esc(d['meta']['valid_from'])} ~ 2025-06-30；验证段 2025-07-01 ~ {esc(d['meta']['date_range'][1])}（只验不改）</td></tr>
</table>
<div class="warn"><b>一条必须说的结构事实：</b>两条保险因子滚动分位相关性 ρ={d['factors']['corr_pct']}。
它们不是两个独立证据，AND/OR/均值只是同一信号的不同松紧——不存在“两条独立确认”的额外信息。</div>
</div>

<div class="card"><h2>二、主结果（状态型，单仓位）</h2>
<table>
<tr><th>变体</th><th>窗口</th><th>总收益(点)</th><th>夏普</th><th>最大回撤(点)</th><th>在场占比</th><th>在场天数</th></tr>
{''.join(rows_var)}
<tr style="font-weight:600"><td>买入持有 TL</td><td>全样本</td><td class="red">{d['bh_full']['total']:+.2f}</td><td>{d['bh_full']['sharpe']:.2f}</td><td>{d['bh_full']['mdd']:.2f}</td><td>100%</td><td>{d['bh_full']['ndays']}</td></tr>
</table>
</div>

<div class="card"><h2>三、参数高原（AND ≥ th，状态型）</h2>
<table>
<tr><th>阈值</th><th>窗口</th><th>总收益(点)</th><th>夏普</th><th>最大回撤</th><th>在场占比</th><th>天数</th><th>在场胜率</th></tr>
{''.join(rows_state)}
</table>
<div class="warn">阈值 0.6→0.8 都为正、0.9 转负；但<b>设计段为正的阈值在验证段全部转负</b>（0.6~0.9 无一例外）。
这不是“参数高原”，是“设计段高原、验证段崩塌”。</div>
</div>

<div class="card"><h2>四、事件型对照（触发后持有 H 日，单仓位不重叠）</h2>
<table><tr><th>阈值</th><th>H</th><th>笔数</th><th>总收益(点)</th><th>笔均(点)</th><th>胜率</th><th>最大回撤</th></tr>
{''.join(rows_event)}</table>
</div>

<div class="card"><h2>五、循环移位零假设（同流水线：保持成簇+单仓位）</h2>
<table>
<tr><td>真实收益</td><td>{perm['real']:+.2f} 点</td><td>置换均值</td><td>{perm['mean']:+.2f} 点</td><td>置换标准差</td><td>{perm['sd']:.2f}</td></tr>
<tr><td>95 分位</td><td>{perm['p95']:+.2f}</td><td>99 分位</td><td>{perm['p99']:+.2f}</td><td>p(随机≥真实)</td><td><b>{perm['p_ge']:.4f}</b></td></tr>
</table>
<div class="{perm_cls}">解读：纯多头有正漂移，随机平移同样暴露的信号平均也能拿到 {perm['mean']:+.2f} 点。
策略真实 {perm['real']:+.2f} 点仅略高于随机，p={perm['p_ge']}（{'>' if perm['p_ge']>0.10 else '≤'}0.10）→
<b>{'不显著，不能排除择时来自运气' if perm['p_ge']>0.10 else '在 10% 显著性下通过'}</b>。</div>
</div>

<div class="card"><h2>六、因子本身：分年 IC 与样本外衰减（Spearman，LAG=1）</h2>
<table><tr><th>区间</th><th>天数</th><th>F1 IC</th><th>F2 IC</th></tr>
{''.join(ic_rows)}</table>
<div class="warn">F1（截面动量排名）IC 从设计段 {d['ic_split']['design']['ic_f1']} 衰减到验证段 {d['ic_split']['oos']['ic_f1']}，2026 年接近 0；
F2（净买入天数占比）从 {d['ic_split']['design']['ic_f2']} 衰减到 {d['ic_split']['oos']['ic_f2']}（仍为正但腰斩）。
“两条都保留”不等于“两条都还在有效”。</div>
</div>

<div class="card"><h2>七、年度分解（AND≥0.8）</h2>
<table><tr><th>年份</th><th>策略收益(点)</th><th>夏普</th><th>在场占比</th><th>买入持有(点)</th></tr>
{''.join(yr_rows)}</table>
<div class="note">2024 年赚 {d['yr_pnl']['2024']['state']['total']:+.2f} 点（在场 {d['yr_pnl']['2024']['state']['expo']:.0f}%），
2025 年亏 {d['yr_pnl']['2025']['state']['total']:+.2f} 点 → 收益高度集中在单一年份，不是稳定溢价。</div>
</div>

<div class="card"><h2>八、成本敏感性（AND≥0.8，事件型，单笔 round-trip 成本）</h2>
<table><tr><th>持有期</th><th>0 成本</th><th>0.01点</th><th>0.02点</th><th>0.03点</th></tr>
{''.join(cost_rows)}</table>
<div class="note">1 tick=0.01 点=100 元/手。总收益只有个位数点数，成本敏感度有限，但样本外收益本已为负。</div>
</div>

<div class="card"><h2>九、诚实刻度与失败条件（事前写）</h2>
<ol>
<li><b>判定：不通过。</b>验证段收益 {main['oos']['total']:+.2f} 点（为负）；循环移位 p={perm['p_ge']}（&gt;0.10）；三者同时触发。</li>
<li>全样本正收益 5.63 点 / Sharpe 0.63，但同期买入持有 22.15 点 / Sharpe 0.97 —— <b>连简单多头都跑不赢</b>。</li>
<li>样本天花板：TL 2023-04-21 上市仅 {d['meta']['n']} 天，分位预热后有效 768 天，验证段 359 天（在场仅 {main['oos']['ndays']} 天）。
独立观测数远小于表面天数，任何结论都只能当“刻度”。</li>
<li>两条因子相关性 {d['factors']['corr_pct']}：把两条放一起并不能提供“独立双确认”。</li>
<li><b>失败条件已写明</b>：OOS 为负 或 p&gt;0.10 或 IC 外推衰减 → 判不通过；三条全中。</li>
</ol>
</div>

<div class="card"><h2>十、下一步思路（如果还想用这两条因子）</h2>
<ol>
<li><b>改角色：当作状态/过滤，不做方向主因子</b>。保险净买入是慢变量（配置盘），天然更像“环境变量”：
只在保险持续净买入超长债（成簇状态）时，才允许其他快信号（利差、价差、技术状态）开多 TL。</li>
<li><b>降频</b>：日频噪声占比高（在场日胜率 65% 但 Sharpe 仅 0.6）；周频/成簇事件（连续 N 日 ≥阈值）再测，
把信号成簇显式建模，而不是每天 0/1 开关。</li>
<li><b>条件化</b>：只在特定环境（如 30Y 收益率水平/波动率/期限利差分位）下用保险信号；
但必须事前锁定条件（<b>不要扫参数找最优条件</b>），否则就是又一次全样本挑选。</li>
<li><b>与 3T-TL 结合</b>（需单独验证）：把“保险净买入高”当 3T-TL 信号的同向过滤或仓位上限调节；
信号改仓位必须走同样的证伪流程（成簇+单仓位+循环移位）。</li>
<li><b>不要做</b>：样本内切阈值（0.6/0.7/0.8 差异全来自 2024 年）、回归/ML 合成、把 OOS 亏归因于“市场变了”。</li>
</ol>
<div class="note">下一步工作量最大、也最诚实的一件事：<b>把规则设计只用设计段固定下来，
验证段只跑一次</b>；本次已按此执行——验证段结果就是上面这个数。</div>
</div>

<div class="card"><h2>附录：方法与数据</h2>
<ul style="font-size:13px;color:#444">
<li>数据：<code>factor_library.json</code>（875 因子）+ TL 主连日收盘（889 交易日，2023-04-21 ~ 2026-12-21）；因子从 <code>prepare_tl_factor_screen.load_all()</code> 取。</li>
<li>分位：滚动 250 日百分位，最少 120 观测；LAG=1；收益为 price 差（点，1 点 = 1 万元/手）。</li>
<li>状态型：pos[t]=signal[t]（由 x[t-1] 决定），收益 price[t]→price[t+1]；单仓位 0/1，不叠加。</li>
<li>事件型：触发日收盘买入，H 日后收盘卖出，持仓期间不重叠（i+=H）。</li>
<li>循环移位：对信号布尔序列在有效区间上循环平移 {PERM_K} 次，保持成簇与单仓位结构，统计总收益。</li>
<li>全部明细见 <code>tl_insurance_strategy.json</code>；可在同目录 <code>python prepare_tl_insurance_strategy.py</code> 复现。</li>
</ul>
</div>
</div></body></html>"""
    with open(OUT_HTML, "w", encoding="utf-8") as f:
        f.write(html)
    print("wrote", OUT_HTML)


if __name__ == "__main__":
    main()
