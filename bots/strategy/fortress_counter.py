"""复杂战术 AI #2：`fortress_counter`（纵深要塞反击大师 · 完全原版 Mindustry v7 版）。

严格遵循原版 Mindustry v7 (Serpulo) 规则、玩家对等视野、AST 沙箱合规、零地图硬编码：
1. 原版双倍基础矿产：双铜钻、双铅钻、双煤钻、双沙钻全传送带接入，适配原版 0.37/s 机械钻速率；
2. 原版要塞工业与供电：核心旁 `silicon-smelter` (-30/s) + 2~3 座 `combustion-generator` (+60/s×N) + `graphite-press`（2煤→1石墨，无需通电）；
3. 原版前线实弹要塞群：
   - 前线铜钻直供 `duo`（射程 13.75 格）+ 2×2 `copper-wall-large` (1280 HP)；
   - 沿 6 格原版 `power-node` 电力干线为前线 `arc`（11.25 格地面闪电链）与 `mender`（25铜30铅，5 格群修）通电；
   - 由真实 `graphite-press` 产出的石墨经传送带直供 `hail`（29.375 格超远程迫击炮，绝不烧原煤！）并解锁气动钻采钛 + 重炮 `salvo`；
4. 原版反击军团：
   - 一号工厂 `dagger`（10硅+10铅 / 15s）+ 二号工厂 `crawler`（8硅+10煤 / 10s）或 `nova`（30硅+20铅+20钛 / 40s）；
   - 先依托炮塔杀伤区防守消耗，攒够 7~10 支混合反击兵团后全军 `COUNTER_BLITZ` 平推敌方核心！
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
    "graphite-press": 2,
    "silicon-smelter": 2,
    "ground-factory": 3,
    "combustion-generator": 1,
    "solar-panel": 1,
    "power-node": 1,
    "duo": 1,
    "arc": 1,
    "hail": 1,
    "salvo": 2,
    "mender": 1,
    "copper-wall": 1,
    "copper-wall-large": 2,
    "conveyor": 1,
    "router": 1,
    "junction": 1,
}

# 原版 Mindustry v7 Blocks.java 精确造价
BLOCK_COSTS = {
    "mechanical-drill": {"copper": 12},
    "pneumatic-drill": {"copper": 18, "graphite": 10},
    "graphite-press": {"copper": 75, "lead": 30},
    "silicon-smelter": {"copper": 30, "lead": 25},
    "ground-factory": {"copper": 50, "lead": 120, "silicon": 80},
    "combustion-generator": {"copper": 25, "lead": 15},
    "power-node": {"copper": 1, "lead": 3},
    "duo": {"copper": 35},
    "arc": {"copper": 50, "lead": 50},
    "hail": {"copper": 40, "graphite": 17},
    "salvo": {"copper": 100, "graphite": 80, "titanium": 50},
    "mender": {"copper": 25, "lead": 30},
    "copper-wall": {"copper": 6},
    "copper-wall-large": {"copper": 24},
    "conveyor": {"copper": 1},
    "router": {"copper": 3},
}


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


def _core_items(world) -> dict:
    cores = world.cores()
    return dict(cores[0].get("items") or {}) if cores else {}


def _can_afford(items: dict, block: str, extra_copper: int = 0) -> bool:
    cost = BLOCK_COSTS.get(block, {})
    for k, v in cost.items():
        need = v + (extra_copper if k == "copper" else 0)
        if items.get(k, 0) < need:
            return False
    return True


def _occupied_cells(world) -> set[tuple[int, int]]:
    occ: set[tuple[int, int]] = set()
    for b in world.buildings:
        occ.update(_b_cells(b))
    return occ


def _belt_hazard_cells(world, ignore_cells: list[tuple[int, int]] | None = None) -> set[tuple[int, int]]:
    ig = set(ignore_cells or [])
    dirs = ((1, 0), (0, 1), (-1, 0), (0, -1))
    s: set[tuple[int, int]] = set()
    for b in world.own(world.buildings):
        blk = b.get("block")
        cells = _b_cells(b)
        if blk in ("mechanical-drill", "pneumatic-drill", "silicon-smelter", "graphite-press", "router", "distributor", "unloader"):
            if ig and any(c in ig for c in cells):
                continue
            for bx, by in cells:
                s.add((bx, by))
                for nb in _ortho(bx, by):
                    s.add(nb)
        elif blk == "conveyor":
            bx, by = int(b["x"]), int(b["y"])
            dx, dy = dirs[int(b.get("rot", 0)) & 3]
            out_c = (bx + dx, by + dy)
            if out_c not in ig:
                s.add(out_c)
    return s


def _count_own(world, block: str) -> list[dict]:
    return [b for b in world.own(world.buildings) if b.get("block") == block]


def _drill_ore(world, b: dict) -> str | None:
    counts: dict[str, int] = {}
    tier = 3 if b.get("block") == "pneumatic-drill" else 2
    hard = {"sand": 0, "copper": 1, "lead": 1, "coal": 2, "titanium": 3, "thorium": 4}
    for c in _b_cells(b):
        d = (world.tile(*c) or {}).get("drop")
        if d and hard.get(d, 99) <= tier:
            counts[d] = counts.get(d, 0) + 1
    if not counts:
        return None
    return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]


def _rot_step(fx: int, fy: int, tx: int, ty: int) -> int:
    dx, dy = tx - fx, ty - fy
    if abs(dx) >= abs(dy):
        return 0 if dx >= 0 else 2
    return 1 if dy >= 0 else 3


def _bfs_belt(world, starts: list[tuple[int, int]], goals: list[tuple[int, int]],
              blocked: set[tuple[int, int]], avoid: set[tuple[int, int]] | None = None,
              max_len: int = 56):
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


def _belt_place_acts(path: list[tuple[int, int]], end_cell: tuple[int, int]) -> list[dict]:
    acts = []
    for i, (bx, by) in enumerate(path):
        nxt = path[i + 1] if i + 1 < len(path) else end_cell
        acts.append(actions.place(bx, by, "conveyor", rot=_rot_step(bx, by, nxt[0], nxt[1])))
    return acts


def _belt_connected(world, start_cells: list[tuple[int, int]], goal_cells: list[tuple[int, int]]) -> bool:
    goal_set = set(goal_cells)
    start_set = set(start_cells)
    for sc in start_set:
        for nb in _ortho(*sc):
            if nb in goal_set:
                return True
    own_by_cell: dict[tuple[int, int], dict] = {}
    for b in world.own(world.buildings):
        for c in _b_cells(b):
            own_by_cell[c] = b

    dirs = ((1, 0), (0, 1), (-1, 0), (0, -1))
    q = deque()
    seen: set[tuple[int, int]] = set()
    for sx, sy in start_set:
        for nx, ny in _ortho(sx, sy):
            nb = own_by_cell.get((nx, ny))
            if not nb or (nx, ny) in seen:
                continue
            blk = nb.get("block")
            if blk == "conveyor":
                dx, dy = dirs[int(nb.get("rot", 0)) & 3]
                if (nx + dx, ny + dy) == (sx, sy):
                    continue
                seen.add((nx, ny))
                q.append((nx, ny))
            elif blk in ("router", "distributor"):
                seen.add((nx, ny))
                q.append((nx, ny))

    while q:
        x, y = q.popleft()
        b = own_by_cell.get((x, y))
        if not b:
            continue
        blk = b.get("block")
        next_cells = []
        if blk == "conveyor":
            dx, dy = dirs[int(b.get("rot", 0)) & 3]
            next_cells.append((x + dx, y + dy))
        elif blk in ("router", "distributor"):
            next_cells.extend(_ortho(x, y))
        for nx, ny in next_cells:
            if (nx, ny) in goal_set:
                return True
            if (nx, ny) in seen or (nx, ny) in start_set:
                continue
            nb = own_by_cell.get((nx, ny))
            if nb and nb.get("block") in ("conveyor", "router", "distributor"):
                if nb.get("block") == "conveyor":
                    dx2, dy2 = dirs[int(nb.get("rot", 0)) & 3]
                    if (nx + dx2, ny + dy2) == (x, y):
                        continue
                seen.add((nx, ny))
                q.append((nx, ny))
    return False


def _trunk_goal_cells(world, goal_cells: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """返回 goal_cells 以及所有已经指向 goal_cells 的己方传送带格（允许原版侧向 T 型合流）。"""
    gset = set(goal_cells)
    own_by_cell: dict[tuple[int, int], dict] = {}
    for b in world.own(world.buildings):
        for c in _b_cells(b):
            own_by_cell[c] = b
    dirs = ((1, 0), (0, 1), (-1, 0), (0, -1))
    good: set[tuple[int, int]] = set(gset)
    changed = True
    while changed:
        changed = False
        for (x, y), b in own_by_cell.items():
            if (x, y) in good or b.get("block") != "conveyor":
                continue
            dx, dy = dirs[int(b.get("rot", 0)) & 3]
            if (x + dx, y + dy) in good:
                good.add((x, y))
                changed = True
    return list(good)


def _pick_drill(world, want_item: str, ref: tuple[int, int], blocked: set[tuple[int, int]],
                min_tiles: int = 2, prefer_far: bool = False):
    best = None
    seen = set()
    for (tx, ty), t in world.all_tiles():
        if not t.get("visible") or t.get("drop") != want_item:
            continue
        for ox in (0, -1):
            for oy in (0, -1):
                ax, ay = tx + ox, ty + oy
                if (ax, ay) in seen:
                    continue
                seen.add((ax, ay))
                cells = _footprint(ax, ay, 2)
                if any(c in blocked or not world.buildable(*c) for c in cells):
                    continue
                cnt = sum(1 for c in cells if (world.tile(*c) or {}).get("drop") == want_item)
                if cnt < min_tiles:
                    continue
                d = _manhattan((ax, ay), ref)
                score = (-cnt, -d if prefer_far else d, ax, ay)
                if best is None or score < best[0]:
                    best = (score, (ax, ay), cells, cnt)
    return None if best is None else (best[1], best[2], best[3])


def _pick_smelter_hub(world, core_cells: list[tuple[int, int]], blocked: set[tuple[int, int]],
                      coal_ref: tuple[int, int], sand_ref: tuple[int, int]):
    cset = set(core_cells)
    xs = [c[0] for c in core_cells]
    ys = [c[1] for c in core_cells]
    best = None
    for ax in range(min(xs) - 3, max(xs) + 3):
        for ay in range(min(ys) - 3, max(ys) + 3):
            scells = _footprint(ax, ay, 2)
            if any(c in blocked or not world.buildable(*c) for c in scells):
                continue
            if not any(nb in cset for c in scells for nb in _ortho(*c)):
                continue
            sset = set(scells)
            for gx in range(ax - 1, ax + 3):
                for gy in range(ay - 1, ay + 3):
                    g = (gx, gy)
                    if g in sset or g in cset or g in blocked or not world.buildable(*g):
                        continue
                    if not any(nb in sset for nb in _ortho(*g)):
                        continue
                    for sc in scells:
                        for fx, fy in _ortho(*sc):
                            f = (fx, fy)
                            if f in sset or f in cset or f == g or f in blocked or not world.buildable(*f):
                                continue
                            for rx, ry in _ortho(*f):
                                r = (rx, ry)
                                if r in sset or r in cset or r == g or r == f or r in blocked or not world.buildable(*r):
                                    continue
                                if not any(nb == g for nb in _ortho(*r)):
                                    continue
                                if any(nb in sset for nb in _ortho(*r)):
                                    continue
                                if any(nb in cset for nb in _ortho(*r)):
                                    continue
                                free_s = sum(
                                    1 for c in scells for nb in _ortho(*c)
                                    if nb not in sset and nb not in cset and nb not in (g, f, r)
                                    and nb not in blocked and world.buildable(*nb)
                                )
                                if free_s < 2:
                                    continue
                                f_rot = _rot_step(fx, fy, sc[0], sc[1])
                                d = _manhattan(r, coal_ref) + _manhattan((ax, ay), sand_ref)
                                sc_val = (d, -free_s, ax, ay)
                                if best is None or sc_val < best[0]:
                                    best = (sc_val, (ax, ay), scells, g, f, f_rot, r)
    return None if best is None else best[1:]


def _pick_front_site(world, size: int, core_center: tuple[int, int], mid: tuple[float, float],
                     blocked: set[tuple[int, int]], target_dist: int, band: int = 3,
                     prefer_rear: bool = False,
                     belt_sources: list[list[tuple[int, int]]] | None = None):
    w = world.world_w or 52
    h = world.world_h or 32
    cx, cy = core_center
    vx = mid[0] - cx
    vy = mid[1] - cy
    norm = max(1.0, (vx * vx + vy * vy) ** 0.5)
    ux, uy = vx / norm, vy / norm
    if prefer_rear:
        ux, uy = -ux, -uy
    cands = []
    rad = target_dist + band + 2
    for ax in range(max(1, cx - rad), min(w - size - 1, cx + rad) + 1):
        for ay in range(max(1, cy - rad), min(h - size - 1, cy + rad) + 1):
            cells = _footprint(ax, ay, size)
            if any(c in blocked or not world.buildable(*c) for c in cells):
                continue
            center = (ax + (size - 1) // 2, ay + (size - 1) // 2)
            d = _manhattan(center, core_center)
            if d < max(3, target_dist - band) or d > target_dist + band:
                continue
            proj = (center[0] - cx) * ux + (center[1] - cy) * uy
            if proj < (1.0 if not prefer_rear else -4.0):
                continue
            lat = abs((center[0] - cx) * (-uy) + (center[1] - cy) * ux)
            score = (abs(d - target_dist) * 1.4 + lat * 0.45 - proj * 0.35, ax, ay)
            cands.append((score, (ax, ay), cells))
    cands.sort(key=lambda it: it[0])
    if not belt_sources:
        return None if not cands else (cands[0][1], cands[0][2])
    for _, anchor, cells in cands[:64]:
        tmp_blk = blocked | set(cells)
        ok_all = True
        for src_cells in belt_sources:
            hz = _belt_hazard_cells(world, ignore_cells=src_cells + cells)
            p, _ = _bfs_belt(world, src_cells, cells, tmp_blk, avoid=hz, max_len=56)
            if p is None:
                ok_all = False
                break
            tmp_blk = tmp_blk | set(p)
        if ok_all:
            return anchor, cells
    return None


def _pick_power_node_step(world, src_b: dict, dst_b: dict, blocked: set[tuple[int, int]]):
    sx = float(src_b.get("anchorX", src_b["x"])) + float(src_b.get("size", 1)) / 2.0
    sy = float(src_b.get("anchorY", src_b["y"])) + float(src_b.get("size", 1)) / 2.0
    dx = float(dst_b.get("anchorX", dst_b["x"])) + float(dst_b.get("size", 1)) / 2.0
    dy = float(dst_b.get("anchorY", dst_b["y"])) + float(dst_b.get("size", 1)) / 2.0
    w = world.world_w or 52
    h = world.world_h or 32
    max_step = 5.6 if src_b.get("block") == "power-node" else (5.6 + float(src_b.get("size", 1)) * 0.4)
    best = None
    for x in range(max(1, int(sx - 7)), min(w - 2, int(sx + 8))):
        for y in range(max(1, int(sy - 7)), min(h - 2, int(sy + 8))):
            if (x, y) in blocked or not world.buildable(x, y):
                continue
            d_src = math.hypot((x + 0.5) - sx, (y + 0.5) - sy)
            if d_src > max_step or d_src < 1.1:
                continue
            d_dst = math.hypot((x + 0.5) - dx, (y + 0.5) - dy)
            score = (d_dst, d_src, x, y)
            if best is None or score < best[0]:
                best = (score, (x, y))
    return None if best is None else best[1]


class Strategy:
    name = "fortress_counter"

    def on_ack(self, world, mem, ack):
        if ack.get("ok") or ack.get("endpoint") != "place":
            return
        params = ack.get("params") or {}
        try:
            fx, fy = int(params.get("x")), int(params.get("y"))
        except (TypeError, ValueError):
            return
        bl = mem.setdefault("blacklist", [])
        if [fx, fy] not in bl:
            bl.append([fx, fy])
        if len(bl) > 80:
            del bl[:-80]

    def _is_under_fire(self, world, x: float, y: float) -> bool:
        for eu in world.enemy_units():
            if eu.get("canBuild"):
                continue
            ex, ey = _entity_tile(eu)
            if abs(ex - x) + abs(ey - y) <= 9:
                return True
        return False

    def _path_under_fire(self, world, path: list[tuple[int, int]]) -> bool:
        return any(self._is_under_fire(world, px, py) for px, py in path)

    def _ensure_powered(self, world, target_b: dict, items: dict, blocked: set[tuple[int, int]]) -> list[dict]:
        if target_b.get("constructing") or target_b.get("powered") or not _can_afford(items, "power-node"):
            return []
        nodes = _count_own(world, "power-node")
        if any(n.get("constructing") for n in nodes) or len(nodes) >= 14:
            return []
        sources = [
            b for b in world.own(world.buildings)
            if not b.get("constructing")
            and b.get("block") in ("combustion-generator", "power-node", "silicon-smelter")
            and b.get("powered")
        ]
        if not sources:
            return []
        tx = float(target_b.get("anchorX", target_b["x"])) + float(target_b.get("size", 1)) / 2.0
        ty = float(target_b.get("anchorY", target_b["y"])) + float(target_b.get("size", 1)) / 2.0
        sources.sort(key=lambda b: math.hypot(
            (float(b.get("anchorX", b["x"])) + float(b.get("size", 1)) / 2.0) - tx,
            (float(b.get("anchorY", b["y"])) + float(b.get("size", 1)) / 2.0) - ty,
        ))
        nearest = sources[0]
        nx_c = float(nearest.get("anchorX", nearest["x"])) + float(nearest.get("size", 1)) / 2.0
        ny_c = float(nearest.get("anchorY", nearest["y"])) + float(nearest.get("size", 1)) / 2.0
        if nearest.get("block") == "power-node" and math.hypot(nx_c - tx, ny_c - ty) <= 5.8 + float(target_b.get("size", 1)) / 2.0:
            return []
        spot = _pick_power_node_step(world, nearest, target_b, blocked)
        if spot and not self._is_under_fire(world, spot[0], spot[1]):
            blocked.add(spot)
            return [actions.place(spot[0], spot[1], "power-node")]
        return []

    def _build_fortress_and_industry(self, world, mem, core: dict, items: dict, blocked: set[tuple[int, int]]):
        w = world.world_w or 52
        h = world.world_h or 32
        mid = (w / 2.0, h / 2.0)
        core_center = (int(core["x"]), int(core["y"]))
        core_cells = _b_cells(core)

        drills = _count_own(world, "mechanical-drill") + _count_own(world, "pneumatic-drill")
        smelters = _count_own(world, "silicon-smelter")
        presses = _count_own(world, "graphite-press")
        gens = _count_own(world, "combustion-generator")
        routers = _count_own(world, "router")
        duos = _count_own(world, "duo")
        arcs = _count_own(world, "arc")
        hails = _count_own(world, "hail")
        salvos = _count_own(world, "salvo")
        menders = _count_own(world, "mender")
        walls = _count_own(world, "copper-wall") + _count_own(world, "copper-wall-large")
        factories = _count_own(world, "ground-factory")

        drills_by_ore: dict[str, list[dict]] = {"copper": [], "lead": [], "coal": [], "sand": [], "titanium": []}
        for d in drills:
            o = _drill_ore(world, d)
            if o in drills_by_ore:
                drills_by_ore[o].append(d)

        # ── 1) 原版双铜钻 + 双铅钻入核 ──────────────────────────────────────
        if not drills_by_ore["copper"]:
            picked = _pick_drill(world, "copper", core_center, blocked)
            if picked and _can_afford(items, "mechanical-drill", extra_copper=10):
                anchor, cells, _ = picked
                av = _belt_hazard_cells(world, ignore_cells=core_cells)
                path, end_c = _bfs_belt(world, cells, core_cells, blocked | set(cells), avoid=av)
                if path is not None:
                    mem["stage"] = "fort_copper"
                    mem["note"] = f"要塞经济：铜矿钻机 @{anchor} + {len(path)} 格传送带入核"
                    return [actions.place(*anchor, "mechanical-drill")] + _belt_place_acts(path, end_c)
        else:
            for cu_d in drills_by_ore["copper"][:2]:
                cu_c = _b_cells(cu_d)
                if _manhattan((cu_d["x"], cu_d["y"]), core_center) <= 12 and not _belt_connected(world, cu_c, core_cells) and items.get("copper", 0) >= 6:
                    av = _belt_hazard_cells(world, ignore_cells=cu_c + core_cells)
                    path, end_c = _bfs_belt(world, cu_c, core_cells, blocked, avoid=av)
                    if path and not self._path_under_fire(world, path):
                        return _belt_place_acts(path, end_c)

        if not drills_by_ore["lead"]:
            picked = _pick_drill(world, "lead", core_center, blocked)
            if picked and _can_afford(items, "mechanical-drill", extra_copper=12):
                anchor, cells, _ = picked
                av = _belt_hazard_cells(world, ignore_cells=core_cells)
                path, end_c = _bfs_belt(world, cells, core_cells, blocked | set(cells), avoid=av)
                if path is not None and items.get("copper", 0) >= 12 + len(path):
                    mem["stage"] = "fort_lead"
                    mem["note"] = f"要塞经济：铅矿钻机 @{anchor} + {len(path)} 格传送带入核"
                    return [actions.place(*anchor, "mechanical-drill")] + _belt_place_acts(path, end_c)
        else:
            for pb_d in drills_by_ore["lead"][:2]:
                pb_c = _b_cells(pb_d)
                if not _belt_connected(world, pb_c, core_cells) and items.get("copper", 0) >= 8:
                    av = _belt_hazard_cells(world, ignore_cells=pb_c + core_cells)
                    path, end_c = _bfs_belt(world, pb_c, core_cells, blocked, avoid=av)
                    if path and not self._path_under_fire(world, path):
                        return _belt_place_acts(path, end_c)

        if len(drills_by_ore["copper"]) < 2 and _can_afford(items, "mechanical-drill", extra_copper=10):
            picked = _pick_drill(world, "copper", core_center, blocked, min_tiles=3)
            if picked and _manhattan(picked[0], core_center) <= 12:
                anchor, cells, _ = picked
                av = _belt_hazard_cells(world, ignore_cells=core_cells)
                path, end_c = _bfs_belt(world, cells, core_cells, blocked | set(cells), avoid=av)
                if path is not None and items.get("copper", 0) >= 12 + len(path):
                    mem["note"] = f"要塞扩容：二号铜钻 @{anchor} 入核"
                    return [actions.place(*anchor, "mechanical-drill")] + _belt_place_acts(path, end_c)

        if len(drills_by_ore["lead"]) < 2 and _can_afford(items, "mechanical-drill", extra_copper=12):
            picked = _pick_drill(world, "lead", core_center, blocked, min_tiles=3)
            if picked:
                anchor, cells, _ = picked
                av = _belt_hazard_cells(world, ignore_cells=core_cells)
                path, end_c = _bfs_belt(world, cells, core_cells, blocked | set(cells), avoid=av)
                if path is not None and items.get("copper", 0) >= 12 + len(path):
                    mem["note"] = f"要塞扩容：二号铅钻 @{anchor} 入核"
                    return [actions.place(*anchor, "mechanical-drill")] + _belt_place_acts(path, end_c)

        # ── 2) 三煤钻 + 三沙钻 + 核心旁硅电枢纽 ───────────────────────────────
        if len(drills_by_ore["coal"]) < 3:
            picked = _pick_drill(world, "coal", core_center, blocked, min_tiles=3)
            if picked and _can_afford(items, "mechanical-drill"):
                mem["note"] = f"要塞能源：建第 {len(drills_by_ore['coal']) + 1} 座煤矿钻机 @{picked[0]}"
                return [actions.place(*picked[0], "mechanical-drill")]

        if len(drills_by_ore["sand"]) < 3:
            picked = _pick_drill(world, "sand", core_center, blocked, min_tiles=3)
            if picked and _can_afford(items, "mechanical-drill"):
                mem["note"] = f"要塞工业：建第 {len(drills_by_ore['sand']) + 1} 座沙矿钻机 @{picked[0]}"
                return [actions.place(*picked[0], "mechanical-drill")]

        coal_d = drills_by_ore["coal"][0]
        sand_d = drills_by_ore["sand"][0]

        if not smelters:
            need_cu, need_pb = 59, 40
            if items.get("copper", 0) >= need_cu and items.get("lead", 0) >= need_pb:
                hub = _pick_smelter_hub(world, core_cells, blocked, (coal_d["x"], coal_d["y"]), (sand_d["x"], sand_d["y"]))
                if hub:
                    s_anchor, _, g_pos, f_pos, f_rot, r_pos = hub
                    mem["coal_router"] = list(r_pos)
                    mem["stage"] = "fort_silicon"
                    mem["note"] = f"建成原版防堵硅电枢纽：硅厂@{s_anchor} + 发电@{g_pos} + 煤分流@{r_pos}"
                    return [
                        actions.place(*s_anchor, "silicon-smelter"),
                        actions.place(*g_pos, "combustion-generator"),
                        actions.place(*f_pos, "conveyor", rot=f_rot),
                        actions.place(*r_pos, "router"),
                    ]
            else:
                mem["note"] = f"等待原版矿带蓄材（铜 {items.get('copper',0)}/{need_cu} 铅 {items.get('lead',0)}/{need_pb}）"
                return []

        smelter = smelters[0]
        s_cells = _b_cells(smelter)
        coal_router = None
        cr_saved = mem.get("coal_router")
        for r in routers:
            if (cr_saved and r["x"] == cr_saved[0] and r["y"] == cr_saved[1]) or any(
                nb in {(g["x"], g["y"]) for g in gens} for nb in _ortho(r["x"], r["y"])
            ):
                coal_router = r
                break

        # 先在煤分流器旁落放二号燃煤发电机 (+120/s)，若无空位则贴煤钻旁直建并用节点并网！
        if len(gens) < 2 and coal_router and _can_afford(items, "combustion-generator"):
            for rx, ry in _ortho(coal_router["x"], coal_router["y"]):
                if (rx, ry) not in blocked and world.buildable(rx, ry) and not self._is_under_fire(world, rx, ry):
                    mem["note"] = f"加建二号燃煤发电机 @{(rx, ry)}（供电 120/s 满足硅厂+兵工厂+防线）"
                    return [actions.place(rx, ry, "combustion-generator")]
            for cd in drills_by_ore["coal"]:
                for cx, cy in _b_cells(cd):
                    for nx, ny in _ortho(cx, cy):
                        if (nx, ny) not in blocked and world.buildable(nx, ny) and not self._is_under_fire(world, nx, ny):
                            mem["note"] = f"扩容发电：煤钻旁直建二号燃煤发电机 @{(nx, ny)}"
                            return [actions.place(nx, ny, "combustion-generator")]

        if coal_router:
            cr_c = [(coal_router["x"], coal_router["y"])]
            cr_trunk = _trunk_goal_cells(world, cr_c)
            for cd in drills_by_ore["coal"][:3]:
                if not _belt_connected(world, _b_cells(cd), cr_c):
                    av = _belt_hazard_cells(world, ignore_cells=_b_cells(cd) + cr_trunk)
                    path, end_c = _bfs_belt(world, _b_cells(cd), cr_trunk, blocked, avoid=av)
                    if path is not None and items.get("copper", 0) >= len(path) and not self._path_under_fire(world, path):
                        mem["note"] = f"铺设 {len(path)} 格煤带（T 型合流）点火双煤电与硅冶炼"
                        return _belt_place_acts(path, end_c)

        s_trunk = _trunk_goal_cells(world, s_cells)
        for sd in drills_by_ore["sand"][:3]:
            if not _belt_connected(world, _b_cells(sd), s_cells):
                av = _belt_hazard_cells(world, ignore_cells=_b_cells(sd) + s_trunk)
                path, end_c = _bfs_belt(world, _b_cells(sd), s_trunk, blocked, avoid=av)
                if path is not None and items.get("copper", 0) >= len(path) and not self._path_under_fire(world, path):
                    mem["note"] = f"铺设 {len(path)} 格沙带（T 型合流）通入硅冶炼厂"
                    return _belt_place_acts(path, end_c)

        # 确保发电机并入主电网
        if not smelter.get("constructing") and not smelter.get("powered"):
            p_acts = self._ensure_powered(world, smelter, items, blocked)
            if p_acts:
                return p_acts
        for g in gens:
            if not g.get("constructing") and not any(nb in set(s_cells) for nb in _ortho(g["x"], g["y"])):
                if len(_count_own(world, "power-node")) < 4 and _can_afford(items, "power-node"):
                    nodes = _count_own(world, "power-node")
                    if not any(math.hypot(n["x"] - g["x"], n["y"] - g["y"]) <= 6.2 for n in nodes):
                        spot = _pick_power_node_step(world, g, smelter, blocked)
                        if spot and not self._is_under_fire(world, spot[0], spot[1]):
                            mem["note"] = f"电力节点 @{spot} 并联燃煤发电机至主网"
                            return [actions.place(spot[0], spot[1], "power-node")]

        # ── 3) 前线实弹防线（前线铜钻直供 duo + 铜墙 + 电弧塔 arc + 原版 mender）
        far_cus = [d for d in drills_by_ore["copper"] if _manhattan((d["x"], d["y"]), core_center) > 12]
        if not far_cus and _can_afford(items, "mechanical-drill"):
            picked = _pick_drill(world, "copper", core_center, blocked, prefer_far=True)
            if picked and _manhattan(picked[0], core_center) > 12 and not self._is_under_fire(world, picked[0][0], picked[0][1]):
                mem["stage"] = "fort_front_cu"
                mem["note"] = f"前线铜矿落钻 @{picked[0]}，直供要塞炮台铜弹"
                return [actions.place(*picked[0], "mechanical-drill")]

        front_cu = far_cus[0] if far_cus else None

        if front_cu and len(duos) < 2 and _can_afford(items, "duo"):
            for cx, cy in _b_cells(front_cu):
                for nx, ny in _ortho(cx, cy):
                    if (nx, ny) not in blocked and world.buildable(nx, ny) and not self._is_under_fire(world, nx, ny):
                        acts = [actions.place(nx, ny, "duo")]
                        blocked.add((nx, ny))
                        wx = nx + (1 if mid[0] > nx else -1)
                        if (wx, ny) not in blocked and world.buildable(wx, ny) and items.get("copper", 0) >= 41:
                            acts.append(actions.place(wx, ny, "copper-wall"))
                        mem["stage"] = "fort_line1"
                        mem["note"] = f"实弹火网：前线铜钻直供 duo + 掩体墙 @{(nx, ny)}"
                        return acts

        if len(arcs) < 1 and _can_afford(items, "arc"):
            site = _pick_front_site(world, 1, core_center, mid, blocked, target_dist=11, band=3)
            if site and not self._is_under_fire(world, site[0][0], site[0][1]):
                mem["stage"] = "fort_arc"
                mem["note"] = f"部署原版电弧塔 arc @{site[0]}（11.25 格地面闪电链）"
                return [actions.place(*site[0], "arc")]
        elif arcs and not arcs[0].get("constructing") and not arcs[0].get("powered"):
            p_acts = self._ensure_powered(world, arcs[0], items, blocked)
            if p_acts:
                mem["note"] = "拉原版 6 格电力节点给前线电弧塔 arc 通电"
                return p_acts

        if len(menders) < 1 and _can_afford(items, "mender"):
            ref_p = (arcs[0]["x"], arcs[0]["y"]) if arcs else core_center
            site = _pick_front_site(world, 1, ref_p, mid, blocked, target_dist=3, band=2, prefer_rear=True)
            if site and not self._is_under_fire(world, site[0][0], site[0][1]):
                mem["note"] = f"部署原版修理器 mender @{site[0]}（25铜30铅，5格群修）"
                return [actions.place(*site[0], "mender")]
        elif menders and not menders[0].get("constructing") and not menders[0].get("powered"):
            p_acts = self._ensure_powered(world, menders[0], items, blocked)
            if p_acts:
                return p_acts

        # ── 4) 一号反击兵工厂（dagger：原版 50铜/120铅/80硅，耗电72/s）───────
        pb_cells = [c for d in drills_by_ore["lead"] for c in _b_cells(d)]
        if len(factories) < 1:
            if _can_afford(items, "ground-factory", extra_copper=20):
                site = _pick_front_site(
                    world, 3, (smelter["x"], smelter["y"]), mid, blocked,
                    target_dist=6, band=5, prefer_rear=False,
                    belt_sources=[s_cells, pb_cells],
                )
                if not site:
                    site = _pick_front_site(
                        world, 3, (smelter["x"], smelter["y"]), mid, blocked,
                        target_dist=7, band=6, prefer_rear=True,
                        belt_sources=[s_cells, pb_cells],
                    )
                if site and not self._is_under_fire(world, site[0][0], site[0][1]):
                    anchor, _ = site
                    rot = _rot_step(anchor[0] + 1, anchor[1] + 1, int(mid[0]), int(mid[1]))
                    mem["stage"] = "fort_factory1"
                    mem["note"] = f"反攻起步：一号兵工厂(dagger) @{anchor} 上线（50铜/120铅/80硅）"
                    return [actions.place(*anchor, "ground-factory", rot=rot, config="dagger")]
            else:
                mem["note"] = (
                    f"要塞防线就绪，攒原版兵工厂建材（硅 {items.get('silicon',0)}/80 "
                    f"铅 {items.get('lead',0)}/120 铜 {items.get('copper',0)}/70）"
                )
                return []

        for idx_f, fac in enumerate(factories):
            f_cells = _b_cells(fac)
            p_acts = self._ensure_powered(world, fac, items, blocked)
            if p_acts:
                mem["note"] = f"铺设电力节点给第 {idx_f + 1} 兵工厂通电"
                return p_acts
            if not _belt_connected(world, s_cells, f_cells) and items.get("copper", 0) >= 6:
                av = _belt_hazard_cells(world, ignore_cells=s_cells + f_cells)
                path, end_c = _bfs_belt(world, s_cells, f_cells, blocked, avoid=av)
                if path is not None and items.get("copper", 0) >= len(path) and not self._path_under_fire(world, path):
                    mem["note"] = f"铺设 {len(path)} 格零混料硅带通入第 {idx_f + 1} 兵工厂"
                    return _belt_place_acts(path, end_c)
            f_cfg = fac.get("config") or "dagger"
            sec_list = ["coal"] if f_cfg == "crawler" else (["lead", "titanium"] if f_cfg == "nova" else ["lead"])
            for want_sec in sec_list:
                sec_drills = drills_by_ore.get(want_sec) or []
                if sec_drills:
                    if want_sec == "coal" and len(sec_drills) >= 4:
                        sd_c = _b_cells(sec_drills[-1])
                    else:
                        sd_c = [c for d in sec_drills for c in _b_cells(d)]
                    if not _belt_connected(world, sd_c, f_cells) and items.get("copper", 0) >= 6:
                        av = _belt_hazard_cells(world, ignore_cells=sd_c + f_cells)
                        path, end_c = _bfs_belt(world, sd_c, f_cells, blocked, avoid=av)
                        if path is not None and items.get("copper", 0) >= len(path) and not self._path_under_fire(world, path):
                            mem["note"] = f"铺设 {len(path)} 格 {want_sec} 带通入第 {idx_f + 1} 兵工厂({f_cfg})"
                            return _belt_place_acts(path, end_c)

        # ── 5) 大型铜墙 + 独立 4 号煤钻 → 三号煤电 + 原版石墨机 + 石墨迫击炮 hail
        if len(walls) < 3 and _can_afford(items, "copper-wall-large"):
            site = _pick_front_site(world, 2, core_center, mid, blocked, target_dist=13, band=3)
            if site and not self._is_under_fire(world, site[0][0], site[0][1]):
                mem["note"] = f"重甲工事：前线立起 2×2 大型铜墙 @{site[0]}（1280 HP）"
                return [actions.place(*site[0], "copper-wall-large")]

        if len(drills_by_ore["coal"]) < 4 and _can_afford(items, "mechanical-drill"):
            picked = _pick_drill(world, "coal", core_center, blocked, min_tiles=2, prefer_far=True)
            if picked and not self._is_under_fire(world, picked[0][0], picked[0][1]):
                mem["note"] = f"开辟侧翼独立煤钻 @{picked[0]}，专供石墨机与三号煤电（零抢主电厂煤）"
                return [actions.place(*picked[0], "mechanical-drill")]

        if len(drills_by_ore["coal"]) >= 4 and len(gens) < 3 and _can_afford(items, "combustion-generator"):
            aux_c = drills_by_ore["coal"][-1]
            for cx, cy in _b_cells(aux_c):
                for nx, ny in _ortho(cx, cy):
                    if (nx, ny) not in blocked and world.buildable(nx, ny) and not self._is_under_fire(world, nx, ny):
                        mem["note"] = f"扩建三号燃煤发电 @{(nx, ny)}（总供电 180/s 支撑双厂与电弧塔）"
                        return [actions.place(nx, ny, "combustion-generator")]

        if len(drills_by_ore["coal"]) >= 4 and not presses and _can_afford(items, "graphite-press", extra_copper=14):
            aux_c = drills_by_ore["coal"][-1]
            aux_coal_cells = _b_cells(aux_c)
            site = _pick_front_site(world, 2, (aux_c["x"], aux_c["y"]), mid, blocked, target_dist=4, band=3, belt_sources=[aux_coal_cells])
            if site and not self._is_under_fire(world, site[0][0], site[0][1]):
                anchor, pcells = site
                av = _belt_hazard_cells(world, ignore_cells=aux_coal_cells + pcells)
                path, end_c = _bfs_belt(world, aux_coal_cells, pcells, blocked | set(pcells), avoid=av)
                if path is not None and items.get("copper", 0) >= 75 + len(path):
                    mem["stage"] = "fort_graphite"
                    mem["note"] = f"建原版石墨压块机 graphite-press @{anchor}，生产石墨弹与三阶钻建材"
                    return [actions.place(*anchor, "graphite-press")] + _belt_place_acts(path, end_c)
        elif presses:
            gp_c = _b_cells(presses[0])
            if not _belt_connected(world, gp_c, core_cells) and items.get("copper", 0) >= 8:
                av = _belt_hazard_cells(world, ignore_cells=gp_c + core_cells)
                path, end_c = _bfs_belt(world, gp_c, core_cells, blocked, avoid=av)
                if path and items.get("copper", 0) >= len(path) and not self._path_under_fire(world, path):
                    mem["note"] = f"铺设 {len(path)} 格石墨带入核"
                    return _belt_place_acts(path, end_c)
            if len(hails) < 1 and _can_afford(items, "hail", extra_copper=12):
                site = _pick_front_site(world, 1, (presses[0]["x"], presses[0]["y"]), mid, blocked, target_dist=4, band=3)
                if site and not self._is_under_fire(world, site[0][0], site[0][1]):
                    anchor, hcells = site
                    av = _belt_hazard_cells(world, ignore_cells=gp_c + hcells)
                    path, end_c = _bfs_belt(world, gp_c, hcells, blocked | set(hcells), avoid=av, max_len=16)
                    if path is not None and items.get("copper", 0) >= 40 + len(path):
                        mem["note"] = f"超远程原版炮兵：迫击炮 hail @{anchor}（29.4 格射程 + 真实石墨弹带！）"
                        return [actions.place(*anchor, "hail")] + _belt_place_acts(path, end_c)

        # ── 6) 二号反击兵工厂（crawler 快速爆兵）+ 气动钻采钛解锁 salvo/nova ──
        if len(factories) < 2 and len(drills_by_ore["coal"]) >= 4 and _can_afford(items, "ground-factory", extra_copper=22):
            aux_coal_cells = _b_cells(drills_by_ore["coal"][-1])
            cfg2 = "crawler"
            site = _pick_front_site(
                world, 3, (smelter["x"], smelter["y"]), mid, blocked,
                target_dist=6, band=5, prefer_rear=False,
                belt_sources=[s_cells, aux_coal_cells],
            )
            if not site:
                cfg2 = "dagger"
                site = _pick_front_site(
                    world, 3, (smelter["x"], smelter["y"]), mid, blocked,
                    target_dist=6, band=5, prefer_rear=False,
                    belt_sources=[s_cells, pb_cells],
                )
            if site and not self._is_under_fire(world, site[0][0], site[0][1]):
                anchor, _ = site
                rot = _rot_step(anchor[0] + 1, anchor[1] + 1, int(mid[0]), int(mid[1]))
                mem["stage"] = "counter_prod"
                mem["note"] = f"反攻军工：二号兵工厂({cfg2}) @{anchor} 上线！"
                return [actions.place(*anchor, "ground-factory", rot=rot, config=cfg2)]

        if not drills_by_ore["titanium"] and _can_afford(items, "pneumatic-drill", extra_copper=12):
            picked = _pick_drill(world, "titanium", core_center, blocked, min_tiles=2)
            if picked and not self._is_under_fire(world, picked[0][0], picked[0][1]):
                anchor, cells, _ = picked
                av = _belt_hazard_cells(world, ignore_cells=core_cells)
                path, end_c = _bfs_belt(world, cells, core_cells, blocked | set(cells), avoid=av)
                if path is not None and items.get("copper", 0) >= 18 + len(path):
                    mem["note"] = f"三阶采钛：气动钻 @{anchor} + {len(path)} 格钛带入核，解锁 salvo 重炮"
                    return [actions.place(*anchor, "pneumatic-drill")] + _belt_place_acts(path, end_c)

        if front_cu and len(salvos) < 1 and _can_afford(items, "salvo", extra_copper=12):
            site = _pick_front_site(world, 2, (front_cu["x"], front_cu["y"]), mid, blocked, target_dist=3, band=2)
            if site and not self._is_under_fire(world, site[0][0], site[0][1]):
                anchor, scells = site
                av = _belt_hazard_cells(world, ignore_cells=_b_cells(front_cu) + scells)
                path, end_c = _bfs_belt(world, _b_cells(front_cu), scells, blocked | set(scells), avoid=av, max_len=14)
                if path is not None:
                    mem["stage"] = "fort_salvo"
                    mem["note"] = f"原版重炮上线：2×2 齐射炮 salvo @{anchor}（23.75 格四连发）"
                    return [actions.place(*anchor, "salvo")] + _belt_place_acts(path, end_c)

        return []

    def _command_counterattack(self, world, mem, core_center: tuple[int, int]):
        if world.tick - mem.get("last_cmd_tick", -9999) < 80:
            return []

        w = world.world_w or 52
        h = world.world_h or 32
        own_u = world.own(world.units)
        combat = [u for u in own_u if not u.get("canBuild") and u.get("id") is not None]
        if not combat:
            return []

        ec = world.enemy_cores()
        eb = world.enemy_buildings()
        eu = world.enemy_units()
        if ec:
            mem["enemy_core"] = list(_entity_tile(ec[0]))

        intruders = []
        for u in eu:
            ux, uy = _entity_tile(u)
            d = _manhattan((ux, uy), core_center)
            if d <= 17:
                prio = 0 if u.get("type") in ("crawler", "nova") else 1
                intruders.append((prio, d, ux, uy))
        intruders.sort()

        blitz = mem.get("counter_blitz", False)
        unit_types = {u.get("type") for u in combat}
        blitz_need = 7 if world.tick < 60 * 300 else (8 if len(unit_types) < 2 else 10)
        if len(combat) != mem.get("last_combat_n", -1):
            mem["last_combat_n"] = len(combat)
            mem["last_combat_grow_tick"] = world.tick
        blitz_stalled = (
            len(combat) >= 7
            and (world.tick - mem.get("last_combat_grow_tick", world.tick)) >= 60 * 25
        )
        if not blitz and (len(combat) >= blitz_need or blitz_stalled):
            blitz = True
            mem["counter_blitz"] = True
        elif blitz and len(combat) <= 1:
            blitz = False
            mem["counter_blitz"] = False

        mem["last_cmd_tick"] = world.tick

        if intruders and not blitz:
            _, _, ex, ey = intruders[0]
            mem["stage"] = "fort_defend"
            mem["note"] = f"要塞绞杀：配合炮塔围歼入侵敌军 @({ex},{ey})（守备×{len(combat)}）"
            return [actions.command("attack", [u["id"] for u in combat], x=ex, y=ey)]

        if not blitz:
            rx = int(core_center[0] + (w / 2.0 - core_center[0]) * 0.40)
            ry = int(core_center[1])
            mem["stage"] = "fort_charge"
            mem["note"] = f"固守蓄势：要塞内集结反击兵团（{len(combat)}/{blitz_need}）"
            return [actions.command("move", [u["id"] for u in combat], x=rx, y=ry)]

        mirror = (max(4, min(w - 5, w - 1 - core_center[0])), max(4, min(h - 5, h - 1 - core_center[1])))
        if ec:
            tx, ty = _entity_tile(ec[0])
            label = "敌方核心"
        elif eb:
            eb_sorted = sorted(
                eb,
                key=lambda b: (
                    0 if str(b.get("block", "")).startswith("core") else
                    1 if b.get("block") in ("ground-factory", "salvo", "duo", "hail", "silicon-smelter") else 2,
                    _manhattan(_entity_tile(b), core_center),
                ),
            )
            tx, ty = _entity_tile(eb_sorted[0])
            label = eb_sorted[0].get("block", "敌建筑")
        elif mem.get("enemy_core"):
            tx, ty = mem["enemy_core"][0], mem["enemy_core"][1]
            label = "敌方核心"
        else:
            tx, ty = mirror
            label = "敌方镜像基地"

        world.request_map(tx - 14, ty - 14, 28, 28)
        mem["stage"] = "counter_blitz"
        mem["note"] = f"铁桶反击总攻！{len(combat)} 单位全线平推 {label} @({tx},{ty})"
        return [actions.command("attack", [u["id"] for u in combat], x=tx, y=ty)]

    def decide(self, world, mem):
        if not world.tiles_settled:
            mem["note"] = "要塞态势扫描中…"
            return []
        cores = world.cores()
        if not cores:
            mem["note"] = "要塞失守"
            return []

        core = cores[0]
        core_center = (int(core["x"]), int(core["y"]))
        items = _core_items(world)
        blacklist = {tuple(p) for p in mem.get("blacklist", [])}
        blocked = _occupied_cells(world) | blacklist

        acts = []
        b_acts = self._build_fortress_and_industry(world, mem, core, items, blocked)
        if b_acts:
            acts.extend(b_acts)
        c_acts = self._command_counterattack(world, mem, core_center)
        if c_acts:
            acts.extend(c_acts)
        return acts

    def teardown(self, world):
        pass
