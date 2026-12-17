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
    "junction": {"copper": 2},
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


STRICT_HAZARD_BLOCKS = (
    "mechanical-drill", "pneumatic-drill", "laser-drill",
    "silicon-smelter", "surge-smelter", "graphite-press",
    "ground-factory", "unloader",
)
SOFT_HAZARD_BLOCKS = (
    "mechanical-drill", "pneumatic-drill", "laser-drill",
    "silicon-smelter", "surge-smelter", "graphite-press",
    "router", "distributor", "unloader",
)


def _build_tick_ctx(
    world,
    own_blds: list[dict] | None = None,
    bad_junc: set[tuple[int, int]] | None = None,
    rare_ore_cells: set[tuple[int, int]] | None = None,
) -> dict:
    """预计算单 tick 只读空间索引、防混料环与传送带集合，消除重复扫描。"""
    ob = own_blds if own_blds is not None else world.own(world.buildings)
    b_cells: dict[int, list[tuple[int, int]]] = {}
    b_at: dict[tuple[int, int], dict] = {}
    conv_rot: dict[tuple[int, int], int] = {}
    conv_done: dict[tuple[int, int], int] = {}
    conv_outs: set[tuple[int, int]] = set()
    belt_cells: set[tuple[int, int]] = set()
    strict_rings: list[tuple[set[tuple[int, int]], set[tuple[int, int]]]] = []
    haz_rings: list[tuple[set[tuple[int, int]], set[tuple[int, int]]]] = []
    for b in ob:
        bid = _bid(b)
        cells = _b_cells(b)
        b_cells[bid] = cells
        for c in cells:
            b_at[c] = b
        blk = b.get("block")
        if blk in (*CONVEYOR_TYPES, "router", "distributor", "junction"):
            belt_cells.update(cells)
        if blk in CONVEYOR_TYPES:
            pos = (int(b["x"]), int(b["y"]))
            rot = int(b.get("rot", 0)) & 3
            conv_rot[pos] = rot
            if not b.get("constructing"):
                conv_done[pos] = rot
            dx, dy = DIRS[rot]
            conv_outs.add((pos[0] + dx, pos[1] + dy))
        if blk in STRICT_HAZARD_BLOCKS or blk in SOFT_HAZARD_BLOCKS:
            cset = set(cells)
            rset = set(cells)
            for bx, by in cells:
                rset.update(_ortho(bx, by))
            if blk in STRICT_HAZARD_BLOCKS:
                strict_rings.append((cset, rset))
            if blk in SOFT_HAZARD_BLOCKS:
                haz_rings.append((cset, rset))
    crossable_base: set[tuple[int, int]] = set()
    for pos, rot in conv_done.items():
        dx, dy = DIRS[rot]
        if conv_done.get((pos[0] - dx, pos[1] - dy)) == rot and conv_done.get((pos[0] + dx, pos[1] + dy)) == rot:
            crossable_base.add(pos)
    if bad_junc:
        crossable_base -= bad_junc
    buildable_set: set[tuple[int, int]] = set()
    for pos, t in world.tiles.items():
        if not t or not t.get("visible"):
            continue
        if t.get("solid") is True or t.get("passable") is False or t.get("block") != "air" or t.get("deep"):
            continue
        if "water" in str(t.get("floor", "")):
            continue
        liq = str(t.get("liquid", ""))
        if liq and liq != "air":
            continue
        buildable_set.add(pos)
    return {
        "own_blds": ob,
        "b_cells": b_cells,
        "b_at": b_at,
        "conv_rot": conv_rot,
        "conv_done": conv_done,
        "conv_outs": conv_outs,
        "belt_cells": belt_cells,
        "rare_ore_cells": rare_ore_cells if rare_ore_cells is not None else set(),
        "strict_rings": strict_rings,
        "haz_rings": haz_rings,
        "crossable_base": crossable_base,
        "buildable_set": buildable_set,
        "route_fails": 0,
        "conn_cache": {},
    }


def _belt_strict_hazard(world, ignore_cells: list[tuple[int, int]] | None = None, ctx: dict | None = None) -> set[tuple[int, int]]:
    """绝不贴邻的防混料环：其它钻机/熔炉/压机/兵工厂/卸货器四周 1 格，防止串料堵线。"""
    ig = set(ignore_cells or ())
    s: set[tuple[int, int]] = set()
    if ctx is not None:
        for cset, rset in ctx["strict_rings"]:
            if ig and (cset & ig):
                continue
            s.update(rset)
        if ig:
            s -= ig
        return s
    for b in world.own(world.buildings):
        blk = b.get("block")
        if blk in STRICT_HAZARD_BLOCKS:
            cells = _b_cells(b)
            if ig and any(c in ig for c in cells):
                continue
            for bx, by in cells:
                s.add((bx, by))
                for nb in _ortho(bx, by):
                    if nb not in ig:
                        s.add(nb)
    return s


def _belt_hazard_cells(world, ignore_cells: list[tuple[int, int]] | None = None, ctx: dict | None = None) -> set[tuple[int, int]]:
    ig = set(ignore_cells or ())
    if ctx is not None:
        s: set[tuple[int, int]] = set(ctx["conv_outs"]) | ctx["rare_ore_cells"]
        if ig:
            s -= ig
        for cset, rset in ctx["haz_rings"]:
            if ig and (cset & ig):
                continue
            s.update(rset)
        return s
    s = set()
    for b in world.own(world.buildings):
        blk = b.get("block")
        cells = _b_cells(b)
        if blk in SOFT_HAZARD_BLOCKS:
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
    goal_conveyors: dict[tuple[int, int], int] | None = None,
    ctx: dict | None = None,
):
    goal_set = set(goals)
    starts_set = set(starts)
    hazard = (avoid - starts_set - goal_set) if avoid else set()
    gconv = goal_conveyors or {}
    bset = ctx["buildable_set"] if ctx is not None else None
    q = deque()
    parent: dict[tuple[int, int], tuple[int, int] | None] = {}
    for sx, sy in starts_set:
        for nx, ny in _ortho(sx, sy):
            if (nx, ny) in goal_set:
                if (nx, ny) in gconv:
                    dx_g, dy_g = DIRS[gconv[(nx, ny)] & 3]
                    if (nx + dx_g, ny + dy_g) == (sx, sy):
                        continue
                return [], (nx, ny)
            if (nx, ny) in blocked or (nx, ny) in hazard or (nx, ny) in starts_set or (nx, ny) in parent:
                continue
            if not ((nx, ny) in bset if bset is not None else world.buildable(nx, ny)):
                continue
            parent[(nx, ny)] = None
            q.append((nx, ny, 1))
    while q:
        x, y, dist = q.popleft()
        for nx, ny in _ortho(x, y):
            if (nx, ny) in goal_set:
                if (nx, ny) in gconv:
                    dx_g, dy_g = DIRS[gconv[(nx, ny)] & 3]
                    if (nx + dx_g, ny + dy_g) == (x, y):
                        continue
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
            if not ((nx, ny) in bset if bset is not None else world.buildable(nx, ny)):
                continue
            parent[(nx, ny)] = (x, y)
            q.append((nx, ny, dist + 1))
    return None, None


def _crossable_conveyors(world, exclude_cells: set[tuple[int, int]], ctx: dict | None = None) -> set[tuple[int, int]]:
    """找出可安全改为 junction 十字交叉的直线己方传送带格。"""
    if ctx is not None:
        return ctx["crossable_base"] - exclude_cells
    conv: dict[tuple[int, int], int] = {}
    for b in world.own(world.buildings):
        if b.get("block") in CONVEYOR_TYPES and not b.get("constructing"):
            pos = (int(b["x"]), int(b["y"]))
            conv[pos] = int(b.get("rot", 0)) & 3
    crossable: set[tuple[int, int]] = set()
    for pos, rot in conv.items():
        if pos in exclude_cells:
            continue
        dx, dy = DIRS[rot]
        prev_p = (pos[0] - dx, pos[1] - dy)
        next_p = (pos[0] + dx, pos[1] + dy)
        if conv.get(prev_p) == rot and conv.get(next_p) == rot:
            crossable.add(pos)
    return crossable


def _bfs_belt_junction(
    world,
    starts: list[tuple[int, int]],
    goals: list[tuple[int, int]],
    blocked: set[tuple[int, int]],
    crossable: set[tuple[int, int]],
    max_len: int = 60,
    goal_conveyors: dict[tuple[int, int], int] | None = None,
    max_cross: int = 2,
    ctx: dict | None = None,
):
    """当正常路径被已有直行传送带隔断时，允许通过 junction 十字立交桥跨过直线带（最多 max_cross 次）。"""
    if not crossable:
        return None, None, set()
    goal_set = set(goals)
    starts_set = set(starts)
    gconv = goal_conveyors or {}
    bset = ctx["buildable_set"] if ctx is not None else None
    if ctx is not None:
        conv_rot = ctx["conv_rot"]
    else:
        conv_rot = {}
        for b in world.own(world.buildings):
            if b.get("block") in CONVEYOR_TYPES:
                conv_rot[(int(b["x"]), int(b["y"]))] = int(b.get("rot", 0)) & 3

    q = deque()
    parent: dict[tuple[int, int, int], tuple[int, int, int] | None] = {}
    for sx, sy in starts_set:
        for nx, ny in _ortho(sx, sy):
            if (nx, ny) in goal_set:
                if (nx, ny) in gconv:
                    dx_g, dy_g = DIRS[gconv[(nx, ny)] & 3]
                    if (nx + dx_g, ny + dy_g) == (sx, sy):
                        continue
                return [], (nx, ny), set()
            if (nx, ny) in blocked or (nx, ny) in starts_set or (nx, ny, 0) in parent:
                continue
            if not ((nx, ny) in bset if bset is not None else world.buildable(nx, ny)):
                continue
            parent[(nx, ny, 0)] = None
            q.append((nx, ny, 1, 0))

    def _unwind(cur_st):
        path = []
        cur = cur_st
        while cur is not None:
            path.append((cur[0], cur[1]))
            cur = parent[cur]
        path.reverse()
        jset = {c for c in path if c in crossable}
        return path, jset

    def _already_on_path(cur_st, target_xy):
        cur = cur_st
        while cur is not None:
            if (cur[0], cur[1]) == target_xy:
                return True
            cur = parent[cur]
        return False

    while q:
        x, y, dist, crossed = q.popleft()
        for nx, ny in _ortho(x, y):
            if (nx, ny) in goal_set:
                if (nx, ny) in gconv:
                    dx_g, dy_g = DIRS[gconv[(nx, ny)] & 3]
                    if (nx + dx_g, ny + dy_g) == (x, y):
                        continue
                path, jset = _unwind((x, y, crossed))
                return path, (nx, ny), jset
            if dist >= max_len:
                continue
            if crossed < max_cross and (nx, ny) in crossable and (nx, ny) not in starts_set and (nx, ny) not in gconv:
                vx, vy = nx - x, ny - y
                dx_c, dy_c = DIRS[conv_rot[(nx, ny)]]
                if vx * dx_c + vy * dy_c != 0:
                    continue
                if crossed > 0 and _already_on_path((x, y, crossed), (nx, ny)):
                    continue
                nx2, ny2 = nx + vx, ny + vy
                nc = crossed + 1
                if (nx2, ny2) in goal_set:
                    if (nx2, ny2) in gconv:
                        dx_g, dy_g = DIRS[gconv[(nx2, ny2)] & 3]
                        if (nx2 + dx_g, ny2 + dy_g) == (nx, ny):
                            continue
                    path, jset = _unwind((x, y, crossed))
                    path.append((nx, ny))
                    jset.add((nx, ny))
                    return path, (nx2, ny2), jset
                if (nx2, ny2) not in blocked and (nx2, ny2) not in starts_set and (nx2, ny2, nc) not in parent and ((nx2, ny2) in bset if bset is not None else world.buildable(nx2, ny2)):
                    st_j = (nx, ny, nc)
                    st_2 = (nx2, ny2, nc)
                    parent[st_j] = (x, y, crossed)
                    parent[st_2] = st_j
                    q.append((nx2, ny2, dist + 2, nc))
                continue
            if (nx, ny) in blocked or (nx, ny) in starts_set or (nx, ny, crossed) in parent:
                continue
            if not ((nx, ny) in bset if bset is not None else world.buildable(nx, ny)):
                continue
            parent[(nx, ny, crossed)] = (x, y, crossed)
            q.append((nx, ny, dist + 1, crossed))
    return None, None, set()


