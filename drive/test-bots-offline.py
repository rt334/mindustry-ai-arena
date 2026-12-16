#!/usr/bin/env python3
"""离线测试：策略（silicon_line / miner_multi）、World.buildable(solid/passable)、
arena-eval 评分/Pareto/联赛矩阵、score.py 累计产量口径。

零服务器依赖，秒级完成。
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from bots import actions
from bots.world import World
from bots.strategy import silicon_line, miner_multi


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_world(w=26, h=26, with_coal=True, with_sand=True):
    """构造带核心、矿脉、岩壁的离线 World 实例。"""
    world = World()
    world.team = "sharded"
    world.team_id = 1
    world.tick = 100
    world.world_w = w
    world.world_h = h
    world.tiles = {}
    for y in range(h):
        for x in range(w):
            is_wall = (x == 0 or y == 0 or x == w - 1 or y == h - 1)
            t = {
                "x": x, "y": y,
                "visible": True,
                "floor": "stone",
                "block": "stone-wall" if is_wall else "air",
                "solid": is_wall,
                "passable": not is_wall,
            }
            world.tiles[(x, y)] = t

    # 3x3 核心放在 (10..12, 10..12)，中心 (11,11)
    core_b = {
        "x": 11, "y": 11, "anchorX": 10, "anchorY": 10,
        "size": 3, "block": "core-shard", "team": 1, "health": 1100,
    }
    world.buildings = [core_b]
    for cy in range(10, 13):
        for cx in range(10, 13):
            world.tiles[(cx, cy)]["block"] = "core-shard"
            world.tiles[(cx, cy)]["solid"] = True
            world.tiles[(cx, cy)]["passable"] = False

    # 煤矿放在 (16..18, 10..12) —— 距核心够远不贴核
    if with_coal:
        for y in range(10, 13):
            for x in range(16, 19):
                world.tiles[(x, y)]["drop"] = "coal"
                world.tiles[(x, y)]["overlay"] = "ore-coal"

    # 沙矿放在 (4..6, 10..12) —— 在核心另一侧，天然远离煤带
    if with_sand:
        for y in range(10, 13):
            for x in range(4, 7):
                world.tiles[(x, y)]["drop"] = "sand"
                world.tiles[(x, y)]["floor"] = "sand-floor"

    # 铜矿放在 (10..12, 13..15) —— 贴核心上方（方便扩建铜钻或兜底）
    for y in range(13, 16):
        for x in range(10, 13):
            world.tiles[(x, y)]["drop"] = "copper"
            world.tiles[(x, y)]["overlay"] = "ore-copper"

    world.tiles_loaded = True
    world.tiles_settled = True
    world.stalls = []
    world.rates_core = {"silicon": 0.4}
    return world


def _apply_actions(world, acts):
    """在离线 World 上把 place 动作立刻落成已建方块。"""
    sizes = {
        "mechanical-drill": 2,
        "silicon-smelter": 2,
        "combustion-generator": 1,
        "router": 1,
        "conveyor": 1,
        "power-node": 1,
    }
    placed = []
    for a in acts:
        ep, p = actions.encode(a)
        if ep != "place":
            continue
        x, y, blk = int(p["x"]), int(p["y"]), p["block"]
        sz = sizes.get(blk, 1)
        o = (sz - 1) // 2
        cx, cy = x + o, y + o
        # 检查所有占地格可建
        for dy in range(sz):
            for dx in range(sz):
                assert world.buildable(x + dx, y + dy), (
                    f"试图在不可建格 ({x + dx},{y + dy}) 放置 {blk} @({x},{y})"
                )
        world.buildings.append({
            "x": cx, "y": cy, "anchorX": x, "anchorY": y,
            "size": sz, "block": blk, "team": 1,
            "rot": int(p.get("rot", 0)),
        })
        for dy in range(sz):
            for dx in range(sz):
                t = world.tiles[(x + dx, y + dy)]
                t["block"] = blk
                t["solid"] = True
                t["passable"] = False
        placed.append((x, y, blk, int(p.get("rot", 0))))
    return placed


def test_world_buildable():
    w = World()
    w.team = "sharded"
    w.tiles = {
        (1, 1): {"x": 1, "y": 1, "visible": True, "floor": "stone", "block": "air", "solid": False, "passable": True},
        # B1: 自定义非 -wall 命名的实心地形，只靠 solid/passable 识别
        (2, 1): {"x": 2, "y": 1, "visible": True, "floor": "stone", "block": "boulder", "solid": True, "passable": False},
        (3, 1): {"x": 3, "y": 1, "visible": True, "floor": "deepwater", "block": "air", "solid": False, "passable": False},
        # 兼容老接口（无 solid/passable 字段）
        (4, 1): {"x": 4, "y": 1, "visible": True, "floor": "stone", "block": "air"},
        (5, 1): {"x": 5, "y": 1, "visible": True, "floor": "stone", "block": "stone-wall"},
    }
    assert w.buildable(1, 1) is True
    assert w.buildable(2, 1) is False, "solid=True 必须不可建"
    assert w.buildable(3, 1) is False, "passable=False 必须不可建"
    assert w.buildable(4, 1) is True, "老格式空地应可建"
    assert w.buildable(5, 1) is False, "老格式 -wall 应不可建"
    assert w.buildable(99, 99) is False, "未知格不可建"
    print("  [PASS] World.buildable solid/passable + legacy fallback")


def test_silicon_line_full_flow():
    world = _make_world(with_coal=True, with_sand=True)
    strat = silicon_line.Strategy()
    mem = {}
    all_placed = []

    for step in range(12):
        world.tick += 60
        acts = strat.decide(world, mem)
        all_placed.extend(_apply_actions(world, acts))
        if mem.get("stage") == "monitor":
            break

    assert mem.get("stage") == "monitor", f"未进入 monitor，停在 {mem.get('stage')} ({mem.get('note')})"
    blocks = [b[2] for b in all_placed]
    assert "silicon-smelter" in blocks, "缺少 silicon-smelter"
    assert "combustion-generator" in blocks, "缺少 combustion-generator"
    assert "router" in blocks, "未规划共享 router"
    assert blocks.count("mechanical-drill") >= 2, "至少应有煤钻+沙钻"
    assert blocks.count("conveyor") >= 2, "缺少煤线/沙线传送带"

    plan = mem["plan"]
    # 验证煤带与沙带无交集（不混料）
    coal_set = set(plan["coal_path"])
    sand_set = set(plan["sand_path"])
    assert coal_set.isdisjoint(sand_set), "煤带与沙带重叠！"
    # 验证共享 router 同时邻接发电机和冶炼厂
    rx, ry = plan["router"]
    adj_r = {(rx + 1, ry), (rx - 1, ry), (rx, ry + 1), (rx, ry - 1)}
    assert plan["gen"] in adj_r, "共享 router 未邻接发电机"
    assert any(c in adj_r for c in plan["smelter_cells"]), "共享 router 未邻接硅冶炼厂"
    # 验证监控阶段写入了 silicon_rate 与 stall_summary
    strat.decide(world, mem)
    assert "silicon_rate" in mem and "stall_summary" in mem
    print(f"  [PASS] silicon_line 6阶段全流程 (placed={len(all_placed)} blocks, "
          f"router={plan['router']}, smelter={plan['smelter']}, gen={plan['gen']})")


def test_silicon_line_fallback():
    world = _make_world(with_coal=False, with_sand=True)
    strat = silicon_line.Strategy()
    mem = {}
    acts = strat.decide(world, mem)
    assert mem.get("plan") is None
    assert mem.get("fallback_done") is True
    assert len(acts) >= 1 and acts[0].get("block") == "mechanical-drill"
    _apply_actions(world, acts)
    print("  [PASS] silicon_line 无煤种子铜矿兜底")


def test_miner_multi_smoke():
    world = _make_world()
    strat = miner_multi.Strategy()
    mem = {}
    acts = strat.decide(world, mem)
    assert len(acts) >= 1
    _apply_actions(world, acts)
    print("  [PASS] miner_multi 基础冒烟")


def test_arena_eval_pareto_and_league():
    ev = _load_module("arena_eval", os.path.join(ROOT, "drive", "arena-eval.py"))

    # Pareto 严格支配测试（pareto_verdict(a, b) 判 b 相对 a）
    a = {"gross_est": 2.0, "produced": 120, "stalled": 0, "cmd_err": 0}
    b = {"gross_est": 1.0, "produced": 60, "stalled": 1, "cmd_err": 0}
    assert ev.pareto_verdict(a, b) == "loss"
    assert ev.pareto_verdict(b, a) == "win"
    assert ev.pareto_verdict(a, a) == "tie"

    # 互不支配（A 产能高但停机多，B 产能低但零停机）→ incomparable
    c = {"gross_est": 2.5, "produced": 150, "stalled": 3, "cmd_err": 0}
    d = {"gross_est": 1.5, "produced": 90, "stalled": 0, "cmd_err": 0}
    assert ev.pareto_verdict(c, d) == "incomparable"

    # 效率门槛保护：gross=0（例如 null）不能靠 0 建筑拿到高效率
    assert ev._efficiency_of({"gross_est": 0.0, "blocks": 1}) == 0.0
    assert ev._efficiency_of({"gross_est": 2.0, "blocks": 4}) == 0.5

    # 端到端测试 --report-only 联赛矩阵（3 个选手）
    fake_records = [
        {"contender": "null", "seed": 1, "valid": True, "ticks": 3600, "gross_est": 0.0, "produced": 0, "spent": 0, "drill_ips": 0.0, "blocks": 1, "stalled": 0, "cmd_ok": 0, "cmd_err": 0},
        {"contender": "null", "seed": 2, "valid": True, "ticks": 3600, "gross_est": 0.0, "produced": 0, "spent": 0, "drill_ips": 0.0, "blocks": 1, "stalled": 0, "cmd_err": 0, "cmd_ok": 0},
        {"contender": "miner", "seed": 1, "valid": True, "ticks": 3600, "gross_est": 72.0, "produced": 72, "spent": 20, "drill_ips": 1.2, "blocks": 5, "stalled": 0, "cmd_ok": 5, "cmd_err": 0},
        {"contender": "miner", "seed": 2, "valid": True, "ticks": 3600, "gross_est": 66.0, "produced": 66, "spent": 20, "drill_ips": 1.1, "blocks": 5, "stalled": 0, "cmd_ok": 5, "cmd_err": 0},
        {"contender": "silicon_line", "seed": 1, "valid": True, "ticks": 3600, "gross_est": 156.0, "produced": 156, "spent": 80, "drill_ips": 2.6, "blocks": 12, "stalled": 0, "cmd_ok": 12, "cmd_err": 0},
        {"contender": "silicon_line", "seed": 2, "valid": True, "ticks": 3600, "gross_est": 144.0, "produced": 144, "spent": 75, "drill_ips": 2.4, "blocks": 11, "stalled": 0, "cmd_ok": 11, "cmd_err": 0},
    ]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
        json.dump(fake_records, tf)
        path = tf.name
    try:
        for mode in ("pareto", "gross", "efficiency", "net"):
            res = subprocess.run(
                [sys.executable, os.path.join(ROOT, "drive", "arena-eval.py"),
                 "--report-only", path, "--rank-by", mode],
                capture_output=True, text=True, check=True,
            )
            assert "League 两两矩阵" in res.stdout, f"{mode} 模式缺少联赛矩阵"
    finally:
        os.unlink(path)
    print("  [PASS] arena-eval Pareto 支配 + 效率门槛 + 联赛矩阵 (--report-only)")


def test_score_cumulative():
    sc = _load_module("score_mod", os.path.join(ROOT, "drive", "score.py"))

    # 达标（metric >= threshold）：效率分按 metric/blocks*100 计，警报罚分 held_sum/60 照扣
    r_hit = sc.compute_score(metric=600, blocks=30, held_sum=120.0, threshold=600)
    assert r_hit["meets"] is True
    assert abs(r_hit["efficiency"] - 20.0) < 1e-6
    assert abs(r_hit["penalty"] - 2.0) < 1e-6
    assert abs(r_hit["score"] - (2000.0 - 2.0)) < 1e-6

    # 未达标：效率分严格为 0，停机惩罚照扣 → 负分
    r_miss = sc.compute_score(metric=120, blocks=10, held_sum=180.0, threshold=600)
    assert r_miss["meets"] is False
    assert abs(r_miss["penalty"] - 3.0) < 1e-6
    assert abs(r_miss["score"] - (-3.0)) < 1e-6

    # core_stock_of 汇总核心物品库存
    blds = [
        {"team": 1, "block": "core-shard", "items": {"silicon": 150, "copper": 500}},
        {"team": 1, "block": "silicon-smelter", "items": {"silicon": 10}},
        {"team": 2, "block": "core-shard", "items": {"silicon": 999}},
    ]
    assert sc.core_stock_of(blds, 1, "silicon") == 150
    print("  [PASS] score.py 累计产量口径 + 门槛门控 + 负分惩罚 + core_stock_of")


def test_world_ack_and_map_requests():
    w = World()
    w.on_frame("state", {"tick": 100, "playing": True, "team": "sharded", "teamId": 1, "worldW": 120, "worldH": 120}, 100)
    w.push_ack({"id": 1, "tick": 100, "ok": True, "status": 200, "endpoint": "place", "params": {"x": 5, "y": 5}})
    w.push_ack({"id": 2, "tick": 102, "ok": False, "status": 409, "code": 1409, "endpoint": "place", "params": {"x": 6, "y": 6}})
    assert len(w.recent_acks) == 2
    assert len(w.failed_acks(since_tick=101)) == 1
    assert w.failed_acks(since_tick=101)[0]["code"] == 1409

    # request_map 裁剪边界且去重
    w.request_map(-10, -5, 40, 40)
    w.request_map(-10, -5, 40, 40)
    reqs = w.drain_map_requests()
    assert reqs == [(0, 0, 40, 40)], f"unexpected reqs: {reqs}"
    assert w.drain_map_requests() == []

    # 敌我过滤（不把 team=0 中立算敌方）
    w.on_frame("buildings", [
        {"x": 10, "y": 10, "team": 1, "block": "core-shard"},
        {"x": 20, "y": 20, "team": 0, "block": "conveyor"},
        {"x": 90, "y": 90, "team": 2, "block": "core-shard"},
    ], 102)
    assert len(w.enemy_cores()) == 1 and w.enemy_cores()[0]["x"] == 90
    print("  [PASS] World ack 缓冲 + request_map 去重裁剪 + enemy_* 查询")


def test_defense_turret_flow():
    from bots.strategy.defense_turret import Strategy as DefStrategy
    w = _make_world(w=28, h=28)
    w.world_w = 80
    w.world_h = 80
    w.on_frame("units", [{"id": 10, "team": 1, "type": "alpha", "x": 88, "y": 88, "canBuild": True}], w.tick)
    st = DefStrategy()
    mem = {}

    # 拍 1：建铜钻
    acts1 = st.decide(w, mem)
    assert len(acts1) == 1 and acts1[0]["block"] == "mechanical-drill"
    _apply_actions(w, acts1)

    # 拍 2：部署 router + duo 炮塔 + 弹药传送带
    w.tick += 20
    acts2 = st.decide(w, mem)
    blocks2 = [a["block"] for a in acts2 if a.get("op") == "place"]
    assert "router" in blocks2 and "duo" in blocks2, f"expected router+duo, got {blocks2}"
    _apply_actions(w, acts2)

    # 拍 3：敌方单位逼近 → 下达 /command attack 并调用 request_map
    w.tick += 120
    w.on_frame("units", [
        {"id": 10, "team": 1, "type": "alpha", "x": 88, "y": 88, "canBuild": True},
        {"id": 99, "team": 2, "type": "dagger", "x": 18 * 8, "y": 11 * 8, "tileX": 18, "tileY": 11},
    ], w.tick)
    acts3 = st.decide(w, mem)
    assert any(a.get("op") == "command" and a.get("action") == "attack" for a in acts3), f"expected attack cmd, got {acts3}"
    assert len(w.drain_map_requests()) >= 1
    print(f"  [PASS] defense_turret 全流程 (turrets={blocks2.count('duo')}, engage cmd OK)")


def test_pvp_rush_flow():
    from bots.strategy.pvp_rush import Strategy as RushStrategy
    w = _make_world(w=28, h=28)
    w.world_w = 80
    w.world_h = 80
    st = RushStrategy()
    mem = {}

    # 1) 铜钻
    a1 = st.decide(w, mem)
    assert a1 and a1[0]["block"] == "mechanical-drill"
    _apply_actions(w, a1)

    # 2) 铜带
    w.tick += 20
    a2 = st.decide(w, mem)
    _apply_actions(w, a2)

    # 3) ground-factory(dagger) + 发电 + 煤钻
    w.tick += 20
    a3 = st.decide(w, mem)
    fac_acts = [a for a in a3 if a.get("block") == "ground-factory"]
    assert fac_acts and fac_acts[0].get("config") == "dagger", f"expected ground-factory(dagger), got {a3}"
    _apply_actions(w, a3)

    # 4) 煤线完成进入 combat
    w.tick += 20
    a4 = st.decide(w, mem)
    _apply_actions(w, a4)
    assert mem["stage"] == "combat"

    # 5) 未见敌人 → 侦察 move 命令 + request_map
    w.tick += 200
    w.on_frame("units", [
        {"id": 1, "team": 1, "type": "alpha", "x": 88, "y": 88, "tileX": 11, "tileY": 11, "canBuild": True},
        {"id": 2, "team": 1, "type": "dagger", "x": 112, "y": 88, "tileX": 14, "tileY": 11, "canBuild": False},
        {"id": 3, "team": 1, "type": "dagger", "x": 120, "y": 88, "tileX": 15, "tileY": 11, "canBuild": False},
    ], w.tick)
    a5 = st.decide(w, mem)
    assert any(a.get("op") == "command" and a.get("action") == "move" for a in a5), f"expected scout move, got {a5}"

    # 6) 发现敌方核心 → 集结 2 台 dagger 发起 attack
    w.tick += 200
    w.buildings.append({"x": 70, "y": 65, "team": 2, "block": "core-shard"})
    a6 = st.decide(w, mem)
    atk = [a for a in a6 if a.get("op") == "command" and a.get("action") == "attack"]
    assert atk and atk[0]["units"] == [2, 3] and (atk[0]["x"], atk[0]["y"]) == (70, 65), f"unexpected atk: {a6}"
    print("  [PASS] pvp_rush 全流程 (铜钻→ground-factory(dagger)→侦察→编队进攻)")


def test_arena_eval_pvp():
    ev = _load_module("arena_eval_pvp", os.path.join(ROOT, "drive", "arena-eval.py"))

    # 击破核心直接判胜
    m1 = {
        "mode": "pvp", "seed": 1, "valid": True,
        "alpha": {"contender": "pvp_rush", "core_alive": True, "core_hp": 1100, "combat_units": 3, "blocks": 12, "gross_est": 50, "produced": 40},
        "beta":  {"contender": "defense_turret", "core_alive": False, "core_hp": 0, "combat_units": 0, "blocks": 6, "gross_est": 30, "produced": 20},
    }
    w1, r1 = ev.pvp_match_verdict(m1)
    assert (w1, r1) == ("alpha", "core_destroyed")
    m1["winner"], m1["reason"] = w1, r1

    # 换边局由 alpha（defense_turret）击破敌方全部核心获胜
    m2 = {
        "mode": "pvp", "seed": 1, "valid": True,
        "alpha": {"contender": "defense_turret", "core_alive": True, "core_hp": 820, "combat_units": 2, "blocks": 18, "gross_est": 80, "produced": 60},
        "beta":  {"contender": "pvp_rush", "core_alive": False, "core_hp": 0, "combat_units": 0, "blocks": 8, "gross_est": 40, "produced": 20},
    }
    w2, r2 = ev.pvp_match_verdict(m2)
    assert (w2, r2) == ("alpha", "core_destroyed")
    m2["winner"], m2["reason"] = w2, r2

    # 双方核心仍存活时（即使血量/建筑/积分不同）不判胜负 → unresolved
    m3 = {
        "mode": "pvp", "seed": 1, "valid": False,
        "alpha": {"contender": "defense_turret", "core_alive": True, "core_hp": 1100, "combat_units": 5, "blocks": 20, "gross_est": 100, "produced": 80},
        "beta":  {"contender": "pvp_rush", "core_alive": True, "core_hp": 400, "combat_units": 0, "blocks": 3, "gross_est": 10, "produced": 5},
    }
    assert ev.pvp_match_verdict(m3) == ("draw", "unresolved")

    elo = ev.compute_elo([m1, m2], ["pvp_rush", "defense_turret"])
    assert abs(elo["pvp_rush"] + elo["defense_turret"] - 3000.0) < 0.2

    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
        json.dump([m1, m2], tf)
        path = tf.name
    try:
        res = subprocess.run(
            [sys.executable, os.path.join(ROOT, "drive", "arena-eval.py"), "--report-only", path],
            capture_output=True, text=True, check=True,
        )
        assert "PvP 排行榜" in res.stdout and "Elo" in res.stdout
    finally:
        os.unlink(path)
    print("  [PASS] arena-eval 原版 PvP 判胜（仅击破全核心）+ Elo 守恒 + --report-only")


def test_sandbox_ast_and_latency():
    from pathlib import Path
    from bots.sandbox import LatencyTracker, audit_strategy_file, audit_strategy_source

    # 全部内置策略必须通过 AST 沙箱审查
    strat_dir = Path(ROOT) / "bots" / "strategy"
    checked = 0
    for p in sorted(strat_dir.glob("*.py")):
        if p.name.startswith("_") or p.name == "base.py":
            continue
        viols = audit_strategy_file(p)
        assert not viols, f"内置策略 {p.name} 未通过沙箱审计: {viols}"
        checked += 1
    assert checked >= 6, f"期望至少 6 个内置策略，实际 {checked}"

    # 恶意越权代码必须被拦截
    bad_samples = [
        "import os\nos.system('whoami')\n",
        "from subprocess import Popen\n",
        "def decide(w, m):\n    open('/etc/passwd')\n",
        "def decide(w, m):\n    eval('1+1')\n",
        "def decide(w, m):\n    return ().__class__.__subclasses__()\n",
    ]
    for code in bad_samples:
        viols = audit_strategy_source(code)
        assert viols, f"沙箱漏放了恶意样本: {code!r}"

    # LatencyTracker 连续超时熔断与 P50/P95/Max 统计
    lt = LatencyTracker(limit_ms=50.0, max_strikes=3)
    assert lt.record(10.0) is False
    assert lt.record(60.0) is False
    assert lt.record(70.0) is False
    assert lt.record(20.0) is False  # 正常一拍清零连续计数
    assert lt.record(80.0) is False
    assert lt.record(90.0) is False
    assert lt.record(100.0) is True  # 第 3 次连续超时触发熔断
    s = lt.summary()
    assert s["timeout_over_count"] == 5 and s["decide_max_ms"] == 100.0 and s["decide_p95_ms"] >= 90.0
    print(f"  [PASS] AST 策略沙箱 ({checked} 个内置策略全过 + 5 类越权拦截) + 超时熔断器")


def test_manifest_and_launch_isolation():
    from pathlib import Path
    from bots.manifest import build_launch_spec, discover_manifests, parse_manifest, validate_manifest

    ms = discover_manifests()
    assert len(ms) >= 5 and "pvp_rush" in ms and "defense_turret" in ms
    for cid, m in ms.items():
        assert not validate_manifest(m), f"manifest {cid} 校验失败"

    # 验证剥离 ARENA_ADMIN_TOKEN 并注入 ARENA_TOKEN
    os.environ["ARENA_ADMIN_TOKEN"] = "SECRET_SHOULD_BE_STRIPPED"
    try:
        cmd, env, cwd = build_launch_spec(
            ms["pvp_rush"],
            agent="alpha",
            token="player-tok-123",
            seconds=60.0,
            trace_path=Path(ROOT) / "_work" / "t.jsonl",
            enforce_sandbox=True,
        )
        assert "--sandbox" in cmd and "--strategy" in cmd
        assert env.get("ARENA_TOKEN") == "player-tok-123"
        assert "ARENA_ADMIN_TOKEN" not in env
    finally:
        os.environ.pop("ARENA_ADMIN_TOKEN", None)

    # 外部语言 command 选手清单解析
    ext = parse_manifest({
        "id": "rust_bot_v1",
        "name": "Rust Bot",
        "author": "bob",
        "kind": "command",
        "model": "rust/custom",
        "command": ["./bin/bot", "--fast"],
    })
    ecmd, eenv, _ = build_launch_spec(
        ext, agent="beta", token="tok-beta", seconds=120.0,
        trace_path=Path(ROOT) / "_work" / "b.jsonl", enforce_sandbox=True,
    )
    assert ecmd == ["./bin/bot", "--fast"] and eenv["ARENA_AGENT"] == "beta"
    print(f"  [PASS] Contender Manifest ({len(ms)} 个内置选手 + 外部语言协议 + 凭据隔离)")


def test_map_symmetry_offline():
    from pathlib import Path
    sym = _load_module("map_sym", os.path.join(ROOT, "drive", "map-symmetry.py"))
    res = sym.analyze_recording(Path(ROOT) / "replay" / "samples" / "demo-match.jsonl")
    assert res["w"] == 40 and res["h"] == 28
    assert res["symmetryScore"] >= 90.0 and res["fair"] is True, f"对称度过低: {res}"
    assert res["coreOffsetTiles"] <= 1

    # 反向测试：故意把所有矿堆在队 1 附近，必须被判不公平（防假绿）
    w, h = 20, 20
    floors = ["stone"] * (w * h)
    walls = [None] * (w * h)
    ores = [None] * (w * h)
    for y in range(2, 6):
        for x in range(2, 6):
            ores[y * w + x] = "ore-copper"
    unfair = sym.analyze_symmetry(
        w, h, floors, ores, walls,
        [{"team": 1, "x": 4, "y": 4}, {"team": 2, "x": 15, "y": 15}],
        radius=10, map_name="unfair-test",
    )
    assert unfair["fair"] is False and unfair["oreParityScore"] == 0.0
    print(f"  [PASS] map-symmetry 正反双测 (demo={res['symmetryScore']}/100, unfair={unfair['symmetryScore']}/100)")


def test_forfeit_verdict_and_trace_profile():
    from pathlib import Path
    ev = _load_module("arena_eval_forfeit", os.path.join(ROOT, "drive", "arena-eval.py"))

    # 双核同毁判平
    m_ko = {
        "alpha": {"contender": "a", "core_alive": False, "core_hp": 0},
        "beta": {"contender": "b", "core_alive": False, "core_hp": 0},
    }
    assert ev.pvp_match_verdict(m_ko) == ("draw", "double_ko")

    # 双方核心均存活时（无论进程是否异常退出）按原版规则不判胜，返回 unresolved
    m_alive = {
        "alpha": {"contender": "a", "core_alive": True, "core_hp": 1100, "bot_rc": 3},
        "beta": {"contender": "b", "core_alive": True, "core_hp": 1100, "bot_rc": 0},
    }
    assert ev.pvp_match_verdict(m_alive) == ("draw", "unresolved")

    # trace_profile 从 stop 汇总读取 APM/P95/限流
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8") as tf:
        tf.write(json.dumps({"tick": 10, "ack": {"ok": True}}) + "\n")
        tf.write(json.dumps({"tick": 20, "ack": {"ok": False, "code": 1429}}) + "\n")
        tf.write(json.dumps({
            "event": "stop", "ack_ok": 20, "ack_err": 2, "rate_limited": 1,
            "apm": 44.0, "decide_p50_ms": 8.5, "decide_p95_ms": 19.2, "decide_max_ms": 31.0,
        }) + "\n")
        tpath = Path(tf.name)
    try:
        prof = ev.trace_profile(tpath)
        assert prof["cmd_ok"] == 20 and prof["cmd_err"] == 2 and prof["rate_limited"] == 1
        assert prof["apm"] == 44.0 and prof["decide_p95_ms"] == 19.2
    finally:
        tpath.unlink(missing_ok=True)
    print("  [PASS] 原版核心归零判胜/双核同毁/未决平局 + trace_profile APM/P95/限流画像")


def test_arena_league_dry_simulate():
    from pathlib import Path
    with tempfile.TemporaryDirectory() as td:
        out_rel = os.path.relpath(td, ROOT)
        res = subprocess.run(
            [sys.executable, os.path.join(ROOT, "drive", "arena-league.py"),
             "--dry-simulate", "--season", "Test-S0",
             "--contenders", "pvp_rush,defense_turret,miner",
             "--maps", "veins", "--seeds", "1", "--seconds", "60",
             "--out", out_rel],
            cwd=ROOT, capture_output=True, text=True, check=True,
        )
        assert "天梯榜" in res.stdout
        lb = json.loads((Path(td) / "leaderboard.json").read_text(encoding="utf-8"))
        assert lb["season"] == "Test-S0" and lb["totalMatches"] == 6 and len(lb["standings"]) == 3
        assert len(list((Path(td) / "matches").glob("*.json"))) == 6
    print("  [PASS] arena-league --dry-simulate 循环赛调度 + 单局账本 + 天梯聚合")


def main():
    test_world_buildable()
    test_world_ack_and_map_requests()
    test_silicon_line_full_flow()
    test_silicon_line_fallback()
    test_miner_multi_smoke()
    test_defense_turret_flow()
    test_pvp_rush_flow()
    test_arena_eval_pareto_and_league()
    test_arena_eval_pvp()
    test_score_cumulative()
    test_sandbox_ast_and_latency()
    test_manifest_and_launch_isolation()
    test_map_symmetry_offline()
    test_forfeit_verdict_and_trace_profile()
    test_arena_league_dry_simulate()
    print("ALL OFFLINE BOT/EVAL/SCORE/ARENA TESTS PASSED")


if __name__ == "__main__":
    main()
