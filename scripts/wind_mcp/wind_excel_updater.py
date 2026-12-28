# -*- coding: utf-8 -*-
"""用 Wind Alice MCP 接口更新 FICC 原始数据文件（纯数值版，彻底摆脱 Excel 插件刷新）。

默认工作目录（work_dir）下产出/维护：
  1. FICC原始数据（现券）.xlsx            55+ 只个券中债到期估值收益率 + 最新剩余期限
  2. FICC原始数据（衍生品、收益率曲线）.xlsx  基准 / IRS / 价格数据 / 期货 / 债券 五个 sheet
  3. TL.CFE.xlsx                          TL 主连后复权 OHLC + 涨跌幅/成交额/成交量（sheet 名 file）
  4. TL_1min.csv                          TL.CFE 主连 1 分钟 OHLC + 成交量（持续累积、自动去重）

设计要点：
  - 历史底座 = 原文件缓存值 ∪ 本地工作副本缓存；Wind 接口只负责刷新缺口与最新增量，绝不把空值写成 0。
  - 债券估值走 general_query_data（绕开 bond_get_valuation 的 VALUATION 额度池）：
    缓存充足的债券每次只拉最近 18 天（5 只一组，远低于 100 行截断上限）；
    缓存不足或 --add-bond 新增的债券按 89 天一段自动回填当年全部中债估值。
  - EDB 指标全部使用预先验证过的固定代码（wind_excel_edb_config.json），MA10 由本地按 10 个有效交易日均值计算；
    IRS 直接按 M1004126 / M1004127 / M1004130 全量重建，修复原表日期公式错位。
  - 客户端内置全局限速与 QPS 自动退避重试；单组取数失败仅记警告并用缓存兜底，不拖垮整次更新。
  - 不在脚本或 git 仓库中保存 API Key。读取顺序：--api-key > 环境变量 WIND_ALICE_API_KEY
    > 密钥文件（默认 ~/.windalice_key）> work_dir/api_key.txt。
"""
import argparse
import csv
import datetime as dt
import json
import os
import shutil
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import openpyxl

MCP_URL = "https://mcp.windalice.com/vserver_wind_tools/mcp/"
DEFAULT_WORK_DIR = r"C:/Users/lihaoran/AppData/Local/Temp/ficc_pipeline/wind_excel"
DEFAULT_ORIG_DIR = r"D:/工作1/研究课题/收益率曲线"
DEFAULT_DESKTOP = r"C:/Users/lihaoran/Desktop"
KEY_FILE_DEFAULT = str(Path.home() / ".windalice_key")

BOND_FILE_NAME = "FICC原始数据（现券）.xlsx"
CURVE_FILE_NAME = "FICC原始数据（衍生品、收益率曲线）.xlsx"
TL_DAILY_NAME = "TL.CFE.xlsx"
TL_1MIN_NAME = "TL_1min.csv"

TL_DAILY_HEADERS = [
    "代码", "名称", "日期", "开盘价(元)", "最高价(元)", "最低价(元)",
    "收盘价(元)", "涨跌幅", "成交额(百万)", "成交量(股)",
]


