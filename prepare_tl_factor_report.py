# -*- coding: utf-8 -*-
"""生成 TL 日频纯做多策略 · 因子研究报告（第一阶段：刻度 + 证伪）。

自包含 HTML：关键数据生成时内嵌，本地双击即可看，不依赖 fetch / CDN。
输入 tl_factor_screen.json、tl_factor_rank.json；输出 tl_factor_research.html。
"""
import json
import os
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
RANK = json.load(open(os.path.join(ROOT, "tl_factor_rank.json"), encoding="utf-8"))
SCREEN = json.load(open(os.path.join(ROOT, "tl_factor_screen.json"), encoding="utf-8"))
OUT = os.path.join(ROOT, "tl_factor_research.html")

C = SCREEN["cols"]
ROWS = [dict(zip(C, r)) for r in SCREEN["rows"]]
M = SCREEN["meta"]


def f(v, nd=3, dash="—"):
    if v is None:
        return dash
    try:
        return f"{float(v):.{nd}f}"
    except (TypeError, ValueError):
        return str(v)


def pct(v):
    return f"{float(v)*100:.0f}%" if v is not None else "—"


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def cls_ic(v):
    if v is None:
        return ""
    return "pos" if v > 0 else "neg"


def table(rows, cols, highlight=None, cls=""):
    """cols: [(表头, key, 格式化函数)]"""
    h = "".join(f"<th>{esc(c[0])}</th>" for c in cols)
    body = []
    for i, r in enumerate(rows):
        mark = ' class="hl"' if highlight and highlight(r) else ""
        tds = []
        for c in cols:
            key, fmt = c[1], c[2]
            v = r.get(key)
            extra = ""
            if key in ("ic", "icir", "qd", "qt", "q1", "q5") and isinstance(v, (int, float)):
                extra = f' class="{cls_ic(v)}"'
            tds.append(f"<td{extra}>{fmt(v) if fmt else esc(v)}</td>")
        body.append(f"<tr{mark}>" + "".join(tds) + "</tr>")
    return f'<table class="{cls}"><thead><tr>{h}</tr></thead><tbody>{"".join(body)}</tbody></table>'


def quintile_svg(qs, label):
    """五分组未来1日平均收益（点）柱状图，内嵌 SVG。"""
    vals = [q if q is not None else 0 for q in qs]
    lo, hi = min(vals + [0]), max(vals + [0])
    rng = (hi - lo) or 1
    W, H, pad = 300, 118, 18
    bw = (W - 2 * pad) / 5
    zero = pad + (0 - lo) / rng * (H - 2 * pad - 16)
    parts = [f'<svg viewBox="0 0 {W} {H}" class="qsvg" role="img" aria-label="五分组收益">']
    parts.append(f'<line x1="{pad}" y1="{zero:.1f}" x2="{W-pad}" y2="{zero:.1f}" stroke="var(--line)" stroke-width="1"/>')
    for i, v in enumerate(vals):
        y = pad + (hi - v) / rng * (H - 2 * pad - 16)
        h = abs(zero - y)
        top = min(y, zero)
        col = "var(--up)" if v > 0 else ("var(--down)" if v < 0 else "var(--muted)")
        x = pad + i * bw + bw * 0.18
        parts.append(f'<rect x="{x:.1f}" y="{top:.1f}" width="{bw*0.64:.1f}" height="{max(h,0.6):.1f}" fill="{col}" rx="2"/>')
        parts.append(f'<text x="{x+bw*0.32:.1f}" y="{H-4}" text-anchor="middle" class="qlab">Q{i+1}</text>')
        parts.append(f'<text x="{x+bw*0.32:.1f}" y="{(top-3) if v>=0 else (top+h+10):.1f}" text-anchor="middle" class="qval">{v:+.3f}</text>')
    parts.append("</svg>")
    return "".join(parts)


# ---------- 数据准备 ----------
top_all = RANK["top_all"]
qual = RANK["top_qualified"]
nom = RANK["top_nominated"]
tech1 = RANK["top_tech"]
tech0 = RANK["tech_lag0"]["top_all"]
scale = RANK["circshift_scale"]

