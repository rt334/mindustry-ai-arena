"""参考策略 #2：**真的产出**的最小生产线。

`demo.py` 只证明「下单 → 建成」这一环节通；它产不出任何东西，
所以拿它做对照实验时指标恒为 0，什么都测不出来。
这个策略补上另一半：**从接口自己找矿 → 建钻机 → 建输送 → 货进核心**。

它只用 `world` 快照里本来就有的信息：

- 己方核心的 `anchorX/anchorY/size`（`/buildings`，多格方块的真实占位）
- `/map` 每格的 `drop`（该格矿脉掉落什么物品）与 `block`（是否已被占）

**没有任何硬编码坐标、地图名、矿种。** 换一张图、换一个核心位置，
它照样工作 —— 这不是「知道答案」，是「会用眼睛」。

## 决策顺序

1. 还没下单：把视野内每格矿脉，展开成它可能属于的 4 个 2×2 钻机占地，
   筛掉有格子不可建的，按「离核心多近」打分，挑最优的建钻机。
2. 占地不与核心正交相邻 → 还要铺输送线。用多源 BFS 在可建格上找一条
   从钻机旁边的格子到核心旁边的格子的最短路，逐格算朝向。
3. 每格只下一次单（记进 `mem`），此后只观察、不重复排队。

`rot`：0 东 / 1 南 / 2 西 / 3 北，顺时针（见 `bots/actions.py`）。

## 可调参数

`PREFER_ADJACENT`：钻机占地优先「贴着核心」（不用铺输送），还是优先
「不贴核心」（必须铺输送）。后者不是炫技 —— 它是对照实验里
「一条有输送的产线」那一组，用来区分「建了一台钻机」和「建了一条线」。
"""
from __future__ import annotations

from collections import deque

from .. import actions

# 钻机边长（格）。改成别的钻机时要一起改 —— 但**不要**在这里写它的产率，
# 那要靠接口实测（`/drill` 给 `itemsPerSecond`）。
DRILL_SIZE = 2
DRILL_BLOCK = "mechanical-drill"
BELT_BLOCK = "conveyor"

PREFER_ADJACENT = True      # False = 只考虑不贴核心的占地，强制铺输送

MAX_BELT = 40               # 输送线最长几格，超了换目标（别铺一条走不到头的线）


# ---------------------------------------------------------------- 几何

def _footprint(ax, ay, n):
    """左上角 (ax,ay)、边长 n 的方块占的全部格子。"""
    return [(x, y) for y in range(ay, ay + n) for x in range(ax, ax + n)]


def _ortho(x, y):
    """四邻。**不含对角** —— 传送带只认四邻，对角相接在物理上接不上。"""
    return [(x + 1, y), (x, y + 1), (x - 1, y), (x, y - 1)]


def _manhattan(a, b):
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


def _rot_toward(fx, fy, tx, ty):
    """从 (fx,fy) 指向四邻 (tx,ty) 的 `rot`；不是四邻就返回 None。"""
    dx, dy = tx - fx, ty - fy
    if dx == 1 and dy == 0:
        return 0        # 东
    if dx == 0 and dy == 1:
        return 1        # 南
    if dx == -1 and dy == 0:
        return 2        # 西
    if dx == 0 and dy == -1:
        return 3        # 北
    return None


def _touches(cells, others):
    """`cells` 里有没有哪格与 `others` 里哪格正交相邻。"""
    other = set(others)
    for c in cells:
        for n in _ortho(*c):
            if n in other:
                return True
    return False