class WindMcpClient:
    """直连 wind-tools 的 streamable HTTP MCP（无状态 JSON-RPC），带全局限速与 QPS 重试。"""

    def __init__(self, api_key, url=MCP_URL, timeout=90, min_interval=0.65):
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
            "clientInfo": {"name": "ficc-wind-updater", "version": "1.0"},
        })

    def _rpc(self, method, params=None):
        with self._id_lock:
            self._id += 1
            rid = self._id
        payload = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            payload["params"] = params
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        last_err = None
        for att in range(3):
            try:
                req = urllib.request.Request(self.url, data=body_bytes, headers=hdrs, method="POST")
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = resp.read().decode("utf-8")
                    ctype = resp.headers.get("Content-Type", "")
                    if "text/event-stream" in ctype:
                        chunks = [ln[6:] for ln in body.splitlines() if ln.startswith("data:")]
                        body = chunks[-1] if chunks else "{}"
                    return json.loads(body) if body.strip() else {}
            except Exception as e:  # noqa: BLE001
                last_err = e
                time.sleep(1.5 * (att + 1))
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
                if "QPS" in joined or "每秒请求频率" in joined:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise RuntimeError(f"工具 {tool_name} 返回错误: {joined[:250]}")
            txt = joined.strip()
            try:
                return json.loads(txt)
            except Exception:  # noqa: BLE001
                return {"raw": txt}
        raise RuntimeError(f"工具 {tool_name} 多次触发 QPS 限流重试后仍失败")

    def edb_series(self, codes, start_date, end_date):
        """EDB 批量提数 -> {code: {YYYY-MM-DD: float}}（过滤空值与 0）。"""
        out = {}
        uniq = list(dict.fromkeys(codes))
        for i in range(0, len(uniq), 10):
            batch = uniq[i:i + 10]
            res = self.call("economic_get_indicator_series", {
                "metricCodes": batch, "startDate": start_date, "endDate": end_date,
            })
            for m in res.get("metrics") or []:
                code = (m.get("meta") or {}).get("code") or m.get("code")
                if not code:
                    continue
                dmap = out.setdefault(code, {})
                for d, v in zip(m.get("date") or [], m.get("value") or []):
                    if isinstance(v, (int, float)) and v != 0:
                        d = str(d)[:10].replace("-", "")
                        if len(d) == 8 and d.isdigit():
                            dmap[f"{d[:4]}-{d[4:6]}-{d[6:8]}"] = float(v)
        return out

    def bond_yields_batch(self, codes, start_date, end_date):
        """用 general_query_data 批量查中债估值收益率（单表 <=100 行上限，调用方负责控制行数）。

        返回 (yields_map, rem_map)：yields_map={code:{date:yield}}，rem_map={code:(date, rem_years)}。
        """
        q = f"查询{','.join(codes)}从{start_date}至{end_date}每个交易日的中债估值收益率（中债估价到期收益率）"
        res = self.call("general_query_data", {"question": q})
        tables = []
        if isinstance(res, dict):
            d = res.get("data")
            if isinstance(d, dict) and isinstance(d.get("data"), list):
                tables = d["data"]
            elif isinstance(d, list):
                tables = d
        yields_map, rem_map = {}, {}
        for t in tables:
            if not isinstance(t, dict):
                continue
            cols, rows = t.get("columns") or [], t.get("rows") or []
            if not cols or not rows:
                continue
            names = [str(c.get("name", "")) for c in cols]
            types = [str(c.get("type", "")) for c in cols]
            code_i = next((i for i, n in enumerate(names) if "wind" in n.lower() and "代码" in n), 0)
            date_i = next((i for i in range(len(cols))
                           if types[i] == "date" or "日期" in names[i] or "时间" in names[i]), None)
            rem_i = next((i for i, n in enumerate(names) if "剩余期限" in n), None)
            val_i = next((i for i in range(len(cols))
                          if types[i] == "number" and i != rem_i and i != date_i), None)
            if date_i is None or val_i is None:
                continue
            for r in rows:
                if not r or max(code_i, date_i, val_i) >= len(r):
                    continue
                code = str(r[code_i]).strip() if r[code_i] is not None else ""
                if code not in codes or r[date_i] is None:
                    continue
                ds = str(r[date_i])[:10].replace("-", "")
                if not (len(ds) == 8 and ds.isdigit()):
                    continue
                ds = f"{ds[:4]}-{ds[4:6]}-{ds[6:8]}"
                yv = r[val_i]
                if isinstance(yv, (int, float)) and yv != 0:
                    yields_map.setdefault(code, {})[ds] = float(yv)
                if rem_i is not None and rem_i < len(r):
                    rv = r[rem_i]
                    if isinstance(rv, (int, float)) and rv > 0 and ds <= end_date:
                        if code not in rem_map or ds > rem_map[code][0]:
                            rem_map[code] = (ds, float(rv))
        return yields_map, rem_map

    def futures_kline_daily(self, wind_code, start_date, end_date, adj="1"):
        res = self.call("quote_get_historical_data_series", {
            "windCode": wind_code, "type": 1,
            "params": {
                "period": "10", "rangeflag": 2, "startDate": start_date, "endDate": end_date,
                "aftype": adj, "indexes": "TIME,OPEN,HIGH,LOW,MATCH,VOLUME",
            },
        })
        hdrs = res.get("headers") or []
        out = {}
        for r in (res.get("data") or []):
            rec = dict(zip(hdrs, r))
            t = str(rec.get("TIME", ""))[:10]
            if len(t) == 10 and rec.get("MATCH") is not None:
                out[t] = {k: (float(v) if v is not None and k != "TIME" else v) for k, v in rec.items()}
        return out

    def tl_trend_daily(self, start_date, end_date):
        res = self.call("securities_get_trend", {
            "windCode": "TL.CFE", "startDate": start_date, "endDate": end_date,
        })
        dates = res.get("dates") or []
        s = res.get("series") or {}
        out = {}
        for i, d in enumerate(dates):
            ds = f"{d[:4]}-{d[4:6]}-{d[6:8]}" if "-" not in d else d[:10]
            rec = {}
            for k in ("涨跌幅(%)", "成交额(元)", "成交量(手)"):
                arr = s.get(k) or []
                if i < len(arr) and arr[i] is not None:
                    rec[k] = float(arr[i])
            out[ds] = rec
        return out

    def futures_1min(self, wind_code, start_date, end_date):
        res = self.call("quote_get_historical_data_series", {
            "windCode": wind_code, "type": 1,
            "params": {
                "period": "1", "rangeflag": 2, "startDate": start_date, "endDate": end_date,
                "aftype": "2", "indexes": "TIME,OPEN,HIGH,LOW,MATCH,VOLUME",
            },
        })
        hdrs = res.get("headers") or []
        rows_out = []
        for r in (res.get("data") or []):
            rec = dict(zip(hdrs, r))
            t = str(rec.get("TIME", ""))
            if len(t) >= 19 and rec.get("MATCH") is not None:
                rows_out.append((
                    t[:19].replace("T", " "), float(rec["OPEN"]), float(rec["HIGH"]), float(rec["LOW"]),
                    float(rec["MATCH"]), float(rec["VOLUME"] or 0),
                ))
        return rows_out


def load_key(args):
    if args.api_key:
        return args.api_key
    if os.environ.get("WIND_ALICE_API_KEY"):
        return os.environ["WIND_ALICE_API_KEY"].strip()
    kf = Path(args.key_file or KEY_FILE_DEFAULT)
    if kf.is_file():
        return kf.read_text(encoding="utf-8").strip()
    lk = Path(args.work_dir) / "api_key.txt"
    if lk.is_file():
        return lk.read_text(encoding="utf-8").strip()
    raise RuntimeError("未找到 Wind API Key（~/.windalice_key 或 WIND_ALICE_API_KEY）")


def load_values_wb(path):
    wb = openpyxl.load_workbook(str(path), data_only=True, keep_links=False)
    try:
        wb._external_links = []
    except Exception:  # noqa: BLE001
        pass
    return wb


