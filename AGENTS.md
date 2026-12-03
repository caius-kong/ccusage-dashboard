# Constraints

## 1. 数据来源：cost/token 只来自 ccusage CLI
- dashboard 所有 cost / token / 模型 / 会话数字必须直接来自 ccusage CLI，例如：
  ```bash
  npx ccusage daily --breakdown --since $(date +%Y-%m-%d)
  ```
- 必须使用系统当前解析到的同一个 ccusage（等价于用户执行 `npx ccusage ...`），**禁止**扫描缓存目录自选版本、**禁止**内置或 pin 任何 ccusage 副本。
- **禁止**在本仓库重算、覆盖、修正、折算任何价格或 token；展示层只允许透传与聚合求和。
- 无新增运行时第三方依赖（仅 Python 标准库 + Node 标准库）。

## 2. ccusage 无法回答的展示数据（仅展示，不涉钱）
ccusage 的 session 报告里没有 workdir / branch / title，也完全没有 skill 数据，因此这两处允许读本地 session 文件（pi / claude / codex）：
- Sessions 行的标签（workdir、branch、首条 prompt 预览、子代理昵称/角色）；
- Skills 面板（skill 调用统计 + 已安装清单 + 元数据字符数）。
这两处只能产出展示字段，不得参与任何 cost / token 计算，也不得被其它面板当作数字来源。

## 3. 验收流程（顺序不可跳）
1. 测试：`python3 -m unittest discover -s tests`
2. 本地验收：`python3 lib/server.py --port 8899`，在 `http://127.0.0.1:8899` 确认改动
3. 发布：GitHub Actions → Publish to npm（推送 `main` 需用户明确同意）
4. 重新部署：`npx @caius_kong/ccusage-dashboard@latest`（先 `--stop`）
5. TUI 验收：`http://127.0.0.1:8799`

**8799 是已发布副本**：它由 `~/.npm/_npx/...` 下安装的包提供服务，改本仓库对它无效。任何「刷新 8799 没变化」都应先确认是否漏了第 4 步。
