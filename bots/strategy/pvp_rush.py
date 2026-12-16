"""基准策略 #6（P1 进攻与单位编队样本）：经济起步 → 单位工厂 → 侦察补图 → 编队进攻。

定位：
- 面向双人 PvP 对抗的「进攻型」基准策略，把已打通的 `/command`、单位工厂配置、
  `world.request_map()` 动态补图、`on_ack` 即时换点串成一个完整闭环。
- 零硬编码地图名与坐标，严格只读 `world`（玩家对等视野）。

流程：
1. `econ`：在核心旁放铜钻机并连传送带入核心，保证前期建材来源；
2. `factory`：在核心附近选 3×3 空地放 `ground-factory`（配置产出 `dagger`），
   旁边贴放 `combustion-generator`（或缺煤时用 `solar-panel`）供电，
   若附近有煤/硅供给则铺短带，同时借助 `unloader`（若可用）或直接建基础产线；
3. `scout_and_attack`：
   - 不断检查视野内是否发现敌方核心/建筑/单位（记入 `mem["enemy_target"]`）；
   - 未发现敌人时，按镜像点 `(W-cx, H-cy)` → 地图中心 → 四角顺序，用 `/command move`
     派侦察单位探索并调用 `world.request_map()` 动态拉取新区域地形；
   - 一旦锁定敌方目标且战斗单位达到集结阈值，用 `/command attack` 编队集火进攻。
"""
from __future__ import annotations

from collections import deque

from .. import actions

DRILL_BLOCK = "mechanical-drill"
DRILL_SIZE = 2
FACTORY_BLOCK = "ground-factory"
FACTORY_SIZE = 3
FACTORY_UNIT = "dagger"
GEN_BLOCK = "combustion-generator"
SOLAR_BLOCK = "solar-panel"
BELT_BLOCK = "conveyor"

MAX_BELT = 48
RALLY_SIZE = 2
BUILD_TIMEOUT_TICKS = 60 * 20
COMMAND_COOLDOWN_TICKS = 120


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


def _pick_drill(world, want_item, ref_point, blocked):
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
                cells = _footprint(ax, ay, DRILL_SIZE)
                if any(c in blocked or not world.buildable(*c) for c in cells):
                    continue
                cnt = sum(1 for c in cells if (world.tile(*c) or {}).get("drop") == want_item)
                if cnt < 2:
                    continue
                score = (-cnt, _manhattan((ax, ay), ref_point), ax, ay)
                if best is None or score < best[0]:
                    best = (score, (ax, ay), cells, cnt)
    return None if best is None else (best[1], best[2], best[3])


def _pick_factory_site(world, core_center, blocked):
    """在核心 4~10 格范围内找 3×3 `ground-factory` 落点 + 相邻 1×1 发电位。"""
    cx, cy = core_center
    mid_x = (world.world_w or 100) / 2.0
    mid_y = (world.world_h or 100) / 2.0
    best = None
    for ax in range(max(0, cx - 10), min((world.world_w or 120) - 3, cx + 10) + 1):
        for ay in range(max(0, cy - 10), min((world.world_h or 120) - 3, cy + 10) + 1):
            cells = _footprint(ax, ay, FACTORY_SIZE)
            if any(c in blocked or not world.buildable(*c) for c in cells):
                continue
            d_core = _manhattan((ax + 1, ay + 1), core_center)
            if d_core < 3:
                continue
            # 找紧贴工厂的一格放发电机/太阳能板
            f_set = set(cells)
            gen_spot = None
            for fc in cells:
                for n in _ortho(*fc):
                    if n not in f_set and n not in blocked and world.buildable(*n):
                        gen_spot = n
                        break
                if gen_spot:
                    break
            if gen_spot is None:
                continue
            # 出口朝向地图中心
            dx, dy = mid_x - (ax + 1), mid_y - (ay + 1)
            if abs(dx) >= abs(dy):
                rot = 0 if dx >= 0 else 2
            else:
                rot = 1 if dy >= 0 else 3
            score = (d_core, ax, ay)
            if best is None or score < best[0]:
                best = (score, (ax, ay), cells, gen_spot, rot)
    return None if best is None else {
        "anchor": best[1],
        "cells": best[2],
        "power": best[3],
        "rot": best[4],
    }


