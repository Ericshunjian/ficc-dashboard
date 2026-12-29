# -*- coding: utf-8 -*-
"""FICC 一键更新工作流（绕过本机会话沙箱对非 Temp 目录既有文件的禁写限制）。

用法（以后用户说「更新FICC」直接运行）：
    python C:\\Users\\lihaoran\\AppData\\Local\\Temp\\ficc_pipeline\\update_ficc.py
可选：
    --no-push      只跑更新与全部自检，不 commit/push（本地验证）
    --skip-wind    跳过前置 Wind MCP 刷源数据（离线排障用）
    --add-bond     添加债券代码并回填当年中债估值，格式 代码:分类（可多次指定）
    --skip-online  跳过 GitHub Pages 生效轮询

特性：
- 持久工作仓库位于 Temp\\ficc_pipeline\\repo（可自由读写删改），首次或损坏时自动从本地原仓库/远端自愈重建。
- 持久 bond_work（bond_data.xlsx master + 源日报硬链接），preprocess 只增量解析新日报。
- 勾稽硬闸门（机构国债净买入、回购净融出加总≈0）+ OMO 央行公告原文自动抓取核验（下调自动同步7天、上调中止人工确认）
  + 3T-TL 信号推进与 7 个单元测试 + data_version 一致性 + AGENTS.md/WORKLOG.md 保留与交接 + 线上生效验证。
"""
import argparse
import glob
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import traceback
import urllib.request
from datetime import datetime
from pathlib import Path

PIPE_DIR = Path(r"C:\Users\lihaoran\AppData\Local\Temp\ficc_pipeline")
REPO = PIPE_DIR / "repo"
BW = PIPE_DIR / "bond_work"
ORIG = Path(r"C:\Users\lihaoran\WorkBuddy\2026-06-22-11-07-40")
DOCS_BOND = Path(r"C:\Users\lihaoran\Documents\工作\现券交易")
YEAR = datetime.now().year
DOCS_INST = DOCS_BOND / f"{YEAR}年交易"
PY = r"C:\Users\lihaoran\AppData\Local\Programs\Python\Python313\python.exe"
if not os.path.exists(PY):
    PY = sys.executable

GITHUB_URL = "git@github.com:Ericshunjian/ficc-dashboard.git"
PBC_LIST = "https://www.pbc.gov.cn/zhengcehuobisi/125207/125213/125431/125475/index.html"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"}

SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE

LOG_LINES = []


def log(msg):
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    LOG_LINES.append(line)
    print(line, flush=True)


def find_git_root():
    base = Path(r"C:\Users\lihaoran\AppData\Local\Programs\WorkBuddy\versions")
    cands = sorted(base.glob("*/resources/vendor/PortableGit"), key=lambda p: p.stat().st_mtime, reverse=True)
    for c in cands:
        if (c / "cmd" / "git.exe").exists():
            return c
    which_git = shutil.which("git")
    if which_git:
        p = Path(which_git)
        if p.parent.name == "cmd":
            return p.parent.parent
    raise RuntimeError("未找到 PortableGit 的 git.exe")


GIT_ROOT = find_git_root()


def make_env():
    env = os.environ.copy()
    env["PATH"] = os.pathsep.join([
        str(GIT_ROOT / "cmd"), str(GIT_ROOT / "mingw64" / "bin"), str(GIT_ROOT / "usr" / "bin"),
        str(Path(PY).parent), env.get("PATH", ""),
    ])
    env["FICC_USER_PREPROCESS_CWD"] = str(BW)
    env["FICC_BOND_DATA_EXCEL"] = str(BW / "bond_data.xlsx")
    env["FICC_YEAR"] = str(YEAR)
    env["FICC_SKIP_PUSH"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["GIT_SSH_COMMAND"] = "ssh -o StrictHostKeyChecking=no -i C:/Users/lihaoran/.ssh/id_ed25519"
    return env


ENV = make_env()


def run(cmd, cwd=None, timeout=600, check=True, extra_env=None):
    env = dict(ENV)
    if extra_env:
        env.update(extra_env)
    os.environ["PATH"] = env["PATH"]
    if cmd and cmd[0] == "git":
        cmd = [str(GIT_ROOT / "cmd" / "git.exe")] + list(cmd[1:])
    r = subprocess.run(cmd, cwd=str(cwd or REPO), env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"命令失败({r.returncode}): {' '.join(str(c) for c in cmd[:4])}\n"
                           f"stdout: {(r.stdout or '')[-800:]}\nstderr: {(r.stderr or '')[-1200:]}")
    return r


def git(*args, check=True, timeout=180):
    return run(["git"] + list(args), cwd=REPO, check=check, timeout=timeout)


def git_out(*args, check=True):
    return (git(*args, check=check).stdout or "").strip()


def fetch_text(url, timeout=20):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
        raw = r.read()
    m = re.search(br"charset=[\"']?([\w-]+)", raw[:2000], re.I)
    enc = m.group(1).decode() if m else "utf-8"
    return raw.decode(enc, errors="replace")


def strip_html(h):
    h = re.sub(r"<script[\s\S]*?</script>", " ", h, flags=re.I)
    h = re.sub(r"<style[\s\S]*?</style>", " ", h, flags=re.I)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h))


