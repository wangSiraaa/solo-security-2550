#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"

echo "== 仓中工件退席检查：已放弃样件不得误留待交 =="
python3 known_issues/released.py

echo
echo "== 运行单元/安全属性测试（含新台行程联锁 14 项） =="
python3 -m unittest discover -s tests -v

echo
echo "== 运行完整办证、示证、开席、中断、交席演示（holder + registry 两种模式） =="
python3 -m labbench demo --mode both --dir runtime/demo

echo
echo "== 运行新台分段行程、转运凭据与独立值班联锁剧情 =="
python3 -m labbench travel --dir runtime/travel