def _scout_waypoints(world, core_center):
    w = max(32, world.world_w or 100)
    h = max(32, world.world_h or 100)
    cx, cy = core_center
    # 对称 PvP 图上敌方核心大概率在中心对称位置
    pts = [
        (max(4, min(w - 5, w - 1 - cx)), max(4, min(h - 5, h - 1 - cy))),
        (w // 2, h // 2),
        (max(4, min(w - 5, w - 1 - cx)), cy),
        (cx, max(4, min(h - 5, h - 1 - cy))),
    ]
    return pts


def _entity_tile(e):
    if e.get("tileX") is not None and e.get("tileY") is not None:
        return int(e["tileX"]), int(e["tileY"])
    x, y = e.get("x", 0), e.get("y", 0)
    # units 的 x/y 是像素（格×8），buildings 的 x/y 是格坐标
    if "type" in e:
        return int(x // 8), int(y // 8)
    return int(x), int(y)


class Strategy:
    name = "pvp_rush"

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

    def _refresh_enemy_intel(self, world, mem):
        """从当前视野更新敌方优先目标（核心 > 建筑 > 单位）。"""
        ec = world.enemy_cores()
        if ec:
            tx, ty = _entity_tile(ec[0])
            mem["enemy_target"] = [tx, ty]
            mem["enemy_kind"] = "core"
            return (tx, ty)
        eb = world.enemy_buildings()
        if eb:
            tx, ty = _entity_tile(eb[0])
            mem["enemy_target"] = [tx, ty]
            mem["enemy_kind"] = "building"
            return (tx, ty)
        eu = world.enemy_units()
        if eu:
            tx, ty = _entity_tile(eu[0])
            mem["enemy_target"] = [tx, ty]
            mem["enemy_kind"] = "unit"
            return (tx, ty)
        saved = mem.get("enemy_target")
        return tuple(saved) if saved else None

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

        # 每拍都刷新视野内的敌情
        target = self._refresh_enemy_intel(world, mem)

        # 阶段 0：经济起步（铜钻机）
        if mem.get("stage") is None:
            copper = _pick_drill(world, "copper", core_center, core_cells | blacklist)
            if copper is None:
                mem["stage"] = "plan_factory"
                mem["note"] = "核心旁无铜矿，直接进入兵工厂规划"
                return []
            c_anchor, c_cells, c_cnt = copper
            c_path, c_end = _bfs_belt(world, c_cells, core_cells, core_cells | set(c_cells) | blacklist)
            mem["econ"] = {
                "drill": list(c_anchor),
                "cells": [list(c) for c in c_cells],
                "path": [list(p) for p in (c_path or [])],
                "end": list(c_end) if c_end else None,
            }
            mem["picked"] = {"ore": "copper", "anchor": list(c_anchor), "tiles": c_cnt}
            mem["stage"] = "econ_drill"
            mem["stage_tick"] = world.tick
            mem["note"] = f"步骤1/4 建铜钻 @{c_anchor}（{c_cnt}格）"
            return [actions.place(*c_anchor, DRILL_BLOCK)]

        stage = mem.get("stage")

        # 阶段 1：等铜钻建成 → 铺入核带并进工厂阶段
        if stage == "econ_drill":
            econ = mem["econ"]
            dx, dy = econ["drill"]
            if not self._is_built(world, dx, dy, DRILL_SIZE, DRILL_BLOCK):
                if world.tick - mem.get("stage_tick", 0) > BUILD_TIMEOUT_TICKS:
                    mem["stage"] = "plan_factory"
                    mem["note"] = "铜钻超时，转入兵工厂规划"
                return []
            acts = []
            if econ.get("path") and econ.get("end"):
                belt_acts = _belt_actions([tuple(p) for p in econ["path"]], tuple(econ["end"]))
                if belt_acts:
                    acts.extend(belt_acts)
            mem["stage"] = "plan_factory"
            mem["stage_tick"] = world.tick
            mem["note"] = f"步骤2/4 铺铜带 {len(acts)} 格，准备建地面单位工厂"
            return acts

        # 阶段 2：放置 ground-factory + 贴邻发电
        if stage == "plan_factory":
            econ = mem.get("econ") or {}
            blocked = (core_cells | blacklist
                       | {tuple(c) for c in econ.get("cells", [])}
                       | {tuple(p) for p in econ.get("path", [])})
            site = _pick_factory_site(world, core_center, blocked)
            if site is None:
                mem["stage"] = "combat"
                mem["note"] = "无 3×3 兵工厂空地，直接进入现有单位侦察/进攻"
                return []
            coal = _pick_drill(world, "coal", site["power"], blocked | set(site["cells"]) | {site["power"]})
            power_block = GEN_BLOCK if coal else SOLAR_BLOCK
            acts = [
                actions.place(*site["anchor"], FACTORY_BLOCK, rot=site["rot"], config=FACTORY_UNIT),
                actions.place(*site["power"], power_block),
            ]
            coal_plan = None
            if coal:
                ca, cc, _ = coal
                cp, ce = _bfs_belt(world, cc, [site["power"]], blocked | set(site["cells"]) | set(cc))
                if cp is not None:
                    acts.append(actions.place(*ca, DRILL_BLOCK))
                    coal_plan = {"drill": list(ca), "path": [list(p) for p in cp], "end": list(ce)}
            mem["factory"] = {
                "anchor": list(site["anchor"]),
                "power": list(site["power"]),
                "power_block": power_block,
                "rot": site["rot"],
                "coal": coal_plan,
            }
            mem["stage"] = "wait_factory"
            mem["stage_tick"] = world.tick
            mem["note"] = f"步骤3/4 建 {FACTORY_BLOCK}({FACTORY_UNIT}) @{site['anchor']} + {power_block}"
            return acts

        # 阶段 3：等煤钻建成补煤带，切入侦察与进攻阶段
        if stage == "wait_factory":
            fac = mem.get("factory") or {}
            coal = fac.get("coal")
            acts = []
            if coal:
                cdx, cdy = coal["drill"]
                if self._is_built(world, cdx, cdy, DRILL_SIZE, DRILL_BLOCK):
                    belt_acts = _belt_actions([tuple(p) for p in coal["path"]], tuple(coal["end"]))
                    if belt_acts:
                        acts.extend(belt_acts)
                    mem["stage"] = "combat"
                    mem["note"] = "步骤4/4 供电煤线铺设完毕，转入侦察与编队进攻"
                    return acts
                if world.tick - mem.get("stage_tick", 0) <= BUILD_TIMEOUT_TICKS // 2:
                    return []
            mem["stage"] = "combat"
            mem["note"] = "步骤4/4 进入侦察与编队进攻阶段"
            return acts

        # 阶段 4：持续侦察、动态补图与编队总攻
        if stage == "combat":
            if world.tick - mem.get("last_cmd_tick", -9999) < COMMAND_COOLDOWN_TICKS:
                return []

            own_units = world.own(world.units)
            # 优先编组纯战斗单位（非建造机）；若场上暂无战斗单位则允许派一架单位执行前沿侦察
            combat_ids = [u["id"] for u in own_units if not u.get("canBuild") and u.get("id") is not None]
            all_ids = [u["id"] for u in own_units if u.get("id") is not None]
            if not all_ids:
                mem["note"] = "等待工厂产出单位…"
                return []

            # 若已知敌方目标：集结战斗单位发起进攻（不足 RALLY_SIZE 且距离近时直接迎击）
            if target is not None:
                tx, ty = target
                world.request_map(tx - 16, ty - 16, 32, 32)
                squad = combat_ids if len(combat_ids) >= RALLY_SIZE else (
                    combat_ids if (combat_ids and _manhattan(target, core_center) <= 22) else []
                )
                if squad:
                    mem["last_cmd_tick"] = world.tick
                    mem["note"] = f"编队进攻：{len(squad)} 单位集火 {mem.get('enemy_kind','enemy')} @({tx},{ty})"
                    return [actions.command("attack", squad, x=tx, y=ty)]
                # 兵力未满时派 1 个单位继续监视目标
                mem["last_cmd_tick"] = world.tick
                mem["note"] = f"已锁定目标 @({tx},{ty})，集结兵力中（{len(combat_ids)}/{RALLY_SIZE}）"
                return []

            # 未知敌方位置：按对称航点依次侦察并触发动态补图
            wps = _scout_waypoints(world, core_center)
            idx = mem.get("scout_idx", 0) % len(wps)
            wx, wy = wps[idx]
            scout_id = combat_ids[0] if combat_ids else all_ids[0]
            # 若侦察机已接近当前航点，切换到下一个航点并主动补图
            scout_u = next((u for u in own_units if u.get("id") == scout_id), None)
            if scout_u is not None:
                ux, uy = _entity_tile(scout_u)
                if _manhattan((ux, uy), (wx, wy)) <= 8:
                    idx = (idx + 1) % len(wps)
                    mem["scout_idx"] = idx
                    wx, wy = wps[idx]
                world.request_map(ux - 16, uy - 16, 32, 32)
            mem["last_cmd_tick"] = world.tick
            mem["note"] = f"侦察航点 #{idx + 1} @({wx},{wy})（单位 {scout_id}）"
            return [actions.command("move", [scout_id], x=wx, y=wy)]

        return []

    def teardown(self, world):
        pass
