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


def agent_token() -> str:
    return _req(f"/v1/bridge/{AGENT}")["data"]["token"]


def core_of(token):
    """(核心库存, 核心 id, 全部己方建筑)。没有核心时前两项为 None。"""
    bd = _req(f"/v1/{AGENT}/buildings?view=own", token=token)["data"]["buildings"]
    cores = [b for b in bd if str(b.get("block", "")).startswith("core")]
    if not cores:
        return None, None, bd
    return dict(cores[0].get("items") or {}), cores[0].get("id"), bd


def stable_core(token, gap=0.8, timeout=60):
    """等到核心库存**连续两次读数一致**再当开局。

    不能只看「核心 id 变了」：换图后地图自带的核心会先出现一瞬（官方 PvP 图
    自带每种资源 2000），随后才被本模组放下的核心替换 —— 两个核心 id 都跟
    上一局不同，id 判据会提前放行，抓到的是 2000 系列，`delta` 变成 −2000。
    """
    t0 = time.time()
    prev = None
    while time.time() - t0 < timeout:
        items, cid, bd = core_of(token)
        if items is not None:
            key = (cid, tuple(sorted(items.items())))
            if prev == key:
                return items, cid, bd
            prev = key
        time.sleep(gap)
    raise RuntimeError("核心库存一直不稳定")


def counts(bd):
    out = {}
    for b in bd:
        k = b.get("block")
        out[k] = out.get(k, 0) + 1
    return out


