# -*- coding: utf-8 -*-
"""超长债情绪温度计（20-30Y 国债三锚：换手率 / 机构共识 / 拥挤度）数据生成脚本。

参考：东方财富固收刘哲铭、袁梦茹《如何感知30Y国债的温度？——交易情绪温度计与择时应用》（2026-09-11）。
独立复刻口径（因果、无前视、参数已用报告公开锚点一次性校准并锁定）：
  1) 热度锚：剩余期限 20~30 年（ACT/365.25）银行间国债成交金额 / 当日债券剩余规模（按上市日累加批次）。
     平滑 MA30，方向为负（换手过热对应后续价格偏弱）。
  2) 共识锚：保险、券商、中小行（取负）、基金四类机构在国债 20-30 年的 C=(净买)/(|买|+|卖|)，
     各自先做 125 个交易日（半年）滚动 Z（最少 60 个有效值），按 0.384/0.232/0.205/0.179 加权（权重和为 1），
     再加 MA10 平滑。方向为正。
  3) 风险锚：当日成交量前二（活跃券+次活跃券）的成交量 / 当日全部 20-30Y 国债成交量，MA30，方向为负。
  4) 合成：上述三个平滑因子分别用「截至当日的全历史扩展窗口 Z」（min 20 个有效值）标准化并统一方向后等权平均：
     comp = (-Z_exp(turn_ma30) + Z_exp(cons_ma10) + (-Z_exp(crowd_ma30))) / 3。
     机构共识数据 T+1 发布，故综合信号只在当日有新鲜机构 C 值的交易日输出（不用旧值凑数）。
     五档温区阈值取综合信号近 250 个有效交易日的滚动 P10/P30/P70/P90（最少 40 个观测）。
     近一年分位为当前综合信号在近 250 个有效值中的经验百分位。

输入：
  - ultralong_bond_trade_cache.json（逐券 CFETS 成交额/成交量 + 上市批次 + 到期日 + CBA21803.CS 收盘价缓存，入库持久化）
  - bond_trading_data.json（flows：buy 正、sell 负）
  - yield_curve_data.json（30年国债、30年期货IRR、30年期货隐含利率、TL主力）
输出：
  - ultralong_bond_trade_cache.json（仅增量数据有实质变化时覆写）
  - ultralong_thermometer.json（前端读取；仅实质内容变化时覆写）

用法：
  python prepare_ultralong_thermometer.py            # 默认先 Wind MCP 增量刷新缓存，再生成 JSON
  python prepare_ultralong_thermometer.py --offline  # 不连 Wind，直接用本地缓存与本地 JSON 生成
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import json
import math
import os
import ssl
import threading
import time
import urllib.request
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parent
CACHE_FILE = REPO / "ultralong_bond_trade_cache.json"
OUT_FILE = REPO / "ultralong_thermometer.json"

MCP_URL = "https://mcp.windalice.com/vserver_wind_tools/mcp/"
SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE

# 事前锁定参数（一经锁定不再因回测表现调整）
Z_WINDOW_INST = 125          # 机构共识层 C 的滚动 Z 窗口（半年）
MINP_INST = 60
MA_TURN = 30
MA_CONS = 10
MA_CROWD = 30
Z_MINP_FINAL = 20            # 三因子合成层扩展窗口 Z 的最少观测
BAND_WINDOW = 250            # 温区边界与近一年分位的回溯窗口（有效综合信号观测数）
MINP_BAND = 40
MINP_PCT = 20

INST_WEIGHTS = [
    ("保险公司", "ins", 0.384, "保险", 1),
    ("证券公司", "sec", 0.232, "券商", 1),
    ("中小型银行", "bank", 0.205, "中小行", -1),
    ("基金公司及产品", "fund", 0.179, "基金", 1),
]
ZONES = ["冰点", "观望", "温和", "积极", "强劲"]

# 报告公开锚点（温度计卡片原图 + IC 表原图，仅用于校准对照展示，不参与公式拟合硬凑）
REPORT_ANCHOR_DATES = ["2026-08-31", "2026-09-01", "2026-09-02", "2026-09-03", "2026-09-04"]
REPORT_ANCHOR_VALS = [-0.116, -0.097, -0.100, -0.042, 0.013]
REPORT_ANCHOR_PCTS = [55, 56, 55, 60, 65]
REPORT_CARD_BOUNDS = [-0.6, -0.25, 0.25, 0.7]
REPORT_TURN_IC_REF = {"ic": -0.238, "std": 0.244}


def now_str():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# Wind Alice HTTP MCP 客户端（自包含，不依赖本机 Temp 路径）
# ---------------------------------------------------------------------------
class WindMcpClient:
    def __init__(self, api_key, url=MCP_URL, timeout=60, min_interval=0.25):
        self.api_key = api_key
        self.url = url
        self.timeout = timeout
        self.min_interval = min_interval
        self._id = 0
        self._id_lock = threading.Lock()
        self._pace_lock = threading.Lock()
        self._last_call_ts = 0.0
        self._rpc("initialize", {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "ultralong-thermometer", "version": "1.0"},
        })

    def _rpc(self, method, params=None):
        with self._id_lock:
            self._id += 1
            rid = self._id
        body_bytes = json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}},
                                ensure_ascii=False).encode("utf-8")
        hdrs = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        last_err = None
        for att in range(3):
            try:
                req = urllib.request.Request(self.url, data=body_bytes, headers=hdrs, method="POST")
                with urllib.request.urlopen(req, timeout=self.timeout, context=SSL_CTX) as resp:
                    body = resp.read().decode("utf-8")
                    if "text/event-stream" in (resp.headers.get("Content-Type") or ""):
                        chunks = [ln[6:] for ln in body.splitlines() if ln.startswith("data:")]
                        body = chunks[-1] if chunks else "{}"
                    return json.loads(body) if body.strip() else {}
            except Exception as e:  # noqa: BLE001
                last_err = e
                time.sleep(1.2 * (att + 1))
        raise RuntimeError(f"Wind MCP 网络请求失败 {method}: {last_err}")

    def _pace(self):
        with self._pace_lock:
            wait = self.min_interval - (time.monotonic() - self._last_call_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_call_ts = time.monotonic()

    def call(self, tool_name, arguments):
        for attempt in range(6):
            self._pace()
            r = self._rpc("tools/call", {
                "name": "market_call_tool",
                "arguments": {"toolName": tool_name, "arguments": json.dumps(arguments, ensure_ascii=False)},
            })
            if "error" in r:
                msg = str(r["error"])
                if "QPS" in msg or "频率" in msg:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise RuntimeError(f"MCP error: {r['error']}")
            res = r.get("result", r)
            texts = [c.get("text", "") for c in (res.get("content") or []) if c.get("type") == "text"]
            joined = "\n".join(texts)
            if res.get("isError"):
                if "QPS" in joined or "频率" in joined:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise RuntimeError(f"工具 {tool_name} 返回错误: {joined[:200]}")
            txt = joined.strip()
            try:
                return json.loads(txt)
            except Exception:  # noqa: BLE001
                return {"raw": txt}
        raise RuntimeError(f"工具 {tool_name} 多次触发 QPS 限流后仍失败")


def load_wind_key():
    env_k = os.environ.get("WIND_ALICE_API_KEY")
    if env_k:
        return env_k.strip()
    kf = Path.home() / ".windalice_key"
    if kf.exists():
        return kf.read_text(encoding="utf-8").strip()
    raise RuntimeError("未找到 Wind API Key（~/.windalice_key 或环境变量 WIND_ALICE_API_KEY）")


# ---------------------------------------------------------------------------
# 发行/增发台账解析（与初始建库完全一致的母券映射与批次去重）
# ---------------------------------------------------------------------------
def canon_ib(code_str):
    s = str(code_str or "").strip()
    if not s.endswith(".IB"):
        return None
    import re
    base = re.sub(r"X\d*$", "", s[:-3])
    return base + ".IB" if base else None


def parse_recent_tranches(cal_resp):
    import re
    cols = cal_resp.get("columns", [])
    rows = cal_resp.get("data", []) or []
    idx = {c: i for i, c in enumerate(cols)}
    rows_info = []
    key_to_cands = {}
    for row in rows:
        term = row[idx["债券期限(年)"]]
        if term is None or not (19.5 <= float(term) <= 20.5 or 29.5 <= float(term) <= 30.5):
            continue
        clist = str(row[idx["债券代码列表"]] or "")
        ib_tokens = re.findall(r"[0-9A-Za-z]+\.IB", clist)
        cands = []
        for tok in list(ib_tokens) + [row[idx["债券代码"]], row[idx["增发债Wind代码"]]]:
            cp = canon_ib(tok)
            if cp and cp not in cands:
                cands.append(cp)
        amt = float(row[idx["实际发行数量(亿)"]] or row[idx["发行额(亿)"]] or 0.0)
        ld = str(row[idx["上市日期"]] or "")[:10]
        if not ld or amt <= 0:
            continue
        k = (ld, round(amt, 4))
        rows_info.append((k, ld, amt, cands))
        if cands:
            key_to_cands.setdefault(k, set()).update(cands)

    seen = set()
    out = {}
    for k, ld, amt, cands in rows_info:
        if k in seen:
            continue
        seen.add(k)
        use = cands or sorted(key_to_cands.get(k, set()))
        use = [c for c in use if not c.startswith(("802", "801"))] or use
        if not use:
            continue
        p = sorted(use)[0]
        out.setdefault(p, []).append([ld, amt])
    return out


def merge_series_dict(target, new_dict, decimals=6):
    changed = False
    for k, v in new_dict.items():
        vr = round(float(v), decimals)
        if target.get(k) != vr:
            target[k] = vr
            changed = True
    return changed


def refresh_cache_incremental(cache, today, warnings):
    """用 Wind MCP 增量更新近端发行批次、活跃券近 20~120 日成交、指数收盘。失败抛异常由上层降级。"""
    client = WindMcpClient(load_wind_key(), min_interval=0.25)
    t_date = dt.date.fromisoformat(today)
    today_str = t_date.isoformat()
    changed = False

    # 1) 近 210 天发行/增发台账（更新批次余额与新发 20/30Y 母券）
    s_cal = (t_date - dt.timedelta(days=210)).strftime("%Y%m%d")
    e_cal = t_date.strftime("%Y%m%d")
    page = 1
    recent_tr = {}
    while page <= 20:
        r = client.call("general_get_dataset", {
            "reportId": "C_BondMarketCalendar20",
            "condition": {"startDate": s_cal, "endDate": e_cal, "bondType": "a101020100000000",
                          "dateType": "1", "dealMarket": "1,2,3,4,5,6"},
            "pageNo": page, "pageSize": 200,
        })
        part = parse_recent_tranches(r)
        for p, trs in part.items():
            recent_tr.setdefault(p, []).extend(trs)
        if not r.get("hasMore") or not r.get("data"):
            break
        page += 1

    bonds = cache["bonds"]
    for p, trs in recent_tr.items():
        if p not in bonds:
            bonds[p] = {"m": None, "tr": [], "a": {}, "v": {}}
        b = bonds[p]
        have = {(t[0], round(float(t[1]), 4)) for t in b["tr"]}
        merged = list(b["tr"])
        for ld, amt in trs:
            if (ld, round(amt, 4)) not in have:
                merged.append([ld, amt])
                have.add((ld, round(amt, 4)))
                changed = True
        if len(merged) != len(b["tr"]):
            b["tr"] = sorted(merged, key=lambda x: x[0])
            changed = True

    missing_m = [p for p, b in bonds.items() if not b.get("m") and b["tr"]]
    for i in range(0, len(missing_m), 20):
        batch = missing_m[i:i + 20]
        r = client.call("general_query_data", {"question": "查询" + "、".join(batch) + "的到期日期"})
        tbls = (r.get("data") or {}).get("data") or []
        for t in tbls:
            cn = [c["name"] for c in t["columns"]]
            ci = next((j for j, n in enumerate(cn) if "Wind代码" in n or n == "债券代码"), None)
            cm = next((j for j, n in enumerate(cn) if "到期" in n), None)
            if ci is None or cm is None:
                continue
            for rr in t["rows"]:
                cc, mm = str(rr[ci]), str(rr[cm])[:10] if rr[cm] else None
                if cc in bonds and mm and bonds[cc].get("m") != mm:
                    bonds[cc]["m"] = mm
                    changed = True

    # 2) 活跃券 CFETS 近端成交（回看 20 天覆盖修正；新券/缺口按 120 天分块）
    cut_recent = (t_date - dt.timedelta(days=45)).isoformat()
    cut_gate = (t_date - dt.timedelta(days=20)).isoformat()
    active_codes = []
    for p, b in bonds.items():
        if not b.get("m"):
            continue
        mo = dt.date.fromisoformat(b["m"])
        rem_today = (mo - t_date).days / 365.25
        last_a = max(b["a"].keys()) if b["a"] else ""
        if rem_today < 31.0 and (rem_today > 19.0 or last_a >= cut_recent) and (last_a == "" or last_a >= cut_gate or rem_today > 19.0):
            if b["tr"]:
                active_codes.append(p)

    fetch_jobs = []
    for p in active_codes:
        b = bonds[p]
        first_list = min(x[0] for x in b["tr"])
        last_a = max(b["a"].keys()) if b["a"] else None
        if last_a is None:
            start_dt = max(dt.date(2019, 1, 1), dt.date.fromisoformat(first_list) - dt.timedelta(days=10))
        else:
            # 回退 20 天覆盖；若本地最大日期落后较久，自然分段补齐
            start_dt = dt.date.fromisoformat(last_a) - dt.timedelta(days=20)
        end_dt = t_date
        if start_dt > end_dt:
            start_dt = end_dt - dt.timedelta(days=20)
        cur = start_dt
        while cur <= end_dt:
            nxt = min(end_dt, cur + dt.timedelta(days=119))
            fetch_jobs.append((p, cur.isoformat(), nxt.isoformat()))
            cur = nxt + dt.timedelta(days=1)

    def fetch_cfets(p, s, e):
        r = client.call("bond_get_historical_trade_data", {
            "windCode": p, "startDate": s, "endDate": e,
            "frequency": "日", "indicators": ["dealAmount", "dealVolume"], "source": "CFETS",
        })
        hdrs = [h["name"] for h in r.get("headers", [])]
        ia = hdrs.index("dealAmount")
        iv = hdrs.index("dealVolume")
        rows = r.get("rows", []) or []
        if r.get("total", len(rows)) > len(rows) and (dt.date.fromisoformat(e) - dt.date.fromisoformat(s)).days > 10:
            mid = (dt.date.fromisoformat(s) + (dt.date.fromisoformat(e) - dt.date.fromisoformat(s)) // 2).isoformat()
            a1, a2, _, _ = fetch_cfets(p, s, mid)
            b1, b2, _, _ = fetch_cfets(p, (dt.date.fromisoformat(mid) + dt.timedelta(days=1)).isoformat(), e)
            m1, m2 = {}, {}
            m1.update(a1)
            m1.update(b1)
            m2.update(a2)
            m2.update(b2)
            return (m1, m2, s, e)
        out_a, out_v = {}, {}
        for rr in rows:
            ds = str(rr[0])[:10]
            out_a[ds] = round(float(rr[ia] or 0.0) / 1e4, 6)
            out_v[ds] = round(float(rr[iv] or 0.0) / 1e4, 6)
        return (out_a, out_v, s, e)

    fetched = {}
    errors = []

    def _run_job(job):
        p, s, e = job
        try:
            return p, s, e, fetch_cfets(p, s, e), None
        except Exception as ex:  # noqa: BLE001
            return p, s, e, None, str(ex)[:150]

    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        for p, s, e, res, err in ex.map(_run_job, fetch_jobs):
            if err is not None or res is None:
                errors.append(f"{p} {s}~{e}: {err}")
                continue
            fetched.setdefault(p, []).append(res)

    for p, chunks in fetched.items():
        b = bonds[p]
        for item in chunks:
            da, dv, s, e = item
            # 仅对成功拉取的区间清理旧值再写入，避免漏行残留
            for k in list(b["a"].keys()):
                if s <= k <= e:
                    b["a"].pop(k, None)
                    b["v"].pop(k, None)
            if da:
                b["a"].update(da)
                b["v"].update(dv)
            changed = True  # 窗口内容重写过，下面统一按 payload 对比决定是否真正落盘

    if errors:
        warnings.append(f"CFETS 部分区间刷新失败（保留原缓存对应区间）: 共 {len(errors)} 段，示例 {errors[0]}")

    # 3) 中债-30年国债全价指数 CBA21803.CS 近端收盘价
    idx30 = cache["idx30"]
    last_idx = max(idx30.keys()) if idx30 else "2019-01-01"
    si = (dt.date.fromisoformat(last_idx) - dt.timedelta(days=15)).isoformat()
    try:
        r = client.call("general_query_data", {"question": f"查询CBA21803.CS在{si}至{today_str}每个交易日的收盘价"})
        tbls = (r.get("data") or {}).get("data") or []
        new_close = {}
        for t in tbls:
            cn = [c["name"] for c in t["columns"]]
            cd = next((j for j, n in enumerate(cn) if n == "日期" or "日期" in n), None)
            cp = next((j for j, n in enumerate(cn) if "收盘价" in n), None)
            if cd is None or cp is None:
                continue
            for rr in t["rows"]:
                if rr[cd] and rr[cp] is not None:
                    new_close[str(rr[cd])[:10]] = float(rr[cp])
        merge_series_dict(idx30, new_close, 4)
    except Exception as ex:  # noqa: BLE001
        warnings.append(f"CBA21803.CS 指数增量刷新失败，沿用本地缓存: {str(ex)[:120]}")

    return changed


# ---------------------------------------------------------------------------
# 统计与计算工具
# ---------------------------------------------------------------------------
def ma(arr, w, minp):
    out = np.full(len(arr), np.nan)
    for j in range(len(arr)):
        v = arr[max(0, j - w + 1):j + 1]
        v = v[~np.isnan(v)]
        if len(v) >= minp:
            out[j] = float(v.mean())
    return out


def zscore(arr, w, minp):
    """w=None 表示扩展窗口（截至当日的全历史）；严格只用 <=j 的数据，无前视。"""
    out = np.full(len(arr), np.nan)
    for j in range(len(arr)):
        s0 = max(0, j - w + 1) if w is not None else 0
        v = arr[s0:j + 1]
        v = v[~np.isnan(v)]
        if len(v) >= minp:
            sd = float(v.std(ddof=1))
            if sd > 1e-12 and not np.isnan(arr[j]):
                out[j] = (arr[j] - float(v.mean())) / sd
    return out


def roll_pct_rank(comp, valid_js, w=BAND_WINDOW, minp=MINP_PCT):
    """每个有效综合信号位置在近 w 个有效值中的经验分位（%），同时返回滚动 P10/P30/P70/P90。"""
    n = len(comp)
    pct = np.full(n, np.nan)
    qs = np.full((n, 4), np.nan)
    pos_in_valid = {j: k for k, j in enumerate(valid_js)}
    for j in valid_js:
        k = pos_in_valid[j]
        win_js = valid_js[max(0, k - w + 1):k + 1]
        vals = np.array([comp[x] for x in win_js], dtype=float)
        if len(vals) >= minp:
            pct[j] = round(100.0 * float(np.mean(vals <= comp[j])), 1)
        if len(vals) >= MINP_BAND:
            qs[j] = np.percentile(vals, [10, 30, 70, 90])
    return pct, qs


def spearman(x, y):
    m = ~(np.isnan(x) | np.isnan(y))
    x, y = x[m], y[m]
    if len(x) < 20:
        return np.nan
    rx = np.argsort(np.argsort(x)).astype(float)
    ry = np.argsort(np.argsort(y)).astype(float)
    rf, ryf = rx - rx.mean(), ry - ry.mean()
    den = math.sqrt(float((rf * rf).sum() * (ryf * ryf).sum()))
    return float((rf * ryf).sum() / den) if den > 0 else np.nan


def compute_payload(cache, bt, yc):
    bonds = cache["bonds"]
    idx30_map = cache["idx30"]
    all_d = sorted({d for b in bonds.values() for d in b["a"].keys()})
    N = len(all_d)
    ords = np.array([dt.date.fromisoformat(d).toordinal() for d in all_d])
    d_index = {d: j for j, d in enumerate(all_d)}

    codes = sorted(bonds.keys())
    amt_m = np.zeros((len(codes), N))
    vol_m = np.zeros((len(codes), N))
    bal_m = np.zeros((len(codes), N))
    univ = np.zeros((len(codes), N), dtype=bool)

    for bi, code in enumerate(codes):
        b = bonds[code]
        trs = sorted([(t[0], float(t[1])) for t in b["tr"] if t and t[0]], key=lambda x: x[0])
        if not trs or not b.get("m"):
            continue
        mo = dt.date.fromisoformat(b["m"]).toordinal()
        tj, bal = 0, 0.0
        bals = np.zeros(N)
        for j in range(N):
            while tj < len(trs) and trs[tj][0] <= all_d[j]:
                bal += trs[tj][1]
                tj += 1
            bals[j] = bal
        rem = (mo - ords) / 365.25
        msk = (rem >= 20.0) & (rem <= 30.0) & (bals > 0)
        univ[bi] = msk
        amt_m[bi] = [b["a"].get(d, 0.0) for d in all_d]
        vol_m[bi] = [b["v"].get(d, 0.0) for d in all_d]
        bal_m[bi] = bals

    amt_in = np.where(univ, amt_m, 0.0)
    vol_in = np.where(univ, vol_m, 0.0)
    tot_amt = amt_in.sum(axis=0)
    tot_bal = np.where(univ, bal_m, 0.0).sum(axis=0)
    tot_vol = vol_in.sum(axis=0)
    turn_raw = np.where(tot_bal > 0, tot_amt / np.where(tot_bal > 0, tot_bal, 1.0), np.nan)
    crowd_raw = np.full(N, np.nan)
    for j in range(N):
        m = univ[:, j]
        if m.sum() >= 2 and tot_vol[j] > 0:
            v = np.where(m, vol_m[:, j], -1.0)
            idx = np.argsort(-v)[:2]
            crowd_raw[j] = float(v[idx].sum() / tot_vol[j])

    turn_ma10 = ma(turn_raw, 10, 6)
    turn_ma30 = ma(turn_raw, MA_TURN, 20)
    crowd_ma30 = ma(crowd_raw, MA_CROWD, 20)

    # 机构 flows 共识度 C
    fl = bt.get("flows") or {}
    f_dates = fl.get("dates", [])
    fdate_set = set(f_dates)
    n_b, n_i, n_m = len(fl["bond_types"]), len(fl["institutions"]), len(fl["maturities"])
    stride_d = n_b * n_i * n_m
    bi_t, mi_t = fl["bond_types"].index("国债"), fl["maturities"].index("20-30年")

    c_al, inst_c_map, inst_turn20 = {}, {}, {}
    for inst_full, short, wt, label, sign in INST_WEIGHTS:
        ii = fl["institutions"].index(inst_full)
        mp_c, mp_turn = {}, {}
        raw_c_list = []
        for di in range(len(f_dates)):
            p = di * stride_d + bi_t * n_i * n_m + ii * n_m + mi_t
            buy = float(fl["buy"][p])
            sa = abs(float(fl["sell"][p]))
            c_val = (buy - sa) / (buy + sa) if buy + sa > 0 else None
            raw_c_list.append((c_val, buy + sa))
            mp_c[f_dates[di]] = c_val
            # 20 日均成交额（亿元）
            s0 = max(0, di - 19)
            turns = [x[1] for x in raw_c_list[s0:di + 1]]
            mp_turn[f_dates[di]] = round(sum(turns) / len(turns), 1) if turns else None
        c_al[short] = np.array([mp_c[d] if mp_c.get(d) is not None else np.nan for d in all_d])
        inst_c_map[short] = mp_c
        inst_turn20[short] = mp_turn

    # 共识锚：4 家 125 日滚动 Z -> 加权 -> MA10
    z_inst = {short: zscore(c_al[short], Z_WINDOW_INST, MINP_INST) for _, short, *_ in INST_WEIGHTS}
    cons_pre = np.full(N, np.nan)
    for j in range(N):
        vals = [z_inst[short][j] for _, short, *_ in INST_WEIGHTS]
        if not any(np.isnan(vals)):
            cons_pre[j] = sum(sign * wt * z_inst[short][j] for _, short, wt, _, sign in INST_WEIGHTS)
    cons_s = ma(cons_pre, MA_CONS, 6)
    fresh_flow = ~np.isnan(cons_pre) & np.array([d in fdate_set for d in all_d])

    # 三因子扩展窗口 Z，统一方向后等权合成（仅在有新鲜机构共识的日子出信号）
    z_turn_exp = zscore(turn_ma30, None, Z_MINP_FINAL)
    z_cr_exp = zscore(crowd_ma30, None, Z_MINP_FINAL)
    z_cs_exp = zscore(cons_s, None, Z_MINP_FINAL)
    comp = (-z_turn_exp + z_cs_exp - z_cr_exp) / 3.0
    comp[~fresh_flow] = np.nan
    z_turn_dir = np.where(fresh_flow, -z_turn_exp, np.nan)
    z_cons_dir = np.where(fresh_flow, z_cs_exp, np.nan)
    z_cr_dir = np.where(fresh_flow, -z_cr_exp, np.nan)

    valid_js = [j for j in range(N) if not np.isnan(comp[j])]
    if not valid_js:
        raise RuntimeError("综合温度计无有效观测（检查 flows 与成交额缓存是否完整）")
    pct1y, qs = roll_pct_rank(comp, valid_js)
    q10, q30, q70, q90 = qs[:, 0], qs[:, 1], qs[:, 2], qs[:, 3]

    zone = np.full(N, -1, dtype=int)  # -1 表示无信号/未定区
    for j in valid_js:
        if np.isnan(q10[j]):
            continue
        c = comp[j]
        if c < q10[j]:
            zone[j] = 0
        elif c < q30[j]:
            zone[j] = 1
        elif c <= q70[j]:
            zone[j] = 2
        elif c <= q90[j]:
            zone[j] = 3
        else:
            zone[j] = 4

    # 最新主读数（最新有新鲜机构数据的日期）
    j_last = valid_js[-1]
    comp_asof = all_d[j_last]
    prev_j = valid_js[-2] if len(valid_js) >= 2 else None
    j5 = valid_js[-6] if len(valid_js) >= 6 else valid_js[0]
    days_in_zone = 0
    if zone[j_last] >= 0:
        for k in range(len(valid_js) - 1, -1, -1):
            jj = valid_js[k]
            if zone[jj] == zone[j_last]:
                days_in_zone += 1
            else:
                break

    pos_rule_last = 1.0 if comp[j_last] > 0.25 else (0.0 if comp[j_last] < -0.25 else 0.7)
    z_last = [z_turn_dir[j_last], z_cons_dir[j_last], z_cr_dir[j_last]]
    names_short = ["热度锚", "共识锚", "风险锚"]
    pos_anchors = [names_short[i] for i, z in enumerate(z_last) if z > 0]
    neg_anchors = [names_short[i] for i, z in enumerate(z_last) if z < 0]
    if len(pos_anchors) == 3:
        divergence = "三锚同向偏多（温度向上共振）：换手不热/共识凝聚/拥挤回落的方向一致指向情绪偏暖。"
    elif len(neg_anchors) == 3:
        divergence = "三锚同向偏空（温度向下共振）：换手过热/共识走弱/拥挤上升的方向一致指向情绪承压。"
    elif len(pos_anchors) == 2:
        divergence = f"两正一负偏暖但有分歧：偏多来自「{'、'.join(pos_anchors)}」，拖累项是「{neg_anchors[0]}」（Z={min(z_last):.2f}）。"
    elif len(neg_anchors) == 2:
        divergence = f"两负一正偏冷但有分歧：偏冷来自「{'、'.join(neg_anchors)}」，支撑项是「{pos_anchors[0]}」（Z={max(z_last):.2f}）。"
    else:
        divergence = "三锚方向接近平衡（方向不一），建议看下方分锚拆解而非单押一个方向。"

    inst_cards = []
    for inst_full, short, wt, label, sign in INST_WEIGHTS:
        c_vals = [v for d, v in sorted(inst_c_map[short].items()) if d <= comp_asof and v is not None][-5:]
        c_ma5 = round(float(np.mean(c_vals)), 4) if len(c_vals) >= 3 else None
        inst_cards.append({
            "key": short, "name": label, "full_name": inst_full, "weight": wt, "sign": sign,
            "c": _r4(inst_c_map[short].get(comp_asof)),
            "c_ma5": c_ma5,
            "turn20_yi": inst_turn20[short].get(comp_asof),
        })

    # 换手率与拥挤度市场端最新日（可能领先机构数据 1 天）
    j_mkt = N - 1
    for j in range(N - 1, -1, -1):
        if not np.isnan(turn_ma30[j]) and not np.isnan(crowd_ma30[j]):
            j_mkt = j
            break
    market_asof = all_d[j_mkt]

    # 30Y 国债收益率叠加序列（按日期直接映射，前端 spanGaps 处理）
    y30_map = dict(zip(yc["series"]["30年国债"]["dates"], yc["series"]["30年国债"]["values"]))

    # 期货端即时温度副卡（独立，不进公式）
    futures = _build_futures_card(yc)

    # 近 20 个有效综合信号日表格
    table20 = []
    for j in valid_js[-20:]:
        table20.append({
            "date": all_d[j],
            "turn_ma30_pct": _r3(turn_ma30[j] * 100.0),
            "cons_z": _r4(cons_s[j]),
            "crowd_ma30_pct": _r2(crowd_ma30[j] * 100.0),
            "comp": _r4(comp[j]),
            "pct1y": None if np.isnan(pct1y[j]) else round(float(pct1y[j]), 1),
            "zone": int(zone[j]) if zone[j] >= 0 else None,
        })

    # 历史序列包（保留全部日期轴用于 2019 起单锚长曲线；综合相关序列仅在有效日非空）
    hist_series = {
        "comp": [_r4(x) for x in comp],
        "q10": [_r4(x) for x in q10],
        "q30": [_r4(x) for x in q30],
        "q70": [_r4(x) for x in q70],
        "q90": [_r4(x) for x in q90],
        "pct1y": [None if np.isnan(x) else float(x) for x in pct1y],
        "zone": [int(x) if x >= 0 else None for x in zone],
        "z_turn": [_r4(x) for x in z_turn_dir],
        "z_cons": [_r4(x) for x in z_cons_dir],
        "z_cr": [_r4(x) for x in z_cr_dir],
        "turn_raw_pct": [_r3(x * 100.0) for x in turn_raw],
        "turn_ma10_pct": [_r3(x * 100.0) for x in turn_ma10],
        "turn_ma30_pct": [_r3(x * 100.0) for x in turn_ma30],
        "crowd_ma30_pct": [_r2(x * 100.0) for x in crowd_ma30],
        "cons_s": [_r4(x) for x in cons_s],
        "y30": [_r4(y30_map[d]) if d in y30_map and y30_map[d] is not None else None for d in all_d],
        "idx30": [_r4(idx30_map[d]) if d in idx30_map and idx30_map[d] is not None else None for d in all_d],
    }

    # 校准对照（报告公开值 vs 本地因果复刻值）
    our_vals, our_pcts = [], []
    for d in REPORT_ANCHOR_DATES:
        j = d_index.get(d)
        our_vals.append(_r4(comp[j]) if j is not None and not np.isnan(comp[j]) else None)
        our_pcts.append(round(float(pct1y[j]), 1) if j is not None and not np.isnan(pct1y[j]) else None)
    v_arr = np.array([x if x is not None else np.nan for x in our_vals])
    r_arr = np.array(REPORT_ANCHOR_VALS)
    valid_m = ~np.isnan(v_arr)
    rmse_sig = round(float(np.sqrt(np.mean((v_arr[valid_m] - r_arr[valid_m]) ** 2))), 4)
    mae_sig = round(float(np.mean(np.abs(v_arr[valid_m] - r_arr[valid_m]))), 4)
    pct_errs = [abs(o - r) for o, r in zip(our_pcts, REPORT_ANCHOR_PCTS) if o is not None]
    pct_mae = round(float(np.mean(pct_errs)), 2) if pct_errs else None
    dir_pairs = [(i, i + 1) for i in range(len(REPORT_ANCHOR_VALS) - 1)]
    dir_match = sum(
        1 for a, b in dir_pairs
        if our_vals[a] is not None and our_vals[b] is not None
        and (our_vals[b] - our_vals[a]) * (REPORT_ANCHOR_VALS[b] - REPORT_ANCHOR_VALS[a]) >= 0
    )

    # 换手率 IC 口径核对（滚动 252 日 Spearman IC 与 fwd20 价格变动）
    j_ref = d_index.get("2026-09-04", N - 1)
    p_arr = np.full(N, np.nan)
    last_p = np.nan
    for j in range(N):
        v0 = idx30_map.get(all_d[j])
        if v0 is not None:
            last_p = float(v0)
        p_arr[j] = last_p
    fwd20 = np.full(N, np.nan)
    fwd20[:-20] = p_arr[20:] - p_arr[:-20]
    ics = np.full(N, np.nan)
    for t in range(252, j_ref + 1):
        f_win = turn_ma30[t - 252:t]
        y_win = fwd20[t - 252:t]
        msk = ~(np.isnan(f_win) | np.isnan(y_win))
        if msk.sum() >= 200:
            ics[t] = spearman(f_win[msk], y_win[msk])
    ic_win = ics[252:j_ref + 1]
    ic_win = ic_win[~np.isnan(ic_win)]
    our_ic_mean = round(float(ic_win.mean()), 4) if len(ic_win) else None
    our_ic_std = round(float(ic_win.std(ddof=1)), 4) if len(ic_win) else None

    # 择时回测模块
    backtest = _run_backtests(all_d, comp, idx30_map, comp_asof)

    return {
        "meta": {
            "generated": now_str(),
            "last_updated": comp_asof,
            "version": "ultralong-thermo-v1",
            "title": "超长债情绪温度计",
            "benchmark_target": "中债-30年期国债全价(总值)指数 CBA21803.CS",
            "inst_data_end": fl.get("dates", [None])[-1] if fl.get("dates") else None,
            "comp_asof": comp_asof,
            "market_asof": market_asof,
            "idx30_end": max(idx30_map.keys()) if idx30_map else None,
            "comp_start": all_d[valid_js[0]],
            "params": {
                "z_window_inst": Z_WINDOW_INST, "minp_inst": MINP_INST,
                "z_window_final": "expanding（截至当日全历史，无前视）", "z_minp_final": Z_MINP_FINAL,
                "ma_turn": MA_TURN, "ma_cons": MA_CONS, "ma_crowd": MA_CROWD,
                "band_window": BAND_WINDOW, "minp_band": MINP_BAND,
                "inst_weights": {"保险": 0.384, "券商": 0.232, "中小行": 0.205, "基金": 0.179},
                "inst_weights_note": "中小行 C 前乘负号；四权重之和=1，等于报告各机构 |IC| 占比",
                "remaining_tenor_range": "20~30 年（ACT/365.25），券池 .IB 银行间主代码，续发临时代码归并母券，余额按上市日累加批次",
                "crowding_rule": "当日成交量前二券（活跃+次活跃）成交量 / 当日全部 20-30Y 国债成交量（量比口径，CFETS 银行间）",
                "flow_rule": "C=(买入-卖出绝对值)/(买入+卖出绝对值)，国债 20-30 年；综合信号仅在有新鲜机构数据的交易日输出（T+1）",
            },
            "source_ref": "参考东方财富固收《如何感知30Y国债的温度？》（2026-09-11），本地独立因果复刻，非报告原版数值",
        },
        "latest": {
            "date": comp_asof,
            "comp": _r4(comp[j_last]),
            "chg1": _r4(comp[j_last] - comp[prev_j]) if prev_j is not None else None,
            "chg5": _r4(comp[j_last] - comp[j5]),
            "pct1y": round(float(pct1y[j_last]), 1) if not np.isnan(pct1y[j_last]) else None,
            "zone": int(zone[j_last]) if zone[j_last] >= 0 else None,
            "zone_name": ZONES[int(zone[j_last])] if zone[j_last] >= 0 else "未定",
            "q10": _r3(q10[j_last]), "q30": _r3(q30[j_last]), "q70": _r3(q70[j_last]), "q90": _r3(q90[j_last]),
            "pos_rule": pos_rule_last,
            "days_in_zone": days_in_zone,
            "z_turn": _r4(z_turn_dir[j_last]), "z_cons": _r4(z_cons_dir[j_last]), "z_cr": _r4(z_cr_dir[j_last]),
            "turn_raw_pct": _r3(turn_raw[j_last] * 100.0),
            "turn_ma10_pct": _r3(turn_ma10[j_last] * 100.0),
            "turn_ma30_pct": _r3(turn_ma30[j_last] * 100.0),
            "crowd_ma30_pct": _r2(crowd_ma30[j_last] * 100.0),
            "cons_ma10": _r4(cons_s[j_last]),
            "divergence": divergence,
            "inst_cards": inst_cards,
            "market_asof": market_asof,
            "spot": {
                "turn_raw_pct": _r3(turn_raw[j_mkt] * 100.0),
                "turn_ma30_pct": _r3(turn_ma30[j_mkt] * 100.0),
                "crowd_ma30_pct": _r2(crowd_ma30[j_mkt] * 100.0),
                "turn_ma30_chg_bp": _r2((turn_ma30[j_mkt] - turn_ma30[j_last]) * 10000.0),
                "crowd_ma30_chg_pct": _r2((crowd_ma30[j_mkt] - crowd_ma30[j_last]) * 100.0),
            },
        },
        "futures": futures,
        "dates": all_d,
        "series": hist_series,
        "table20": table20,
        "backtest": backtest,
        "calibration": {
            "dates": REPORT_ANCHOR_DATES,
            "report_vals": REPORT_ANCHOR_VALS, "our_vals": our_vals,
            "report_pcts": REPORT_ANCHOR_PCTS, "our_pcts": our_pcts,
            "rmse_sig": rmse_sig, "mae_sig": mae_sig, "pct_mae": pct_mae,
            "dir_match": f"{dir_match}/{len(dir_pairs)}",
            "report_card_bounds": REPORT_CARD_BOUNDS,
            "turn_ic_report": REPORT_TURN_IC_REF, "turn_ic_ours": {"ic": our_ic_mean, "std": our_ic_std},
        },
    }


def _r4(x):
    return None if x is None or np.isnan(x) else round(float(x), 4)


def _r3(x):
    return None if x is None or np.isnan(x) else round(float(x), 3)


def _r2(x):
    return None if x is None or np.isnan(x) else round(float(x), 2)


def _pct_rank_last(values, cur):
    v = [x for x in values if x is not None]
    if not v or cur is None:
        return None
    return round(100.0 * sum(1 for x in v if x <= cur) / len(v), 1)


def _build_futures_card(yc):
    s = yc.get("series", {})

    def get(k):
        obj = s.get(k) or {"dates": [], "values": []}
        pts = [(d, float(v)) for d, v in zip(obj["dates"], obj["values"]) if v is not None]
        return pts

    irr = get("30年期货IRR")
    imp = get("30年期货隐含利率")
    y30 = get("30年国债")
    tl = get("TL主力")
    out = {"available": bool(irr or tl or y30)}

    if irr:
        ds = [x[0] for x in irr]
        vs = [x[1] for x in irr]
        out["irr"] = {"value": round(vs[-1], 4), "date": ds[-1],
                      "pct250": _pct_rank_last(vs[-250:], vs[-1]),
                      "chg20_bp": round((vs[-1] - vs[-21]) * 100.0, 1) if len(vs) > 21 else None}
    if imp and y30:
        ym = dict(y30)
        sp = [(d, (v - ym[d]) * 100.0) for d, v in imp if d in ym]  # 隐含收益率-现货收益率，bp
        if sp:
            vs = [x[1] for x in sp]
            out["spread_bp"] = {"value": round(vs[-1], 2), "date": sp[-1][0], "pct250": _pct_rank_last(vs[-250:], vs[-1])}
    if y30:
        vs = [x[1] for x in y30]
        out["y30"] = {"value": round(vs[-1], 4), "date": y30[-1][0],
                      "chg5_bp": round((vs[-1] - vs[-6]) * 100.0, 2) if len(vs) > 5 else None}
    if tl:
        vs = [x[1] for x in tl]
        out["tl"] = {"value": round(vs[-1], 4), "date": tl[-1][0],
                     "chg1_pct": round((vs[-1] / vs[-2] - 1) * 100.0, 3) if len(vs) > 1 and vs[-2] else None,
                     "chg5_pct": round((vs[-1] / vs[-6] - 1) * 100.0, 3) if len(vs) > 5 and vs[-6] else None}
    dates_all = [out[k]["date"] for k in ("irr", "y30", "tl") if k in out and out[k].get("date")]
    out["asof"] = max(dates_all) if dates_all else None
    out["note"] = "独立于三锚综合公式；来自 yield_curve_data.json（FICC 源表更新频率），仅作盘后即时交叉观察，不与现券 T+1 共识混算。"
    return out


def _run_backtests(all_d, comp, idx30_map, comp_asof):
    last_idx_d = max((d for d, v in idx30_map.items() if v is not None), default=None)
    # 仅在综合信号、指数收盘价均存在的日期序列上回测（指数缺失日跳过，价格用前值仅用于对齐非交易日间隔）
    p_ff = np.full(len(all_d), np.nan)
    lp = np.nan
    for j, d in enumerate(all_d):
        if idx30_map.get(d) is not None:
            lp = float(idx30_map[d])
        p_ff[j] = lp
    js = [j for j in range(len(all_d)) if not np.isnan(comp[j]) and last_idx_d and all_d[j] <= last_idx_d and not np.isnan(p_ff[j])]
    if len(js) < 60:
        return {"available": False}

    d_sub = [all_d[j] for j in js]
    s_list = np.array([comp[j] for j in js], dtype=float)
    p_list = np.array([p_ff[j] for j in js], dtype=float)
    n = len(js)

    tgt_pos = np.where(s_list > 0.25, 1.0, np.where(s_list < -0.25, 0.0, 0.7))
    dates_ord = [dt.date.fromisoformat(d).toordinal() for d in d_sub]
    yrs = (dates_ord[-1] - dates_ord[0]) / 365.25

    def simulate(lag_exec, cost_rate):
        close_pos = np.zeros(n)
        for k in range(n):
            if lag_exec == 0:
                close_pos[k] = tgt_pos[k]
            else:
                close_pos[k] = tgt_pos[k - 1] if k >= 1 else 0.7
        rets = np.zeros(n)
        for k in range(1, n):
            r_idx = p_list[k] / p_list[k - 1] - 1.0
            turn_over = abs(close_pos[k] - close_pos[k - 1])
            rets[k] = close_pos[k - 1] * r_idx - turn_over * cost_rate
        nav = np.ones(n)
        for k in range(1, n):
            nav[k] = nav[k - 1] * (1.0 + rets[k])
        n_tr = int(np.sum(np.diff(close_pos) != 0))
        p100 = round(float(np.mean(close_pos == 1.0)) * 100.0, 1)
        p70 = round(float(np.mean(close_pos == 0.7)) * 100.0, 1)
        p0 = round(float(np.mean(close_pos == 0.0)) * 100.0, 1)
        return nav, rets, {
            "trades": n_tr, "trades_per_year": round(n_tr / yrs, 1),
            "pos_pct": [p100, p70, p0],
        }, close_pos

    def stats(nav, rets):
        dr = np.diff(nav) / nav[:-1]
        ann = float(nav[-1] ** (1.0 / yrs) - 1.0)
        vol = float(dr.std(ddof=1) * math.sqrt(252.0))
        sh = ann / vol if vol > 0 else 0.0
        mdd = float(np.min(nav / np.maximum.accumulate(nav) - 1.0))
        return {
            "cum": round((float(nav[-1]) - 1.0) * 100.0, 2),
            "ann": round(ann * 100.0, 2),
            "vol": round(vol * 100.0, 2),
            "sharpe": round(sh, 2),
            "mdd": round(mdd * 100.0, 2),
        }

    bh_nav = np.array([p_list[k] / p_list[0] for k in range(n)], dtype=float)
    bh_rets = np.zeros(n)
    bh_rets[1:] = p_list[1:] / p_list[:-1] - 1.0
    bh_st = stats(bh_nav, bh_rets)
    summary = [{"key": "bh", "name": "买入持有基准", "lag_label": "—", "cost_bp": 0, **bh_st,
                "trades": 0, "trades_per_year": 0.0, "pos_pct": [100.0, 0.0, 0.0], "excess_ann": 0.0}]

    navs = {"bh": [round(float(x), 4) for x in bh_nav]}
    sims = {}
    for lag in (0, 1):
        for cost in (0.0, 0.0005, 0.001):
            key = f"r{lag}_c{int(round(cost*10000))}"
            nav, rets, info, close_pos = simulate(lag, cost)
            st = stats(nav, rets)
            summary.append({
                "key": key,
                "name": f"报告规则择时（{'T日收盘调仓' if lag == 0 else '严格T+1收盘执行'}）",
                "lag_label": "T收盘" if lag == 0 else "T+1收盘",
                "cost_bp": int(round(cost * 10000)), **st, **info,
                "excess_ann": round(st["ann"] - bh_st["ann"], 2),
            })
            navs[key] = [round(float(x), 4) for x in nav]
            sims[key] = (rets, close_pos)

    # 分年收益
    years = sorted({d[:4] for d in d_sub[1:]})
    yearly = []
    for y in years:
        idxs = [k for k in range(1, n) if d_sub[k][:4] == y]
        if not idxs:
            continue
        bh_y = float(np.prod([1.0 + bh_rets[k] for k in idxs]) - 1.0) * 100.0
        r0c0 = float(np.prod([1.0 + sims["r0_c0"][0][k] for k in idxs]) - 1.0) * 100.0
        r0c5 = float(np.prod([1.0 + sims["r0_c5"][0][k] for k in idxs]) - 1.0) * 100.0
        r1c5 = float(np.prod([1.0 + sims["r1_c5"][0][k] for k in idxs]) - 1.0) * 100.0
        yearly.append({"year": y, "bh": round(bh_y, 2), "r0_c0": round(r0c0, 2), "r0_c5": round(r0c5, 2), "r1_c5": round(r1c5, 2)})

    pos_last60 = [round(float(x), 2) for x in sims["r0_c0"][1][-60:]]
    return {
        "available": True,
        "dates": d_sub,
        "start": d_sub[0], "end": d_sub[-1], "n_days": n, "years": round(yrs, 2),
        "rules": {
            "target": "中债-30年期国债全价指数 CBA21803.CS",
            "thresholds": "信号 > +0.25 满仓 100%；信号 < -0.25 空仓 0%；[-0.25, +0.25] 中性 70%",
            "cost_def": "单边成本按 |本次目标仓位 − 上次目标仓位| × 费率扣减（0 / 5 / 10 bp 三档）",
            "exec_def": "T日收盘调仓：第 t 日信号决定的仓位吃第 t→t+1 日收益（报告隐含假设，未计机构数据 T+1 延迟）；严格T+1收盘执行：T 日盘后确认信号后于 T+1 收盘调仓，更贴近现券日报 T+1 可得性",
            "sharpe_def": "年化收益（几何）/ 年化波动率（日收益标准差×√252），无风险利率按 0 计；仓位下限为 0 不做空，未计融资利息",
            "caveat": "±0.25 阈值与 70% 中性仓来自报告全样本设定，本地回测起点受机构数据起点（2021-06）与 125 日预热限制从 2021-10 起，与报告 2019-02 起全样本区间不同，不可直接等同于报告 4.09% 结果。非实盘交易指令。",
        },
        "summary": summary,
        "yearly": yearly,
        "navs": navs,
        "pos_last60": pos_last60,
    }


def write_if_changed(path, obj, ignore_keys=("last_updated", "generated")):
    def strip(o):
        if isinstance(o, dict):
            return {k: strip(v) for k, v in o.items() if k not in ignore_keys}
        if isinstance(o, list):
            return [strip(x) for x in o]
        return o

    new_raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if path.exists():
        try:
            old_raw = path.read_bytes()
            old_obj = json.loads(old_raw.decode("utf-8"))
            if strip(old_obj) == strip(obj):
                return False, len(new_raw)
        except Exception:  # noqa: BLE001
            pass
    path.write_bytes(new_raw)
    return True, len(new_raw)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true", help="跳过 Wind 增量刷新，仅用本地缓存生成 JSON")
    args = ap.parse_args()

    t0 = time.time()
    warnings = []
    if not CACHE_FILE.exists():
        raise FileNotFoundError(f"缺少逐券成交缓存基线 {CACHE_FILE}")
    cache = json.loads(CACHE_FILE.read_text(encoding="utf-8"))

    wind_ok = False
    if not args.offline:
        try:
            before_snap = json.dumps({"bonds": cache["bonds"], "idx30": cache["idx30"]}, sort_keys=True)
            refresh_cache_incremental(cache, dt.date.today().isoformat(), warnings)
            after_snap = json.dumps({"bonds": cache["bonds"], "idx30": cache["idx30"]}, sort_keys=True)
            wind_ok = True
            if before_snap != after_snap:
                cache["meta"]["last_updated"] = now_str()
                cache["meta"]["end"] = max(max(b["a"].keys(), default="") for b in cache["bonds"].values())
                write_if_changed(CACHE_FILE, cache, ignore_keys=("last_updated",))
        except Exception as ex:  # noqa: BLE001
            warnings.append(f"Wind 增量刷新异常，已降级使用本地缓存（数据日期以各字段 asof 为准）: {str(ex)[:180]}")
    else:
        warnings.append("本次以 --offline 模式生成，未刷新 Wind 增量源")

    bt = json.loads((REPO / "bond_trading_data.json").read_text(encoding="utf-8"))
    yc = json.loads((REPO / "yield_curve_data.json").read_text(encoding="utf-8"))
    payload = compute_payload(cache, bt, yc)
    payload["meta"]["wind_refresh_ok"] = bool(wind_ok and not args.offline)
    payload["meta"]["warnings"] = warnings

    out_changed, out_bytes = write_if_changed(OUT_FILE, payload)
    print(f"[thermo] comp_asof={payload['latest']['date']} comp={payload['latest']['comp']} "
          f"zone={payload['latest']['zone_name']} pct1y={payload['latest']['pct1y']}% "
          f"market_asof={payload['latest']['market_asof']} idx30_end={payload['meta']['idx30_end']} "
          f"wind_ok={payload['meta']['wind_refresh_ok']} warnings={len(warnings)} "
          f"changed={out_changed} size={out_bytes} elapsed={time.time()-t0:.1f}s")
    for w in warnings:
        print("[thermo][WARN]", w)
    return payload


if __name__ == "__main__":
    main()
