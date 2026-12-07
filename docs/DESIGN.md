# 设计说明

本文档描述 Claude Code Resumer 的数据模型、索引策略与接口设计，供二次开发参考。

## 目标

Claude Code 的会话以 JSONL 形式保存在 `~/.claude/projects/<encoded-folder>/<sessionId>.jsonl`。文件名是不可读的 UUID，`/resume` 只能看到时间和模糊标题。本项目提供一个完全本地化的浏览器界面，让用户：

1. 按真实文件夹树浏览全部会话；
2. 通过 AI 标题、首条提问、时间和规模快速辨认；
3. 全文搜索历史对话；
4. 预览会话并一键 `claude --resume`；
5. 安全清理不再需要的会话。

## 非目标

- 云端同步、多机共享
- 会话编辑或导出
- 实时文件监听（使用手动刷新 + 增量扫描）
- 修改 Claude Code 的任何会话文件内容

## 数据来源

| 路径 | 用途 |
|---|---|
| `~/.claude/projects/<folder>/<sessionId>.jsonl` | 会话转录（只读） |
| `~/.claude/history.jsonl` | `cwd` 缺失时按 `sessionId` 反查真实路径 |

会话文件中与本工具相关的记录：

- `user` / `assistant`：带 `cwd`、`timestamp`、`sessionId`、`message.content`、`isMeta`、`isSidechain`。
- `ai-title`：`aiTitle` 为 Claude Code 生成的会话标题，同一会话可能出现多次，取最后一条。
- 其余记录（`attachment`、`system`、`mode`、`cost-state` 等）忽略。

`message.content` 可能是字符串或 block 数组；已知 block 类型：`text`、`thinking`、`tool_use`、`tool_result`、`image`。

## 架构

```
~/.claude/projects/**/*.jsonl
      │  启动 / 刷新时增量扫描（mtime + size 变化才重解析）
      ▼
  indexer.py ──► data/index.db (SQLite)
      │            ├ sessions       会话元数据
      │            ├ messages       规范化消息（预览分页）
      │            ├ images         图片块
      │            └ messages_fts   FTS5 trigram 全文索引
      ▼
  server.py（http.server，仅绑定 127.0.0.1）
      │  JSON API + 静态文件
      ▼
  浏览器单页界面（原生 HTML/CSS/JS，无构建步骤）
```

- 仅使用 Python 标准库：`http.server`、`sqlite3`、`json`、`subprocess`、`threading`、`unittest`。
- 索引在后台线程执行，`/api/status` 暴露进度，前端轮询展示。
- 同一时间只允许一个索引任务。

## SQLite 索引

```sql
CREATE TABLE sessions(
  session_id      TEXT PRIMARY KEY,
  project_dir     TEXT NOT NULL,      -- 编码后的目录名
  cwd_initial     TEXT,               -- 第一条 cwd：树分组与 Resume 使用
  cwd_last        TEXT,               -- 最后一条 cwd：模型中途切换后的目录
  title           TEXT NOT NULL,
  title_source    TEXT NOT NULL,      -- 'ai' | 'first_prompt' | 'fallback'
  first_prompt    TEXT,
  created_at      TEXT,
  updated_at      TEXT,
  file_path       TEXT NOT NULL,
  file_size       INTEGER NOT NULL,
  file_mtime      REAL NOT NULL,
  user_msgs       INTEGER NOT NULL DEFAULT 0,
  assistant_msgs  INTEGER NOT NULL DEFAULT 0,
  message_count   INTEGER NOT NULL DEFAULT 0,
  has_images      INTEGER NOT NULL DEFAULT 0,
  model           TEXT,
  is_empty        INTEGER NOT NULL DEFAULT 0,
  bad_lines       INTEGER NOT NULL DEFAULT 0,
  indexed_at      TEXT NOT NULL
);

CREATE TABLE messages(
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id  TEXT NOT NULL,
  ordinal     INTEGER NOT NULL,
  role        TEXT NOT NULL,          -- user | assistant
  kind        TEXT NOT NULL,          -- text | thinking | tool_use | tool_result | image
  ts          TEXT,
  model       TEXT,
  tool_name   TEXT,
  text        TEXT,                   -- tool_result 截断 4000 字符
  meta_json   TEXT,
  UNIQUE(session_id, ordinal)
);
CREATE INDEX idx_messages_session ON messages(session_id, ordinal);

CREATE TABLE images(
  session_id  TEXT NOT NULL,
  ordinal     INTEGER NOT NULL,
  media_type  TEXT NOT NULL,
  data        BLOB NOT NULL,
  PRIMARY KEY(session_id, ordinal)
);

CREATE VIRTUAL TABLE messages_fts USING fts5(
  session_id UNINDEXED,
  ordinal    UNINDEXED,
  text,
  tokenize='trigram'
);
```

`messages_fts` 是独立表（非 external-content），只写入 `kind IN ('text','tool_use','tool_result')` 的行，thinking 不参与搜索。每个会话重建时先删除该会话的 FTS 行，再批量插入。

## 元数据推导

