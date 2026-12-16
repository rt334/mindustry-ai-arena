"""基准策略 #4（A3 多步策略样本）：钻机 + 燃煤发电 + 硅冶炼厂 + 共享煤线。

为什么需要它（`docs/TODO.md` §17.11 A3 / §17.13）：
`miner` 和 `miner_multi` 都只有「找矿 → 放钻机」一层，在 `glacier` 换图测试里
已经暴露结构天花板（输送线旁没占地时 `miner_multi` 退化成 `miner`）。
这一版引入**真正的多步依赖与工程取舍**：

1. **选址协同**：在核心旁找一组紧邻位置放置 `silicon-smelter`（2×2，直接卸货进核心）
   和 `combustion-generator`（1×1，紧贴冶炼厂直接供电，免 `power-node`，
   见 `ENGINE-NOTES.md` §29，同时避开 `solar-panel` 要硅的死循环）。
   若紧贴位不可得，则回退到「近核心空位 + 短输出带 + 电力节点」。
2. **双原料采集 + 共享煤线**：
   - 在附近煤矿放 `mechanical-drill`（优先 4 格全煤），铺煤带到分流点（`router`），
     **一条煤干线同时供给燃煤发电机与硅冶炼厂**（共享物流结构，不再一条设备拉一条专线）。
   - 在附近沙地（`drop == "sand"`）放 `mechanical-drill`，铺沙带进冶炼厂另一侧，
     绕开已有煤带，防止混料顶死。
3. **顺序严格**：煤钻 → 燃煤发电机 → 共享煤线 → 沙钻 → 硅冶炼厂 → 沙线（→ 若不贴核则接出料带）
   → 沿煤/沙/铜线继续扩建钻机并监控 `/stalls`。

一切只用 `world` 快照（`tile.drop` / `buildable` / `cores` / `buildings` / `stalls`），
零硬编码坐标、零地图名假设，自包含可热加载。

可调参数（供 LLM 迭代实验，再用 `drive/arena-eval.py --contenders miner_multi,silicon_line` 比）：
- `MIN_ORE_TILES`：钻机占地内最少矿格数
- `MAX_BELT`：单条输送带最大 BFS 长度
- `EXTRA_DRILLS`：硅线建成后，沿现有干线或核心额外扩建几台钻机
"""
from __future__ import annotations

from collections import deque

from .. import actions

DRILL_BLOCK = "mechanical-drill"
DRILL_SIZE = 2
SMELTER_BLOCK = "silicon-smelter"
SMELTER_SIZE = 2
GEN_BLOCK = "combustion-generator"
GEN_SIZE = 1
BELT_BLOCK = "conveyor"
ROUTER_BLOCK = "router"
NODE_BLOCK = "power-node"

MIN_ORE_TILES = 2
MAX_BELT = 55
EXTRA_DRILLS = 2
BUILD_TIMEOUT_TICKS = 60 * 20


# ---------------------------------------------------------------- 几何工具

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


def _center(ax, ay, size):
    o = (size - 1) // 2
    return (ax + o, ay + o)


def _ore_count_of(world, cells, want_item):
    n = 0
    for c in cells:
        t = world.tile(*c)
        if t and t.get("drop") == want_item:
            n += 1
    return n


def _dominant_ore(world, cells):
    counts = {}
    for c in cells:
        t = world.tile(*c)
        d = (t or {}).get("drop")
        if d:
            counts[d] = counts.get(d, 0) + 1
    if not counts:
        return "", 0
    best = max(counts.items(), key=lambda kv: (kv[1], kv[0]))
    return best[0], best[1]


def _route(world, start_cells, goal_cells, blocked, max_len=MAX_BELT):
    """多源 BFS：找从 start_cells 到 goal_cells 邻格的最短可建路径。"""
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
        if depth[cur] >= max_len:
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


def _belt_actions(path, goal):
    acts = []
    for i, (fx, fy) in enumerate(path):
        tx, ty = path[i + 1] if i + 1 < len(path) else goal
        rot = _rot_toward(fx, fy, tx, ty)
        if rot is None:
            return None
        acts.append(actions.place(fx, fy, BELT_BLOCK, rot=rot))
    return acts


