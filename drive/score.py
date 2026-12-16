#!/usr/bin/env python3
"""打分制：算「效率分」，裁判视角、与任务书用同一个公式。

## 分数是什么

    效率分 = 目标物品的核心净产率(/s) ÷ 该队已建方块数

**为什么是这个比值**：两次实测给出了它的判别力 ——
人类那份「8 台冶炼厂共享一条分配列」大约一百个方块做到 `+5.02/s`；
而 AI 那次用 **432** 个方块（365 条带子服务 3 台炉子）做到 `+3.11/s`。
单纯比产率时两者是 5.02 : 3.11（差 1.6 倍），
换成效率后是 ~0.05 : 0.007（差 7 倍）—— **堆量在分母上被直接惩罚**。

这正是「加成本项」的落地：不动能力定义、不动对等约束，
只把目标从单一标量改成带成本的比值。

## 它为什么不算越界（DESIGN §7.9）

产率和方块数**参赛方自己就能拿到**（`/rates` 的 `core.<item>.perSecond`、
`/buildings` 的条数），真人玩家也能数物品、数建筑。
这个脚本只是**替裁判算同一个除法** —— 它不给任何「该怎么建」的建议。
所以它属于「报状态」，不属于「报结论」。

## 用法

    python drive/score.py --agent beta              算一次
    python drive/score.py --all                     两个队都算（需要 admin）
    python drive/score.py --agent beta --watch 30   每 30 秒算一次，直到 Ctrl+C
    python drive/score.py --agent beta --window 30  /rates 的回看窗口（默认 30 秒）

退出码：0 正常 / 2 环境问题（服务器没起、拿不到 token）。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent.parent
ADMIN_FILE = ROOT / "server-run" / "admin-token.txt"
CONFIG = ROOT / "server-run" / "config" / "ai-arena.json"

TARGET_ITEM = "silicon"          # 这一局的目标物品
TARGET_RATE = 5.0                # 瞬时口径门槛：净产率必须 ≥ 这个值，否则效率分记 0
TARGET_CUMULATIVE = 600          # 累计口径门槛（C2 / §15.5#2）：全期累计产出必须 ≥ 这个值
TEAM_NAME = {"1": "alpha", "2": "beta", "100": "sharded", "101": "crux"}


def compute_score(metric: float, blocks: int, held_sum: float, threshold: float) -> dict:
    """§15.5 三段公式（纯函数，便于离线测试）：
    1. 门槛与排名分开：未过 `threshold` 时效率分记 0（防「省到不出货」投机）。
    2. 效率分 = metric / blocks。
    3. 警报罚分 = Σ heldSeconds / 60，无论是否达标一律照扣（可扣成负分）。
    """
    eff = (metric / blocks) if (isinstance(metric, (int, float)) and blocks > 0) else 0.0
    meets = isinstance(metric, (int, float)) and metric >= threshold
    penalty = held_sum / 60.0
    score = (eff * 100.0 if meets else 0.0) - penalty
    return {"efficiency": eff, "meets": meets, "penalty": penalty, "score": score}


def get(base: str, agent: str, token: str, action: str, params: str = "", timeout=10.0):
    url = f"{base}/v1/{agent}/{action}" + (f"?{params}" if params else "")
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8"))
        except Exception:
            return {"ok": False, "code": e.code}
    except Exception as e:
        return {"ok": False, "_err": str(e)}


def load_admin() -> str | None:
    import os
    t = os.environ.get("ARENA_ADMIN_TOKEN", "").strip()
    if t:
        return t
    if ADMIN_FILE.exists():
        return ADMIN_FILE.read_text(encoding="utf-8-sig").strip()
    return None


def stalls_of(base: str, agent: str, token: str):
    """该队当前的警报：`(条数, Σ heldSeconds, 按 kind 分类)`。"""
    d = get(base, agent, token, "stalls")
    arr = (d.get("data") or {}).get("stalls") or []
    held = 0.0
    kinds: dict = {}
    for s in arr:
        try:
            held += float(s.get("heldSeconds") or 0)
        except (TypeError, ValueError):
            pass
        k = s.get("kind") or "?"
        kinds[k] = kinds.get(k, 0) + 1
    return len(arr), held, kinds


def core_stock_of(teamb: list[dict], tid: int, item_name: str) -> int:
    total = 0
    for b in teamb:
        if b.get("team") == tid and str(b.get("block", "")).startswith("core"):
            total += int((b.get("items") or {}).get(item_name, 0))
    return total


def board(base: str, admin: str, window: float, mode: str = "cumulative",
          baseline: dict | None = None, target_item: str = TARGET_ITEM,
          target_rate: float = TARGET_RATE, target_cum: float = TARGET_CUMULATIVE) -> list[dict]:
    """裁判视角：一次拿全部队伍的分。

    `mode="cumulative"`（C2 / §15.5#2）：按「当前核心库存 − 基线库存」的累计产出打分，
    让「先跑通产线、再逐步优化」严格占优于「长时间 0 产出最后冲刺」；
    `mode="rate"`：按 `/rates?window=` 瞬时窗口净产率打分。
    """
    st = get(base, "referee", admin, "state", "view=all")
    if not st.get("ok"):
        return []
    data = st.get("data") or {}
    tick = data.get("tick")

    rows = []
    agents = []
    if CONFIG.exists():
        cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
        for a in cfg.get("agents") or []:
            if a.get("id") in ("alpha", "beta"):
                agents.append((a["id"], a.get("token"), a.get("team")))

    for aid, tok, _team in agents:
        st2 = get(base, aid, tok, "state")
        d2 = st2.get("data") or {}
        tid = d2.get("team")
        if tid is None or tid < 0:
            continue
        r = get(base, aid, tok, "rates", f"window={window}")
        core = ((r.get("data") or {}).get("core") or {})
        item = core.get(target_item) or {}
        per_sec = float(item.get("perSecond", 0.0) or 0.0)
        teamb = (get(base, aid, tok, "buildings").get("data") or {}).get("buildings") or []
        blocks = len([b for b in teamb if b.get("team") == tid])
        stock = core_stock_of(teamb, tid, target_item)

        if baseline is not None:
            if aid not in baseline:
                baseline[aid] = {"stock": stock, "tick": tick or 0}
            cum_produced = max(0, stock - int(baseline[aid]["stock"]))
            elapsed_s = max(1.0, ((tick or 0) - int(baseline[aid]["tick"])) / 60.0)
        else:
            cum_produced = stock
            elapsed_s = max(1.0, (tick or 60) / 60.0)

        n_stalls, held_sum, kinds = stalls_of(base, aid, tok)

        if mode == "cumulative":
            # 累计口径：平均产率或累计产量过门槛，效率按 累计产出 ÷ 方块数 ÷ 100 归一
            calc = compute_score(float(cum_produced) / 100.0, blocks, held_sum, target_cum / 100.0)
            metric_val = float(cum_produced)
        else:
            calc = compute_score(per_sec, blocks, held_sum, target_rate)
            metric_val = per_sec

        rows.append({"agent": aid, "team": tid,
                     "teamName": TEAM_NAME.get(str(tid), d2.get("teamName") or str(tid)),
                     "mode": mode, "metric": metric_val,
                     "perSecond": per_sec, "cumulative": cum_produced,
                     "avgPerSecond": round(cum_produced / elapsed_s, 3),
                     "blocks": blocks, "stock": stock,
                     "efficiency": calc["efficiency"],
                     "stalls": n_stalls, "heldSeconds": held_sum,
                     "penalty": calc["penalty"], "meets": calc["meets"], "score": calc["score"],
                     "kinds": kinds, "tick": tick})
    return rows


def show(rows: list[dict], window: float, mode: str = "cumulative",
         target_item: str = TARGET_ITEM, target_rate: float = TARGET_RATE,
         target_cum: float = TARGET_CUMULATIVE) -> None:
    ts = time.strftime("%H:%M:%S")
    if not rows:
        print(f"[{ts}] 算不出分 —— 服务器在跑吗？状态是不是 playing？")
        return
    if mode == "cumulative":
        print(f"[{ts}]  口径=累计产出（C2） · 目标 {target_item} ≥ {target_cum:g}（门槛） · /rates 窗口 {window}s")
    else:
        print(f"[{ts}]  口径=瞬时产率 · 目标 {target_item} ≥ {target_rate}/s（门槛） · /rates 窗口 {window}s")
    for r in rows:
        ps, eff = r["perSecond"], r["efficiency"]
        ps_s = f"{ps:+.2f}/s" if isinstance(ps, (int, float)) else "  n/a "
        gate = "达标" if r["meets"] else "不达标"
        kinds = " ".join(f"{k}×{v}" for k, v in sorted(r["kinds"].items())) or "—"
        print(f"    {r['agent']:6s} team={r['team']:<3} 累计 {r['cumulative']:>5d} (均 {r['avgPerSecond']:.2f}/s)"
              f"  瞬时 {ps_s:>9s} [{gate}]  方块 {r['blocks']:>4d}  效率 {eff:.5f}")
        print(f"           警报 {r['stalls']:>3d} 条 / 累计挂机 {r['heldSeconds']:>8.1f}s"
              f" → 罚分 {r['penalty']:>7.2f}")
        print(f"           警报明细 {kinds}")
        print(f"           总分 {r['score']:>7.2f}"
              + ("" if r["meets"] else "   （未过门槛：效率分记 0，但罚分照扣）"))
    print("    总分 = 效率分×100 − 警报罚分(ΣheldSeconds÷60)；未过门槛时效率分记 0、**罚分照扣（可为负）**")


def main() -> int:
    ap = argparse.ArgumentParser(description="打分制：支持累计产出（C2）与瞬时产率两种口径")
    ap.add_argument("--base", default="http://127.0.0.1:7199")
    ap.add_argument("--agent", help="只算某一个（默认两个都算）")
    ap.add_argument("--all", action="store_true", help="两个队都算（默认）")
    ap.add_argument("--mode", default="cumulative", choices=("cumulative", "rate"),
                    help="打分口径：cumulative=累计产出（默认，C2），rate=瞬时产率窗口")
    ap.add_argument("--item", default=TARGET_ITEM, help="目标物品（默认 silicon）")
    ap.add_argument("--target-rate", type=float, default=TARGET_RATE)
    ap.add_argument("--target-cum", type=float, default=TARGET_CUMULATIVE)
    ap.add_argument("--window", type=float, default=30.0, help="/rates 回看窗口秒数")
    ap.add_argument("--watch", type=float, help="每 N 秒算一次，直到 Ctrl+C")
    args = ap.parse_args()

    try:
        with urllib.request.urlopen(f"{args.base}/ping", timeout=5) as r:
            json.loads(r.read().decode("utf-8"))
    except Exception as e:
        print(f"服务器没起（{args.base}/ping 不通）: {e}", file=sys.stderr)
        return 2

    admin = load_admin()
    if not admin:
        print(f"拿不到 admin token（{ADMIN_FILE}）—— 先 `python start.py play`",
              file=sys.stderr)
        return 2

    baseline: dict = {}
    while True:
        rows = board(args.base, admin, args.window, mode=args.mode,
                     baseline=baseline, target_item=args.item,
                     target_rate=args.target_rate, target_cum=args.target_cum)
        if args.agent:
            rows = [r for r in rows if r["agent"] == args.agent]
        show(rows, args.window, mode=args.mode, target_item=args.item,
             target_rate=args.target_rate, target_cum=args.target_cum)
        if not args.watch:
            return 0
        time.sleep(args.watch)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print()
        sys.exit(0)
