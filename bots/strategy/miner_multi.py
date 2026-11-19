"""基准策略 #3：多台钻机共用一条输送线。

`miner.py` 只放一台钻机。这一版在**同一条输送线**旁边再放钻机：

1. 先像 `miner` 那样选一个矿区、放第一台钻机；
2. 从钻机到核心铺一条输送带（BFS 最短路）；
3. 沿这条输送带，在**与输送带相邻**、**地上有矿**、**可建**的 2×2 占地上继续放钻机。
   钻机向四邻卸货（见 ENGINE-NOTES §37.1），所以挨着输送带就能把货送进去。

一切只用 `world` 快照：没有坐标、没有矿种、没有地图名。

此文件**自包含**（几何小工具是复制的，不从 `miner.py` 导入）：
策略是热加载的，LLM 改 `miner.py` 不能把这个文件一起弄坏。

可调参数（LLM 改这些常量，再用 `drive/arena-eval.py` 比）：
- `MAX_DRILLS`：最多几台钻机（含第一台）。
- `MIN_ORE_TILES`：一台钻机占地内至少几格矿才值得放（格数越少，产率越低，见 ENGINE-NOTES §37.2）。
"""
from __future__ import annotations

from collections import deque

from .. import actions

DRILL_SIZE = 2
DRILL_BLOCK = "mechanical-drill"
BELT_BLOCK = "conveyor"

MAX_DRILLS = 4              # 含第一台
MIN_ORE_TILES = 2           # 占地内至少几格矿才放（1 格的钻机产率只有 0.1/s）
MAX_BELT = 40               # 输送线最长几格


# ---------------------------------------------------------------- 几何

def _footprint(ax, ay, n):
    return [(x, y) for y in range(ay, ay + n) for x in range(ax, ax + n)]


def _ortho(x, y):
    return [(x + 1, y), (x, y + 1), (x - 1, y), (x, y - 1)]


def _manhattan(a, b):
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


def _rot_toward(fx, fy, tx, ty):
    dx, dy = tx - fx, ty - fy
    if dx == 1 and dy == 0:
        return 0
    if dx == 0 and dy == 1:
        return 1
    if dx == -1 and dy == 0:
        return 2
    if dx == 0 and dy == -1:
        return 3
    return None


def _touches(cells, others):
    other = set(others)
    for c in cells:
        for n in _ortho(*c):
            if n in other:
                return True
    return False


def _core_cells(world):
    s = set()
    for c in world.cores():
        ax, ay = c.get("anchorX", c["x"]), c.get("anchorY", c["y"])
        s.update(_footprint(ax, ay, c.get("size", 1)))
    return s


def _route(world, start_cells, goal_cells, blocked):
    """多源 BFS，返回 `(path, goal_cell)`；找不到返回 `(None, None)`。"""
    if not start_cells or not goal_cells:
        return None, None
    goal = set(goal_cells)
    goal_tiles = {}
    for g in goal_cells:
        for n in _ortho(*g):
            if n in blocked or n in goal:
                continue
            if not world.buildable(*n):
                continue
            goal_tiles.setdefault(n, g)
    starts = [c for c in start_cells if c not in blocked and world.buildable(*c)]
    if not starts:
        return None, None
    prev = {s: None for s in starts}
    depth = {s: 0 for s in starts}
    q = deque(starts)
    hit = None
    while q:
        cur = q.popleft()
        if cur in goal_tiles:
            hit = cur
            break
        if depth[cur] >= MAX_BELT:
            continue
        for n in _ortho(*cur):
            if n in prev or n in blocked or not world.buildable(*n):
                continue
            prev[n] = cur
            depth[n] = depth[cur] + 1
            q.append(n)
    if hit is None:
        return None, None
    path = []
    cur = hit
    while cur is not None:
        path.append(cur)
        cur = prev[cur]
    path.reverse()
    return path, goal_tiles[hit]


def _ore_count(world, cells):
    return sum(1 for c in cells if (world.tile(*c) or {}).get("drop"))


def _ore_item(world, cells):
    for c in cells:
        d = (world.tile(*c) or {}).get("drop")
        if d:
            return d
    return ""


def _spots_near(world, belt_cells, taken, core_cells):
    """与「汇流点」相邻、地上有矿、可建、不与已占用重叠的 2×2 占地，按矿格数降序。

    汇流点 = 输送带 ∪ 核心。第一台钻机若本身贴着核心，就没有输送带，
    这时核心自己就是汇流点（钻机直接卸进核心，见 ENGINE-NOTES §37.1）。
    一个占地只要**至少一格与汇流点正交相邻**，就能把货送进去。
    """
    sinks = list(belt_cells) + list(core_cells)
    belt = set(belt_cells)
    seen = set()
    out = []
    for bx, by in sinks:
        for nx, ny in _ortho(bx, by):
            for ox, oy in ((0, 0), (-1, 0), (0, -1), (-1, -1)):
                ax, ay = nx + ox, ny + oy
                if (ax, ay) in seen:
                    continue
                seen.add((ax, ay))
                cells = _footprint(ax, ay, DRILL_SIZE)
                if any(c in belt or c in taken or c in core_cells for c in cells):
                    continue
                if not all(world.buildable(*c) for c in cells):
                    continue
                if not _touches(cells, sinks):
                    continue
                n_ore = _ore_count(world, cells)
                if n_ore < MIN_ORE_TILES:
                    continue
                out.append((ax, ay, cells, n_ore))
    out.sort(key=lambda s: (-s[3], s[0], s[1]))     # 矿多优先，平局按坐标 → 确定性
    return out


