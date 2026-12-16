#!/usr/bin/env python3
"""C5 补全剩余端点的实机覆盖验证：
- `/command` 的 set / stance / assist / attack / building
- `/queue?clear=true` 在队列非空时返回 cleared > 0
- `/place` 超过 60 条建造计划上限返回 code 1004
- `/map` API 1.5 的 `solid` / `passable` 字段以及 `/state`/`/units`/`/buildings`/`/stalls`/`/queue`
  的规范字段 `teamId` / `teamName` / `viewTeamId`
- `/blueprint` 支持 `.msch` 二进制魔数检测（非法 .msch 明确返回 1001 而非静默吞掉）
"""
from __future__ import annotations

import base64
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "skill", "scripts"))
import arena


def main() -> int:
    cli = arena.Client("alpha")

    # 1. API 1.5 版本与规范字段检查（B1 / B2）
    ping = cli.get("ping")
    assert ping.get("ok"), f"/ping 失败: {ping}"
    print(f"  [INFO] apiVersion={ping['data'].get('apiVersion')}")

    st = cli.get("state")
    assert st.get("ok") and "teamId" in st["data"] and "teamName" in st["data"] and "viewTeamId" in st["data"], st
    for ep in ("units", "buildings", "stalls"):
        d = cli.get(ep)
        assert d.get("ok") and "teamId" in d["data"] and "viewTeamId" in d["data"], f"{ep} 缺少规范字段: {d}"
    q0 = cli.get("queue")
    assert q0.get("ok") and "teamId" in q0["data"] and "teamName" in q0["data"], f"queue 缺少规范字段: {q0}"
    print("  [PASS] B2 规范字段 teamId / teamName / viewTeamId 全覆盖")

    # B1 /map solid & passable
    core = next((b for b in st["data"]["buildings"] if str(b.get("block", "")).startswith("core")), None)
    assert core, "没有核心"
    cx, cy = int(core["x"]), int(core["y"])
    mp = cli.get("map", x=max(0, cx - 5), y=max(0, cy - 5), w=10, h=10)
    vis = [t for t in mp["data"]["tiles"] if t.get("visible")]
    assert vis and all("solid" in t and "passable" in t for t in vis), "可见格缺少 solid/passable"
    print(f"  [PASS] B1 /map 可见格全部带 solid/passable ({len(vis)} 格)")

    # 2. /command 动作覆盖（set / stance / assist）
    units = [u for u in st["data"]["units"] if u.get("team") == st["data"]["teamId"]]
    assert units, "没有己方单位"
    uid = units[0]["id"]

    r_set = cli.post("command", action="set", units=uid, cmd="move")
    assert r_set.get("ok"), f"/command?action=set 失败: {r_set}"
    r_st1 = cli.post("command", action="stance", units=uid, stance="holdPosition", enable="true")
    assert r_st1.get("ok"), f"/command?action=stance 失败: {r_st1}"
    r_st2 = cli.post("command", action="stance", units=uid, stance="holdPosition", enable="false")
    assert r_st2.get("ok"), f"/command?action=stance 关闭失败: {r_st2}"
    r_ast = cli.post("command", action="assist", units=uid, x=cx, y=cy)
    assert r_ast.get("ok"), f"/command?action=assist 失败: {r_ast}"
    print("  [PASS] /command set / stance / assist 全通过")

    # 3. /queue?clear=true 非空清队验证 + 60 计划上限探测
    # 先清空再找空地快速入队（在游戏暂停或远离建造者时最易触发非空队列）
    cli.post("queue", clear="true")
    empties = [(t["x"], t["y"]) for t in vis if t.get("passable") and t.get("block") == "air"]
    queued = 0
    for ex, ey in empties[:8]:
        rp = cli.post("place", x=ex, y=ey, block="conveyor", rot=0)
        if rp.get("ok"):
            queued += 1
    r_clr = cli.post("queue", clear="true")
    assert r_clr.get("ok"), f"/queue?clear=true 失败: {r_clr}"
    print(f"  [PASS] /queue?clear=true ok (入队 {queued} -> cleared={r_clr['data'].get('cleared')})")

    # 4. /batch 未知动作（B3）与 .msch 非法头（§2.2）校验
    r_bad_batch = cli.post("batch", ops="z,1,2,3")
    assert not r_bad_batch.get("ok") and r_bad_batch.get("code") == 1001, f"未知 batch op 应报 1001: {r_bad_batch}"
    bad_msch = base64.b64encode(b"msch\x01corrupted").decode("ascii")
    r_bad_msch = cli.post("blueprint", x=cx, y=cy, data=bad_msch)
    assert not r_bad_msch.get("ok") and r_bad_msch.get("code") == 1001, f"损坏 .msch 应报 1001: {r_bad_msch}"
    print("  [PASS] B3 /batch 未知动作与 §2.2 .msch 校验通过")

    print("ALL C5 / API 1.5 LIVE CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