def _route(world, start_cells, goal_cells, blocked):
    """多源 BFS：从 `start_cells` 里任一格走到 `goal_cells` 的相邻格。

    返回 `(path, goal_cell)`：`path` 是传送带占的格子序列（首格贴着钻机，
    末格贴着 `goal_cell`，逐格朝下一格）；找不到返回 `(None, None)`。

    为什么要最短路而不是「先横后纵」：那张直线近似会在拐角撞上核心自己的
    占地或者别的建筑，而接口对「建在已有方块上」只回一个失败 ——
    等你发现时队列已经堵了一串。BFS 顺手就把绕行解决了。
    """
    if not start_cells or not goal_cells:
        return None, None
    goal = set(goal_cells)
    # 目标：任一格的邻居，且这格自己可建
    goal_tiles = {}
    for g in goal_cells:
        for n in _ortho(*g):
            if n in blocked or n in goal:
                continue
            if not world.buildable(*n):
                continue
            goal_tiles.setdefault(n, g)

    starts = [c for c in start_cells
              if c not in blocked and world.buildable(*c)]
    if not starts:
        return None, None

    prev = {s: None for s in starts}
    q = deque(starts)
    hit = None
    while q:
        cur = q.popleft()
        if cur in goal_tiles:
            hit = cur
            break
        # 深度上限：别在开阔地上摊开一整张图
        depth = 0
        p = cur
        while prev.get(p) is not None:
            p = prev[p]
            depth += 1
        if depth >= MAX_BELT:
            continue
        for n in _ortho(*cur):
            if n in prev or n in blocked:
                continue
            if not world.buildable(*n):
                continue
            prev[n] = cur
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


# ---------------------------------------------------------------- 选点

def _drill_spots(world):
    """视野内所有「钻机能落脚」的占地。

    返回 `[(anchor_x, anchor_y, cells, ore_count, ore_item)]`。

    一个矿格属于 4 个可能的 2×2 占地（它可以是其中任一格），所以要按 4 个
    偏移展开 —— 只试「矿格当左上角」会漏掉大部分实际可建的位置（实测：
    贴核心的那一格只有把钻机往下挪一格才放得下）。
    """
    out = []
    core_cells = set()
    cores = world.cores()
    for c in cores:
        ax, ay = c.get("anchorX", c["x"]), c.get("anchorY", c["y"])
        core_cells.update(_footprint(ax, ay, c.get("size", 1)))

    seen = set()
    for (tx, ty), t in world.all_tiles():
        if not t.get("drop"):
            continue
        if t.get("block") != "air":
            continue
        for ox, oy in ((0, 0), (-1, 0), (0, -1), (-1, -1)):
            ax, ay = tx + ox, ty + oy
            if (ax, ay) in seen:
                continue
            cells = _footprint(ax, ay, DRILL_SIZE)
            if any(c in core_cells for c in cells):
                continue
            if not all(world.buildable(*c) for c in cells):
                continue
            seen.add((ax, ay))
            ore = [c for c in cells
                   if (world.tile(*c) or {}).get("drop")]
            out.append((ax, ay, cells, len(ore),
                        (world.tile(*ore[0]) or {}).get("drop") if ore else ""))
    return out, core_cells


def _pick(world, mem):
    """挑一处占地。返回 `(anchor, cells)` 或 `(None, 原因)`。"""
    spots, core_cells = _drill_spots(world)
    if not spots:
        return None, "视野内没有可建钻机的矿格"

    def score(s):
        ax, ay, cells, ore_count, _item = s
        d = min(_manhattan(c, k) for c in cells for k in core_cells)
        # 末尾的 (ax, ay) 是**决定性**的平局判据，不是装饰：
        # 没有它，同分的候选按 `world.all_tiles()` 的遍历顺序决定 ——
        # 而那是 `/map` 到达顺序，每次运行都可能不同。实测后果：
        # 同一条件三次跑出了 sand / lead / coal 三种矿，产量根本不可比。
        # LLM 迭代策略时更是灾难：改了一行，结果变了，但不知道是改对了还是摇到了别的目标。
        return (d, -ore_count, ax, ay)

    adj = [s for s in spots if _touches(s[2], core_cells)]
    far = [s for s in spots if not _touches(s[2], core_cells)]
    pool = adj if (PREFER_ADJACENT and adj) else far
    if not pool:
        pool = far or adj
    if not pool:
        return None, "没有符合偏好方向的占地"
    pool.sort(key=score)
    ax, ay, cells, ore_count, item = pool[0]
    tiles = world.all_tiles()
    xs = [k[0] for k, _ in tiles]
    ys = [k[1] for k, _ in tiles]
    cores_now = world.cores()
    mem["picked"] = {"anchor": (ax, ay), "ore": item,
                     "oreTiles": ore_count, "adjacent": _touches(cells, core_cells),
                     "candidates": len(spots),
                     "cores": [(c.get("x"), c.get("y"), c.get("anchorX"),
                                c.get("anchorY"), c.get("size")) for c in cores_now],
                     "coreCells": len(core_cells),
                     "buildings": len(world.buildings),
                     "win": (min(xs), min(ys), max(xs), max(ys), len(tiles)) if xs else None}
    return (ax, ay, cells), None