# 跨周期同向且 IC/qd 同号的点名池因子（干净方向性）
by = {}
for r in ROWS:
    if r["form"] == "raw":
        by.setdefault((r["g"], r["k"], r["label"]), {})[r["N"]] = r
cross = []
for k, v in by.items():
    if len(v) < 4 or any(v[N]["ic"] is None for N in (1, 5, 10, 20)):
        continue
    ics = [v[N]["ic"] for N in (1, 5, 10, 20)]
    qds = [v[N]["qd"] for N in (1, 5, 10, 20)]
    if not (all(x > 0 for x in ics) or all(x < 0 for x in ics)):
        continue
    if any(q is None for q in qds) or not all(q * ics[0] > 0 for q in qds):
        continue
    cross.append({"label": k[2], "g": k[0],
                  "ic1": ics[0], "ic5": ics[1], "ic10": ics[2], "ic20": ics[3],
                  "qd1": qds[0], "qd20": qds[3],
                  "icir": v[1]["icir"], "nom": v[1]["nominated"],
                  "mean": sum(abs(x) for x in ics) / 4})
cross.sort(key=lambda r: -r["mean"])

# 伪信号：IC 与 qd 反号或 qd 近零，且 |IC| 较大
fake = []
for r in ROWS:
    if r["form"] != "raw" or r["N"] != 1 or r["ic"] is None or r["qd"] is None:
        continue
    if abs(r["ic"]) >= 0.06 and (r["ic"] * r["qd"] < 0 or abs(r["qd"]) < 0.02):
        fake.append(r)
fake.sort(key=lambda r: -abs(r["ic"]))
fake = fake[:14]

# 各形态×周期概况
overview = []
import numpy as np
for form in ("raw", "pct", "diff"):
    for N in (1, 5, 10, 20):
        s = [r for r in ROWS if r["form"] == form and r["N"] == N]
        ic = [abs(r["ic"]) for r in s if r["ic"] is not None]
        overview.append({"form": form, "N": N, "n": len(s),
                         "med": float(np.median(ic)), "p90": float(np.quantile(ic, .9)),
                         "max": float(max(ic)), "sig": sum(r["sig"] for r in s)})

# ---------- HTML ----------
cols_main = [
    ("#", "rank", lambda v: str(v)), ("因子", "label", lambda v: esc(v)),
    ("类", "g", lambda v: esc(v)), ("IC", "ic", lambda v: f(v, 4)),
    ("ICIR", "icir", lambda v: f(v, 3)), ("Q1", "q1", lambda v: f(v, 3)),
    ("Q5", "q5", lambda v: f(v, 3)), ("Q5−Q1", "qd", lambda v: f(v, 3)),
    ("单调", "mono", lambda v: ("+" if v == 1 else "−" if v == -1 else "·")),
    ("得分", "score", lambda v: f(v, 3)), ("FDR", "sig", lambda v: "✓" if v else "—"),
    ("点名", "nominated", lambda v: "★" if v else ""),
]
cols_cross = [
    ("因子", "label", lambda v: esc(v)), ("IC₁", "ic1", lambda v: f(v, 3)),
    ("IC₅", "ic5", lambda v: f(v, 3)), ("IC₁₀", "ic10", lambda v: f(v, 3)),
    ("IC₂₀", "ic20", lambda v: f(v, 3)), ("Q5−Q1₁", "qd1", lambda v: f(v, 3)),
    ("Q5−Q1₂₀", "qd20", lambda v: f(v, 3)), ("ICIR", "icir", lambda v: f(v, 3)),
    ("点名", "nom", lambda v: "★" if v else ""),
]
cols_over = [
    ("形态", "form", lambda v: esc(v)), ("N", "N", lambda v: str(v)),
    ("检验数", "n", lambda v: str(v)), ("|IC|中位", "med", lambda v: f(v, 4)),
    ("|IC| 90分位", "p90", lambda v: f(v, 4)), ("|IC| 最大", "max", lambda v: f(v, 4)),
    ("FDR显著", "sig", lambda v: str(v)),
]
cols_fake = [
    ("因子", "label", lambda v: esc(v)), ("类", "g", lambda v: esc(v)),
    ("IC", "ic", lambda v: f(v, 4)), ("ICIR", "icir", lambda v: f(v, 3)),
    ("Q5−Q1", "qd", lambda v: f(v, 3)), ("循环p", "p", lambda v: f(v, 4)),
]