# ---------------------------------------------------------------- 选址规划

def _pick_smelter_and_gen(world, core_cells):
    """找一组协同点位：(smelter_anchor, gen_pos, router_pos, direct_core)。

    优先满足：
    1. 2×2 硅冶炼厂紧贴核心（直接卸货进核心，免出料带）；
    2. 1×1 燃煤发电机紧贴冶炼厂（紧邻自动供电，免 power-node）；
    3. 1×1 分流器 `router` 同时与发电机和冶炼厂正交相邻（共享一条煤干线，
       一格分流同时喂给发电机和冶炼厂）。
    找不到带共享 router 的紧贴组合时，退而求其次找普通紧贴组合。
    """
    best = None
    seen = set()

    # 在核心周边半径 4 格内搜索候选冶炼厂锚点
    xs = [c[0] for c in core_cells]
    ys = [c[1] for c in core_cells]
    min_x, max_x = min(xs) - 4, max(xs) + 3
    min_y, max_y = min(ys) - 4, max(ys) + 3

    for ay in range(min_y, max_y + 1):
        for ax in range(min_x, max_x + 1):
            if (ax, ay) in seen:
                continue
            seen.add((ax, ay))
            scells = _footprint(ax, ay, SMELTER_SIZE)
            if any(c in core_cells for c in scells):
                continue
            if not all(world.buildable(*c) for c in scells):
                continue
            direct = _touches(scells, core_cells)
            dist_core = min(_manhattan(c, k) for c in scells for k in core_cells)
            if dist_core > 4:
                continue

            scell_set = set(scells)
            s_adj = sorted({n for c in scells for n in _ortho(*c)
                            if n not in scell_set and n not in core_cells
                            and world.buildable(*n)})
            if len(s_adj) < 2:
                continue

            for gx, gy in s_adj:
                # 尽量找一个同时挨着 (gx,gy) 和 scells 的空地放 router（共享煤入口）
                r_cands = [n for n in _ortho(gx, gy)
                           if n in s_adj and n != (gx, gy)]
                # 同时要求冶炼厂还有至少一个其它入口留给沙带
                for rpos in (r_cands if r_cands else [None]):
                    sand_ports = [n for n in s_adj
                                  if n != (gx, gy) and n != rpos]
                    if not sand_ports:
                        continue
                    # 评分：贴核心 > 有共享 router > 离核心近 > 可用接口多 > 坐标确定性
                    key = (0 if direct else 1,
                           0 if rpos is not None else 1,
                           dist_core,
                           -len(sand_ports),
                           ax, ay, gx, gy)
                    if best is None or key < best[0]:
                        best = (key, (ax, ay), (gx, gy), rpos, direct)
    if best is None:
        return None
    return best[1], best[2], best[3], best[4]


def _pick_ore_site(world, want_item, target_cells, blocked, min_tiles=MIN_ORE_TILES):
    """找离 target_cells 最近的指定矿种 2×2 钻机位。"""
    best = None
    seen = set()
    for (tx, ty), t in world.all_tiles():
        if t.get("drop") != want_item:
            continue
        if not world.buildable(tx, ty):
            continue
        for ox, oy in ((0, 0), (-1, 0), (0, -1), (-1, -1)):
            ax, ay = tx + ox, ty + oy
            if (ax, ay) in seen:
                continue
            seen.add((ax, ay))
            cells = _footprint(ax, ay, DRILL_SIZE)
            if any(c in blocked for c in cells):
                continue
            if not all(world.buildable(*c) for c in cells):
                continue
            dom, cnt = _dominant_ore(world, cells)
            if dom != want_item or cnt < min_tiles:
                continue
            # 钻机不能紧贴核心（尤其是煤钻，核心会白吃煤，见 ENGINE-NOTES §29）
            d = min(_manhattan(c, k) for c in cells for k in target_cells)
            # 优先矿格多（≥3 格更好）、其次距离近、最后坐标确定性
            key = (0 if cnt >= 3 else 1, d, -cnt, ax, ay)
            if best is None or key < best[0]:
                best = (key, ax, ay, cells, cnt)
    if best is None:
        return None
    return best[1], best[2], best[3], best[4]


