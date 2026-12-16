#!/usr/bin/env python3
"""WS 吞吐与帧率稳定性压测脚本（TODO §14.6 + C1 实机验收）。

对比订阅 hz=5 / 20 / 60（以及不同频道数）下的实际到达帧率、帧间隔 p50/p95/max
和丢帧率，验证 C1 修复后 hz=60 是否从旧版 ~52Hz（丢 ~13%）恢复到 ~60Hz（丢 < 2%）。

用法：
  python drive/ws-bench.py --agent alpha --hz 20,60 --seconds 5
  python drive/ws-bench.py --agent alpha --channels state,units,buildings,rates,stalls --hz 60 --seconds 10
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "skill", "scripts"))

import arena
from bots.transport import WsClient


def bench_one(agent_id: str, channels: list[str], hz: int, seconds: float) -> dict:
    info = arena.load_bridge(agent_id)
    token = info["token"]
    ws_port = info.get("wsPort", 7200)
    host = info.get("host", "127.0.0.1")

    client = WsClient(host, ws_port, token)
    client.connect()
    try:
        client.send({"op": "sub", "channels": channels, "hz": hz})
        # 预热 0.5s
        t_warm = time.perf_counter() + 0.5
        while time.perf_counter() < t_warm:
            client.recv(timeout=0.2)

        per_ch_ts: dict[str, list[float]] = {c: [] for c in channels}
        per_ch_ticks: dict[str, list[int]] = {c: [] for c in channels}
        total_frames = 0
        t0 = time.perf_counter()
        deadline = t0 + seconds
        while time.perf_counter() < deadline:
            msg = client.recv(timeout=0.2)
            if not isinstance(msg, dict):
                continue
            ch = msg.get("ch")
            if ch in per_ch_ts:
                per_ch_ts[ch].append(time.perf_counter())
                if msg.get("tick") is not None:
                    per_ch_ticks[ch].append(int(msg["tick"]))
                total_frames += 1
        elapsed = max(0.001, time.perf_counter() - t0)
    finally:
        client.close()

    lead_ch = channels[0]
    ts = per_ch_ts[lead_ch]
    gaps_ms = [(ts[i] - ts[i - 1]) * 1000.0 for i in range(1, len(ts))]
    actual_hz = len(ts) / elapsed
    drop_pct = max(0.0, (1.0 - actual_hz / hz) * 100.0) if hz > 0 else 0.0

    ticks = per_ch_ticks[lead_ch]
    tick_span = (ticks[-1] - ticks[0]) if len(ticks) >= 2 else 0
    tick_cov = (len(set(ticks)) / max(1, tick_span + 1) * 100.0) if tick_span > 0 else 0.0

    return {
        "hz_req": hz,
        "channels": len(channels),
        "elapsed_s": round(elapsed, 2),
        "total_frames": total_frames,
        "total_fps": round(total_frames / elapsed, 1),
        "lead_ch": lead_ch,
        "actual_hz": round(actual_hz, 2),
        "drop_pct": round(drop_pct, 2),
        "tick_coverage_pct": round(tick_cov, 2),
        "gap_p50_ms": round(statistics.median(gaps_ms), 2) if gaps_ms else None,
        "gap_p95_ms": round(sorted(gaps_ms)[int(len(gaps_ms) * 0.95)], 2) if gaps_ms else None,
        "gap_max_ms": round(max(gaps_ms), 2) if gaps_ms else None,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="AI Arena WebSocket 帧率与吞吐压测（§14.6 + C1）")
    ap.add_argument("--agent", default="alpha")
    ap.add_argument("--channels", default="state,units,buildings")
    ap.add_argument("--hz", default="5,20,60")
    ap.add_argument("--seconds", type=float, default=5.0)
    args = ap.parse_args()

    channels = [c.strip() for c in args.channels.split(",") if c.strip()]
    hzs = [int(x.strip()) for x in args.hz.split(",") if x.strip()]

    print(f"WS 压测：agent={args.agent}  channels={channels}  duration={args.seconds}s")
    results = []
    for hz in hzs:
        r = bench_one(args.agent, channels, hz, args.seconds)
        results.append(r)
        print(
            f"  hz={r['hz_req']:2d} -> actual={r['actual_hz']:5.2f} Hz "
            f"(drop={r['drop_pct']:5.2f}%, tickCov={r['tick_coverage_pct']:5.1f}%, "
            f"total={r['total_fps']:6.1f} msg/s, "
            f"gap p50/p95/max={r['gap_p50_ms']}/{r['gap_p95_ms']}/{r['gap_max_ms']} ms)"
        )
    print(json.dumps(results, ensure_ascii=False, indent=2))
    bad = [r for r in results if r["hz_req"] >= 60 and r["drop_pct"] > 5.0]
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
