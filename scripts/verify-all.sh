#!/usr/bin/env bash
set -euo pipefail

echo "== 1/5 离线源码与文档一致性断言 =="
python3 drive/offline-checks.py --src

echo "== 2/5 参赛者边界防泄漏检查 =="
python3 drive/check-boundary.py --selftest
python3 drive/check-boundary.py

echo "== 3/5 离线策略 / 沙箱 / 清单 / 联赛 / 裁决测试 =="
python3 drive/test-bots-offline.py

echo "== 4/5 地图对称性检验（离线示例） =="
python3 drive/map-symmetry.py --file replay/samples/demo-match.jsonl

echo "== 5/5 回放播放器回归验证 =="
node drive/verify-player.js --selftest
node drive/verify-player.js --file replay/samples/demo-match.jsonl

echo "ALL ARENA OFFLINE CHECKS PASSED"
