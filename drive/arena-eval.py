#!/usr/bin/env python3
"""成对评估：同一批种子跑多个策略，按种子配对比较。

    python drive/arena-eval.py --seeds 1,2,3
    python drive/arena-eval.py --seeds 1-5 --contenders miner,null --seconds 90
    python drive/arena-eval.py --seeds 1,2 --contenders miner --repeat 2   # 自检可复现性

为什么需要它（`docs/TODO.md` §17.7 的三条硬要求）：

1. **固定 `map` + `seed`**。官方 PvP 图每次 `loadMap` 都会重铺矿与墙
   （[ENGINE-NOTES](../docs/ENGINE-NOTES.md) §37.5），不钉种子就没有
   「同一个局面跑两次」这回事 —— 实测同条件跑出过三种目标矿。
2. **记录策略选了什么**（`picked.anchor` / `ore`）。不看这个，
   「产量变了」会被误读成引擎不稳，而往往只是选了另一处矿。
3. **重复跑要换种子，不要重复同一种子**。同种子重复测的是脚本确定性
   （已证明恒为 0），换种子才是在测「策略在这批图上的分布」。

为什么不给单一总分：`§15.3` 的教训 —— 一个标量目标会诱导策略去优化这个标量
而不是赢下对局（那一轮 AI 把方块数从 432 砍到 34、产量归零，仍「不亏」）。
所以这里只报**指标向量**，配对比较逐指标给差；要不要折算成胜负由调用方决定。

这是维护者工具（`drive/`），含地图名与实测数字，**不进 `skill/`**。
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

HTTP = "http://127.0.0.1:7199"
AGENT = "alpha"


# ---------------------------------------------------------------- HTTP

def _req(path, method="GET", token=None, timeout=120, tries=25):
    """带重试的请求。

    `/referee/setup` 会清空并重建 agent 表，那之后几百毫秒内请求会 401 ——
    不是凭据错，是表在换。**注意参数名是 `token`，别再把 token 当 `method`
    位置传进去**（这个错犯过四次，每次都表现为「全是 401，以为凭据坏了」）。
    """
    last = None
    for i in range(tries):
        r = urllib.request.Request(HTTP + path, method=method)
        if token:
            r.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.HTTPError, urllib.error.URLError) as e:
            last = e
            if i + 1 < tries:
                time.sleep(0.5)
    raise RuntimeError(f"请求一直失败: {path}: {last}")


def admin_token() -> str:
    p = ROOT / "server-run" / "admin-token.txt"
    if not p.exists():
        raise SystemExit(f"找不到裁判凭据：{p}（先 `python start.py play` 起一次）")
    return p.read_text(encoding="utf-8-sig").strip()


def agent_token(agent=AGENT, adm_token: str | None = None) -> str:
    """获取指定 agent 的 Bearer 令牌；竞赛隔离模式下自动附带裁判凭据。"""
    tok = adm_token
    try:
        return _req(f"/v1/bridge/{agent}", token=tok)["data"]["token"]
    except RuntimeError:
        if not tok:
            tok = admin_token()
            return _req(f"/v1/bridge/{agent}", token=tok)["data"]["token"]
        raise


def core_of(token, agent=AGENT):
    """(核心库存, 核心 id, 全部己方建筑)。没有核心时前两项为 None。"""
    bd = _req(f"/v1/{agent}/buildings?view=own", token=token)["data"]["buildings"]
    cores = [b for b in bd if str(b.get("block", "")).startswith("core")]
    if not cores:
        return None, None, bd
    return dict(cores[0].get("items") or {}), cores[0].get("id"), bd


def stable_core(token, gap=0.8, timeout=60, agent=AGENT):
    """等到核心库存**连续两次读数一致**再当开局。

    不能只看「核心 id 变了」：换图后地图自带的核心会先出现一瞬（官方 PvP 图
    自带每种资源 2000），随后才被本模组放下的核心替换 —— 两个核心 id 都跟
    上一局不同，id 判据会提前放行，抓到的是 2000 系列，`delta` 变成 −2000。
    """
    t0 = time.time()
    prev = None
    while time.time() - t0 < timeout:
        items, cid, bd = core_of(token, agent=agent)
        if items is not None:
            key = (cid, tuple(sorted(items.items())))
            if prev == key:
                return items, cid, bd
            prev = key
        time.sleep(gap)
    raise RuntimeError(f"{agent} 核心库存一直不稳定")


def counts(bd):
    out = {}
    for b in bd:
        k = b.get("block")
        out[k] = out.get(k, 0) + 1
    return out


def trace_profile(path: Path, secs: float | None = None) -> dict:
    """从 bot trace JSONL 提取完整行为画像（APM、错误率、限流、P50/P95/Max 耗时、判负原因）。"""
    ok = err = rate_limited = 0
    notes: list[str] = []
    picked = None
    stop_ev = None
    if path.exists():
        with path.open(encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("event") == "stop":
                    stop_ev = ev
                    continue
                a = ev.get("ack")
                if isinstance(a, dict):
                    if a.get("ok"):
                        ok += 1
                    else:
                        err += 1
                        if a.get("code") == 1429:
                            rate_limited += 1
                if ev.get("note"):
                    notes.append(ev["note"])
                mem = ev.get("mem")
                if isinstance(mem, dict) and mem.get("picked"):
                    picked = mem["picked"]

    if isinstance(stop_ev, dict):
        ok = max(ok, int(stop_ev.get("ack_ok") or 0))
        err = max(err, int(stop_ev.get("ack_err") or 0))
        rate_limited = max(rate_limited, int(stop_ev.get("rate_limited") or 0))

    total = ok + err
    err_rate = round((err / total * 100.0) if total else 0.0, 2)
    apm = float(stop_ev.get("apm") or 0.0) if isinstance(stop_ev, dict) else 0.0
    if apm == 0.0 and total > 0 and secs and secs > 0:
        apm = round(total / (secs / 60.0), 1)

    return {
        "cmd_ok": ok,
        "cmd_err": err,
        "err_rate": err_rate,
        "rate_limited": rate_limited,
        "apm": round(apm, 1),
        "decide_p50_ms": float(stop_ev.get("decide_p50_ms") or 0.0) if isinstance(stop_ev, dict) else 0.0,
        "decide_p95_ms": float(stop_ev.get("decide_p95_ms") or 0.0) if isinstance(stop_ev, dict) else 0.0,
        "decide_max_ms": float(stop_ev.get("decide_max_ms") or 0.0) if isinstance(stop_ev, dict) else 0.0,
        "timeout_over_count": int(stop_ev.get("timeout_over_count") or 0) if isinstance(stop_ev, dict) else 0,
        "forfeit_reason": str(stop_ev.get("forfeit_reason") or "") if isinstance(stop_ev, dict) else "",
        "notes": notes[-3:],
        "picked": picked,
    }


def trace_stats(path: Path):
    """(ack 成功数, ack 失败数, 末尾 note, 最后选中的目标)。"""
    p = trace_profile(path)
    return p["cmd_ok"], p["cmd_err"], p["notes"], p["picked"]


# ---------------------------------------------------------------- 一局

def one_run(map_name, seed, contender, seconds, out_dir):
    """跑一局。`contender == "null"` 是**对照组**：跑同一个策略但 `--dry-run`。

    对照组的意图是「决策一样、不发命令」，不是「没有策略」—— 所以它借用
    `miner` 的决策、只把命令拦下来。一开始把它写成 `--strategy null`，
    结果 `ModuleNotFoundError: bots.strategy.null`，而那一局还因为
    `produced=0` 看起来「成功且产量为 0」—— **假绿**。
    所以下面 `valid` 一律要求 `bot_rc == 0`。
    """
    strategy, dry = ("miner", True) if contender == "null" else (contender, False)
    adm = admin_token()
    _req(f"/v1/referee/setup?map={map_name}&seed={seed}", "POST", adm)
    _req("/v1/referee/start", "POST", adm)
    token = agent_token()
    items0, _, _ = stable_core(token)
    tick0 = _req(f"/v1/{AGENT}/state", token=token)["data"]["tick"]

    trace = out_dir / f"trace-{map_name}-s{seed}-{contender}.jsonl"
    if trace.exists():
        trace.unlink()
    cmd = [sys.executable, "-X", "utf8", "-m", "bots.run",
           "--agent", AGENT, "--strategy", strategy,
           "--seconds", str(seconds), "--trace", str(trace), "--quiet"]
    if dry:
        cmd.append("--dry-run")
    t0 = time.time()
    p = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=seconds + 180)
    wall = time.time() - t0

    items1, _, bd1 = stable_core(token)
    tick1 = _req(f"/v1/{AGENT}/state", token=token)["data"]["tick"]
    drill = _req(f"/v1/{AGENT}/drill", token=token)["data"]["drills"]
    stalls = _req(f"/v1/{AGENT}/stalls", token=token)["data"]
    ok, err, notes, picked = trace_stats(trace)

    delta = {i: items1.get(i, 0) - items0.get(i, 0)
             for i in sorted(set(items0) | set(items1))}
    drill_ips = round(sum(d.get("itemsPerSecond") or 0 for d in drill), 3)
    rec = {
        "map": map_name, "seed": seed, "contender": contender,
        "dry_run": dry, "secs": round(wall, 1),
        "ticks": tick1 - tick0,
        # ⚠ `produced` / `spent` 是**净额**：拿核心库存的增/减算出来的。
        # 当钻机挖的正好是建造花掉的那个物品时，两者在同一项里相抵
        # （实测 miner seed=1：铜净 +3 = 挖 15 − 花 12，于是 spent 显示 0）。
        # 要「毛产出」看 `gross_est`：`itemsPerSecond × 时长 / 60`，
        # 假设产率恒定（钻机建好之前的那段没算进去，所以它略偏小）。
        "produced": sum(v for v in delta.values() if v > 0),
        "spent": -sum(v for v in delta.values() if v < 0),
        "gross_est": round(drill_ips * (tick1 - tick0) / 60.0, 1),
        "blocks": len(bd1), "by_block": counts(bd1),
        "items0": items0, "items1": items1, "delta": delta,
        "drill_ips": drill_ips,
        "stalled": stalls.get("stalledCount", len(stalls.get("stalls") or [])),
        "cmd_ok": ok, "cmd_err": err, "notes": notes,
        "picked": picked, "bot_rc": p.returncode,
        # 判「这一局算不算数」的两条：bot 正常退出（0）且库存增量说得通。
        # 少了前一条，`--strategy` 写错名的时候会留下一条「产出 0」的假记录 ——
        # 而那正好和最想要的对照组结果长得一模一样。
        "valid": p.returncode == 0 and all(abs(v) < 1000 for v in delta.values()),
        "why_invalid": ("bot 退出码 %s" % p.returncode) if p.returncode != 0 else
                       ("" if all(abs(v) < 1000 for v in delta.values())
                        else f"库存增量不合理 {delta}"),
    }
    if p.returncode not in (0, 2):
        rec["bot_stderr"] = (p.stderr or "")[-600:]
    return rec


# ---------------------------------------------------------------- 双 AI PvP 对抗（P1）

def _side_snapshot(agent: str, token: str):
    """读取单方核心存活、核心血量、建筑数、单位数与钻机产率。"""
    bd = _req(f"/v1/{agent}/buildings?view=own", token=token)["data"]["buildings"]
    cores = [b for b in bd if str(b.get("block", "")).startswith("core")]
    units = _req(f"/v1/{agent}/units?view=own", token=token)["data"]["units"]
    drills = _req(f"/v1/{agent}/drill", token=token)["data"]["drills"]
    items = dict(cores[0].get("items") or {}) if cores else {}
    core_hp = sum(float(c.get("health") or 0.0) for c in cores)
    combat_units = sum(1 for u in units if not u.get("canBuild"))
    drill_ips = round(sum(d.get("itemsPerSecond") or 0 for d in drills), 3)
    return {
        "core_alive": len(cores) > 0,
        "core_hp": round(core_hp, 1),
        "blocks": len(bd),
        "units": len(units),
        "combat_units": combat_units,
        "items": items,
        "drill_ips": drill_ips,
    }


def pvp_match_verdict(rec: dict) -> tuple[str, str]:
    """完全按原版 Mindustry 规则判胜负，返回 (winner_side, reason)。

    winner_side ∈ {"alpha", "beta", "draw"}。
    原版铁律：
    - 无时间上限、不按残血或积分判胜；
    - 仅当对方**全部核心被击破**（含主动 `/resign` 自毁核心）时才判胜（`core_destroyed`）；
    - 双核同毁判平（`double_ko`）；
    - 若双方均仍有核心存活（例如中途手动终止或双方无攻击陷入僵局），判未分胜负平局（`unresolved`）。
    """
    a = rec.get("alpha") or {}
    b = rec.get("beta") or {}
    a_alive = bool(a.get("core_alive", True))
    b_alive = bool(b.get("core_alive", True))
    if a_alive and not b_alive:
        return "alpha", "core_destroyed"
    if b_alive and not a_alive:
        return "beta", "core_destroyed"
    if not a_alive and not b_alive:
        return "draw", "double_ko"
    return "draw", "unresolved"


def compute_elo(matches: list[dict], contenders: list[str],
                k: float = 32.0, base: float = 1500.0) -> dict[str, float]:
    """按对局顺序计算标准 Elo 评分（平局计 0.5 分）。"""
    ratings = {c: float(base) for c in contenders}
    for m in matches:
        if not m.get("valid", True):
            continue
        ca = m["alpha"]["contender"]
        cb = m["beta"]["contender"]
        ratings.setdefault(ca, float(base))
        ratings.setdefault(cb, float(base))
        ra, rb = ratings[ca], ratings[cb]
        ea = 1.0 / (1.0 + 10.0 ** ((rb - ra) / 400.0))
        eb = 1.0 - ea
        winner = m.get("winner") or pvp_match_verdict(m)[0]
        if winner == "alpha":
            sa, sb = 1.0, 0.0
        elif winner == "beta":
            sa, sb = 0.0, 1.0
        else:
            sa, sb = 0.5, 0.5
        ratings[ca] = round(ra + k * (sa - ea), 1)
        ratings[cb] = round(rb + k * (sb - eb), 1)
    return ratings


def one_pvp_run(map_name: str, seed: int, strat_a: str, strat_b: str,
                seconds: float = 0.0, out_dir: Path = ROOT / "_work" / "eval",
                sandbox: bool = False) -> dict:
    """并行启动 alpha 与 beta 在同局真对抗；默认无时间上限（`seconds=0`），直到一方全部核心被击破为止。"""
    from bots.manifest import build_launch_spec, resolve_contender

    adm = admin_token()
    _req(f"/v1/referee/setup?map={map_name}&seed={seed}", "POST", adm)
    _req("/v1/referee/start", "POST", adm)
    tok_a = agent_token("alpha", adm_token=adm)
    tok_b = agent_token("beta", adm_token=adm)
    items0_a, _, _ = stable_core(tok_a, agent="alpha")
    items0_b, _, _ = stable_core(tok_b, agent="beta")
    tick0 = _req("/v1/alpha/state", token=tok_a)["data"]["tick"]

    ma = resolve_contender(strat_a)
    mb = resolve_contender(strat_b)

    tr_a = out_dir / f"pvp-{map_name}-s{seed}-A_{ma.id}-vs-B_{mb.id}-alpha.jsonl"
    tr_b = out_dir / f"pvp-{map_name}-s{seed}-A_{ma.id}-vs-B_{mb.id}-beta.jsonl"
    for p in (tr_a, tr_b):
        if p.exists():
            p.unlink()

    cmd_a, env_a, cwd_a = build_launch_spec(
        ma, agent="alpha", token=tok_a, seconds=seconds,
        trace_path=tr_a, enforce_sandbox=sandbox,
    )
    cmd_b, env_b, cwd_b = build_launch_spec(
        mb, agent="beta", token=tok_b, seconds=seconds,
        trace_path=tr_b, enforce_sandbox=sandbox,
    )

    t0 = time.time()
    pa = subprocess.Popen(cmd_a, cwd=str(cwd_a), env=env_a,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, encoding="utf-8", errors="replace")
    pb = subprocess.Popen(cmd_b, cwd=str(cwd_b), env=env_b,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, encoding="utf-8", errors="replace")

    core_destroyed = False
    try:
        while pa.poll() is None or pb.poll() is None:
            if seconds > 0 and (time.time() - t0 > seconds + 120):
                break
            time.sleep(2.0)
            try:
                sa_now = _side_snapshot("alpha", tok_a)
                sb_now = _side_snapshot("beta", tok_b)
                if not sa_now["core_alive"] or not sb_now["core_alive"]:
                    core_destroyed = True
                    break
            except Exception:
                pass
    finally:
        for proc in (pa, pb):
            if proc.poll() is None:
                proc.terminate()
        for proc in (pa, pb):
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()

    wall = round(time.time() - t0, 1)
    tick1 = _req("/v1/alpha/state", token=tok_a)["data"]["tick"]
    ticks = max(1, tick1 - tick0)

    def _finish_side(agent, tok, cont, items0, tr_path, proc):
        snap = _side_snapshot(agent, tok)
        delta = {i: snap["items"].get(i, 0) - items0.get(i, 0)
                 for i in sorted(set(items0) | set(snap["items"]))}
        prof = trace_profile(tr_path, secs=wall)
        return {
            "agent": agent,
            "contender": cont,
            "core_alive": snap["core_alive"],
            "core_hp": snap["core_hp"],
            "blocks": snap["blocks"],
            "units": snap["units"],
            "combat_units": snap["combat_units"],
            "produced": sum(v for v in delta.values() if v > 0),
            "gross_est": round(snap["drill_ips"] * ticks / 60.0, 1),
            "drill_ips": snap["drill_ips"],
            "cmd_ok": prof["cmd_ok"],
            "cmd_err": prof["cmd_err"],
            "err_rate": prof["err_rate"],
            "rate_limited": prof["rate_limited"],
            "apm": prof["apm"],
            "decide_p50_ms": prof["decide_p50_ms"],
            "decide_p95_ms": prof["decide_p95_ms"],
            "decide_max_ms": prof["decide_max_ms"],
            "forfeit_reason": prof["forfeit_reason"],
            "notes": prof["notes"],
            "picked": prof["picked"],
            "bot_rc": proc.returncode,
            "trace": str(tr_path.relative_to(ROOT)).replace("\\", "/") if tr_path.exists() else "",
        }

    side_a = _finish_side("alpha", tok_a, ma.id, items0_a, tr_a, pa)
    side_b = _finish_side("beta", tok_b, mb.id, items0_b, tr_b, pb)
    rec = {
        "mode": "pvp",
        "map": map_name,
        "seed": seed,
        "secs": wall,
        "ticks": ticks,
        "early_end": core_destroyed,
        "alpha": side_a,
        "beta": side_b,
        # 原版规则：有一方全部核心被击破即为有效胜负局
        "valid": (core_destroyed or not side_a["core_alive"] or not side_b["core_alive"]),
    }
    winner, reason = pvp_match_verdict(rec)
    rec["winner"] = winner
    rec["reason"] = reason
    rec["winner_contender"] = (
        ma.id if winner == "alpha" else (mb.id if winner == "beta" else "draw")
    )
    return rec


def report_pvp(matches: list[dict], contenders: list[str]):
    print("\n== PvP 对局明细 ==")
    print(f"{'种子':>4s} {'Alpha(队1)':14s} {'Beta(队2)':14s} {'胜者':14s} {'判据':14s} "
          f"{'核HP(A/B)':>13s} {'兵(A/B)':>9s} {'建筑(A/B)':>10s} {'毛产(A/B)':>12s}")
    print("-" * 112)
    stats = {c: {"w": 0, "l": 0, "d": 0, "games": 0} for c in contenders}
    for m in matches:
        a, b = m["alpha"], m["beta"]
        ca, cb = a["contender"], b["contender"]
        for c in (ca, cb):
            stats.setdefault(c, {"w": 0, "l": 0, "d": 0, "games": 0})
        winner, reason = m.get("winner"), m.get("reason")
        if not winner:
            winner, reason = pvp_match_verdict(m)
        w_name = ca if winner == "alpha" else (cb if winner == "beta" else "DRAW")
        if m.get("valid", True):
            stats[ca]["games"] += 1
            stats[cb]["games"] += 1
            if winner == "alpha":
                stats[ca]["w"] += 1
                stats[cb]["l"] += 1
            elif winner == "beta":
                stats[cb]["w"] += 1
                stats[ca]["l"] += 1
            else:
                stats[ca]["d"] += 1
                stats[cb]["d"] += 1
        hp_s = f"{a.get('core_hp', 0):.0f}/{b.get('core_hp', 0):.0f}"
        u_s = f"{a.get('combat_units', 0)}/{b.get('combat_units', 0)}"
        blk_s = f"{a.get('blocks', 0)}/{b.get('blocks', 0)}"
        g_s = f"{a.get('gross_est', 0):.0f}/{b.get('gross_est', 0):.0f}"
        mark = "" if m.get("valid", True) else " [作废]"
        print(f"{m['seed']:4d} {ca:14s} {cb:14s} {w_name:14s} {reason:14s} "
              f"{hp_s:>13s} {u_s:>9s} {blk_s:>10s} {g_s:>12s}{mark}")

    elo = compute_elo(matches, list(stats.keys()))
    print("\n== PvP 排行榜（含 AB/BA 换边与 Elo）==")
    print(f"{'策略':14s} {'局数':>4s} {'胜':>4s} {'负':>4s} {'平':>4s} {'胜率':>7s} {'Elo':>7s}")
    print("-" * 52)
    order = sorted(stats.keys(), key=lambda c: (-elo.get(c, 1500.0), -stats[c]["w"], c))
    for c in order:
        st = stats[c]
        wr = (st["w"] + 0.5 * st["d"]) / st["games"] * 100.0 if st["games"] else 0.0
        print(f"{c:14s} {st['games']:4d} {st['w']:4d} {st['l']:4d} {st['d']:4d} "
              f"{wr:6.1f}% {elo.get(c, 1500.0):7.1f}")


# ---------------------------------------------------------------- 报告与计分（TODO A4）

def _gross_of(r: dict) -> float:
    if r.get("gross_est") is not None:
        return float(r["gross_est"])
    return round(float(r.get("drill_ips") or 0.0) * float(r.get("ticks") or 0) / 60.0, 1)


def _efficiency_of(r: dict) -> float:
    """带门槛的效率分：毛产出 <= 0 一律 0（防 §15.3「省到不出货」投机）。"""
    g = _gross_of(r)
    b = max(1, int(r.get("blocks") or 1))
    return round(g / b, 3) if g > 0.0 else 0.0


def pareto_verdict(a: dict, b: dict) -> str:
    """按多目标向量判 `b` 相对 `a` 是否 Pareto 占优。

    向量：(gross_est ↑, produced ↑, -stalled ↑, -cmd_err ↑)
    - `win`          b 在所有维度不差于 a，且至少一维严格更优
    - `loss`         a 在所有维度不差于 b，且至少一维严格更优
    - `tie`          四维完全相等
    - `incomparable` 互有胜负（例如 b 产得更多但堵塞也更多）
    """
    va = (_gross_of(a), int(a.get("produced") or 0),
          -int(a.get("stalled") or 0), -int(a.get("cmd_err") or 0))
    vb = (_gross_of(b), int(b.get("produced") or 0),
          -int(b.get("stalled") or 0), -int(b.get("cmd_err") or 0))
    if va == vb:
        return "tie"
    b_ge_a = all(y >= x for x, y in zip(va, vb))
    a_ge_b = all(x >= y for x, y in zip(va, vb))
    if b_ge_a and any(y > x for x, y in zip(va, vb)):
        return "win"
    if a_ge_b and any(x > y for x, y in zip(va, vb)):
        return "loss"
    return "incomparable"


def metric_verdict(a: dict, b: dict, rank_by: str) -> str:
    if rank_by == "pareto":
        return pareto_verdict(a, b)
    if rank_by == "gross":
        av, bv = _gross_of(a), _gross_of(b)
    elif rank_by == "efficiency":
        av, bv = _efficiency_of(a), _efficiency_of(b)
    else:  # net
        av, bv = int(a.get("produced") or 0), int(b.get("produced") or 0)
    if bv > av:
        return "win"
    if bv < av:
        return "loss"
    return "tie"


def fmt(x, nd=1):
    return "—" if x is None else f"{x:.{nd}f}"


def report(records, seeds, contenders, rank_by="pareto"):
    by = {}
    for r in records:
        by.setdefault((r["contender"], r["seed"]), []).append(r)
    for r in records:
        if not r["valid"]:
            print(f"  ⚠ {r['contender']} seed={r['seed']}：作废 —— {r.get('why_invalid')}")
            if r.get("bot_stderr"):
                print(f"     {r['bot_stderr'].strip().splitlines()[-1]}")

    print("\n== 每局 ==")
    hdr = f"{'策略':12s} {'种子':>4s} {'建筑':>4s} {'净产出':>5s} {'净花费':>5s} " \
          f"{'毛产出':>6s} {'效率':>5s} {'钻速':>5s} {'堵':>2s} {'命令':>6s} {'目标矿':>12s} {'落点':>10s} {'一致':>4s}"
    print(hdr)
    print("-" * 102)
    for cont in contenders:
        for s in seeds:
            got = by.get((cont, s)) or []
            if not got:
                print(f"{cont:12s} {s:4d}   （没跑）")
                continue
            r = got[0]
            picked = r.get("picked") or {}
            same = "—"
            if len(got) > 1:
                keys = {(x["produced"], x["blocks"],
                         json.dumps((x.get("picked") or {}).get("anchor")))
                        for x in got}
                same = "是" if len(keys) == 1 else "否"
            print(f"{cont:12s} {s:4d} {r['blocks']:4d} {r['produced']:5d} "
                  f"{r['spent']:5d} "
                  f"{_gross_of(r):6.1f} "
                  f"{_efficiency_of(r):5.2f} "
                  f"{r['drill_ips']:5.2f} "
                  f"{int(r.get('stalled') or 0):2d} "
                  f"{r['cmd_ok']}/{r['cmd_err']:<4} "
                  f"{str(picked.get('ore') or '-')[:12]:>12s} "
                  f"{str(tuple(picked.get('anchor')) if picked.get('anchor') else '-'):>10s} "
                  f"{same:>4s}")
            if len(got) > 1 and same == "否":
                for x in got:
                    print(f"{'':12s} {'':4s} 重复局差异：产出={x['produced']} "
                          f"建筑={x['blocks']} 落点={(x.get('picked') or {}).get('anchor')}")

    print("\n== 汇总（只算有效局）==")
    agg = {}
    for cont in contenders:
        rs = [x for x in records if x["contender"] == cont and x["valid"]]
        if not rs:
            continue
        prod = [x["produced"] for x in rs]
        gross = [_gross_of(x) for x in rs]
        eff = [_efficiency_of(x) for x in rs]
        blk = [x["blocks"] for x in rs]
        st = [int(x.get("stalled") or 0) for x in rs]
        agg[cont] = {
            "n": len(rs),
            "gross_mean": statistics.mean(gross),
            "gross_sd": statistics.pstdev(gross) if len(gross) > 1 else 0.0,
            "produced_mean": statistics.mean(prod),
            "produced_sd": statistics.pstdev(prod) if len(prod) > 1 else 0.0,
            "eff_mean": statistics.mean(eff),
            "blocks_mean": statistics.mean(blk),
            "blocks_sd": statistics.pstdev(blk) if len(blk) > 1 else 0.0,
            "stalled_mean": statistics.mean(st),
        }
        a = agg[cont]
        print(f"{cont:12s} n={a['n']}  毛产出 {a['gross_mean']:5.1f}±{a['gross_sd']:4.1f}"
              f"  净产出 {a['produced_mean']:5.1f}±{a['produced_sd']:4.1f}"
              f"  效率 {a['eff_mean']:5.2f}"
              f"  建筑 {a['blocks_mean']:4.1f}  堵塞 {a['stalled_mean']:.1f}")

    if len(contenders) >= 2:
        base = contenders[0]
        print(f"\n== 成对比较（基准 = {base}，逐种子 · 口径 = {rank_by}）==")
        for other in contenders[1:]:
            rows = []
            for s in seeds:
                a = by.get((base, s)) or []
                b = by.get((other, s)) or []
                if not a or not b or not a[0]["valid"] or not b[0]["valid"]:
                    continue
                rows.append((s, a[0], b[0]))
            if not rows:
                print(f"{base} vs {other}: 没有可配对的种子")
                continue
            print(f"\n{base} vs {other}")
            print(f"  {'种子':>4s} {'基准毛':>7s} {'新毛':>7s} {'毛差':>7s} {'净差':>6s} {'堵塞':>5s} {'Pareto':>12s} {'判定':>10s}")
            cnt = {"win": 0, "loss": 0, "tie": 0, "incomparable": 0}
            for s, ar, br in rows:
                ag, bg = _gross_of(ar), _gross_of(br)
                dg = bg - ag
                dn = int(br["produced"]) - int(ar["produced"])
                pv = pareto_verdict(ar, br)
                mv = metric_verdict(ar, br, rank_by)
                cnt[mv] = cnt.get(mv, 0) + 1
                st_s = f"{int(ar.get('stalled') or 0)}->{int(br.get('stalled') or 0)}"
                print(f"  {s:4d} {ag:7.1f} {bg:7.1f} {dg:+7.1f} {dn:+6d} {st_s:>5s} {pv:>12s} {mv:>10s}")
            inc = f" / 不可比 {cnt['incomparable']}" if cnt["incomparable"] else ""
            print(f"  胜负平（{rank_by}）：{other} 赢 {cnt['win']} / 输 {cnt['loss']} / 平 {cnt['tie']}{inc}")
            print("  ⚠ 样本量小的时候别下结论：同一个图集上赢 3 局，"
                  "换成另一批种子可能就翻过来。")

        # 多策略两两胜负矩阵（league 视图）
        if len(contenders) >= 3:
            print(f"\n== League 两两矩阵（行 vs 列：赢-输-平[-不可比]，口径 = {rank_by}）==")
            print(f"{'':12s} " + " ".join(f"{c:>12s}" for c in contenders))
            for c1 in contenders:
                cells = []
                for c2 in contenders:
                    if c1 == c2:
                        cells.append(f"{'—':>12s}")
                        continue
                    w = l = t = inc = 0
                    for s in seeds:
                        a = by.get((c2, s)) or []
                        b = by.get((c1, s)) or []
                        if not a or not b or not a[0]["valid"] or not b[0]["valid"]:
                            continue
                        v = metric_verdict(a[0], b[0], rank_by)
                        if v == "win":
                            w += 1
                        elif v == "loss":
                            l += 1
                        elif v == "tie":
                            t += 1
                        else:
                            inc += 1
                    cell = f"{w}-{l}-{t}" + (f"-{inc}" if inc else "")
                    cells.append(f"{cell:>12s}")
                print(f"{c1:12s} " + " ".join(cells))


def parse_seeds(spec: str):
    out = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return sorted(dict.fromkeys(out))


def main() -> int:
    ap = argparse.ArgumentParser(description="成对评估：同种子单方对比 或 双 AI 真 PvP 对抗")
    ap.add_argument("--mode", default="solo", choices=("solo", "pvp"),
                    help="solo = 单方同种子经济对比；pvp = alpha vs beta 同局真对抗（自动 AB/BA 换边）")
    ap.add_argument("--no-swap", action="store_true",
                    help="PvP 模式下跳过 BA 换边局（默认开启换边去偏）")
    ap.add_argument("--seeds", default="1,2,3", help="如 1,2,3 或 1-5")
    ap.add_argument("--contenders", default="miner",
                    help="策略模块名，逗号分隔（`bots/strategy/<名字>.py`）；"
                         "`null` 表示只决策不发命令")
    ap.add_argument("--map", default="veins")
    ap.add_argument("--seconds", type=float, default=None,
                    help="对局时长上限（秒）；PvP 模式默认 0（无时间上限，击破全部敌方核心才胜），solo 模式默认 75")
    ap.add_argument("--repeat", type=int, default=1,
                    help="每个(策略,种子)重复几次；>1 用来验证可复现性")
    ap.add_argument("--rank-by", default="pareto",
                    choices=("pareto", "gross", "efficiency", "net"),
                    help="solo 模式胜负判定口径（默认 pareto：毛产出/净产出/堵塞/命令错四维占优）")
    ap.add_argument("--sandbox", action="store_true",
                    help="启用策略 AST 静态沙箱与环境变量隔离（正式赛默认开启）")
    ap.add_argument("--out", default="_work/eval")
    ap.add_argument("--report-only", default=None, metavar="RECORDS",
                    help="不跑游戏，只把已有的 records.json 重新出报告"
                         "（自动识别 solo 或 pvp 记录）")
    args = ap.parse_args()

    if args.report_only:
        rp = Path(args.report_only)
        if not rp.is_absolute():
            rp = ROOT / rp
        if not rp.exists():
            print(f"找不到 {rp}")
            return 1
        records = json.loads(rp.read_text(encoding="utf-8"))
        if records and (records[0].get("mode") == "pvp" or "alpha" in records[0]):
            conts = list(dict.fromkeys(
                c for r in records for c in (r["alpha"]["contender"], r["beta"]["contender"])
            ))
            print(f"（PvP 报告：{len(records)} 局，来自 {rp}）")
            report_pvp(records, conts)
            return 0
        seeds = sorted({r["seed"] for r in records})
        contenders = list(dict.fromkeys(r["contender"] for r in records))
        print(f"（只出报告：{len(records)} 局，来自 {rp}）")
        report(records, seeds, contenders, rank_by=args.rank_by)
        return 0

    seeds = parse_seeds(args.seeds)
    contenders = [c.strip() for c in args.contenders.split(",") if c.strip()]
    out_dir = (ROOT / args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    _req("/ping")                       # 先确认服务器在跑
    records = []

    if args.mode == "pvp":
        pvp_secs = 0.0 if args.seconds is None else float(args.seconds)
        if len(contenders) < 2:
            print("PvP 模式至少需要 2 个策略（例如 --contenders defense_turret,pvp_rush）")
            return 2
        pairs = []
        for i in range(len(contenders)):
            for j in range(i + 1, len(contenders)):
                c1, c2 = contenders[i], contenders[j]
                for s in seeds:
                    for _ in range(args.repeat):
                        pairs.append((c1, c2, s))
                        if not args.no_swap:
                            pairs.append((c2, c1, s))
        lim_s = "无时间上限（击破全部核心）" if pvp_secs <= 0 else f"上限 {pvp_secs:g}s"
        print(f"PvP 共 {len(pairs)} 局：{len(contenders)} 策略循环赛 × {len(seeds)} 种子"
              f"（{'含' if not args.no_swap else '不含'}AB/BA换边），{lim_s}，图 {args.map}")
        for idx, (ca, cb, seed) in enumerate(pairs, 1):
            t0 = time.time()
            try:
                r = one_pvp_run(args.map, seed, ca, cb, pvp_secs, out_dir, sandbox=args.sandbox)
            except Exception as e:
                print(f"[{idx}/{len(pairs)}] {ca} vs {cb} seed={seed} 失败: {e}")
                continue
            records.append(r)
            print(f"[{idx}/{len(pairs)}] s{seed} {ca}(A) vs {cb}(B) → {r['winner_contender']} "
                  f"({r['reason']}, {time.time() - t0:.0f}s)")
        (out_dir / "pvp-records.json").write_text(
            json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")
        report_pvp(records, contenders)
        print(f"\n原始记录 → {out_dir / 'pvp-records.json'}")
        bad = [r for r in records if not r["valid"]]
        return 1 if bad else 0

    solo_secs = 75.0 if args.seconds is None else float(args.seconds)
    plan = [(c, s) for c in contenders for s in seeds for _ in range(args.repeat)]
    print(f"共 {len(plan)} 局：{len(contenders)} 策略 × {len(seeds)} 种子"
          f" × {args.repeat} 次，每局 {solo_secs:g}s，图 {args.map}")
    for i, (cont, seed) in enumerate(plan, 1):
        t0 = time.time()
        try:
            r = one_run(args.map, seed, cont, solo_secs, out_dir)
        except Exception as e:
            print(f"[{i}/{len(plan)}] {cont} seed={seed} 失败: {e}")
            continue
        records.append(r)
        print(f"[{i}/{len(plan)}] {cont} seed={seed}: 产出={r['produced']} "
              f"建筑={r['blocks']} 落点={(r.get('picked') or {}).get('anchor')} "
              f"({time.time() - t0:.0f}s)")

    (out_dir / "records.json").write_text(
        json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")
    report(records, seeds, contenders, rank_by=args.rank_by)
    print(f"\n原始记录 → {out_dir / 'records.json'}")
    bad = [r for r in records if not r["valid"]]
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
