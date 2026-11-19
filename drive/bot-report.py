#!/usr/bin/env python3
"""把一份 bot 轨迹压成「这一局它在忙什么」。

    python drive/bot-report.py _work/eval/trace-veins-s1-miner.jsonl
    python drive/bot-report.py <trace> --records _work/eval/records.json
    python drive/bot-report.py <trace> --json      # 给程序读

为什么需要它：`bots/run.py` 每拍都写一行 JSONL（决策数、`note`、`acts`、`mem`、
每条 `ack`），但那是**流水账**。要迭代策略的人（或 LLM）需要的是四件事：

1. **时间线** —— `note` 什么时候变成了什么，卡在哪一步；
2. **动作统计** —— 一共发了多少条、按接口分组、有没有失败；
3. **它以为自己在干什么** —— `mem` 的终态（选中哪、失败标记）；
4. **结果对不对** —— 有 `--records` 时把评估记录里的产出/建筑数对上。

没有这四件，改策略只能靠猜。`docs/TODO.md` §17.4 把它列为「LLM 迭代策略时需要」。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def load(path: Path):
    recs = []
    with path.open(encoding="utf-8-sig") as f:
        for i, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                recs.append(json.loads(line))
            except ValueError:
                recs.append({"_bad_line": i})
    return recs


def summarize(recs):
    out = {
        "records": len(recs),
        "bad_lines": 0,
        "ticks": [None, None],
        "decisions": 0,
        "generations": [],
        "acts_total": 0,
        "acts_by_op": {},
        "acks": {"ok": 0, "fail": 0, "fail_detail": []},
        "rate_limited": 0,
        "errors": [],
        "timeline": [],
        "mem_final": None,
    }
    seen_notes = set()
    for r in recs:
        if "_bad_line" in r:
            out["bad_lines"] += 1
            continue
        tk = r.get("tick")
        if isinstance(tk, int):
            if out["ticks"][0] is None or tk < out["ticks"][0]:
                out["ticks"][0] = tk
            if out["ticks"][1] is None or tk > out["ticks"][1]:
                out["ticks"][1] = tk
        if "decisions" in r:
            out["decisions"] = max(out["decisions"], r["decisions"])
            g = r.get("gen")
            if g is not None and g not in out["generations"]:
                out["generations"].append(g)
            note = r.get("note")
            if note and note not in seen_notes:
                seen_notes.add(note)
                out["timeline"].append({"tick": tk, "note": note})
            acts = r.get("acts") or []
            out["acts_total"] += len(acts)
            for a in acts:
                if isinstance(a, dict):
                    op = a.get("op") or a.get("endpoint") or "?"
                    out["acts_by_op"][op] = out["acts_by_op"].get(op, 0) + 1
            if isinstance(r.get("mem"), dict):
                out["mem_final"] = r["mem"]
        ack = r.get("ack")
        if isinstance(ack, dict):
            if ack.get("ok"):
                out["acks"]["ok"] += 1
            else:
                out["acks"]["fail"] += 1
                body = ack.get("body")
                if len(out["acks"]["fail_detail"]) < 6:
                    out["acks"]["fail_detail"].append({
                        "tick": tk, "status": ack.get("status"),
                        "action": ack.get("action"),
                        "body": (json.dumps(body, ensure_ascii=False)[:200]
                                 if body is not None else None),
                    })
        if r.get("dropped"):
            out["rate_limited"] += 1
        if r.get("error"):
            out["errors"].append({"tick": tk, "error": r["error"]})
    return out


def print_report(s, path: Path, records=None):
    lo, hi = s["ticks"]
    span = (hi - lo) if isinstance(lo, int) and isinstance(hi, int) else None
    print(f"轨迹 {path.name}：{s['records']} 条记录"
          + (f"，{s['bad_lines']} 行解析失败" if s["bad_lines"] else ""))
    if span:
        print(f"  tick {lo} → {hi}（{span} tick ≈ {span / 60:.1f}s）"
              f"，决策 {s['decisions']} 次"
              f"，策略代号 {s['generations'] or '—'}")
    print(f"  动作 {s['acts_total']} 条"
          + (f"：{s['acts_by_op']}" if s["acts_by_op"] else ""))
    print(f"  ack 成功 {s['acks']['ok']} / 失败 {s['acks']['fail']}"
          f"，限流丢弃 {s['rate_limited']}，异常 {len(s['errors'])}")

    if s["timeline"]:
        print("\n  == 它在干什么（note 每次变化）==")
        for item in s["timeline"]:
            print(f"   [{item['tick']}] {item['note']}")

    if s["errors"]:
        print("\n  == 异常 ==")
        for e in s["errors"][:5]:
            print(f"   [{e['tick']}] {e['error']}")

    if s["acks"]["fail_detail"]:
        print("\n  == 命令失败 ==")
        for f in s["acks"]["fail_detail"]:
            print(f"   [{f['tick']}] {f['status']} {f['action']} → {f['body']}")

    mem = s.get("mem_final") or {}
    if mem:
        keep = {k: v for k, v in mem.items() if not k.startswith("_")}
        print("\n  == mem 终态 ==")
        print("   " + json.dumps(keep, ensure_ascii=False, default=str)[:700])

    if records:
        seed = contender = None
        m = path.stem                       # trace-veins-s1-miner
        parts = m.split("-")
        for p in parts:
            if p.startswith("s") and p[1:].isdigit():
                seed = int(p[1:])
        if parts:
            contender = parts[-1]
        hit = [r for r in records
               if r.get("seed") == seed and r.get("contender") == contender]
        print(f"\n  == 结果核对（seed={seed} 策略={contender}）==")
        if not hit:
            print("   评估记录里没有这一局")
        for r in hit:
            print(f"   产出 {r['produced']}，花费 {r['spent']}，建筑 {r['blocks']}"
                  f"（{r.get('by_block')}），钻速 {r['drill_ips']}，"
                  f"堵塞 {r['stalled']}，有效={r['valid']}")
            if r.get("delta"):
                print(f"   库存增量 {r['delta']}")
            if not r["valid"]:
                print(f"   ⚠ 作废原因：{r.get('why_invalid')}")


def main() -> int:
    ap = argparse.ArgumentParser(description="压轨迹成一页摘要")
    ap.add_argument("trace", help="bots.run 写的 JSONL 轨迹")
    ap.add_argument("--records", default=None,
                    help="drive/arena-eval.py 写的 records.json，用来自动对上结果")
    ap.add_argument("--json", action="store_true", help="输出 JSON 而不是可读文本")
    args = ap.parse_args()

    path = Path(args.trace)
    if not path.exists():
        print(f"找不到轨迹：{path}", file=sys.stderr)
        return 1
    s = summarize(load(path))

    records = None
    if args.records:
        rp = Path(args.records)
        if rp.exists():
            records = json.loads(rp.read_text(encoding="utf-8"))
        else:
            print(f"（{rp} 不存在，跳过结果核对）", file=sys.stderr)

    if args.json:
        print(json.dumps({"path": str(path), **s}, ensure_ascii=False, indent=1))
    else:
        print_report(s, path, records)
    return 0


if __name__ == "__main__":
    sys.exit(main())