def clean_save_wb(wb, path):
    try:
        wb._external_links = []
    except Exception:  # noqa: BLE001
        pass
    tmp = Path(str(path) + ".tmp.xlsx")
    wb.save(str(tmp))
    os.replace(tmp, path)


def parse_date_str(dv):
    if isinstance(dv, (dt.datetime, dt.date)):
        return dv.strftime("%Y-%m-%d")
    if dv is None:
        return None
    s = str(dv).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return dt.datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def merge_series_map(base_map, new_map, today_str, min_date="2021-01-01"):
    out = dict(base_map or {})
    for d, v in (new_map or {}).items():
        if min_date <= d <= today_str and isinstance(v, (int, float)) and v != 0:
            out[d] = float(v)
    return {d: out[d] for d in sorted(out) if min_date <= d <= today_str}


def write_curve_sheet(wb, sname, header_names, series_by_header, today_str):
    if sname in wb.sheetnames:
        del wb[sname]
    ws = wb.create_sheet(title=sname)
    if sname == "IRS":
        ws.cell(1, 1).value = "日期"
        for j, h in enumerate(header_names, start=2):
            ws.cell(1, j).value = h
        hdr_row = 1
    else:
        ws.cell(1, 1).value = "Wind"
        ws.cell(2, 1).value = "指标名称"
        for j, h in enumerate(header_names, start=2):
            ws.cell(2, j).value = h
        hdr_row = 2
    all_dates = sorted({d for m in series_by_header.values() for d in m.keys() if d <= today_str})
    for i, dstr in enumerate(all_dates):
        rr = hdr_row + 1 + i
        c0 = ws.cell(rr, 1)
        c0.value = dt.datetime.fromisoformat(dstr)
        c0.number_format = "yyyy-mm-dd"
        for j, h in enumerate(header_names, start=2):
            v = series_by_header.get(h, {}).get(dstr)
            if v is not None:
                cell = ws.cell(rr, j)
                cell.value = round(float(v), 6)
                cell.number_format = "0.0000"
    return len(all_dates), (all_dates[-1] if all_dates else None)


# ---------------- 1. 现券 ----------------
def read_bond_sheet_state(path):
    wb = load_values_wb(path)
    ws = wb["现券"]
    max_c = max(62, ws.max_column)
    r0 = [ws.cell(1, c).value for c in range(1, max_c + 1)]
    r1 = [ws.cell(2, c).value for c in range(1, max_c + 1)]
    r2 = [ws.cell(3, c).value for c in range(1, max_c + 1)]
    bond_cols, base_vals, base_dur = [], {}, {}
    cur_cat = None
    for c in range(2, max_c + 1):
        v0 = r0[c - 1]
        if v0 is not None and str(v0) != "分类":
            cur_cat = str(v0).strip()
        code = r2[c - 1]
        if code is not None and str(code).strip() and code != "代码":
            code_s = str(code).strip()
            if isinstance(r1[c - 1], (int, float)) and r1[c - 1] > 0:
                base_dur[code_s] = float(r1[c - 1])
            m = {}
            for rr in range(4, ws.max_row + 1):
                ds = parse_date_str(ws.cell(rr, 1).value)
                v = ws.cell(rr, c).value
                if ds and isinstance(v, (int, float)) and v != 0:
                    m[ds] = float(v)
            bond_cols.append({"col": c, "category": cur_cat, "code": code_s})
            base_vals[code_s] = m
    dates = sorted({parse_date_str(ws.cell(rr, 1).value) for rr in range(4, ws.max_row + 1)
                    if parse_date_str(ws.cell(rr, 1).value)})
    wb.close()
    return bond_cols, base_vals, base_dur, dates


