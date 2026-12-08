#!/usr/bin/env bash
# 新台分段行程 / 转运凭据 / 独立值班联锁的一键核查。
set -euo pipefail

cd "$(dirname "$0")"
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"

echo "== 0. Git 发题提交单独检出（现场参照） =="
bash scripts/checkout_reference.sh

echo
echo "== 1. 仓中工件退席检查：已放弃样件不得误留待交 =="
python3 known_issues/released.py

echo
echo "== 2. 全部单元/安全属性/联锁测试 =="
python3 -m unittest discover -s tests

echo
echo "== 3. 新台行程完整剧情（短程 G3 / 等候整程 G8 / 两类阻断变异） =="
python3 -m labbench travel --dir runtime/travel

echo
echo "全部行程核查通过。"
