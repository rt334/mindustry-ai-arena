"""基准策略 #5（P1 防御与反击样本）：铜矿供给 + 炮塔防线 + 受损重建 + 主动迎击。

定位：
- 为 PvP 对抗提供「固守型」标准对手（配合 `pvp_rush` 检验进攻与防线强度）。
- 完全只用 `world` 快照（`tiles` / `buildable` / `cores` / `buildings` /
  `enemy_units` / `enemy_buildings`），零硬编码坐标、零地图假设，自包含可热加载。
- 充分利用 `on_ack` 回执反馈（被拒坐标立即拉黑换点）和 `world.request_map()` 动态补图。

流程：
1. `copper_drill`：找核心附近最佳铜矿放置 `mechanical-drill`；
2. `turret_line`：在面向地图中心（敌方大概率来袭方向）的核心外围选 `router` + 2~3 座 `duo` 炮塔，
   由铜钻机铺传送带直供 `router`（同时向核心分流补铜）；
3. `guard`：持续监控防线完整性（炮塔/钻机被毁立刻原位或换位重建），
   发现视野内敌军靠近时调用 `/command attack` 派可战单位迎击，并按需 `request_map` 追踪敌情。
"""
from __future__ import annotations

from collections import deque

from .. import actions

DRILL_BLOCK = "mechanical-drill"
DRILL_SIZE = 2
TURRET_BLOCK = "duo"
ROUTER_BLOCK = "router"
BELT_BLOCK = "conveyor"

MAX_BELT = 50
TURRET_COUNT = 3
DEFENSE_RADIUS = 18
BUILD_TIMEOUT_TICKS = 60 * 20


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


def _core_cells(world):
    s = set()
    for c in world.cores():
        ax, ay = c.get("anchorX", c["x"]), c.get("anchorY", c["y"])
        s.update(_footprint(ax, ay, c.get("size", 1)))
    return s


def _bfs_belt(world, starts, goals, blocked, max_len=MAX_BELT):
    """BFS 找从 starts 邻格到 goals 邻格的最短传送带路径。"""
    goal_set = set(goals)
    starts_set = set(starts)
    q = deque()
    parent = {}
    for sx, sy in starts_set:
        for nx, ny in _ortho(sx, sy):
            if (nx, ny) in goal_set:
                return [], (nx, ny)
            if (nx, ny) in blocked or (nx, ny) in starts_set or (nx, ny) in parent:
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
            if (nx, ny) in blocked or (nx, ny) in starts_set or (nx, ny) in parent:
                continue
            if not world.buildable(nx, ny):
                continue
            parent[(nx, ny)] = (x, y)
            q.append((nx, ny, dist + 1))
    return None, None


def _belt_actions(path, end_cell):
    acts = []
    for i, (x, y) in enumerate(path):
        nxt = path[i + 1] if i + 1 < len(path) else end_cell
        rot = _rot_toward(x, y, nxt[0], nxt[1])
        if rot is None:
            return None
        acts.append(actions.place(x, y, BELT_BLOCK, rot=rot))
    return acts


def _pick_copper_drill(world, core_center, core_cells, blacklist):
    """选核心附近铜矿最多的 2×2 钻机落点。"""
    best = None
    seen = set()
    for (tx, ty), t in world.all_tiles():
        if not t.get("visible") or t.get("drop") != "copper":
            continue
        for ox in (0, -1):
            for oy in (0, -1):
                ax, ay = tx + ox, ty + oy
                if (ax, ay) in seen or (ax, ay) in blacklist:
                    continue
                seen.add((ax, ay))
                cells = _footprint(ax, ay, DRILL_SIZE)
                if any(c in core_cells or not world.buildable(*c) for c in cells):
                    continue
                cnt = sum(1 for c in cells if (world.tile(*c) or {}).get("drop") == "copper")
                if cnt < 2:
                    continue
                dist = _manhattan((ax, ay), core_center)
                score = (-cnt, dist, ax, ay)
                if best is None or score < best[0]:
                    best = (score, (ax, ay), cells, cnt)
    if best is None:
        return None
    return best[1], best[2], best[3]


