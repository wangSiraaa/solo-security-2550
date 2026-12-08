#!/usr/bin/env bash
# 用 Git 把“发题提交”单独检出为现场参照工作树（不影响主工作区的修复）。
# 发题提交：f9196b0493669b5cc489f77b8ddc779535be0260 "Initial task materials 2550"
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
COMMIT="f9196b0493669b5cc489f77b8ddc779535be0260"
REF_DIR="$ROOT/reference_scene"

if git -C "$ROOT" worktree list --porcelain | grep -q "worktree $REF_DIR"; then
  echo "参照工作树已存在：$REF_DIR"
else
  git -C "$ROOT" worktree add --detach "$REF_DIR" "$COMMIT"
fi

echo "参照提交：$(git -C "$REF_DIR" rev-parse HEAD)"
echo "可用参照复现基线（修复前应失败）："
echo "  PYTHONPATH=$REF_DIR python3 $REF_DIR/known_issues/released.py"