def update_bond_workbook(client, work_dir, orig_path, today_str, add_bonds=None, warnings=None):
    warnings = warnings if warnings is not None else []
    work_file = Path(work_dir) / BOND_FILE_NAME
    orig_file = Path(orig_path)
    tpl_cols, tpl_vals, tpl_dur, tpl_dates = read_bond_sheet_state(orig_file)

    merged_cols = []
    seen = set()
    merged_vals, dur_map = {}, {}

    # 优先并合并模板与工作副本（保留工作副本里的新增列与数据，位置以模板原列为准）
    all_sources = [(tpl_cols, tpl_vals, tpl_dur)]
    if work_file.exists():
        w_cols, w_vals, w_dur, _ = read_bond_sheet_state(work_file)
        all_sources.append((w_cols, w_vals, w_dur))
        for code, dmap in w_vals.items():
            merged_vals.setdefault(code, {}).update(dmap)
        dur_map.update(w_dur)
    merged_vals_init = {}
    for src_cols, src_vals, src_dur in all_sources:
        for b in src_cols:
            code = b["code"]
            if code not in seen:
                seen.add(code)
                merged_cols.append({"col": b["col"], "category": b["category"], "code": code})
            merged_vals.setdefault(code, {}).update(src_vals.get(code, {}))
            if code not in dur_map and code in src_dur:
                dur_map[code] = src_dur[code]
    # 位置规范化：保留各自来源 col（不冲突），冲突或新增统一放末尾
    used_cols = set()
    for i, b in enumerate(merged_cols):
        if b["col"] in used_cols or b["col"] < 2:
            b["col"] = max(merged_cols, key=lambda x: x["col"])["col"] + 1
        used_cols.add(b["col"])

    # 新增债券处理（未指定分类时：老券保持原分类，新券按名称+剩余期限自动推断）
    add_specs = []
    for spec in (add_bonds or []):
        code, _, cat = spec.partition(":")
        code, cat = code.strip(), cat.strip()
        if code:
            add_specs.append((code, cat))
    need_infer = [code for code, cat in add_specs
                  if not cat and not any(b["code"] == code for b in merged_cols)]
    names_map = {}
    if need_infer:
        try:
            res = client.call("general_query_data", {"question": f"查询{','.join(need_infer)}的证券简称、剩余期限_下一行权日"})
            for t in ((res.get("data") or {}).get("data") or []):
                cols = [str(c.get("name", "")) for c in (t.get("columns") or [])]
                for row in (t.get("rows") or []):
                    code_r = str(row[0]).strip()
                    ni = next((i for i, n in enumerate(cols) if "简称" in n), None)
                    di = next((i for i, n in enumerate(cols) if "剩余期限" in n), None)
                    names_map[code_r] = (
                        str(row[ni]) if ni is not None and ni < len(row) else "",
                        float(row[di]) if di is not None and isinstance(row[di], (int, float)) else None,
                    )
        except Exception as e:  # noqa: BLE001
            warnings.append(f"新增债券简称/期限自动推断失败（可手动 代码:分类 指定）: {str(e)[:100]}")

    def _infer_cat(code):
        nm, dur = names_map.get(code, ("", None))
        is_cdb = "国开" in nm
        if dur is None:
            return "2-7年国开" if is_cdb else "2-7年国债"
        if not is_cdb and dur >= 40:
            return "50年国债"
        if not is_cdb and dur >= 18:
            return "30年国债"
        if dur >= 6.5:
            return "7-10年国开" if is_cdb else "7-10年国债"
        return "2-7年国开" if is_cdb else "2-7年国债"

    for code, cat in add_specs:
        found = next((b for b in merged_cols if b["code"] == code), None)
        if found:
            if cat and cat != found["category"]:
                found["category"] = cat
                warnings.append(f"债券 {code} 已在表中，更新其分组为 [{cat}]")
            else:
                warnings.append(f"债券 {code} 已在表中（第{found['col']}列，分类[{found['category']}]），按最新数据刷新")
        else:
            cat_use = cat or _infer_cat(code)
            new_col = max(b["col"] for b in merged_cols) + 1
            merged_cols.append({"col": new_col, "category": cat_use, "code": code})
            merged_vals[code] = {}
            print(f"  [新增个券] {code} 分类 [{cat_use}] 放入第 {new_col} 列")

    year_start = f"{today_str[:4]}-01-01"
    codes_to_fetch = [b["code"] for b in merged_cols]
    for code in codes_to_fetch:
        m = merged_vals.get(code, {})
        merged_vals[code] = {d: v for d, v in m.items() if year_start <= d <= today_str}

    inc_codes = [c for c in codes_to_fetch if len(merged_vals[c]) >= 20]
    backfill_codes = [c for c in codes_to_fetch if len(merged_vals[c]) < 20]

    tasks = []
    inc_start = max(year_start, (dt.date.fromisoformat(today_str) - dt.timedelta(days=18)).isoformat())
    for i in range(0, len(inc_codes), 5):
        tasks.append((inc_codes[i:i + 5], inc_start, today_str))
    for code in backfill_codes:
        cur = dt.date.fromisoformat(year_start)
        e_dt = dt.date.fromisoformat(today_str)
        while cur <= e_dt:
            w_end = min(e_dt, cur + dt.timedelta(days=89))
            tasks.append(([code], cur.isoformat(), w_end.isoformat()))
            cur = w_end + dt.timedelta(days=1)

    t0 = time.time()
    batch_errors, rem_latest = [], {}
    for codes_b, s_d, e_d in tasks:
        try:
            ym, rm = client.bond_yields_batch(codes_b, s_d, e_d)
            for code in codes_b:
                for d, v in (ym.get(code) or {}).items():
                    if year_start <= d <= today_str and v:
                        merged_vals[code][d] = round(float(v), 6)
                if code in rm:
                    rd, rv = rm[code]
                    if code not in rem_latest or rd > rem_latest[code][0]:
                        rem_latest[code] = (rd, rv)
        except Exception as e:  # noqa: BLE001
            msg = f"个券取数批次失败 [{','.join(codes_b)} {s_d}~{e_d}]: {str(e)[:120]}"
            batch_errors.append(msg)
            warnings.append(msg)

    for code in codes_to_fetch:
        if code in rem_latest:
            rd, rv = rem_latest[code]
            days_diff = (dt.date.fromisoformat(today_str) - dt.date.fromisoformat(rd)).days
            dur_map[code] = rv - days_diff / 365.0

    # 期限兜底：仍缺期限的债券（如新增券未返回期限列）用快照指标 剩余期限_下一行权日 批量补齐
    miss_dur_codes = [c for c in codes_to_fetch if c not in dur_map or not dur_map[c]]
    for i in range(0, len(miss_dur_codes), 20):
        sub = miss_dur_codes[i:i + 20]
        try:
            res = client.call("general_query_data", {"question": f"查询{','.join(sub)}的剩余期限_下一行权日"})
            tables = (res.get("data") or {}).get("data") or [] if isinstance(res.get("data"), dict) else []
            for t in tables:
                cols = t.get("columns") or []
                names = [str(c.get("name", "")) for c in cols]
                types = [str(c.get("type", "")) for c in cols]
                ci = next((k for k, n in enumerate(names) if "wind" in n.lower() and "代码" in n), 0)
                vi = next((k for k in range(len(cols)) if types[k] == "number" and "剩余期限" in names[k]), None)
                if vi is None:
                    continue
                for r in (t.get("rows") or []):
                    if r and len(r) > max(ci, vi) and r[ci] and isinstance(r[vi], (int, float)) and r[vi] > 0:
                        dur_map[str(r[ci]).strip()] = float(r[vi])
        except Exception as e:  # noqa: BLE001
            warnings.append(f"补充剩余期限快照失败: {str(e)[:100]}")

    # 用干净的模板工作簿重写（保留样式）
    wb = load_values_wb(orig_file)
    ws = wb["现券"]
    max_col_needed = max(61, max(b["col"] for b in merged_cols))
    for mr in list(ws.merged_cells.ranges):
        if mr.min_row <= 3:
            ws.unmerge_cells(str(mr))
    if ws.max_row > 3:
        ws.delete_rows(4, ws.max_row - 3)
    for rr in (1, 2, 3):
        for cc in range(1, max_col_needed + 1):
            ws.cell(rr, cc).value = None
    ws.cell(1, 1).value, ws.cell(2, 1).value, ws.cell(3, 1).value = "分类", "期限", "代码"
    for b in merged_cols:
        c, code = b["col"], b["code"]
        ws.cell(1, c).value = b["category"]
        ws.cell(2, c).value = round(dur_map[code], 6) if code in dur_map else None
        ws.cell(3, c).value = code

    date_set = sorted(set(tpl_dates) | {d for c in codes_to_fetch for d in merged_vals[c].keys()})
    date_set = [d for d in date_set if year_start <= d <= today_str]
    for i, dstr in enumerate(date_set):
        rr = 4 + i
        dc = ws.cell(rr, 1)
        dc.value = dt.datetime.fromisoformat(dstr)
        dc.number_format = "yyyy-mm-dd"
        for b in merged_cols:
            cell = ws.cell(rr, b["col"])
            cell.value = merged_vals[b["code"]].get(dstr)
            cell.number_format = "0.0000"

    clean_save_wb(wb, work_file)
    wb.close()

    ok_cnt = sum(1 for c in codes_to_fetch if merged_vals[c])
    last_d = max((d for c in codes_to_fetch for d in merged_vals[c].keys()), default=None)
    print(f"  个券：共 {len(merged_cols)} 只（增量 {len(inc_codes)} / 回填 {len(backfill_codes)}），"
          f"有效 {ok_cnt} 只，异常批次 {len(batch_errors)}，耗时 {time.time() - t0:.1f}s，最新日期 {last_d}")
    return {
        "path": str(work_file), "bond_count": len(merged_cols), "bonds_with_data": ok_cnt,
        "rows": len(date_set), "last_data_date": last_d, "failed_batches": len(batch_errors),
        "added_bonds": [s.split(":")[0] for s in (add_bonds or [])],
    }