def _belt_route(
    world,
    starts: list[tuple[int, int]],
    goals: list[tuple[int, int]],
    occ_block: set[tuple[int, int]],
    extra_block: set[tuple[int, int]],
    haz: set[tuple[int, int]] | None,
    max_len: int = 58,
    goal_conveyors: dict[tuple[int, int], int] | None = None,
    ctx: dict | None = None,
):
    """分层回退寻路：严格保持防混料环（strict_haz）与电/巨浪预留区（extra_block），仅按需放宽软避让。"""
    strict_haz = _belt_strict_hazard(world, list(starts) + list(goals), ctx=ctx)
    base_occ = occ_block | strict_haz | extra_block
    for blk, av in (
        (base_occ, haz),
        (base_occ, None),
    ):
        path, end_c = _bfs_belt(world, starts, goals, blk, av, max_len=max_len, goal_conveyors=goal_conveyors, ctx=ctx)
        if path is not None and end_c is not None:
            return path, end_c
    return None, None


def _belt_route_or_cross(
    world,
    starts: list[tuple[int, int]],
    goals: list[tuple[int, int]],
    occ_block: set[tuple[int, int]],
    extra_block: set[tuple[int, int]],
    haz: set[tuple[int, int]] | None,
    goal_conveyors: dict[tuple[int, int], int] | None = None,
    max_len: int = 58,
    ctx: dict | None = None,
):
    path, end_c = _belt_route(world, starts, goals, occ_block, extra_block, haz, max_len=max_len, goal_conveyors=goal_conveyors, ctx=ctx)
    if path is not None and end_c is not None:
        return path, end_c, set()
    if ctx is not None and ctx["route_fails"] >= 10:
        return None, None, set()
    strict_haz = _belt_strict_hazard(world, list(starts) + list(goals), ctx=ctx)
    excl = set(extra_block) | strict_haz
    if goal_conveyors:
        excl.update(goal_conveyors.keys())
    crossable = _crossable_conveyors(world, excl, ctx=ctx)
    p_j, e_j, j_set = _bfs_belt_junction(world, starts, goals, occ_block | strict_haz | extra_block, crossable, max_len=max(max_len, 60), goal_conveyors=goal_conveyors, ctx=ctx)
    if p_j is None and ctx is not None:
        ctx["route_fails"] += 1
    return p_j, e_j, j_set


def _core_trunk_conveyors(
    world,
    core_cells: list[tuple[int, int]],
    exclude_cells: set[tuple[int, int]],
    trunk_lanes: dict[tuple[int, int], str] | None = None,
    lane: str | None = None,
    ctx: dict | None = None,
) -> dict[tuple[int, int], int]:
    """反查已连通核心的己方传送带干道 {(x, y): rot}（穿透 junction 跨线立交反溯）；指定 lane 时只返回同通道干道以防铜/铅满仓连坐堵死稀有资源。"""
    core_set = set(core_cells)
    own_blds = ctx["own_blds"] if ctx is not None else world.own(world.buildings)
    conv_by_pos: dict[tuple[int, int], int] = {}
    junc_pos: set[tuple[int, int]] = set()
    for b in own_blds:
        blk = b.get("block")
        pos = (int(b["x"]), int(b["y"]))
        if pos in exclude_cells:
            continue
        if blk in CONVEYOR_TYPES:
            conv_by_pos[pos] = int(b.get("rot", 0)) & 3
        elif blk == "junction":
            junc_pos.add(pos)
    trunk: dict[tuple[int, int], int] = {}
    q = deque()

    def _seed_back(dst_pos: tuple[int, int]):
        for r_in, (dx, dy) in enumerate(DIRS):
            px, py = dst_pos[0] - dx, dst_pos[1] - dy
            steps = 0
            while (px, py) in junc_pos and steps < 8:
                px -= dx
                py -= dy
                steps += 1
            rot = conv_by_pos.get((px, py))
            if rot is not None and rot == r_in and (px, py) not in trunk:
                trunk[(px, py)] = rot
                q.append((px, py))

    for cc in core_set:
        _seed_back(cc)
    while q:
        cur = q.popleft()
        _seed_back(cur)
    if lane is not None and trunk_lanes is not None:
        return {pos: rot for pos, rot in trunk.items() if trunk_lanes.get(pos) == lane}
    return trunk


def _route_to_core(
    world,
    starts: list[tuple[int, int]],
    core_cells: list[tuple[int, int]],
    occ_block: set[tuple[int, int]],
    extra_block: set[tuple[int, int]],
    haz: set[tuple[int, int]] | None,
    lane_trunks: dict[tuple[int, int], int],
    free_core_border: int,
    allow_new_core_port: bool = True,
    max_len: int = 58,
    ctx: dict | None = None,
):
    """按物资通道分流直连核心或汇入同通道干道（铜/铅各自独立，稀有产物绝不与铜/铅混线）。"""
    if (allow_new_core_port and free_core_border > 3) or not lane_trunks:
        if free_core_border > 3 or not lane_trunks:
            path, end_c = _belt_route(world, starts, core_cells, occ_block, extra_block, haz, max_len=max_len, ctx=ctx)
            if path is not None and end_c is not None:
                return path, end_c, set()
    goals = list(lane_trunks.keys()) + (list(core_cells) if (free_core_border > 3 or not lane_trunks) else [])
    if not goals:
        goals = list(core_cells)
    return _belt_route_or_cross(world, starts, goals, occ_block, extra_block, haz, goal_conveyors=lane_trunks, max_len=max_len, ctx=ctx)