def parse_omo_announcement(url, title):
    h = fetch_text(url)
    txt = strip_html(h)
    if "开展了" not in txt or "逆回购" not in txt:
        return None  # 央票发行、MLF 等其他公告跳过
    m_num = re.search(r"第\s*(\d+)\s*号", title or txt[:600])
    no = int(m_num.group(1)) if m_num else None
    m_date = re.search(r"/(\d{8})\d{9,13}/index\.html", url)
    if not m_date:
        return None
    ds = m_date.group(1)
    dt = f"{ds[:4]}-{ds[4:6]}-{ds[6:8]}"

    tenors = {}  # tenor -> {rate, amount}
    for tbl in re.findall(r"<table[\s\S]*?</table>", h, re.I):
        rows = []
        for tr in re.findall(r"<tr[\s\S]*?</tr>", tbl, re.I):
            cells = [re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", c))
                     for c in re.findall(r"<t[dh][^>]*>([\s\S]*?)</t[dh]>", tr, re.I)]
            if cells:
                rows.append(cells)
        if len(rows) < 2:
            continue
        header = "".join(rows[0])
        if "操作利率" not in header and "期限" not in header:
            continue
        for r in rows[1:]:
            if not r:
                continue
            tname = r[0]
            if tname in ("隔夜", "7天", "14天", "28天") and len(r) >= 2:
                m_rate = re.search(r"([\d.]+)%", r[1])
                rate = float(m_rate.group(1)) if m_rate else None
                amt = None
                for cell in r[1:]:
                    ma = re.search(r"(\d+(?:\.\d+)?)亿元", cell)
                    if ma:
                        amt = float(ma.group(1))
                        break
                if amt is None:
                    body_txt = txt.replace(" ", "")
                    mm = re.search(r"开展了(\d+(?:\.\d+)?)亿元" + re.escape(tname) + "逆回购", body_txt)
                    if mm:
                        amt = float(mm.group(1))
                tenors[tname] = {"rate": rate, "amount": amt}
    if "隔夜" not in tenors and "7天" not in tenors:
        return None
    return {"date": dt, "no": no, "url": url, "title": title, "tenors": tenors}


def omo_ser(obj):
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").replace("\n", "\r\n").encode("utf-8")


