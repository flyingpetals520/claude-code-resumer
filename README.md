# Claude Code Resumer

> A local, zero-dependency visual browser and one-click resumer for Claude Code sessions.

Claude Code 把每个会话存成 `~/.claude/projects/<编码目录>/<sessionId>.jsonl`。文件名是 UUID，`/resume` 列表里只有时间和模糊标题，会话一多就很难判断该续哪一个。

**Claude Code Resumer** 把这些会话变成一个本地网页：按真实文件夹树浏览、看 AI 标题和首条提问、全文搜索历史对话、一键在新终端里 `claude --resume`。

- 纯 Python 标准库，无第三方依赖
- 所有数据留在本机，不联网
- Windows 一键启动；macOS / Linux 可直接运行服务

![Claude Code Resumer 界面截图](docs/screenshot.png)

## 功能

- **层级文件树**：按真实路径（`C:\`、`D:\`…）展开，会话作为叶子节点挂在所属文件夹下；点击文件夹筛选整个子树，点击会话直接打开预览，折叠状态自动记忆。
- **双 cwd 显示**：同时显示会话的「启动目录」和「最后 cwd」；树按启动目录分组，Resume 也回到启动目录，模型中途切换目录不会再找错位置。
- **一眼辨认**：AI 自动标题（✨）、首条提问、更新时间、消息数、文件大小、模型、是否含图、空会话标记。
- **中文全文搜索**：SQLite FTS5 trigram + 短词 LIKE 回退；命中片段高亮，点击直接定位到该条消息。
- **会话预览**：分页浏览 user / assistant 消息；thinking、工具调用、工具结果默认折叠；图片内联显示。
- **一键 Resume（默认 + 可选全允许）**：默认按上次会话状态执行 `claude --resume <id>`；需要跳过权限确认时点「全允许」，才会追加 `--dangerously-skip-permissions`。
- **安全删除**：会话文件移动到工具目录下的 `trash/`，可手动恢复，不做不可逆删除。
- **增量索引**：只在文件 `mtime/size` 变化时重新解析；首次扫描数秒，之后秒开。
- **断线恢复**：服务重启后，已打开的页面会自动重连并刷新。

## 快速开始

**要求**：Python 3.10+、已安装并在 PATH 中的 `claude` CLI（仅 Resume 功能需要）。

### Windows

1. 安装 Python 3.10+（安装时勾选 *Add Python to PATH*）。
2. 下载或克隆本仓库，双击 `start.bat`。
3. 浏览器自动打开 `http://127.0.0.1:8765/`。

`start.bat` 会先检查服务是否已运行：已运行则只打开浏览器，不会重复启动。

### macOS / Linux

```bash
git clone <this-repo>
cd <repo>
./start.sh
```

或：

```bash
python3 server.py
```

> 自动拉起终端功能目前仅支持 Windows。macOS / Linux 上 Resume 会把命令复制到剪贴板，手动粘贴执行即可。

### 换一台电脑使用

把仓库复制到另一台装有 Claude Code 的电脑，安装 Python 3.10+ 后运行即可。工具读取的是**那台电脑**的 `~/.claude/projects`，不包含、也不需要原机器的任何数据。

## 使用

| 操作 | 说明 |
|---|---|
| 左侧树 | 点击文件夹筛选其整个子树；点击会话叶子直接打开预览；箭头折叠/展开 |
| 搜索 | 顶部搜索框（`Ctrl+K` / `Cmd+K`）搜索所有会话正文；1–2 个字也支持 |
| 预览 | 消息分页加载；thinking 和工具调用可展开；图片点击可新窗口查看 |
| Resume | 按上次会话状态执行 `claude --resume <id>`（不加额外参数） |
| 全允许 | 用户主动选择，执行 `claude --resume <id> --dangerously-skip-permissions`（跳过权限确认） |
| 复制 | 复制默认 `cd /d "<目录>" && claude --resume <id>` 命令 |
| 刷新 | 增量扫描新会话和新增消息 |
| 删除 | 二次确认后移动到 `trash/`，可手动移回恢复 |

## 命令行参数

