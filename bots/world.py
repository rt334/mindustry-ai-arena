#!/usr/bin/env python3
"""世界快照：把 WS 的增量帧合成一个可查询的只读视图。

**这是策略唯一能看到的东西。** 它等于「一个真人玩家在同队时看到的一切」——
不含任何接口没给的信息（`docs/DESIGN.md` §7.9：只暴露规则，不暴露结论）。

### 八个通道里有什么

| 通道 | 内容 |
|---|---|
| `state` | tick / playing / paused / fog / team / teamId / worldW / worldH / 计数 |
| `units` | 己方全部 + **当前视野内**的敌方（fog 生效，`visibleUnits` 按 `safeVisible` 裁） |
| `buildings` | 己方全部 + 视野内敌方；**库存只给自己的队伍** |
| `factory` | 己方工厂：plan / progress / requirements / items / front |
| `drill` | 己方矿机：dominantItem / itemsPerSecond |
| `events` | 最近 40 条事件 |
| `rates` | 核心库存的净速率，**固定 5 秒窗口**（`{team, windowSeconds, core, stored}`） |
| `stalls` | 产线警报数组（与 REST `/stalls` 的 `stalls` 同源、同一份快照） |

`rates` 与 `stalls` 是后加的（2026-10-20）。在此之前 bot 只能 1 Hz 轮询它们，
而 `/stalls` 一次请求在服务端要等一个 tick。现在它们和其他通道同频推。

**加通道会摊薄每通道频率**：实测 6 通道时约 53 Hz/通道，8 通道时约 40 Hz/通道
（总吞吐约 320 帧/秒是上限）。bot 用 `hz=20`，离上限很远。
"""
from __future__ import annotations

import threading
import time