def _pick_extra_drill_near(world, sinks, taken, core_cells, want_item=None):
    """沿已有汇流点（干线或核心）找额外钻机位（优先与干线同矿种，防混料）。"""
    sink_set = set(sinks)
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
                if any(c in sink_set or c in taken or c in core_cells for c in cells):
                    continue
                if not all(world.buildable(*c) for c in cells):
                    continue
                if not _touches(cells, sinks):
                    continue
                dom, cnt = _dominant_ore(world, cells)
                if cnt < MIN_ORE_TILES:
                    continue
                if want_item and dom != want_item:
                    continue
                out.append((ax, ay, cells, dom, cnt))
    out.sort(key=lambda s: (-s[4], s[0], s[1]))
    return out


# ---------------------------------------------------------------- 策略主体

class Strategy:
    name = "silicon-line"

    def setup(self, world):
        pass

    def _is_built(self, world, ax, ay, size, block_name):
        cx, cy = _center(ax, ay, size)
        b = world.block_at(cx, cy)
        if b is not None and b.get("block") == block_name:
            return True
        b2 = world.block_at(ax, ay)
        return b2 is not None and b2.get("block") == block_name

    def _plan_all(self, world, core_cells):
        """一次性规划整套「煤钻 + 发电 + 共享煤线 + 沙钻 + 硅炉 + 沙线」，避免半途冲突。"""
        combo = _pick_smelter_and_gen(world, core_cells)
        if combo is None:
            return None, "核心附近找不到硅冶炼厂 + 燃煤发电机的组合占地"
        smelter_xy, gen_xy, router_xy, direct_core = combo
        smelter_cells = _footprint(*smelter_xy, SMELTER_SIZE)
        gen_cells = [gen_xy]
        reserved = set(core_cells) | set(smelter_cells) | set(gen_cells)
        if router_xy is not None:
            reserved.add(router_xy)

        # 1. 选煤钻（严禁贴核心，防止核心白吸煤）
        core_ring = {n for c in core_cells for n in _ortho(*c)}
        coal_site = _pick_ore_site(
            world, "coal",
            [router_xy] if router_xy else gen_cells,
            reserved | core_ring,
            min_tiles=MIN_ORE_TILES,
        )
        if coal_site is None:
            # 放宽到 1 格煤再试一次
            coal_site = _pick_ore_site(
                world, "coal",
                [router_xy] if router_xy else gen_cells,
                reserved | core_ring,
                min_tiles=1,
            )
        if coal_site is None:
            return None, "视野内没有可用煤矿"
        c_ax, c_ay, coal_cells, c_cnt = coal_site
        reserved |= set(coal_cells)

        # 2. 规划煤干线：煤钻 → 共享 router（若无 router 则直接进发电机，再另拉一条进冶炼厂）
        coal_goal = [router_xy] if router_xy else gen_cells
        coal_starts = [n for c in coal_cells for n in _ortho(*c)]
        coal_path, coal_end = _route(world, coal_starts, coal_goal, reserved | core_cells)
        if not coal_path:
            return None, "找不到从煤钻到供电/冶炼区的煤线路径"
        reserved |= set(coal_path)

        # 若没有紧贴共享 router，还需从煤钻或煤线补一支线进冶炼厂
        coal_smelter_path, coal_smelter_end = [], None
        if router_xy is None:
            coal_smelter_path, coal_smelter_end = _route(
                world, coal_starts, smelter_cells, reserved | core_cells
            )
            if not coal_smelter_path:
                return None, "无共享 router 且无法另铺煤线到冶炼厂"
            reserved |= set(coal_smelter_path)

        # 3. 选沙钻（沙不会与煤共线；避开煤带邻格避免钻机往煤带乱灌沙！）
        coal_belt_ring = {n for c in coal_path for n in _ortho(*c)}
        sand_site = _pick_ore_site(
            world, "sand", smelter_cells,
            reserved | coal_belt_ring,
            min_tiles=MIN_ORE_TILES,
        )
        if sand_site is None:
            sand_site = _pick_ore_site(
                world, "sand", smelter_cells, reserved, min_tiles=1
            )
        if sand_site is None:
            return None, "视野内没有可用沙矿"
        s_ax, s_ay, sand_cells, s_cnt = sand_site
        reserved |= set(sand_cells)

        # 4. 规划沙线：沙钻 → 硅冶炼厂（严格避开煤线和发电机）
        sand_starts = [n for c in sand_cells for n in _ortho(*c)]
        sand_path, sand_end = _route(world, sand_starts, smelter_cells, reserved | core_cells)
        if not sand_path:
            return None, "找不到从沙钻到硅冶炼厂的沙线路径"
        reserved |= set(sand_path)

        # 5. 若硅冶炼厂没贴核心，规划一条短输出带进核心
        out_path, out_end = [], None
        if not direct_core:
            out_starts = [n for c in smelter_cells for n in _ortho(*c)]
            out_path, out_end = _route(world, out_starts, list(core_cells), reserved)
            if not out_path:
                return None, "硅冶炼厂未贴核心且找不到出料路径"
            reserved |= set(out_path)

        return {
            "smelter": smelter_xy,
            "smelter_cells": smelter_cells,
            "gen": gen_xy,
            "router": router_xy,
            "direct_core": direct_core,
            "coal_drill": (c_ax, c_ay),
            "coal_cells": coal_cells,
            "coal_tiles": c_cnt,
            "coal_path": coal_path,
            "coal_end": coal_end,
            "coal_smelter_path": coal_smelter_path or [],
            "coal_smelter_end": coal_smelter_end,
            "sand_drill": (s_ax, s_ay),
            "sand_cells": sand_cells,
            "sand_tiles": s_cnt,
            "sand_path": sand_path,
            "sand_end": sand_end,
            "out_path": out_path or [],
            "out_end": out_end,
        }, None

    def _fallback_copper(self, world, mem, core_cells):
        """若视野内缺煤或沙（如极端种子），平滑退化为单矿采集，避免整局 0 产出。"""
        if mem.get("fallback_done"):
            return []
        site = _pick_ore_site(world, "copper", list(core_cells), set(core_cells), min_tiles=1)
        if site is None:
            # 任意矿种兜底
            cands = _pick_extra_drill_near(world, list(core_cells), set(), core_cells)
            if not cands:
                mem["fallback_done"] = True
                return []
            ax, ay, cells, dom, cnt = cands[0]
            mem["picked"] = {"anchor": (ax, ay), "ore": dom, "oreTiles": cnt, "mode": "fallback"}
            mem["fallback_done"] = True
            mem["note"] = f"缺硅原料，兜底建 {dom} 钻机 @({ax},{ay})"
            return [actions.place(ax, ay, DRILL_BLOCK)]
        ax, ay, cells, cnt = site
        mem["picked"] = {"anchor": (ax, ay), "ore": "copper", "oreTiles": cnt, "mode": "fallback"}
        acts = [actions.place(ax, ay, DRILL_BLOCK)]
        if not _touches(cells, core_cells):
            path, end = _route(world, [n for c in cells for n in _ortho(*c)],
                               list(core_cells), set(cells) | core_cells)
            if path:
                bacts = _belt_actions(path, end)
                if bacts:
                    acts.extend(bacts)
        mem["fallback_done"] = True
        mem["note"] = f"缺硅原料，兜底建铜线 @({ax},{ay}) 矿格 {cnt}"
        return acts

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

        # 阶段 0：全局协同规划
        if "plan" not in mem:
            plan, err = self._plan_all(world, core_cells)
            if plan is None:
                mem["plan"] = None
                mem["plan_err"] = err
                mem["note"] = f"硅线规划失败：{err}，转兜底采集"
                return self._fallback_copper(world, mem, core_cells)
            mem["plan"] = plan
            mem["stage"] = "coal_drill"
            mem["stage_tick"] = world.tick
            mem["picked"] = {
                "anchor": plan["coal_drill"],
                "ore": "coal+sand->silicon",
                "smelter": plan["smelter"],
                "gen": plan["gen"],
                "router": plan["router"],
                "coalTiles": plan["coal_tiles"],
                "sandTiles": plan["sand_tiles"],
            }
            ax, ay = plan["coal_drill"]
            mem["note"] = f"步骤1/6 放煤钻 @({ax},{ay}) 煤格 {plan['coal_tiles']}"
            return [actions.place(ax, ay, DRILL_BLOCK)]

        plan = mem["plan"]
        if plan is None:
            return self._fallback_copper(world, mem, core_cells)

        stage = mem.get("stage", "done")

        # 阶段 1：等煤钻建成 → 下燃煤发电机 + 共享分流 router
        if stage == "coal_drill":
            ax, ay = plan["coal_drill"]
            if not self._is_built(world, ax, ay, DRILL_SIZE, DRILL_BLOCK):
                if world.tick - mem.get("stage_tick", 0) > BUILD_TIMEOUT_TICKS:
                    mem["stage"] = "failed"
                    mem["note"] = f"煤钻 @({ax},{ay}) 超时未建成"
                return []
            acts = [actions.place(*plan["gen"], GEN_BLOCK)]
            if plan["router"] is not None:
                acts.append(actions.place(*plan["router"], ROUTER_BLOCK))
            mem["stage"] = "power_and_router"
            mem["stage_tick"] = world.tick
            mem["note"] = (f"步骤2/6 放燃煤发电机 @{plan['gen']}"
                           + (f" + 共享分流器 @{plan['router']}" if plan["router"] else ""))
            return acts

        # 阶段 2：等发电机（和分流器）建成 → 铺煤干线 + 放沙钻
        if stage == "power_and_router":
            gx, gy = plan["gen"]
            gen_ok = self._is_built(world, gx, gy, GEN_SIZE, GEN_BLOCK)
            r_ok = (plan["router"] is None
                    or self._is_built(world, *plan["router"], 1, ROUTER_BLOCK))
            if not (gen_ok and r_ok):
                if world.tick - mem.get("stage_tick", 0) > BUILD_TIMEOUT_TICKS:
                    mem["stage"] = "failed"
                    mem["note"] = "发电机或共享分流器超时未建成"
                return []
            acts = _belt_actions(plan["coal_path"], plan["coal_end"]) or []
            if plan["coal_smelter_path"]:
                acts.extend(_belt_actions(plan["coal_smelter_path"], plan["coal_smelter_end"]) or [])
            acts.append(actions.place(*plan["sand_drill"], DRILL_BLOCK))
            mem["stage"] = "coal_belt_and_sand_drill"
            mem["stage_tick"] = world.tick
            mem["note"] = f"步骤3/6 铺共享煤线 {len(plan['coal_path'])} 格 + 放沙钻 @{plan['sand_drill']}"
            return acts

        # 阶段 3：等沙钻建成 → 放硅冶炼厂
        if stage == "coal_belt_and_sand_drill":
            sax, say = plan["sand_drill"]
            if not self._is_built(world, sax, say, DRILL_SIZE, DRILL_BLOCK):
                if world.tick - mem.get("stage_tick", 0) > BUILD_TIMEOUT_TICKS:
                    mem["stage"] = "failed"
                    mem["note"] = f"沙钻 @({sax},{say}) 超时未建成"
                return []
            mem["stage"] = "smelter"
            mem["stage_tick"] = world.tick
            mem["note"] = f"步骤4/6 放硅冶炼厂 @{plan['smelter']}"
            return [actions.place(*plan["smelter"], SMELTER_BLOCK)]

        # 阶段 4：等硅冶炼厂建成 → 铺沙线（+ 若未贴核心则铺出料带）
        if stage == "smelter":
            smx, smy = plan["smelter"]
            if not self._is_built(world, smx, smy, SMELTER_SIZE, SMELTER_BLOCK):
                if world.tick - mem.get("stage_tick", 0) > BUILD_TIMEOUT_TICKS:
                    mem["stage"] = "failed"
                    mem["note"] = f"硅冶炼厂 @({smx},{smy}) 超时未建成"
                return []
            acts = _belt_actions(plan["sand_path"], plan["sand_end"]) or []
            if plan["out_path"]:
                acts.extend(_belt_actions(plan["out_path"], plan["out_end"]) or [])
            mem["stage"] = "expand"
            mem["stage_tick"] = world.tick
            mem["extra_drills"] = []
            mem["note"] = (f"步骤5/6 铺沙线 {len(plan['sand_path'])} 格"
                           + (f" + 出料带 {len(plan['out_path'])} 格" if plan["out_path"] else "（直入核心）"))
            return acts

        # 阶段 5：沿核心或干线追加无混料钻机（提升总产能）
        if stage == "expand":
            extras = mem.setdefault("extra_drills", [])
            if len(extras) >= EXTRA_DRILLS:
                mem["stage"] = "monitor"
                mem["note"] = f"步骤6/6 硅线运行中（额外钻机 {len(extras)} 台）"
                return []
            if mem.get("pending_extra") is not None:
                px, py = mem["pending_extra"]
                if self._is_built(world, px, py, DRILL_SIZE, DRILL_BLOCK):
                    extras.append((px, py))
                    mem["pending_extra"] = None
                elif world.tick - mem.get("pending_extra_tick", 0) > BUILD_TIMEOUT_TICKS:
                    mem.setdefault("skip_extra", []).append((px, py))
                    mem["pending_extra"] = None
                else:
                    return []

            taken = (set(plan["smelter_cells"]) | {plan["gen"]} | set(plan["coal_cells"])
                     | set(plan["sand_cells"]) | set(plan["coal_path"])
                     | set(plan["sand_path"]) | set(plan["out_path"]))
            if plan["router"]:
                taken.add(plan["router"])
            for ex, ey in extras:
                taken.update(_footprint(ex, ey, DRILL_SIZE))
            skip = set(map(tuple, mem.get("skip_extra", [])))

            # 优先沿核心补铜/铅钻机（直接进核心，不污染煤/沙线），其次沿煤线补煤钻机
            cands = [s for s in _pick_extra_drill_near(world, list(core_cells), taken, core_cells)
                     if s[3] in ("copper", "lead") and (s[0], s[1]) not in skip]
            if not cands:
                cands = [s for s in _pick_extra_drill_near(
                    world, plan["coal_path"], taken, core_cells, want_item="coal")
                    if (s[0], s[1]) not in skip]
            if not cands:
                mem["stage"] = "monitor"
                mem["note"] = f"步骤6/6 硅线运行中（额外钻机 {len(extras)} 台）"
                return []
            ax, ay, _cells, dom, cnt = cands[0]
            mem["pending_extra"] = (ax, ay)
            mem["pending_extra_tick"] = world.tick
            mem["note"] = f"扩产钻机 #{len(extras) + 1} ({dom} {cnt}格) @({ax},{ay})"
            return [actions.place(ax, ay, DRILL_BLOCK)]

        # 阶段 6：运行监控（把停机警报摘要写进 mem，便于 bot-report 复盘）
        if stage == "monitor":
            st = world.stalls
            mem["stall_summary"] = [
                {"x": s.get("x"), "y": s.get("y"), "block": s.get("block"),
                 "kind": s.get("kind"), "cause": s.get("cause")}
                for s in st[:6]
            ]
            mem["silicon_rate"] = round(world.rate("silicon"), 3)
        return []

    def on_ack(self, world, mem, ack):
        """即时响应失败的 `/place` 回执，避免在被拒坐标上空等超时。"""
        if ack.get("ok") or ack.get("endpoint") != "place":
            return
        params = ack.get("params") or {}
        try:
            fx, fy = int(params.get("x")), int(params.get("y"))
        except (TypeError, ValueError):
            return
        failed = mem.setdefault("failed_tiles", [])
        failed.append({"x": fx, "y": fy, "block": params.get("block"),
                       "code": ack.get("code"), "tick": ack.get("tick")})
        if len(failed) > 32:
            del failed[:-32]
        # 若正在扩产阶段等待该额外钻机，立刻跳过换下一个候选点
        if mem.get("pending_extra") == (fx, fy):
            mem.setdefault("skip_extra", []).append((fx, fy))
            mem["pending_extra"] = None
            mem["note"] = f"扩产钻机 @({fx},{fy}) 被拒(code={ack.get('code')})，立即换点"

    def teardown(self, world):
        pass
