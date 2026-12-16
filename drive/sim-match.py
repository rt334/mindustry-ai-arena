#!/usr/bin/env python3
"""本地真实策略对抗引擎（无需 JVM）：严格遵循原版 Mindustry v7 (Serpulo) 规则运行 `bots/strategy/*.py`。

双边 AI（Alpha 队 1 vs Beta 队 2）在 180° 点对称战场（52×32）上进行完全原版 PvP 对抗：
- 原版建筑数值、消耗、血量、射程、装填、电力、单位属性与单位上限（每核心每兵种 8 个）；
- 真实建造队列：`/place` 仅下达建造计划，由 `alpha` 核心单位飞入 27.5 格建造半径内按原版建造速度逐个焊接（未完工建筑不可工作且可被敌方击毁）；`/break` 拆除返还 50% 建材；`alpha` 空闲时自动采掘铜/铅入核，被击毁后在核心重生；
- 原版钻机公式：`getDrillTime(item) = drillTime + 50 * hardness`（机械钻 `600`，阶 2；气动钻 `400`，阶 3 可采钛）；
- 原版传送带物流：`conveyor` 速度 `0.03 格/tick`（4.8 件/秒，单格容量 3）；`router` 单格容量 1；`junction` 双向直通；
- 原版电力网络：`combustion-generator` (+60/s，2s 烧 1 煤)、`solar-panel` (+6/s)、`power-node`（连接距离 6 格 + 目标半径，最多 10 连线）；`silicon-smelter` (-30/s)、`ground-factory` (-72/s)、`mender` (-18/s)、`arc`（充能开火时 -198/s）；
- 原版加工与军工：`graphite-press`（2 煤 → 1 石墨 / 1.5s）、`silicon-smelter`（1 煤 + 2 沙 → 1 硅 / 0.67s）、`ground-factory`（`dagger` 10硅10铅/15s、`crawler` 8硅10煤/10s、`nova` 30硅20铅20钛/40s）；
- 严格原版胜负条件：无时间上限，仅当一方全部核心被击破时胜出。
"""
from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import math
import random
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bots import actions  # noqa: E402
from bots.manifest import discover_manifests, resolve_contender  # noqa: E402
from bots.sandbox import LatencyTracker, audit_strategy_file  # noqa: E402
from bots.world import World  # noqa: E402

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# 方向定义：0=东(+x), 1=南(+y), 2=西(-x), 3=北(-y)
DIRS = ((1, 0), (0, 1), (-1, 0), (0, -1))

# 原版 Serpulo 矿石硬度（Items.java）
ORE_HARDNESS = {
    "sand": 0,
    "copper": 1,
    "lead": 1,
    "coal": 2,
    "titanium": 3,
    "thorium": 4,
}

# 原版 Serpulo 物品建造耗时权重（Items.java: 1 cost = 1 tick at buildSpeed 1.0）
ITEM_BUILD_COST = {
    "copper": 0.5,
    "lead": 0.7,
    "coal": 1.0,
    "sand": 1.0,
    "graphite": 1.0,
    "silicon": 0.8,
    "titanium": 1.0,
    "metaglass": 1.0,
    "thorium": 1.1,
    "surge-alloy": 1.2,
}

# 原版 Mindustry v7 Blocks.java 精确参数
BLOCK_META = {
    "core-shard": {"size": 3, "hp": 1100, "cost": {}, "unitCap": 8, "itemCap": 4000},
    "mechanical-drill": {"size": 2, "hp": 160, "cost": {"copper": 12}, "tier": 2, "drillTime": 600.0},
    "pneumatic-drill": {"size": 2, "hp": 160, "cost": {"copper": 18, "graphite": 10}, "tier": 3, "drillTime": 400.0},
    "laser-drill": {"size": 3, "hp": 360, "cost": {"copper": 35, "graphite": 30, "silicon": 30, "titanium": 20}, "tier": 4, "drillTime": 280.0},
    "conveyor": {"size": 1, "hp": 45, "cost": {"copper": 1}},
    "titanium-conveyor": {"size": 1, "hp": 65, "cost": {"copper": 1, "lead": 1, "titanium": 1}},
    "router": {"size": 1, "hp": 40, "cost": {"copper": 3}},
    "distributor": {"size": 2, "hp": 160, "cost": {"copper": 4, "lead": 4}},
    "junction": {"size": 1, "hp": 30, "cost": {"copper": 2}},
    "unloader": {"size": 1, "hp": 70, "cost": {"titanium": 25, "silicon": 30}},
    "combustion-generator": {"size": 1, "hp": 40, "cost": {"copper": 25, "lead": 15}},
    "solar-panel": {"size": 1, "hp": 40, "cost": {"lead": 10, "silicon": 15}},
    "power-node": {"size": 1, "hp": 40, "cost": {"copper": 1, "lead": 3}, "laserRange": 6.0, "maxNodes": 10},
    "graphite-press": {"size": 2, "hp": 160, "cost": {"copper": 75, "lead": 30}},
    "silicon-smelter": {"size": 2, "hp": 160, "cost": {"copper": 30, "lead": 25}},
    "surge-smelter": {"size": 3, "hp": 360, "cost": {"silicon": 80, "lead": 80, "thorium": 70}},
    "ground-factory": {"size": 3, "hp": 360, "cost": {"copper": 50, "lead": 120, "silicon": 80}},
    "mender": {"size": 1, "hp": 80, "cost": {"copper": 25, "lead": 30}},
    "copper-wall": {"size": 1, "hp": 320, "cost": {"copper": 6}},
    "copper-wall-large": {"size": 2, "hp": 1280, "cost": {"copper": 24}},
    "duo": {"size": 1, "hp": 250, "cost": {"copper": 35}},
    "arc": {"size": 1, "hp": 260, "cost": {"copper": 50, "lead": 50}},
    "hail": {"size": 1, "hp": 260, "cost": {"copper": 40, "graphite": 17}},
    "salvo": {"size": 2, "hp": 960, "cost": {"copper": 100, "graphite": 80, "titanium": 50}},
}

CONVEYOR_BLOCKS = ("conveyor", "titanium-conveyor")
CONVEYOR_SPEED = {
    "conveyor": 0.03,           # 原版 4.8 件/秒
    "titanium-conveyor": 0.08,  # 原版 11 件/秒
}

# 原版原地升级映射：允许直接在己方低阶方块上覆盖建造高阶方块（返还旧方块 50% 建材）
UPGRADE_FROM = {
    "titanium-conveyor": {"conveyor"},
    "pneumatic-drill": {"mechanical-drill"},
    "laser-drill": {"mechanical-drill", "pneumatic-drill"},
}

POWER_BLOCKS = {
    "combustion-generator", "solar-panel", "power-node",
    "silicon-smelter", "surge-smelter", "laser-drill",
    "ground-factory", "arc", "mender",
}

# 原版稳态耗电（单位/秒；arc 仅在充能开火时额外耗电 198/s）
POWER_DEMAND_IDLE = {
    "silicon-smelter": 30.0,
    "laser-drill": 66.0,
    "surge-smelter": 240.0,
    "ground-factory": 72.0,
    "mender": 18.0,
}

# 原版炮塔弹药表（Blocks.java）
DUO_AMMO = {
    "copper": {"dmg": 9.0, "mult": 2, "reload_mult": 1.0},
    "graphite": {"dmg": 18.0, "mult": 4, "reload_mult": 0.6},
    "silicon": {"dmg": 12.0, "mult": 5, "reload_mult": 1.0},
}
HAIL_AMMO = {
    "graphite": {"dmg": 33.0, "rad": 2.35, "mult": 2},
    "silicon": {"dmg": 30.0, "rad": 2.35, "mult": 2},
}
SALVO_AMMO = {
    "copper": {"dmg": 44.0, "mult": 5, "reload_mult": 1.0},     # 11 × 4 shots
    "graphite": {"dmg": 80.0, "mult": 4, "reload_mult": 0.8},   # 20 × 4 shots
    "silicon": {"dmg": 60.0, "mult": 5, "reload_mult": 1.5},    # 15 × 4 shots
    "titanium": {"dmg": 88.0, "mult": 4, "reload_mult": 1.0},   # 22 × 4 shots
}

# 原版 UnitTypes.java + Blocks.groundFactory 精确参数
# 速度换算：Mindustry 1 tile = 8px；speed(px/tick) / 8 = tiles/tick
UNIT_STATS = {
    "alpha": {
        "hp": 150.0, "maxHp": 150.0, "armor": 0.0,
        "flying": True, "canBoost": False,
        "speed": 3.0 / 8.0,         # 0.375 tiles/tick = 22.5 tiles/s
        "range": 16.25,             # 130px
        "dps": 15.0, "buildingDmgMult": 0.01,
        "canBuild": True, "buildSpeed": 0.5, "buildRange": 27.5,  # 220px
        "mineTier": 1, "mineSpeed": 6.5,
        "shot": "bullet",
    },
    "dagger": {
        "hp": 150.0, "maxHp": 150.0, "armor": 0.0,
        "flying": False, "canBoost": False,
        "speed": 0.5 / 8.0,         # 0.0625 tiles/tick = 3.75 tiles/s
        "range": 17.5,              # 140px
        "dps": 41.54,               # 9 dmg / 13 ticks alternating
        "buildingDmgMult": 1.0,
        "canBuild": False, "shot": "bullet",
        "cost": {"silicon": 10, "lead": 10}, "build_ticks": 60 * 15,
    },
    "crawler": {
        "hp": 150.0, "maxHp": 150.0, "armor": 0.0,
        "flying": False, "canBoost": False,
        "speed": 1.0 / 8.0,         # 0.125 tiles/tick = 7.5 tiles/s
        "range": 2.2,               # 自爆触发距离
        "dps": 0.0,
        "blast_dmg": 90.0, "blast_rad": 5.5,  # 44px = 5.5 tiles
        "shootOnDeath": True,
        "buildingDmgMult": 1.0,
        "canBuild": False, "shot": "blast",
        "cost": {"silicon": 8, "coal": 10}, "build_ticks": 60 * 10,
    },
    "nova": {
        "hp": 200.0, "maxHp": 200.0, "armor": 1.0,
        "flying": False, "canBoost": True,
        "speed": 0.55 / 8.0,        # 0.06875 tiles/tick = 4.125 tiles/s
        "range": 17.5,              # 140px
        "dps": 31.2,                # 13 dmg / 25 ticks alternating
        "buildingDmgMult": 1.0,
        "heal_bldg_pct": 0.05,      # 炮弹命中己方建筑回复 5% 最大血量
        "repair_amt": 20.0, "repair_same_mult": 0.15,
        "repair_rad": 12.5, "repair_cd": 120,  # RepairFieldAbility(20, 120t, 100px)
        "canBuild": False, "buildSpeed": 0.3, "shot": "laser",
        "cost": {"silicon": 30, "lead": 20, "titanium": 20}, "build_ticks": 60 * 40,
    },
}


def _block_build_cost_units(block: str) -> float:
    """原版 Block.buildCost（单位：cost-ticks at buildSpeed=1.0）。"""
    cost = (BLOCK_META.get(block) or {}).get("cost") or {}
    total = sum(v * ITEM_BUILD_COST.get(k, 1.0) for k, v in cost.items())
    return max(0.5, float(total))


def _apply_armor(dmg: float, armor: float) -> float:
    """原版 Damage.applyArmor：max(dmg - armor, dmg * 0.1)。"""
    if armor <= 0:
        return dmg
    return max(dmg - armor, dmg * 0.1)


