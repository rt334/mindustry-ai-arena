#!/usr/bin/env python3
"""AI 竞技场官方循环赛调度器与天梯账本生成器。

从 `bots/contenders/*.json` 加载参赛 AI 清单，按 `arena-maps.json` 的图池与种子
自动排赛（支持 AB/BA 换边去偏、AST 沙箱校验、单局账本持久化），并汇总输出
`_work/arena/leaderboard.json` 供 Web 竞技大厅直接消费。

用法：
    # 实机循环赛（需先启动服务器）
    python drive/arena-league.py --season S1 --maps veins,glacier --seeds 1-3 --seconds 180

    # 离线确定性演练（验证全部清单、沙箱审计、判负规则、Elo 与账本落盘，无需 JVM）
    python drive/arena-league.py --dry-simulate --season S1-sim --out _work/arena
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bots.manifest import (  # noqa: E402
    ContenderManifest,
    discover_manifests,
    resolve_contender,
    validate_manifest,
)

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _load_eval_module():
    spec = importlib.util.spec_from_file_location("arena_eval_mod", ROOT / "drive" / "arena-eval.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def load_map_pool(path: Path = ROOT / "arena-maps.json") -> list[dict]:
    if not path.exists():
        return [{"id": "veins", "name": "Veins", "recommendedSeconds": 180, "defaultSeeds": [1, 2, 3]}]
    return json.loads(path.read_text(encoding="utf-8-sig")).get("maps") or []


def build_leaderboard(
    season_id: str,
    contenders: dict[str, ContenderManifest],
    matches: list[dict],
    map_pool: list[dict],
    source: str = "live",
) -> dict:
    """将对局账本列表聚合为标准化天梯 JSON（含 Elo、胜率、APM、错误率、P95、H2H 矩阵）。"""
    ev = _load_eval_module()
    ids = list(contenders.keys())
    for m in matches:
        for side in ("alpha", "beta"):
            cid = m[side]["contender"]
            if cid not in ids:
                ids.append(cid)

    elo = ev.compute_elo(matches, ids)

    stats: dict[str, dict] = {}
    for cid in ids:
        m_info = contenders.get(cid)
        stats[cid] = {
            "id": cid,
            "name": m_info.name if m_info else cid,
            "author": m_info.author if m_info else "unknown",
            "kind": m_info.kind if m_info else "strategy",
            "model": m_info.model if m_info else "rule-based",
            "description": m_info.description if m_info else "",
            "tags": list(m_info.tags) if m_info else [],
            "games": 0,
            "wins": 0,
            "losses": 0,
            "draws": 0,
            "winRate": 0.0,
            "elo": round(float(elo.get(cid, 1500.0)), 1),
            "avgApm": 0.0,
            "avgErrRate": 0.0,
            "avgRateLimited": 0.0,
            "avgDecideP95Ms": 0.0,
            "avgBlocks": 0.0,
            "avgCombatUnits": 0.0,
            "forfeits": 0,
            "_apms": [],
            "_errs": [],
            "_rls": [],
            "_p95s": [],
            "_blks": [],
            "_units": [],
        }

    h2h: dict[str, dict[str, dict[str, int]]] = {
        a: {b: {"w": 0, "l": 0, "d": 0} for b in ids if b != a}
        for a in ids
    }

    for m in matches:
        if not m.get("valid", True):
            continue
        a, b = m["alpha"], m["beta"]
        ca, cb = a["contender"], b["contender"]
        winner = m.get("winner") or ev.pvp_match_verdict(m)[0]
        reason = m.get("reason") or ""

        for side_key, cid, sdata in (("alpha", ca, a), ("beta", cb, b)):
            st = stats[cid]
            st["games"] += 1
            st["_apms"].append(float(sdata.get("apm") or 0.0))
            st["_errs"].append(float(sdata.get("err_rate") or 0.0))
            st["_rls"].append(float(sdata.get("rate_limited") or 0.0))
            st["_p95s"].append(float(sdata.get("decide_p95_ms") or 0.0))
            st["_blks"].append(float(sdata.get("blocks") or 0.0))
            st["_units"].append(float(sdata.get("combat_units") or 0.0))
            if (winner != side_key and winner != "draw" and reason.startswith("forfeit")):
                st["forfeits"] += 1

        if winner == "alpha":
            stats[ca]["wins"] += 1
            stats[cb]["losses"] += 1
            if cb in h2h[ca]:
                h2h[ca][cb]["w"] += 1
            if ca in h2h[cb]:
                h2h[cb][ca]["l"] += 1
        elif winner == "beta":
            stats[cb]["wins"] += 1
            stats[ca]["losses"] += 1
            if ca in h2h[cb]:
                h2h[cb][ca]["w"] += 1
            if cb in h2h[ca]:
                h2h[ca][cb]["l"] += 1
        else:
            stats[ca]["draws"] += 1
            stats[cb]["draws"] += 1
            if cb in h2h[ca]:
                h2h[ca][cb]["d"] += 1
            if ca in h2h[cb]:
                h2h[cb][ca]["d"] += 1

    def _mean(xs: list[float], nd: int = 1) -> float:
        return round(sum(xs) / len(xs), nd) if xs else 0.0

    standings = []
    for cid, st in stats.items():
        g = st["games"]
        st["winRate"] = round(((st["wins"] + 0.5 * st["draws"]) / g * 100.0) if g else 0.0, 1)
        st["avgApm"] = _mean(st.pop("_apms"), 1)
        st["avgErrRate"] = _mean(st.pop("_errs"), 2)
        st["avgRateLimited"] = _mean(st.pop("_rls"), 1)
        st["avgDecideP95Ms"] = _mean(st.pop("_p95s"), 1)
        st["avgBlocks"] = _mean(st.pop("_blks"), 1)
        st["avgCombatUnits"] = _mean(st.pop("_units"), 1)
        standings.append(st)

    standings.sort(key=lambda r: (-r["elo"], -r["wins"], r["id"]))
    for rank, row in enumerate(standings, 1):
        row["rank"] = rank

    return {
        "schemaVersion": 1,
        "season": season_id,
        "source": source,
        "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "totalMatches": len(matches),
        "validMatches": sum(1 for m in matches if m.get("valid", True)),
        "contenderCount": len(standings),
        "standings": standings,
        "h2h": h2h,
        "maps": map_pool,
        "matches": matches,
    }


def _simulate_match(match_id: str, map_id: str, seed: int, ca: str, cb: str, seconds: float) -> dict:
    """确定性离线对局模拟：用于验证联赛排赛、裁决、Elo 与账本流水线（不替代实机对抗）。"""
    ev = _load_eval_module()
    strength = {
        "pvp_rush": (88, 12, 18, 42.0, 1.4, 24.0),
        "defense_turret": (84, 7, 26, 36.0, 0.9, 19.5),
        "silicon_line": (76, 3, 29, 31.0, 1.8, 22.0),
        "miner_multi": (70, 1, 24, 26.0, 1.1, 14.5),
        "miner": (62, 0, 16, 19.0, 0.8, 11.2),
    }

    def _roll(tag: str) -> float:
        h = hashlib.sha256(f"{map_id}:{seed}:{ca}:{cb}:{tag}".encode("utf-8")).digest()
        return int.from_bytes(h[:4], "big") / float(2**32)

    def _build_side(agent: str, cid: str, opp: str) -> dict:
        base, units, blocks, apm, err_r, p95 = strength.get(cid, (65, 2, 15, 25.0, 1.5, 18.0))
        r = _roll(agent)
        # 战术克制微调：defense_turret 对 pvp_rush 有轻微防守优势，pvp_rush 克制纯经济
        bonus = 0.0
        if cid == "defense_turret" and opp == "pvp_rush":
            bonus += 6.0
        elif cid == "pvp_rush" and opp in ("miner", "miner_multi", "silicon_line"):
            bonus += 10.0
        elif cid == "silicon_line" and opp in ("miner", "miner_multi"):
            bonus += 6.0
        score = base + bonus + (r - 0.5) * 18.0
        u_cnt = max(0, int(round(units * (0.7 + r * 0.6))))
        b_cnt = max(4, int(round(blocks * (0.8 + r * 0.4))))
        gross = round(140.0 + b_cnt * 7.5 + r * 60.0, 1)
        cmd_ok = max(12, int(round(apm * (seconds / 60.0))))
        cmd_err = max(0, int(round(cmd_ok * err_r / 100.0)))
        return {
            "agent": agent,
            "contender": cid,
            "core_alive": True,
            "core_hp": round(max(120.0, min(1100.0, 520.0 + (score - 60.0) * 14.0)), 1),
            "blocks": b_cnt,
            "units": u_cnt + 1,
            "combat_units": u_cnt,
            "produced": int(round(gross * 0.62)),
            "gross_est": gross,
            "drill_ips": round(gross / max(1.0, seconds), 2),
            "cmd_ok": cmd_ok,
            "cmd_err": cmd_err,
            "err_rate": round(cmd_err / max(1, cmd_ok + cmd_err) * 100.0, 2),
            "rate_limited": 1 if apm > 38 and r > 0.7 else 0,
            "apm": round(apm * (0.9 + r * 0.2), 1),
            "decide_p50_ms": round(p95 * 0.45, 1),
            "decide_p95_ms": round(p95 * (0.85 + r * 0.3), 1),
            "decide_max_ms": round(p95 * 1.45, 1),
            "forfeit_reason": "",
            "bot_rc": 0,
            "notes": [f"sim:{cid}"],
            "_score": score,
        }

    sa = _build_side("alpha", ca, cb)
    sb = _build_side("beta", cb, ca)
    diff = sa.pop("_score") - sb.pop("_score")
    sim_secs = max(90.0, float(seconds or 180.0))
    if diff > 1.0:
        sb["core_alive"] = False
        sb["core_hp"] = 0.0
    elif diff < -1.0:
        sa["core_alive"] = False
        sa["core_hp"] = 0.0
    else:
        sa["core_alive"] = False
        sa["core_hp"] = 0.0
        sb["core_alive"] = False
        sb["core_hp"] = 0.0

    rec = {
        "matchId": match_id,
        "playedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mode": "pvp",
        "simulated": True,
        "map": map_id,
        "seed": seed,
        "secs": round(sim_secs * (0.65 + 0.35 * _roll("dur")), 1),
        "ticks": int(sim_secs * 60 * (0.65 + 0.35 * _roll("dur"))),
        "early_end": True,
        "alpha": sa,
        "beta": sb,
        "valid": True,
        "recording": "samples/demo-match.jsonl",
        "trace": "samples/demo-trace.jsonl",
    }
    winner, reason = ev.pvp_match_verdict(rec)
    rec["winner"] = winner
    rec["reason"] = reason
    rec["winner_contender"] = ca if winner == "alpha" else (cb if winner == "beta" else "draw")
    return rec


def main() -> int:
    ap = argparse.ArgumentParser(description="AI 竞技场循环赛调度与天梯账本生成")
    ap.add_argument("--season", default="S1", help="赛季编号")
    ap.add_argument("--contenders", default="", help="参赛选手 id（逗号分隔；空则加载 bots/contenders/*.json 全部）")
    ap.add_argument("--maps", default="veins", help="图池 id（逗号分隔）")
    ap.add_argument("--seeds", default="1-2", help="种子列表，如 1,2,3 或 1-3")
    ap.add_argument("--seconds", type=float, default=0.0, help="对局时长上限（0 = 原版无时间上限，直到击破全部敌方核心）")
    ap.add_argument("--no-swap", action="store_true", help="关闭 AB/BA 换边")
    ap.add_argument("--no-sandbox", action="store_true", help="禁用 Python 策略 AST 沙箱检查（不推荐）")
    ap.add_argument("--dry-simulate", action="store_true", help="离线演练模式（无需启动服务器，校验全流程与账本生成）")
    ap.add_argument("--out", default="_work/arena", help="账本与 leaderboard.json 输出目录")
    args = ap.parse_args()

    ev = _load_eval_module()
    if args.contenders.strip():
        chosen = {}
        for cid in [x.strip() for x in args.contenders.split(",") if x.strip()]:
            m = resolve_contender(cid)
            chosen[m.id] = m
    else:
        chosen = discover_manifests()

    if len(chosen) < 2:
        print("至少需要 2 名参赛选手（检查 bots/contenders/*.json）")
        return 2

    enforce_sandbox = not args.no_sandbox
    if enforce_sandbox:
        for cid, m in chosen.items():
            errs = validate_manifest(m)
            if errs:
                print(f"[沙箱拒绝] 选手 {cid}: {'; '.join(errs)}")
                return 2

    seeds = ev.parse_seeds(args.seeds)
    maps = [m.strip() for m in args.maps.split(",") if m.strip()]
    out_dir = ROOT / args.out
    matches_dir = out_dir / "matches"
    matches_dir.mkdir(parents=True, exist_ok=True)

    cids = list(chosen.keys())
    schedule = []
    for map_id in maps:
        for seed in seeds:
            for i in range(len(cids)):
                for j in range(i + 1, len(cids)):
                    schedule.append((map_id, seed, cids[i], cids[j]))
                    if not args.no_swap:
                        schedule.append((map_id, seed, cids[j], cids[i]))

    if not args.dry_simulate:
        ev._req("/ping")

    print(f"赛季 {args.season}：共 {len(cids)} 选手 × {len(maps)} 图 × {len(seeds)} 种子 = {len(schedule)} 局"
          + (" [离线演练]" if args.dry_simulate else " [实机对抗]"))

    records: list[dict] = []
    for idx, (map_id, seed, ca, cb) in enumerate(schedule, 1):
        match_id = f"{args.season}-{idx:03d}-{map_id}-s{seed}-{ca}-vs-{cb}"
        t0 = time.time()
        if args.dry_simulate:
            rec = _simulate_match(match_id, map_id, seed, ca, cb, args.seconds)
        else:
            rec = ev.one_pvp_run(map_id, seed, ca, cb, args.seconds, matches_dir, sandbox=enforce_sandbox)
            rec["matchId"] = match_id
            rec["playedAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        records.append(rec)
        (matches_dir / f"{match_id}.json").write_text(
            json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"  [{idx}/{len(schedule)}] {map_id}#s{seed} {ca}(A) vs {cb}(B) → "
              f"{rec['winner_contender']} ({rec['reason']}, {time.time() - t0:.1f}s)")

    board = build_leaderboard(
        season_id=args.season,
        contenders=chosen,
        matches=records,
        map_pool=load_map_pool(),
        source="simulated" if args.dry_simulate else "live",
    )
    lb_path = out_dir / "leaderboard.json"
    lb_path.write_text(json.dumps(board, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n== 赛季 {args.season} 天梯榜 ==")
    print(f"{'名次':>4s} {'选手':16s} {'胜-负-平':>9s} {'胜率':>7s} {'Elo':>7s} {'APM':>6s} {'错误率':>7s} {'P95ms':>7s}")
    print("-" * 70)
    for row in board["standings"]:
        wld = f"{row['wins']}-{row['losses']}-{row['draws']}"
        print(f"{row['rank']:4d} {row['id']:16s} {wld:>9s} {row['winRate']:6.1f}% "
              f"{row['elo']:7.1f} {row['avgApm']:6.1f} {row['avgErrRate']:6.2f}% {row['avgDecideP95Ms']:6.1f}")
    print(f"\n天梯账本已写入：{lb_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