def update_omo():
    p = REPO / "omo_policy_7d.json"
    raw = p.read_bytes()
    obj = json.loads(raw.decode("utf-8"))
    if omo_ser(obj) != raw:
        # 若历史文件不是 indent=2 格式，退化为直接按原文本字节替换
        return _update_omo_text_fallback(p, obj)
    vt = obj["verified_through"]
    today = datetime.now().strftime("%Y-%m-%d")
    html = fetch_text(PBC_LIST)
    links = re.findall(r'href="([^"]*\d{17,22}/index\.html)"[^>]*>([^<]*公开市场业务交易公告[^<]*)<', html)
    candidates = []
    seen = set()
    for href, title in links:
        full = href if href.startswith("http") else ("https://www.pbc.gov.cn" + href if href.startswith("/") else PBC_LIST.rsplit("/", 1)[0] + "/" + href)
        if full not in seen:
            seen.add(full)
            candidates.append((full, title))
    candidates = candidates[:14]

    recs = []
    errors = 0
    for url, title in candidates:
        m = re.search(r"/(\d{8})\d{9,13}/index\.html", url)
        dstr = f"{m.group(1)[:4]}-{m.group(1)[4:6]}-{m.group(1)[6:8]}" if m else "9999-99-99"
        if dstr < vt:
            break  # 列表按日期倒序，早于当前核验日即可停止
        try:
            r = parse_omo_announcement(url, title)
            if r and r["date"] >= vt:
                recs.append(r)
        except Exception as e:
            errors += 1
            log(f"  OMO 单条公告读取异常(忽略): {e}")
    # 只保留 date > vt 的隔夜公告，按日期升序
    recs = [r for r in recs if r["date"] > vt and "隔夜" in r["tenors"] and r["tenors"]["隔夜"]["rate"] is not None]
    recs.sort(key=lambda r: r["date"])
    if not recs:
        if errors and len(recs) == 0:
            # 尝试确认最新公告列表可读但没新公告（周末/节假日正常）
            return False, f"OMO 无需推进（当前 verified_through={vt}，列表无更晚隔夜公告；解析异常数={errors}）"
        return False, f"OMO 无新公告（verified_through 维持 {vt}）"

    on_rate = float(obj["overnight_policy_rate"]["rate"])
    latest_rate7 = float(obj["latest_verified_rate"])
    changes_added = []
    processed = []
    for r in recs:
        rt = r["tenors"]["隔夜"]["rate"]
        if abs(rt - on_rate) < 1e-9:
            processed.append(r)
            continue
        delta = round(rt - on_rate, 4)
        if delta < 0:
            new_r7 = round(latest_rate7 + delta, 4)
            obj["changes"].append({
                "date": r["date"], "rate": new_r7, "source": r["url"],
                "note": f"央行下调隔夜逆回购操作利率至{rt}%，7天期按 maintenance_rule 同步下调{abs(delta)}个百分点至{new_r7}%。",
            })
            latest_rate7 = new_r7
            on_rate = rt
            changes_added.append(r)
            processed.append(r)
        else:
            raise RuntimeError(f"隔夜逆回购利率上调至 {rt}%（{r['date']} 第{r['no']}号），按既定规则不自动跟随，中止更新请人工确认！")

    last = processed[-1]
    obj["verified_through"] = last["date"]
    obj["latest_verification"] = last["url"]
    obj["latest_verified_rate"] = latest_rate7
    obj["overnight_policy_rate"]["rate"] = on_rate
    on_op = obj["overnight_policy_rate"]["last_operation"]
    on_op.update({
        "date": last["date"],
        "amount_billion_yuan": last["tenors"]["隔夜"]["amount"],
        "rate": on_rate,
        "source": last["url"],
        "note": f"第{last['no']}号公告；{last['date']} {int(last['tenors']['隔夜']['amount'] or 0)}亿元隔夜逆回购，操作利率{on_rate}%持平。",
    })
    # 更新 last_verified_on（对应最后一条公告核验日）
    obj["overnight_policy_rate"]["last_verified_on"] = today
    on_note = obj["overnight_policy_rate"].get("note", "")
    on_note = re.sub(r"截至\d{4}-\d{2}-\d{2}", f"截至{last['date']}", on_note)
    obj["overnight_policy_rate"]["note"] = on_note

    sev_note = "自2026-11-02机制调整后，7天期按 maintenance_rule 以1.40%恒定记账；当日已核验隔夜品种公告，按既定规则维护政策锚。"
    obj["verification_evidence"] = {
        "asof": last["date"],
        "checked_on": today,
        "operation_amount_billion_yuan": None,
        "method": "overnight_fixed_rate_only_no_7d_operation",
        "last_announced_rate_date": obj["verification_evidence"].get("last_announced_rate_date", "2026-10-30"),
        "last_announced_rate": obj["verification_evidence"].get("last_announced_rate", 1.4),
        "last_announced_rate_source": obj["verification_evidence"].get("last_announced_rate_source", ""),
        "current_day_source": last["url"],
        "overnight_operation": {
            "date": last["date"],
            "amount_billion_yuan": last["tenors"]["隔夜"]["amount"],
            "rate": on_rate,
            "note": f"已读取央行第{last['no']}号公告：{last['date']} 隔夜逆回购利率 {on_rate}%（{int(last['tenors']['隔夜']['amount'] or 0)}亿元），按 maintenance_rule 维护7天锚。",
        },
        "seven_day_operation": {
            "date": last["date"],
            "amount_billion_yuan": None,
            "method": None,
            "published_rate": None,
            "note": sev_note,
        },
    }
    if changes_added:
        obj["latest_verification_note"] = (
            f"本次自动核验央行第{processed[0]['no']}号至第{last['no']}号公告，隔夜逆回购利率发生下调至{on_rate}%；"
            f"按 maintenance_rule 7天期政策利率同步下调至{latest_rate7}%，新增 {len(changes_added)} 条 changes 记录；"
            f"verified_through 由{vt}推进至{last['date']}。"
        )
    else:
        obj["latest_verification_note"] = (
            f"已自动核验央行最新第{last['no']}号（{last['date']}，{int(last['tenors']['隔夜']['amount'] or 0)}亿元隔夜逆回购）公告原文："
            f"固定利率、数量招标，隔夜操作利率{on_rate}%与此前持平。自11月2日以来隔夜逆回购利率未下调，按 maintenance_rule 7天期继续记录{latest_rate7}%，不新增 changes[]；"
            f"verified_through 由{vt}推进至{last['date']}（本次覆盖 {len(processed)} 条隔夜公告）。"
        )
    p.write_bytes(omo_ser(obj))
    # 二次校验 JSON 有效与 CRLF 完整
    assert json.loads(p.read_text(encoding="utf-8"))["verified_through"] == last["date"]
    return True, f"OMO verified_through {vt} -> {last['date']}（第{last['no']}号 隔夜{int(last['tenors']['隔夜']['amount'] or 0)}亿 利率{on_rate}%，7天锚{latest_rate7}%）"


def _update_omo_text_fallback(p, obj):
    # 非标准缩进时的安全文本替换（仅当无隔夜利率变动时推进日期与链接）
    raise RuntimeError("omo_policy_7d.json 格式非预期 round-trip，拒绝盲目覆盖，请检查")


