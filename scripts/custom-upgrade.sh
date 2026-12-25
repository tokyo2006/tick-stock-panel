#!/usr/bin/env bash
# 同步上游到干净的 main，再把 custom 分支 rebase 到最新上游。
# 用法：./scripts/custom-upgrade.sh
set -euo pipefail
cd "$(dirname "$0")/.."

if ! git diff --quiet || ! git diff --cached --quiet; then
  echo "工作区有未提交改动，请先提交或暂存后再执行。"
  exit 1
fi

CURRENT=$(git branch --show-current)

echo "[1/4] 拉取上游最新代码与标签..."
git fetch upstream --tags

echo "[2/4] 更新干净的 main 分支 (仅快进)..."
git switch main
git merge --ff-only upstream/main
git push origin main

echo "[3/4] 将 custom 分支 rebase 到最新 main..."
git switch custom
if ! git rebase main; then
  echo ""
  echo "rebase 出现冲突：请在当前 custom 分支解决冲突后执行："
  echo "  git add <冲突文件> && git rebase --continue"
  echo "解决完成后运行测试并执行：git push --force-with-lease origin custom"
  exit 1
fi

echo "[4/4] rebase 完成。请运行测试后推送自定义分支："
echo "  git push --force-with-lease origin custom"
echo ""
echo "当前 custom 分支提交："
git log --oneline -5
if [ "$CURRENT" != "custom" ]; then
  echo ""
  echo "提示：执行前所在分支为 $CURRENT，已切换到 custom。"
fi