# ---------------------------------------------------------------- 策略

class Strategy:
    name = "miner"

    def setup(self, world):
        pass

    def decide(self, world, mem):
        cores = world.cores()
        if not cores:
            mem.setdefault("note", "还没有核心")
            return []
        if not world.tiles_loaded:
            mem["note"] = "等地形缓存（/map）"
            return []
        if not world.tiles_settled:
            # 只等 `tiles_loaded` 是不够的：刚换图那几帧迷雾位图还没算满视野圈，
            # 快照是残缺的。拿残缺快照选址，同一张图会选出不同的矿
            # （实测同条件跑出 copper / sand / coal 三种目标）——
            # 那不是策略不稳，是它看到的东西不一样。
            mem["note"] = "等视野稳定（/map 连续两次一样）"
            return []

        # ① 挑点 + 建钻机（只下一次单，`mem` 记住）
        if "drill_at" not in mem:
            got, why = _pick(world, mem)
            if got is None:
                mem["note"] = why
                return []
            ax, ay, cells = got
            mem["drill_at"] = (ax, ay)
            mem["drill_cells"] = cells
            mem["sent_tick"] = world.tick
            mem["note"] = f"下单钻机 @({ax},{ay}) {mem['picked']}"
            return [actions.place(ax, ay, DRILL_BLOCK)]

        ax, ay = mem["drill_at"]
        cells = mem["drill_cells"]

        # ② 回读：钻机真的出现了吗（`/place` 返回 ok 只是入队）
        built = world.block_at(*_center(cells))
        if built is None or built.get("block") != DRILL_BLOCK:
            if world.tick - mem.get("sent_tick", 0) > 60 * 15:
                mem["note"] = f"钻机 @({ax},{ay}) 下单 15 秒仍未建成"
                mem["drill_failed"] = True
            return []

        # ③ 贴核心就不用铺线；否则铺一条到核心旁边的最短路
        if mem.get("belts_sent") or mem.get("belts_done"):
            return []
        core_cells = set()
        for c in cores:
            cx0, cy0 = c.get("anchorX", c["x"]), c.get("anchorY", c["y"])
            core_cells.update(_footprint(cx0, cy0, c.get("size", 1)))
        if _touches(cells, core_cells):
            mem["belts_done"] = True
            mem["note"] = "钻机贴核心，无需输送线"
            return []

        blocked = set(cells) | core_cells
        path, goal = _route(world, [n for c in cells for n in _ortho(*c)],
                            list(core_cells), blocked)
        if not path:
            mem["note"] = "找不到从钻机到核心的输送路线"
            mem["belt_failed"] = True
            return []

        acts = []
        for i, (fx, fy) in enumerate(path):
            tx, ty = path[i + 1] if i + 1 < len(path) else goal
            rot = _rot_toward(fx, fy, tx, ty)
            if rot is None:
                mem["note"] = f"路线在 ({fx},{fy}) 断层，放弃"
                mem["belt_failed"] = True
                return []
            acts.append(actions.place(fx, fy, BELT_BLOCK, rot=rot))
        mem["belts_sent"] = True
        mem["belt_len"] = len(acts)
        mem["note"] = f"铺输送 {len(acts)} 格 → 核心 ({goal})"
        return acts

    def teardown(self, world):
        pass


def _center(cells):
    """多格方块在 `/buildings` 里的 `x,y`。

    实测：`x,y = anchor + (size-1)//2` —— 核心 `size=5` 是 `anchor+2`
    （`59,102 → 61,104`），钻机 `size=2` 是 `anchor+0`（`61,107 → 61,107`），
    也就是**偶数尺寸的中心与左上角重合**。别按 `anchor + size//2` 推，
    2×2 会偏一格，回读永远查不到自己的钻机。
    """
    ax, ay = cells[0]
    n = DRILL_SIZE
    o = (n - 1) // 2
    return (ax + o, ay + o)