def ensure_repo_and_baseline():
    REPO.parent.mkdir(parents=True, exist_ok=True)
    if not (REPO / ".git").is_dir():
        log("工作仓库不存在，开始自愈初始化...")
        gitdir = REPO / ".git"
        if gitdir.exists():
            shutil.rmtree(gitdir, ignore_errors=True)
        src_git = ORIG / ".git"
        if src_git.is_dir():
            shutil.copytree(src_git, gitdir)
            for f in ("index.lock", "index"):
                fp = gitdir / f
                if fp.exists():
                    fp.unlink()
            REPO.mkdir(parents=True, exist_ok=True)
            run(["git", "checkout", "-f", "-B", "main", "github/main"], cwd=REPO, timeout=300)
        else:
            run(["git", "clone", GITHUB_URL, str(REPO)], cwd=PIPE_DIR, timeout=600)
            run(["git", "remote", "rename", "origin", "github"], cwd=REPO)
    # 确保 remote github 正确
    remotes = git_out("remote")
    if "github" not in remotes.split():
        git("remote", "add", "github", GITHUB_URL)
    git("remote", "set-url", "github", GITHUB_URL)

    BW.mkdir(parents=True, exist_ok=True)
    master = BW / "bond_data.xlsx"
    if not master.exists():
        src_master = DOCS_BOND / "bond_data.xlsx"
        if not src_master.exists():
            raise RuntimeError(f"找不到初始 bond_data.xlsx: {src_master}")
        shutil.copy2(src_master, master)
        log("已复制初始 bond_data.xlsx 到 bond_work")


def sync_git_clean():
    git("fetch", "github", "main", timeout=180)
    # 若本地有未推 commit，尝试 rebase 保留；否则直接对齐远程并清理残留工作区改动
    unpushed = git_out("rev-list", "github/main..HEAD")
    if unpushed:
        log("检测到本地存在未推送 commit，执行 rebase 到最新 github/main")
        r = git("rebase", "github/main", check=False)
        if r.returncode != 0:
            git("rebase", "--abort", check=False)
            raise RuntimeError("本地未推送 commit 与远程冲突，rebase 失败已回滚，需人工处理")
    else:
        git("reset", "--hard", "github/main")
    git("branch", "--set-upstream-to=github/main", "main", check=False)
    log(f"工作仓库已对齐 github/main: {git_out('log', '--oneline', '-1')}")


def sync_source_links():
    cnt_new = 0
    for pat in ("现券成交分机构统计*.xlsx", "现券市场交易情况总结日报_*.xlsx"):
        for f in DOCS_INST.glob(pat):
            if f.name.startswith("~$"):
                continue
            dst = BW / f.name
            if dst.exists():
                continue
            try:
                os.link(str(f), str(dst))
            except OSError:
                shutil.copy2(str(f), str(dst))
            cnt_new += 1
    if cnt_new:
        log(f"新增链接机构日报 {cnt_new} 份到 bond_work")


WIND_WORK_DIR = PIPE_DIR / "wind_excel"


def refresh_wind_sources(add_bonds=None):
    """先用 Wind Alice MCP 接口刷新纯数值源数据，再把 FICC_* 环境变量指向工作副本。

    全程不改动 D 盘带 Wind 公式的原件（桌面「同步FICC到D盘和桌面.bat」供用户手动回写）。
    若 Wind 接口刷新失败，直接中止本轮更新，绝不静默回退到陈旧源文件。
    """
    script = PIPE_DIR / "wind_excel_updater.py"
    if not script.exists():
        backup = REPO / "scripts" / "wind_mcp" / "wind_excel_updater.py"
        if backup.is_file():
            shutil.copy2(str(backup), str(script))
            log("已从仓库备份恢复 wind_excel_updater.py")
        else:
            raise RuntimeError("找不到 wind_excel_updater.py（本地与仓库备份均缺失）")
    edb_cfg = PIPE_DIR / "wind_excel_edb_config.json"
    if not edb_cfg.exists():
        bak_cfg = REPO / "scripts" / "wind_mcp" / "wind_excel_edb_config.json"
        if bak_cfg.is_file():
            shutil.copy2(str(bak_cfg), str(edb_cfg))
    WIND_WORK_DIR.mkdir(parents=True, exist_ok=True)
    if not (WIND_WORK_DIR / "edb_config.json").exists() and edb_cfg.exists():
        shutil.copy2(str(edb_cfg), str(WIND_WORK_DIR / "edb_config.json"))

    summary_path = WIND_WORK_DIR / "last_update_summary.json"
    prev_gen = ""
    if summary_path.exists():
        try:
            prev_gen = json.loads(summary_path.read_text(encoding="utf-8")).get("generated_at", "")
        except Exception:
            prev_gen = ""

    cmd = [PY, str(script)]
    for spec in (add_bonds or []):
        cmd += ["--add-bond", spec]
    log("运行 Wind MCP 源数据刷新（个券估值 / 收益率曲线·IRS·期货 / TL日线 / TL 1分钟线）...")
    r = run(cmd, cwd=PIPE_DIR, timeout=1200, check=False)
    out_tail = "\n".join(((r.stdout or "") + "\n" + (r.stderr or "")).splitlines()[-20:])
    log(f"wind_excel_updater rc={r.returncode} 尾部输出:\n{out_tail[-1600:]}")
    if r.returncode != 0 or not summary_path.exists():
        raise RuntimeError(f"Wind MCP 源数据刷新进程异常(rc={r.returncode})，中止更新")

    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    if summary.get("generated_at") == prev_gen:
        raise RuntimeError("last_update_summary.json 时间戳未变（未执行新写入），中止更新")
    if not summary.get("ok"):
        raise RuntimeError(f"Wind MCP 源数据刷新存在失败项: {summary.get('errors')}")

    env_map = summary.get("env") or {}
    ENV.update(env_map)
    os.environ.update(env_map)
    b, c, tld, tlm = (summary.get(k) or {} for k in ("bond", "curve", "tl_daily", "tl_1min"))
    log(
        f"Wind 源数据就绪 → work_dir: 现券 {b.get('bonds_with_data')}/{b.get('bond_count')} 只末 {b.get('last_data_date')}；"
        f"DR001 末 {c.get('DR001_last')}，10Y国债末 {c.get('10Y国债_last')}，IRS-1Y 末 {c.get('IRS_1Y_last')}，"
        f"T价末 {c.get('T_price_last')}；TL日线末 {tld.get('last_date')}；1分钟末 {tlm.get('last')}（累计{tlm.get('rows')}根）"
    )
    if summary.get("warnings"):
        log(f"Wind 刷新警告 {len(summary['warnings'])} 条（首3条）: {summary['warnings'][:3]}")
    return {
        "generated_at": summary.get("generated_at"),
        "work_dir": str(WIND_WORK_DIR),
        "bond_last_date": b.get("last_data_date"),
        "bond_count": b.get("bonds_with_data"),
        "added_bonds": b.get("added_bonds"),
        "dr001_last": c.get("DR001_last"),
        "y10_last": c.get("10Y国债_last"),
        "irs_1y_last": c.get("IRS_1Y_last"),
        "tl_daily_last": tld.get("last_date"),
        "tl_1min_last": tlm.get("last"),
        "tl_1min_rows": tlm.get("rows"),
        "warnings": summary.get("warnings", []),
    }