def _belt_connected(world, start_cells: list[tuple[int, int]], goal_cells: list[tuple[int, int]], ctx: dict | None = None) -> bool:
    if ctx is not None:
        ckey = (tuple(start_cells), tuple(goal_cells))
        cached = ctx["conn_cache"].get(ckey)
        if cached is not None:
            return cached
        b_at = ctx["b_at"]
    else:
        b_at = {}
        for b in world.own(world.buildings):
            for c in _b_cells(b):
                b_at[c] = b
    s_set = set(start_cells)
    g_set = set(goal_cells)
    for sx, sy in s_set:
        for nb in _ortho(sx, sy):
            if nb in g_set:
                if ctx is not None:
                    ctx["conn_cache"][(tuple(start_cells), tuple(goal_cells))] = True
                return True
    q = deque()
    seen: set[tuple[int, int, int, int]] = set()
    for sx, sy in s_set:
        for nb in _ortho(sx, sy):
            b = b_at.get(nb)
            if b and b.get("block") in (*CONVEYOR_TYPES, "router", "distributor", "junction"):
                state = (nb[0], nb[1], sx, sy) if b.get("block") == "junction" else (nb[0], nb[1], -1, -1)
                if state not in seen:
                    seen.add(state)
                    q.append(state)
    res = False
    while q:
        x, y, px, py = q.popleft()
        b = b_at.get((x, y))
        if not b:
            continue
        blk = b.get("block")
        if blk in CONVEYOR_TYPES:
            dx, dy = DIRS[int(b.get("rot", 0)) & 3]
            nbs = [(x + dx, y + dy)]
        elif blk == "junction" and px >= 0:
            nbs = [(x + (x - px), y + (y - py))]
        else:
            nbs = _ortho(x, y)
        for nx, ny in nbs:
            if (nx, ny) in g_set:
                res = True
                break
            nb = b_at.get((nx, ny))
            if nb and nb.get("block") in (*CONVEYOR_TYPES, "router", "distributor", "junction"):
                state = (nx, ny, x, y) if nb.get("block") == "junction" else (nx, ny, -1, -1)
                if state not in seen:
                    seen.add(state)
                    q.append(state)
        if res:
            break
    if ctx is not None:
        ctx["conn_cache"][(tuple(start_cells), tuple(goal_cells))] = res
    return res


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
    junction_cells: set[tuple[int, int]] | None = None,
) -> list[dict]:
    if not path:
        return []
    jset = junction_cells or set()
    normal_n = sum(1 for c in path if c not in jset)
    junc_n = len(jset)
    tmp = dict(budget)
    if junc_n > 0:
        if not _can_afford(tmp, "junction", junc_n):
            return []
        _spend(tmp, "junction", junc_n)
    blk = "titanium-conveyor" if (prefer_titanium and _can_afford(tmp, "titanium-conveyor", normal_n)) else _choose_belt_block(tmp, normal_n)
    if normal_n > 0 and not _can_afford(tmp, blk, normal_n):
        blk = "conveyor"
        if not _can_afford(tmp, blk, normal_n):
            return []
    if normal_n > 0:
        _spend(tmp, blk, normal_n)
    budget.clear()
    budget.update(tmp)
    acts = []
    for i, (bx, by) in enumerate(path):
        reserved.add((bx, by))
        if (bx, by) in jset:
            acts.append(actions.break_(bx, by))
            acts.append(actions.place(bx, by, "junction"))
        else:
            nxt = path[i + 1] if i + 1 < len(path) else end_cell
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
    belt_cells: set[tuple[int, int]] | None = None,
):
    drill_cells: set[tuple[int, int]] = set()
    for b in world.own(world.buildings):
        if b.get("block") in DRILL_TYPES:
            drill_cells.update(_b_cells(b))
    bcells = belt_cells or set()
    best = None
    best_key = None
    checked: set[tuple[int, int]] = set()
    for (x, y), t in world.tiles.items():
        if t.get("drop") != ore:
            continue
        if math.hypot(x - ref[0], y - ref[1]) > max_dist:
            continue
        for dy in range(sz):
            for dx in range(sz):
                ax, ay = x - dx, y - dy
                if (ax, ay) in checked:
                    continue
                checked.add((ax, ay))
                cells = _footprint(ax, ay, sz)
                if any(c in occ or c in reserved or not world.buildable(*c) for c in cells):
                    continue
                cnt = sum(1 for c in cells if (world.tile(*c) or {}).get("drop") == ore)
                if cnt < min_ore:
                    continue
                touches_belt = 1 if (bcells and any(nb in bcells for c in cells for nb in _ortho(*c))) else 0
                touches_drill = 1 if any(nb in drill_cells for c in cells for nb in _ortho(*c)) else 0
                d = math.hypot(ax + sz * 0.5 - ref[0], ay + sz * 0.5 - ref[1])
                key = (touches_belt, touches_drill, -cnt, d) if prefer_max_ore else (touches_belt, touches_drill * 4.5 + d - cnt * 2.2, -cnt)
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
        # 额外保护 (d=2, k=±2) 与 (d=0, k=-2) 不被建筑占满，防止卸货器串料，同时为常规线保留更多核心边位
        guard = [
            (cx + dx * 2 + px * (-2), cy + dy * 2 + py * (-2)),
            (cx + dx * 2 + px * 2, cy + dy * 2 + py * 2),
            (cx + px * (-2), cy + py * (-2)),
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
    前置分配路由器 `pre_entry` 汇入多路煤矿，再进中轴 `router -> belt -> router -> ...`（7 格），
    两侧最多挂接 8 台 `combustion-generator`（+480/s），完全零回流、零堵料。
    """
    best = None
    best_d = 1e9
    cx, cy = coal_ref
    for sy in range(cy - 10, cy + 11):
        for sx in range(cx - 10, cx + 11):
            for (dx, dy) in ((1, 0), (0, 1)):
                px, py = (0, 1) if dx != 0 else (1, 0)
                pre_entry = (sx - dx, sy - dy)
                spine = [(sx + dx * i, sy + dy * i) for i in range(7)]
                routers = [spine[0], spine[2], spine[4], spine[6]]
                links = [(spine[1], spine[2]), (spine[3], spine[4]), (spine[5], spine[6])]
                gens = []
                for rx, ry in routers:
                    gens.append((rx + px, ry + py))
                    gens.append((rx - px, ry - py))
                all_cells = [pre_entry] + spine + gens
                if any(c in occ or c in reserved or not world.buildable(*c) for c in all_cells):
                    continue
                # 不压在矿脉上（避免浪费可采矿格），且与煤矿保持至少 2.5 格距以防止 STRICT_HAZARD 封死 pre_entry 入口
                if any((world.tile(*c) or {}).get("drop") for c in all_cells):
                    continue
                intake_all = [(pre_entry[0] - dx, pre_entry[1] - dy), (pre_entry[0] + px, pre_entry[1] + py), (pre_entry[0] - px, pre_entry[1] - py)]
                intake_cells = [c for c in intake_all if c not in occ and c not in reserved and world.buildable(*c) and not (world.tile(*c) or {}).get("drop")]
                if len(intake_cells) < 2:
                    continue
                d_coal = math.hypot(pre_entry[0] - cx, pre_entry[1] - cy)
                d_core = math.hypot(spine[3][0] - core_pos[0], spine[3][1] - core_pos[1])
                if d_coal < 2.5 or d_coal > 15.0 or d_core > 25.0:
                    continue
                score = d_coal * 1.4 + d_core * 0.6
                if score < best_d:
                    best_d = score
                    best = {
                        "pre_entry": pre_entry,
                        "entry": spine[0],
                        "routers": routers,
                        "links": links,
                        "gens": gens,
                        "intake": set(intake_cells),
                        "dir": (dx, dy),
                        "reserved": set(all_cells + intake_cells),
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


POWER_BLOCK_NAMES = (
    "combustion-generator", "solar-panel", "power-node",
    "silicon-smelter", "surge-smelter", "laser-drill",
    "ground-factory", "mender", "arc",
)


def _power_sources(world) -> list[dict]:
    return [
        b for b in world.own(world.buildings)
        if b.get("block") in ("combustion-generator", "solar-panel", "power-node")
    ]


def _b_geom(b: dict) -> tuple[int, int, int]:
    sz = int(b.get("size") or BLOCK_SIZES.get(b.get("block", ""), 1))
    ax = int(b.get("anchorX", b["x"] - (sz - 1) // 2))
    ay = int(b.get("anchorY", b["y"] - (sz - 1) // 2))
    return ax, ay, sz


def _buildings_touch_geom(a: dict, b: dict) -> bool:
    ax, ay, asz = _b_geom(a)
    bx, by, bsz = _b_geom(b)
    if ax + asz == bx or bx + bsz == ax:
        return min(ay + asz, by + bsz) > max(ay, by)
    if ay + asz == by or by + bsz == ay:
        return min(ax + asz, bx + bsz) > max(ax, bx)
    return False


def _bid(b: dict) -> int:
    raw = b.get("id")
    if raw is not None:
        return int(raw)
    return int(b["x"]) * 10000 + int(b["y"])


def _power_graph_info(world) -> tuple[dict[int, set[int]], dict[int, int]]:
    """按原版规则重建电力连通图（邻接 + power-node <= 6.0+size/2 最多 10 连线，含在建节点）。"""
    p_list = [b for b in world.own(world.buildings) if b.get("block") in POWER_BLOCK_NAMES]
    adj: dict[int, set[int]] = {_bid(b): set() for b in p_list}
    node_links: dict[int, int] = {_bid(b): 0 for b in p_list}
    n_p = len(p_list)
    for i in range(n_p):
        bi = p_list[i]
        bid_i = _bid(bi)
        for j in range(i + 1, n_p):
            bj = p_list[j]
            bid_j = _bid(bj)
            if _buildings_touch_geom(bi, bj):
                adj[bid_i].add(bid_j)
                adj[bid_j].add(bid_i)
    for bi in p_list:
        if bi.get("block") != "power-node":
            continue
        bid_i = _bid(bi)
        ax_i, ay_i, sz_i = _b_geom(bi)
        cix, ciy = ax_i + sz_i * 0.5, ay_i + sz_i * 0.5
        cands = []
        for bj in p_list:
            bid_j = _bid(bj)
            if bid_j == bid_i or bid_j in adj[bid_i]:
                continue
            ax_j, ay_j, sz_j = _b_geom(bj)
            cjx, cjy = ax_j + sz_j * 0.5, ay_j + sz_j * 0.5
            d = math.hypot(cix - cjx, ciy - cjy)
            if d <= 6.0 + sz_j * 0.5:
                cands.append((d, bid_j, bj.get("block") == "power-node"))
        cands.sort(key=lambda x: x[0])
        for _, bid_j, j_is_node in cands:
            if node_links[bid_i] >= 10:
                break
            if j_is_node and node_links[bid_j] >= 10:
                continue
            adj[bid_i].add(bid_j)
            adj[bid_j].add(bid_i)
            node_links[bid_i] += 1
            if j_is_node:
                node_links[bid_j] += 1
    return adj, node_links


def _connected_component(adj: dict[int, set[int]], start_id: int) -> set[int]:
    if start_id not in adj:
        return set()
    seen = {start_id}
    q = deque([start_id])
    while q:
        cur = q.popleft()
        for nb in adj[cur]:
            if nb not in seen:
                seen.add(nb)
                q.append(nb)
    return seen


def _link_power(
    world,
    target_b: dict,
    occ: set[tuple[int, int]],
    reserved: set[tuple[int, int]],
    budget: dict[str, int],
    max_nodes: int = 4,
    extra_avoid: set[tuple[int, int]] | None = None,
) -> list[dict]:
    """用最短 power-node 链（原版 laserRange=6.0 + 目标半径）把 target_b 接入发电电网。"""
    if target_b.get("powered") or not _can_afford(budget, "power-node"):
        return []
    srcs = _power_sources(world)
    if not srcs:
        return []

    adj, node_links = _power_graph_info(world)
    tid = _bid(target_b)
    t_comp = _connected_component(adj, tid)
    gen_ids = {_bid(b) for b in srcs if b.get("block") in ("combustion-generator", "solar-panel")}

    # 若目标已与至少一台发电机/太阳能板连通（含在建节点），则无需再插电线杆
    if target_b.get("block") not in ("combustion-generator", "solar-panel"):
        if t_comp & gen_ids:
            return []
        pool = [
            s for s in srcs
            if (_connected_component(adj, _bid(s)) & gen_ids)
            and (s.get("block") != "power-node" or node_links.get(_bid(s), 0) < 9)
        ] or [s for s in srcs if s.get("block") != "power-node" or node_links.get(_bid(s), 0) < 9]
    else:
        # 发电单元若未接入其它发电机/最大电网，只向其它连通分量搭桥
        pool = [
            s for s in srcs
            if _bid(s) not in t_comp
            and (s.get("block") != "power-node" or node_links.get(_bid(s), 0) < 9)
        ]
        if not pool:
            return []

    ax_t, ay_t, tsz = _b_geom(target_b)
    tcx, tcy = ax_t + tsz * 0.5, ay_t + tsz * 0.5
    best_src = min(
        pool,
        key=lambda s: math.hypot(
            _b_geom(s)[0] + _b_geom(s)[2] * 0.5 - tcx,
            _b_geom(s)[1] + _b_geom(s)[2] * 0.5 - tcy,
        ),
    )
    ax_s, ay_s, ssz = _b_geom(best_src)
    scx, scy = ax_s + ssz * 0.5, ay_s + ssz * 0.5
    dist = math.hypot(tcx - scx, tcy - scy)
    # 若最近的已有发电网 power-node 已经在激光范围内（< 10 连线），引擎下帧即自动连通
    if (
        best_src.get("block") == "power-node"
        and node_links.get(_bid(best_src), 0) < 9
        and dist <= 5.8 + tsz * 0.5
    ):
        return []

    # 避免把 power-node 堵在熔炉/核心/工厂正旁边的物料出入口上
    tight_cells: set[tuple[int, int]] = set(extra_avoid or ())
    for ob in world.own(world.buildings):
        if ob.get("block") in ("silicon-smelter", "surge-smelter", "graphite-press", "ground-factory", "unloader", "core-shard", "core-foundation", "core-nucleus"):
            for cx0, cy0 in _b_cells(ob):
                for nb in _ortho(cx0, cy0):
                    tight_cells.add(nb)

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
        for ry in range(iy - 3, iy + 4):
            for rx in range(ix - 3, ix + 4):
                if (rx, ry) in occ or (rx, ry) in reserved or (extra_avoid and (rx, ry) in extra_avoid) or not world.buildable(rx, ry):
                    continue
                d_prev = math.hypot(rx + 0.5 - cur_x, ry + 0.5 - cur_y)
                if d_prev > 5.8:
                    continue
                d_dst = math.hypot(rx + 0.5 - tcx, ry + 0.5 - tcy)
                penalty = 6.0 if (rx, ry) in tight_cells else 0.0
                if d_dst + penalty < best_score:
                    best_score = d_dst + penalty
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


def _find_free_spot(
    world,
    ref: tuple[int, int],
    sz: int,
    occ: set[tuple[int, int]],
    reserved: set[tuple[int, int]],
    min_r: int = 2,
    max_r: int = 12,
    avoid_ore: bool = True,
    min_free_adj: int = 0,
    belt_cells: set[tuple[int, int]] | None = None,
):
    rx, ry = ref
    bcells = belt_cells or set()
    best = None
    best_key = None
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
            cell_set = set(cells)
            adj_cells = {
                nb for c in cells for nb in _ortho(*c)
                if nb not in cell_set and nb not in occ and nb not in reserved and world.buildable(*nb)
            }
            if len(adj_cells) < min_free_adj:
                continue
            touches_belt = 1 if (bcells and any(nb in bcells for c in cells for nb in _ortho(*c))) else 0
            key = (touches_belt, d - len(adj_cells) * 0.35, -len(adj_cells))
            if best_key is None or key < best_key:
                best_key = key
                best = (ax, ay)
    return best


def _find_si_spot(
    world,
    core_pos: tuple[int, int],
    sand_drills: list[dict],
    coal_drills: list[dict],
    occ: set[tuple[int, int]],
    reserved: set[tuple[int, int]],
    bay_reserved: set[tuple[int, int]],
    spine_reserved: set[tuple[int, int]],
    ctx: dict,
):
    """寻找 2×2 硅厂选址并预验证沙线与煤线均可连通，防止建入无煤死角。"""
    if not sand_drills or not coal_drills:
        return None
    cx, cy = core_pos
    sand_ref = (int(sand_drills[0]["x"]), int(sand_drills[0]["y"]))
    coal_ref = (int(coal_drills[0]["x"]), int(coal_drills[0]["y"]))
    all_blk = occ | reserved | bay_reserved | spine_reserved
    bcells = ctx["belt_cells"]
    bset = ctx["buildable_set"]
    cands: list[tuple[tuple, int, int]] = []
    for ay in range(cy - 14, cy + 15):
        for ax in range(cx - 14, cx + 15):
            d_core = math.hypot(ax + 1.0 - cx, ay + 1.0 - cy)
            if d_core < 2.0 or d_core > 14.0:
                continue
            cells = _footprint(ax, ay, 2)
            if any(c in all_blk or c not in bset or (world.tile(*c) or {}).get("drop") for c in cells):
                continue
            cell_set = set(cells)
            adj = [
                nb for c in cells for nb in _ortho(*c)
                if nb not in cell_set and nb not in all_blk and nb in bset
            ]
            if len(adj) < 4:
                continue
            touches_belt = 1 if (bcells and any(nb in bcells for c in cells for nb in _ortho(*c))) else 0
            d_sand = math.hypot(ax + 1.0 - sand_ref[0], ay + 1.0 - sand_ref[1])
            d_coal = math.hypot(ax + 1.0 - coal_ref[0], ay + 1.0 - coal_ref[1])
            score = (touches_belt, d_sand + d_coal + 0.4 * d_core - len(adj) * 0.4)
            cands.append((score, ax, ay))
    if not cands:
        return None
    cands.sort(key=lambda item: item[0])
    chosen: list[tuple[int, int]] = []
    for _, ax, ay in cands:
        if all(abs(ax - px) >= 2 or abs(ay - py) >= 2 for px, py in chosen):
            chosen.append((ax, ay))
            if len(chosen) >= 8:
                break
    s_top = sorted(sand_drills, key=lambda d: math.hypot(int(d["x"]) - cx, int(d["y"]) - cy))[:2]
    c_top = sorted(coal_drills, key=lambda d: math.hypot(int(d["x"]) - cx, int(d["y"]) - cy))[:3]
    b_map = ctx["b_cells"]
    saved_fails = ctx["route_fails"]
    try:
        for ax, ay in chosen:
            sc = _footprint(ax, ay, 2)
            ok_s = False
            for sd in s_top:
                sdc = b_map.get(_bid(sd)) or _b_cells(sd)
                haz = _belt_hazard_cells(world, sdc + sc, ctx=ctx)
                ctx["route_fails"] = 0
                p, e, _ = _belt_route_or_cross(world, sdc, sc, occ | reserved | bay_reserved, spine_reserved, haz, max_len=64, ctx=ctx)
                if p is not None and e is not None:
                    ok_s = True
                    break
            if not ok_s:
                continue
            ok_c = False
            for cd in c_top:
                cdc = b_map.get(_bid(cd)) or _b_cells(cd)
                haz = _belt_hazard_cells(world, cdc + sc, ctx=ctx)
                ctx["route_fails"] = 0
                p, e, _ = _belt_route_or_cross(world, cdc, sc, occ | reserved | bay_reserved, spine_reserved, haz, max_len=64, ctx=ctx)
                if p is not None and e is not None:
                    ok_c = True
                    break
            if ok_c:
                return (ax, ay)
    finally:
        ctx["route_fails"] = saved_fails
    return chosen[0]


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

        # 扫描煤矿与稀有矿脉，并锁定燃煤发电矩阵（供电不足时自动规划第 2 座）
        coal_tiles: list[tuple[int, int]] = []
        rare_ore_cells: set[tuple[int, int]] = set()
        for pos, t in world.tiles.items():
            d_ore = t.get("drop")
            if d_ore == "coal":
                coal_tiles.append(pos)
            elif d_ore in ("titanium", "thorium"):
                rare_ore_cells.add(pos)
        if "power_spine" not in mem and coal_tiles:
            coal_near = min(coal_tiles, key=lambda p: _manhattan(p, (cx, cy)))
            spine = _plan_power_spine(world, coal_near, (cx, cy), occ, bay_reserved)
            if spine:
                mem["power_spine"] = spine
        power_spine = mem.get("power_spine")
        power_spine_2 = mem.get("power_spine_2")
        spine_reserved = (set(power_spine["reserved"]) if power_spine else set()) | (
            set(power_spine_2["reserved"]) if power_spine_2 else set()
        )

        # 建造队列节流（资源充裕时适当放宽队列上限，减少空闲等待）
        own_blds = world.own(world.buildings)
        bad_junc_map: dict[tuple[int, int], int] = mem.setdefault("bad_junc", {})
        bad_junc_active = {p for p, until in bad_junc_map.items() if world.tick < until}
        ctx = _build_tick_ctx(world, own_blds, bad_junc=bad_junc_active, rare_ore_cells=rare_ore_cells)
        b_cells_map = ctx["b_cells"]
        b_at_all = ctx["b_at"]
        constructing_n = sum(1 for b in own_blds if b.get("constructing"))
        q_cap = 10 if (budget.get("copper", 0) >= 120 and budget.get("lead", 0) >= 80) else 8
        n_own = len(own_blds)
        route_fail: dict[str, tuple[int, int, int]] = mem.setdefault("route_fail", {})

        def _is_throttled(rkey: str) -> bool:
            st = route_fail.get(rkey)
            return st is not None and st[1] == n_own and st[2] == constructing_n and (world.tick - st[0]) < 150

        def _mark_fail(rkey: str):
            route_fail[rkey] = (world.tick, n_own, constructing_n)

        def _clear_fail(rkey: str):
            if rkey in route_fail:
                route_fail.pop(rkey, None)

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

        # 动态规划第 2 座燃煤发电矩阵（单座接近满编或被地形/管线挡位导致供电不足时立即补开第 2 座）
        sp1_blocked = bool(power_spine) and any(gc in occ and gc not in b_at_all for gc in power_spine["gens"])
        if power_spine and power_spine_2 is None and coal_tiles and p_supply < p_demand + 80 and (len(gens) >= 4 or sp1_blocked):
            coal_far = max(
                coal_tiles,
                key=lambda p: _manhattan(p, power_spine["pre_entry"]) - _manhattan(p, (cx, cy)) * 0.4,
            )
            spine2 = _plan_power_spine(world, coal_far, (cx, cy), occ, bay_reserved | spine_reserved)
            if spine2:
                mem["power_spine_2"] = spine2
                power_spine_2 = spine2
                spine_reserved |= set(spine2["reserved"])

        # ── 实时瓶颈检测与自愈计数（识别缺煤/缺沙/缺料停产建筑）────────────────
        prev_tick = mem.get("_prev_tick", world.tick)
        dt_ticks = max(1, world.tick - prev_tick)
        mem["_prev_tick"] = world.tick
        stall_ticks: dict[str, int] = mem.setdefault("stall_ticks", {})
        starved_si_coal: list[dict] = []
        starved_si_sand: list[dict] = []
        starved_gp_coal: list[dict] = []
        for sm in si_smelters:
            if sm.get("constructing"):
                continue
            bid = _bid(sm)
            it = sm.get("items") or {}
            kc, ks = f"si_c_{bid}", f"si_s_{bid}"
            if it.get("sand", 0) >= 4 and it.get("coal", 0) == 0:
                stall_ticks[kc] = stall_ticks.get(kc, 0) + dt_ticks
            else:
                stall_ticks[kc] = 0
            if it.get("coal", 0) >= 4 and it.get("sand", 0) == 0:
                stall_ticks[ks] = stall_ticks.get(ks, 0) + dt_ticks
            else:
                stall_ticks[ks] = 0
            if stall_ticks[kc] >= 420:
                starved_si_coal.append(sm)
            if stall_ticks[ks] >= 420:
                starved_si_sand.append(sm)
        for gp in gp_presses:
            if gp.get("constructing"):
                continue
            bid = _bid(gp)
            it = gp.get("items") or {}
            kg = f"gp_c_{bid}"
            if it.get("coal", 0) == 0:
                stall_ticks[kg] = stall_ticks.get(kg, 0) + dt_ticks
            else:
                stall_ticks[kg] = 0
            if stall_ticks[kg] >= 420:
                starved_gp_coal.append(gp)

        note_parts: list[str] = []
        trunk_lanes: dict[tuple[int, int], str] = mem.setdefault("trunk_lanes", {})
        all_trunks = _core_trunk_conveyors(world, core_cells, bay_reserved | spine_reserved, ctx=ctx)
        copper_trunks = {p: r for p, r in all_trunks.items() if trunk_lanes.get(p) == "copper"}
        lead_trunks = {p: r for p, r in all_trunks.items() if trunk_lanes.get(p) == "lead"}
        rare_trunks = {p: r for p, r in all_trunks.items() if trunk_lanes.get(p) == "rare"}
        core_border_all = [
            nb for c in core_cells for nb in _ortho(*c)
            if nb not in core_cells and nb not in bay_reserved and nb not in spine_reserved
        ]
        seen_cba: set[tuple[int, int]] = set()
        core_border_all = [p for p in core_border_all if not (p in seen_cba or seen_cba.add(p))]
        free_core_border = sum(
            1 for p in core_border_all
            if p not in occ and p not in reserved and world.buildable(*p)
        )

        # ── 0. 实时阻塞 / 混料 / 死锁立交 / 煤电过载自愈机制 ──────────────────────
        jam_state: dict = mem.setdefault("jam_state", {})
        rebridge_q: list[tuple[tuple[int, int], int]] = mem.setdefault("rebridge", [])
        # Rule C: 优先修复被破除的直行主干道空缺
        if rebridge_q:
            keep_rb: list[tuple[tuple[int, int], int]] = []
            for rpos, rrot in rebridge_q:
                if rpos in b_at_all:
                    continue
                if rpos not in reserved and world.buildable(*rpos) and constructing_n < q_cap + 2:
                    rblk = "titanium-conveyor" if _can_afford(budget, "titanium-conveyor") else "conveyor"
                    if _can_afford(budget, rblk):
                        reserved.add(rpos)
                        _spend(budget, rblk)
                        acts.append(actions.place(rpos[0], rpos[1], rblk, rot=rrot))
                        constructing_n += 1
                        note_parts.append("重连主干带")
                        continue
                keep_rb.append((rpos, rrot))
            rebridge_q[:] = keep_rb[-8:]

        if world.tick - mem.get("repair_scan_t", -999) >= 30:
            rep_dt = max(1, world.tick - mem.get("repair_scan_t", world.tick))
            mem["repair_scan_t"] = world.tick
            broken_now = 0
            # Rule A: 清理向用料建筑/混合带堵死的异物传送带
            for b in own_blds:
                if broken_now >= 2 or b.get("constructing"):
                    break
                blk = b.get("block")
                if blk in CONVEYOR_TYPES:
                    pos = (int(b["x"]), int(b["y"]))
                    it = b.get("items") or {}
                    tot = sum(it.values())
                    if len(it) >= 2 and tot >= 3:
                        sig = tuple(sorted(it.items()))
                        if jam_state.get(("mix_sig", pos)) == sig:
                            jam_state[("mix_t", pos)] = jam_state.get(("mix_t", pos), 0) + rep_dt
                        else:
                            jam_state[("mix_sig", pos)] = sig
                            jam_state[("mix_t", pos)] = 0
                        if jam_state[("mix_t", pos)] >= 180 and pos not in reserved and pos not in bay_reserved:
                            acts.append(actions.break_(pos[0], pos[1]))
                            reserved.add(pos)
                            jam_state[("mix_t", pos)] = 0
                            broken_now += 1
                            note_parts.append("清混料堵带")
                    else:
                        jam_state[("mix_t", pos)] = 0
                    continue
                accepted = None
                if blk == "silicon-smelter":
                    accepted = ("coal", "sand")
                elif blk == "graphite-press" or blk == "combustion-generator":
                    accepted = ("coal",)
                elif blk == "mender":
                    accepted = ("silicon",)
                elif blk == "duo":
                    accepted = ("copper", "graphite", "silicon")
                elif blk == "salvo":
                    accepted = ("copper", "graphite", "thorium", "silicon")
                elif blk == "ground-factory":
                    fcfg = b.get("config") or "dagger"
                    accepted = ("silicon", "lead", "titanium") if fcfg == "nova" else (("silicon", "coal") if fcfg == "crawler" else ("silicon", "lead"))
                if accepted is None:
                    continue
                bcells_c = set(b_cells_map.get(_bid(b)) or _b_cells(b))
                for cx0, cy0 in bcells_c:
                    for nb in _ortho(cx0, cy0):
                        if nb in bcells_c or nb in bay_reserved or nb in reserved:
                            continue
                        nbb = b_at_all.get(nb)
                        if not nbb or nbb.get("constructing"):
                            continue
                        nblk = nbb.get("block")
                        if nblk in CONVEYOR_TYPES:
                            dx, dy = DIRS[int(nbb.get("rot", 0)) & 3]
                            if (nb[0] + dx, nb[1] + dy) not in bcells_c:
                                continue
                        elif nblk not in ("router", "junction"):
                            continue
                        nit = nbb.get("items") or {}
                        if any(k not in accepted for k in nit):
                            jam_state[("bi_t", nb)] = jam_state.get(("bi_t", nb), 0) + rep_dt
                            if jam_state[("bi_t", nb)] >= 90 and broken_now < 2:
                                acts.append(actions.break_(nb[0], nb[1]))
                                reserved.add(nb)
                                jam_state[("bi_t", nb)] = 0
                                broken_now += 1
                                note_parts.append("清异物堵口")
                                # 上游紧邻同样混料的带格一并清掉，加速恢复
                                for px0, py0 in _ortho(*nb):
                                    if broken_now >= 2 or (px0, py0) in reserved or (px0, py0) in bay_reserved:
                                        continue
                                    pb = b_at_all.get((px0, py0))
                                    if pb and pb.get("block") in CONVEYOR_TYPES:
                                        dxp, dyp = DIRS[int(pb.get("rot", 0)) & 3]
                                        if (px0 + dxp, py0 + dyp) == nb and any(k not in accepted for k in (pb.get("items") or {})):
                                            acts.append(actions.break_(px0, py0))
                                            reserved.add((px0, py0))
                                            broken_now += 1
                                            break
                                break
                        else:
                            jam_state[("bi_t", nb)] = 0

            # Rule B: 破除长期高满载死锁的 single-FIFO junction 并重桥接通干道
            for b in own_blds:
                if broken_now >= 2 or b.get("constructing") or b.get("block") != "junction":
                    continue
                pos = (int(b["x"]), int(b["y"]))
                if pos in bay_reserved or pos in reserved:
                    continue
                it = b.get("items") or {}
                tot = sum(it.values())
                if tot >= 10:
                    sig = tuple(sorted(it.items()))
                    if jam_state.get(("j_sig", pos)) == sig:
                        jam_state[("j_t", pos)] = jam_state.get(("j_t", pos), 0) + rep_dt
                    else:
                        jam_state[("j_sig", pos)] = sig
                        jam_state[("j_t", pos)] = 0
                    if jam_state[("j_t", pos)] >= 270:
                        best_rb = None
                        best_prio = -1
                        for r_idx, (dx, dy) in enumerate(DIRS):
                            p_prev = b_at_all.get((pos[0] - dx, pos[1] - dy))
                            p_next = b_at_all.get((pos[0] + dx, pos[1] + dy))
                            if (
                                p_prev and p_next
                                and p_prev.get("block") in CONVEYOR_TYPES and p_next.get("block") in CONVEYOR_TYPES
                                and (int(p_prev.get("rot", 0)) & 3) == r_idx
                                and (int(p_next.get("rot", 0)) & 3) == r_idx
                            ):
                                nxt_pos = (pos[0] + dx, pos[1] + dy)
                                pr = 2 if nxt_pos in all_trunks else 1
                                if pr > best_prio:
                                    best_prio = pr
                                    best_rb = r_idx
                        acts.append(actions.break_(pos[0], pos[1]))
                        reserved.add(pos)
                        bad_junc_map[pos] = world.tick + 900
                        jam_state[("j_t", pos)] = 0
                        broken_now += 1
                        if best_rb is not None:
                            rebridge_q.append((pos, best_rb))
                        note_parts.append("破死锁立交")
                else:
                    jam_state[("j_t", pos)] = 0

            # Rule D: 燃煤电网持续缺煤低负荷 -> 自动拆除最远多余发电机稳住电网
            comp_gens = [g for g in gens if not g.get("constructing")]
            act_gens = sum(1 for g in comp_gens if g.get("powered"))
            if len(comp_gens) >= 3 and act_gens * 2 < len(comp_gens):
                mem["pwr_starve_t"] = mem.get("pwr_starve_t", 0) + rep_dt
            else:
                mem["pwr_starve_t"] = 0
            if mem.get("pwr_starve_t", 0) >= 480 and len(comp_gens) > 2 and world.tick - mem.get("last_gen_trim", -999) >= 360:
                trim_g = None
                if power_spine:
                    for gc in reversed(power_spine["gens"]):
                        gb = b_at_all.get(gc)
                        if gb and gb.get("block") == "combustion-generator" and not gb.get("constructing") and not gb.get("powered"):
                            trim_g = gc
                            break
                if trim_g is None:
                    unpwred = [g for g in comp_gens if not g.get("powered")]
                    if unpwred:
                        ug = max(unpwred, key=lambda g: _manhattan((int(g["x"]), int(g["y"])), power_spine["pre_entry"] if power_spine else (cx, cy)))
                        trim_g = (int(ug["x"]), int(ug["y"]))
                if trim_g and trim_g not in reserved:
                    acts.append(actions.break_(trim_g[0], trim_g[1]))
                    reserved.add(trim_g)
                    mem["pwr_starve_t"] = 0
                    mem["last_gen_trim"] = world.tick
                    note_parts.append("减载稳电")

            # Rule E: 硅厂长期缺煤/缺沙停产（>= 20s）→ 自动拆除迁址到可双路连通的位置
            if broken_now < 2 and budget.get("copper", 0) >= 40 and budget.get("lead", 0) >= 35 and world.tick - mem.get("last_si_reloc", -999) >= 600:
                for sm in si_smelters:
                    if sm.get("constructing"):
                        continue
                    sbid = _bid(sm)
                    if stall_ticks.get(f"si_c_{sbid}", 0) >= 1200 or stall_ticks.get(f"si_s_{sbid}", 0) >= 1200:
                        spos = (int(sm["x"]), int(sm["y"]))
                        if spos not in reserved and spos not in bay_reserved:
                            acts.append(actions.break_(spos[0], spos[1]))
                            for c in (b_cells_map.get(sbid) or _b_cells(sm)):
                                reserved.add(c)
                            stall_ticks[f"si_c_{sbid}"] = 0
                            stall_ticks[f"si_s_{sbid}"] = 0
                            mem["last_si_reloc"] = world.tick
                            broken_now += 1
                            note_parts.append("迁址硅厂")
                            break

        # ── A. 电网维护：优先为所有未连通发电机电网的关键工业/激光钻/熔炉/防线补接 power-node ──
        if constructing_n < q_cap + 2:
            power_targets = [
                b for b in own_blds
                if not b.get("constructing")
                and b.get("block") in ("surge-smelter", "laser-drill", "silicon-smelter", "ground-factory", "mender", "arc")
                and not b.get("powered")
            ]
            # 优先处理大消费建筑，同时确保发电机自身彼此并网
            for tb in power_targets[:3]:
                ln_acts = _link_power(world, tb, occ, reserved, budget, max_nodes=4, extra_avoid=bay_reserved | spine_reserved)
                if ln_acts:
                    acts.extend(ln_acts)
                    constructing_n += len(ln_acts)
                    break
            if constructing_n < q_cap + 2 and len(gens) + len(solars) >= 2:
                adj_p, _ = _power_graph_info(world)
                all_p_srcs = gens + solars
                main_seed = max(all_p_srcs, key=lambda g: len(_connected_component(adj_p, _bid(g))))
                main_comp = _connected_component(adj_p, _bid(main_seed))
                for gb in all_p_srcs:
                    if _bid(gb) not in main_comp and not gb.get("constructing"):
                        ln_acts = _link_power(world, gb, occ, reserved, budget, max_nodes=3, extra_avoid=bay_reserved | spine_reserved)
                        if ln_acts:
                            acts.extend(ln_acts)
                            constructing_n += len(ln_acts)
                            break

        # ── B. 阶段一：铜 / 铅基础高产钻机与分流干道入核 ─────────────────────────
        if constructing_n < q_cap:
            cu_target = 4 if len(gp_presses) >= 1 else 3
            pb_target = 3 if len(gp_presses) >= 1 else 2
            for ore_name, target_cnt, lane_trunks in (
                ("copper", cu_target, copper_trunks),
                ("lead", pb_target, lead_trunks),
            ):
                cur_drills = drills_by_ore[ore_name]
                # 1) 优先把已有但未接通核心的钻机连上同通道带（绝不混入稀有产物通道）
                for db in cur_drills:
                    dc = b_cells_map.get(_bid(db)) or _b_cells(db)
                    if not _belt_connected(world, dc, core_cells, ctx=ctx):
                        rk = f"ore_{ore_name}_{_bid(db)}"
                        if _is_throttled(rk):
                            continue
                        haz = _belt_hazard_cells(world, dc + core_cells, ctx=ctx)
                        allow_new = (not lane_trunks) and (free_core_border > 3)
                        path, end_c, jset = _route_to_core(
                            world, dc, core_cells, occ | reserved | bay_reserved,
                            spine_reserved, haz, lane_trunks, free_core_border, allow_new_core_port=allow_new, ctx=ctx,
                        )
                        if path is not None and end_c is not None:
                            ba = _place_belt_path(path, end_c, budget, reserved, junction_cells=jset)
                            if ba:
                                _clear_fail(rk)
                                for c in path:
                                    if c not in jset:
                                        trunk_lanes[c] = ore_name
                                acts.extend(ba)
                                constructing_n += len(ba)
                                note_parts.append(f"连{ore_name}带")
                                break
                        else:
                            _mark_fail(rk)
                # 2) 补齐钻机数量（石墨充足直接建气动钻，否则建机械钻稍后原地升级）
                if len(cur_drills) < target_cnt and constructing_n < q_cap:
                    dblk = "pneumatic-drill" if _can_afford(budget, "pneumatic-drill") and budget.get("graphite", 0) >= 14 else "mechanical-drill"
                    if _can_afford(budget, dblk):
                        spot = _find_ore_spot(world, ore_name, (cx, cy), 2, occ, reserved | bay_reserved | spine_reserved, min_ore=3, max_dist=26.0, belt_cells=ctx["belt_cells"])
                        if spot:
                            ax, ay, _ = spot
                            for c in _footprint(ax, ay, 2):
                                reserved.add(c)
                            _spend(budget, dblk)
                            acts.append(actions.place(ax, ay, dblk))
                            constructing_n += 1
                            note_parts.append(f"建{ore_name}钻")

        # ── C. 阶段二：煤矿 + 可扩展燃煤电网（先喂煤防断电） + 石墨压块机 + 硅冶炼集群与自愈 ──
        if constructing_n < q_cap and len(drills_by_ore["copper"]) >= 1:
            # 1) 煤钻（随产线/发电/缺煤告警动态扩至 8 台）
            coal_target = 3
            if len(gp_presses) >= 1 or len(si_smelters) >= 1:
                coal_target = 5
            if len(gens) >= 4 or len(si_smelters) >= 2:
                coal_target = 6
            if len(gens) >= 6 or len(si_smelters) >= 3 or starved_si_coal or starved_gp_coal:
                coal_target = 8
            if len(drills_by_ore["coal"]) < coal_target:
                dblk = "pneumatic-drill" if _can_afford(budget, "pneumatic-drill") and budget.get("graphite", 0) >= 14 else "mechanical-drill"
                if _can_afford(budget, dblk):
                    spot = _find_ore_spot(world, "coal", (cx, cy), 2, occ, reserved | bay_reserved | spine_reserved, min_ore=3, max_dist=30.0, belt_cells=ctx["belt_cells"])
                    if spot is None:
                        spot = _find_ore_spot(world, "coal", (cx, cy), 2, occ, reserved | bay_reserved | spine_reserved, min_ore=2, max_dist=32.0, belt_cells=ctx["belt_cells"])
                    if spot:
                        ax, ay, _ = spot
                        for c in _footprint(ax, ay, 2):
                            reserved.add(c)
                        _spend(budget, dblk)
                        acts.append(actions.place(ax, ay, dblk))
                        constructing_n += 1
                        note_parts.append("建煤钻")

            # 2) 可扩展燃煤发电矩阵（优先供煤并按实际接煤产能封顶，杜绝超建断电）
            need_total_gens = max(2, math.ceil((p_demand + 65.0 - len(solars) * 6.0) / 60.0))
            want_gens = min(8, need_total_gens)
            if (len(gp_presses) >= 1 and len(si_smelters) >= 1) or p_demand >= 60:
                want_gens = max(want_gens, 4)

            gen_reserve = {"copper": 75, "lead": 30} if (len(gp_presses) == 0 and len(gens) >= 2) else None
            b_at = b_at_all

            def _build_power_spine(sp_obj: dict, target_n: int, tag_name: str):
                nonlocal constructing_n
                if not sp_obj or target_n <= 0 or constructing_n >= q_cap:
                    return
                pre_entry = sp_obj["pre_entry"]
                entry = sp_obj["entry"]
                if pre_entry not in b_at and pre_entry not in reserved and world.buildable(*pre_entry) and _can_afford(budget, "router"):
                    reserved.add(pre_entry)
                    _spend(budget, "router")
                    acts.append(actions.place(pre_entry[0], pre_entry[1], "router"))
                    constructing_n += 1
                sp_gens_cur = sum(1 for gc in sp_obj["gens"] if gc in b_at)
                coal_sorted = sorted(drills_by_ore["coal"], key=lambda d: _manhattan((int(d["x"]), int(d["y"])), pre_entry))
                feed_targets = [pre_entry] if pre_entry in b_at else ([entry] if entry in b_at else [])
                ft = feed_targets[0] if feed_targets else None
                sp_coal_cap = 0.0
                fed_cnt = 0
                if ft is not None:
                    for cd in coal_sorted:
                        cdc = b_cells_map.get(_bid(cd)) or _b_cells(cd)
                        if _belt_connected(world, cdc, [ft], ctx=ctx):
                            fed_cnt += 1
                            blk_cd = cd.get("block")
                            sp_coal_cap += 2.0 if blk_cd == "laser-drill" else (1.0 if blk_cd == "pneumatic-drill" else 0.7)
                eff_target = min(target_n, max(2, int(sp_coal_cap + 1.2)))
                n_pairs = min(4, max(1, (eff_target + 1) // 2))
                for idx in range(n_pairs):
                    rc = sp_obj["routers"][idx]
                    if rc not in b_at and rc not in reserved and world.buildable(*rc) and _can_afford(budget, "router"):
                        reserved.add(rc)
                        _spend(budget, "router")
                        acts.append(actions.place(rc[0], rc[1], "router"))
                        constructing_n += 1
                    if idx > 0:
                        lcell, nxt_rc = sp_obj["links"][idx - 1]
                        if lcell not in b_at and lcell not in reserved and world.buildable(*lcell):
                            ba = _place_belt_path([lcell], nxt_rc, budget, reserved)
                            if ba:
                                acts.extend(ba)
                                constructing_n += len(ba)
                    for gcell in (sp_obj["gens"][idx * 2], sp_obj["gens"][idx * 2 + 1]):
                        if sp_gens_cur < eff_target and gcell not in b_at and gcell not in reserved and world.buildable(*gcell) and _can_afford(budget, "combustion-generator", reserve=gen_reserve):
                            reserved.add(gcell)
                            _spend(budget, "combustion-generator")
                            acts.append(actions.place(gcell[0], gcell[1], "combustion-generator"))
                            constructing_n += 1
                            sp_gens_cur += 1
                            note_parts.append(f"{tag_name}({sp_gens_cur}/{eff_target})")
                need_feeders = min(6, max(1, sp_gens_cur))
                if ft is not None:
                    rk_sp = f"sp_c_{ft}"
                    if fed_cnt < need_feeders and not _is_throttled(rk_sp):
                        placed_sp_c = False
                        sp_extra = spine_reserved - set(sp_obj.get("intake") or ()) - {pre_entry, entry}
                        for cd in coal_sorted:
                            cdc = b_cells_map.get(_bid(cd)) or _b_cells(cd)
                            if _belt_connected(world, cdc, [ft], ctx=ctx):
                                continue
                            haz = _belt_hazard_cells(world, cdc + [ft], ctx=ctx)
                            path, end_c, jset = _belt_route_or_cross(world, cdc, [ft], occ | reserved | bay_reserved, sp_extra, haz, max_len=48, ctx=ctx)
                            if path is not None and end_c is not None:
                                ba = _place_belt_path(path, end_c, budget, reserved, junction_cells=jset)
                                if ba:
                                    acts.extend(ba)
                                    constructing_n += len(ba)
                                    note_parts.append("连发电煤线")
                                    placed_sp_c = True
                                    break
                        if placed_sp_c:
                            _clear_fail(rk_sp)
                        else:
                            _mark_fail(rk_sp)

            if power_spine and drills_by_ore["coal"]:
                _build_power_spine(power_spine, want_gens, "扩煤电")
            sp1_cur_n = sum(1 for gc in power_spine["gens"] if gc in b_at) if power_spine else 0
            need_sp2 = max(0, need_total_gens - sp1_cur_n)
            if power_spine_2 and drills_by_ore["coal"] and (need_sp2 > 0 or p_supply < p_demand + 80):
                _build_power_spine(power_spine_2, min(8, max(2, need_sp2)), "扩二号煤电")

            # 3) 石墨压块机（1~2 座，独立 rare 干道入核，不与铜/铅混线）
            want_gp = 2 if (len(drills_by_ore["coal"]) >= 4 and len(si_smelters) >= 1) else 1
            if len(gp_presses) < want_gp and len(drills_by_ore["coal"]) >= 1 and len(drills_by_ore["lead"]) >= 1 and constructing_n < q_cap:
                if _can_afford(budget, "graphite-press"):
                    coal_ref = (int(drills_by_ore["coal"][-1]["x"]), int(drills_by_ore["coal"][-1]["y"]))
                    mid_gp = ((cx + coal_ref[0]) // 2, (cy + coal_ref[1]) // 2)
                    gspot = _find_free_spot(world, mid_gp, 2, occ, reserved | bay_reserved | spine_reserved, min_r=1, max_r=11, avoid_ore=True, min_free_adj=4, belt_cells=ctx["belt_cells"])
                    if gspot is None:
                        gspot = _find_free_spot(world, (cx, cy), 2, occ, reserved | bay_reserved | spine_reserved, min_r=3, max_r=12, avoid_ore=True, min_free_adj=2, belt_cells=ctx["belt_cells"])
                    if gspot is None:
                        gspot = _find_core_adj_2x2(world, core, occ, reserved | bay_reserved | spine_reserved, coal_ref)
                    if gspot:
                        for c in _footprint(gspot[0], gspot[1], 2):
                            reserved.add(c)
                        _spend(budget, "graphite-press")
                        acts.append(actions.place(gspot[0], gspot[1], "graphite-press"))
                        constructing_n += 1
                        note_parts.append(f"建石墨压机#{len(gp_presses) + 1}")
            for gp in gp_presses:
                if constructing_n >= q_cap:
                    break
                gp_cells = b_cells_map.get(_bid(gp)) or _b_cells(gp)
                if not _belt_connected(world, gp_cells, core_cells, ctx=ctx):
                    rk = f"gp_core_{_bid(gp)}"
                    if not _is_throttled(rk):
                        haz = _belt_hazard_cells(world, gp_cells + core_cells, ctx=ctx)
                        path, end_c, jset = _route_to_core(world, gp_cells, core_cells, occ | reserved | bay_reserved, spine_reserved, haz, rare_trunks, free_core_border, allow_new_core_port=(len(rare_trunks) == 0 or free_core_border > 3), ctx=ctx)
                        if path is not None and end_c is not None:
                            ba = _place_belt_path(path, end_c, budget, reserved, junction_cells=jset)
                            if ba:
                                _clear_fail(rk)
                                for c in path:
                                    if c not in jset:
                                        trunk_lanes[c] = "rare"
                                acts.extend(ba)
                                constructing_n += len(ba)
                                note_parts.append("连石墨入核")
                        else:
                            _mark_fail(rk)
                need_coal_gp = (not any(_belt_connected(world, b_cells_map.get(_bid(cd)) or _b_cells(cd), gp_cells, ctx=ctx) for cd in drills_by_ore["coal"])) or (gp in starved_gp_coal)
                rk_c = f"gp_coal_{_bid(gp)}"
                if drills_by_ore["coal"] and need_coal_gp and not _is_throttled(rk_c):
                    spine_entry_cells = []
                    for sp_obj in (power_spine, power_spine_2):
                        if sp_obj:
                            spine_entry_cells.extend([sp_obj["pre_entry"], sp_obj["entry"]])
                    def _coal_prio(d):
                        dc = b_cells_map.get(_bid(d)) or _b_cells(d)
                        used = (
                            (2 if (spine_entry_cells and _belt_connected(world, dc, spine_entry_cells, ctx=ctx)) else 0)
                            + sum(1 for os_ in si_smelters if _belt_connected(world, dc, b_cells_map.get(_bid(os_)) or _b_cells(os_), ctx=ctx))
                            + sum(1 for og in gp_presses if _belt_connected(world, dc, b_cells_map.get(_bid(og)) or _b_cells(og), ctx=ctx))
                        )
                        return (used, _manhattan((int(d["x"]), int(d["y"])), (int(gp["x"]), int(gp["y"]))))
                    coal_cands = sorted(drills_by_ore["coal"], key=_coal_prio)[:6]
                    placed_gp_c = False
                    for cd in coal_cands:
                        cdc = b_cells_map.get(_bid(cd)) or _b_cells(cd)
                        if _belt_connected(world, cdc, gp_cells, ctx=ctx):
                            continue
                        haz = _belt_hazard_cells(world, cdc + gp_cells, ctx=ctx)
                        path, end_c, jset = _belt_route_or_cross(world, cdc, gp_cells, occ | reserved | bay_reserved, spine_reserved, haz, ctx=ctx)
                        if path is not None and end_c is not None:
                            ba = _place_belt_path(path, end_c, budget, reserved, junction_cells=jset)
                            if ba:
                                acts.extend(ba)
                                constructing_n += len(ba)
                                stall_ticks[f"gp_c_{_bid(gp)}"] = 0
                                note_parts.append("连石墨煤线")
                                placed_gp_c = True
                                break
                    if placed_gp_c:
                        _clear_fail(rk_c)
                    else:
                        _mark_fail(rk_c)

            # 4) 沙钻（2~5 台）+ 硅冶炼厂（1 → 4 台，紧贴核心-沙矿轴线并支持煤线跨越）
            sand_target = 2 + min(3, len(si_smelters))
            if starved_si_sand:
                sand_target = max(sand_target, min(6, len(drills_by_ore["sand"]) + 1))
            if len(drills_by_ore["sand"]) < sand_target and constructing_n < q_cap:
                dblk = "pneumatic-drill" if _can_afford(budget, "pneumatic-drill") and budget.get("graphite", 0) >= 14 else "mechanical-drill"
                if _can_afford(budget, dblk):
                    spot = _find_ore_spot(world, "sand", (cx, cy), 2, occ, reserved | bay_reserved | spine_reserved, min_ore=3, max_dist=26.0, belt_cells=ctx["belt_cells"])
                    if spot:
                        ax, ay, _ = spot
                        for c in _footprint(ax, ay, 2):
                            reserved.add(c)
                        _spend(budget, dblk)
                        acts.append(actions.place(ax, ay, dblk))
                        constructing_n += 1
                        note_parts.append("建沙钻")

            si_all_fed = bool(si_smelters) and all(
                any(_belt_connected(world, b_cells_map.get(_bid(sd)) or _b_cells(sd), b_cells_map.get(_bid(sm)) or _b_cells(sm), ctx=ctx) for sd in drills_by_ore["sand"])
                and any(_belt_connected(world, b_cells_map.get(_bid(cd)) or _b_cells(cd), b_cells_map.get(_bid(sm)) or _b_cells(sm), ctx=ctx) for cd in drills_by_ore["coal"])
                for sm in si_smelters
            )
            want_si = 1
            if si_all_fed and len(drills_by_ore["coal"]) >= 4 and len(drills_by_ore["sand"]) >= 2:
                want_si = 2
            if si_all_fed and (len(drills_by_ore["thorium"]) >= 1 or (len(drills_by_ore["titanium"]) >= 2 and budget.get("titanium", 0) >= 35)):
                want_si = 3
            if si_all_fed and len(surge_smelters) >= 1 and budget.get("silicon", 0) < 140:
                want_si = 4
            if starved_si_coal or starved_si_sand:
                want_si = max(want_si, min(3, len(si_smelters) + 1))
            si_reserve = {"copper": 75, "lead": 30} if len(gp_presses) == 0 else None
            if len(si_smelters) < want_si and len(drills_by_ore["sand"]) >= 1 and len(drills_by_ore["coal"]) >= 1 and _can_afford(budget, "silicon-smelter", reserve=si_reserve) and constructing_n < q_cap:
                sand_ref = (int(drills_by_ore["sand"][0]["x"]), int(drills_by_ore["sand"][0]["y"]))
                sspot = _find_si_spot(world, (cx, cy), drills_by_ore["sand"], drills_by_ore["coal"], occ, reserved, bay_reserved, spine_reserved, ctx)
                if sspot is None:
                    sspot = _find_free_spot(world, (cx, cy), 2, occ, reserved | bay_reserved | spine_reserved, min_r=3, max_r=13, avoid_ore=True, min_free_adj=3, belt_cells=ctx["belt_cells"])
                if sspot is None:
                    sspot = _find_core_adj_2x2(world, core, occ, reserved | bay_reserved | spine_reserved, sand_ref)
                if sspot:
                    for c in _footprint(sspot[0], sspot[1], 2):
                        reserved.add(c)
                    _spend(budget, "silicon-smelter")
                    acts.append(actions.place(sspot[0], sspot[1], "silicon-smelter"))
                    constructing_n += 1
                    note_parts.append(f"建硅厂#{len(si_smelters) + 1}")

            # 给每座硅冶炼厂接通沙线、煤线与独立 rare 入核出货带（含缺料自愈补线）
            for sm in si_smelters:
                sm_cells = b_cells_map.get(_bid(sm)) or _b_cells(sm)
                if constructing_n >= q_cap:
                    break
                if not _belt_connected(world, sm_cells, core_cells, ctx=ctx):
                    rk_o = f"si_core_{_bid(sm)}"
                    if not _is_throttled(rk_o):
                        haz = _belt_hazard_cells(world, sm_cells + core_cells, ctx=ctx)
                        path, end_c, jset = _route_to_core(world, sm_cells, core_cells, occ | reserved | bay_reserved, spine_reserved, haz, rare_trunks, free_core_border, allow_new_core_port=(len(rare_trunks) == 0 or free_core_border > 3), ctx=ctx)
                        if path is not None and end_c is not None:
                            ba = _place_belt_path(path, end_c, budget, reserved, junction_cells=jset)
                            if ba:
                                _clear_fail(rk_o)
                                for c in path:
                                    if c not in jset:
                                        trunk_lanes[c] = "rare"
                                acts.extend(ba)
                                constructing_n += len(ba)
                                note_parts.append("连硅厂入核")
                        else:
                            _mark_fail(rk_o)
                need_sand_sm = (not any(_belt_connected(world, b_cells_map.get(_bid(sd)) or _b_cells(sd), sm_cells, ctx=ctx) for sd in drills_by_ore["sand"])) or (sm in starved_si_sand)
                rk_s = f"si_sand_{_bid(sm)}"
                if drills_by_ore["sand"] and need_sand_sm and not _is_throttled(rk_s):
                    def _sand_prio(d):
                        dc = b_cells_map.get(_bid(d)) or _b_cells(d)
                        used = sum(1 for os_ in si_smelters if _belt_connected(world, dc, b_cells_map.get(_bid(os_)) or _b_cells(os_), ctx=ctx))
                        return (used, _manhattan((int(d["x"]), int(d["y"])), (int(sm["x"]), int(sm["y"]))))
                    placed_si_s = False
                    for sd in sorted(drills_by_ore["sand"], key=_sand_prio)[:5]:
                        sdc = b_cells_map.get(_bid(sd)) or _b_cells(sd)
                        if _belt_connected(world, sdc, sm_cells, ctx=ctx):
                            continue
                        haz = _belt_hazard_cells(world, sdc + sm_cells, ctx=ctx)
                        path, end_c, jset = _belt_route_or_cross(world, sdc, sm_cells, occ | reserved | bay_reserved, spine_reserved, haz, ctx=ctx)
                        if path is not None and end_c is not None:
                            ba = _place_belt_path(path, end_c, budget, reserved, junction_cells=jset)
                            if ba:
                                acts.extend(ba)
                                constructing_n += len(ba)
                                stall_ticks[f"si_s_{_bid(sm)}"] = 0
                                note_parts.append("连硅厂沙线")
                                placed_si_s = True
                                break
                    if placed_si_s:
                        _clear_fail(rk_s)
                    else:
                        _mark_fail(rk_s)
                need_coal_sm = (not any(_belt_connected(world, b_cells_map.get(_bid(cd)) or _b_cells(cd), sm_cells, ctx=ctx) for cd in drills_by_ore["coal"])) or (sm in starved_si_coal)
                rk_sc = f"si_coal_{_bid(sm)}"
                if drills_by_ore["coal"] and need_coal_sm and not _is_throttled(rk_sc):
                    spine_entry_cells = []
                    for sp_obj in (power_spine, power_spine_2):
                        if sp_obj:
                            spine_entry_cells.extend([sp_obj["pre_entry"], sp_obj["entry"]])
                    def _si_coal_prio(d):
                        dc = b_cells_map.get(_bid(d)) or _b_cells(d)
                        used = (
                            (2 if (spine_entry_cells and _belt_connected(world, dc, spine_entry_cells, ctx=ctx)) else 0)
                            + sum(1 for og in gp_presses if _belt_connected(world, dc, b_cells_map.get(_bid(og)) or _b_cells(og), ctx=ctx))
                            + sum(1 for os_ in si_smelters if _belt_connected(world, dc, b_cells_map.get(_bid(os_)) or _b_cells(os_), ctx=ctx))
                        )
                        return (used, _manhattan((int(d["x"]), int(d["y"])), (int(sm["x"]), int(sm["y"]))))
                    placed_si_c = False
                    for cd in sorted(drills_by_ore["coal"], key=_si_coal_prio)[:6]:
                        cdc = b_cells_map.get(_bid(cd)) or _b_cells(cd)
                        if _belt_connected(world, cdc, sm_cells, ctx=ctx):
                            continue
                        haz = _belt_hazard_cells(world, cdc + sm_cells, ctx=ctx)
                        path, end_c = _belt_route(world, cdc, sm_cells, occ | reserved | bay_reserved, spine_reserved, haz, max_len=56, ctx=ctx)
                        jset = set()
                        if path is None:
                            path, end_c, jset = _belt_route_or_cross(world, cdc, sm_cells, occ | reserved | bay_reserved, spine_reserved, haz, max_len=72, ctx=ctx)
                        if path is not None and end_c is not None:
                            ba = _place_belt_path(path, end_c, budget, reserved, junction_cells=jset)
                            if ba:
                                acts.extend(ba)
                                constructing_n += len(ba)
                                stall_ticks[f"si_c_{_bid(sm)}"] = 0
                                note_parts.append("连硅厂煤线")
                                placed_si_c = True
                                break
                    if placed_si_c:
                        _clear_fail(rk_sc)
                    else:
                        _mark_fail(rk_sc)

        # ── D. 阶段三：钛矿气动钻 + 全基地矿机原地升级（机械钻 → 气动钻）────────
        if constructing_n < q_cap:
            # 1) 优先在钛矿上建 2~3 台气动钻（tier 3）并连入 rare 干道（支持迷雾边缘逐级降矿格回退）
            ti_target = 3 if (len(drills_by_ore["thorium"]) >= 1 or budget.get("titanium", 0) < 120) else 2
            if len(drills_by_ore["titanium"]) < ti_target and _can_afford(budget, "pneumatic-drill"):
                tspot = None
                for m_ore in (3, 2, 1):
                    tspot = _find_ore_spot(world, "titanium", (cx, cy), 2, occ, reserved | bay_reserved | spine_reserved, min_ore=m_ore, max_dist=34.0, prefer_max_ore=True, belt_cells=ctx["belt_cells"])
                    if tspot:
                        break
                if tspot:
                    ax, ay, _ = tspot
                    for c in _footprint(ax, ay, 2):
                        reserved.add(c)
                    _spend(budget, "pneumatic-drill")
                    acts.append(actions.place(ax, ay, "pneumatic-drill"))
                    constructing_n += 1
                    note_parts.append("建钛气动钻")
            for td in drills_by_ore["titanium"]:
                if constructing_n >= q_cap:
                    break
                tdc = b_cells_map.get(_bid(td)) or _b_cells(td)
                rk_ti = f"ti_core_{_bid(td)}"
                if not _belt_connected(world, tdc, core_cells, ctx=ctx) and not _is_throttled(rk_ti):
                    haz = _belt_hazard_cells(world, tdc + core_cells, ctx=ctx)
                    path, end_c, jset = _route_to_core(world, tdc, core_cells, occ | reserved | bay_reserved, spine_reserved, haz, rare_trunks, free_core_border, allow_new_core_port=(len(rare_trunks) == 0 or free_core_border > 3), max_len=66, ctx=ctx)
                    if path is not None and end_c is not None:
                        ba = _place_belt_path(path, end_c, budget, reserved, junction_cells=jset)
                        if ba:
                            _clear_fail(rk_ti)
                            for c in path:
                                if c not in jset:
                                    trunk_lanes[c] = "rare"
                            acts.extend(ba)
                            constructing_n += len(ba)
                            note_parts.append("连钛带入核")
                    else:
                        _mark_fail(rk_ti)

            # 2) 原地升级已有机械钻 → 气动钻（未建钍激光钻前先保留 30 石墨给激光钻！）
            gp_res = 30 if len(drills_by_ore["thorium"]) == 0 else 6
            if len(drills_by_ore["titanium"]) >= 1 and _can_afford(budget, "pneumatic-drill", reserve={"graphite": gp_res}):
                prio_order = {"coal": 0, "copper": 1, "lead": 2, "sand": 3}
                mech_drills = [
                    b for b in own_blds
                    if b.get("block") == "mechanical-drill" and not b.get("constructing")
                ]
                mech_drills.sort(key=lambda b: prio_order.get(_drill_ore(world, b) or "sand", 9))
                upgraded = 0
                for md in mech_drills:
                    if upgraded >= 2 or constructing_n >= 8 or not _can_afford(budget, "pneumatic-drill", reserve={"graphite": gp_res}):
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

        # ── E. 阶段四：优先建钍激光钻并连入稀有干道（先于普通带升级，避免抢占队列与钛）────
        if constructing_n < q_cap:
            # 1) 优先在钍矿上建 3×3 laser-drill（每台 ~1.13 钍/s！）
            if len(drills_by_ore["thorium"]) < 2 and _can_afford(budget, "laser-drill"):
                th_spot = None
                for m_ore in (6, 4, 2):
                    th_spot = _find_ore_spot(world, "thorium", (cx, cy), 3, occ, reserved | bay_reserved | spine_reserved, min_ore=m_ore, max_dist=34.0, prefer_max_ore=True, belt_cells=ctx["belt_cells"])
                    if th_spot:
                        break
                if th_spot:
                    ax, ay, _ = th_spot
                    for c in _footprint(ax, ay, 3):
                        reserved.add(c)
                    _spend(budget, "laser-drill")
                    acts.append(actions.place(ax, ay, "laser-drill"))
                    constructing_n += 1
                    note_parts.append("建钍激光钻!")
            # 连钍激光钻的钛带到 rare 核心干道 + 补电
            for thd in drills_by_ore["thorium"]:
                if constructing_n >= q_cap:
                    break
                thc = b_cells_map.get(_bid(thd)) or _b_cells(thd)
                rk_th = f"th_core_{_bid(thd)}"
                if not _belt_connected(world, thc, core_cells, ctx=ctx) and not _is_throttled(rk_th):
                    haz = _belt_hazard_cells(world, thc + core_cells, ctx=ctx)
                    path, end_c, jset = _route_to_core(world, thc, core_cells, occ | reserved | bay_reserved, spine_reserved, haz, rare_trunks, free_core_border, allow_new_core_port=(len(rare_trunks) == 0 or free_core_border > 3), max_len=72, ctx=ctx)
                    if path is not None and end_c is not None:
                        ba = _place_belt_path(path, end_c, budget, reserved, prefer_titanium=True, junction_cells=jset)
                        if ba:
                            _clear_fail(rk_th)
                            for c in path:
                                if c not in jset:
                                    trunk_lanes[c] = "rare"
                            acts.extend(ba)
                            constructing_n += len(ba)
                            note_parts.append("连钍钛带入核")
                    else:
                        _mark_fail(rk_th)
                if not thd.get("powered") and not thd.get("constructing"):
                    ln = _link_power(world, thd, occ, reserved, budget, max_nodes=4, extra_avoid=bay_reserved | spine_reserved)
                    if ln:
                        acts.extend(ln)
                        constructing_n += len(ln)
                        note_parts.append("给钍钻通电")

        # ── F. 阶段五：全线传送带原地升级（titanium-conveyor 提速）+ 其余矿脉最大化激光钻 ──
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

        if constructing_n < q_cap:
            # 2) 钍矿投产且电力有余量后，给 沙 / 煤 / 钛 / 铜 / 铅 全面升级激光钻（最多 8 台，最大化矿产；建巨浪炉前保留 85 硅！）
            laser_cnt = len(_count_own(world, "laser-drill"))
            si_res_laser = 85 if len(surge_smelters) == 0 else 50
            if len(drills_by_ore["thorium"]) >= 1 and laser_cnt < 8 and p_supply >= p_demand + 70 and _can_afford(budget, "laser-drill", reserve={"silicon": si_res_laser, "titanium": 25}):
                for boost_ore in ("sand", "coal", "titanium", "copper", "lead"):
                    cur_l = sum(1 for b in drills_by_ore[boost_ore] if b.get("block") == "laser-drill")
                    max_l = 2 if boost_ore in ("coal", "sand") else 1
                    if cur_l >= max_l:
                        continue
                    lspot = _find_laser_upgrade_spot(world, boost_ore, (cx, cy), occ, reserved | bay_reserved | spine_reserved, max_dist=34.0, min_ore=5)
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
        # 巨浪熔炉与 1 号兵工厂建成前保留 100 硅；后期平稳扩充太阳能至 48 座作为零燃料洁净电源
        solar_ready = len(surge_smelters) >= 1 and len(factories) >= 1
        solar_need = (p_supply < p_demand + 60) or (solar_ready and p_supply < p_demand + 200)
        solar_si_res = 45 if solar_ready else 100
        solar_pb_res = 35 if solar_ready else 90
        if constructing_n < q_cap and len(solars) < 48 and solar_need and budget.get("silicon", 0) >= solar_si_res + 15 and budget.get("lead", 0) >= solar_pb_res + 10:
            pref_p = (int(gens[0]["x"]), int(gens[0]["y"])) if gens else (cx, cy)
            for _ in range(3):
                if constructing_n >= q_cap or not _can_afford(budget, "solar-panel", reserve={"silicon": solar_si_res, "lead": solar_pb_res}):
                    break
                sp_spot = _find_free_spot(world, pref_p, 1, occ, reserved | bay_reserved | spine_reserved, min_r=1, max_r=11, avoid_ore=True, belt_cells=ctx["belt_cells"])
                if not sp_spot:
                    break
                reserved.add(sp_spot)
                _spend(budget, "solar-panel")
                acts.append(actions.place(sp_spot[0], sp_spot[1], "solar-panel"))
                constructing_n += 1
                note_parts.append("补太阳能")

        if surge_bay and constructing_n < q_cap:
            b_at = b_at_all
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
                # 2) 补齐 4 台核心卸货器（铜 / 铅 / 钛 / 硅；硅卸货器在 1 号兵工厂立好或硅>=130后再装，不堵军工启动）
                for (ux, uy), item_cfg in surge_bay["unloaders"]:
                    if constructing_n >= q_cap:
                        break
                    if (ux, uy) in b_at:
                        continue
                    if item_cfg == "silicon" and len(factories) == 0 and budget.get("silicon", 0) < 130:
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
                        ln = _link_power(world, ss, occ, reserved, budget, max_nodes=3, extra_avoid=bay_reserved | spine_reserved)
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

        # 石墨压机立好后（或时间推进到 60s）再开始筑防线，兼顾早防与科技解锁
        def_ready = len(gp_presses) >= 1 or world.tick >= 3600
        if def_ready and constructing_n < 8 and len(drills_by_ore["copper"]) >= 2 and budget.get("copper", 0) >= 60:
            # 1) 大铜墙盾线（3 座）
            if len(large_walls) < 3 and _can_afford(budget, "copper-wall-large", reserve={"copper": 35}):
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
            if len(arcs) < 2 and len(gens) >= 2 and _can_afford(budget, "arc", reserve={"copper": 40, "lead": 30}):
                aspot = _find_free_spot(world, (front_x, cy), 1, occ, reserved | bay_reserved | spine_reserved, min_r=0, max_r=4, avoid_ore=True, belt_cells=ctx["belt_cells"])
                if aspot:
                    reserved.add(aspot)
                    _spend(budget, "arc")
                    acts.append(actions.place(aspot[0], aspot[1], "arc"))
                    constructing_n += 1
                    note_parts.append("建电弧防线")

            # 3) 修理器 Mender（1~2 座，自动修复前线墙与炮塔）
            if len(menders) < 2 and len(arcs) >= 1 and _can_afford(budget, "mender", reserve={"copper": 35, "lead": 30}):
                mspot = _find_free_spot(world, (front_x - fwd * 1, cy), 1, occ, reserved | bay_reserved | spine_reserved, min_r=0, max_r=4, avoid_ore=True, belt_cells=ctx["belt_cells"])
                if mspot:
                    reserved.add(mspot)
                    _spend(budget, "mender")
                    acts.append(actions.place(mspot[0], mspot[1], "mender"))
                    constructing_n += 1
                    note_parts.append("建修理器")

            # 4) 前线实弹防线（前线铜矿直供 Duo + 钛/石墨重炮 Salvo）
            if len(duos) < 2 and _can_afford(budget, "duo", reserve={"copper": 45}):
                fwd_copper = _find_ore_spot(world, "copper", front_ref, 2, occ, reserved | bay_reserved | spine_reserved, min_ore=3, max_dist=14.0, belt_cells=ctx["belt_cells"])
                if fwd_copper:
                    dspot = _find_free_spot(world, (front_x, cy), 1, occ, reserved | bay_reserved | spine_reserved, min_r=1, max_r=5, avoid_ore=True, belt_cells=ctx["belt_cells"])
                    if dspot:
                        reserved.add(dspot)
                        _spend(budget, "duo")
                        acts.append(actions.place(dspot[0], dspot[1], "duo"))
                        constructing_n += 1
                        note_parts.append("建Duo")

            # 为前线 Duo 铺前线铜钻与弹药带
            if duos and constructing_n < 8:
                unfed_duos = [d for d in duos if not any(_belt_connected(world, b_cells_map.get(_bid(dr)) or _b_cells(dr), b_cells_map.get(_bid(d)) or _b_cells(d), ctx=ctx) for dr in drills_by_ore["copper"])]
                if unfed_duos:
                    td = unfed_duos[0]
                    tdc = b_cells_map.get(_bid(td)) or _b_cells(td)
                    near_cu = [dr for dr in drills_by_ore["copper"] if _manhattan((int(dr["x"]), int(dr["y"])), (int(td["x"]), int(td["y"]))) <= 18]
                    if not near_cu and _can_afford(budget, "mechanical-drill"):
                        fcu = _find_ore_spot(world, "copper", (int(td["x"]), int(td["y"])), 2, occ, reserved | bay_reserved | spine_reserved, min_ore=3, max_dist=14.0, belt_cells=ctx["belt_cells"])
                        if fcu:
                            for c in _footprint(fcu[0], fcu[1], 2):
                                reserved.add(c)
                            _spend(budget, "mechanical-drill")
                            acts.append(actions.place(fcu[0], fcu[1], "mechanical-drill"))
                            constructing_n += 1
                    elif near_cu and not _is_throttled(f"duo_{_bid(td)}"):
                        cd = min(near_cu, key=lambda dr: _manhattan((int(dr["x"]), int(dr["y"])), (int(td["x"]), int(td["y"]))))
                        cdc = b_cells_map.get(_bid(cd)) or _b_cells(cd)
                        haz = _belt_hazard_cells(world, cdc + tdc, ctx=ctx)
                        path, end_c = _belt_route(world, cdc, tdc, occ | reserved | bay_reserved, spine_reserved, haz, ctx=ctx)
                        if path is not None and end_c is not None:
                            ba = _place_belt_path(path, end_c, budget, reserved)
                            if ba:
                                _clear_fail(f"duo_{_bid(td)}")
                                acts.extend(ba)
                                constructing_n += len(ba)
                        else:
                            _mark_fail(f"duo_{_bid(td)}")

            # 5) 后期重炮 Salvo（钛+石墨充足时部署前线火力压制）
            if len(salvos) < 1 and len(surge_smelters) >= 1 and _can_afford(budget, "salvo", reserve={"titanium": 40, "graphite": 40}):
                sv_spot = _find_free_spot(world, (front_x - fwd * 1, cy), 2, occ, reserved | bay_reserved | spine_reserved, min_r=1, max_r=6, avoid_ore=True, belt_cells=ctx["belt_cells"])
                if sv_spot:
                    for c in _footprint(sv_spot[0], sv_spot[1], 2):
                        reserved.add(c)
                    _spend(budget, "salvo")
                    acts.append(actions.place(sv_spot[0], sv_spot[1], "salvo"))
                    constructing_n += 1
                    note_parts.append("建Salvo重炮")
            elif salvos and drills_by_ore["copper"] and constructing_n < 8:
                sv = salvos[0]
                svc = b_cells_map.get(_bid(sv)) or _b_cells(sv)
                if not any(_belt_connected(world, b_cells_map.get(_bid(dr)) or _b_cells(dr), svc, ctx=ctx) for dr in drills_by_ore["copper"]) and not _is_throttled(f"sv_{_bid(sv)}"):
                    cd = min(drills_by_ore["copper"], key=lambda dr: _manhattan((int(dr["x"]), int(dr["y"])), (int(sv["x"]), int(sv["y"]))))
                    cdc = b_cells_map.get(_bid(cd)) or _b_cells(cd)
                    haz = _belt_hazard_cells(world, cdc + svc, ctx=ctx)
                    path, end_c = _belt_route(world, cdc, svc, occ | reserved | bay_reserved, spine_reserved, haz, ctx=ctx)
                    if path is not None and end_c is not None:
                        ba = _place_belt_path(path, end_c, budget, reserved)
                        if ba:
                            _clear_fail(f"sv_{_bid(sv)}")
                            acts.extend(ba)
                            constructing_n += len(ba)
                    else:
                        _mark_fail(f"sv_{_bid(sv)}")

        # ── I. 阶段八：工业军工与反击决胜（采钍后即可并行启动军工，巨浪投产后三厂齐开）──────────
        surge_unloaders_n = sum(
            1 for b in own_blds
            if b.get("block") == "unloader" and (int(b["x"]), int(b["y"])) in bay_reserved
        )
        want_factories = 0
        if len(drills_by_ore["thorium"]) >= 1 or len(surge_smelters) >= 1:
            want_factories = 1
        if len(surge_smelters) >= 1:
            want_factories = 2
        if len(surge_smelters) >= 1 and surge_unloaders_n >= 4 and p_supply >= p_demand + 80 and budget.get("silicon", 0) >= 90:
            want_factories = 3
        if constructing_n < q_cap and len(factories) < want_factories:
            want_cfg = ("dagger", "nova", "dagger")[len(factories)]
            if len(surge_smelters) == 0 and budget.get("thorium", 0) >= 45:
                fac_res = {"silicon": 80, "lead": 80}
            elif len(factories) == 0:
                fac_res = {"silicon": 10, "lead": 20}
            else:
                fac_res = {"silicon": 20, "lead": 30}
            if _can_afford(budget, "ground-factory", reserve=fac_res):
                fspot = _find_free_spot(world, (cx + fwd * 7, cy), 3, occ, reserved | bay_reserved | spine_reserved, min_r=4, max_r=13, avoid_ore=True, min_free_adj=4, belt_cells=ctx["belt_cells"])
                if fspot is None:
                    fspot = _find_free_spot(world, (cx + fwd * 7, cy), 3, occ, reserved | bay_reserved | spine_reserved, min_r=4, max_r=14, avoid_ore=True, belt_cells=ctx["belt_cells"])
                if fspot:
                    for c in _footprint(fspot[0], fspot[1], 3):
                        reserved.add(c)
                    _spend(budget, "ground-factory")
                    acts.append(actions.place(fspot[0], fspot[1], "ground-factory", rot=0 if fwd > 0 else 2, config=want_cfg))
                    constructing_n += 1
                    note_parts.append(f"建兵工厂({want_cfg})")

        # 用核心卸货器 + 钛带给兵工厂供料（硅 / 铅 / 钛 / 煤，含立交跨带与洁净核心边位优先）
        if factories and constructing_n < q_cap:
            b_at = b_at_all
            core_border = [
                nb for c in core_cells for nb in _ortho(*c)
                if nb not in core_cells and nb not in bay_reserved and nb not in spine_reserved
            ]
            seen_cb: set[tuple[int, int]] = set()
            core_border = [p for p in core_border if not (p in seen_cb or seen_cb.add(p))]
            own_unloaders = [
                b for b in own_blds
                if b.get("block") == "unloader" and (int(b["x"]), int(b["y"])) not in bay_reserved
            ]
            for fac in factories:
                fcfg = fac.get("config") or "dagger"
                if fcfg == "nova":
                    needs = ("silicon", "lead", "titanium")
                elif fcfg == "crawler":
                    needs = ("silicon", "coal")
                else:
                    needs = ("silicon", "lead")
                fcells = b_cells_map.get(_bid(fac)) or _b_cells(fac)
                for need_it in needs:
                    if constructing_n >= q_cap:
                        break
                    u_match = [u for u in own_unloaders if u.get("config") == need_it]
                    if any(_belt_connected(world, b_cells_map.get(_bid(u)) or _b_cells(u), fcells, ctx=ctx) for u in u_match):
                        continue
                    rk_fac = f"fac_{_bid(fac)}_{need_it}"
                    if _is_throttled(rk_fac):
                        continue
                    routed = False
                    for u in sorted(u_match, key=lambda ub: _manhattan((int(ub["x"]), int(ub["y"])), (int(fac["x"]), int(fac["y"])))):
                        uc = b_cells_map.get(_bid(u)) or _b_cells(u)
                        haz = _belt_hazard_cells(world, uc + fcells, ctx=ctx)
                        path, end_c, jset = _belt_route_or_cross(world, uc, fcells, occ | reserved | bay_reserved, spine_reserved, haz, ctx=ctx)
                        if path is not None and end_c is not None:
                            ba = _place_belt_path(path, end_c, budget, reserved, prefer_titanium=True, junction_cells=jset)
                            if ba:
                                acts.extend(ba)
                                constructing_n += len(ba)
                                routed = True
                                _clear_fail(rk_fac)
                                break
                    if routed:
                        break
                    if _can_afford(budget, "unloader", reserve={"titanium": 10, "silicon": 15}):
                        free_cb = [p for p in core_border if p not in b_at and p not in occ and p not in reserved and world.buildable(*p)]
                        if free_cb:
                            # 优先选周围不贴邻既有传送带的核心边位，避免卸货器误吐到核心入货带上
                            def _cb_score(p):
                                conv_adj = sum(1 for nb in _ortho(*p) if (b_at.get(nb) or {}).get("block") in CONVEYOR_TYPES)
                                return (conv_adj, _manhattan(p, (int(fac["x"]), int(fac["y"]))))
                            ux, uy = min(free_cb, key=_cb_score)
                            reserved.add((ux, uy))
                            _spend(budget, "unloader")
                            acts.append(actions.place(ux, uy, "unloader", config=need_it))
                            constructing_n += 1
                            _clear_fail(rk_fac)
                            break
                    else:
                        _mark_fail(rk_fac)

        # ── J. 作战部队调度（护家拦截 + 满编集群反推敌核）──────────────────────────
        combat_units = [u for u in world.own(world.units) if u.get("type") in ("dagger", "nova", "crawler")]
        if combat_units and world.tick - mem.get("last_cmd_tick", -999) >= 60:
            mem["last_cmd_tick"] = world.tick
            enemies_u = world.enemy_units()
            enemies_b = world.enemy_buildings()
            # 1) 敌军逼近自家基地 → 全军回防拦截（推进期仅在多敌或近核威胁时才回防，防止被单兵牵制）
            near_threats = [
                e for e in enemies_u
                if math.hypot(_entity_tile(e)[0] - cx, _entity_tile(e)[1] - cy) <= 28.0
            ]
            uids = [int(u["id"]) for u in combat_units]
            nova_n = sum(1 for u in combat_units if u.get("type") == "nova")
            if len(combat_units) >= 9 or (len(combat_units) >= 7 and nova_n >= 2):
                mem["pushing"] = True
            elif len(combat_units) < 4:
                mem["pushing"] = False

            min_threat_dist = min((math.hypot(_entity_tile(e)[0] - cx, _entity_tile(e)[1] - cy) for e in near_threats), default=999.0)
            need_defend = bool(near_threats) and ((not mem.get("pushing")) or len(near_threats) >= 3 or min_threat_dist <= 16.0)
            if need_defend:
                tgt = min(near_threats, key=lambda e: math.hypot(_entity_tile(e)[0] - cx, _entity_tile(e)[1] - cy))
                tx, ty = _entity_tile(tgt)
                acts.append(actions.command("attack", uids, x=tx, y=ty))
            elif mem.get("pushing"):
                ec = _estimate_enemy_core(world, (cx, cy))
                enemy_cores = [b for b in enemies_b if str(b.get("block", "")).startswith("core")]
                if enemy_cores:
                    tc = enemy_cores[0]
                    acts.append(actions.command("attack", uids, x=int(tc["x"]), y=int(tc["y"])))
                elif enemies_b:
                    tb = min(enemies_b, key=lambda b: math.hypot(int(b["x"]) - ec[0], int(b["y"]) - ec[1]))
                    acts.append(actions.command("attack", uids, x=int(tb["x"]), y=int(tb["y"])))
                else:
                    acts.append(actions.command("attack", uids, x=ec[0], y=ec[1]))
            else:
                acts.append(actions.command("move", uids, x=front_x - fwd * 2, y=cy))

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