# ---------------- 2. 曲线与期货 ----------------
def read_curve_base_values(wb_path):
    wb = load_values_wb(wb_path)
    base = {}
    for sname in ("基准", "期货", "债券", "IRS"):
        ws = wb[sname]
        rows = list(ws.iter_rows(values_only=True))
        hdr = 0 if sname == "IRS" else 1
        names = [str(x) for x in rows[hdr][1:] if x is not None]
        dmap = {n: {} for n in names}
        for r in rows[hdr + 1:]:
            ds = parse_date_str(r[0] if r else None)
            if not ds:
                continue
            for i, n in enumerate(names):
                v = r[i + 1] if i + 1 < len(r) else None
                if isinstance(v, (int, float)) and v != 0:
                    dmap[n][ds] = float(v)
        base[sname] = dmap
    ws = wb["价格数据"]
    rows = list(ws.iter_rows(values_only=True))
    pmap, hdr = {}, None
    for i in range(min(8, len(rows))):
        if any(str(x).strip() == "T.CFE" for x in rows[i] if x is not None):
            hdr = i
            break
    if hdr is not None:
        names = [str(x).strip() if x is not None else None for x in rows[hdr]]
        for r in rows[hdr + 1:]:
            ds = parse_date_str(r[0] if r else None)
            if not ds:
                continue
            for j, nm in enumerate(names):
                if nm in ("T.CFE", "TF.CFE", "TS.CFE", "TL.CFE") and j < len(r):
                    v = r[j]
                    if isinstance(v, (int, float)) and v != 0:
                        pmap.setdefault(nm, {})[ds] = float(v)
    wb.close()
    return base, pmap