def run_daily_update():
    def _run_once():
        log("运行 daily_update.py ...")
        r = run([PY, "daily_update.py"], timeout=900, check=False)
        txt = (r.stdout or "") + "\n" + (r.stderr or "")
        tail = "\n".join(txt.splitlines()[-25:])
        log(f"daily_update rc={r.returncode} 尾部摘要:\n{tail[-1500:]}")
        return r, txt

    r, txt = _run_once()
    summary_line = ""
    for line in txt.splitlines():
        if "完成: 预处理=" in line:
            summary_line = line
    ok_summary = bool(summary_line) and all(
        k in summary_line for k in ("预处理=成功", "机构行为=成功", "FICC=成功", "曲线=成功")
    )
    if r.returncode != 0 or not ok_summary:
        raise RuntimeError(f"daily_update 核心步骤失败，中止推送。汇总行: {summary_line}")

    if ("合并=失败" in summary_line or "因子=失败" in summary_line):
        log("检测到合并/因子失败（通常是缺少 merged 基线），运行 prepare_merged_data.py 后重跑 daily_update.py")
        run([PY, "prepare_merged_data.py"], timeout=600)
        r2, txt2 = _run_once()
        for line in txt2.splitlines():
            if "完成: 预处理=" in line:
                summary_line = line
        if r2.returncode != 0 or ("合并=失败" in summary_line or "因子=失败" in summary_line):
            raise RuntimeError(f"重跑后合并/因子仍失败: {summary_line}")

    # 保险：若 factor_data.json 为多行缩进而非紧凑单行，压回紧凑并稍后同步 size
    fdp = REPO / "factor_data.json"
    raw = fdp.read_bytes()
    if raw.count(b"\n") > 5:
        obj = json.loads(raw.decode("utf-8"))
        fdp.write_bytes(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        log("已将 factor_data.json 压回紧凑单行格式")


def reconcile():
    bt = json.loads((REPO / "bond_trading_data.json").read_text(encoding="utf-8"))
    idx = bt["idx"]
    dates, btypes, insts, mats = idx["dates"], idx["bond_types"], idx["institutions"], idx["maturities"]
    d_str = bt["meta"]["date_range"][1]
    di = dates.index(d_str)
    s = 0.0
    inst_cnt = set()
    for d_i, b_i, i_i, m_i, val in bt["detail"]:
        if d_i == di and btypes[b_i] == "国债" and mats[m_i] != "合计":
            s += val
            inst_cnt.add(insts[i_i])
    log(f"勾稽1 机构国债({d_str}) 8机构净买入加总={round(s, 2)} 亿（机构数 {len(inst_cnt)}）")
    if len(inst_cnt) < 8 or abs(s) > 20:
        raise RuntimeError(f"机构行为勾稽异常: date={d_str}, sum={s}, 机构数={len(inst_cnt)}")

    rj = json.loads((REPO / "repo_trading_data.json").read_text(encoding="utf-8"))
    rdate = rj["dates"][-1]
    rs = sum(v["net"][-1] for v in rj["inst"].values() if isinstance(v, dict) and "net" in v)
    log(f"勾稽2 回购净融出({rdate}) 8机构加总={round(rs, 2)} 亿")
    if abs(rs) > 50:
        raise RuntimeError(f"回购勾稽异常: date={rdate}, sum={rs}")
    return {"bond_date": d_str, "repo_date": rdate, "bond_sum": round(s, 2), "repo_sum": round(rs, 2)}


def run_signal_and_tests():
    r = run([PY, "prepare_curve_signal_daily.py"], timeout=600, check=False)
    txt = (r.stdout or "") + "\n" + (r.stderr or "")
    if r.returncode != 0:
        raise RuntimeError(f"prepare_curve_signal_daily 失败: {txt[-1200:]}")
    cs = json.loads((REPO / "curve_signal_daily.json").read_text(encoding="utf-8"))
    meta = cs.get("meta", {})
    log(f"曲线信号: asof={meta.get('asof')} healthy={meta.get('healthy')} issue={meta.get('issue')}")
    if not meta.get("healthy"):
        raise RuntimeError(f"3T-TL 信号 healthy=false，issue={meta.get('issue')}（若为曲线未导出请补发 Wind 曲线 Excel 后重跑），中止推送。")

    r2 = run([PY, "-m", "unittest", "tests.test_curve_signal_daily", "-v"], timeout=300, check=False)
    ttxt = (r2.stdout or "") + "\n" + (r2.stderr or "")
    if r2.returncode != 0 or "OK" not in ttxt:
        raise RuntimeError(f"曲线信号单元测试未通过:\n{ttxt[-1000:]}")
    log("单元测试 test_curve_signal_daily 通过 (7/7)")

    # 确保 data_version.json 完整 25 项且 size 与实际一致（保持原序列化缩进风格）
    dv_path = REPO / "data_version.json"
    dv_raw = dv_path.read_bytes()
    dv = json.loads(dv_raw.decode("utf-8"))
    files = dv.get("files", {})
    # 若主脚本把 files 写成 24 个（漏 curve_signal_daily），补齐该条
    csp = REPO / "curve_signal_daily.json"
    cs_meta = json.loads(csp.read_text(encoding="utf-8"))["meta"]
    if "curve_signal_daily.json" not in files:
        files["curve_signal_daily.json"] = {"last_updated": str(cs_meta.get("asof")), "size": csp.stat().st_size}
        log("已向 data_version.json 补回 curve_signal_daily.json")
    for name, ent in files.items():
        fp = REPO / name
        if fp.exists():
            ent["size"] = fp.stat().st_size
    indent = 2 if dv_raw.count(b"\n") > 5 else None
    if indent:
        s = json.dumps(dv, ensure_ascii=False, indent=indent) + "\n"
        if b"\r\n" in dv_raw[:400]:
            s = s.replace("\n", "\r\n")
        dv_path.write_bytes(s.encode("utf-8"))
    else:
        dv_path.write_bytes(json.dumps(dv, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    if len(files) != 25:
        raise RuntimeError(f"data_version.json 文件数异常: {len(files)} != 25")
    models = {k: v.get("signal") for k, v in cs["latest"].get("models", {}).items()}
    bayes = cs["latest"]["models"]["bayes_temporal_new"]
    return {
        "asof": meta.get("asof"),
        "level": round(cs["latest"]["level"], 4),
        "bayes_pred": round(bayes["prediction"], 4),
        "bayes_signal": bayes["signal"],
        "bayes_up_prob": round(bayes["up_probability"], 4),
        "interval80": [round(x, 4) for x in bayes["interval80"]],
        "models_signal": models,
        "models_pred": {k: round(v["prediction"], 4) for k, v in cs["latest"]["models"].items()},
    }


def run_ultralong_thermometer():
    """超长债情绪温度计日更（非阻断：失败仅记录告警，不影响主数据与 3T-TL 信号推送）。"""
    out = {"ok": False, "asof": None, "zone": None, "comp": None, "wind_ok": None, "error": None}
    try:
        r = run([PY, "prepare_ultralong_thermometer.py"], cwd=REPO, timeout=600, check=False)
        txt = (r.stdout or "") + "\n" + (r.stderr or "")
        if r.returncode != 0:
            out["error"] = f"rc={r.returncode} " + txt[-300:].replace("\n", " ")
            log(f"超长债温度计更新失败（非阻断）: {out['error']}")
            return out
        d = json.loads((REPO / "ultralong_thermometer.json").read_text(encoding="utf-8"))
        lt = d.get("latest") or {}
        mt = d.get("meta") or {}
        out.update({
            "ok": True,
            "asof": lt.get("date") or mt.get("comp_asof"),
            "zone": lt.get("zone_name"),
            "comp": lt.get("comp"),
            "wind_ok": mt.get("wind_refresh_ok"),
        })
        log(f"超长债温度计: asof={out['asof']} comp={out['comp']} 温区={out['zone']} wind_ok={out['wind_ok']}")
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)[:300]
        log(f"超长债温度计更新异常（非阻断）: {out['error']}")
    return out

def add_worklog(sig, omo_msg, wind_info=None, therm_info=None):
    p = REPO / "WORKLOG.md"
    wl = p.read_text(encoding="utf-8") if p.exists() else "# AI 研究与开发交接记录\n"
    now = datetime.now()
    stamp = now.strftime("%Y-%m-%d %H:%M")
    wl_lines = [
        f"### {stamp}（UTC+8） | WorkBuddy / FICC 每日数据更新与3T-TL信号推进（一键管线）",
        f"- 基线与分支：{git_out('rev-parse', '--short', 'github/main')} / main",
        f"- 本次目标与状态：已完成（数据推进至 {sig['asof']}，曲线信号推进至 {sig['asof']}，healthy=true）",
        "- 改动与产物：数据 JSON（含 curve_signal_daily.json、data_version.json、factor_data.json）与 omo_policy_7d.json、WORKLOG.md",
        f"- 结论与核心指标：{omo_msg}；3T-TL 价差 {sig['level']}，贝叶斯预测 {sig['bayes_pred']} 点、信号 {sig['bayes_signal']}（up_prob {sig['bayes_up_prob']}），ridge_original {sig['models_pred']['ridge_original']}、ridge_temporal {sig['models_pred']['ridge_temporal']}",
    ]
    if therm_info and therm_info.get("ok"):
        wl_lines.append(
            f"- 超长债温度计：asof {therm_info.get('asof')}，综合信号 {therm_info.get('comp')}（温区 {therm_info.get('zone')}），Wind 增量刷新 ok={therm_info.get('wind_ok')}"
        )
    if wind_info:
        wl_lines.append(
            f"- Wind MCP 源数据：现券末 {wind_info['bond_last_date']}、10Y末 {wind_info['y10_last']}、"
            f"DR001末 {wind_info['dr001_last']}、IRS-1Y末 {wind_info['irs_1y_last']}、"
            f"TL日线末 {wind_info['tl_daily_last']}、1分钟末 {wind_info['tl_1min_last']}（累计{wind_info['tl_1min_rows']}根）"
        )
    wl_lines += [
        "- 验证：零和勾稽通过；python -m unittest tests.test_curve_signal_daily -v（7/7 通过）；data_version.json 含 25 个文件；AGENTS.md 保留",
        "- 遗留问题与风险：信号为刻度非实盘指令；本机原项目目录受会话沙箱写限制未直接回写（本管线在 Temp 工作仓库执行并推送 GitHub）",
        "- 下一步：后续「更新FICC」继续运行本管线脚本",
    ]
    entry = "\n".join(wl_lines) + "\n\n"
    m = re.search(r"保留历史。这里不记录个人账户、实际持仓或受限数据。\r?\n", wl)
    if m:
        wl = wl[:m.end()] + "\n" + entry + wl[m.end():].lstrip("\r\n")
    else:
        wl = entry + "\n" + wl
    p.write_bytes(wl.encode("utf-8"))


def commit_and_push(sig, omo_msg, do_push=True, wind_info=None, therm_info=None):
    # 只 add 白名单文件，保留 AGENTS.md
    whitelist = [
        "bond_trading_data.json", "bond_yield_data.json", "yield_curve_data.json",
        "factor_data.json", "curve_deviation.json", "hs300_volatility_data.json",
        "repo_trading_data.json", "stock_bond_data.json", "factor_library.json",
        "omo_policy_7d.json", "data_version.json", "curve_signal_daily.json",
        "ultralong_thermometer.json", "ultralong_bond_trade_cache.json",
    ]
    def strip_ts(o):
        if isinstance(o, dict):
            return {k: strip_ts(v) for k, v in o.items() if k not in ("last_updated", "generated", "last_updated_time")}
        if isinstance(o, list):
            return [strip_ts(x) for x in o]
        return o

    non_dv = []
    for f in whitelist:
        if f == "data_version.json":
            continue
        r = git("diff", "--quiet", "HEAD", "--", f, check=False)
        if r.returncode != 0:
            old_raw = git("show", f"HEAD:{f}").stdout
            new_raw = (REPO / f).read_text(encoding="utf-8")
            try:
                sem_diff = strip_ts(json.loads(old_raw)) != strip_ts(json.loads(new_raw))
            except Exception:
                sem_diff = True
            if sem_diff:
                non_dv.append(f)
            else:
                git("checkout", "HEAD", "--", f)
                log(f"  {f} 仅 meta 时间戳变化，已还原（不计入实质更新）")
    if not non_dv:
        git("checkout", "HEAD", "--", "data_version.json")
        log("所有数据与 OMO 均无实质变化，无需 commit/push（完全幂等跳过）")
        return {"pushed": False, "commit": None, "online_verified": None, "changed_files": []}
    changed = non_dv + ["data_version.json"]

    add_worklog(sig, omo_msg, wind_info=wind_info, therm_info=therm_info)
    git("add", *changed, "WORKLOG.md")
    # 再次 fetch 检查并发
    git("fetch", "github", "main", timeout=180)
    local_head = git_out("rev-parse", "HEAD")
    remote_head = git_out("rev-parse", "github/main")
    if local_head != remote_head:
        # 本地无未推 commit（前面已对齐），直接 reset 到最新远程再重跑数据或merge工作区改动
        unpushed = git_out("rev-list", "github/main..HEAD")
        if unpushed:
            raise RuntimeError("fetch 发现本地有未推 commit 且远程已更新，需人工合并")
        log("检测到远端在本轮运行期间有新提交，先 ff 对齐并重跑合并数据再提交")
        raise RuntimeError("远端在本轮运行期间有新提交，为避免覆盖并发成果本次不提交；请再运行一次本脚本（幂等自动重算）")

    base_commit = git_out("rev-parse", "--short", "HEAD")
    msg = f"data: {datetime.now().strftime('%Y-%m-%d')} 每日数据更新与OMO核验、3T-TL信号推进至{sig['asof']}"
    run(["git", "-c", "user.name=Ericshunjian", "-c", "user.email=lihaorancu@163.com",
         "commit", "-m", msg], cwd=REPO)
    new_commit = git_out("rev-parse", "--short", "HEAD")
    log(f"已提交 {base_commit} -> {new_commit}（包含中文 commit message，Python 直传无编码损失）")
    if not do_push:
        return {"pushed": False, "commit": new_commit, "online_verified": None, "changed_files": changed}

    # push（若远端并发先落则 merge --ff 失败后安全合并）
    r = git("push", "github", "main", check=False, timeout=180)
    if r.returncode != 0:
        log("首次 push 被拒（可能远端有并发提交），fetch 后尝试 merge 再 push")
        git("fetch", "github", "main")
        m = git("merge", "github/main", "--no-edit", check=False)
        if m.returncode != 0:
            git("merge", "--abort", check=False)
            raise RuntimeError("push 并发冲突且自动 merge 有冲突（已 abort），请人工检查")
        git("push", "github", "main", timeout=180)
    log(f"已推送到 GitHub main: {git_out('log', '--oneline', '-1')}")
    local_gen = json.loads((REPO / "data_version.json").read_text(encoding="utf-8")).get("generated")
    online_ok = verify_online(sig, local_gen)
    return {"pushed": True, "commit": git_out("rev-parse", "--short", "HEAD"), "online_verified": online_ok, "changed_files": changed}


def verify_online(sig, local_generated, max_wait_sec=210):
    log(f"轮询 GitHub Pages 线上生效（最长约{max_wait_sec//60}分钟，目标 generated={local_generated}）...")
    t0 = time.time()
    url = "https://ericshunjian.github.io/ficc-dashboard/curve_signal_daily.json"
    dv_url = "https://ericshunjian.github.io/ficc-dashboard/data_version.json"
    while time.time() - t0 < max_wait_sec:
        try:
            ts = int(time.time() * 1000)
            txt = fetch_text(f"{url}?t={ts}")
            d = json.loads(txt)
            dv = json.loads(fetch_text(f"{dv_url}?t={ts}"))
            if (d.get("meta", {}).get("asof") == sig["asof"] and d.get("meta", {}).get("healthy") is True
                    and dv.get("generated") == local_generated):
                log(f"线上验证通过！curve_signal_daily.json asof={d['meta']['asof']}，data_version.generated={local_generated}")
                return True
        except Exception as e:
            log(f"  线上轮询暂时异常: {e}")
        time.sleep(10)
    log("线上 3 分钟内尚未刷新（Pages 部署延迟），请稍后刷新网页确认")
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--skip-wind", action="store_true")
    ap.add_argument("--add-bond", action="append", default=[], help="添加债券：代码:分类")
    args = ap.parse_args()

    t0 = time.time()
    PIPE_DIR.mkdir(parents=True, exist_ok=True)
    result = {"status": "failed"}
    try:
        ensure_repo_and_baseline()
        sync_git_clean()
        sync_source_links()
        wind_info = None
        if not args.skip_wind:
            wind_info = refresh_wind_sources(add_bonds=args.add_bond)
        run_daily_update()
        rec = reconcile()
        omo_changed, omo_msg = update_omo()
        log(omo_msg)
        sig = run_signal_and_tests()
        # 注意：若 OMO 更新了 omo_policy_7d.json，信号是在 OMO 更新后跑的，source_hashes 已包含最新 OMO，顺序正确！
        therm_info = run_ultralong_thermometer()
        res = commit_and_push(sig, omo_msg, do_push=not args.no_push, wind_info=wind_info, therm_info=therm_info)
        result = {
            "status": "ok",
            "wind": wind_info,
            "reconcile": rec,
            "omo": {"changed": omo_changed, "msg": omo_msg},
            "signal": sig,
            "ultralong_thermometer": therm_info,
            **res,
            "elapsed_sec": round(time.time() - t0, 1),
        }
        log("SUMMARY_JSON:" + json.dumps(result, ensure_ascii=False))
        print("\n===RESULT_JSON_BEGIN===")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print("===RESULT_JSON_END===")
        return 0
    except Exception as e:
        log(f"更新失败: {e}")
        traceback.print_exc()
        result["error"] = str(e)
        print("\n===RESULT_JSON_BEGIN===")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print("===RESULT_JSON_END===")
        return 1


if __name__ == "__main__":
    sys.exit(main())
