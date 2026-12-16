#!/usr/bin/env python3
"""bot 运行时：感知 → 决策 → 执行 → 反馈，一局从头跑到尾不停。

    python -m bots.run --agent beta                      # 用默认策略
    python -m bots.run --agent beta --strategy demo
    python -m bots.run --agent beta --decide-hz 10       # 每秒决策 10 次
    python -m bots.run --agent beta --dry-run            # 只决策不发命令
    python -m bots.run --agent beta --seconds 60         # 跑一分钟后自己停

### 为什么是这个形状

YG 要的三层是「LLM 写 bot / bot 毫秒级执行 / 引擎跑规则」。落到代码：

| 层 | 在哪 | 节奏 |
|---|---|---|
| LLM | 编辑 `bots/strategy/*.py` | 秒级到分钟级 |
| **bot（本文件）** | 常驻进程 | 决策 5 Hz，感知 20 Hz |
| 引擎 | 服务端 | 60 tick/s |

**LLM 不在决策回路里** —— 它只改文件，本进程热加载后立刻生效，`mem` 不丢。
这是与「LLM 每步都问一次」的本质区别：那个是秒级反应，这个是毫秒级。

### 为什么决策 5 Hz 而不是 60 Hz

决策频率和感知频率是两件事：
- 感知（WS 推送）20 Hz —— 世界变了能马上知道；
- 决策 5 Hz —— 每 200 ms 重新规划一次，对人手操作已经是上限量级。

把决策提到 60 Hz 只会产生大量重复意图（每拍都「要建同一格」），
而引擎那边 `/place` 是排队的，重复下单只会把队列塞满。
**真正需要高频的是「反应」不是「规划」** —— 反应靠 `mem` 里记的状态迁移，
不是靠在 `decide` 里空转。
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import queue
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "bots"

from bots import actions
from bots.sandbox import LatencyTracker, audit_strategy_file
from bots.transport import ArenaLink, WsError
from bots.world import World


class Poller(threading.Thread):
    """`/rates` 与 `/stalls` 的**兜底**轮询。

    2026-10-20 起这两个数据有 WS 通道（`rates` / `stalls`），正常情况不再需要
    轮询 —— 默认 `--poll-hz 0` 关闭。留着是因为：推送断线重连的那几秒里，
    轮询能把产率与告警接上，而策略不该在断线窗口看到空数据。

    单独一条线程的理由仍然成立：`/stalls` 一次请求在服务端要等一个 tick
    （实测 P50 13.64 ms），放在决策循环里会吃掉一大截决策预算。
    """

    def __init__(self, world, token, agent, host, port, interval=1.0, window=10):
        super().__init__(name="bot-poll", daemon=True)
        self.world = world
        self.token = token
        self.agent = agent
        self.host = host
        self.port = port
        self.interval = interval
        self.window = window
        self.stop_evt = threading.Event()
        self.errors = 0
        self.ok = 0

    def _get(self, path):
        url = f"http://{self.host}:{self.port}/v1/{self.agent}/{path}"
        req = urllib.request.Request(
            url, headers={"Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode("utf-8"))

    def run(self):
        while not self.stop_evt.is_set():
            try:
                r = self._get(f"rates?window={self.window}")
                if r.get("ok"):
                    self.world.set_rates(r.get("data"))
                s = self._get("stalls")
                if s.get("ok"):
                    self.world.set_stalls(s.get("data"))
                self.ok += 1
            except Exception:
                self.errors += 1
            self.stop_evt.wait(self.interval)

    def stop(self):
        self.stop_evt.set()


class Loader:
    """策略热加载：改文件就生效，实例重建，`mem` 保留。可选 AST 沙箱审查。"""

    def __init__(self, name, sandbox=False):
        self.name = name
        self.sandbox = sandbox
        self.module = None
        self.obj = None
        self.generation = 0
        self._mtime = None
        self.load()

    def _strategy_path(self) -> Path:
        return Path(__file__).resolve().parent / "strategy" / f"{self.name}.py"

    def _stamps(self):
        pkg = Path(__file__).resolve().parent / "strategy"
        return tuple(sorted(
            (p.name, p.stat().st_mtime_ns)
            for p in pkg.glob("*.py")))

    def load(self):
        if self.sandbox:
            v = audit_strategy_file(self._strategy_path())
            if v:
                raise WsError("策略未通过沙箱合规审查:\n  - " + "\n  - ".join(v))
        modname = f"bots.strategy.{self.name}"
        if self.module is None:
            self.module = importlib.import_module(modname)
        else:
            self.module = importlib.reload(self.module)
        cls = getattr(self.module, "Strategy", None)
        if cls is None:
            raise WsError(f"{modname} 里没有 Strategy 类")
        self.obj = cls()
        self.generation += 1
        self._mtime = self._stamps()
        return self.obj

    def poll(self):
        """文件变了就重载，返回 True。"""
        cur = self._stamps()
        if cur == self._mtime:
            return False
        self._mtime = cur
        try:
            self.load()
            return True
        except Exception:
            trace = traceback.format_exc(limit=4)
            print(f"[bot] 策略重载失败（继续用上一版）:\n{trace}")
            return False


class Recorder:
    """轨迹：每拍一行 JSONL。给 LLM 复盘用，也给 `drive/agent-trail.py` 看。"""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = self.path.open("a", encoding="utf-8")

    def write(self, rec):
        self.fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self.fh.flush()

    def close(self):
        try:
            self.fh.close()
        except Exception:
            pass


def http_get(host, port, agent, token, path, timeout=20):
    url = f"http://{host}:{port}/v1/{agent}/{path}"
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def load_map_rect(world, host, port, agent, token, x0, y0, w, h):
    """拉一块矩形 `/map` 并合入 `world.tiles`。返回本次可见格数量。"""
    x0 = max(0, int(x0))
    y0 = max(0, int(y0))
    w = max(1, min(64, int(w), max(1, world.world_w - x0)))
    h = max(1, min(64, int(h), max(1, world.world_h - y0)))
    r = http_get(host, port, agent, token, f"map?x={x0}&y={y0}&w={w}&h={h}")
    data = r.get("data") or {}
    tiles = data.get("tiles") or []
    world.set_tiles(tiles)
    return sum(1 for t in tiles if t.get("visible"))


def load_map_around(world, host, port, agent, token, cx, cy, size=64):
    """拉核心周围一片地形，最多 4096 格（`/map` 的单次上限）。

    地形（`floor` / `drop` / `overlay`）是静态的，但 **`visible` 不是** ——
    刚换图的那几帧里，迷雾位图还没把新核心的视野圈算满，于是同一次
    `/map` 请求落在不同 tick 上会返回**不同数量的可见格**。
    实测后果：同一个策略在同一张图上选出三种不同的矿（copper / sand / coal），
    因为它们「当时可见」的候选集不一样 —— 这不是策略不稳定，是**感知面**不稳定。

    所以这里返回的不只是格数：调用方要比对两次拉取的**可见格数量**，
    一直拉到连续两次一样，才把 `tiles_settled` 置真，策略再开始决策。
    真人玩家看到的是画好了的屏幕，不是画到一半的雾。
    """
    x0 = max(0, cx - size // 2)
    y0 = max(0, cy - size // 2)
    w = max(1, min(size, world.world_w - x0))
    h = max(1, min(size, world.world_h - y0))
    return load_map_rect(world, host, port, agent, token, x0, y0, w, h)


class MapFetcher(threading.Thread):
    """后台异步 `/map` 补图线程：消费策略 `world.request_map()` 与单位探开的新区块。

    把 HTTP `/map` 留在独立线程里，保证 5 Hz 决策循环绝不被网络请求阻塞。
    """

    def __init__(self, world, token, agent, host, port, min_interval=0.6):
        super().__init__(name="bot-map", daemon=True)
        self.world = world
        self.token = token
        self.agent = agent
        self.host = host
        self.port = port
        self.min_interval = min_interval
        self.q: "queue.Queue[tuple[int, int, int, int]]" = queue.Queue(maxsize=16)
        self.stop_evt = threading.Event()
        self.fetches = 0
        self.errors = 0

    def enqueue(self, rect):
        try:
            self.q.put_nowait(rect)
        except queue.Full:
            pass

    def run(self):
        while not self.stop_evt.is_set():
            try:
                x0, y0, w, h = self.q.get(timeout=0.3)
            except queue.Empty:
                continue
            try:
                load_map_rect(self.world, self.host, self.port,
                              self.agent, self.token, x0, y0, w, h)
                self.fetches += 1
            except Exception:
                self.errors += 1
            if self.min_interval > 0:
                self.stop_evt.wait(self.min_interval)

    def stop(self):
        self.stop_evt.set()


def main() -> int:
    ap = argparse.ArgumentParser(description="ai-arena bot 运行时")
    ap.add_argument("--agent", default="beta")
    ap.add_argument("--strategy", default="demo")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--ws-port", type=int, default=7200)
    ap.add_argument("--http-port", type=int, default=7199)
    ap.add_argument("--decide-hz", type=float, default=5.0)
    ap.add_argument("--sense-hz", type=int, default=20)
    ap.add_argument("--poll-hz", type=float, default=0.0,
                    help="轮询 /rates 与 /stalls 的兜底频率；0 = 关（它们现在有 WS 通道）")
    ap.add_argument("--max-cmds", type=int, default=20,
                    help="每秒最多发多少条命令（服务端每条命令新建一个线程）")
    ap.add_argument("--seconds", type=float, default=0.0, help="0 = 一直跑")
    ap.add_argument("--start-timeout", type=float, default=30.0,
                    help="等世界就绪的上限（秒）；超时退出码 2")
    ap.add_argument("--dry-run", action="store_true", help="只决策，不发命令")
    ap.add_argument("--token", default=None,
                    help="选手 Bearer token（竞赛模式下从 ARENA_TOKEN 环境变量自动读取）")
    ap.add_argument("--sandbox", action="store_true",
                    help="启用策略 AST 沙箱审查（禁止文件/网络/子进程与反射逃逸）")
    ap.add_argument("--decide-timeout-ms", type=float, default=200.0,
                    help="单拍 decide() 耗时警戒线（毫秒），连续超限 10 次自动熔断判负")
    ap.add_argument("--trace", default=None,
                    help="轨迹文件；默认 _work/bot-trace-<agent>.jsonl")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    world = World()
    loader = Loader(args.strategy, sandbox=args.sandbox)
    print(f"[bot] 策略 {args.strategy} 已加载（第 {loader.generation} 代"
          f"{'，沙箱开启' if args.sandbox else ''}）")

    link = ArenaLink(args.agent, args.host, args.ws_port, args.http_port,
                     hz=args.sense_hz, token=args.token)
    link.on_frame = world.on_frame
    link.on_hello = lambda info: print(
        f"[bot] 连上：agent={info.get('agent')} team={info.get('team')} "
        f"api={info.get('apiPort')} ws={info.get('wsPort')}")
    link.on_error = lambda m: print(f"[bot] {m}")

    trace_path = args.trace or (
        Path(__file__).resolve().parent.parent / "_work" / f"bot-trace-{args.agent}.jsonl")
    rec = Recorder(trace_path)

    poller = Poller(world, link.token, args.agent, args.host, args.http_port,
                    interval=1.0 / max(0.1, args.poll_hz))
    if args.poll_hz > 0:
        poller.start()
    map_fetcher = MapFetcher(world, link.token, args.agent, args.host, args.http_port)
    map_fetcher.start()
    link.start()

    # 等世界就绪（采样，不是干等）。
    #
    # **必须有时限。** 这一段在 `--seconds` 的 deadline 之前，不加界的话
    # `--seconds` 管不到它 —— 实测踩过：一次对照实验里某一个 bot 的服务端
    # 当时没起来，世界永远不 ready，它就在这里挂了 **12 小时**，
    # 整组实验卡在第二轮，看起来像「脚本没反应」。
    started = time.monotonic()
    wait_until = started + args.start_timeout
    while not world.ready():
        if time.monotonic() > wait_until:
            print(f"[bot] 等世界就绪超时（{args.start_timeout:g}s）"
                  f"——收帧 {link.frames}、重连 {link.reconnects} 次。"
                  f"查：服务器在跑吗？token 对吗？")
            rec.close()
            map_fetcher.stop()
            link.stop()
            return 2
        time.sleep(0.1)

    print(f"[bot] 世界就绪 tick={world.tick} team={world.team} "
          f"{world.world_w}x{world.world_h}")
    try:
        if hasattr(loader.obj, "setup"):
            loader.obj.setup(world)
    except Exception:
        print(f"[bot] setup 异常:\n{traceback.format_exc(limit=3)}")

    mem = {}                      # 跨决策、跨热加载都保留
    sent: dict[int, dict] = {}    # 命令 id → 动作，等 ack 回来对账
    send_times: list[float] = []  # 最近一秒的发令时间戳，做限流
    # `--seconds` 是「世界就绪之后跑多久」，不含启动等待 ——
    # 实验要的是固定长度的观察窗，不是固定长度的进程寿命。
    deadline = (time.monotonic() + args.seconds) if args.seconds > 0 else None
    period = 1.0 / max(0.1, args.decide_hz)
    next_tick_at = time.monotonic()
    nb_decisions = nb_actions = nb_errors = nb_reloads = 0
    nb_ack_ok = nb_ack_err = nb_rate_limited = 0
    latency = LatencyTracker(limit_ms=args.decide_timeout_ms, max_strikes=10)
    run_started = time.monotonic()
    exit_code = 0
    forfeit_reason = ""
    last_note = None
    tiles_seen = {"visible": -1, "stable": 0, "loads": 0}
    last_chunk_scan = 0.0
    requested_chunks: set[tuple[int, int]] = set()

    try:
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                break

            # ⓪ 地形 / 视野快照：拉到「连续两次可见格数一样」为止
            if not world.tiles_settled:
                cores = world.cores()
                if cores:
                    try:
                        n = load_map_around(world, args.host, args.http_port,
                                            args.agent, link.token,
                                            cores[0]["x"], cores[0]["y"])
                        if tiles_seen.get("visible") == n:
                            tiles_seen["stable"] += 1
                        else:
                            tiles_seen["stable"] = 0
                        tiles_seen["visible"] = n
                        tiles_seen["loads"] += 1
                        if tiles_seen["stable"] >= 1:
                            world.mark_tiles_settled()
                            print(f"[bot] 视野已稳定：{n} 个可见格"
                                  f"（拉了 {tiles_seen['loads']} 次）")
                        elif tiles_seen["loads"] >= 6:
                            world.mark_tiles_settled()
                            print(f"[bot] 视野一直在变（{n} 格 / "
                                  f"{tiles_seen['loads']} 次），先按当前快照决策")
                        time.sleep(0.35)
                    except Exception as e:
                        print(f"[bot] 地形拉取失败（下拍再试）: {e}")
                        time.sleep(0.5)

            # ① 热加载
            if loader.poll():
                nb_reloads += 1
                print(f"[bot] 策略已热加载（第 {loader.generation} 代），mem 保留 {len(mem)} 项")

            # ② 决策（含单拍耗时画像与连续超时熔断）
            acts = []
            d_t0 = time.perf_counter()
            try:
                acts = loader.obj.decide(world, mem) or []
            except Exception:
                nb_errors += 1
                err = traceback.format_exc(limit=3)
                print(f"[bot] 决策异常:\n{err}")
                rec.write({"t": time.time(), "tick": world.tick,
                           "error": err.splitlines()[-1]})
                acts = []
            d_ms = (time.perf_counter() - d_t0) * 1000.0
            if latency.record(d_ms):
                forfeit_reason = f"decide_timeout(>{args.decide_timeout_ms:g}ms x10)"
                print(f"[bot] 决策连续超时熔断：{forfeit_reason}")
                exit_code = 3
                break
            nb_decisions += 1

            # ③ 执行
            now = time.monotonic()
            send_times = [t for t in send_times if now - t < 1.0]
            for a in acts:
                a = actions.expand_units(a, world)
                if a is None:
                    continue
                endpoint, params = actions.encode(a)
                if endpoint is None:
                    print(f"[bot] 动作无法识别: {params}")
                    continue
                if args.dry_run:
                    print(f"[bot][dry] {endpoint} {params}")
                    continue
                if len(send_times) >= args.max_cmds:
                    nb_rate_limited += 1
                    rec.write({"t": time.time(), "tick": world.tick,
                               "dropped": a, "why": "rate-limit"})
                    continue
                try:
                    cid = link.send_cmd(endpoint, params)
                    sent[cid] = {"endpoint": endpoint, "params": params,
                                 "tick": world.tick, "t": time.time()}
                    send_times.append(now)
                    nb_actions += 1
                except Exception as e:
                    print(f"[bot] 发令失败: {e}")

            # ④ 收 ack（不阻塞），同时回流给 world 与策略 on_ack 钩子
            for ack in link.drain_acks():
                cid = ack.get("id")
                orig = sent.pop(cid, None)
                body = ack.get("body")
                ok = bool(isinstance(body, dict) and body.get("ok"))
                if ok:
                    nb_ack_ok += 1
                else:
                    nb_ack_err += 1
                    if ack.get("status") == 429 or (isinstance(body, dict) and body.get("code") == 1429):
                        nb_rate_limited += 1
                ack_rec = {
                    "id": cid,
                    "tick": world.tick,
                    "status": ack.get("status"),
                    "ok": ok,
                    "code": body.get("code") if isinstance(body, dict) else None,
                    "error": body.get("error") if isinstance(body, dict) else None,
                    "endpoint": (orig or {}).get("endpoint"),
                    "params": (orig or {}).get("params") or {},
                }
                world.push_ack(ack_rec)
                if hasattr(loader.obj, "on_ack"):
                    try:
                        loader.obj.on_ack(world, mem, ack_rec)
                    except Exception:
                        nb_errors += 1
                        print(f"[bot] on_ack 异常:\n{traceback.format_exc(limit=3)}")
                rec.write({"t": time.time(), "tick": world.tick,
                           "ack": {"id": cid, "status": ack.get("status"),
                                   "ok": ok,
                                   "action": orig,
                                   "body": body}})
                if not ok and not args.quiet:
                    print(f"[bot] 命令失败 id={cid} {ack.get('status')} "
                          f"{(orig or {}).get('endpoint')} → "
                          f"{json.dumps(body, ensure_ascii=False)[:200]}")

            # ④b 动态补图：消费策略 request_map() + 自动补拉己方单位探到的新 32×32 区块
            if world.tiles_settled:
                for rect in world.drain_map_requests():
                    map_fetcher.enqueue(rect)
                now_m = time.monotonic()
                if now_m - last_chunk_scan >= 2.0:
                    last_chunk_scan = now_m
                    for u in world.own(world.units):
                        ux = int(u.get("tileX") if u.get("tileX") is not None else (u.get("x", 0) / 8))
                        uy = int(u.get("tileY") if u.get("tileY") is not None else (u.get("y", 0) / 8))
                        ck = (ux // 32, uy // 32)
                        if not world.has_chunk(*ck) and ck not in requested_chunks:
                            requested_chunks.add(ck)
                            map_fetcher.enqueue((ck[0] * 32, ck[1] * 32, 32, 32))
                            break

            # ⑤ 决策轨迹（只在 note 变化时写，避免刷屏）
            note = mem.get("note")
            if note != last_note or acts:
                rec.write({"t": time.time(), "tick": world.tick,
                           "decisions": nb_decisions, "note": note,
                           "acts": acts, "gen": loader.generation,
                           "mem": {k: v for k, v in mem.items()
                                   if k not in ("note",)}})
                last_note = note
                if note and not acts and not args.quiet:
                    print(f"[bot] note: {note}")

            # ⑥ 节流（采样间隔，不是判据）
            next_tick_at += period
            sleep_for = next_tick_at - time.monotonic()
            if sleep_for > 0:
                time.sleep(sleep_for)
            else:
                next_tick_at = time.monotonic()

    except KeyboardInterrupt:
        print("\n[bot] Ctrl-C")
    finally:
        try:
            loader.obj.teardown(world)
        except Exception:
            pass
        poller.stop()
        map_fetcher.stop()
        link.stop()
        elapsed_min = max(1e-3, (time.monotonic() - run_started) / 60.0)
        lat_sum = latency.summary()
        apm = round(nb_actions / elapsed_min, 1)
        rec.write({"t": time.time(), "tick": world.tick, "stop": True,
                   "decisions": nb_decisions, "actions": nb_actions,
                   "ack_ok": nb_ack_ok, "ack_err": nb_ack_err,
                   "rate_limited": nb_rate_limited, "apm": apm,
                   "errors": nb_errors, "reloads": nb_reloads,
                   "frames": link.frames, "reconnects": link.reconnects,
                   "poll_ok": poller.ok, "poll_err": poller.errors,
                   "map_fetches": map_fetcher.fetches,
                   "forfeit_reason": forfeit_reason,
                   **lat_sum})
        rec.close()
        print(f"[bot] 结束：决策 {nb_decisions} 次、动作 {nb_actions} 条 (APM {apm})、"
              f"P95 {lat_sum['decide_p95_ms']}ms、限流 {nb_rate_limited} 次、异常 {nb_errors} 次")
        print(f"[bot] 收帧 {link.frames}、重连 {link.reconnects} 次、"
              f"补图 {map_fetcher.fetches} 次、轮询 {poller.ok}/{poller.ok + poller.errors}")
        print(f"[bot] 轨迹 → {trace_path}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