def trace_stats(path: Path):
    """(ack 成功数, ack 失败数, 末尾 note, 最后选中的目标)。"""
    ok = err = 0
    notes = []
    picked = None
    if not path.exists():
        return 0, 0, notes, picked
    with path.open(encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            a = ev.get("ack")
            if isinstance(a, dict):
                if a.get("ok"):
                    ok += 1
                else:
                    err += 1
            if ev.get("note"):
                notes.append(ev["note"])
            mem = ev.get("mem")
            if isinstance(mem, dict) and mem.get("picked"):
                picked = mem["picked"]
    return ok, err, notes[-3:], picked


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


# ---------------------------------------------------------------- 报告

def fmt(x, nd=1):
    return "—" if x is None else f"{x:.{nd}f}"


def report(records, seeds, contenders):
    by = {}
    for r in records:
        by.setdefault((r["contender"], r["seed"]), []).append(r)
    for r in records:
        if not r["valid"]:
            print(f"  ⚠ {r['contender']} seed={r['seed']}：作废 —— {r.get('why_invalid')}")
            if r.get("bot_stderr"):
                print(f"     {r['bot_stderr'].strip().splitlines()[-1]}")

    print("\n== 每局 ==")
    hdr = f"{'策略':10s} {'种子':>4s} {'建筑':>4s} {'净产出':>5s} {'净花费':>5s} " \
          f"{'毛产出':>6s} {'钻速':>5s} {'命令':>6s} {'目标矿':>8s} {'落点':>10s} {'一致':>4s}"
    print(hdr)
    print("-" * 88)
    for cont in contenders:
        for s in seeds:
            got = by.get((cont, s)) or []
            if not got:
                print(f"{cont:10s} {s:4d}   （没跑）")
                continue
            r = got[0]
            picked = r.get("picked") or {}
            same = "—"
            if len(got) > 1:
                keys = {(x["produced"], x["blocks"],
                         json.dumps((x.get("picked") or {}).get("anchor")))
                        for x in got}
                same = "是" if len(keys) == 1 else "否"
            print(f"{cont:10s} {s:4d} {r['blocks']:4d} {r['produced']:5d} "
                  f"{r['spent']:5d} "
                  f"{r.get('gross_est', (r['drill_ips'] * r['ticks'] / 60.0)):6.1f} "
                  f"{r['drill_ips']:5.2f} "
                  f"{r['cmd_ok']}/{r['cmd_err']:<4} "
                  f"{str(picked.get('ore') or '-'):>8s} "
                  f"{str(tuple(picked.get('anchor')) if picked.get('anchor') else '-'):>10s} "
                  f"{same:>4s}")
            if len(got) > 1 and same == "否":
                for x in got:
                    print(f"{'':10s} {'':4s} 重复局差异：产出={x['produced']} "
                          f"建筑={x['blocks']} 落点={(x.get('picked') or {}).get('anchor')}")

    print("\n== 汇总（只算有效局）==")
    agg = {}
    for cont in contenders:
        rs = [x for x in records if x["contender"] == cont and x["valid"]]
        if not rs:
            continue
        prod = [x["produced"] for x in rs]
        blk = [x["blocks"] for x in rs]
        agg[cont] = {
            "n": len(rs),
            "produced_mean": statistics.mean(prod),
            "produced_sd": statistics.pstdev(prod) if len(prod) > 1 else 0.0,
            "blocks_mean": statistics.mean(blk),
            "blocks_sd": statistics.pstdev(blk) if len(blk) > 1 else 0.0,
        }
        a = agg[cont]
        print(f"{cont:10s} n={a['n']}  产出 {a['produced_mean']:.1f}±{a['produced_sd']:.1f}"
              f"  建筑 {a['blocks_mean']:.1f}±{a['blocks_sd']:.1f}")

    if len(contenders) >= 2:
        base = contenders[0]
        print(f"\n== 成对比较（基准 = {base}，逐种子）==")
        for other in contenders[1:]:
            rows = []
            for s in seeds:
                a = by.get((base, s)) or []
                b = by.get((other, s)) or []
                if not a or not b or not a[0]["valid"] or not b[0]["valid"]:
                    continue
                rows.append((s, a[0]["produced"], b[0]["produced"]))
            if not rows:
                print(f"{base} vs {other}: 没有可配对的种子")
                continue
            print(f"\n{base} vs {other}")
            print(f"  {'种子':>4s} {base:>8s} {other:>8s} {'差':>6s}")
            w = l = t = 0
            for s, av, bv in rows:
                d = bv - av
                if d > 0:
                    w += 1
                elif d < 0:
                    l += 1
                else:
                    t += 1
                print(f"  {s:4d} {av:8d} {bv:8d} {d:+6d}")
            print(f"  胜负平（按产出）：{other} 赢 {w} / 输 {l} / 平 {t}")
            print("  ⚠ 样本量小的时候别下结论：同一个图集上赢 3 局，"
                  "换成另一批种子可能就翻过来。")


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
    ap = argparse.ArgumentParser(description="成对评估：同种子跑多策略")
    ap.add_argument("--seeds", default="1,2,3", help="如 1,2,3 或 1-5")
    ap.add_argument("--contenders", default="miner",
                    help="策略模块名，逗号分隔（`bots/strategy/<名字>.py`）；"
                         "`null` 表示只决策不发命令")
    ap.add_argument("--map", default="veins")
    ap.add_argument("--seconds", type=float, default=75.0)
    ap.add_argument("--repeat", type=int, default=1,
                    help="每个(策略,种子)重复几次；>1 用来验证可复现性")
    ap.add_argument("--out", default="_work/eval")
    ap.add_argument("--report-only", default=None, metavar="RECORDS",
                    help="不跑游戏，只把已有的 records.json 重新出报告"
                         "（改了报告格式、或想换基准策略再看一遍时用）")
    args = ap.parse_args()

    if args.report_only:
        rp = ROOT / args.report_only
        if not rp.exists():
            print(f"找不到 {rp}")
            return 1
        records = json.loads(rp.read_text(encoding="utf-8"))
        seeds = sorted({r["seed"] for r in records})
        contenders = list(dict.fromkeys(r["contender"] for r in records))
        print(f"（只出报告：{len(records)} 局，来自 {rp}）")
        report(records, seeds, contenders)
        return 0

    seeds = parse_seeds(args.seeds)
    contenders = [c.strip() for c in args.contenders.split(",") if c.strip()]
    out_dir = (ROOT / args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    _req("/ping")                       # 先确认服务器在跑
    records = []
    plan = [(c, s) for c in contenders for s in seeds for _ in range(args.repeat)]
    print(f"共 {len(plan)} 局：{len(contenders)} 策略 × {len(seeds)} 种子"
          f" × {args.repeat} 次，每局 {args.seconds:g}s，图 {args.map}")
    for i, (cont, seed) in enumerate(plan, 1):
        t0 = time.time()
        try:
            r = one_run(args.map, seed, cont, args.seconds, out_dir)
        except Exception as e:
            print(f"[{i}/{len(plan)}] {cont} seed={seed} 失败: {e}")
            continue
        records.append(r)
        print(f"[{i}/{len(plan)}] {cont} seed={seed}: 产出={r['produced']} "
              f"建筑={r['blocks']} 落点={(r.get('picked') or {}).get('anchor')} "
              f"({time.time() - t0:.0f}s)")

    (out_dir / "records.json").write_text(
        json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")
    report(records, seeds, contenders)
    print(f"\n原始记录 → {out_dir / 'records.json'}")
    bad = [r for r in records if not r["valid"]]
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
