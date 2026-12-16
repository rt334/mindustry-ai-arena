"""高产工业发育型 AI：`surge_macro`（巨浪工业发育大师 · 完全原版 Mindustry v7 版）。

严格遵循原版 Mindustry v7 (Serpulo) 规则、玩家对等视野、AST 沙箱合规、零地图硬编码：
1. 全链路矿产扩容与矿机升级：
   - 初期铺设多台机械钻（铜/铅/煤/沙）+ 核心旁硅厂/石墨压块机 + 可扩展燃煤发电矩阵；
   - 解锁石墨后立即开启钛矿 `pneumatic-drill`（阶 3），并将全基地 `mechanical-drill` 原地升级为 `pneumatic-drill`（提速 50%）；
   - 解锁钛与电力冗余后，在钍矿铺设通电 `laser-drill`（3×3 阶 4，每台 ~1.13 钍/秒），并逐步给钛/铜/铅/煤脉加装或原地升级 `laser-drill` 大幅拉升全资源产率；
2. 传送带全线升级：
   - 钛入核后，新铺物流线全部采用 `titanium-conveyor`（11 件/秒，铜带的 2.3 倍），并将已有 `conveyor` 分批原地升级为 `titanium-conveyor`；
3. 巨浪合金全自动量产：
   - 核心一侧预留零混料 `surge-smelter`（3×3，耗电 240/s）工位：3 台核心直连 `unloader`（铜/铅/钛）+ 1 台侧翼 `unloader`（硅）+ 钛带输出巨浪合金直入核心，电力与产能充足后扩展第二座硅厂与第二座合金熔炉；
4. 稳固纵深防御与反击军团：
   - 前线大铜墙 + `duo`/`arc`/`mender`/`salvo` 保护发育，经济成型后经核心卸货器直供 `ground-factory` 批量产出 `dagger` + `nova` 编队反推敌方核心。
"""
from __future__ import annotations

import math
from collections import deque

from .. import actions

BLOCK_SIZES = {
    "core-shard": 3,
    "core-foundation": 4,
    "core-nucleus": 5,
    "mechanical-drill": 2,
    "pneumatic-drill": 2,
    "laser-drill": 3,
    "graphite-press": 2,
    "silicon-smelter": 2,
    "surge-smelter": 3,
    "ground-factory": 3,
    "combustion-generator": 1,
    "solar-panel": 1,
    "power-node": 1,
    "unloader": 1,
    "duo": 1,
    "arc": 1,
    "hail": 1,
    "salvo": 2,
    "mender": 1,
    "copper-wall": 1,
    "copper-wall-large": 2,
    "conveyor": 1,
    "titanium-conveyor": 1,
    "router": 1,
    "distributor": 2,
    "junction": 1,
}

BLOCK_COSTS = {
    "mechanical-drill": {"copper": 12},
    "pneumatic-drill": {"copper": 18, "graphite": 10},
    "laser-drill": {"copper": 35, "graphite": 30, "silicon": 30, "titanium": 20},
    "graphite-press": {"copper": 75, "lead": 30},
    "silicon-smelter": {"copper": 30, "lead": 25},
    "surge-smelter": {"silicon": 80, "lead": 80, "thorium": 70},
    "ground-factory": {"copper": 50, "lead": 120, "silicon": 80},
    "combustion-generator": {"copper": 25, "lead": 15},
    "solar-panel": {"lead": 10, "silicon": 15},
    "power-node": {"copper": 1, "lead": 3},
    "unloader": {"titanium": 25, "silicon": 30},
    "duo": {"copper": 35},
    "arc": {"copper": 50, "lead": 50},
    "hail": {"copper": 40, "graphite": 17},
    "salvo": {"copper": 100, "graphite": 80, "titanium": 50},
    "mender": {"copper": 25, "lead": 30},
    "copper-wall": {"copper": 6},
    "copper-wall-large": {"copper": 24},
    "conveyor": {"copper": 1},
    "titanium-conveyor": {"copper": 1, "lead": 1, "titanium": 1},
    "router": {"copper": 3},
}

POWER_DEMAND_MAP = {
    "silicon-smelter": 30.0,
    "laser-drill": 66.0,
    "surge-smelter": 240.0,
    "ground-factory": 72.0,
    "mender": 18.0,
    "arc": 45.0,  # 留出一定交战供电冗余
}

CONVEYOR_TYPES = ("conveyor", "titanium-conveyor")
DRILL_TYPES = ("mechanical-drill", "pneumatic-drill", "laser-drill")
ORE_HARDNESS = {"sand": 0, "copper": 1, "lead": 1, "coal": 2, "titanium": 3, "thorium": 4}
DIRS = ((1, 0), (0, 1), (-1, 0), (0, -1))


def _footprint(ax: int, ay: int, n: int) -> list[tuple[int, int]]:
    return [(x, y) for y in range(ay, ay + n) for x in range(ax, ax + n)]


