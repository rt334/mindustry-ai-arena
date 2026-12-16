#!/usr/bin/env python3
"""实机验收 `/control` 跨帧控制修复（TODO §17.12）。

验证链路：
1. POST /control?op=enter&unit=<id>      → 成功返回 controlling ...
2. 跨帧等待（≥ 0.3s）后 POST /control?op=move&x=&y= → 不再报 not controlling any unit，且坐标确实移动
3. POST /control?op=fire&x=&y=&on=true   → 成功返回 shooting=true
4. POST /control?op=fire&x=&y=&on=false  → 成功返回 shooting=false
5. POST /control?op=pos                  → 不传 unit 时回退到当前接管单位
6. POST /control?op=release              → 成功释放，释放后再调 move 应明确报 1005 not controlling any unit
"""
from __future__ import annotations

import math
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "skill", "scripts"))
import arena


def poll_until(pred, timeout=5.0, interval=0.15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = pred()
        if v:
            return v
        time.sleep(interval)
    return None


def main() -> int:
    cli = arena.Client("alpha")
    st = cli.get("state")
    assert st.get("ok"), f"/state 失败: {st}"
    units = [u for u in st["data"].get("units", []) if u.get("team") == st["data"].get("teamId", st["data"].get("team"))]
    assert units, "alpha 队没有存活单位，请先 setup"

    u = units[0]
    uid = u["id"]
    ux, uy = int(u["x"] // 8), int(u["y"] // 8)
    print(f"目标单位: id={uid} type={u.get('type')} tile=({ux},{uy})")

    # 1. enter
    r_enter = cli.post("control", op="enter", unit=uid)
    assert r_enter.get("ok"), f"enter 失败: {r_enter}"
    print(f"  [PASS] enter: {r_enter['data']['message']}")

    # 2. 跨帧后 move（等至少几个 tick，确认控制权不丢）
    t0 = cli.get("state")["data"]["tick"]
    poll_until(lambda: cli.get("state")["data"]["tick"] >= t0 + 15, timeout=3.0)

    tx, ty = ux + 4, uy
    r_move = cli.post("control", op="move", x=tx, y=ty)
    assert r_move.get("ok"), f"跨帧 move 失败: {r_move}"
    print(f"  [PASS] cross-tick move: {r_move['data']['message']}")

    # 轮询确认实际位移
    moved = poll_until(lambda: _dist_from(cli, uid, ux, uy) >= 1.5, timeout=4.0)
    assert moved, "move 后单位未产生有效位移"
    print(f"  [PASS] 实测位移 >= 1.5 格")

    # 3. fire on=true
    r_fire_on = cli.post("control", op="fire", x=tx + 2, y=ty, on="true")
    assert r_fire_on.get("ok") and "shooting=true" in r_fire_on["data"]["message"], f"fire on 失败: {r_fire_on}"
    print(f"  [PASS] fire on=true: {r_fire_on['data']['message']}")

    # 4. fire on=false
    r_fire_off = cli.post("control", op="fire", x=tx + 2, y=ty, on="false")
    assert r_fire_off.get("ok") and "shooting=false" in r_fire_off["data"]["message"], f"fire off 失败: {r_fire_off}"
    print(f"  [PASS] fire on=false: {r_fire_off['data']['message']}")

    # 5. pos 省略 unit 回退到接管单位
    r_pos = cli.post("control", op="pos")
    assert r_pos.get("ok"), f"pos 缺省 unit 失败: {r_pos}"
    print(f"  [PASS] pos (implicit controlled unit): ok")

    # 6. release + 释放后 move 必须拒绝
    r_rel = cli.post("control", op="release")
    assert r_rel.get("ok"), f"release 失败: {r_rel}"
    r_after = cli.post("control", op="move", x=ux, y=uy)
    assert not r_after.get("ok") and r_after.get("code") == 1005, f"release 后 move 应报 1005: {r_after}"
    print(f"  [PASS] release 后 move 被正确拦截 (code=1005)")
    print("ALL /control FIX CHECKS PASSED")
    return 0


def _dist_from(cli, uid, ox, oy):
    st = cli.get("state")
    for u in st.get("data", {}).get("units", []):
        if u["id"] == uid:
            return math.hypot(u["x"] / 8.0 - ox, u["y"] / 8.0 - oy)
    return 0.0


if __name__ == "__main__":
    sys.exit(main())
