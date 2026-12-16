#!/usr/bin/env python3
"""实机实验脚本：矿机加水加速（C4，预期 1.6×）+ 混线 junction/sorter 交替验证（C3）。

需要在运行中的 Mindustry AI Arena 服务器上执行（建议 `--sandbox` 模式下快速采样）：
  python drive/verify-water-boost.py --mode water
  python drive/verify-water-boost.py --mode mix
"""
from __future__ import annotations

import argparse
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "skill", "scripts"))
import arena


def poll_until(pred, timeout=15.0, interval=0.25):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = pred()
        if v:
            return v
        time.sleep(interval)
    return None


def sample_drill_ips(cli, ax: int, ay: int, wait_s: float = 3.0) -> float:
    time.sleep(wait_s)
    d = cli.get("drill")
    for dr in (d.get("data") or {}).get("drills", []):
        if abs(dr.get("x", -99) - ax) <= 1 and abs(dr.get("y", -99) - ay) <= 1:
            return float(dr.get("itemsPerSecond") or 0.0)
    return 0.0


def run_water_experiment(cli) -> int:
    print("== C4 矿机加水加速实测（mechanical-drill + mechanical-pump）==")
    m = cli.get("map")
    tiles = { (t["x"], t["y"]): t for t in (m.get("data") or {}).get("tiles", []) if t.get("visible") }

    # 寻找靠近水格的铜/煤/铅 2x2 钻机位
    water_tiles = [(x, y) for (x, y), t in tiles.items()
                   if "water" in str(t.get("floor", "")) and not t.get("deep")]
    if not water_tiles:
        print("  当前视野内没有浅水格，请换带水的种子或开阔视野后重试")
        return 2

    best = None
    for wx, wy in water_tiles:
        for dx in range(-4, 5):
            for dy in range(-4, 5):
                ax, ay = wx + dx, wy + dy
                cells = [(ax + ox, ay + oy) for oy in range(2) for ox in range(2)]
                if not all(tiles.get(c, {}).get("passable", False) for c in cells):
                    continue
                ores = [tiles[c].get("drop") for c in cells if tiles[c].get("drop") in ("copper", "lead", "coal")]
                if len(ores) >= 2:
                    best = ((ax, ay), (wx, wy), ores[0])
                    break
            if best:
                break
        if best:
            break

    if not best:
        print("  未在水源 4 格内找到可建钻机位")
        return 2

    (ax, ay), (wx, wy), ore = best
    print(f"  选点: drill@({ax},{ay}) ore={ore}, pump@({wx},{wy})")
    r1 = cli.post("place", x=ax, y=ay, block="mechanical-drill", rot=0)
    assert r1.get("ok"), f"放钻机失败: {r1}"
    assert poll_until(lambda: any(b["block"] == "mechanical-drill" and abs(b["x"] - ax) <= 1 and abs(b["y"] - ay) <= 1
                                  for b in cli.get("buildings")["data"]["buildings"])), "钻机未建成"

    base_ips = sample_drill_ips(cli, ax, ay, wait_s=3.5)
    print(f"  无水基础产率: {base_ips:.3f} /s")

    # 放抽水机并用 conduit 连向钻机
    r2 = cli.post("place", x=wx, y=wy, block="mechanical-pump", rot=0)
    print(f"  放抽水机结果: ok={r2.get('ok')} ({r2.get('error') or r2.get('data', {}).get('message')})")
    if not r2.get("ok"):
        return 1

    # 简单 L 型 conduit 铺设
    cx, cy = wx, wy
    while cx != ax:
        nx = cx + (1 if ax > cx else -1)
        rot = 0 if ax > cx else 2
        if (nx, cy) != (ax, ay):
            cli.post("place", x=nx, y=cy, block="conduit", rot=rot)
        cx = nx
    while cy != ay:
        ny = cy + (1 if ay > cy else -1)
        rot = 1 if ay > cy else 3
        if (cx, ny) != (ax, ay):
            cli.post("place", x=cx, y=ny, block="conduit", rot=rot)
        cy = ny

    boosted_ips = sample_drill_ips(cli, ax, ay, wait_s=5.0)
    ratio = boosted_ips / base_ips if base_ips > 0 else 0.0
    print(f"  加水后产率: {boosted_ips:.3f} /s  倍率={ratio:.2f}×（理论 1.60×）")
    return 0 if ratio >= 1.35 else 1


def run_mix_experiment(cli) -> int:
    print("== C3 混线 junction / overflow-gate 结构对照检测 ==")
    st = cli.get("stalls")
    assert st.get("ok"), f"/stalls 失败: {st}"
    print(f"  当前产线警报数: {st['data'].get('stalledCount')} (teamId={st['data'].get('teamId')}, viewTeamId={st['data'].get('viewTeamId')})")
    for s in st["data"].get("stalls", [])[:10]:
        print(f"    - ({s.get('x')},{s.get('y')}) {s.get('block')} kind={s.get('kind')} cause={s.get('cause')}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="C3/C4 矿机加水加速与混线对照实测")
    ap.add_argument("--agent", default="alpha")
    ap.add_argument("--mode", choices=("water", "mix"), default="water")
    args = ap.parse_args()
    cli = arena.Client(args.agent)
    return run_water_experiment(cli) if args.mode == "water" else run_mix_experiment(cli)


if __name__ == "__main__":
    sys.exit(main())