def _pick_turret_cluster(world, core_center, core_cells, drill_cells, blacklist):
    """在核心外围朝向地图中心的一侧选 1 个 router + 最多 3 座相邻 duo 炮塔。"""
    cx, cy = core_center
    mid_x = (world.world_w or 100) / 2.0
    mid_y = (world.world_h or 100) / 2.0
    vx = mid_x - cx
    vy = mid_y - cy
    blocked = set(core_cells) | set(drill_cells) | set(blacklist)

    best = None
    for (tx, ty), t in world.all_tiles():
        if not t.get("visible") or (tx, ty) in blocked:
            continue
        if not world.buildable(tx, ty):
            continue
        d_core = _manhattan((tx, ty), core_center)
        if not (3 <= d_core <= 8):
            continue
        # router 四邻里能放多少座 duo（留至少 1 格给入料传送带）
        free_n = [n for n in _ortho(tx, ty) if n not in blocked and world.buildable(*n)]
        if len(free_n) < 2:
            continue
        # 挑出最朝向地图中心的炮塔位，保留离钻机最近的一格作进料口
        drill_c = drill_cells[0]
        free_n.sort(key=lambda p: _manhattan(p, drill_c))
        intake = free_n[0]
        turrets = [p for p in free_n[1:]][:TURRET_COUNT]
        if not turrets:
            continue
        # 评估从钻机到该 router（绕开炮塔）的传送带可达性
        path, end = _bfs_belt(world, drill_cells, [(tx, ty)], blocked | set(turrets))
        if path is None:
            continue
        # 朝向地图中心打分（点积越大越靠近前线）
        front_dot = (tx - cx) * vx + (ty - cy) * vy
        score = (-len(turrets), -front_dot, len(path), d_core, tx, ty)
        if best is None or score < best[0]:
            best = (score, (tx, ty), turrets, path, end, intake)
    if best is None:
        return None
    return {
        "router": best[1],
        "turrets": best[2],
        "ammo_path": best[3],
        "ammo_end": best[4],
    }