def update_curve_workbook(client, cfg, work_dir, orig_path, today_str, warnings=None):
    warnings = warnings if warnings is not None else []
    work_file = Path(work_dir) / CURVE_FILE_NAME
    base_src = work_file if work_file.exists() else orig_path
    base_vals, base_pmap = read_curve_base_values(base_src)

    # EDB 取数
    codes_edb = [v["code"] for v in cfg["edb_series"].values()]
    irs_codes = [v["code"] for v in cfg["irs_series"].values()]
    edb_map, irs_map = {}, {}
    try:
        edb_map = client.edb_series(codes_edb + irs_codes, "2025-11-01", today_str)
    except Exception as e:  # noqa: BLE001
        warnings.append(f"EDB 近期数据取数异常: {str(e)[:150]}")
    try:
        irs_map = client.edb_series(irs_codes, "2024-12-20", today_str)
    except Exception as e:  # noqa: BLE001
        warnings.append(f"IRS EDB 全量取数异常: {str(e)[:150]}")
    for c in irs_codes:
        m = dict(edb_map.get(c, {}))
        m.update(irs_map.get(c, {}))
        edb_map[c] = m

    # 期货后复权收盘价
    pmap_new = {}
    for fc in ("T.CFE", "TF.CFE", "TS.CFE", "TL.CFE"):
        try:
            res = client.futures_kline_daily(fc, "2025-11-01", today_str, adj="1")
            pmap_new[fc] = {d: rec["MATCH"] for d, rec in res.items() if rec.get("MATCH") is not None}
        except Exception as e:  # noqa: BLE001
            warnings.append(f"期货 {fc} 后复权价取数异常: {str(e)[:120]}")

    p_full = {cfe: merge_series_map(base_pmap.get(cfe, {}), pmap_new.get(cfe, {}), today_str)
              for cfe in ("T.CFE", "TF.CFE", "TS.CFE", "TL.CFE")}

    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    # 基准
    jz_names = [e["name"] for e in cfg["基准"]]
    jz_series = {}
    for e in cfg["基准"]:
        name = e["name"]
        bm = base_vals["基准"].get(name, {})
        if e["kind"] == "edb":
            jz_series[name] = merge_series_map(bm, edb_map.get(e["code"], {}), today_str)
        else:
            bc = cfg["edb_series"][e["base_name"]]["code"]
            bvals = merge_series_map(base_vals["基准"].get(e["base_name"], {}), edb_map.get(bc, {}), today_str)
            ds = sorted(bvals.keys())
            ma = {ds[i]: sum(bvals[x] for x in ds[i - 9:i + 1]) / 10.0 for i in range(9, len(ds))}
            jz_series[name] = merge_series_map(bm, ma, today_str)
    write_curve_sheet(wb, "基准", jz_names, jz_series, today_str)

    # IRS（按 EDB 全量重建 2025 年至今，彻底消除日期错位与重复）
    irs_names = ["1YREPO", "2YREPO", "5YREPO"]
    irs_series = {k: {d: v for d, v in edb_map.get(cfg["irs_series"][k]["code"], {}).items()
                      if "2025-01-01" <= d <= today_str} for k in irs_names}
    write_curve_sheet(wb, "IRS", irs_names, irs_series, today_str)

    # 价格数据（插在索引 2）
    ws_p = wb.create_sheet(title="价格数据", index=2)
    ws_p.cell(1, 1).value, ws_p.cell(1, 2).value = "开始日期", dt.datetime(2021, 1, 1)
    ws_p.cell(2, 1).value, ws_p.cell(2, 2).value = "截止日期", "当前日期"
    ws_p.cell(3, 1).value = "日期"
    for j, h in enumerate(["Date", "T.CFE", "TF.CFE", "TS.CFE", "TL.CFE"], start=1):
        ws_p.cell(4, j).value = h
    p_dates = sorted({d for m in p_full.values() for d in m.keys() if d <= today_str})
    for i, dstr in enumerate(p_dates):
        rr = 5 + i
        c0 = ws_p.cell(rr, 1)
        c0.value = dt.datetime.fromisoformat(dstr)
        c0.number_format = "yyyy-mm-dd"
        for j, cfe in enumerate(("T.CFE", "TF.CFE", "TS.CFE", "TL.CFE"), start=2):
            v = p_full[cfe].get(dstr)
            if v is not None:
                cell = ws_p.cell(rr, j)
                cell.value = round(float(v), 8)
                cell.number_format = "0.000000"

    # 期货（8 EDB + 4 后复权价列）
    qh_names = [e["name"] for e in cfg["期货"]] + ["T.CFE", "TF.CFE", "TS.CFE", "TL.CFE"]
    qh_series = {}
    for e in cfg["期货"]:
        bm = base_vals["期货"].get(e["name"], {})
        qh_series[e["name"]] = merge_series_map(bm, edb_map.get(e["code"], {}), today_str) if e["kind"] == "edb" else bm
    for cfe in ("T.CFE", "TF.CFE", "TS.CFE", "TL.CFE"):
        qh_series[cfe] = p_full[cfe]
    write_curve_sheet(wb, "期货", qh_names, qh_series, today_str)

    # 债券
    zq_names = [e["name"] for e in cfg["债券"]]
    zq_series = {e["name"]: merge_series_map(base_vals["债券"].get(e["name"], {}), edb_map.get(e["code"], {}), today_str)
                 for e in cfg["债券"]}
    write_curve_sheet(wb, "债券", zq_names, zq_series, today_str)

    order = ["基准", "IRS", "价格数据", "期货", "债券"]
    wb._sheets = [wb[n] for n in order]
    clean_save_wb(wb, work_file)
    wb.close()

    dr_map = jz_series["中国:存款类机构质押式回购加权利率:1天"]
    t10_map = jz_series["中债国债到期收益率:10年"]
    print(f"  曲线文件完成：DR001 末 {max(dr_map)}={dr_map[max(dr_map)]}（12-25={dr_map.get('2026-12-25')}），"
          f"10Y国债末 {max(t10_map)}，IRS-1Y 末 {max(irs_series['1YREPO'])}={irs_series['1YREPO'][max(irs_series['1YREPO'])]}，"
          f"T后复权末 {max(p_full['T.CFE'])}={round(p_full['T.CFE'][max(p_full['T.CFE'])],4)}")
    return {
        "path": str(work_file),
        "DR001_last": max(dr_map), "DR001_1225": dr_map.get("2026-12-25"),
        "10Y国债_last": max(t10_map), "FR007_last": max(jz_series["中国:回购定盘利率:7天(FR007)"]),
        "SHIBOR_3M_last": max(jz_series["SHIBOR:3个月"]),
        "IRS_1Y_last": max(irs_series["1YREPO"]),
        "T_price_last": max(p_full["T.CFE"]),
    }