def _b_cells(b: dict) -> list[tuple[int, int]]:
    sz = int(b.get("size") or BLOCK_SIZES.get(b.get("block", ""), 1))
    ax = int(b.get("anchorX", b.get("x", 0) - (sz - 1) // 2))
    ay = int(b.get("anchorY", b.get("y", 0) - (sz - 1) // 2))
    return _footprint(ax, ay, sz)


def _ortho(x: int, y: int) -> list[tuple[int, int]]:
    return [(x + 1, y), (x, y + 1), (x - 1, y), (x, y - 1)]


def _manhattan(a: tuple[int, int], b: tuple[int, int]) -> int:
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


def _entity_tile(e: dict) -> tuple[int, int]:
    if e.get("tileX") is not None and e.get("tileY") is not None:
        return int(e["tileX"]), int(e["tileY"])
    x, y = e.get("x", 0), e.get("y", 0)
    if "type" in e:
        return int(x // 8), int(y // 8)
    return int(x), int(y)


def _core_items(world) -> dict[str, int]:
    cores = world.cores()
    return dict(cores[0].get("items") or {}) if cores else {}


def _can_afford(budget: dict[str, int], block: str, mult: int = 1, reserve: dict[str, int] | None = None) -> bool:
    cost = BLOCK_COSTS.get(block, {})
    res = reserve or {}
    for k, v in cost.items():
        if budget.get(k, 0) < v * mult + res.get(k, 0):
            return False
    return True


def _spend(budget: dict[str, int], block: str, mult: int = 1):
    for k, v in BLOCK_COSTS.get(block, {}).items():
        budget[k] = max(0, budget.get(k, 0) - v * mult)


def _rot_step(fx: int, fy: int, tx: int, ty: int) -> int:
    dx, dy = tx - fx, ty - fy
    if abs(dx) >= abs(dy):
        return 0 if dx >= 0 else 2
    return 1 if dy >= 0 else 3


def _occupied_cells(world) -> set[tuple[int, int]]:
    occ: set[tuple[int, int]] = set()
    for b in world.buildings:
        occ.update(_b_cells(b))
    return occ


def _area_free(world, ax: int, ay: int, sz: int, occ: set[tuple[int, int]], reserved: set[tuple[int, int]]) -> bool:
    for c in _footprint(ax, ay, sz):
        if c in occ or c in reserved or not world.buildable(*c):
            return False
    return True


def _count_own(world, block: str) -> list[dict]:
    return [b for b in world.own(world.buildings) if b.get("block") == block]


def _drill_ore(world, b: dict) -> str | None:
    blk = b.get("block")
    tier = 4 if blk == "laser-drill" else (3 if blk == "pneumatic-drill" else 2)
    counts: dict[str, int] = {}
    for c in _b_cells(b):
        d = (world.tile(*c) or {}).get("drop")
        if d and ORE_HARDNESS.get(d, 99) <= tier:
            counts[d] = counts.get(d, 0) + 1
    if not counts:
        return None
    return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]


def _belt_hazard_cells(world, ignore_cells: list[tuple[int, int]] | None = None) -> set[tuple[int, int]]:
    ig = set(ignore_cells or [])
    s: set[tuple[int, int]] = set()
    for b in world.own(world.buildings):
        blk = b.get("block")
        cells = _b_cells(b)
        if blk in (
            "mechanical-drill", "pneumatic-drill", "laser-drill",
            "silicon-smelter", "surge-smelter", "graphite-press",
            "router", "distributor", "unloader",
        ):
            if ig and any(c in ig for c in cells):
                continue
            for bx, by in cells:
                s.add((bx, by))
                for nb in _ortho(bx, by):
                    s.add(nb)
        elif blk in CONVEYOR_TYPES:
            bx, by = int(b["x"]), int(b["y"])
            dx, dy = DIRS[int(b.get("rot", 0)) & 3]
            out_c = (bx + dx, by + dy)
            if out_c not in ig:
                s.add(out_c)
    return s


def _bfs_belt(
    world,
    starts: list[tuple[int, int]],
    goals: list[tuple[int, int]],
    blocked: set[tuple[int, int]],
    avoid: set[tuple[int, int]] | None = None,
    max_len: int = 58,
):
    goal_set = set(goals)
    starts_set = set(starts)
    hazard = (avoid - starts_set - goal_set) if avoid else set()
    q = deque()
    parent: dict[tuple[int, int], tuple[int, int] | None] = {}
    for sx, sy in starts_set:
        for nx, ny in _ortho(sx, sy):
            if (nx, ny) in goal_set:
                return [], (nx, ny)
            if (nx, ny) in blocked or (nx, ny) in hazard or (nx, ny) in starts_set or (nx, ny) in parent:
                continue
            if not world.buildable(nx, ny):
                continue
            parent[(nx, ny)] = None
            q.append((nx, ny, 1))
    while q:
        x, y, dist = q.popleft()
        for nx, ny in _ortho(x, y):
            if (nx, ny) in goal_set:
                path = []
                cur = (x, y)
                while cur is not None:
                    path.append(cur)
                    cur = parent[cur]
                path.reverse()
                return path, (nx, ny)
            if dist >= max_len:
                continue
            if (nx, ny) in blocked or (nx, ny) in hazard or (nx, ny) in starts_set or (nx, ny) in parent:
                continue
            if not world.buildable(nx, ny):
                continue
            parent[(nx, ny)] = (x, y)
            q.append((nx, ny, dist + 1))
    return None, None


def _belt_connected(world, start_cells: list[tuple[int, int]], goal_cells: list[tuple[int, int]]) -> bool:
    s_set = set(start_cells)
    g_set = set(goal_cells)
    for sx, sy in s_set:
        for nb in _ortho(sx, sy):
            if nb in g_set:
                return True
    b_at: dict[tuple[int, int], dict] = {}
    for b in world.own(world.buildings):
        for c in _b_cells(b):
            b_at[c] = b
    q = deque()
    seen: set[tuple[int, int]] = set()
    for sx, sy in s_set:
        for nb in _ortho(sx, sy):
            b = b_at.get(nb)
            if b and b.get("block") in (*CONVEYOR_TYPES, "router", "distributor", "junction") and nb not in seen:
                seen.add(nb)
                q.append(nb)
    while q:
        x, y = q.popleft()
        b = b_at.get((x, y))
        if not b:
            continue
        blk = b.get("block")
        if blk in CONVEYOR_TYPES:
            dx, dy = DIRS[int(b.get("rot", 0)) & 3]
            nbs = [(x + dx, y + dy)]
        else:
            nbs = _ortho(x, y)
        for nx, ny in nbs:
            if (nx, ny) in g_set:
                return True
            nb = b_at.get((nx, ny))
            if nb and nb.get("block") in (*CONVEYOR_TYPES, "router", "distributor", "junction") and (nx, ny) not in seen:
                seen.add((nx, ny))
                q.append((nx, ny))
    return False


def _choose_belt_block(budget: dict[str, int], path_len: int) -> str:
    if path_len <= 0:
        return "conveyor"
    if budget.get("titanium", 0) >= max(10, path_len + 4) and budget.get("lead", 0) >= path_len + 15:
        return "titanium-conveyor"
    return "conveyor"


def _place_belt_path(
    path: list[tuple[int, int]],
    end_cell: tuple[int, int],
    budget: dict[str, int],
    reserved: set[tuple[int, int]],
    prefer_titanium: bool = False,
) -> list[dict]:
    if not path:
        return []
    blk = "titanium-conveyor" if (prefer_titanium and _can_afford(budget, "titanium-conveyor", len(path))) else _choose_belt_block(budget, len(path))
    if not _can_afford(budget, blk, len(path)):
        blk = "conveyor"
        if not _can_afford(budget, blk, len(path)):
            return []
    _spend(budget, blk, len(path))
    acts = []
    for i, (bx, by) in enumerate(path):
        nxt = path[i + 1] if i + 1 < len(path) else end_cell
        reserved.add((bx, by))
        acts.append(actions.place(bx, by, blk, rot=_rot_step(bx, by, nxt[0], nxt[1])))
    return acts


def _find_ore_spot(
    world,
    ore: str,
    ref: tuple[int, int],
    sz: int,
    occ: set[tuple[int, int]],
    reserved: set[tuple[int, int]],
    min_ore: int = 3,
    max_dist: float = 34.0,
    prefer_max_ore: bool = False,
):
    best = None
    best_key = None
    for (x, y), t in world.tiles.items():
        if t.get("drop") != ore:
            continue
        if math.hypot(x - ref[0], y - ref[1]) > max_dist:
            continue
        for dy in range(sz):
            for dx in range(sz):
                ax, ay = x - dx, y - dy
                cells = _footprint(ax, ay, sz)
                if any(c in occ or c in reserved or not world.buildable(*c) for c in cells):
                    continue
                cnt = sum(1 for c in cells if (world.tile(*c) or {}).get("drop") == ore)
                if cnt < min_ore:
                    continue
                d = math.hypot(ax + sz * 0.5 - ref[0], ay + sz * 0.5 - ref[1])
                key = (-cnt, d) if prefer_max_ore else (d - cnt * 2.2, -cnt)
                if best_key is None or key < best_key:
                    best_key = key
                    best = (ax, ay, cnt)
    return best


def _find_laser_upgrade_spot(
    world,
    ore: str,
    ref: tuple[int, int],
    occ: set[tuple[int, int]],
    reserved: set[tuple[int, int]],
    max_dist: float = 34.0,
    min_ore: int = 6,
):
    """在矿脉上寻找可放 3×3 laser-drill 的点（允许原地覆盖完全包含在 3×3 内的己方机械/气动钻）。"""
    b_by_cell: dict[tuple[int, int], dict] = {}
    for b in world.buildings:
        for c in _b_cells(b):
            b_by_cell[c] = b
    my_team = world.team_id
    best = None
    best_key = None
    checked: set[tuple[int, int]] = set()
    for (x, y), t in world.tiles.items():
        if t.get("drop") != ore:
            continue
        if math.hypot(x - ref[0], y - ref[1]) > max_dist:
            continue
        for dy in range(3):
            for dx in range(3):
                ax, ay = x - dx, y - dy
                if (ax, ay) in checked:
                    continue
                checked.add((ax, ay))
                cells = _footprint(ax, ay, 3)
                if any(c in reserved for c in cells):
                    continue
                ok = True
                ore_cnt = 0
                replaced = 0
                for c in cells:
                    ti = world.tile(*c)
                    if not ti:
                        ok = False
                        break
                    if ti.get("drop") == ore:
                        ore_cnt += 1
                    eb = b_by_cell.get(c)
                    if eb is not None:
                        if (
                            eb.get("team") == my_team
                            and not eb.get("constructing")
                            and eb.get("block") in ("mechanical-drill", "pneumatic-drill")
                        ):
                            eax = int(eb.get("anchorX", eb["x"]))
                            eay = int(eb.get("anchorY", eb["y"]))
                            esz = int(eb.get("size", 2))
                            if eax >= ax and eay >= ay and eax + esz <= ax + 3 and eay + esz <= ay + 3:
                                replaced += 1
                                continue
                        ok = False
                        break
                    elif not world.buildable(*c):
                        ok = False
                        break
                if not ok or ore_cnt < min_ore:
                    continue
                d = math.hypot(ax + 1.5 - ref[0], ay + 1.5 - ref[1])
                key = (-ore_cnt, replaced > 0, d)
                if best_key is None or key < best_key:
                    best_key = key
                    best = (ax, ay, ore_cnt)
    return best


def _plan_surge_bay(world, core: dict, fwd: int, occ: set[tuple[int, int]]) -> dict | None:
    """在核心一侧规划零混料 3×3 巨浪合金熔炉工位：
    - 1 格间隙内放 3 台 core-unloader（copper / lead / titanium）直供熔炉；
    - 侧翼放 1 台 silicon unloader + 4 格钛带入熔炉（不触碰间隙卸货器）；
    - 另一侧 5 格钛带将巨浪合金直接运回核心（不触碰间隙卸货器）。
    """
    cx, cy = int(core["x"]), int(core["y"])
    # 优先选南北两翼（垂直于前线），其次后方与前方
    side_order = [(0, 1), (0, -1), (-fwd, 0), (fwd, 0)]
    for dx, dy in side_order:
        px, py = (0, 1) if dx != 0 else (1, 0)
        # 3 个间隙格（距核中心 2 格）
        gaps = [(cx + dx * 2 + px * k, cy + dy * 2 + py * k) for k in (-1, 0, 1)]
        # 3×3 surge-smelter 占位（距核中心 3..5 格）
        sm_cells = [
            (cx + dx * d + px * k, cy + dy * d + py * k)
            for d in (3, 4, 5) for k in (-1, 0, 1)
        ]
        sm_ax = min(c[0] for c in sm_cells)
        sm_ay = min(c[1] for c in sm_cells)
        # 硅卸货器与 4 格钛带（在 k=-2 / k=-3 侧，完全避开 gaps[0]）
        u_sil = (cx + dx * 1 + px * (-2), cy + dy * 1 + py * (-2))
        sil_path = [
            (cx + dx * 1 + px * (-3), cy + dy * 1 + py * (-3)),
            (cx + dx * 2 + px * (-3), cy + dy * 2 + py * (-3)),
            (cx + dx * 3 + px * (-3), cy + dy * 3 + py * (-3)),
            (cx + dx * 3 + px * (-2), cy + dy * 3 + py * (-2)),
        ]
        sil_end = (cx + dx * 3 + px * (-1), cy + dy * 3 + py * (-1))
        # 巨浪合金输出钛带（在 k=+2 / k=+3 侧，完全避开 gaps[2]）
        out_path = [
            (cx + dx * 3 + px * 2, cy + dy * 3 + py * 2),
            (cx + dx * 3 + px * 3, cy + dy * 3 + py * 3),
            (cx + dx * 2 + px * 3, cy + dy * 2 + py * 3),
            (cx + dx * 1 + px * 3, cy + dy * 1 + py * 3),
            (cx + dx * 1 + px * 2, cy + dy * 1 + py * 2),
        ]
        out_end = (cx + dx * 1 + px * 1, cy + dy * 1 + py * 1)
        # 额外保护 (d=2, k=±2) 不被建筑占满，防止串料
        guard = [
            (cx + dx * 2 + px * (-2), cy + dy * 2 + py * (-2)),
            (cx + dx * 2 + px * 2, cy + dy * 2 + py * 2),
        ]
        all_need = gaps + sm_cells + [u_sil] + sil_path + out_path
        if all(c not in occ and world.buildable(*c) for c in all_need):
            return {
                "sm_anchor": (sm_ax, sm_ay),
                "sm_cells": sm_cells,
                "unloaders": [
                    (gaps[0], "copper"),
                    (gaps[1], "lead"),
                    (gaps[2], "titanium"),
                    (u_sil, "silicon"),
                ],
                "sil_path": sil_path,
                "sil_end": sil_end,
                "out_path": out_path,
                "out_end": out_end,
                "reserved": set(all_need + guard),
            }
    return None


def _plan_power_spine(world, coal_ref: tuple[int, int], core_pos: tuple[int, int], occ: set[tuple[int, int]], reserved: set[tuple[int, int]]) -> dict | None:
    """在煤矿与核心之间规划一座可扩展的燃煤发电矩阵：
    中轴为 `router -> belt -> router -> belt -> router -> belt -> router`（7 格），
    两侧最多挂接 8 台 `combustion-generator`（+480/s），完全零回流、零堵料。
    """
    best = None
    best_d = 1e9
    cx, cy = coal_ref
    for sy in range(cy - 10, cy + 11):
        for sx in range(cx - 10, cx + 11):
            for (dx, dy) in ((1, 0), (0, 1)):
                px, py = (0, 1) if dx != 0 else (1, 0)
                spine = [(sx + dx * i, sy + dy * i) for i in range(7)]
                routers = [spine[0], spine[2], spine[4], spine[6]]
                links = [(spine[1], spine[2]), (spine[3], spine[4]), (spine[5], spine[6])]
                gens = []
                for rx, ry in routers:
                    gens.append((rx + px, ry + py))
                    gens.append((rx - px, ry - py))
                all_cells = spine + gens
                if any(c in occ or c in reserved or not world.buildable(*c) for c in all_cells):
                    continue
                # 不压在矿脉上（避免浪费可采矿格）
                if any((world.tile(*c) or {}).get("drop") for c in all_cells):
                    continue
                d_coal = math.hypot(spine[0][0] - cx, spine[0][1] - cy)
                d_core = math.hypot(spine[3][0] - core_pos[0], spine[3][1] - core_pos[1])
                if d_coal > 14.0 or d_core > 24.0:
                    continue
                score = d_coal * 1.4 + d_core * 0.6
                if score < best_d:
                    best_d = score
                    best = {
                        "entry": spine[0],
                        "routers": routers,
                        "links": links,
                        "gens": gens,
                        "reserved": set(all_cells),
                    }
    return best


def _power_grid_stats(world) -> tuple[float, float]:
    supply = 0.0
    demand = 0.0
    for b in world.own(world.buildings):
        blk = b.get("block")
        if blk == "combustion-generator":
            supply += 60.0
        elif blk == "solar-panel":
            supply += 6.0
        elif blk in POWER_DEMAND_MAP:
            demand += POWER_DEMAND_MAP[blk]
    return supply, demand


def _power_sources(world) -> list[dict]:
    return [
        b for b in world.own(world.buildings)
        if b.get("block") in ("combustion-generator", "solar-panel", "power-node")
    ]


def _link_power(
    world,
    target_b: dict,
    occ: set[tuple[int, int]],
    reserved: set[tuple[int, int]],
    budget: dict[str, int],
    max_nodes: int = 3,
) -> list[dict]:
    """用最短 power-node 链（原版 laserRange=6.0 + 目标半径）把 target_b 接入主电网。"""
    if target_b.get("powered") or not _can_afford(budget, "power-node"):
        return []
    srcs = _power_sources(world)
    if not srcs:
        return []
    # 优先连接到已发电节点
    powered_srcs = [s for s in srcs if s.get("powered") or s.get("block") in ("combustion-generator", "solar-panel")]
    pool = powered_srcs or srcs
    tsz = int(target_b.get("size") or BLOCK_SIZES.get(target_b.get("block", ""), 1))
    tcx = int(target_b.get("anchorX", target_b["x"] - (tsz - 1) // 2)) + tsz * 0.5
    tcy = int(target_b.get("anchorY", target_b["y"] - (tsz - 1) // 2)) + tsz * 0.5

    # 找距离目标最近的电网节点
    best_src = min(
        pool,
        key=lambda s: math.hypot(
            int(s.get("anchorX", s["x"])) + int(s.get("size", 1)) * 0.5 - tcx,
            int(s.get("anchorY", s["y"])) + int(s.get("size", 1)) * 0.5 - tcy,
        ),
    )
    scx = int(best_src.get("anchorX", best_src["x"])) + int(best_src.get("size", 1)) * 0.5
    scy = int(best_src.get("anchorY", best_src["y"])) + int(best_src.get("size", 1)) * 0.5
    dist = math.hypot(tcx - scx, tcy - scy)
    # 若已经在某个 power-node 的原版激光范围内且已通电则无需补节点
    if best_src.get("block") == "power-node" and dist <= 5.8 + tsz * 0.5:
        return []

    acts: list[dict] = []
    cur_x, cur_y = scx, scy
    for _ in range(max_nodes):
        if not _can_afford(budget, "power-node"):
            break
        rem = math.hypot(tcx - cur_x, tcy - cur_y)
        step = min(5.4, rem * 0.5 if rem <= 10.5 else 5.4)
        if rem <= 1.2:
            break
        gx = cur_x + (tcx - cur_x) / rem * step
        gy = cur_y + (tcy - cur_y) / rem * step
        best_tile = None
        best_score = 1e9
        ix, iy = int(round(gx)), int(round(gy))
        for ry in range(iy - 2, iy + 3):
            for rx in range(ix - 2, ix + 3):
                if (rx, ry) in occ or (rx, ry) in reserved or not world.buildable(rx, ry):
                    continue
                d_prev = math.hypot(rx + 0.5 - cur_x, ry + 0.5 - cur_y)
                if d_prev > 5.8:
                    continue
                d_dst = math.hypot(rx + 0.5 - tcx, ry + 0.5 - tcy)
                if d_dst < best_score:
                    best_score = d_dst
                    best_tile = (rx, ry)
        if best_tile is None:
            break
        reserved.add(best_tile)
        _spend(budget, "power-node")
        acts.append(actions.place(best_tile[0], best_tile[1], "power-node"))
        cur_x, cur_y = best_tile[0] + 0.5, best_tile[1] + 0.5
        if math.hypot(tcx - cur_x, tcy - cur_y) <= 5.6 + tsz * 0.5:
            break
    return acts


def _find_core_adj_2x2(world, core: dict, occ: set[tuple[int, int]], reserved: set[tuple[int, int]], prefer_ref: tuple[int, int]):
    cx, cy = int(core["x"]), int(core["y"])
    core_cells = set(_b_cells(core))
    best = None
    best_d = 1e9
    for ay in range(cy - 4, cy + 4):
        for ax in range(cx - 4, cx + 4):
            cells = _footprint(ax, ay, 2)
            if any(c in occ or c in reserved or not world.buildable(*c) for c in cells):
                continue
            touches_core = any(nb in core_cells for c in cells for nb in _ortho(*c))
            if not touches_core:
                continue
            d = math.hypot(ax + 1.0 - prefer_ref[0], ay + 1.0 - prefer_ref[1])
            if d < best_d:
                best_d = d
                best = (ax, ay)
    return best


def _find_free_spot(world, ref: tuple[int, int], sz: int, occ: set[tuple[int, int]], reserved: set[tuple[int, int]], min_r: int = 2, max_r: int = 12, avoid_ore: bool = True):
    rx, ry = ref
    best = None
    best_d = 1e9
    for ay in range(ry - max_r, ry + max_r + 1):
        for ax in range(rx - max_r, rx + max_r + 1):
            d = math.hypot(ax + sz * 0.5 - rx, ay + sz * 0.5 - ry)
            if d < min_r or d > max_r:
                continue
            cells = _footprint(ax, ay, sz)
            if any(c in occ or c in reserved or not world.buildable(*c) for c in cells):
                continue
            if avoid_ore and any((world.tile(*c) or {}).get("drop") for c in cells):
                continue
            if d < best_d:
                best_d = d
                best = (ax, ay)
    return best


def _estimate_enemy_core(world, core_pos: tuple[int, int]) -> tuple[int, int]:
    ecores = world.enemy_cores()
    if ecores:
        return int(ecores[0]["x"]), int(ecores[0]["y"])
    w = max(40, int(world.world_w or 80))
    h = max(28, int(world.world_h or 48))
    return w - 1 - core_pos[0], h - 1 - core_pos[1]


class Strategy:
    name = "surge_macro"

    def decide(self, world, mem: dict) -> list[dict]:
        cores = world.cores()
        if not cores:
            return []
        core = cores[0]
        cx, cy = int(core["x"]), int(core["y"])
        core_cells = _b_cells(core)
        w = max(40, int(world.world_w or 80))
        h = max(28, int(world.world_h or 48))
        fwd = 1 if cx < w // 2 else -1

        occ = _occupied_cells(world)
        budget = _core_items(world)
        acts: list[dict] = []
        reserved: set[tuple[int, int]] = set()

        # 1) 规划并锁定核心旁的巨浪合金工位（保证零混料、不被早期传送带占用）
        if "surge_bay" not in mem:
            bay = _plan_surge_bay(world, core, fwd, occ)
            if bay:
                mem["surge_bay"] = bay
        surge_bay = mem.get("surge_bay")
        bay_reserved = set(surge_bay["reserved"]) if surge_bay else set()

        # 若核心已可见煤矿且尚未规划燃煤发电矩阵，则锁定一块可扩展 8 机发电站
        coal_tiles = [pos for pos, t in world.tiles.items() if t.get("drop") == "coal"]
        if "power_spine" not in mem and coal_tiles:
            coal_near = min(coal_tiles, key=lambda p: _manhattan(p, (cx, cy)))
            spine = _plan_power_spine(world, coal_near, (cx, cy), occ, bay_reserved)
            if spine:
                mem["power_spine"] = spine
        power_spine = mem.get("power_spine")
        spine_reserved = set(power_spine["reserved"]) if power_spine else set()

        # 建造队列节流（保留合理施工吞吐，不刷屏队列）
        own_blds = world.own(world.buildings)
        constructing_n = sum(1 for b in own_blds if b.get("constructing"))

        # 统计现有钻机与产线
        drills_by_ore: dict[str, list[dict]] = {k: [] for k in ("copper", "lead", "coal", "sand", "titanium", "thorium")}
        for b in own_blds:
            if b.get("block") in DRILL_TYPES:
                ore_k = _drill_ore(world, b)
                if ore_k in drills_by_ore:
                    drills_by_ore[ore_k].append(b)

        si_smelters = _count_own(world, "silicon-smelter")
        gp_presses = _count_own(world, "graphite-press")
        surge_smelters = _count_own(world, "surge-smelter")
        factories = _count_own(world, "ground-factory")
        gens = _count_own(world, "combustion-generator")
        solars = _count_own(world, "solar-panel")
        p_supply, p_demand = _power_grid_stats(world)

        note_parts: list[str] = []

        # ── A. 电网维护：优先为所有断电的关键工业/激光钻/熔炉/防线补接 power-node ──
        if constructing_n < 10:
            power_targets = [
                b for b in own_blds
                if not b.get("constructing")
                and b.get("block") in ("surge-smelter", "laser-drill", "silicon-smelter", "ground-factory", "mender", "arc")
                and not b.get("powered")
            ]
            for tb in power_targets[:2]:
                ln_acts = _link_power(world, tb, occ, reserved | bay_reserved, budget, max_nodes=3)
                if ln_acts:
                    acts.extend(ln_acts)
                    constructing_n += len(ln_acts)

        # ── B. 阶段一：铜 / 铅基础高产钻机与入核传送带 ─────────────────────────
        if constructing_n < 7:
            for ore_name, target_cnt in (("copper", 3), ("lead", 2)):
                cur_drills = drills_by_ore[ore_name]
                # 1) 优先把已有但未接通核心的钻机连上带子
                for db in cur_drills:
                    if not _belt_connected(world, _b_cells(db), core_cells):
                        haz = _belt_hazard_cells(world, _b_cells(db) + core_cells)
                        path, end_c = _bfs_belt(world, _b_cells(db), core_cells, occ | reserved | bay_reserved | spine_reserved, haz)
                        if path is None:
                            path, end_c = _bfs_belt(world, _b_cells(db), core_cells, occ | reserved | bay_reserved, haz)
                        if path is not None and end_c is not None:
                            ba = _place_belt_path(path, end_c, budget, reserved)
                            if ba:
                                acts.extend(ba)
                                constructing_n += len(ba)
                                note_parts.append(f"连{ore_name}带")
                                break
                # 2) 补齐钻机数量（石墨充足直接建气动钻，否则建机械钻稍后原地升级）
                if len(cur_drills) < target_cnt and constructing_n < 7:
                    dblk = "pneumatic-drill" if _can_afford(budget, "pneumatic-drill") and budget.get("graphite", 0) >= 14 else "mechanical-drill"
                    if _can_afford(budget, dblk):
                        spot = _find_ore_spot(world, ore_name, (cx, cy), 2, occ, reserved | bay_reserved | spine_reserved, min_ore=3, max_dist=20.0)
                        if spot:
                            ax, ay, _ = spot
                            for c in _footprint(ax, ay, 2):
                                reserved.add(c)
                            _spend(budget, dblk)
                            acts.append(actions.place(ax, ay, dblk))
                            constructing_n += 1
                            note_parts.append(f"建{ore_name}钻")

        # ── C. 阶段二：煤矿 + 可扩展燃煤发电矩阵 + 石墨压块机 + 硅冶炼厂 ────────
        if constructing_n < 8 and len(drills_by_ore["copper"]) >= 1:
            # 1) 煤钻（最多 4 台，支撑发电厂 + 硅厂 + 石墨机）
            coal_target = 4 if (budget.get("graphite", 0) >= 10 or len(gens) >= 4) else 3
            if len(drills_by_ore["coal"]) < coal_target:
                dblk = "pneumatic-drill" if _can_afford(budget, "pneumatic-drill") and budget.get("graphite", 0) >= 14 else "mechanical-drill"
                if _can_afford(budget, dblk):
                    spot = _find_ore_spot(world, "coal", (cx, cy), 2, occ, reserved | bay_reserved | spine_reserved, min_ore=3, max_dist=26.0)
                    if spot:
                        ax, ay, _ = spot
                        for c in _footprint(ax, ay, 2):
                            reserved.add(c)
                        _spend(budget, dblk)
                        acts.append(actions.place(ax, ay, dblk))
                        constructing_n += 1
                        note_parts.append("建煤钻")

            # 2) 可扩展燃煤发电矩阵（按需从 2 台扩至 8 台 = +480/s！）
            want_gens = 2
            if p_demand >= 60 or len(si_smelters) >= 1:
                want_gens = 4
            if budget.get("titanium", 0) >= 15 or len(drills_by_ore["titanium"]) >= 1:
                want_gens = 6
            if budget.get("thorium", 0) >= 20 or len(drills_by_ore["thorium"]) >= 1 or p_supply < p_demand + 250:
                want_gens = 8

            if power_spine and drills_by_ore["coal"] and constructing_n < 8:
                # 铺设发电中轴的 router / 连接带 / 发电机
                b_at = {c: b for b in own_blds for c in _b_cells(b)}
                entry = power_spine["entry"]
                n_pairs = min(4, max(1, (want_gens + 1) // 2))
                for idx in range(n_pairs):
                    rc = power_spine["routers"][idx]
                    if rc not in b_at and rc not in reserved and world.buildable(*rc) and _can_afford(budget, "router"):
                        reserved.add(rc)
                        _spend(budget, "router")
                        acts.append(actions.place(rc[0], rc[1], "router"))
                        constructing_n += 1
                    if idx > 0:
                        lcell, nxt_rc = power_spine["links"][idx - 1]
                        if lcell not in b_at and lcell not in reserved and world.buildable(*lcell):
                            ba = _place_belt_path([lcell], nxt_rc, budget, reserved)
                            if ba:
                                acts.extend(ba)
                                constructing_n += len(ba)
                    # 在该 router 两侧补齐 2 台燃煤发电机
                    for gcell in (power_spine["gens"][idx * 2], power_spine["gens"][idx * 2 + 1]):
                        if len(gens) < want_gens and gcell not in b_at and gcell not in reserved and world.buildable(*gcell) and _can_afford(budget, "combustion-generator"):
                            reserved.add(gcell)
                            _spend(budget, "combustion-generator")
                            acts.append(actions.place(gcell[0], gcell[1], "combustion-generator"))
                            constructing_n += 1
                            note_parts.append(f"扩煤电({len(gens) + 1}/{want_gens})")
                # 至少 2 台煤钻连入发电矩阵入口（保证 6~8 台发电机燃煤充足）
                coal_sorted = sorted(drills_by_ore["coal"], key=lambda d: _manhattan((int(d["x"]), int(d["y"])), entry))
                need_feeders = 2 if len(gens) >= 4 else 1
                fed_cnt = sum(1 for cd in coal_sorted if _belt_connected(world, _b_cells(cd), [entry]))
                if fed_cnt < need_feeders and entry in b_at:
                    for cd in coal_sorted:
                        if _belt_connected(world, _b_cells(cd), [entry]):
                            continue
                        haz = _belt_hazard_cells(world, _b_cells(cd) + [entry])
                        path, end_c = _bfs_belt(world, _b_cells(cd), [entry], occ | reserved | bay_reserved, haz)
                        if path is not None and end_c is not None:
                            ba = _place_belt_path(path, end_c, budget, reserved)
                            if ba:
                                acts.extend(ba)
                                constructing_n += len(ba)
                                note_parts.append("连发电煤线")
                                break

            # 3) 石墨压块机（贴核心直接入核，优先解锁气动钻与激光钻）
            if len(gp_presses) < 1 and len(drills_by_ore["coal"]) >= 1 and _can_afford(budget, "graphite-press") and constructing_n < 8:
                coal_ref = (int(drills_by_ore["coal"][0]["x"]), int(drills_by_ore["coal"][0]["y"]))
                gspot = _find_core_adj_2x2(world, core, occ, reserved | bay_reserved | spine_reserved, coal_ref)
                if gspot:
                    for c in _footprint(gspot[0], gspot[1], 2):
                        reserved.add(c)
                    _spend(budget, "graphite-press")
                    acts.append(actions.place(gspot[0], gspot[1], "graphite-press"))
                    constructing_n += 1
                    note_parts.append("建石墨压机")
            elif gp_presses and drills_by_ore["coal"] and constructing_n < 8:
                gp = gp_presses[0]
                gp_cells = _b_cells(gp)
                if not any(_belt_connected(world, _b_cells(cd), gp_cells) for cd in drills_by_ore["coal"]):
                    # 优先选离石墨压机最近且未连发电厂的煤钻（或任意煤钻）
                    coal_cands = sorted(drills_by_ore["coal"], key=lambda d: _manhattan((int(d["x"]), int(d["y"])), (int(gp["x"]), int(gp["y"]))))
                    for cd in coal_cands:
                        haz = _belt_hazard_cells(world, _b_cells(cd) + gp_cells)
                        path, end_c = _bfs_belt(world, _b_cells(cd), gp_cells, occ | reserved | bay_reserved | spine_reserved, haz)
                        if path is not None and end_c is not None:
                            ba = _place_belt_path(path, end_c, budget, reserved)
                            if ba:
                                acts.extend(ba)
                                constructing_n += len(ba)
                                note_parts.append("连石墨煤线")
                                break

            # 4) 沙钻（2~3 台）+ 硅冶炼厂（1 台 → 发育后扩至 2 台，保障巨浪合金硅耗）
            sand_target = 3 if len(si_smelters) >= 2 else 2
            if len(drills_by_ore["sand"]) < sand_target and constructing_n < 8:
                dblk = "pneumatic-drill" if _can_afford(budget, "pneumatic-drill") and budget.get("graphite", 0) >= 14 else "mechanical-drill"
                if _can_afford(budget, dblk):
                    spot = _find_ore_spot(world, "sand", (cx, cy), 2, occ, reserved | bay_reserved | spine_reserved, min_ore=3, max_dist=22.0)
                    if spot:
                        ax, ay, _ = spot
                        for c in _footprint(ax, ay, 2):
                            reserved.add(c)
                        _spend(budget, dblk)
                        acts.append(actions.place(ax, ay, dblk))
                        constructing_n += 1
                        note_parts.append("建沙钻")

            want_si = 2 if (len(drills_by_ore["thorium"]) >= 1 or budget.get("titanium", 0) >= 40) else 1
            if len(si_smelters) < want_si and len(drills_by_ore["sand"]) >= 1 and len(drills_by_ore["coal"]) >= 1 and _can_afford(budget, "silicon-smelter") and constructing_n < 8:
                sand_ref = (int(drills_by_ore["sand"][0]["x"]), int(drills_by_ore["sand"][0]["y"]))
                sspot = _find_core_adj_2x2(world, core, occ, reserved | bay_reserved | spine_reserved, sand_ref)
                if sspot:
                    for c in _footprint(sspot[0], sspot[1], 2):
                        reserved.add(c)
                    _spend(budget, "silicon-smelter")
                    acts.append(actions.place(sspot[0], sspot[1], "silicon-smelter"))
                    constructing_n += 1
                    note_parts.append(f"建硅厂#{len(si_smelters) + 1}")

            # 给每座硅冶炼厂接通沙线、煤线与电线
            for sm in si_smelters:
                sm_cells = _b_cells(sm)
                if constructing_n >= 8:
                    break
                if drills_by_ore["sand"] and not any(_belt_connected(world, _b_cells(sd), sm_cells) for sd in drills_by_ore["sand"]):
                    for sd in sorted(drills_by_ore["sand"], key=lambda d: _manhattan((int(d["x"]), int(d["y"])), (int(sm["x"]), int(sm["y"])))):
                        haz = _belt_hazard_cells(world, _b_cells(sd) + sm_cells)
                        path, end_c = _bfs_belt(world, _b_cells(sd), sm_cells, occ | reserved | bay_reserved | spine_reserved, haz)
                        if path is not None and end_c is not None:
                            ba = _place_belt_path(path, end_c, budget, reserved)
                            if ba:
                                acts.extend(ba)
                                constructing_n += len(ba)
                                note_parts.append("连硅厂沙线")
                                break
                if drills_by_ore["coal"] and not any(_belt_connected(world, _b_cells(cd), sm_cells) for cd in drills_by_ore["coal"]):
                    for cd in sorted(drills_by_ore["coal"], key=lambda d: _manhattan((int(d["x"]), int(d["y"])), (int(sm["x"]), int(sm["y"])))):
                        haz = _belt_hazard_cells(world, _b_cells(cd) + sm_cells)
                        path, end_c = _bfs_belt(world, _b_cells(cd), sm_cells, occ | reserved | bay_reserved | spine_reserved, haz)
                        if path is not None and end_c is not None:
                            ba = _place_belt_path(path, end_c, budget, reserved)
                            if ba:
                                acts.extend(ba)
                                constructing_n += len(ba)
                                note_parts.append("连硅厂煤线")
                                break

        # ── D. 阶段三：钛矿气动钻 + 全基地矿机原地升级（机械钻 → 气动钻）────────
        if constructing_n < 8:
            # 1) 优先在钛矿上建 2 台气动钻（tier 3）并连入核心
            if len(drills_by_ore["titanium"]) < 2 and _can_afford(budget, "pneumatic-drill"):
                tspot = _find_ore_spot(world, "titanium", (cx, cy), 2, occ, reserved | bay_reserved | spine_reserved, min_ore=3, max_dist=32.0, prefer_max_ore=True)
                if tspot:
                    ax, ay, _ = tspot
                    for c in _footprint(ax, ay, 2):
                        reserved.add(c)
                    _spend(budget, "pneumatic-drill")
                    acts.append(actions.place(ax, ay, "pneumatic-drill"))
                    constructing_n += 1
                    note_parts.append("建钛气动钻")
            for td in drills_by_ore["titanium"]:
                if constructing_n >= 8:
                    break
                if not _belt_connected(world, _b_cells(td), core_cells):
                    haz = _belt_hazard_cells(world, _b_cells(td) + core_cells)
                    path, end_c = _bfs_belt(world, _b_cells(td), core_cells, occ | reserved | bay_reserved | spine_reserved, haz)
                    if path is None:
                        path, end_c = _bfs_belt(world, _b_cells(td), core_cells, occ | reserved | bay_reserved, haz)
                    if path is not None and end_c is not None:
                        ba = _place_belt_path(path, end_c, budget, reserved)
                        if ba:
                            acts.extend(ba)
                            constructing_n += len(ba)
                            note_parts.append("连钛带入核")

            # 2) 原地升级已有机械钻 → 气动钻（优先煤 → 铜 → 铅 → 沙，产能提升 50%！）
            if len(drills_by_ore["titanium"]) >= 1 and _can_afford(budget, "pneumatic-drill", reserve={"graphite": 6}):
                prio_order = {"coal": 0, "copper": 1, "lead": 2, "sand": 3}
                mech_drills = [
                    b for b in own_blds
                    if b.get("block") == "mechanical-drill" and not b.get("constructing")
                ]
                mech_drills.sort(key=lambda b: prio_order.get(_drill_ore(world, b) or "sand", 9))
                upgraded = 0
                for md in mech_drills:
                    if upgraded >= 2 or constructing_n >= 8 or not _can_afford(budget, "pneumatic-drill", reserve={"graphite": 6}):
                        break
                    ax = int(md.get("anchorX", md["x"]))
                    ay = int(md.get("anchorY", md["y"]))
                    if any(c in reserved for c in _footprint(ax, ay, 2)):
                        continue
                    for c in _footprint(ax, ay, 2):
                        reserved.add(c)
                    _spend(budget, "pneumatic-drill")
                    acts.append(actions.place(ax, ay, "pneumatic-drill"))
                    constructing_n += 1
                    upgraded += 1
                    note_parts.append("升级气动钻")

        # ── E. 阶段四：全线传送带原地升级（conveyor → titanium-conveyor，2.3× 提速！）─
        if constructing_n < 8 and budget.get("titanium", 0) >= 12 and budget.get("copper", 0) >= 15 and budget.get("lead", 0) >= 15:
            old_belts = [
                b for b in own_blds
                if b.get("block") == "conveyor" and not b.get("constructing")
                and (int(b["x"]), int(b["y"])) not in reserved
            ]
            # 优先升级贴近核心与关键干道的传送带
            old_belts.sort(key=lambda b: _manhattan((int(b["x"]), int(b["y"])), (cx, cy)))
            up_n = 0
            for ob in old_belts:
                if up_n >= 6 or constructing_n >= 9 or not _can_afford(budget, "titanium-conveyor", reserve={"titanium": 6, "lead": 10}):
                    break
                bx, by = int(ob["x"]), int(ob["y"])
                rot = int(ob.get("rot", 0)) & 3
                reserved.add((bx, by))
                _spend(budget, "titanium-conveyor")
                acts.append(actions.place(bx, by, "titanium-conveyor", rot=rot))
                constructing_n += 1
                up_n += 1
            if up_n > 0:
                note_parts.append(f"升级钛带×{up_n}")

        # ── F. 阶段五：通电激光钻（3×3 阶 4）开采钍矿 + 高产核心矿脉升级激光钻 ───
        if constructing_n < 8:
            # 1) 优先在钍矿上建 3×3 laser-drill（每台 ~1.13 钍/s！）
            if len(drills_by_ore["thorium"]) < 1 and _can_afford(budget, "laser-drill"):
                th_spot = _find_ore_spot(world, "thorium", (cx, cy), 3, occ, reserved | bay_reserved | spine_reserved, min_ore=6, max_dist=32.0, prefer_max_ore=True)
                if th_spot:
                    ax, ay, _ = th_spot
                    for c in _footprint(ax, ay, 3):
                        reserved.add(c)
                    _spend(budget, "laser-drill")
                    acts.append(actions.place(ax, ay, "laser-drill"))
                    constructing_n += 1
                    note_parts.append("建钍激光钻!")
            # 连钍激光钻的钛带到核心 + 补电
            for thd in drills_by_ore["thorium"]:
                if constructing_n >= 8:
                    break
                if not _belt_connected(world, _b_cells(thd), core_cells):
                    haz = _belt_hazard_cells(world, _b_cells(thd) + core_cells)
                    path, end_c = _bfs_belt(world, _b_cells(thd), core_cells, occ | reserved | bay_reserved | spine_reserved, haz)
                    if path is None:
                        path, end_c = _bfs_belt(world, _b_cells(thd), core_cells, occ | reserved | bay_reserved, haz)
                    if path is not None and end_c is not None:
                        ba = _place_belt_path(path, end_c, budget, reserved, prefer_titanium=True)
                        if ba:
                            acts.extend(ba)
                            constructing_n += len(ba)
                            note_parts.append("连钍钛带入核")
                if not thd.get("powered") and not thd.get("constructing"):
                    ln = _link_power(world, thd, occ, reserved | bay_reserved, budget, max_nodes=3)
                    if ln:
                        acts.extend(ln)
                        constructing_n += len(ln)
                        note_parts.append("给钍钻通电")

            # 2) 钍矿投产且电力有余量后，给 钛 / 铜 / 铅 / 煤 升级或增建激光钻（大幅拉升总产量！）
            laser_cnt = len(_count_own(world, "laser-drill"))
            if len(drills_by_ore["thorium"]) >= 1 and laser_cnt < 4 and p_supply >= p_demand + 66 and _can_afford(budget, "laser-drill", reserve={"silicon": 40, "titanium": 25}):
                for boost_ore in ("titanium", "copper", "lead", "coal"):
                    has_laser_on = any(b.get("block") == "laser-drill" for b in drills_by_ore[boost_ore])
                    if has_laser_on:
                        continue
                    lspot = _find_laser_upgrade_spot(world, boost_ore, (cx, cy), occ, reserved | bay_reserved | spine_reserved, max_dist=32.0, min_ore=6)
                    if lspot:
                        ax, ay, _ = lspot
                        for c in _footprint(ax, ay, 3):
                            reserved.add(c)
                        _spend(budget, "laser-drill")
                        acts.append(actions.place(ax, ay, "laser-drill"))
                        constructing_n += 1
                        note_parts.append(f"升级{boost_ore}激光钻!")
                        break

        # ── G. 阶段六：太阳能板冗余供电 + 巨浪合金熔炉（surge-smelter）全自动产线 ──
        # 太阳能板作为零燃料洁净电网缓冲（当硅与铅充裕且供电接近满载时自动补充）
        if constructing_n < 8 and len(solars) < 16 and p_supply < p_demand + 260 and budget.get("silicon", 0) >= 65 and budget.get("lead", 0) >= 60:
            pref_p = (int(gens[0]["x"]), int(gens[0]["y"])) if gens else (cx, cy)
            for _ in range(2):
                if constructing_n >= 8 or not _can_afford(budget, "solar-panel", reserve={"silicon": 50, "lead": 40}):
                    break
                sp_spot = _find_free_spot(world, pref_p, 1, occ, reserved | bay_reserved | spine_reserved, min_r=1, max_r=9, avoid_ore=True)
                if not sp_spot:
                    break
                reserved.add(sp_spot)
                _spend(budget, "solar-panel")
                acts.append(actions.place(sp_spot[0], sp_spot[1], "solar-panel"))
                constructing_n += 1
                note_parts.append("补太阳能")

        if surge_bay and constructing_n < 8:
            b_at = {c: b for b in own_blds for c in _b_cells(b)}
            sm_ax, sm_ay = surge_bay["sm_anchor"]
            has_bay_smelter = any(
                b.get("block") == "surge-smelter" and int(b.get("anchorX", b["x"])) == sm_ax and int(b.get("anchorY", b["y"])) == sm_ay
                for b in surge_smelters
            )
            # 1) 只要核心凑够 70 钍 + 80 硅 + 80 铅，立即建造巨浪合金熔炉！
            if not has_bay_smelter and _can_afford(budget, "surge-smelter"):
                if _area_free(world, sm_ax, sm_ay, 3, occ, reserved):
                    for c in _footprint(sm_ax, sm_ay, 3):
                        reserved.add(c)
                    _spend(budget, "surge-smelter")
                    acts.append(actions.place(sm_ax, sm_ay, "surge-smelter"))
                    constructing_n += 1
                    note_parts.append("建巨浪合金熔炉!")
            elif has_bay_smelter:
                # 2) 补齐 4 台核心卸货器（铜 / 铅 / 钛 / 硅）
                for (ux, uy), item_cfg in surge_bay["unloaders"]:
                    if constructing_n >= 8:
                        break
                    if (ux, uy) in b_at:
                        continue
                    if (ux, uy) not in reserved and world.buildable(ux, uy) and _can_afford(budget, "unloader"):
                        reserved.add((ux, uy))
                        _spend(budget, "unloader")
                        acts.append(actions.place(ux, uy, "unloader", config=item_cfg))
                        constructing_n += 1
                        note_parts.append(f"装{item_cfg}卸货器")
                # 3) 补齐硅输入钛带（unloader -> surge-smelter）
                sil_path = surge_bay["sil_path"]
                sil_end = surge_bay["sil_end"]
                for i, (bx, by) in enumerate(sil_path):
                    if constructing_n >= 9:
                        break
                    if (bx, by) in b_at or (bx, by) in reserved or not world.buildable(bx, by):
                        continue
                    nxt = sil_path[i + 1] if i + 1 < len(sil_path) else sil_end
                    blk = "titanium-conveyor" if _can_afford(budget, "titanium-conveyor") else "conveyor"
                    if _can_afford(budget, blk):
                        reserved.add((bx, by))
                        _spend(budget, blk)
                        acts.append(actions.place(bx, by, blk, rot=_rot_step(bx, by, nxt[0], nxt[1])))
                        constructing_n += 1
                # 4) 补齐巨浪合金输出钛带（surge-smelter -> core）
                out_path = surge_bay["out_path"]
                out_end = surge_bay["out_end"]
                for i, (bx, by) in enumerate(out_path):
                    if constructing_n >= 9:
                        break
                    if (bx, by) in b_at or (bx, by) in reserved or not world.buildable(bx, by):
                        continue
                    nxt = out_path[i + 1] if i + 1 < len(out_path) else out_end
                    blk = "titanium-conveyor" if _can_afford(budget, "titanium-conveyor") else "conveyor"
                    if _can_afford(budget, blk):
                        reserved.add((bx, by))
                        _spend(budget, blk)
                        acts.append(actions.place(bx, by, blk, rot=_rot_step(bx, by, nxt[0], nxt[1])))
                        constructing_n += 1
                # 5) 给巨浪合金熔炉通电
                for ss in surge_smelters:
                    if not ss.get("powered") and not ss.get("constructing"):
                        ln = _link_power(world, ss, occ, reserved, budget, max_nodes=3)
                        if ln:
                            acts.extend(ln)
                            constructing_n += len(ln)
                            note_parts.append("巨浪熔炉通电")

        # ── H. 阶段七：稳固前线防御（防对手早期速攻，护航工业发育）────────────────
        front_x = max(5, min(w - 6, cx + fwd * 13))
        front_ref = (front_x, cy)
        duos = _count_own(world, "duo")
        arcs = _count_own(world, "arc")
        menders = _count_own(world, "mender")
        large_walls = _count_own(world, "copper-wall-large")
        salvos = _count_own(world, "salvo")

        if constructing_n < 8 and len(drills_by_ore["copper"]) >= 2 and budget.get("copper", 0) >= 60:
            # 1) 大铜墙盾线（3 座）
            if len(large_walls) < 3 and _can_afford(budget, "copper-wall-large", reserve={"copper": 40}):
                for wy_off in (0, -3, 3):
                    wx = front_x + fwd * 2
                    wy = max(3, min(h - 5, cy + wy_off - 1))
                    if _area_free(world, wx, wy, 2, occ, reserved | bay_reserved | spine_reserved):
                        for c in _footprint(wx, wy, 2):
                            reserved.add(c)
                        _spend(budget, "copper-wall-large")
                        acts.append(actions.place(wx, wy, "copper-wall-large"))
                        constructing_n += 1
                        note_parts.append("筑防墙")
                        break

            # 2) 电弧炮塔 Arc（2 座，不需要弹药只需电力！）
            if len(arcs) < 2 and len(gens) >= 2 and _can_afford(budget, "arc", reserve={"copper": 50, "lead": 40}):
                for ay_off in (-2, 2, 0):
                    ax, ay = front_x, max(3, min(h - 4, cy + ay_off))
                    if _area_free(world, ax, ay, 1, occ, reserved | bay_reserved | spine_reserved):
                        reserved.add((ax, ay))
                        _spend(budget, "arc")
                        acts.append(actions.place(ax, ay, "arc"))
                        constructing_n += 1
                        note_parts.append("建电弧防线")
                        break

            # 3) 修理器 Mender（1~2 座，自动修复前线墙与炮塔）
            if len(menders) < 2 and len(arcs) >= 1 and _can_afford(budget, "mender", reserve={"copper": 40, "lead": 35}):
                mspot = _find_free_spot(world, (front_x - fwd * 1, cy), 1, occ, reserved | bay_reserved | spine_reserved, min_r=0, max_r=4, avoid_ore=True)
                if mspot:
                    reserved.add(mspot)
                    _spend(budget, "mender")
                    acts.append(actions.place(mspot[0], mspot[1], "mender"))
                    constructing_n += 1
                    note_parts.append("建修理器")

            # 4) 前线实弹防线（前线铜矿直供 Duo + 钛/石墨重炮 Salvo）
            if len(duos) < 2 and _can_afford(budget, "duo", reserve={"copper": 50}):
                fwd_copper = _find_ore_spot(world, "copper", front_ref, 2, occ, reserved | bay_reserved | spine_reserved, min_ore=3, max_dist=14.0)
                if fwd_copper:
                    dspot = _find_free_spot(world, (front_x, cy), 1, occ, reserved | bay_reserved | spine_reserved, min_r=1, max_r=5, avoid_ore=True)
                    if dspot:
                        reserved.add(dspot)
                        _spend(budget, "duo")
                        acts.append(actions.place(dspot[0], dspot[1], "duo"))
                        constructing_n += 1
                        note_parts.append("建Duo")

            # 为前线 Duo 铺前线铜钻与弹药带
            if duos and constructing_n < 8:
                unfed_duos = [d for d in duos if not any(_belt_connected(world, _b_cells(dr), _b_cells(d)) for dr in drills_by_ore["copper"])]
                if unfed_duos:
                    td = unfed_duos[0]
                    near_cu = [dr for dr in drills_by_ore["copper"] if _manhattan((int(dr["x"]), int(dr["y"])), (int(td["x"]), int(td["y"]))) <= 18]
                    if not near_cu and _can_afford(budget, "mechanical-drill"):
                        fcu = _find_ore_spot(world, "copper", (int(td["x"]), int(td["y"])), 2, occ, reserved | bay_reserved | spine_reserved, min_ore=3, max_dist=14.0)
                        if fcu:
                            for c in _footprint(fcu[0], fcu[1], 2):
                                reserved.add(c)
                            _spend(budget, "mechanical-drill")
                            acts.append(actions.place(fcu[0], fcu[1], "mechanical-drill"))
                            constructing_n += 1
                    elif near_cu:
                        cd = min(near_cu, key=lambda dr: _manhattan((int(dr["x"]), int(dr["y"])), (int(td["x"]), int(td["y"]))))
                        haz = _belt_hazard_cells(world, _b_cells(cd) + _b_cells(td))
                        path, end_c = _bfs_belt(world, _b_cells(cd), _b_cells(td), occ | reserved | bay_reserved | spine_reserved, haz)
                        if path is not None and end_c is not None:
                            ba = _place_belt_path(path, end_c, budget, reserved)
                            if ba:
                                acts.extend(ba)
                                constructing_n += len(ba)

            # 5) 后期重炮 Salvo（钛+石墨充足时部署前线火力压制）
            if len(salvos) < 1 and len(surge_smelters) >= 1 and _can_afford(budget, "salvo", reserve={"titanium": 40, "graphite": 40}):
                sv_spot = _find_free_spot(world, (front_x - fwd * 1, cy), 2, occ, reserved | bay_reserved | spine_reserved, min_r=1, max_r=6, avoid_ore=True)
                if sv_spot:
                    for c in _footprint(sv_spot[0], sv_spot[1], 2):
                        reserved.add(c)
                    _spend(budget, "salvo")
                    acts.append(actions.place(sv_spot[0], sv_spot[1], "salvo"))
                    constructing_n += 1
                    note_parts.append("建Salvo重炮")
            elif salvos and drills_by_ore["copper"] and constructing_n < 8:
                sv = salvos[0]
                if not any(_belt_connected(world, _b_cells(dr), _b_cells(sv)) for dr in drills_by_ore["copper"]):
                    cd = min(drills_by_ore["copper"], key=lambda dr: _manhattan((int(dr["x"]), int(dr["y"])), (int(sv["x"]), int(sv["y"]))))
                    haz = _belt_hazard_cells(world, _b_cells(cd) + _b_cells(sv))
                    path, end_c = _bfs_belt(world, _b_cells(cd), _b_cells(sv), occ | reserved | bay_reserved | spine_reserved, haz)
                    if path is not None and end_c is not None:
                        ba = _place_belt_path(path, end_c, budget, reserved)
                        if ba:
                            acts.extend(ba)
                            constructing_n += len(ba)

        # ── I. 阶段八：工业军工与反击决胜（巨浪与矿业成型后造兵平推敌核）──────────
        if constructing_n < 8 and len(surge_smelters) >= 1 and len(factories) < 2:
            want_cfg = "dagger" if len(factories) == 0 else "nova"
            if _can_afford(budget, "ground-factory", reserve={"silicon": 60, "lead": 60}):
                fspot = _find_free_spot(world, (cx + fwd * 7, cy), 3, occ, reserved | bay_reserved | spine_reserved, min_r=3, max_r=11, avoid_ore=True)
                if fspot:
                    for c in _footprint(fspot[0], fspot[1], 3):
                        reserved.add(c)
                    _spend(budget, "ground-factory")
                    acts.append(actions.place(fspot[0], fspot[1], "ground-factory", rot=0 if fwd > 0 else 2, config=want_cfg))
                    constructing_n += 1
                    note_parts.append(f"建兵工厂({want_cfg})")

        # 用核心卸货器 + 钛带给兵工厂供料（硅 / 铅 / 钛）
        if factories and constructing_n < 8:
            b_at = {c: b for b in own_blds for c in _b_cells(b)}
            core_border = [
                nb for c in core_cells for nb in _ortho(*c)
                if nb not in core_cells and nb not in bay_reserved and nb not in spine_reserved
            ]
            # 去重保持顺序
            seen_cb: set[tuple[int, int]] = set()
            core_border = [p for p in core_border if not (p in seen_cb or seen_cb.add(p))]
            own_unloaders = [b for b in own_blds if b.get("block") == "unloader"]
            for fac in factories:
                fcfg = fac.get("config") or "dagger"
                needs = ("silicon", "lead", "titanium") if fcfg == "nova" else ("silicon", "lead")
                fcells = _b_cells(fac)
                for need_it in needs:
                    if constructing_n >= 8:
                        break
                    # 已有对应卸货器连到该工厂？
                    u_match = [
                        u for u in own_unloaders
                        if u.get("config") == need_it and (int(u["x"]), int(u["y"])) not in bay_reserved
                    ]
                    if any(_belt_connected(world, _b_cells(u), fcells) for u in u_match):
                        continue
                    if u_match:
                        u = u_match[0]
                        haz = _belt_hazard_cells(world, _b_cells(u) + fcells)
                        path, end_c = _bfs_belt(world, _b_cells(u), fcells, occ | reserved | bay_reserved | spine_reserved, haz)
                        if path is not None and end_c is not None:
                            ba = _place_belt_path(path, end_c, budget, reserved, prefer_titanium=True)
                            if ba:
                                acts.extend(ba)
                                constructing_n += len(ba)
                                break
                    elif _can_afford(budget, "unloader", reserve={"titanium": 20, "silicon": 30}):
                        free_cb = [p for p in core_border if p not in b_at and p not in occ and p not in reserved and world.buildable(*p)]
                        if free_cb:
                            ux, uy = min(free_cb, key=lambda p: _manhattan(p, (int(fac["x"]), int(fac["y"]))))
                            reserved.add((ux, uy))
                            _spend(budget, "unloader")
                            acts.append(actions.place(ux, uy, "unloader", config=need_it))
                            constructing_n += 1
                            break

        # ── J. 作战部队调度（护家拦截 + 满编集群反推敌核）──────────────────────────
        combat_units = [u for u in world.own(world.units) if u.get("type") in ("dagger", "nova", "crawler")]
        if combat_units and world.tick - mem.get("last_cmd_tick", -999) >= 60:
            mem["last_cmd_tick"] = world.tick
            enemies_u = world.enemy_units()
            enemies_b = world.enemy_buildings()
            # 1) 敌军逼近自家基地 → 全军回防拦截
            near_threats = [
                e for e in enemies_u
                if math.hypot(_entity_tile(e)[0] - cx, _entity_tile(e)[1] - cy) <= 26.0
            ]
            uids = [int(u["id"]) for u in combat_units]
            if near_threats:
                tgt = min(near_threats, key=lambda e: math.hypot(_entity_tile(e)[0] - cx, _entity_tile(e)[1] - cy))
                tx, ty = _entity_tile(tgt)
                acts.append(actions.command(uids, "attack", tx, ty))
            elif len(combat_units) >= 7:
                ec = _estimate_enemy_core(world, (cx, cy))
                if enemies_b:
                    tb = min(enemies_b, key=lambda b: math.hypot(int(b["x"]) - ec[0], int(b["y"]) - ec[1]))
                    acts.append(actions.command(uids, "attack", int(tb["x"]), int(tb["y"])))
                else:
                    acts.append(actions.command(uids, "attack", ec[0], ec[1]))
            else:
                acts.append(actions.command(uids, "move", front_x - fwd * 2, cy))

        # 更新战术状态播报
        ti_belts = len(_count_own(world, "titanium-conveyor"))
        pn_drills = len(_count_own(world, "pneumatic-drill"))
        la_drills = len(_count_own(world, "laser-drill"))
        surge_n = budget.get("surge-alloy", 0)
        thor_n = budget.get("thorium", 0)
        tag = " / ".join(note_parts[:2]) if note_parts else (
            f"巨浪量产(合金{surge_n} 钍{thor_n})" if surge_smelters else (
                f"激光采钍(钍{thor_n} 钛带{ti_belts})" if drills_by_ore["thorium"] else f"工业攀升(气动钻{pn_drills} 钛带{ti_belts})"
            )
        )
        mem["stage"] = "surge_prod" if surge_smelters else ("thorium" if drills_by_ore["thorium"] else "macro")
        mem["note"] = f"巨浪发育 · {tag} | 钻{pn_drills}气/{la_drills}激 钛带{ti_belts} 电{int(p_supply)}/{int(p_demand)}"
        return acts