class Strategy:
    name = "defense_turret"

    def _is_built(self, world, ax, ay, size, block):
        o = (size - 1) // 2
        cx, cy = ax + o, ay + o
        for b in world.own(world.buildings):
            if b.get("block") != block:
                continue
            if b.get("anchorX", b.get("x")) == ax and b.get("anchorY", b.get("y")) == ay:
                return True
            if b.get("x") == cx and b.get("y") == cy:
                return True
        return False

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
        if mem.get("stage") == "copper_drill" and mem.get("plan", {}).get("drill") == [fx, fy]:
            mem["stage"] = None
            mem["note"] = f"铜钻 @({fx},{fy}) 被拒(code={ack.get('code')})，重选落点"

    def decide(self, world, mem):
        if not world.tiles_settled:
            mem["note"] = "等待地形快照稳定…"
            return []

        cores = world.cores()
        if not cores:
            mem["note"] = "没有己方核心"
            return []

        core = cores[0]
        core_center = (core["x"], core["y"])
        core_cells = _core_cells(world)
        blacklist = {tuple(p) for p in mem.get("blacklist", [])}

        # 阶段 0：规划铜钻 + 炮塔防线
        if mem.get("stage") is None:
            picked_drill = _pick_copper_drill(world, core_center, core_cells, blacklist)
            if picked_drill is None:
                mem["stage"] = "guard"
                mem["note"] = "视野内无可用铜矿，转入纯守备"
                return []
            d_anchor, d_cells, d_cnt = picked_drill
            cluster = _pick_turret_cluster(world, core_center, core_cells, d_cells, blacklist)
            # 若选不出炮塔点，退回仅建铜钻 + 核心带
            core_path, core_end = _bfs_belt(world, d_cells, core_cells, core_cells | set(d_cells))
            plan = {
                "drill": list(d_anchor),
                "drill_cells": [list(c) for c in d_cells],
                "cluster": {
                    "router": list(cluster["router"]),
                    "turrets": [list(p) for p in cluster["turrets"]],
                    "ammo_path": [list(p) for p in cluster["ammo_path"]],
                    "ammo_end": list(cluster["ammo_end"]),
                } if cluster else None,
                "core_path": [list(p) for p in (core_path or [])],
                "core_end": list(core_end) if core_end else None,
            }
            mem["plan"] = plan
            mem["picked"] = {"ore": "copper", "anchor": list(d_anchor), "tiles": d_cnt}
            mem["stage"] = "copper_drill"
            mem["stage_tick"] = world.tick
            mem["note"] = f"步骤1/3 放铜钻 @{d_anchor}（{d_cnt}格铜）"
            return [actions.place(*d_anchor, DRILL_BLOCK)]

        plan = mem.get("plan") or {}
        stage = mem.get("stage")

        # 阶段 1：等铜钻建成 → 建炮塔防线 + 弹药传送带
        if stage == "copper_drill":
            dx, dy = plan["drill"]
            if not self._is_built(world, dx, dy, DRILL_SIZE, DRILL_BLOCK):
                if world.tick - mem.get("stage_tick", 0) > BUILD_TIMEOUT_TICKS:
                    mem.setdefault("blacklist", []).append([dx, dy])
                    mem["stage"] = None
                    mem["note"] = f"铜钻 @({dx},{dy}) 超时，重选"
                return []

            acts = []
            cl = plan.get("cluster")
            if cl:
                rx, ry = cl["router"]
                acts.append(actions.place(rx, ry, ROUTER_BLOCK))
                for tx, ty in cl["turrets"]:
                    acts.append(actions.place(tx, ty, TURRET_BLOCK))
                belt_acts = _belt_actions([tuple(p) for p in cl["ammo_path"]], tuple(cl["ammo_end"]))
                if belt_acts:
                    acts.extend(belt_acts)
            elif plan.get("core_path") and plan.get("core_end"):
                belt_acts = _belt_actions([tuple(p) for p in plan["core_path"]], tuple(plan["core_end"]))
                if belt_acts:
                    acts.extend(belt_acts)

            mem["stage"] = "guard"
            mem["stage_tick"] = world.tick
            mem["last_repair_tick"] = world.tick
            t_cnt = len(cl["turrets"]) if cl else 0
            mem["note"] = f"步骤2/3 部署 {t_cnt} 座 duo 炮塔与铜弹药供给线"
            return acts

        # 阶段 2：守备、受损重建、视野内敌军迎击
        if stage == "guard":
            acts = []
            # 1) 每 3 秒检查并重建被毁的钻机/炮塔/分流器
            if world.tick - mem.get("last_repair_tick", 0) >= 180 and plan:
                mem["last_repair_tick"] = world.tick
                dx, dy = plan["drill"]
                if not self._is_built(world, dx, dy, DRILL_SIZE, DRILL_BLOCK):
                    acts.append(actions.place(dx, dy, DRILL_BLOCK))
                cl = plan.get("cluster")
                if cl:
                    rx, ry = cl["router"]
                    if not self._is_built(world, rx, ry, 1, ROUTER_BLOCK):
                        acts.append(actions.place(rx, ry, ROUTER_BLOCK))
                    for tx, ty in cl["turrets"]:
                        if (tx, ty) not in blacklist and not self._is_built(world, tx, ty, 1, TURRET_BLOCK):
                            acts.append(actions.place(tx, ty, TURRET_BLOCK))

            # 2) 发现敌军逼近核心，调动可用战斗/迎击单位并向敌方方向补图
            enemies = world.enemy_units() + world.enemy_buildings()
            near = []
            for e in enemies:
                ex = e.get("tileX") if e.get("tileX") is not None else (
                    e.get("x", 0) / 8.0 if "type" in e else e.get("x", 0))
                ey = e.get("tileY") if e.get("tileY") is not None else (
                    e.get("y", 0) / 8.0 if "type" in e else e.get("y", 0))
                d = _manhattan((int(ex), int(ey)), core_center)
                if d <= DEFENSE_RADIUS:
                    near.append((d, int(ex), int(ey)))

            if near and world.tick - mem.get("last_engage_tick", 0) >= 90:
                near.sort()
                _, ex, ey = near[0]
                world.request_map(ex - 16, ey - 16, 32, 32)
                defenders = [u["id"] for u in world.own(world.units) if u.get("id") is not None]
                if defenders:
                    acts.append(actions.command("attack", defenders, x=ex, y=ey))
                    mem["last_engage_tick"] = world.tick
                    mem["note"] = f"警报：敌军 @({ex},{ey})，派 {len(defenders)} 单位迎击"
            elif acts:
                mem["note"] = f"补建受损防线（{len(acts)} 个方块）"
            else:
                mem["note"] = "防线正常运转，警戒核心周边"
            return acts

        return []

    def teardown(self, world):
        pass
