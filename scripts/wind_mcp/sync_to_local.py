# -*- coding: utf-8 -*-
"""把 Wind MCP 生成的最新纯数值数据文件同步到 D 盘和桌面（由用户在 Windows 中双击 bat 运行）。"""
import argparse
import os
import shutil
import sys
from pathlib import Path

BOND = "FICC原始数据（现券）.xlsx"
CURVE = "FICC原始数据（衍生品、收益率曲线）.xlsx"
TL = "TL.CFE.xlsx"
M1 = "TL_1min.csv"


def run(root_dir=None):
    src_dir = Path(__file__).resolve().parent
    if root_dir:
        d_dir = Path(root_dir) / "D_dir"
        desktop_dir = Path(root_dir) / "Desktop"
        bdir = Path(root_dir) / "backup_wind_formulas"
    else:
        d_dir = Path(r"D:/工作1/研究课题/收益率曲线")
        desktop_dir = Path.home() / "Desktop"
        bdir = d_dir / "备份_Wind插件原件"
    d_dir.mkdir(parents=True, exist_ok=True)
    bdir.mkdir(parents=True, exist_ok=True)

    pairs = [
        (src_dir / BOND, d_dir / BOND, bdir / BOND.replace(".xlsx", "_Wind公式原版.xlsx")),
        (src_dir / CURVE, d_dir / CURVE, bdir / CURVE.replace(".xlsx", "_Wind公式原版.xlsx")),
        (src_dir / TL, desktop_dir / TL, bdir / TL.replace(".xlsx", "_Wind原版.xlsx")),
    ]
    try:
        for src, dst, bak in pairs:
            if not src.exists():
                raise FileNotFoundError(f"找不到生成好的源文件：{src}")
            if not bak.exists() and dst.exists():
                shutil.copy2(str(dst), str(bak))
                print(f"[备份] 已备份原文件 -> {bak}")
        for src, dst, _ in pairs:
            tmp_dst = dst.with_name(dst.name + ".syncing")
            shutil.copy2(str(src), str(tmp_dst))
            os.replace(str(tmp_dst), str(dst))
            print(f"[同步] {src.name} -> {dst} ({dst.stat().st_size / 1024:.0f} KB)")
        m_src = src_dir / M1
        if m_src.exists():
            m_dst = d_dir / M1
            shutil.copy2(str(m_src), str(m_dst))
            print(f"[同步] {M1} -> {m_dst}")
        print("\n同步完成！D 盘和桌面的文件已是最新纯数值版。")
        return 0
    except PermissionError as e:
        print("\n【文件被占用】请先关闭 Excel 中打开的现券、衍生品曲线以及桌面 TL.CFE.xlsx，再重新双击。")
        print(f"系统提示：{e}")
        return 2
    except Exception as e:  # noqa: BLE001
        print(f"\n同步失败：{e}")
        return 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=None)
    args = ap.parse_args()
    sys.exit(run(args.root))