- **cwd_initial / cwd_last**：分别取该会话第一条和最后一条带 `cwd` 的记录。`cwd_initial` 是会话启动目录，也是 `claude --resume` 应该回到的目录；`cwd_last` 是模型中途切换后的目录，仅用于展示。缺失时用 `history.jsonl` 按 `sessionId` 反查；仍缺失则 `NULL`，前端显示「路径未知」。
- **title**：最后一条 `ai-title` 非空 → `ai`；否则首条真人提问前 80 字 → `first_prompt`；否则 `sessionId` 前 8 位 → `fallback`。
- **首条真人提问**：第一条 `type=user`、非 `isMeta`、含非空 text、且不以 `/` 开头的文本。
- **created_at / updated_at**：所有 `user`/`assistant` 记录的最小 / 最大 `timestamp`。
- **model**：`message.model` 出现次数最多者。
- **has_images**：存在任何 `image` block。
- **is_empty**：没有任何非 meta 的 user/assistant 记录。

## 消息规范化

跳过 `isMeta` 与 `isSidechain` 记录，按 block 顺序生成消息行：

| 来源 | kind | text |
|---|---|---|
| user 字符串 / text block | text | 原文 |
| user image block | image | `[图片]` |
| user tool_result | tool_result | 提取文本，截 4000 字符 |
| assistant text | text | 原文 |
| assistant thinking | thinking | 原文（仅预览，不参与搜索） |
| assistant tool_use | tool_use | `工具名 + 输入摘要` |

- `tool_result` 的 content 可能是字符串或 block 数组，只提取其中的 text block。
- 单张图片 > 5MB 跳过。
- 预览按 100 条分页。

## 增量策略

- 对每个 `.jsonl` 做 `stat`，与 `sessions.file_mtime/file_size` 比较；未变化则跳过。
- 变化或新增 → 在事务内删除该会话旧数据并重建。
- 已消失的文件 → 从索引删除。
- 首次扫描与数据量线性相关，之后每次刷新只 stat 文件。

## 搜索

- 查询长度 ≥ 3：FTS5 trigram `MATCH`，查询串整体加双引号做子串匹配，内部引号双写转义。
- 查询长度 < 3：`LIKE '%q%'` 回退，`%`、`_`、`\` 使用 `ESCAPE '\'` 转义，并保持相同的 `kind` 过滤。
- 命中片段在 Python 中生成：定位查询串，取前后各约 80 字符，HTML 转义后插入 `<mark>`。
- 每个会话最多返回 3 条片段，结果按最近活动排序。

## HTTP API

仅监听 `127.0.0.1`，除静态文件和图片外均返回 JSON。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/status` | 索引状态与进度 |
| GET | `/api/tree` | 文件夹分组的会话列表 + 全局统计 |
| POST | `/api/rescan` | 触发后台增量扫描 |
| GET | `/api/session/<id>?offset=&limit=` | 会话元数据 + 分页消息 |
| GET | `/api/image/<id>/<ordinal>` | 图片二进制 |
| GET | `/api/search?q=` | 全文搜索 |
| POST | `/api/resume` | `{sessionId, dryRun?, fullPermission?}`，拉起终端 |
| POST | `/api/session/<id>/delete` | 移入 `trash/` |

### 安全边界

- 服务只绑定 `127.0.0.1`。
- 非 GET 请求校验 `Origin`，拒绝跨站写操作。
- `sessionId` 使用白名单正则；Resume 的 `cwd` 来自索引，不接受客户端传入的任意路径或命令。
- 删除仅做同盘 `rename`（跨盘时自动复制后删除），不做不可逆删除。

### Resume

1. 校验 `sessionId` 存在于索引，取 `cwd_initial`（缺失时回退 `cwd_last` / `project_dir`）。
2. `dryRun=true` 只返回命令，不启动进程（供测试使用）。
3. 默认命令为 `claude --resume <id>`，沿用上次会话的权限状态；只有 `fullPermission=true` 时才追加 `--dangerously-skip-permissions`。
4. Windows：优先 `wt.exe -d <cwd_initial> cmd /k <resume command>`，失败退回 `cmd /c start ...`，均失败则返回 `copy`。
5. 非 Windows：返回 `copy`，由前端复制命令。
6. 启动子进程前剔除 `CLAUDE_CODE_CHILD_SESSION`、`CLAUDECODE`、`CLAUDE_CODE_SESSION_ID` 等继承标记，避免新会话被识别为嵌套会话而关闭转录保存。

## 前端

- 单页应用，无构建步骤，无外部字体/CDN。
- 左侧为按启动目录分段的树；选中节点筛选子树，叶子点击打开会话。
- 会话卡片和预览同时显示「启动目录」与「最后 cwd」；目录切换时给出标记。
- Resume 默认不加额外参数；「全允许」按钮作为显式选项追加 `--dangerously-skip-permissions`。
- 搜索防抖 250ms；命中后打开预览并滚动到对应消息。
- 预览使用右侧抽屉，分页加载，thinking / 工具块折叠，图片内联。
- 服务器不可达时显示离线横幅并每 3 秒自动重连。

## 测试

标准库 `unittest`：

- `tests/test_indexer.py`：解析、规范化、空会话、cwd 回退、增量索引、中文/短词/特殊字符搜索、分页、删除。
- `tests/test_api.py`：真实 HTTP 服务端点、图片、搜索、删除、resume dry-run、CSRF、启动环境清理、终端拉起分支。

```bash
python -m unittest discover -s tests -v
```