# ---------------- 3. TL 日线 ----------------
def update_tl_daily(client, work_dir, desktop_dir, today_str, warnings=None):
    warnings = warnings if warnings is not None else []
    orig_file = Path(desktop_dir) / TL_DAILY_NAME
    out_file = Path(work_dir) / TL_DAILY_NAME
    hist = {}
    src = out_file if out_file.exists() else orig_file
    if src.exists():
        wb0 = openpyxl.load_workbook(str(src), read_only=True, data_only=True)
        ws0 = wb0["file"] if "file" in wb0.sheetnames else wb0[wb0.sheetnames[0]]
        for r in ws0.iter_rows(min_row=2, values_only=True):
            if not r or len(r) < 7 or r[2] is None:
                continue
            ds = parse_date_str(r[2])
            if not ds:
                continue
            try:
                o, h, l, c = float(r[3]), float(r[4]), float(r[5]), float(r[6])
            except (TypeError, ValueError):
                continue
            hist[ds] = [o, h, l, c,
                        float(r[7]) if r[7] is not None else None,
                        float(r[8]) if r[8] is not None else None,
                        float(r[9]) if r[9] is not None else None]
        wb0.close()

    start_fetch = "2026-11-01"
    adj_ohlc = client.futures_kline_daily("TL.CFE", start_fetch, today_str, adj="1")
    try:
        trend = client.tl_trend_daily(start_fetch, today_str)
    except Exception as e:  # noqa: BLE001
        trend = {}
        warnings.append(f"TL 日线涨跌幅/成交额取数异常: {str(e)[:120]}")

    overlap_diffs = []
    for ds, krec in adj_ohlc.items():
        if ds in hist and ds < "2026-12-15":
            ho, hh, hl, hc = hist[ds][:4]
            overlap_diffs.extend([
                abs(round(krec["OPEN"], 2) - ho), abs(round(krec["HIGH"], 2) - hh),
                abs(round(krec["LOW"], 2) - hl), abs(round(krec["MATCH"], 2) - hc),
            ])
    max_ov_diff = max(overlap_diffs) if overlap_diffs else 0.0
    allow_overlap = max_ov_diff <= 0.021
    if not allow_overlap:
        warnings.append(f"TL.CFE.xlsx 重叠段最大差 {max_ov_diff:.4f} 超阈值，仅追加新日期不改历史")

    for ds, krec in adj_ohlc.items():
        if ds > today_str or (ds in hist and not allow_overlap):
            continue
        trec = trend.get(ds, {})
        old = hist.get(ds)
        chg = round(trec["涨跌幅(%)"] / 100.0, 4) if "涨跌幅(%)" in trec else (old[4] if old else None)
        amt = round(trec["成交额(元)"] / 1e6, 2) if "成交额(元)" in trec else (old[5] if old else None)
        vol = int(round(trec["成交量(手)"])) if "成交量(手)" in trec else (old[6] if old else None)
        hist[ds] = [round(krec["OPEN"], 2), round(krec["HIGH"], 2), round(krec["LOW"], 2), round(krec["MATCH"], 2),
                    chg, amt, vol]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "file"
    ws.append(TL_DAILY_HEADERS)
    for ds in sorted(hist.keys()):
        o, h, l, c, chg, amt, vol = hist[ds]
        ws.append(["TL.CFE", "CFFEX30年期国债期货", dt.datetime.fromisoformat(ds), o, h, l, c, chg, amt, vol])
        ws.cell(ws.max_row, 3).number_format = "yyyy-mm-dd"
    clean_save_wb(wb, out_file)
    wb.close()

    last_ds = max(hist.keys()) if hist else None
    print(f"  TL 日线完成：{len(hist)} 行，最新 {last_ds} 收盘 {hist[last_ds][3] if last_ds else None}，重叠误差 {max_ov_diff:.5f}")
    return {"path": str(out_file), "rows": len(hist), "last_date": last_ds,
            "last_close": hist[last_ds][3] if last_ds else None, "overlap_max_diff": max_ov_diff}