```bash
python server.py [--port 8765] [--no-browser]
                 [--projects-dir PATH] [--history PATH]
                 [--db PATH] [--trash PATH]
```

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--port` | `8765` | 起始端口；被占用时自动向后尝试至 8799 |
| `--no-browser` | 关闭 | 不自动打开浏览器 |
| `--projects-dir` | `~/.claude/projects` | 会话目录 |
| `--history` | `~/.claude/history.jsonl` | 用于补全 cwd |
| `--db` | `data/index.db` | SQLite 索引位置 |
| `--trash` | `trash/` | 删除的会话存放位置 |

## 数据与隐私

- **只读会话文件**：不会修改 Claude Code 的 `.jsonl` 内容。
- **纯本地**：服务只绑定 `127.0.0.1`，没有任何对外网络请求。
- **不提交数据**：`data/`（索引）、`trash/`（删除的会话）、`*.log` 都在 `.gitignore` 中；仓库本身不含任何会话内容。
- **删除可恢复**：删除只是把文件移动到 `trash/`。
- **CSRF 防护**：拒绝来自其他 Origin 的写操作。
- **全允许是可选操作**：只有点「全允许」才会带 `--dangerously-skip-permissions`；默认 Resume 沿用上次会话的权限状态。只在你信任的会话和目录上使用。

## 工作原理

```
~/.claude/projects/**/*.jsonl
        │  启动 / 刷新时增量扫描（mtime + size 变化才重解析）
        ▼
    indexer.py ──► data/index.db (SQLite)
        │            ├ sessions       会话元数据
        │            ├ messages       规范化消息
        │            ├ images         图片块
        │            └ messages_fts   FTS5 trigram 全文索引
        ▼
    server.py（http.server，127.0.0.1）
        │  JSON API + 静态文件
        ▼
    浏览器单页界面（原生 HTML/CSS/JS，无构建步骤）
```

- 文件夹路径来自会话内的 `cwd` 字段：第一条 cwd 作为「启动目录」（树分组与 Resume 使用），最后一条 cwd 单独保存用于展示；缺失时用 `history.jsonl` 按 `sessionId` 反查。
- 标题优先取 Claude Code 写入的 `ai-title`，没有则取首条真人提问。
- Resume 默认沿用上次会话状态；只有点击「全允许」时才追加 `--dangerously-skip-permissions`。启动终端前会剔除继承自父 Claude 会话的 `CLAUDE_CODE_CHILD_SESSION` 等标记，避免新会话被当成嵌套会话而关闭转录保存。

更完整的设计说明见 [docs/DESIGN.md](docs/DESIGN.md)。

## 常见问题

**页面显示「无法连接到本地服务」**
本地服务已停止。重新运行 `start.bat`（或 `python server.py`）。页面会自动重连并刷新，无需手动刷新浏览器。

**提示 `Transcript saving is off — inherited CLAUDE_CODE_CHILD_SESSION marker`**
如果你把服务作为 Claude Code 的 Bash 后台任务启动，子进程会继承该标记。本工具在拉起 `claude` 前已剥离该环境变量；仍遇到时，请从资源管理器/独立终端启动服务，或临时设置 `CLAUDE_CODE_FORCE_SESSION_PERSISTENCE=1`。

**端口被占用**
会自动尝试 8765–8799，实际 URL 打印在启动它的终端里。

**界面里没有最新对话**
点击右上角「刷新」。索引是增量的，只重新解析发生变化或新增的会话文件。

**支持 macOS / Linux 吗？**
浏览、搜索、预览、删除都支持；自动拉起终端仅 Windows，其他平台会复制 Resume 命令。注意会话中的 `cwd` 是原机器的路径，跨系统使用时要确保路径存在或手动 `cd`。

## 开发与测试

```bash
python -m unittest discover -s tests -v
```

无第三方依赖。测试覆盖解析、增量索引、中文搜索、分页、删除、API、CSRF、环境变量清理与终端拉起分支。

## 目录结构

```
server.py          HTTP API + 静态服务 + 终端拉起
indexer.py         扫描 / 解析 / 增量索引 / 搜索
start.bat          Windows 一键启动
start.sh           macOS / Linux 启动
static/            前端（原生 HTML/CSS/JS）
tests/             unittest 测试
docs/              设计说明与截图
assets/            应用图标
data/              运行时索引（不提交）
trash/             删除的会话（不提交）
```

## License

[MIT](LICENSE)

图标文件位于 `assets/`，仅用于本项目的桌面快捷方式；如需再分发请确认素材权利。