def _encode_rle(arr: list) -> list:
    out: list = []
    for v in arr:
        if out and out[-2] == v:
            out[-1] += 1
        else:
            out.extend([v, 1])
    return out


def _load_eval_and_league():
    def _imp(name, rel):
        spec = importlib.util.spec_from_file_location(name, ROOT / rel)
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        return mod
    return _imp("arena_eval_sim", "drive/arena-eval.py"), _imp("arena_league_sim", "drive/arena-league.py")


def _build_symmetric_map(w: int, h: int, seed: int):
    """生成 180° 点对称 80×48 原版 Serpulo PvP 战场（适配原版 29.4 格 hail / 23.8 格 salvo 射程与多钻采矿）。"""
    rng = random.Random(seed * 7919 + 17)
    floors = ["stone"] * (w * h)
    ores = [None] * (w * h)
    walls = [None] * (w * h)

    def put_sym(x: int, y: int, target: list, val):
        if 0 <= x < w and 0 <= y < h:
            target[y * w + x] = val
            mx, my = w - 1 - x, h - 1 - y
            target[my * w + mx] = val

    # 边界岩壁
    for x in range(w):
        put_sym(x, 0, walls, "stone-wall")
        put_sym(x, h - 1, walls, "stone-wall")
    for y in range(h):
        put_sym(0, y, walls, "stone-wall")
        put_sym(w - 1, y, walls, "stone-wall")

    # 中线两段战术掩体山脊，留出上/中/下三条宽阔进攻通道
    mid_x = w // 2
    for dy in range(10, 17):
        put_sym(mid_x - 1, dy, walls, "stone-wall")
        put_sym(mid_x, dy, walls, "stone-wall")

    # 中央沙地战区纹理（严格点对称）
    for y in range(h // 2 - 7, h // 2 + 7):
        for x in range(mid_x - 7, mid_x + 7):
            if walls[y * w + x] is None:
                put_sym(x, y, floors, "darksand")

    # 队 1 核心在 (12, 23)（3×3），队 2 核心点对称在 (67, 24)（核距 55 格，杜绝家门口炮台直轰敌核）
    c1 = (12, 23)
    c2 = (w - 1 - c1[0], h - 1 - c1[1])

    def paint_patch(cx: int, cy: int, ore_name: str, is_floor_sand: bool = False, pw: int = 4, ph: int = 4):
        for dy in range(ph):
            for dx in range(pw):
                tx, ty = cx + dx, cy + dy
                if 2 <= tx < w - 2 and 2 <= ty < h - 2 and walls[ty * w + tx] is None:
                    put_sym(tx, ty, ores, ore_name)
                    if is_floor_sand:
                        put_sym(tx, ty, floors, "sand-floor")

    dy_c = rng.randint(-1, 1)
    dy_l = rng.randint(-1, 1)
    # 基地周边标准原版 Serpulo 矿簇（支持 3~4 台机械钻并采满足原版煤电/炼硅配比）
    paint_patch(3, 21 + dy_c, "ore-copper", pw=4, ph=4)
    paint_patch(3, 12, "ore-lead", pw=4, ph=4)
    paint_patch(13, 10 + dy_l, "ore-coal", pw=6, ph=4)
    paint_patch(8, 31, "ore-sand", is_floor_sand=True, pw=6, ph=4)
    # 侧翼副煤脉（供石墨压块机 / crawler 独立采煤，避免与发电厂抢煤）
    paint_patch(20, 14, "ore-coal", pw=4, ph=3)
    # 中前部铜矿点（前线炮塔直供）
    paint_patch(24, 27, "ore-copper", pw=4, ph=3)
    # 侧翼钛矿点（需气动钻 tier>=3 开采，解锁钛传送带 / 激光钻 / nova / salvo）
    paint_patch(17, 36, "ore-titanium", pw=4, ph=4)
    # 后方钍矿点（需激光钻 tier>=4 通电开采，解锁巨浪合金熔炉 surge-smelter）
    paint_patch(4, 36, "ore-thorium", pw=4, ph=4)

    return {
        "w": w, "h": h,
        "floors": floors, "ores": ores, "walls": walls,
        "cores": [(1, c1[0], c1[1]), (2, c2[0], c2[1])],
    }


def _load_strategy_instance(strategy_name: str):
    strat_file = ROOT / "bots" / "strategy" / f"{strategy_name}.py"
    if not strat_file.exists():
        raise ValueError(f"找不到策略文件: {strat_file}")
    viols = audit_strategy_file(strat_file)
    if viols:
        raise ValueError(f"策略 {strategy_name} 未通过沙箱审计: {'; '.join(viols)}")
    mod = importlib.import_module(f"bots.strategy.{strategy_name}")
    return mod.Strategy()


def _building_border_neighbors(b: dict) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    ax, ay, sz = b["anchorX"], b["anchorY"], b["size"]
    own = {(ax + dx, ay + dy) for dy in range(sz) for dx in range(sz)}
    out = []
    for cx, cy in own:
        for dx, dy in DIRS:
            nx, ny = cx + dx, cy + dy
            if (nx, ny) not in own:
                out.append(((cx, cy), (nx, ny)))
    return out


def _buildings_touch(a: dict, b: dict) -> bool:
    ax0, ay0, asz = a["anchorX"], a["anchorY"], a["size"]
    bx0, by0, bsz = b["anchorX"], b["anchorY"], b["size"]
    x_overlap = max(ax0, bx0) < min(ax0 + asz, bx0 + bsz)
    y_overlap = max(ay0, by0) < min(ay0 + asz, by0 + bsz)
    x_touch = (ax0 + asz == bx0) or (bx0 + bsz == ax0)
    y_touch = (ay0 + asz == by0) or (by0 + bsz == ay0)
    return (x_touch and y_overlap) or (y_touch and x_overlap)


def run_simulated_match(
    alpha_id: str,
    beta_id: str,
    seed: int = 1,
    seconds: float = 0.0,
    map_id: str = "veins-sim",
    update_leaderboard: bool = True,
    stream_hz: float = 0.0,
) -> dict:
    """运行一局完全原版 Mindustry v7 (Serpulo) 规则的实时 Python 策略 PvP 对抗。"""
    w, h = 80, 48
    mdata = _build_symmetric_map(w, h, seed)
    floors, ores, walls = mdata["floors"], mdata["ores"], mdata["walls"]

    ma = resolve_contender(alpha_id)
    mb = resolve_contender(beta_id)
    if ma.kind != "strategy" or mb.kind != "strategy":
        raise ValueError("本地策略引擎当前仅支持内置 Python strategy 选手")

    strat_a = _load_strategy_instance(ma.entry)
    strat_b = _load_strategy_instance(mb.entry)

    next_bid = 1
    next_uid = 1
    buildings: dict[int, dict] = {}
    occ: dict[tuple[int, int], int] = {}
    build_queues: dict[int, list[int]] = {1: [], 2: []}
    alpha_respawn_tick: dict[int, int] = {1: 0, 2: 0}

    def add_building(team: int, block: str, ax: int, ay: int, rot: int = 0, config: str | None = None,
                     init_items: dict | None = None, constructing: bool = False) -> dict:
        nonlocal next_bid
        meta = BLOCK_META.get(block, {"size": 1, "hp": 100})
        sz = meta["size"]
        o = (sz - 1) // 2
        bid = next_bid
        next_bid += 1
        cfg = config
        if block == "ground-factory" and cfg not in ("dagger", "crawler", "nova"):
            cfg = "dagger"
        max_hp = float(meta["hp"])
        bcost = _block_build_cost_units(block)
        b = {
            "id": bid, "team": team, "block": block,
            "anchorX": ax, "anchorY": ay,
            "x": ax + o, "y": ay + o, "size": sz,
            "rot": rot & 3, "config": cfg,
            "health": max(10.0, max_hp * 0.1) if constructing else max_hp,
            "maxHealth": max_hp,
            "constructing": constructing,
            "build_cost": bcost,
            "build_done": 0.0 if constructing else bcost,
            "items": dict(init_items or {}),
            # 物流与生产内部状态
            "belt_q": [],          # conveyor: [[item, pos_float, moved_tick]]; router/dist: [[item, arrived_tick, from_cell]]; junction: [[item, arrived_tick, from_cell]]
            "rr_idx": 0,
            "drill_prog": 0.0,
            "smelt_cd": 0.0,
            "craft_cd": 0.0,
            "fuel_ticks": 0,
            "build_prog": 0.0,     # ground-factory 造兵进度
            "building_unit": None,
            "fire_cd": 0.0,
            "ammo_shots": 0,       # 炮塔当前单件弹药剩余发数（如 1 铜 = duo 2 发）
            "ammo_type": None,
            "arc_active": False,   # arc 仅在开火/充能期间耗电 198/s
            "mend_cd": 0.0,
            "powered": False,
            "power_eff": 0.0,
        }
        buildings[bid] = b
        for dy in range(sz):
            for dx in range(sz):
                occ[(ax + dx, ay + dy)] = bid
        return b

    def remove_building(bid: int):
        b = buildings.pop(bid, None)
        if not b:
            return None
        for dy in range(b["size"]):
            for dx in range(b["size"]):
                if occ.get((b["anchorX"] + dx, b["anchorY"] + dy)) == bid:
                    occ.pop((b["anchorX"] + dx, b["anchorY"] + dy), None)
        q = build_queues.get(b["team"])
        if q and bid in q:
            q.remove(bid)
        return b

    # 原版 core-shard 开局基础库存（零硅/零煤/零沙/零石墨/零钛）
    cores_by_team: dict[int, dict] = {}
    for team, cx, cy in mdata["cores"]:
        cores_by_team[team] = add_building(
            team, "core-shard", cx - 1, cy - 1, rot=0,
            init_items={"copper": 150, "lead": 100},
            constructing=False,
        )

    units: dict[int, dict] = {}

    def add_unit(team: int, utype: str, tx: float, ty: float) -> dict:
        nonlocal next_uid
        st = UNIT_STATS.get(utype, UNIT_STATS["dagger"])
        uid = next_uid
        next_uid += 1
        u = {
            "id": uid, "team": team, "type": utype,
            "x": tx * 8.0, "y": ty * 8.0,
            "tileX": int(tx), "tileY": int(ty),
            "health": st["hp"], "maxHealth": st["maxHp"],
            "armor": st.get("armor", 0.0),
            "flying": bool(st.get("flying", False)),
            "canBuild": bool(st.get("canBuild", False)),
            "order": None,
            "fire_cd": 0.0,
            "repair_cd": 0,
            "mine_prog": 0.0,
        }
        units[uid] = u
        return u

    for team, cx, cy in mdata["cores"]:
        add_unit(team, "alpha", cx + (2.5 if team == 1 else -2.5), cy)

    # ── 原版物理物流判定与传递 ───────────────────────────────────────────────
    def _sync_belt_items(b: dict):
        counts: dict[str, int] = {}
        for entry in b["belt_q"]:
            it = entry[0]
            counts[it] = counts.get(it, 0) + 1
        b["items"] = counts

    def _can_accept_item(dst: dict, item: str, src_cell: tuple[int, int], src_b: dict) -> bool:
        if dst["team"] != src_b["team"] or dst.get("constructing"):
            return False
        dblk = dst["block"]
        sblk = src_b["block"]

        if dblk.startswith("core"):
            cap = BLOCK_META.get(dblk, {}).get("itemCap", 4000)
            return dst["items"].get(item, 0) < cap

        if dblk in CONVEYOR_BLOCKS:
            q = dst["belt_q"]
            if len(q) >= 3:
                return False
            # 原版传送带间距：入口处必须留出 >= 0.35 格空位
            if q and q[-1][1] < 0.35:
                return False
            dx, dy = DIRS[dst["rot"] & 3]
            if (dst["x"] + dx, dst["y"] + dy) == src_cell:
                return False
            if sblk in CONVEYOR_BLOCKS and ((dst["rot"] + 2) & 3) == (src_b["rot"] & 3):
                return False
            return True

        if dblk == "router":
            return len(dst["belt_q"]) < 1

        if dblk == "distributor":
            return len(dst["belt_q"]) < 2

        if dblk == "junction":
            return len(dst["belt_q"]) < 12

        if dblk == "combustion-generator":
            return item == "coal" and dst["items"].get("coal", 0) < 10

        if dblk == "graphite-press":
            return item == "coal" and dst["items"].get("coal", 0) < 10

        if dblk == "silicon-smelter":
            if item == "coal":
                return dst["items"].get("coal", 0) < 10
            if item == "sand":
                return dst["items"].get("sand", 0) < 10
            return False

        if dblk == "surge-smelter":
            if item in ("copper", "lead", "titanium", "silicon"):
                return dst["items"].get(item, 0) < 12
            return False

        if dblk == "mender":
            return item == "silicon" and dst["items"].get("silicon", 0) < 10

        if dblk == "duo":
            return item in DUO_AMMO and dst["items"].get(item, 0) < 30

        if dblk == "salvo":
            return item in SALVO_AMMO and dst["items"].get(item, 0) < 30

        if dblk == "hail":
            return item in HAIL_AMMO and dst["items"].get(item, 0) < 30

        if dblk == "ground-factory":
            utype = dst.get("config") if dst.get("config") in ("dagger", "crawler", "nova") else "dagger"
            need = UNIT_STATS[utype].get("cost") or {}
            if item not in need:
                return False
            return dst["items"].get(item, 0) < max(20, need[item] * 2)

        return False

    def _deliver_item(dst: dict, item: str, tick: int, src_cell: tuple[int, int]):
        dblk = dst["block"]
        if dblk in CONVEYOR_BLOCKS:
            dst["belt_q"].append([item, 0.0, tick])
            _sync_belt_items(dst)
        elif dblk in ("router", "distributor", "junction"):
            dst["belt_q"].append([item, tick, src_cell])
            _sync_belt_items(dst)
        else:
            dst["items"][item] = dst["items"].get(item, 0) + 1
            if dblk.startswith("core"):
                cmd_stats[dst["team"]]["produced"] += 1

    def _try_dump_from_building(b: dict, item: str, tick: int, forbid_cell: tuple[int, int] | None = None) -> bool:
        neighbors = _building_border_neighbors(b)
        if not neighbors:
            return False
        n = len(neighbors)
        start = b["rr_idx"] % n
        for offset in range(n):
            idx = (start + offset) % n
            src_cell, dst_cell = neighbors[idx]
            if forbid_cell is not None and dst_cell == forbid_cell:
                continue
            dst_bid = occ.get(dst_cell)
            if not dst_bid or dst_bid == b["id"]:
                continue
            dst = buildings.get(dst_bid)
            if not dst:
                continue
            if _can_accept_item(dst, item, src_cell, b):
                _deliver_item(dst, item, tick, src_cell)
                b["rr_idx"] = (idx + 1) % n
                return True
        return False

    # ── 原版电力网络（邻接 + power-node 6格激光半径 + 10连接上限）────────────
    active_power_links: list[list] = []

    def update_power_grids(step_ticks: int):
        active_power_links.clear()
        for b in buildings.values():
            b["powered"] = False
            b["power_eff"] = 0.0

        for team in (1, 2):
            p_list = [
                b for b in buildings.values()
                if b["team"] == team and not b.get("constructing") and b["block"] in POWER_BLOCKS
            ]
            if not p_list:
                continue

            # 更新燃煤发电机（原版：+60/s，每 120 ticks = 2.0s 消耗 1 煤）
            gen_power: dict[int, float] = {}
            for b in p_list:
                blk = b["block"]
                if blk == "combustion-generator":
                    if b["fuel_ticks"] > 0:
                        b["fuel_ticks"] = max(0, b["fuel_ticks"] - step_ticks)
                        gen_power[b["id"]] = 60.0
                    elif b["items"].get("coal", 0) >= 1:
                        b["items"]["coal"] -= 1
                        if b["items"]["coal"] <= 0:
                            b["items"].pop("coal", None)
                        b["fuel_ticks"] = max(0, 120 - step_ticks)
                        gen_power[b["id"]] = 60.0
                    else:
                        gen_power[b["id"]] = 0.0
                elif blk == "solar-panel":
                    gen_power[b["id"]] = 6.0

            # 构建连通图：紧邻边接触 或 通过 power-node（原版 laserRange=6.0 + 目标size/2，每节点最多 10 连线）
            adj: dict[int, list[int]] = {b["id"]: [] for b in p_list}
            node_links: dict[int, int] = {b["id"]: 0 for b in p_list}
            edge_seen: set[tuple[int, int]] = set()
            n_p = len(p_list)

            # 1) 边接触直连（不占 power-node 连线槽位）
            for i in range(n_p):
                bi = p_list[i]
                for j in range(i + 1, n_p):
                    bj = p_list[j]
                    if _buildings_touch(bi, bj):
                        adj[bi["id"]].append(bj["id"])
                        adj[bj["id"]].append(bi["id"])
                        edge_seen.add((min(bi["id"], bj["id"]), max(bi["id"], bj["id"])))

            # 2) power-node 激光连线（距离从近到远，最多 maxNodes=10）
            for bi in p_list:
                if bi["block"] != "power-node":
                    continue
                cix = bi["anchorX"] + bi["size"] / 2.0
                ciy = bi["anchorY"] + bi["size"] / 2.0
                cands = []
                for bj in p_list:
                    if bj["id"] == bi["id"]:
                        continue
                    key = (min(bi["id"], bj["id"]), max(bi["id"], bj["id"]))
                    if key in edge_seen:
                        continue
                    cjx = bj["anchorX"] + bj["size"] / 2.0
                    cjy = bj["anchorY"] + bj["size"] / 2.0
                    dist = math.hypot(cix - cjx, ciy - cjy)
                    # 原版 PowerNode.overlaps: laserRange(6.0) + other.size / 2.0
                    if dist <= 6.0 + bj["size"] / 2.0:
                        cands.append((dist, bj, cjx, cjy))
                cands.sort(key=lambda x: x[0])
                for _, bj, cjx, cjy in cands:
                    if node_links[bi["id"]] >= 10:
                        break
                    if bj["block"] == "power-node" and node_links[bj["id"]] >= 10:
                        continue
                    key = (min(bi["id"], bj["id"]), max(bi["id"], bj["id"]))
                    if key in edge_seen:
                        continue
                    edge_seen.add(key)
                    adj[bi["id"]].append(bj["id"])
                    adj[bj["id"]].append(bi["id"])
                    node_links[bi["id"]] += 1
                    if bj["block"] == "power-node":
                        node_links[bj["id"]] += 1
                    active_power_links.append([round(cix, 1), round(ciy, 1), round(cjx, 1), round(cjy, 1), team, 0])

            # BFS 汇总各连通电网供需
            visited: set[int] = set()
            b_by_id = {b["id"]: b for b in p_list}
            for b in p_list:
                if b["id"] in visited:
                    continue
                q = deque([b["id"]])
                visited.add(b["id"])
                comp = []
                while q:
                    cid = q.popleft()
                    comp.append(cid)
                    for nb_id in adj[cid]:
                        if nb_id not in visited:
                            visited.add(nb_id)
                            q.append(nb_id)
                supply = sum(gen_power.get(cid, 0.0) for cid in comp)
                demand = 0.0
                for cid in comp:
                    cb = b_by_id[cid]
                    blk = cb["block"]
                    demand += POWER_DEMAND_IDLE.get(blk, 0.0)
                    if blk == "arc" and cb.get("arc_active"):
                        demand += 198.0
                eff = 1.0 if (supply > 0 and demand <= 0) else (min(1.0, supply / demand) if supply > 0 else 0.0)
                for cid in comp:
                    cb = b_by_id[cid]
                    cb["powered"] = supply > 0
                    cb["power_eff"] = eff

            for ln in active_power_links:
                if ln[4] == team:
                    for b in p_list:
                        cx = round(b["anchorX"] + b["size"] / 2.0, 1)
                        cy = round(b["anchorY"] + b["size"] / 2.0, 1)
                        if (cx == ln[0] and cy == ln[1]) or (cx == ln[2] and cy == ln[3]):
                            if b["powered"]:
                                ln[5] = 1
                            break

    # ── 双边对等 World 与统计 ────────────────────────────────────────────────
    worlds = {1: World(), 2: World()}
    mems = {1: {}, 2: {}}
    strats = {1: strat_a, 2: strat_b}
    trackers = {1: LatencyTracker(limit_ms=200.0, max_strikes=10), 2: LatencyTracker(limit_ms=200.0, max_strikes=10)}
    cmd_stats = {
        1: {"ok": 0, "err": 0, "rl": 0, "produced": 0, "kills": 0, "forfeit": ""},
        2: {"ok": 0, "err": 0, "rl": 0, "produced": 0, "kills": 0, "forfeit": ""},
    }
    team_names = {1: "sharded", 2: "crux"}
    explored = {1: set(), 2: set()}

    for team in (1, 2):
        worlds[team].team = team_names[team]
        worlds[team].team_id = team
        worlds[team].world_w = w
        worlds[team].world_h = h
        worlds[team].tiles_loaded = True
        worlds[team].tiles_settled = True

    def visible_set(team: int) -> set[tuple[int, int]]:
        vis: set[tuple[int, int]] = set()
        sources = []
        for b in buildings.values():
            if b["team"] == team and not b.get("constructing"):
                blk = b["block"]
                rad = 15 if blk.startswith("core") else (3 if blk in ("conveyor", "titanium-conveyor", "router", "power-node", "copper-wall", "copper-wall-large") else 9)
                sources.append((b["x"], b["y"], rad))
        for u in units.values():
            if u["team"] == team:
                sources.append((int(u["x"] // 8), int(u["y"] // 8), 12))
        for sx, sy, rad in sources:
            r2 = rad * rad
            for y in range(max(0, sy - rad), min(h, sy + rad + 1)):
                dy2 = (y - sy) * (y - sy)
                for x in range(max(0, sx - rad), min(w, sx + rad + 1)):
                    if (x - sx) * (x - sx) + dy2 <= r2:
                        vis.add((x, y))
        explored[team].update(vis)
        return vis

    def sync_world(team: int, tick: int):
        vis = visible_set(team)
        wd = worlds[team]
        wd.tick = tick
        tiles = wd.tiles
        for (x, y) in vis:
            idx = y * w + x
            wall = walls[idx]
            ore = ores[idx]
            bid = occ.get((x, y))
            blk = buildings[bid]["block"] if bid else (wall or "air")
            solid = bool(wall) or bool(bid)
            drop = ore[4:] if (ore and ore.startswith("ore-")) else ("sand" if floors[idx] == "sand-floor" else None)
            tiles[(x, y)] = {
                "x": x, "y": y, "visible": True,
                "floor": floors[idx], "overlay": ore or "air",
                "drop": drop, "block": blk,
                "solid": solid, "passable": not solid,
            }
        wd.buildings = [
            {
                "id": b["id"], "team": b["team"], "block": b["block"],
                "x": b["x"], "y": b["y"], "anchorX": b["anchorX"], "anchorY": b["anchorY"],
                "size": b["size"], "rot": b["rot"], "config": b.get("config"),
                "health": round(b["health"], 1), "maxHealth": round(b["maxHealth"], 1),
                "powered": bool(b.get("powered")),
                "constructing": bool(b.get("constructing")),
                "progress": round(min(1.0, b["build_done"] / max(0.01, b["build_cost"])), 2),
                "items": dict(b["items"]) if b["team"] == team else {},
            }
            for b in buildings.values()
            if b["team"] == team or (b["x"], b["y"]) in vis
        ]
        wd.units = [
            {
                "id": u["id"], "team": u["team"], "type": u["type"],
                "x": round(u["x"], 1), "y": round(u["y"], 1),
                "tileX": int(u["x"] // 8), "tileY": int(u["y"] // 8),
                "health": round(u["health"], 1), "maxHealth": round(u["maxHealth"], 1),
                "canBuild": u["canBuild"], "flying": u["flying"],
            }
            for u in units.values()
            if u["team"] == team or (int(u["x"] // 8), int(u["y"] // 8)) in vis
        ]

    # 录像与实时推送缓冲
    ts_slug = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    match_id = f"SIM-{ts_slug}-{ma.id}-vs-{mb.id}-s{seed}"
    rec_lines: list[str] = []
    trace_lines: list[str] = []
    rec_events_pending: list[dict] = []
    shots_pending: list[list] = []
    last_sent_builds: dict[tuple[int, int], tuple] = {}
    stream_interval = (1.0 / stream_hz) if stream_hz > 0 else 0.0
    last_stream_t = time.perf_counter()

    def _emit_line(line_str: str):
        rec_lines.append(line_str)
        if stream_hz > 0:
            sys.stdout.write(line_str + "\n")
            sys.stdout.flush()

    def emit_ev(tick: int, ev_type: str, team: int, detail: dict):
        rec_events_pending.append({"t": "ev", "tick": tick, "type": ev_type, "team": team, "detail": detail})

    def add_shot(x1: float, y1: float, x2: float, y2: float, team: int, kind: str):
        if len(shots_pending) < 56:
            shots_pending.append([round(x1, 1), round(y1, 1), round(x2, 1), round(y2, 1), team, kind])

    _emit_line(json.dumps({
        "t": "meta", "version": 1,
        "matchId": match_id,
        "map": f"{map_id} ({ma.id} vs {mb.id})",
        "w": w, "h": h,
        "teams": [
            {"id": 1, "name": f"Alpha · {ma.name}", "contender": ma.id},
            {"id": 2, "name": f"Beta · {mb.name}", "contender": mb.id},
        ],
        "mapData": {
            "w": w, "h": h,
            "floors": _encode_rle(floors),
            "ores": _encode_rle(ores),
            "walls": _encode_rle(walls),
        },
    }, ensure_ascii=False))

    def record_frame(tick: int, pace: bool = True):
        nonlocal last_stream_t
        for ev in rec_events_pending:
            _emit_line(json.dumps(ev, ensure_ascii=False))
        rec_events_pending.clear()

        cur_map: dict[tuple[int, int], dict] = {}
        for b in buildings.values():
            cur_map[(b["x"], b["y"])] = b

        builds_delta = []
        for pos, b in cur_map.items():
            prog = round(min(1.0, b["build_done"] / max(0.01, b["build_cost"])), 2) if b.get("constructing") else 1.0
            sig = (
                b["team"], b["block"], int(b["health"]), b["rot"],
                b.get("config"), bool(b.get("powered")), bool(b.get("constructing")), prog,
                tuple(sorted(b["items"].items())),
            )
            if last_sent_builds.get(pos) != sig:
                last_sent_builds[pos] = sig
                bd = {
                    "x": b["x"], "y": b["y"], "team": b["team"],
                    "block": b["block"], "size": b["size"],
                    "health": round(b["health"], 1), "maxHealth": round(b["maxHealth"], 1),
                    "rot": b["rot"], "config": b.get("config"),
                    "powered": bool(b.get("powered")),
                    "items": dict(b["items"]),
                }
                if b.get("constructing"):
                    bd["constructing"] = True
                    bd["progress"] = prog
                builds_delta.append(bd)
        removed = []
        for pos in list(last_sent_builds.keys()):
            if pos not in cur_map:
                removed.append([pos[0], pos[1]])
                last_sent_builds.pop(pos, None)

        units_out = [
            {
                "id": u["id"], "team": u["team"], "type": u["type"],
                "x": round(u["x"], 1), "y": round(u["y"], 1),
                "hp": round(u["health"], 1), "maxHp": round(u["maxHealth"], 1),
            }
            for u in units.values()
        ]
        snap_obj = {
            "t": "snap", "tick": tick, "units": units_out,
            "builds": builds_delta, "removed": removed,
            "shots": list(shots_pending),
            "powerLinks": list(active_power_links),
            "notes": {
                "1": str(mems[1].get("note") or ""),
                "2": str(mems[2].get("note") or ""),
            },
            "kills": {"1": cmd_stats[1]["kills"], "2": cmd_stats[2]["kills"]},
        }
        shots_pending.clear()
        _emit_line(json.dumps(snap_obj, ensure_ascii=False))

        if pace and stream_interval > 0:
            now = time.perf_counter()
            wait = stream_interval - (now - last_stream_t)
            if wait > 0:
                time.sleep(wait)
            last_stream_t = time.perf_counter()

    def apply_action(team: int, act: dict, tick: int) -> dict:
        ep, params = actions.encode(act)
        ack = {"tick": tick, "ok": False, "status": 400, "code": 1001, "endpoint": ep, "params": params}
        if ep == "place":
            ax, ay, blk = int(params["x"]), int(params["y"]), str(params["block"])
            rot = int(params.get("rot", 0))
            cfg = params.get("config")
            if blk not in BLOCK_META or blk.startswith("core"):
                ack.update({"status": 400, "code": 1003, "error": f"unknown block {blk}"})
                return ack
            meta = BLOCK_META[blk]
            sz = meta["size"]
            upgrade_set = UPGRADE_FROM.get(blk, set())
            replaced_bids: set[int] = set()
            for dy in range(sz):
                for dx in range(sz):
                    tx, ty = ax + dx, ay + dy
                    if not (0 <= tx < w and 0 <= ty < h):
                        ack.update({"status": 400, "code": 1002, "error": "out of bounds"})
                        return ack
                    if walls[ty * w + tx] is not None:
                        ack.update({"status": 409, "code": 1409, "error": "tile occupied"})
                        return ack
                    ex_bid = occ.get((tx, ty))
                    if ex_bid is not None:
                        eb = buildings.get(ex_bid)
                        if (
                            eb and eb["team"] == team
                            and eb["block"] in upgrade_set
                            and eb["anchorX"] >= ax and eb["anchorY"] >= ay
                            and eb["anchorX"] + eb["size"] <= ax + sz
                            and eb["anchorY"] + eb["size"] <= ay + sz
                        ):
                            replaced_bids.add(ex_bid)
                        else:
                            ack.update({"status": 409, "code": 1409, "error": "tile occupied"})
                            return ack
            core = cores_by_team.get(team)
            if not core or core["id"] not in buildings:
                ack.update({"status": 409, "code": 1409, "error": "no core"})
                return ack
            cost = meta.get("cost") or {}
            for item, need in cost.items():
                if core["items"].get(item, 0) < need:
                    ack.update({"status": 409, "code": 1409, "error": f"insufficient {item}"})
                    return ack
            # 若为原版原地升级：先移除旧低阶方块并返还 50% 建材
            if replaced_bids:
                cap = BLOCK_META.get(core["block"], {}).get("itemCap", 4000)
                for rbid in replaced_bids:
                    rb = remove_building(rbid)
                    if rb:
                        rcost = (BLOCK_META.get(rb["block"]) or {}).get("cost") or {}
                        for it, amt in rcost.items():
                            refund = amt // 2
                            if refund > 0:
                                core["items"][it] = min(cap, core["items"].get(it, 0) + refund)
            # 原版：扣除建材并入队施工，由 alpha 飞入 27.5 格建造半径内按原版建造速度焊接完工
            for item, need in cost.items():
                core["items"][item] = core["items"].get(item, 0) - need
                if core["items"][item] <= 0:
                    core["items"].pop(item, None)
            nb = add_building(team, blk, ax, ay, rot=rot, config=cfg, constructing=True)
            build_queues[team].append(nb["id"])
            ack.update({"ok": True, "status": 200, "code": 0})
            return ack

        if ep == "break":
            bx, by = int(params.get("x", -1)), int(params.get("y", -1))
            bid = occ.get((bx, by))
            b = buildings.get(bid) if bid else None
            if b and b["team"] == team and not b["block"].startswith("core"):
                rb = remove_building(bid)
                if rb:
                    # 原版拆除返还 50% 建材至核心（未完工按剩余比例+50%已完工）
                    core = cores_by_team.get(team)
                    if core and core["id"] in buildings:
                        cost = (BLOCK_META.get(rb["block"]) or {}).get("cost") or {}
                        cap = BLOCK_META.get(core["block"], {}).get("itemCap", 4000)
                        for it, amt in cost.items():
                            refund = amt // 2
                            if refund > 0:
                                core["items"][it] = min(cap, core["items"].get(it, 0) + refund)
                    emit_ev(tick, "blockBreak", team, {"block": rb["block"], "x": rb["x"], "y": rb["y"]})
                ack.update({"ok": True, "status": 200, "code": 0})
            else:
                ack.update({"status": 404, "code": 1404, "error": "no removable own building"})
            return ack

        if ep == "config":
            cx, cy = int(params.get("x", -1)), int(params.get("y", -1))
            val = str(params.get("value", ""))
            bid = occ.get((cx, cy))
            b = buildings.get(bid) if bid else None
            if b and b["team"] == team:
                b["config"] = val
                ack.update({"ok": True, "status": 200, "code": 0})
            else:
                ack.update({"status": 404, "code": 1404, "error": "no own building at tile"})
            return ack

        if ep == "command":
            action_kind = str(params.get("action") or "move")
            tx = float(params.get("x", w / 2))
            ty = float(params.get("y", h / 2))
            raw_ids = params.get("units", "")
            u_ids = [int(x) for x in str(raw_ids).split(",") if x.strip().isdigit()]
            moved = 0
            for uid in u_ids:
                u = units.get(uid)
                if u and u["team"] == team:
                    u["order"] = {"kind": action_kind, "x": tx, "y": ty}
                    moved += 1
            if moved > 0:
                ack.update({"ok": True, "status": 200, "code": 0})
            else:
                ack.update({"status": 404, "code": 1404, "error": "no matching units"})
            return ack

        if ep == "resign":
            for bid in [b["id"] for b in list(buildings.values()) if b["team"] == team and b["block"].startswith("core")]:
                rb = remove_building(bid)
                if rb:
                    emit_ev(tick, "coreDestroy", team, {"block": rb["block"], "x": rb["x"], "y": rb["y"]})
            emit_ev(tick, "resign", team, {"reason": "resigned"})
            ack.update({"ok": True, "status": 200, "code": 0})
            return ack

        ack.update({"ok": True, "status": 200, "code": 0})
        return ack

    def damage_building(b: dict, dmg: float, tick: int, attacker_team: int):
        if b["id"] not in buildings:
            return
        b["health"] -= dmg
        if b["health"] <= 0:
            rb = remove_building(b["id"])
            if rb:
                et = "coreDestroy" if rb["block"].startswith("core") else "blockDestroy"
                emit_ev(tick, et, rb["team"], {"block": rb["block"], "x": rb["x"], "y": rb["y"]})

    def trigger_crawler_explosion(u: dict, tick: int):
        """原版 crawler 自爆（含 shootOnDeath=true，90 范围伤，半径 5.5 格）。"""
        ux, uy = u["x"] / 8.0, u["y"] / 8.0
        team = u["team"]
        st = UNIT_STATS["crawler"]
        rad = st["blast_rad"]
        dmg = st["blast_dmg"]
        add_shot(ux, uy, ux, uy, team, "blast")
        for ob in list(buildings.values()):
            if ob["team"] != team:
                cx = ob["anchorX"] + ob["size"] / 2.0
                cy = ob["anchorY"] + ob["size"] / 2.0
                if math.hypot(cx - ux, cy - uy) <= rad + ob["size"] * 0.5:
                    damage_building(ob, dmg, tick, team)
        for ou in list(units.values()):
            if ou["team"] != team and ou["id"] != u["id"]:
                if math.hypot(ou["x"] / 8.0 - ux, ou["y"] / 8.0 - uy) <= rad:
                    damage_unit(ou, dmg, tick, team)

    def damage_unit(u: dict, dmg: float, tick: int, attacker_team: int):
        if u["id"] not in units:
            return
        eff_dmg = _apply_armor(dmg, u.get("armor", 0.0))
        u["health"] -= eff_dmg
        if u["health"] <= 0:
            dead = units.pop(u["id"], None)
            if dead:
                if attacker_team in cmd_stats:
                    cmd_stats[attacker_team]["kills"] += 1
                emit_ev(tick, "unitDestroy", dead["team"], {"type": dead["type"], "id": dead["id"]})
                if dead["type"] == "alpha":
                    alpha_respawn_tick[dead["team"]] = tick + 90  # 原版 1.5s 在核心重生
                elif dead["type"] == "crawler":
                    trigger_crawler_explosion(dead, tick)

    def _tile_passable_for_flow(tx: int, ty: int, team: int) -> bool:
        """原版 Pathfinder 地面通行判定：岩壁与己方固体建筑不可穿越；敌方建筑可接近并击毁。"""
        if not (1 <= tx < w - 1 and 1 <= ty < h - 1):
            return False
        if walls[ty * w + tx] is not None:
            return False
        bid = occ.get((tx, ty))
        if bid and bid in buildings:
            b = buildings[bid]
            if b["team"] == team and b["block"] not in ("conveyor", "titanium-conveyor", "junction", "router"):
                return False
        return True

    flow_cache: dict[tuple[int, int, int], tuple[int, list[int]]] = {}

    def _get_ground_flow(team: int, gx: int, gy: int, tick: int) -> list[int]:
        """按目标格缓存 1 秒的地面流场（原版 Pathfinder.java 思路：BFS 反向梯度，零卡墙）。"""
        gx = max(1, min(w - 2, gx))
        gy = max(1, min(h - 2, gy))
        key = (team, gx, gy)
        cached = flow_cache.get(key)
        if cached and tick - cached[0] < 60:
            return cached[1]
        if len(flow_cache) > 24:
            flow_cache.clear()
        total = w * h
        nxt = [-1] * total
        q = deque()
        # 若目标格本身不可站立（如友军/敌方建筑中心），把其四周可站立格也作为零距离起点
        start_idx = gy * w + gx
        nxt[start_idx] = start_idx
        q.append((gx, gy))
        dirs8 = ((1, 0), (-1, 0), (0, 1), (0, -1))
        while q:
            cx, cy = q.popleft()
            cidx = cy * w + cx
            for dx, dy in dirs8:
                nx, ny = cx + dx, cy + dy
                if not (1 <= nx < w - 1 and 1 <= ny < h - 1):
                    continue
                nidx = ny * w + nx
                if nxt[nidx] != -1:
                    continue
                if not _tile_passable_for_flow(nx, ny, team):
                    continue
                nxt[nidx] = cidx
                q.append((nx, ny))
        flow_cache[key] = (tick, nxt)
        return nxt

    def _tile_blocked_for_ground(tx: int, ty: int, team: int) -> tuple[bool, dict | None]:
        """检查陆地单位当前步是否撞到岩壁或敌方固体建筑。"""
        if not (1 <= tx < w - 1 and 1 <= ty < h - 1):
            return True, None
        if walls[ty * w + tx] is not None:
            return True, None
        bid = occ.get((tx, ty))
        if bid and bid in buildings:
            b = buildings[bid]
            if b["block"] in ("conveyor", "titanium-conveyor", "junction", "router"):
                return False, None
            return True, (b if b["team"] != team else None)
        return False, None

    # ── 主仿真循环：步长 15 tick (0.25s)；严格原版无时间上限（仅保护性熔断 3600s）
    max_ticks = int(seconds * 60) if seconds > 0 else 60 * 3600
    step_ticks = 15
    frame_every = 15 if stream_hz > 0 else 30
    early_end = False
    end_tick = 0

    record_frame(0, pace=False)
    t_wall0 = time.perf_counter()

    for tick in range(step_ticks, max_ticks + 1, step_ticks):
        end_tick = tick

        # 0) Alpha 核心单位重生 + 真实建造队列焊接 + 空闲采掘铜/铅入核
        for team in (1, 2):
            core = cores_by_team.get(team)
            if not core or core["id"] not in buildings:
                continue
            builders = [u for u in units.values() if u["team"] == team and u["type"] == "alpha"]
            if not builders and tick >= alpha_respawn_tick.get(team, 0):
                u = add_unit(team, "alpha", core["x"] + (1.5 if team == 1 else -1.5), core["y"])
                builders = [u]
                emit_ev(tick, "unitCreate", team, {"type": "alpha", "id": u["id"]})

            # 清理失效的建造队列项
            q = build_queues[team]
            q[:] = [bid for bid in q if bid in buildings and buildings[bid].get("constructing")]

            if builders:
                bu = builders[0]
                st_a = UNIT_STATS["alpha"]
                if q:
                    # 原版：alpha 飞向建造计划（27.5 格建造半径内即可直接焊接）
                    budget = step_ticks * st_a["buildSpeed"]  # 7.5 cost-units / 15-tick step
                    while q and budget > 0.01:
                        tb = buildings.get(q[0])
                        if not tb or not tb.get("constructing"):
                            q.pop(0)
                            continue
                        bx = tb["anchorX"] + tb["size"] / 2.0
                        by = tb["anchorY"] + tb["size"] / 2.0
                        ux, uy = bu["x"] / 8.0, bu["y"] / 8.0
                        dist = math.hypot(bx - ux, by - uy)
                        if dist > st_a["buildRange"]:
                            spd = st_a["speed"] * step_ticks
                            ux += (bx - ux) / dist * min(spd, dist - st_a["buildRange"] + 1.0)
                            uy += (by - uy) / dist * min(spd, dist - st_a["buildRange"] + 1.0)
                            bu["x"], bu["y"] = ux * 8.0, uy * 8.0
                            bu["tileX"], bu["tileY"] = int(ux), int(uy)
                            break
                        # 处于建造范围内：焊接推进进度并渲染建造光束
                        need = max(0.0, tb["build_cost"] - tb["build_done"])
                        work = min(budget, need)
                        tb["build_done"] += work
                        budget -= work
                        frac = min(1.0, tb["build_done"] / max(0.01, tb["build_cost"]))
                        tb["health"] = min(tb["maxHealth"], max(tb["health"], tb["maxHealth"] * (0.1 + 0.9 * frac)))
                        add_shot(ux, uy, bx, by, team, "build")
                        if tb["build_done"] + 1e-6 >= tb["build_cost"]:
                            tb["constructing"] = False
                            tb["health"] = tb["maxHealth"]
                            q.pop(0)
                            if tb["block"] not in ("conveyor", "titanium-conveyor", "power-node"):
                                emit_ev(tick, "blockPlace", team, {"block": tb["block"], "x": tb["x"], "y": tb["y"]})
                elif not bu.get("order"):
                    # 原版：无建造任务且无手动指令时，alpha 自动采掘附近铜/铅（mineTier=1）送回核心
                    cap = BLOCK_META.get(core["block"], {}).get("itemCap", 4000)
                    cu_n = core["items"].get("copper", 0)
                    pb_n = core["items"].get("lead", 0)
                    want_ore = "ore-copper" if cu_n <= pb_n else "ore-lead"
                    want_item = want_ore[4:]
                    if core["items"].get(want_item, 0) < cap:
                        best_ore = None
                        best_d = 18.0
                        cx, cy = core["x"], core["y"]
                        for oy in range(max(1, cy - 14), min(h - 1, cy + 15)):
                            for ox in range(max(1, cx - 14), min(w - 1, cx + 15)):
                                if ores[oy * w + ox] == want_ore and walls[oy * w + ox] is None:
                                    d = math.hypot(ox - cx, oy - cy)
                                    if d < best_d:
                                        best_d = d
                                        best_ore = (ox + 0.5, oy + 0.5)
                        if best_ore:
                            ux, uy = bu["x"] / 8.0, bu["y"] / 8.0
                            dm = math.hypot(best_ore[0] - ux, best_ore[1] - uy)
                            if dm > 6.5:
                                spd = st_a["speed"] * step_ticks * 0.7
                                ux += (best_ore[0] - ux) / dm * min(spd, dm - 5.0)
                                uy += (best_ore[1] - uy) / dm * min(spd, dm - 5.0)
                                bu["x"], bu["y"] = ux * 8.0, uy * 8.0
                                bu["tileX"], bu["tileY"] = int(ux), int(uy)
                            else:
                                # 原版 alpha mineSpeed=6.5，铜/铅硬度 1 → ~1.5 件/秒（每 15 tick 0.375 件）
                                bu["mine_prog"] += 0.375
                                if bu["mine_prog"] >= 1.0:
                                    got = int(bu["mine_prog"])
                                    bu["mine_prog"] -= got
                                    core["items"][want_item] = min(cap, core["items"].get(want_item, 0) + got)
                                    cmd_stats[team]["produced"] += got
                                    add_shot(ux, uy, best_ore[0], best_ore[1], team, "build")

        # 1) 原版传送带 / 路由器 / 交叉器 / 卸货器物流（拆分为 3×5 tick 子步，精确还原 4.8/s 铜带与 11/s 钛带/卸货器吞吐）
        sub_n = 3
        sub_dt = step_ticks / sub_n
        for sub_i in range(sub_n):
            sub_tick = tick - step_ticks + int((sub_i + 1) * sub_dt)
            for b in list(buildings.values()):
                if b.get("constructing"):
                    continue
                blk = b["block"]
                if blk in CONVEYOR_BLOCKS and b["belt_q"]:
                    q = b["belt_q"]
                    b_step = CONVEYOR_SPEED[blk] * sub_dt
                    # 按序推进本子步未更新的物品位置（防同子步连跳多格）
                    for idx_i, entry in enumerate(q):
                        if entry[2] == sub_tick:
                            continue
                        limit = 1.0 if idx_i == 0 else max(0.0, q[idx_i - 1][1] - 0.375)
                        entry[1] = min(limit, entry[1] + b_step)
                        entry[2] = sub_tick
                    # 队首到达出口 (>= 1.0) 尝试传给前方建筑
                    if q and q[0][1] >= 1.0 - 1e-6:
                        it = q[0][0]
                        dx, dy = DIRS[b["rot"] & 3]
                        nx, ny = b["x"] + dx, b["y"] + dy
                        dst_bid = occ.get((nx, ny))
                        if dst_bid and dst_bid != b["id"]:
                            dst = buildings.get(dst_bid)
                            if dst and _can_accept_item(dst, it, (b["x"], b["y"]), b):
                                q.pop(0)
                                _sync_belt_items(b)
                                _deliver_item(dst, it, sub_tick, (b["x"], b["y"]))

                elif blk in ("router", "distributor") and b["belt_q"]:
                    it, arrived, from_cell = b["belt_q"][0]
                    if arrived < sub_tick:
                        if _try_dump_from_building(b, it, sub_tick, forbid_cell=from_cell):
                            b["belt_q"].pop(0)
                            _sync_belt_items(b)

                elif blk == "junction" and b["belt_q"]:
                    it, arrived, from_cell = b["belt_q"][0]
                    # 原版 junction 过桥耗时 26 ticks
                    if sub_tick - arrived >= 26 and from_cell is not None:
                        dx = b["x"] - from_cell[0]
                        dy = b["y"] - from_cell[1]
                        nx, ny = b["x"] + dx, b["y"] + dy
                        dst_bid = occ.get((nx, ny))
                        if dst_bid and dst_bid != b["id"]:
                            dst = buildings.get(dst_bid)
                            if dst and _can_accept_item(dst, it, (b["x"], b["y"]), b):
                                b["belt_q"].pop(0)
                                _sync_belt_items(b)
                                _deliver_item(dst, it, sub_tick, (b["x"], b["y"]))

                elif blk == "unloader" and b.get("config"):
                    want = str(b["config"])
                    src_b = None
                    crafter_out = {
                        "silicon-smelter": "silicon",
                        "surge-smelter": "surge-alloy",
                        "graphite-press": "graphite",
                    }
                    for _, ncell in _building_border_neighbors(b):
                        nb_id = occ.get(ncell)
                        nb = buildings.get(nb_id) if nb_id else None
                        if not (nb and not nb.get("constructing") and nb["team"] == b["team"] and nb["items"].get(want, 0) > 0):
                            continue
                        nblk = nb["block"]
                        if nblk.startswith("core"):
                            src_b = (nb, ncell)
                            break
                        if nblk in crafter_out and crafter_out[nblk] == want:
                            src_b = (nb, ncell)
                        elif nblk in ("mechanical-drill", "pneumatic-drill", "laser-drill"):
                            src_b = (nb, ncell)
                    if src_b:
                        cb, c_cell = src_b
                        if _try_dump_from_building(b, want, sub_tick, forbid_cell=c_cell):
                            cb["items"][want] -= 1
                            if cb["items"][want] <= 0:
                                cb["items"].pop(want, None)

        # 2) 原版电力网络更新 + 钻机 / 石墨机 / 硅冶炼厂 / 合金熔炉 / 修理器 / 兵工厂（每 15 tick 精确推进）
        update_power_grids(step_ticks)

        for b in list(buildings.values()):
            if b.get("constructing"):
                continue
            team = b["team"]
            blk = b["block"]

            if blk in ("mechanical-drill", "pneumatic-drill", "laser-drill"):
                if blk == "laser-drill" and not b["powered"]:
                    continue
                meta = BLOCK_META[blk]
                tier = meta["tier"]
                dtime = meta["drillTime"]
                ore_counts: dict[str, int] = {}
                for dy in range(b["size"]):
                    for dx in range(b["size"]):
                        idx = (b["anchorY"] + dy) * w + (b["anchorX"] + dx)
                        o = ores[idx]
                        drop = o[4:] if (o and o.startswith("ore-")) else ("sand" if floors[idx] == "sand-floor" else None)
                        if drop and ORE_HARDNESS.get(drop, 99) <= tier:
                            ore_counts[drop] = ore_counts.get(drop, 0) + 1
                if ore_counts:
                    ore_found, cnt = max(ore_counts.items(), key=lambda kv: (kv[1], kv[0]))
                    cur_local = b["items"].get(ore_found, 0)
                    if cur_local < 10:
                        # 原版精确钻机公式：getDrillTime(item) = drillTime + 50 * hardness
                        eff_time = dtime + 50.0 * ORE_HARDNESS.get(ore_found, 1)
                        p_mult = b["power_eff"] if blk == "laser-drill" else 1.0
                        b["drill_prog"] += (step_ticks * cnt * p_mult) / eff_time
                        mined = int(b["drill_prog"])
                        if mined > 0:
                            take = min(mined, 10 - cur_local)
                            b["items"][ore_found] = cur_local + take
                            b["drill_prog"] -= mined
                    # 向紧邻传送带/路由器/核心卸货
                    for _ in range(3):
                        if b["items"].get(ore_found, 0) <= 0:
                            break
                        if _try_dump_from_building(b, ore_found, tick):
                            b["items"][ore_found] -= 1
                            if b["items"][ore_found] <= 0:
                                b["items"].pop(ore_found, None)
                        else:
                            break

            elif blk == "graphite-press":
                # 原版无需通电：2 煤 → 1 石墨 / 90 ticks (1.5s)
                for _ in range(2):
                    if b["items"].get("graphite", 0) <= 0:
                        break
                    if _try_dump_from_building(b, "graphite", tick):
                        b["items"]["graphite"] -= 1
                        if b["items"]["graphite"] <= 0:
                            b["items"].pop("graphite", None)
                    else:
                        break
                if b["items"].get("graphite", 0) < 10 and b["items"].get("coal", 0) >= 2:
                    b["craft_cd"] += step_ticks
                    if b["craft_cd"] >= 90.0:
                        b["craft_cd"] -= 90.0
                        b["items"]["coal"] -= 2
                        if b["items"]["coal"] <= 0:
                            b["items"].pop("coal", None)
                        b["items"]["graphite"] = b["items"].get("graphite", 0) + 1

            elif blk == "silicon-smelter":
                for _ in range(2):
                    if b["items"].get("silicon", 0) <= 0:
                        break
                    if _try_dump_from_building(b, "silicon", tick):
                        b["items"]["silicon"] -= 1
                        if b["items"]["silicon"] <= 0:
                            b["items"].pop("silicon", None)
                    else:
                        break
                # 原版：通电 30/s，craftTime = 40 ticks (0.667s)，1 煤 + 2 沙 → 1 硅
                if b["powered"] and b["items"].get("silicon", 0) < 10:
                    if b["items"].get("coal", 0) >= 1 and b["items"].get("sand", 0) >= 2:
                        b["smelt_cd"] += step_ticks * b["power_eff"]
                        if b["smelt_cd"] >= 40.0:
                            b["smelt_cd"] -= 40.0
                            b["items"]["coal"] -= 1
                            b["items"]["sand"] -= 2
                            if b["items"]["coal"] <= 0:
                                b["items"].pop("coal", None)
                            if b["items"]["sand"] <= 0:
                                b["items"].pop("sand", None)
                            b["items"]["silicon"] = b["items"].get("silicon", 0) + 1

            elif blk == "surge-smelter":
                # 原版：通电 240/s，craftTime = 75 ticks (1.25s)，3 铜 + 4 铅 + 2 钛 + 3 硅 → 1 巨浪合金
                for _ in range(2):
                    if b["items"].get("surge-alloy", 0) <= 0:
                        break
                    if _try_dump_from_building(b, "surge-alloy", tick):
                        b["items"]["surge-alloy"] -= 1
                        if b["items"]["surge-alloy"] <= 0:
                            b["items"].pop("surge-alloy", None)
                    else:
                        break
                if b["powered"] and b["items"].get("surge-alloy", 0) < 10:
                    if (
                        b["items"].get("copper", 0) >= 3
                        and b["items"].get("lead", 0) >= 4
                        and b["items"].get("titanium", 0) >= 2
                        and b["items"].get("silicon", 0) >= 3
                    ):
                        b["smelt_cd"] += step_ticks * b["power_eff"]
                        if b["smelt_cd"] >= 75.0:
                            b["smelt_cd"] -= 75.0
                            for rk, rv in (("copper", 3), ("lead", 4), ("titanium", 2), ("silicon", 3)):
                                b["items"][rk] -= rv
                                if b["items"][rk] <= 0:
                                    b["items"].pop(rk, None)
                            b["items"]["surge-alloy"] = b["items"].get("surge-alloy", 0) + 1

            elif blk == "mender" and b["powered"]:
                # 原版 mender：耗电 18/s，范围 5.0 格，装填 200 ticks (3.33s)，群体修复 4% 最大血量（硅增幅 8%）
                b["mend_cd"] += step_ticks * b["power_eff"]
                if b["mend_cd"] >= 200.0:
                    b["mend_cd"] -= 200.0
                    boosted = b["items"].get("silicon", 0) >= 1
                    heal_pct = 0.08 if boosted else 0.04
                    rad = 7.5 if boosted else 5.0
                    healed_any = False
                    for ob in buildings.values():
                        if ob["team"] == team and not ob.get("constructing") and ob["health"] < ob["maxHealth"]:
                            ocx = ob["anchorX"] + ob["size"] / 2.0
                            ocy = ob["anchorY"] + ob["size"] / 2.0
                            if math.hypot(ocx - (b["x"] + 0.5), ocy - (b["y"] + 0.5)) <= rad:
                                ob["health"] = min(ob["maxHealth"], ob["health"] + ob["maxHealth"] * heal_pct)
                                add_shot(b["x"] + 0.5, b["y"] + 0.5, ocx, ocy, team, "heal")
                                healed_any = True
                    if healed_any and boosted:
                        b["items"]["silicon"] -= 1
                        if b["items"]["silicon"] <= 0:
                            b["items"].pop("silicon", None)

            elif blk == "ground-factory" and b["powered"]:
                utype = b.get("config") if b.get("config") in ("dagger", "crawler", "nova") else "dagger"
                ust = UNIT_STATS[utype]
                # 原版单位上限：每座存活 core-shard 提供每兵种 8 个上限！
                own_cores_n = sum(1 for ob in buildings.values() if ob["team"] == team and not ob.get("constructing") and ob["block"].startswith("core"))
                unit_cap = 8 * max(1, own_cores_n)

                if b["building_unit"] is None:
                    need = ust.get("cost") or {}
                    cur_of_type = sum(1 for u in units.values() if u["team"] == team and u["type"] == utype)
                    if cur_of_type < unit_cap and all(b["items"].get(k, 0) >= v for k, v in need.items()):
                        for k, v in need.items():
                            b["items"][k] -= v
                            if b["items"][k] <= 0:
                                b["items"].pop(k, None)
                        b["building_unit"] = utype
                        b["build_prog"] = 0.0
                else:
                    cur_u = b["building_unit"]
                    cur_of_type = sum(1 for u in units.values() if u["team"] == team and u["type"] == cur_u)
                    b["build_prog"] += step_ticks * b["power_eff"]
                    req_ticks = float(UNIT_STATS[cur_u].get("build_ticks", 900))
                    if b["build_prog"] >= req_ticks and cur_of_type < unit_cap:
                        dx, dy = DIRS[b["rot"] & 3]
                        sx = max(2.0, min(w - 3.0, b["x"] + dx * 2.2 + random.uniform(-0.3, 0.3)))
                        sy = max(2.0, min(h - 3.0, b["y"] + dy * 2.2 + random.uniform(-0.3, 0.3)))
                        u = add_unit(team, cur_u, sx, sy)
                        emit_ev(tick, "unitCreate", team, {"type": cur_u, "id": u["id"]})
                        b["building_unit"] = None
                        b["build_prog"] = 0.0

        # 3) 原版炮塔开火（duo / arc / hail / salvo）
        for b in list(buildings.values()):
            if b.get("constructing"):
                continue
            blk = b["block"]
            if blk not in ("duo", "arc", "salvo", "hail"):
                continue
            bx = b["anchorX"] + b["size"] / 2.0
            by = b["anchorY"] + b["size"] / 2.0
            team = b["team"]

            if blk == "duo":
                # 弹药装填：优先 graphite > silicon > copper
                if b["ammo_shots"] <= 0:
                    for am in ("graphite", "silicon", "copper"):
                        if b["items"].get(am, 0) > 0:
                            b["items"][am] -= 1
                            if b["items"][am] <= 0:
                                b["items"].pop(am, None)
                            b["ammo_type"] = am
                            b["ammo_shots"] = DUO_AMMO[am]["mult"]
                            break
                if b["ammo_shots"] <= 0:
                    continue
                b["fire_cd"] = max(0.0, b["fire_cd"] - step_ticks)
                if b["fire_cd"] > 0:
                    continue
                target_u = None
                best_d = 13.75  # 原版 110px
                for u in units.values():
                    if u["team"] == team:
                        continue
                    d = math.hypot(u["x"] / 8.0 - bx, u["y"] / 8.0 - by)
                    if d < best_d:
                        best_d = d
                        target_u = u
                if target_u:
                    am_info = DUO_AMMO.get(b["ammo_type"] or "copper", DUO_AMMO["copper"])
                    b["fire_cd"] = 20.0 / am_info["reload_mult"]
                    b["ammo_shots"] -= 1
                    add_shot(bx, by, target_u["x"] / 8.0, target_u["y"] / 8.0, team, "bullet")
                    damage_unit(target_u, am_info["dmg"], tick, team)

            elif blk == "arc":
                # 原版 arc：仅打地面单位 (collidesAir=false)，射程 11.25 格 (90px)，reload=35，充能开火耗电 198/s
                target_u = None
                best_d = 11.25
                for u in units.values():
                    if u["team"] == team or u.get("flying"):
                        continue
                    d = math.hypot(u["x"] / 8.0 - bx, u["y"] / 8.0 - by)
                    if d < best_d:
                        best_d = d
                        target_u = u
                b["arc_active"] = bool(target_u)
                if not b["powered"] or b["power_eff"] < 0.05:
                    continue
                b["fire_cd"] = max(0.0, b["fire_cd"] - step_ticks * b["power_eff"])
                if b["fire_cd"] > 0 or not target_u:
                    continue
                b["fire_cd"] = 35.0
                add_shot(bx, by, target_u["x"] / 8.0, target_u["y"] / 8.0, team, "arc")
                # 原版闪电链：主目标 20 伤 + 连锁溅射附近最多 2 个地面敌军各 12 伤
                tx_u, ty_u = target_u["x"] / 8.0, target_u["y"] / 8.0
                damage_unit(target_u, 20.0, tick, team)
                chains = 0
                for ou in list(units.values()):
                    if ou["team"] != team and not ou.get("flying") and ou["id"] != target_u["id"]:
                        if math.hypot(ou["x"] / 8.0 - tx_u, ou["y"] / 8.0 - ty_u) <= 2.5:
                            damage_unit(ou, 12.0, tick, team)
                            chains += 1
                            if chains >= 2:
                                break

            elif blk == "salvo":
                if b["ammo_shots"] <= 0:
                    for am in ("titanium", "graphite", "silicon", "copper"):
                        if b["items"].get(am, 0) > 0:
                            b["items"][am] -= 1
                            if b["items"][am] <= 0:
                                b["items"].pop(am, None)
                            b["ammo_type"] = am
                            b["ammo_shots"] = SALVO_AMMO[am]["mult"]
                            break
                if b["ammo_shots"] <= 0:
                    continue
                b["fire_cd"] = max(0.0, b["fire_cd"] - step_ticks)
                if b["fire_cd"] > 0:
                    continue
                target_u = None
                best_d = 23.75  # 原版 190px
                for u in units.values():
                    if u["team"] == team:
                        continue
                    d = math.hypot(u["x"] / 8.0 - bx, u["y"] / 8.0 - by)
                    if d < best_d:
                        best_d = d
                        target_u = u
                if target_u:
                    am_info = SALVO_AMMO.get(b["ammo_type"] or "copper", SALVO_AMMO["copper"])
                    b["fire_cd"] = 31.0 / am_info["reload_mult"]
                    b["ammo_shots"] -= 1
                    add_shot(bx, by, target_u["x"] / 8.0, target_u["y"] / 8.0, team, "bullet")
                    damage_unit(target_u, am_info["dmg"], tick, team)

            elif blk == "hail":
                # 原版 hail：需石墨/硅弹药（绝不烧原煤！），仅打地面目标，射程 29.375 格 (235px)，reload=60
                if b["ammo_shots"] <= 0:
                    for am in ("graphite", "silicon"):
                        if b["items"].get(am, 0) > 0:
                            b["items"][am] -= 1
                            if b["items"][am] <= 0:
                                b["items"].pop(am, None)
                            b["ammo_type"] = am
                            b["ammo_shots"] = HAIL_AMMO[am]["mult"]
                            break
                if b["ammo_shots"] <= 0:
                    continue
                b["fire_cd"] = max(0.0, b["fire_cd"] - step_ticks)
                if b["fire_cd"] > 0:
                    continue
                tx, ty = None, None
                best_d = 29.375
                for u in units.values():
                    if u["team"] == team or u.get("flying"):
                        continue
                    d = math.hypot(u["x"] / 8.0 - bx, u["y"] / 8.0 - by)
                    if 4.0 <= d < best_d:
                        best_d = d
                        tx, ty = u["x"] / 8.0, u["y"] / 8.0
                if tx is None:
                    for ob in buildings.values():
                        if ob["team"] == team:
                            continue
                        ocx = ob["anchorX"] + ob["size"] / 2.0
                        ocy = ob["anchorY"] + ob["size"] / 2.0
                        d = math.hypot(ocx - bx, ocy - by)
                        if 4.0 <= d < best_d:
                            best_d = d
                            tx, ty = ocx, ocy
                if tx is not None:
                    am_info = HAIL_AMMO.get(b["ammo_type"] or "graphite", HAIL_AMMO["graphite"])
                    b["fire_cd"] = 60.0
                    b["ammo_shots"] -= 1
                    add_shot(bx, by, tx, ty, team, "artillery")
                    rad = am_info["rad"]
                    dmg = am_info["dmg"]
                    for ou in list(units.values()):
                        if ou["team"] != team and not ou.get("flying") and math.hypot(ou["x"] / 8.0 - tx, ou["y"] / 8.0 - ty) <= rad:
                            damage_unit(ou, dmg, tick, team)
                    for ob in list(buildings.values()):
                        if ob["team"] != team:
                            ocx = ob["anchorX"] + ob["size"] / 2.0
                            ocy = ob["anchorY"] + ob["size"] / 2.0
                            if math.hypot(ocx - tx, ocy - ty) <= rad + ob["size"] * 0.4:
                                damage_building(ob, dmg, tick, team)

        # 4) 原版单位移动（含陆地撞墙/撞建筑判定）、自爆破防、远程射击与 Nova 修理脉冲
        for uid in list(units.keys()):
            u = units.get(uid)
            if not u:
                continue
            utype = u["type"]
            st = UNIT_STATS.get(utype, UNIT_STATS["dagger"])
            team = u["team"]
            ux, uy = u["x"] / 8.0, u["y"] / 8.0

            # 原版 Nova RepairFieldAbility：每 120 ticks (2s) 群体回复半径 12.5 格内最多 6 名友军
            if utype == "nova":
                u["repair_cd"] = max(0, u.get("repair_cd", 0) - step_ticks)
                if u["repair_cd"] <= 0:
                    hurt_allies = [
                        au for au in units.values()
                        if au["team"] == team and au["health"] < au["maxHealth"]
                        and math.hypot(au["x"] / 8.0 - ux, au["y"] / 8.0 - uy) <= st["repair_rad"]
                    ]
                    if hurt_allies:
                        hurt_allies.sort(key=lambda au: au["health"] / au["maxHealth"])
                        for au in hurt_allies[:6]:
                            amt = st["repair_amt"] * (st["repair_same_mult"] if au["type"] == "nova" else 1.0)
                            au["health"] = min(au["maxHealth"], au["health"] + amt)
                            if au["id"] != uid:
                                add_shot(ux, uy, au["x"] / 8.0, au["y"] / 8.0, team, "heal")
                        u["repair_cd"] = st["repair_cd"]

            # 寻敌（单位与建筑）
            enemy_u = None
            best_ud = st["range"]
            for ou in units.values():
                if ou["team"] == team:
                    continue
                d = math.hypot(ou["x"] / 8.0 - ux, ou["y"] / 8.0 - uy)
                if d < best_ud:
                    best_ud = d
                    enemy_u = ou

            enemy_b = None
            best_bd = st["range"] + 0.8
            for ob in buildings.values():
                if ob["team"] == team:
                    continue
                ocx = ob["anchorX"] + ob["size"] / 2.0
                ocy = ob["anchorY"] + ob["size"] / 2.0
                d = math.hypot(ocx - ux, ocy - uy) - ob["size"] * 0.4
                if d < best_bd:
                    best_bd = d
                    enemy_b = ob

            # 原版 crawler 接敌自爆
            if utype == "crawler" and (enemy_b or enemy_u):
                units.pop(uid, None)
                emit_ev(tick, "unitDestroy", team, {"type": "crawler", "id": uid})
                trigger_crawler_explosion(u, tick)
                continue

            # 射击（原版 alpha 对建筑仅有 0.01 倍伤害！）
            fired = False
            if enemy_u and st["dps"] > 0:
                add_shot(ux, uy, enemy_u["x"] / 8.0, enemy_u["y"] / 8.0, team, st.get("shot", "bullet"))
                damage_unit(enemy_u, st["dps"] * (step_ticks / 60.0), tick, team)
                fired = True
            elif enemy_b and st["dps"] > 0:
                bmult = st.get("buildingDmgMult", 1.0)
                if bmult >= 0.05 or (utype == "alpha" and u.get("order")):
                    ocx = enemy_b["anchorX"] + enemy_b["size"] / 2.0
                    ocy = enemy_b["anchorY"] + enemy_b["size"] / 2.0
                    add_shot(ux, uy, ocx, ocy, team, st.get("shot", "bullet"))
                    damage_building(enemy_b, st["dps"] * bmult * (step_ticks / 60.0), tick, team)
                    fired = True
            elif utype == "nova":
                # 原版 nova 闲置时用修复炮弹修复射程内受损友军建筑（5% 最大血量/次）
                hurt_b = None
                best_hb = st["range"]
                for ob in buildings.values():
                    if ob["team"] == team and not ob.get("constructing") and ob["health"] < ob["maxHealth"]:
                        ocx = ob["anchorX"] + ob["size"] / 2.0
                        ocy = ob["anchorY"] + ob["size"] / 2.0
                        d = math.hypot(ocx - ux, ocy - uy)
                        if d < best_hb:
                            best_hb = d
                            hurt_b = ob
                if hurt_b and tick % 30 == 0:
                    ocx = hurt_b["anchorX"] + hurt_b["size"] / 2.0
                    ocy = hurt_b["anchorY"] + hurt_b["size"] / 2.0
                    hurt_b["health"] = min(hurt_b["maxHealth"], hurt_b["health"] + hurt_b["maxHealth"] * st["heal_bldg_pct"])
                    add_shot(ux, uy, ocx, ocy, team, "heal")

            # 单位移动（飞行/可推进单位无视低墙；陆地单位沿原版 BFS 流场绕开岩壁与己方建筑）
            if u["order"]:
                if utype == "alpha" and build_queues[team]:
                    continue
                tx, ty = u["order"]["x"], u["order"]["y"]
                dx, dy = tx - ux, ty - uy
                dist = math.hypot(dx, dy)
                stop_dist = (st["range"] * 0.65) if (fired and u["order"]["kind"] == "attack" and utype != "crawler") else 0.8
                if dist > stop_dist:
                    spd = st["speed"] * step_ticks * (0.65 if fired else 1.0)
                    step = min(spd, dist)
                    if u["flying"] or st.get("canBoost"):
                        nx = max(1.2, min(w - 2.2, ux + (dx / dist) * step))
                        ny = max(1.2, min(h - 2.2, uy + (dy / dist) * step))
                    else:
                        flow = _get_ground_flow(team, int(tx), int(ty), tick)
                        cix = max(1, min(w - 2, int(ux)))
                        ciy = max(1, min(h - 2, int(uy)))
                        cidx = ciy * w + cix
                        nidx = flow[cidx]
                        # 若当前格因刚建起友军建筑处于阻塞格，找最近的可达邻格脱困
                        if nidx == -1:
                            for odx, ody in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, -1), (1, -1), (-1, 1)):
                                ax2, ay2 = cix + odx, ciy + ody
                                if 1 <= ax2 < w - 1 and 1 <= ay2 < h - 1 and flow[ay2 * w + ax2] != -1:
                                    nidx = ay2 * w + ax2
                                    break
                        if nidx != -1 and nidx != cidx:
                            wx_t = (nidx % w) + 0.5
                            wy_t = (nidx // w) + 0.5
                            vx, vy = wx_t - ux, wy_t - uy
                            vd = math.hypot(vx, vy)
                            if vd > 1e-4:
                                cand_x = ux + (vx / vd) * min(step, vd)
                                cand_y = uy + (vy / vd) * min(step, vd)
                            else:
                                cand_x, cand_y = ux, uy
                        else:
                            cand_x = ux + (dx / dist) * step
                            cand_y = uy + (dy / dist) * step
                        blk_hit, enemy_hit = _tile_blocked_for_ground(int(cand_x), int(cand_y), team)
                        if blk_hit and enemy_hit is not None:
                            nx, ny = ux, uy
                        elif blk_hit and nidx == -1:
                            nx, ny = ux, uy
                        else:
                            nx = max(1.2, min(w - 2.2, cand_x))
                            ny = max(1.2, min(h - 2.2, cand_y))
                    u["x"] = nx * 8.0
                    u["y"] = ny * 8.0
                    u["tileX"] = int(nx)
                    u["tileY"] = int(ny)

        # 检查核心存活（严格原版：仅当一方所有核心被击破时胜出）
        a_alive = any(b["team"] == 1 and b["block"].startswith("core") for b in buildings.values())
        b_alive = any(b["team"] == 2 and b["block"].startswith("core") for b in buildings.values())
        if not a_alive or not b_alive:
            early_end = True
            emit_ev(tick, "gameOver", 0, {"winner": 1 if a_alive else (2 if b_alive else 0)})
            record_frame(tick, pace=False)
            break

        # 5) 每 30 tick (2 Hz) 双方真实 AI 策略决策
        if tick % 30 == 0:
            for team in (1, 2):
                sync_world(team, tick)
                t0 = time.perf_counter()
                acts = strats[team].decide(worlds[team], mems[team]) or []
                dt_ms = (time.perf_counter() - t0) * 1000.0
                if trackers[team].record(dt_ms):
                    cmd_stats[team]["forfeit"] = "decide_timeout"
                worlds[team].drain_map_requests()

                if team == 1 and (mems[1].get("note") or acts):
                    trace_lines.append(json.dumps({
                        "tick": tick,
                        "note": mems[1].get("note", ""),
                        "acts": acts,
                        "mem": {"stage": mems[1].get("stage"), "picked": mems[1].get("picked")},
                    }, ensure_ascii=False))

                for a in acts:
                    ack = apply_action(team, a, tick)
                    if ack["ok"]:
                        cmd_stats[team]["ok"] += 1
                    else:
                        cmd_stats[team]["err"] += 1
                    worlds[team].push_ack(ack)
                    if hasattr(strats[team], "on_ack"):
                        strats[team].on_ack(worlds[team], mems[team], ack)
                    if team == 1:
                        trace_lines.append(json.dumps({
                            "tick": tick,
                            "ack": {
                                "ok": ack["ok"],
                                "status": ack["status"],
                                "action": {"endpoint": ack["endpoint"], "params": ack["params"]},
                                "body": {"code": ack["code"], "error": ack.get("error", "")},
                            },
                        }, ensure_ascii=False))

        if tick % frame_every == 0:
            record_frame(tick, pace=True)

    wall_s = max(0.05, time.perf_counter() - t_wall0)
    game_secs = max(1.0, end_tick / 60.0)

    tr_a_sum = trackers[1].summary()
    a_tot = cmd_stats[1]["ok"] + cmd_stats[1]["err"]
    trace_lines.append(json.dumps({
        "event": "stop",
        "tick": end_tick,
        "ack_ok": cmd_stats[1]["ok"],
        "ack_err": cmd_stats[1]["err"],
        "rate_limited": cmd_stats[1]["rl"],
        "apm": round(a_tot / (game_secs / 60.0), 1),
        **tr_a_sum,
        "forfeit_reason": cmd_stats[1]["forfeit"],
    }, ensure_ascii=False))

    rec_dir = ROOT / "server-run" / "config" / "ai-arena-recordings"
    rec_dir.mkdir(parents=True, exist_ok=True)
    rec_name = f"{match_id}.jsonl"
    rec_path = rec_dir / rec_name
    rec_path.write_text("\n".join(rec_lines) + "\n", encoding="utf-8")

    work_dir = ROOT / "_work"
    work_dir.mkdir(parents=True, exist_ok=True)
    trace_name = f"trace-{match_id}-alpha.jsonl"
    (work_dir / trace_name).write_text("\n".join(trace_lines) + "\n", encoding="utf-8")

    ev_mod, lg_mod = _load_eval_and_league()

    def _side_summary(team: int, agent: str, cid: str) -> dict:
        c = cores_by_team[team]
        alive = c["id"] in buildings
        own_b = [b for b in buildings.values() if b["team"] == team and not b.get("constructing")]
        own_u = [u for u in units.values() if u["team"] == team]
        combat_u = sum(1 for u in own_u if not u.get("canBuild"))
        m_drills = sum(1 for b in own_b if b["block"] == "mechanical-drill")
        p_drills = sum(1 for b in own_b if b["block"] == "pneumatic-drill")
        ok_n, err_n = cmd_stats[team]["ok"], cmd_stats[team]["err"]
        tot = ok_n + err_n
        lt = trackers[team].summary()
        return {
            "agent": agent,
            "contender": cid,
            "core_alive": alive,
            "core_hp": round(c["health"], 1) if alive else 0.0,
            "blocks": len(own_b),
            "units": len(own_u),
            "combat_units": combat_u,
            "kills": cmd_stats[team]["kills"],
            "produced": cmd_stats[team]["produced"],
            "gross_est": round(float(cmd_stats[team]["produced"]), 1),
            "drill_ips": round(m_drills * 0.37 + p_drills * 0.53, 2),
            "cmd_ok": ok_n,
            "cmd_err": err_n,
            "err_rate": round((err_n / tot * 100.0) if tot else 0.0, 2),
            "rate_limited": cmd_stats[team]["rl"],
            "apm": round(tot / (game_secs / 60.0), 1),
            "decide_p50_ms": lt["decide_p50_ms"],
            "decide_p95_ms": lt["decide_p95_ms"],
            "decide_max_ms": lt["decide_max_ms"],
            "forfeit_reason": cmd_stats[team]["forfeit"],
            "bot_rc": 3 if cmd_stats[team]["forfeit"] == "decide_timeout" else 0,
            "notes": [str(mems[team].get("note") or "")],
        }

    rec = {
        "matchId": match_id,
        "playedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mode": "pvp",
        "engine": "python-local-sim-vanilla",
        "map": map_id,
        "seed": seed,
        "secs": round(game_secs, 1),
        "wallSecs": round(wall_s, 2),
        "ticks": end_tick,
        "early_end": early_end,
        "alpha": _side_summary(1, "alpha", ma.id),
        "beta": _side_summary(2, "beta", mb.id),
        "valid": True,
        "recordingScope": "recordings",
        "recordingName": rec_name,
        "recordingUrl": f"/api/file?scope=recordings&name={rec_name}",
        "traceScope": "traces",
        "traceName": trace_name,
        "traceUrl": f"/api/file?scope=traces&name={trace_name}",
    }
    winner, reason = ev_mod.pvp_match_verdict(rec)
    rec["winner"] = winner
    rec["reason"] = reason
    rec["winner_contender"] = ma.id if winner == "alpha" else (mb.id if winner == "beta" else "draw")

    if update_leaderboard:
        arena_dir = ROOT / "_work" / "arena"
        matches_dir = arena_dir / "matches"
        matches_dir.mkdir(parents=True, exist_ok=True)
        (matches_dir / f"{match_id}.json").write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")

        lb_path = arena_dir / "leaderboard.json"
        prev_matches = []
        if lb_path.exists():
            try:
                prev_matches = json.loads(lb_path.read_text(encoding="utf-8-sig")).get("matches") or []
            except Exception:
                prev_matches = []
        all_matches = prev_matches + [rec]
        board = lg_mod.build_leaderboard(
            season_id="Local-Live",
            contenders=discover_manifests(),
            matches=all_matches,
            map_pool=lg_mod.load_map_pool(),
            source="python-local-sim-vanilla",
        )
        lb_path.write_text(json.dumps(board, ensure_ascii=False, indent=2), encoding="utf-8")

    return rec


def main():
    ap = argparse.ArgumentParser(description="本地真实 Python 策略 PvP 对抗引擎（完全原版 Mindustry v7 规则）")
    ap.add_argument("--alpha", default="tactical_siege")
    ap.add_argument("--beta", default="fortress_counter")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--seconds", type=float, default=0.0, help="对局时长上限（秒；默认 0=原版无上限，直到击破敌方全部核心）")
    ap.add_argument("--map", default="veins-sim")
    ap.add_argument("--no-leaderboard", action="store_true")
    ap.add_argument("--stream-hz", type=float, default=0.0, help="实时流推帧率（>0 时向 stdout 输出 NDJSON 观战帧流）")
    args = ap.parse_args()

    rec = run_simulated_match(
        alpha_id=args.alpha,
        beta_id=args.beta,
        seed=args.seed,
        seconds=args.seconds,
        map_id=args.map,
        update_leaderboard=not args.no_leaderboard,
        stream_hz=args.stream_hz,
    )
    if args.stream_hz > 0:
        sys.stdout.write(json.dumps({"t": "summary", "match": rec}, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    else:
        print(json.dumps(rec, ensure_ascii=False))


if __name__ == "__main__":
    main()