# ---------------- 4. TL 1分钟 ----------------
def update_tl_1min(client, work_dir, today_str, seed_days=90):
    out_csv = Path(work_dir) / TL_1MIN_NAME
    existing = {}
    if out_csv.exists():
        with open(out_csv, "r", encoding="utf-8-sig", newline="") as f:
            rd = csv.reader(f)
            next(rd, None)
            for r in rd:
                if r and len(r) >= 6:
                    try:
                        existing[r[0]] = (float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
                    except ValueError:
                        continue
    end_d = dt.date.fromisoformat(today_str)
    if existing:
        start_d = min(end_d, dt.date.fromisoformat(max(existing.keys())[:10]) - dt.timedelta(days=10))
    else:
        start_d = max(end_d - dt.timedelta(days=seed_days), dt.date.fromisoformat("2023-04-21"))

    windows, cur = [], start_d
    while cur <= end_d:
        w_end = min(end_d, cur + dt.timedelta(days=24))
        windows.append((cur.isoformat(), w_end.isoformat()))
        cur = w_end + dt.timedelta(days=1)

    for s_d, e_d in windows:
        try:
            for dts, o, h, l, c, vol in client.futures_1min("TL.CFE", s_d, e_d):
                if dts[:10] <= today_str:
                    existing[dts] = (o, h, l, c, vol)
        except Exception as e:  # noqa: BLE001
            print(f"  1分钟窗口 [{s_d}~{e_d}] 取数异常（保留已有）: {str(e)[:120]}")

    tmp_csv = Path(str(out_csv) + ".tmp")
    with open(tmp_csv, "w", encoding="utf-8", newline="") as f:
        wtr = csv.writer(f)
        wtr.writerow(["datetime", "open", "high", "low", "close", "volume"])
        for dts in sorted(existing.keys()):
            o, h, l, c, vol = existing[dts]
            wtr.writerow([
                dts,
                f"{o:.4f}".rstrip("0").rstrip("."), f"{h:.4f}".rstrip("0").rstrip("."),
                f"{l:.4f}".rstrip("0").rstrip("."), f"{c:.4f}".rstrip("0").rstrip("."),
                int(vol) if float(vol).is_integer() else vol,
            ])
    os.replace(tmp_csv, out_csv)
    ks = sorted(existing.keys())
    print(f"  TL 1分钟完成：累计 {len(ks)} 根，区间 {ks[0] if ks else None} ~ {ks[-1] if ks else None}")
    return {"path": str(out_csv), "rows": len(ks), "first": ks[0] if ks else None, "last": ks[-1] if ks else None}


def daily_backup(work_dir):
    work_dir = Path(work_dir)
    bdir = work_dir / "backups" / dt.date.today().isoformat()
    bdir.mkdir(parents=True, exist_ok=True)
    for fn in (BOND_FILE_NAME, CURVE_FILE_NAME, TL_DAILY_NAME, TL_1MIN_NAME):
        src = work_dir / fn
        if src.exists() and not (bdir / fn).exists():
            shutil.copy2(str(src), str(bdir / fn))


def main():
    ap = argparse.ArgumentParser(description="Wind MCP 更新 FICC 原始 Excel 与 TL 分钟线")
    ap.add_argument("--work-dir", default=DEFAULT_WORK_DIR)
    ap.add_argument("--orig-dir", default=DEFAULT_ORIG_DIR)
    ap.add_argument("--desktop-dir", default=DEFAULT_DESKTOP)
    ap.add_argument("--api-key", default=None)
    ap.add_argument("--key-file", default=None)
    ap.add_argument("--edb-config", default=None)
    ap.add_argument("--add-bond", action="append", default=[], help="新增债券：代码:分类（可多次指定）")
    ap.add_argument("--skip-1min", action="store_true")
    args = ap.parse_args()

    work_dir = Path(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    orig_dir = Path(args.orig_dir)
    today_str = dt.date.today().isoformat()

    edb_cfg_path = args.edb_config
    if not edb_cfg_path:
        here = Path(__file__).resolve().parent
        for cand in (here / "wind_excel_edb_config.json", here / "edb_config.json", work_dir / "edb_config.json"):
            if cand.is_file():
                edb_cfg_path = str(cand)
                break
    if not edb_cfg_path or not Path(edb_cfg_path).is_file():
        raise RuntimeError("找不到 wind_excel_edb_config.json")
    cfg = json.loads(Path(edb_cfg_path).read_text(encoding="utf-8"))
    client = WindMcpClient(load_key(args))

    # 首次备份带 Wind 公式的原始文件到工作目录（只读复制）
    pristine_dir = work_dir / "original_wind_formula_backup"
    pristine_dir.mkdir(exist_ok=True)
    for fn in (BOND_FILE_NAME, CURVE_FILE_NAME):
        dst, src = pristine_dir / fn, orig_dir / fn
        if src.exists() and not dst.exists():
            shutil.copy2(str(src), str(dst))

    daily_backup(work_dir)
    warnings, errors = [], []
    print(f"=== Wind 数据更新开始 {today_str} ===")

    try:
        bond_res = update_bond_workbook(client, work_dir, str(orig_dir / BOND_FILE_NAME), today_str,
                                        add_bonds=args.add_bond, warnings=warnings)
    except Exception as e:  # noqa: BLE001
        bond_res = None
        errors.append(f"现券更新失败: {e}")

    try:
        curve_res = update_curve_workbook(client, cfg, work_dir, str(orig_dir / CURVE_FILE_NAME), today_str,
                                          warnings=warnings)
    except Exception as e:  # noqa: BLE001
        curve_res = None
        errors.append(f"曲线文件更新失败: {e}")

    try:
        tl_daily_res = update_tl_daily(client, work_dir, args.desktop_dir, today_str, warnings=warnings)
    except Exception as e:  # noqa: BLE001
        tl_daily_res = None
        errors.append(f"TL 日线更新失败: {e}")

    tl_1min_res = None
    if not args.skip_1min:
        try:
            tl_1min_res = update_tl_1min(client, work_dir, today_str)
        except Exception as e:  # noqa: BLE001
            errors.append(f"TL 1分钟线更新失败: {e}")

    env_map = {}
    for fn, k in ((BOND_FILE_NAME, "FICC_FICC_EXCEL"), (CURVE_FILE_NAME, "FICC_CURVE_EXCEL"),
                  (TL_DAILY_NAME, "FICC_TL_OHLC_FILE")):
        if (work_dir / fn).exists():
            env_map[k] = str(work_dir / fn)

    summary = {
        "ok": not errors, "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "today": today_str, "work_dir": str(work_dir),
        "bond": bond_res, "curve": curve_res, "tl_daily": tl_daily_res, "tl_1min": tl_1min_res,
        "warnings": warnings, "errors": errors, "env": env_map,
    }
    (work_dir / "last_update_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("=== Wind 数据更新摘要 ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return summary


if __name__ == "__main__":
    main()