class World:
    """线程安全的只读世界视图。读线程写、决策线程读。"""

    def __init__(self):
        self._lock = threading.Lock()
        self.reset()

    def reset(self):
        with self._lock:
            self.tick = 0
            self.playing = False
            self.paused = False
            self.fog = True
            self.team = ""
            self.team_id = -1
            self.world_w = 0
            self.world_h = 0

            self.units: list[dict] = []
            self.buildings: list[dict] = []
            self.factory: list[dict] = []
            self.drill: list[dict] = []
            self.events: list[dict] = []

            # 静态地形缓存（`/map` 拉一次）。**WS 没有 map 通道**，
            # 因为地形一次就定死、推它属于浪费；但 bot 选址离不开它 ——
            # 不知道地块就下单，等于拿 `/place` 的 409 当探测器
            # （`skill/SKILL.md` 明令禁止这么干，实测也确实踩到了）。
            self.tiles: dict[tuple[int, int], dict] = {}
            self.tiles_loaded = False
            self.tiles_settled = False
            self.fetched_chunks: set[tuple[int, int]] = set()
            self._map_requests: list[tuple[int, int, int, int]] = []

            # 命令回执环形缓冲（由 runner 在收到 WS ack 后写入，供策略即时避坑）
            self.recent_acks: list[dict] = []

            # 轮询来的两样（不是推送）
            self.rates_core: dict[str, float] = {}
            self.rates_stored: dict[str, float] = {}
            self.rates_tick = 0
            self.stalls: list[dict] = []
            self.stalls_tick = 0

            self.state_at = 0.0       # 最后一次 state 帧的墙钟
            self.frames = 0

    # ---------------------------------------------------------------- 写入

    def on_frame(self, ch, data, tick):
        with self._lock:
            self.frames += 1
            if ch == "state" and isinstance(data, dict):
                self.tick = data.get("tick", self.tick)
                self.playing = bool(data.get("playing"))
                self.paused = bool(data.get("paused"))
                self.fog = bool(data.get("fog"))
                self.team = data.get("team", self.team)
                self.team_id = data.get("teamId", self.team_id)
                self.world_w = data.get("worldW", self.world_w)
                self.world_h = data.get("worldH", self.world_h)
                self.state_at = time.time()
            elif ch == "units" and isinstance(data, list):
                self.units = data
            elif ch == "buildings" and isinstance(data, list):
                self.buildings = data
            elif ch == "factory" and isinstance(data, list):
                self.factory = data
            elif ch == "drill" and isinstance(data, list):
                self.drill = data
            elif ch == "events" and isinstance(data, list):
                self.events = data
            elif ch == "rates" and isinstance(data, dict):
                # WS 推的是**裸的** rates 对象；REST 那边多一层 {"rates": ...} 包装
                self._apply_rates(data.get("core"), data.get("stored"))
            elif ch == "stalls" and isinstance(data, list):
                self.stalls = data
                self.stalls_tick = self.tick

    def _apply_rates(self, core, stored):
        self.rates_core = {k: v.get("perSecond", 0.0)
                           for k, v in (core or {}).items()}
        self.rates_stored = {k: v.get("perSecond", 0.0)
                             for k, v in (stored or {}).items()}
        self.rates_tick = self.tick

    def set_rates(self, payload):
        """`/rates` 的响应体：`{"agent":..,"rates":{"core":{..},"stored":{..}}}`。

        WS 的 `rates` 通道走 `_apply_rates`（少一层包装）。两者保留是因为
        `--poll-hz` 还留着做兜底：推送通道万一断，轮询能把数据接上。
        """
        rates = (payload or {}).get("rates") or {}
        with self._lock:
            self._apply_rates(rates.get("core"), rates.get("stored"))

    def set_stalls(self, payload):
        with self._lock:
            self.stalls = (payload or {}).get("stalls") or []
            self.stalls_tick = self.tick

    def set_tiles(self, items):
        """`/map` 的 `tiles` 数组。按 (x,y) 索引；合并进地形缓存。"""
        with self._lock:
            for t in items or []:
                tx, ty = t.get("x"), t.get("y")
                if tx is None or ty is None:
                    continue
                self.tiles[(tx, ty)] = t
                self.fetched_chunks.add((int(tx) // 32, int(ty) // 32))
            self.tiles_loaded = True

    def push_ack(self, ack: dict):
        """写入一条规范化的命令回执，供策略读取（保留最近 64 条）。"""
        with self._lock:
            self.recent_acks.append(ack)
            if len(self.recent_acks) > 64:
                del self.recent_acks[:-64]

    def failed_acks(self, since_tick: int = 0) -> list[dict]:
        """返回自 `since_tick` 以来失败的命令回执列表。"""
        with self._lock:
            return [a for a in self.recent_acks
                    if not a.get("ok") and int(a.get("tick") or 0) >= since_tick]

    def request_map(self, x: int, y: int, w: int = 32, h: int = 32):
        """策略按需请求补拉一块 `/map`（非阻塞，由 runner 异步拉取）。"""
        with self._lock:
            ww = self.world_w or 512
            wh = self.world_h or 512
            x0 = max(0, min(ww - 1, int(x)))
            y0 = max(0, min(wh - 1, int(y)))
            rw = max(1, min(64, int(w), ww - x0))
            rh = max(1, min(64, int(h), wh - y0))
            while rw * rh > 4096:
                if rw >= rh:
                    rw -= 1
                else:
                    rh -= 1
            req = (x0, y0, rw, rh)
            if req not in self._map_requests and len(self._map_requests) < 16:
                self._map_requests.append(req)

    def drain_map_requests(self) -> list[tuple[int, int, int, int]]:
        """取出并清空待拉取的 `/map` 区域列表（供 runner 消费）。"""
        with self._lock:
            out = list(self._map_requests)
            self._map_requests.clear()
            return out

    def has_chunk(self, cx: int, cy: int) -> bool:
        with self._lock:
            return (cx, cy) in self.fetched_chunks

    def mark_tiles_settled(self):
        """地形/视野快照稳定了（`run.py` 拉到连续两次可见格数一样时置真）。

        **`tiles_loaded` 与 `tiles_settled` 不是一回事**：前者只是「拉到过一次」，
        而刚换图那几帧的迷雾位图还没算满视野圈，这时候的快照是**残缺的**。
        要按地形选址的策略应当等 `tiles_settled`，否则同一张图会选出不同的目标。
        """
        with self._lock:
            self.tiles_settled = True

    # ---------------------------------------------------------------- 查询

    def tile(self, x, y):
        with self._lock:
            return self.tiles.get((x, y))

    def all_tiles(self):
        """地形缓存的副本，`[( (x,y), tile ), ...]`。

        要遍历地形就用它 —— 直接 `for k, v in world.tiles.items()` 会与推送
        线程的写入撞上（`RuntimeError: dictionary changed size during iteration`），
        而且那种错是偶发的，跑十局才炸一次。
        """
        with self._lock:
            return list(self.tiles.items())

    def buildable(self, x, y):
        """这一格能不能下建造单。

        优先使用 `/map` 返回的引擎级字段 `solid` / `passable`（API 1.5+）；
        连旧版服务端未返回这两个字段时，自动退回保守排除（`block != air` /
        `deep` / 水面 / 液体）。

        **`liquid` 为 `"air"` 表示没有液体**（`HttpApi.putLiquidInfo`），
        不是「有液体」—— 把 `"air"` 当真会把整张图判成不可建
        （实测踩过一次：核心四周全被判死）。

        `block == "air"` 只说明**没有建筑**，不说明地面平 ——
        矿脉挂 `overlay`，而矿脉上是可以建的（钻机就建在上面）。
        """
        t = self.tile(x, y)
        if not t or not t.get("visible"):
            return False
        if t.get("solid") is True:
            return False
        if t.get("passable") is False:
            return False
        if t.get("block") != "air":
            return False
        if t.get("deep"):
            return False
        floor = str(t.get("floor", ""))
        if "water" in floor:
            return False
        liquid = str(t.get("liquid", ""))
        if liquid and liquid != "air":
            return False
        return True

    def age(self) -> float:
        """距上一帧 state 多久（秒）。用来发现「连接活着但游戏没在推」。"""
        with self._lock:
            return time.time() - self.state_at if self.state_at else 1e9

    def rate(self, item) -> float:
        """核心库存里某物品的净速率（/秒）。窗口内没变化就是 0。"""
        with self._lock:
            return self.rates_core.get(item, 0.0)

    def own(self, arr):
        """过滤出己方的条目（推送里也含视野内敌方）。"""
        tid = self.team_id
        return [b for b in arr if b.get("team") == tid]

    def enemies(self, arr):
        """过滤出当前视野内非己方、非中立(team=0)的敌方条目。"""
        tid = self.team_id
        return [b for b in arr if b.get("team") not in (None, tid, 0)]

    def enemy_buildings(self):
        return self.enemies(self.buildings)

    def enemy_units(self):
        return self.enemies(self.units)

    def enemy_cores(self):
        return [b for b in self.enemy_buildings()
                if str(b.get("block", "")).startswith("core")]

    def cores(self):
        """己方核心。引擎里核心的 block 名都以 `core` 开头。"""
        return [b for b in self.own(self.buildings)
                if str(b.get("block", "")).startswith("core")]

    def block_at(self, x, y):
        for b in self.buildings:
            if b.get("x") == x and b.get("y") == y:
                return b
        return None

    def builders(self):
        """能建造的己方单位（`canBuild`）。"""
        return [u for u in self.own(self.units) if u.get("canBuild")]

    def unit_ids(self, pred=None):
        return [u["id"] for u in self.own(self.units)
                if pred is None or pred(u)]

    def stall_count(self) -> int:
        with self._lock:
            return len(self.stalls)

    def ready(self) -> bool:
        """够不够开始决策：有 tick、有队伍、有建筑表。"""
        with self._lock:
            return (self.tick > 0 and self.team_id >= 0
                    and self.world_w > 0 and self.state_at > 0)

    def snapshot(self) -> dict:
        """给日志/轨迹用的浅拷贝（**不要**交给策略去改）。"""
        with self._lock:
            return {
                "tick": self.tick,
                "playing": self.playing,
                "team": self.team,
                "teamId": self.team_id,
                "units": len(self.units),
                "buildings": len(self.buildings),
                "stalls": len(self.stalls),
                "rates": dict(self.rates_core),
            }
