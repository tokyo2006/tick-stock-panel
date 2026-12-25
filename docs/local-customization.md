# 本仓库的本地定制与上游升级流程

本仓库的上游是 `shy3130/tick-stock-panel`，个人 fork 是 `tokyo2006/tick-stock-panel`。
本地使用两个分支隔离上游代码和自定义改动：

| 分支 | 用途 | 远端跟踪 |
| --- | --- | --- |
| `main` | 上游干净镜像，不包含任何自定义提交 | `upstream/main`，并同步到 `origin/main` |
| `custom` | 存放本机自定义功能与修复 | `origin/custom` |

远端约定：

```text
origin   https://github.com/tokyo2006/tick-stock-panel.git
upstream https://github.com/shy3130/tick-stock-panel
```

## 当前自定义改动

`custom` 分支相对 `main` 的提交包含：

1. **模拟盘自动跟单有状态规则**
   - `require_holding`：仅已有持仓才触发买入（加仓）
   - `max_adds`：本轮持仓周期最多触发买入次数（当前加仓规则设为 2）
   - `position_fraction`：按当前可卖持仓比例卖出（减仓 33.34%，清仓 100%）
2. **成本价硬止损规则**
   - 自动跟单新增 `match_kind="risk"` 的风控止损规则
   - 盘中由 `quote_service` 每轮行情检查持仓，现价相对持仓均价跌幅达到 `stop_loss_pct` 时卖出
   - 使用 90 秒内的新鲜行情，避免陈旧快照误触发
3. **网页端配置入口**
   - 模拟盘「自动跟单规则」列表显示仅持仓、最多加仓次数、止损比例、持仓比例
   - 新建规则支持「风控止损」类型和「持仓比例」仓位模式

涉及的核心文件：

```text
backend/app/strategy/paper_auto.py
backend/app/api/paper.py
backend/app/services/quote_service.py
frontend/src/custom/paper/Page.tsx
frontend/src/lib/api.ts
backend/tests/test_paper_auto_stateful.py
.github/workflows/custom-image.yml
scripts/custom-upgrade.sh
docs/local-customization.md
```

## 正常升级流程

### 1. 同步上游并 rebase 自定义分支

```bash
cd ~/project/tick-stock-panel
./scripts/custom-upgrade.sh
```

脚本会：

1. `git fetch upstream --tags`
2. 将 `main` 快进到 `upstream/main` 并推送 `origin/main`
3. 将 `custom` rebase 到最新 `main`

如果出现冲突，先在 `custom` 分支解决冲突：

```bash
git add <冲突文件>
git rebase --continue
```

### 2. 运行验证

前端：

```bash
cd frontend
npm exec --yes --package=pnpm@9.10.0 -- pnpm exec tsc -b
npm exec --yes --package=pnpm@9.10.0 -- pnpm exec vitest run src/custom/paper/Page.test.tsx
npm exec --yes --package=pnpm@9.10.0 -- pnpm build
```

后端测试（使用带依赖的镜像或本机 uv 环境）：

```bash
docker run --rm --platform linux/amd64 \
  -v "$PWD/backend:/repo/backend:ro" -w /repo/backend \
  -e PYTHONPATH=/repo/backend \
  tick-stock-panel:0.5.3-amd64 \
  /app/.venv/bin/python -m pytest tests/test_paper_auto_stateful.py tests/test_paper_auto_max_positions.py tests/test_paper_auto_sell_cap.py
```

> 如果镜像内没有 pytest，可在本地 Python/uv 环境执行同样命令，或参考测试脚本中的直连函数验证方式。

### 3. 推送并构建自定义镜像

```bash
git push --force-with-lease origin custom
```

推送后 GitHub Actions 会执行 `.github/workflows/custom-image.yml`，构建并推送：

```text
ghcr.io/tokyo2006/tick-stock-panel:custom
ghcr.io/tokyo2006/tick-stock-panel:custom-<short-sha>
```

查看构建：

```bash
gh run list -R tokyo2006/tick-stock-panel --workflow "Build Custom Docker Image"
```

### 4. 部署到 NAS（本地 Mac 中转）

NAS 直接拉取 GHCR 不稳定，继续使用本地 Mac 中转：

```bash
# 将 <sha> 替换为本次构建的提交短 SHA
docker pull --platform linux/amd64 ghcr.io/tokyo2006/tick-stock-panel:custom-<sha>
docker tag ghcr.io/tokyo2006/tick-stock-panel:custom-<sha> tick-stock-panel:custom-<sha>
docker save tick-stock-panel:custom-<sha> | gzip > /tmp/tick-stock-panel-custom-<sha>.tar.gz
scp /tmp/tick-stock-panel-custom-<sha>.tar.gz tokyo2006@192.168.50.189:/vol2/docker/tick-stock-panel/
```

在 NAS 上：

```bash
cd /vol2/docker/tick-stock-panel
docker load -i tick-stock-panel-custom-<sha>.tar.gz
sed -i "s|image: tick-stock-panel:.*|image: tick-stock-panel:custom-<sha>|" docker-compose.yml
docker compose up -d --force-recreate
```

升级前先备份数据目录，并保留旧镜像标签用于回滚。

### 5. 回滚

- 代码回滚：`git revert <提交>`（或在 `custom` 分支 reset 到旧提交），重新构建镜像。
- 运行回滚：把 `docker-compose.yml` 的镜像 tag 改回旧版本（例如 `tick-stock-panel:0.5.3-amd64` 或上一个 `custom-<sha>`），执行 `docker compose up -d --force-recreate`。
- 数据回滚：使用 `/vol2/docker/tick-stock-panel/backups/` 下对应时间点的备份。

## 注意

- 不要把 `custom` 分支直接合并到 `main`，保持 `main` 干净，后续升级才能 fast-forward。
- 所有改动只提交到 `origin`（`tokyo2006/tick-stock-panel`），不要推送到 `upstream`（`shy3130/tick-stock-panel`）。
- 本地运行数据目录 `data/` 与前端 `dist/`、`node_modules/` 均在 `.gitignore` 中，不会被分支切换影响。
- 之前部署时使用的 `docker-compose.yml` 补丁挂载（`./patch/...`）只用于过渡；切换到自定义镜像后应移除这些挂载，避免镜像内代码与挂载补丁不一致。