def _pick_first(world, core_cells):
    """第一台钻机：与 `miner` 同一套打分（贴核心优先，其次矿多，最后坐标）。"""
    best = None
    seen = set()
    for (tx, ty), t in world.all_tiles():
        if not t.get("drop") or t.get("block") != "air":
            continue
        for ox, oy in ((0, 0), (-1, 0), (0, -1), (-1, -1)):
            ax, ay = tx + ox, ty + oy
            if (ax, ay) in seen:
                continue
            seen.add((ax, ay))
            cells = _footprint(ax, ay, DRILL_SIZE)
            if any(c in core_cells for c in cells):
                continue
            if not all(world.buildable(*c) for c in cells):
                continue
            n_ore = _ore_count(world, cells)
            if n_ore < MIN_ORE_TILES:
                continue
            d = min(_manhattan(c, k) for c in cells for k in core_cells)
            key = (d, -n_ore, ax, ay)
            if best is None or key < best[0]:
                best = (key, ax, ay, cells)
    return None if best is None else (best[1], best[2], best[3])


# ---------------------------------------------------------------- 策略

class Strategy:
    name = "miner-multi"

    def setup(self, world):
        pass

    def decide(self, world, mem):
        if not world.cores():
            mem.setdefault("note", "还没有核心")
            return []
        if not world.tiles_loaded:
            mem["note"] = "等地形缓存（/map）"
            return []
        if not world.tiles_settled:
            mem["note"] = "等视野稳定（/map 连续两次一样）"
            return []

        core_cells = _core_cells(world)

        # ① 第一台钻机
        if "drills" not in mem:
            got = _pick_first(world, core_cells)
            if got is None:
                mem["note"] = "视野内没有合格的钻机占地"
                return []
            ax, ay, cells = got
            mem["drills"] = [(ax, ay)]
            mem["picked"] = {"anchor": (ax, ay), "ore": _ore_item(world, cells),
                             "oreTiles": _ore_count(world, cells),
                             "adjacent": _touches(cells, core_cells)}
            mem["drill_cells"] = [cells]
            mem["sent_tick"] = world.tick
            mem["note"] = f"第 1 台钻机 @({ax},{ay}) 矿格 {_ore_count(world, cells)}"
            return [actions.place(ax, ay, DRILL_BLOCK)]

        drills = mem["drills"]
        dcells = mem["drill_cells"]

        # ② 等第一台建成（回读，/place 只是入队）
        if not mem.get("first_built"):
            b = world.block_at(*_center(dcells[0]))
            if b is None or b.get("block") != DRILL_BLOCK:
                if world.tick - mem.get("sent_tick", 0) > 60 * 15:
                    mem["note"] = "第一台钻机 15 秒仍未建成，放弃"
                    mem["failed"] = True
                return []
            mem["first_built"] = True

        # ③ 第一条输送线（只铺一次）
        if not mem.get("belt_done"):
            if _touches(dcells[0], core_cells):
                mem["belt_done"] = True
                mem["belt"] = []
                mem["note"] = "第一台贴核心，不需要输送线"
            else:
                blocked = set(dcells[0]) | core_cells
                path, goal = _route(world, [n for c in dcells[0] for n in _ortho(*c)],
                                    list(core_cells), blocked)
                if not path:
                    mem["note"] = "找不到到核心的输送路线"
                    mem["failed"] = True
                    return []
                acts = []
                for i, (fx, fy) in enumerate(path):
                    tx, ty = path[i + 1] if i + 1 < len(path) else goal
                    rot = _rot_toward(fx, fy, tx, ty)
                    if rot is None:
                        mem["note"] = f"路线在 ({fx},{fy}) 断层，放弃"
                        mem["failed"] = True
                        return []
                    acts.append(actions.place(fx, fy, BELT_BLOCK, rot=rot))
                mem["belt"] = list(path)
                mem["belt_done"] = True
                mem["note"] = f"铺第一条输送 {len(acts)} 格"
                return acts

        # ④ 沿输送线加钻机（一次只加一台，等它建成再加下一台）
        if mem.get("failed") or len(drills) >= MAX_DRILLS:
            return []
        if mem.get("pending") is not None:
            ax, ay = mem["pending"]
            b = world.block_at(*_center(_footprint(ax, ay, DRILL_SIZE)))
            if b is not None and b.get("block") == DRILL_BLOCK:
                drills.append((ax, ay))
                dcells.append(_footprint(ax, ay, DRILL_SIZE))
                mem["pending"] = None
            elif world.tick - mem.get("pending_tick", 0) > 60 * 15:
                mem["note"] = f"钻机 @({ax},{ay}) 15 秒未建成，跳过该位置"
                mem.setdefault("skip", []).append((ax, ay))
                mem["pending"] = None
            else:
                return []

        if mem.get("pending") is None:
            belt = mem.get("belt") or []
            taken = {c for cs in dcells for c in cs}
            skip = set(map(tuple, mem.get("skip", [])))
            cands = [s for s in _spots_near(world, belt, taken, core_cells)
                     if (s[0], s[1]) not in skip]
            if not cands:
                mem["note"] = f"输送线旁已没有合格占地（钻机 {len(drills)} 台）"
                mem["failed"] = False
                mem["done"] = True
                return []
            ax, ay, cells, n_ore = cands[0]
            mem["pending"] = (ax, ay)
            mem["pending_tick"] = world.tick
            mem["note"] = f"第 {len(drills) + 1} 台钻机 @({ax},{ay}) 矿格 {n_ore}"
            return [actions.place(ax, ay, DRILL_BLOCK)]
        return []

    def teardown(self, world):
        pass


def _center(cells):
    ax, ay = cells[0]
    o = (DRILL_SIZE - 1) // 2
    return (ax + o, ay + o)