# 五分组图：点名池前 2 + 全库前 2
qcards = []
for r in (nom[:2] + top_all[:2]):
    full = next((x for x in ROWS if x["form"] == "raw" and x["N"] == 1
                 and x["label"] == r["label"]), None)
    if not full:
        continue
    qs = [full[f"q{i}"] for i in range(1, 6)]
    qcards.append(f'<div class="qcard"><div class="qtitle">{esc(r["label"])}'
                  f'{"<span class=star>★ 点名</span>" if r["nominated"] else ""}</div>'
                  f'{quintile_svg(qs, r["label"])}'
                  f'<div class="qfoot">IC {f(r["ic"],4)} · ICIR {f(r["icir"],3)} · Q5−Q1 {f(r["qd"],3)} 点</div></div>')

sc = scale.get("top_score", {})
scn = scale.get("top_nominated", {})

html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>TL 日频纯做多策略 · 因子筛选报告</title>
<style>
:root{{--bg:#f7f8fa;--card:#fff;--ink:#1b2430;--muted:#6b7686;--line:#e3e7ed;--accent:#2563a8;
--up:#c0392b;--down:#1e8449;--hl:#fff8e6;--warn:#b45309;--chip:#eef3f9}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);
font:14px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif}}
.wrap{{max-width:1180px;margin:0 auto;padding:28px 22px 60px}}
h1{{font-size:25px;margin:0 0 6px}}h2{{font-size:18px;margin:0 0 14px;padding-left:10px;border-left:3px solid var(--accent)}}
h3{{font-size:15px;margin:20px 0 8px;color:var(--muted)}}
.sub{{color:var(--muted);font-size:13px;margin-bottom:22px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:20px;margin-bottom:18px;
box-shadow:0 1px 3px rgba(20,30,50,.04)}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:18px}}
.kpi{{background:var(--card);border:1px solid var(--line);border-radius:9px;padding:14px 16px}}
.kpi .v{{font-size:22px;font-weight:650;letter-spacing:-.5px}}.kpi .k{{color:var(--muted);font-size:12px;margin-top:2px}}
table{{width:100%;border-collapse:collapse;font-size:12.5px}}
th{{background:var(--chip);text-align:left;padding:8px 9px;font-weight:600;color:var(--muted);
border-bottom:1px solid var(--line);white-space:nowrap;position:sticky;top:0}}
td{{padding:7px 9px;border-bottom:1px solid #f0f2f5;white-space:nowrap}}
tbody tr:hover{{background:#f7faff}}tr.hl{{background:var(--hl)}}
td.pos{{color:var(--up)}}td.neg{{color:var(--down)}}
.scroll{{max-height:520px;overflow:auto;border:1px solid var(--line);border-radius:7px}}
.note{{background:#fff8ed;border:1px solid #f5dcae;border-radius:8px;padding:12px 15px;font-size:13px;margin:12px 0}}
.good{{background:#eef8f1;border:1px solid #bfe3ca;border-radius:8px;padding:12px 15px;font-size:13px;margin:12px 0}}
.qgrid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:14px}}
.qcard{{border:1px solid var(--line);border-radius:8px;padding:12px}}
.qtitle{{font-size:13px;font-weight:600;margin-bottom:4px;min-height:38px}}
.qfoot{{color:var(--muted);font-size:12px;margin-top:2px}}.qsvg{{width:100%;height:118px}}
.qlab{{font-size:10px;fill:var(--muted)}}.qval{{font-size:10px;fill:var(--ink)}}
.star{{color:var(--warn);font-size:11px;margin-left:6px}}
ul{{margin:8px 0;padding-left:20px}}li{{margin:5px 0}}
code{{background:var(--chip);padding:1px 5px;border-radius:4px;font-size:12px}}
.two{{display:grid;grid-template-columns:1fr 1fr;gap:16px}}
@media(max-width:800px){{.two{{grid-template-columns:1fr}}}}
.badge{{display:inline-block;background:var(--chip);border-radius:5px;padding:2px 8px;font-size:12px;color:var(--accent);margin-right:6px}}
footer{{color:var(--muted);font-size:12px;text-align:center;margin-top:26px}}
</style></head><body><div class="wrap">
<h1>TL 日频纯做多策略 · 因子筛选报告</h1>
<div class="sub">第一阶段「刻度 + 证伪」 · 生成 {time.strftime('%Y-%m-%d %H:%M')} ·
数据 {M['date_range'][0]} ~ {M['date_range'][1]}（{M['n_sessions']} 个 TL 交易日）</div>

<div class="kpis">
<div class="kpi"><div class="v">{RANK['pool_n']}</div><div class="k">主口径因子（raw / N=1）</div></div>
<div class="kpi"><div class="v">875 + 50</div><div class="k">原库 + 新构造技术因子</div></div>
<div class="kpi"><div class="v">{len(nom)}</div><div class="k">点名池（三家 × 20-30年）</div></div>
<div class="kpi"><div class="v">{RANK['qualified_n']}</div><div class="k">过全部 6 道关</div></div>
<div class="kpi"><div class="v" style="color:var(--warn)">{RANK['sig_n']}</div><div class="k">FDR 显著（主口径）</div></div>
<div class="kpi"><div class="v">10006</div><div class="k">全口径检验行数</div></div>
</div>

<div class="card">
<h2>方法与口径（与现有因子体检逐项统一）</h2>
<div class="two"><div>
<ul>
<li><b>目标</b>：TL 主连未来 N 日价格变动 <code>P[t+N]−P[t]</code>（点），主口径 N=1；N=5/10/20 作对照</li>
<li><b>滞后</b>：机构日报 T+1 ⇒ 全库统一 <code>LAG=1</code>；配对 <code>(x[t−1], y[t])</code></li>
<li><b>IC</b>：Spearman 秩相关；<b>ICIR</b>：滚动 60 日 Pearson IC 序列的 mean/std</li>
<li><b>五分组</b>：因子形态值的滚动 250 日 Z-score，正态五等分切点 <code>±0.8416 / ±0.2533</code>；
<code>q1..q5</code> 为各组未来 N 日平均收益（点），<code>qd=q5−q1</code></li>
<li><b>形态</b>：raw / pct（MA10→60日百分位）/ diff（5日差分），只作用于因子</li>
<li><b>显著性</b>：NW-t、非重叠抽稀 t、循环移位置换 p、按大类分层 BH-FDR（|IC|≥0.05）</li>
<li><b>成本</b>：按要求不考虑滑点，全部为毛收益、零成本</li>
</ul></div><div>
<h3>综合打分（用户要的「IC、ICIR、分组收益综合考虑」）</h3>
<div class="note" style="margin-top:0"><code>0.28·分位|IC| + 0.28·分位|ICIR| + 0.22·分位|Q5−Q1| + 0.10·分位|qt| + 0.07·分位|NW-t| + 0.05·(IC与ICIR同号)</code><br>
六道关：n≥200 / |IC|≥0.05 / IC与ICIR同号 / 五分组单调且方向与IC一致 / qd与IC同号 / 五组均可计算</div>
<h3>数据可得性的一个区分</h3>
<p style="font-size:13px;color:var(--muted);margin:0">机构日报 T+1 才发布，故 <code>LAG=1</code>；但技术指标由当日收盘 OHLC 算出、收盘后即可得，
强制 LAG=1 属过保守。报告同时给出技术因子 <code>LAG=0</code> 对照（指标口径不变）。</p>
</div></div></div>

<div class="card">
<h2>核心结论（先看这五条）</h2>
<div class="good"><b>① 点名池里最干净的两条，正是你点名的「保险 · 20-30年」：</b><br>
<code>衍生·国债·保险公司·20-30年·截面动量排名N20</code> 与 <code>净买入天数占比N20</code>。
IC 分别为 {f(nom[0]['ic'],4)} / {f(nom[1]['ic'],4)}，ICIR {f(nom[0]['icir'],3)} / {f(nom[1]['icir'],3)}，
Q5−Q1 {f(nom[0]['qd'],3)} / {f(nom[1]['qd'],3)} 点；跨 N=1/5/10/20 <b>IC 与分组收益同向且同步放大</b>，
经济逻辑自洽（保险配置超长债 → 看多 TL）。这与「保险净买入不含一级分销、是干净方向性配置行为」的先验吻合。</div>
<div class="note"><b>② 综合榜第一名不是点名池，但要打折看。</b>
<code>现券·政金债·保险公司·15-20年</code> 得分 {sc.get('score')}，循环移位 p(IC)={sc.get('p_circshift_ic')}、
p(ICIR)={sc.get('p_circshift_icir')}、p(Q5−Q1)={sc.get('p_circshift_qd')} 看着很显著，
但这是从 802 个因子里挑出的最大值——在 802 次检验下期望出现约 8 个 p≤0.01，<b>FDR 显著数仍为 0</b>。</div>
<div class="note"><b>③ IC 高必须与分组收益合看，否则会挑出一堆水平型伪信号。</b>
<code>TL技术·MA120</code>、<code>债券·20年国债</code>、<code>期货·TL主力</code> 的 IC 随 N 单调放大到 0.32~0.43，
但 Q5−Q1 反号或近零——本质是「价格/收益率水平 → 未来价格变动」的机械关系与重叠标签放大，不是预测力。
综合打分里的 qd/qt 项与 qd_sign 关正是为了挡掉这类。</div>
<div class="note"><b>④ 技术因子对 TL 次日方向基本没有线性预测力。</b>
50 条（含你点名的 KDJ(14,3,3)、MA5/20/60、MA20−MA60、MA5−MA20）在 LAG=1 与 LAG=0 两种口径下
IC 都在 ±0.10 以内，且 MA 水平是<b>均值回归</b>（IC 负）而非动量，IC 与 ICIR 常反号。
技术因子更合适的角色是状态/过滤，而不是方向主因子。</div>
<div class="note"><b>⑤ 基金、券商 20-30年 净买入在点名池里明显弱于保险。</b>
点名池 38 条中排名前两名均为保险；基金 20-30年 净买入天数占比 IC={f(nom[7]['ic'],4)}（反向），
券商 20-30年 各衍生因子 IC 多在 ±0.03 内。若把三家强制占位，等于把两条无效因子塞进模型。</div>
</div>

<div class="card">
<h2>五分组收益图（raw / N=1，单位：点）</h2>
<div class="qgrid">{"".join(qcards)}</div>
<div class="sub" style="margin:10px 0 0">Q1→Q5 为因子值由低到高；看多策略只关心头部组（Q5）是否显著高于其余组。红=正收益，绿=负收益（A股习惯）。</div>
</div>

<div class="card">
<h2>综合得分榜（全库前 20）</h2>
<div class="scroll">{table(top_all[:20], cols_main, highlight=lambda r: r['nominated'])}</div>
<div class="sub" style="margin:8px 0 0">★ = 用户点名池；黄底行 = 点名池因子。过全部六道关的仅 {len(qual)} 条，见下表。</div>
<h3>过全部六道关的 {len(qual)} 条</h3>
{table(qual, cols_main)}
</div>

<div class="card">
<h2>点名池全榜（{len(nom)} 条）</h2>
<div class="scroll">{table(nom, cols_main, highlight=lambda r: r['rank'] <= 2)}</div>
</div>

<div class="card">
<h2>跨周期稳定性：IC 与分组收益同向且四周期不翻号的因子（前 20）</h2>
<div class="scroll">{table(cross[:20], cols_cross, highlight=lambda r: r['nom'])}</div>
<div class="sub" style="margin:8px 0 0">共 {len(cross)} 条满足。注意：N 越大 IC/qd 越大主要是<b>重叠标签</b>（y[t] 含 N 天重叠）造成的，不代表预测力增强。</div>
</div>

<div class="card">
<h2>技术因子：LAG=0 对照（口径同，仅滞后按数据可得性区分）</h2>
<div class="two"><div><h3>LAG=0（收盘即可得，前 12）</h3>{table(tech0[:12], cols_main)}</div>
<div><h3>LAG=1（统一口径，前 12）</h3>{table(tech1[:12], cols_main)}</div></div>
<div class="sub" style="margin:10px 0 0">两榜几乎一致，说明统一滞后并没有吃掉多少信息——技术因子弱是<b>结论</b>不是口径损失。</div>
</div>

<div class="card">
<h2>伪信号识别：|IC|≥0.06 但 Q5−Q1 反号或近零（前 14）</h2>
{table(fake, cols_fake)}
</div>

<div class="card">
<h2>各形态 × 周期概况</h2>
{table(overview, cols_over)}
<div class="sub" style="margin:8px 0 0">10006 行检验中仅 1 行 FDR 显著（raw / N=10），按 10006 次检验的期望值属于噪声水平。</div>
</div>

<div class="card">
<h2>诚实刻度与待拍板</h2>
<ul>
<li><b>循环移位零假设</b>：全库最优因子 p(IC)={sc.get('p_circshift_ic')}、p(ICIR)={sc.get('p_circshift_icir')}、p(Q5−Q1)={sc.get('p_circshift_qd')}；
点名池最优 p(IC)={scn.get('p_circshift_ic')}，但 p(ICIR)={scn.get('p_circshift_icir')}、p(Q5−Q1)={scn.get('p_circshift_qd')} 并不稳健。
<b>零假设保留信号成簇与标签重叠结构</b>，不是独立同分布假设。</li>
<li><b>样本天花板</b>：TL 2023-04-21 上市，只有 {M['n_sessions']} 个交易日；Z_WIN=250 使五分组只能在后段约 640 天上做，
日频重叠标签下独立观测数远小于 n。888 天上做多因子合成必踩维度诅咒。</li>
<li><b>全样本选因子 + 全样本回测必然虚高</b>：本表是候选名单与刻度，不是样本外有效性证明。
进入第 2 阶段前建议切样本外（如 2023-04~2025-06 选、2025-07~2026-12 验）。</li>
</ul>
<div class="note"><b>需要你拍板的 4 件事</b>
<ol style="margin:8px 0">
<li>点名池是<b>强制占位</b>（不参与排名竞争），还是只作先验、同样进全库排序？现证据支持「保险留、基金/券商不强制」。</li>
<li>水平型伪信号（价格/收益率水平类）是否明确<b>剔除</b>出候选集？</li>
<li>技术因子接受「只作状态/过滤、不作方向主因子」，还是要我再构造别的技术类（日内、跨品种、量价）？</li>
<li>候选集定几个？我建议事前锁 3~5 个：保险 20-30年 两条 + 全库过关卡里 1~2 条 + 技术占位 1 条。</li>
</ol></div>
</div>

<footer>数据：factor_library.json（875） + tl_tech_factors.json（50，Wind TL.CFE.xlsx OHLC 构造） ·
明细见 tl_factor_screen.json / tl_factor_rank.json · 零成本、无滑点、毛收益口径</footer>
</div></body></html>
"""

with open(OUT, "w", encoding="utf-8") as f:
    f.write(html)
print(f"写出 {OUT}（{os.path.getsize(OUT)/1024:.0f} KB）")
print(f"  跨周期干净因子 {len(cross)} 条，伪信号样本 {len(fake)} 条，五分组图 {len(qcards)} 张")
