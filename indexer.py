"""Scan, parse and index Claude Code session transcripts into SQLite."""

from __future__ import annotations

import base64
import binascii
import html
import json
import shutil
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

MAX_IMAGE_BYTES = 5 * 1024 * 1024

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(
  session_id      TEXT PRIMARY KEY,
  project_dir     TEXT NOT NULL,
  cwd_initial     TEXT,
  cwd_last        TEXT,
  title           TEXT NOT NULL,
  title_source    TEXT NOT NULL,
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

CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at);

CREATE TABLE IF NOT EXISTS messages(
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id  TEXT NOT NULL,
  ordinal     INTEGER NOT NULL,
  role        TEXT NOT NULL,
  kind        TEXT NOT NULL,
  ts          TEXT,
  model       TEXT,
  tool_name   TEXT,
  text        TEXT,
  meta_json   TEXT,
  UNIQUE(session_id, ordinal)
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, ordinal);

CREATE TABLE IF NOT EXISTS images(
  session_id  TEXT NOT NULL,
  ordinal     INTEGER NOT NULL,
  media_type  TEXT NOT NULL,
  data        BLOB NOT NULL,
  PRIMARY KEY(session_id, ordinal)
);
"""

SEARCHABLE_KINDS = ("text", "tool_use", "tool_result")


def _create_schema(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)
    columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
    if ("message_count" not in columns
            or "cwd_initial" not in columns
            or "cwd_last" not in columns):
        # The index is disposable: rebuild the tables when the schema evolves.
        db.executescript(
            "DROP TABLE IF EXISTS messages_fts;"
            "DROP TABLE IF EXISTS messages;"
            "DROP TABLE IF EXISTS images;"
            "DROP TABLE IF EXISTS sessions;"
        )
        db.executescript(SCHEMA)
    try:
        db.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5("
            "session_id UNINDEXED, ordinal UNINDEXED, text, tokenize='trigram')"
        )
        db.commit()
    except sqlite3.OperationalError:
        # Older SQLite builds without the trigram tokenizer.
        db.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5("
            "session_id UNINDEXED, ordinal UNINDEXED, text)"
        )
        db.commit()


def connect(db_path) -> sqlite3.Connection:
    if str(db_path) != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(db_path), timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    _create_schema(db)
    return db


def load_history(history_path) -> dict:
    """Map sessionId -> real project path using ~/.claude/history.jsonl."""
    mapping = {}
    path = Path(history_path)
    if not path.exists():
        return mapping
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    record = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                sid = record.get("sessionId")
                project = record.get("project")
                if sid and project:
                    mapping[sid] = project
    except OSError:
        pass
    return mapping


def _delete_session_rows(db, session_id: str) -> None:
    db.execute("DELETE FROM messages WHERE session_id=?", (session_id,))
    db.execute("DELETE FROM images WHERE session_id=?", (session_id,))
    db.execute("DELETE FROM messages_fts WHERE session_id=?", (session_id,))
    db.execute("DELETE FROM sessions WHERE session_id=?", (session_id,))


def _store_session(db, parsed: ParsedSession, file_path: str) -> None:
    _delete_session_rows(db, parsed.session_id)
    db.execute(
        """INSERT INTO sessions(
            session_id, project_dir, cwd_initial, cwd_last, title, title_source,
            first_prompt, created_at, updated_at, file_path, file_size, file_mtime,
            user_msgs, assistant_msgs, message_count, has_images, model,
            is_empty, bad_lines, indexed_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            parsed.session_id, parsed.project_dir, parsed.cwd_initial,
            parsed.cwd_last, parsed.title, parsed.title_source,
            parsed.first_prompt, parsed.created_at, parsed.updated_at,
            file_path, parsed.file_size, parsed.file_mtime,
            parsed.user_msgs, parsed.assistant_msgs, len(parsed.messages),
            int(parsed.has_images), parsed.model, int(parsed.is_empty),
            parsed.bad_lines,
            time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()),
        ),
    )
    for message in parsed.messages:
        db.execute(
            """INSERT INTO messages(
                session_id, ordinal, role, kind, ts, model, tool_name, text, meta_json)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                parsed.session_id, message["ordinal"], message["role"],
                message["kind"], message["ts"], message["model"],
                message["tool_name"], message["text"],
                json.dumps(message["meta"], ensure_ascii=False),
            ),
        )
        if message["kind"] in SEARCHABLE_KINDS and message["text"]:
            db.execute(
                "INSERT INTO messages_fts(session_id, ordinal, text) VALUES(?,?,?)",
                (parsed.session_id, message["ordinal"], message["text"]),
            )
    for image in parsed.images:
        db.execute(
            "INSERT INTO images(session_id, ordinal, media_type, data) VALUES(?,?,?,?)",
            (parsed.session_id, image["ordinal"], image["media_type"],
             sqlite3.Binary(image["data"])),
        )


def scan(db, projects_dir, history_path=None, on_progress=None) -> dict:
    """Incrementally index every session file under projects_dir."""
    started = time.time()
    stats = {"total": 0, "updated": 0, "skipped": 0, "removed": 0,
             "errors": 0, "elapsed": 0.0}
    projects_path = Path(projects_dir)
    if not projects_path.exists():
        stats["elapsed"] = round(time.time() - started, 3)
        return stats

    history_map = load_history(history_path) if history_path else {}
    files = sorted(projects_path.glob("*/*.jsonl"))
    stats["total"] = len(files)
    current_paths = set()

    existing = {}
    for row in db.execute("SELECT session_id, file_path, file_size, file_mtime FROM sessions"):
        existing[row["file_path"]] = row

    for done, file_path in enumerate(files, start=1):
        key = str(file_path)
        current_paths.add(key)
        try:
            stat = file_path.stat()
            previous = existing.get(key)
            if (previous is not None
                    and previous["file_size"] == stat.st_size
                    and abs((previous["file_mtime"] or 0) - stat.st_mtime) < 1e-6):
                stats["skipped"] += 1
                if on_progress:
                    on_progress(done, len(files), file_path.parent.name)
                continue

            parsed = parse_session_file(file_path, file_path.parent.name, history_map)
            with db:
                _store_session(db, parsed, key)
            stats["updated"] += 1
        except OSError:
            stats["errors"] += 1
        if on_progress:
            on_progress(done, len(files), file_path.parent.name)

    missing = [key for key in existing if key not in current_paths]
    for key in missing:
        session_id = existing[key]["session_id"]
        with db:
            _delete_session_rows(db, session_id)
        stats["removed"] += 1

    stats["elapsed"] = round(time.time() - started, 3)
    return stats


def _session_to_dict(row) -> dict:
    initial = row["cwd_initial"]
    last = row["cwd_last"] or initial
    return {
        "id": row["session_id"],
        "title": row["title"],
        "cwd": initial,
        "cwdInitial": initial,
        "cwdLast": last,
        "projectDir": row["project_dir"],
        "titleSource": row["title_source"],
        "firstPrompt": row["first_prompt"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "size": row["file_size"],
        "userMsgs": row["user_msgs"],
        "assistantMsgs": row["assistant_msgs"],
        "messageCount": row["message_count"],
        "model": row["model"],
        "hasImages": bool(row["has_images"]),
        "isEmpty": bool(row["is_empty"]),
    }


def get_tree(db) -> dict:
    rows = db.execute(
        "SELECT * FROM sessions ORDER BY COALESCE(updated_at, created_at, '') DESC"
    ).fetchall()

    folders = {}
    total_size = 0
    for row in rows:
        path = row["cwd_initial"] or row["project_dir"]
        folder = folders.get(path)
        if folder is None:
            folder = folders[path] = {
                "key": path,
                "path": path,
                "pathKnown": row["cwd_initial"] is not None,
                "lastActivity": None,
                "totalSize": 0,
                "sessions": [],
            }
        session = _session_to_dict(row)
        folder["sessions"].append(session)
        folder["totalSize"] += row["file_size"]
        total_size += row["file_size"]
        activity = row["updated_at"] or row["created_at"]
        if activity and (folder["lastActivity"] is None
                         or activity > folder["lastActivity"]):
            folder["lastActivity"] = activity

    folder_list = sorted(
        folders.values(),
        key=lambda f: f["lastActivity"] or "",
        reverse=True,
    )
    return {
        "stats": {
            "folders": len(folder_list),
            "sessions": len(rows),
            "totalSize": total_size,
        },
        "folders": folder_list,
    }


def make_snippet(text: str, query: str, radius: int = 80) -> str:
    """Return an HTML-escaped excerpt with the match wrapped in <mark>."""
    if not text:
        return ""
    idx = text.lower().find(query.lower())
    if idx < 0:
        excerpt = text[: radius * 2]
        return html.escape(excerpt) + ("…" if len(text) > radius * 2 else "")

    start = max(0, idx - radius)
    end = min(len(text), idx + len(query) + radius)
    before = text[start:idx]
    match = text[idx: idx + len(query)]
    after = text[idx + len(query): end]
    return (
        ("…" if start > 0 else "")
        + html.escape(before)
        + "<mark>" + html.escape(match) + "</mark>"
        + html.escape(after)
        + ("…" if end < len(text) else "")
    )


def search(db, query: str, per_session: int = 3, max_sessions: int = 50) -> list[dict]:
    query = (query or "").strip()
    if not query:
        return []

    rows = []
    if len(query) >= 3:
        phrase = '"' + query.replace('"', '""') + '"'
        try:
            rows = db.execute(
                "SELECT session_id, ordinal, role, text FROM messages_fts "
                "WHERE messages_fts MATCH ? LIMIT 5000",
                (phrase,),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []

    if not rows:
        escaped = (query.replace("\\", "\\\\")
                   .replace("%", "\\%")
                   .replace("_", "\\_"))
        rows = db.execute(
            "SELECT session_id, ordinal, role, text FROM messages "
            "WHERE kind IN ('text','tool_use','tool_result') "
            "AND text LIKE ? ESCAPE '\\' LIMIT 5000",
            (f"%{escaped}%",),
        ).fetchall()

    grouped: dict[str, dict] = {}
    order: list[str] = []
    for row in rows:
        sid = row["session_id"]
        entry = grouped.get(sid)
        if entry is None:
            entry = grouped[sid] = {"sessionId": sid, "matchCount": 0, "hits": []}
            order.append(sid)
        entry["matchCount"] += 1
        if len(entry["hits"]) < per_session and row["text"]:
            entry["hits"].append({
                "ordinal": row["ordinal"],
                "role": row["role"],
                "snippet": make_snippet(row["text"], query),
            })

    if not order:
        return []

    placeholders = ",".join("?" for _ in order)
    meta_rows = db.execute(
        f"SELECT session_id, title, cwd_initial, cwd_last, project_dir, updated_at "
        f"FROM sessions WHERE session_id IN ({placeholders})",
        order,
    ).fetchall()
    meta = {row["session_id"]: row for row in meta_rows}

    results = []
    for sid in order:
        row = meta.get(sid)
        if row is None:
            continue
        results.append({
            "sessionId": sid,
            "title": row["title"],
            "cwd": row["cwd_initial"],
            "cwdInitial": row["cwd_initial"],
            "cwdLast": row["cwd_last"] or row["cwd_initial"],
            "projectDir": row["project_dir"],
            "updatedAt": row["updated_at"],
            "matchCount": grouped[sid]["matchCount"],
            "hits": grouped[sid]["hits"],
        })

    results.sort(key=lambda r: r["updatedAt"] or "", reverse=True)
    return results[:max_sessions]


def get_session(db, session_id: str, offset: int = 0, limit: int = 100):
    row = db.execute(
        "SELECT * FROM sessions WHERE session_id=?", (session_id,)
    ).fetchone()
    if row is None:
        return None

    total = db.execute(
        "SELECT COUNT(*) FROM messages WHERE session_id=?", (session_id,)
    ).fetchone()[0]
    message_rows = db.execute(
        "SELECT * FROM messages WHERE session_id=? ORDER BY ordinal LIMIT ? OFFSET ?",
        (session_id, limit, offset),
    ).fetchall()
    messages = []
    for message in message_rows:
        try:
            meta = json.loads(message["meta_json"] or "{}")
        except (json.JSONDecodeError, ValueError):
            meta = {}
        messages.append({
            "ordinal": message["ordinal"],
            "role": message["role"],
            "kind": message["kind"],
            "ts": message["ts"],
            "model": message["model"],
            "toolName": message["tool_name"],
            "text": message["text"],
            "meta": meta,
        })

    return {
        "session": _session_to_dict(row),
        "total": total,
        "offset": offset,
        "limit": limit,
        "messages": messages,
    }


def delete_session(db, session_id: str, trash_dir):
    row = db.execute(
        "SELECT file_path FROM sessions WHERE session_id=?", (session_id,)
    ).fetchone()
    if row is None:
        return None

    source = Path(row["file_path"])
    trash = Path(trash_dir)
    trash.mkdir(parents=True, exist_ok=True)
    target = trash / f"{time.strftime('%Y%m%d-%H%M%S')}-{session_id}.jsonl"
    if source.exists():
        shutil.move(str(source), str(target))
    else:
        target = None

    with db:
        _delete_session_rows(db, session_id)
    return {"trashedTo": str(target) if target else None}


@dataclass
class ParsedSession:
    session_id: str
    project_dir: str
    cwd_initial: str | None
    cwd_last: str | None
    title: str
    title_source: str
    first_prompt: str | None
    created_at: str | None
    updated_at: str | None
    file_size: int
    file_mtime: float
    user_msgs: int
    assistant_msgs: int
    has_images: bool
    model: str | None
    is_empty: bool
    bad_lines: int
    messages: list[dict] = field(default_factory=list)
    images: list[dict] = field(default_factory=list)


def _text_from_content(content) -> str:
    """Return concatenated text blocks from a user-message content value."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text") or "")
        return "\n".join(parts)
    return ""


def _tool_result_text(content):
    """Return (text, image_count) for a tool_result content value."""
    if isinstance(content, str):
        return content, 0
    if not isinstance(content, list):
        return "", 0
    parts = []
    images = 0
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            parts.append(block.get("text") or "")
        elif block.get("type") == "image":
            images += 1
            parts.append("[图片]")
    return "\n".join(parts), images


def _normalize_content(content, role, ts, model, start_ordinal):
    """Flatten one message's content into rows, images and has_images flag."""
    rows = []
    images = []
    has_images = False
    ordinal = start_ordinal

    def add(kind, text="", tool_name=None, meta=None):
        nonlocal ordinal
        rows.append({
            "ordinal": ordinal,
            "role": role,
            "kind": kind,
            "ts": ts,
            "model": model,
            "tool_name": tool_name,
            "text": text,
            "meta": meta or {},
        })
        ordinal += 1
        return ordinal - 1

    if isinstance(content, str):
        if content.strip():
            add("text", content)
        return rows, images, has_images

    if not isinstance(content, list):
        return rows, images, has_images

    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text = block.get("text") or ""
            if text.strip():
                add("text", text)
        elif btype == "thinking":
            text = block.get("thinking") or block.get("text") or ""
            if text.strip():
                add("thinking", text)
        elif btype == "tool_use":
            name = block.get("name") or ""
            try:
                payload = json.dumps(block.get("input") or {}, ensure_ascii=False)
            except (TypeError, ValueError):
                payload = "{}"
            add("tool_use", f"[{name}] {payload}"[:4000], tool_name=name,
                meta={"id": block.get("id")})
        elif btype == "tool_result":
            text, nested_images = _tool_result_text(block.get("content"))
            truncated = len(text) > 4000
            add("tool_result", text[:4000], meta={
                "tool_use_id": block.get("tool_use_id"),
                "is_error": bool(block.get("is_error")),
                "truncated": truncated,
                "images": nested_images,
            })
        elif btype == "image":
            has_images = True
            source = block.get("source") or {}
            data_b64 = source.get("data") or ""
            media_type = source.get("media_type") or "image/png"
            try:
                data = base64.b64decode(data_b64, validate=False)
            except (binascii.Error, ValueError):
                data = b""
            if not data:
                add("image", "[图片为空]")
            elif len(data) > MAX_IMAGE_BYTES:
                add("image", "[图片过大已省略]")
            else:
                idx = add("image", "[图片]", meta={"image": True})
                images.append({
                    "ordinal": idx,
                    "media_type": media_type,
                    "data": data,
                })

    return rows, images, has_images


def parse_session_file(path, project_dir: str, history_map: dict | None = None) -> ParsedSession:
    path = Path(path)
    stat = path.stat()
    session_id = path.stem
    cwd_initial = None
    cwd_last = None
    last_title = None
    first_prompt = None
    created_at = None
    updated_at = None
    user_msgs = 0
    assistant_msgs = 0
    bad_lines = 0
    models: Counter = Counter()
    messages: list[dict] = []
    images: list[dict] = []
    has_images = False

    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                bad_lines += 1
                continue
            rtype = record.get("type")

            if rtype == "ai-title":
                title = (record.get("aiTitle") or "").strip()
                if title:
                    last_title = title
                continue
            if rtype not in ("user", "assistant"):
                continue
            if record.get("isMeta") or record.get("isSidechain"):
                continue

            sid = record.get("sessionId")
            if sid:
                session_id = sid
            if record.get("cwd"):
                cwd_value = record["cwd"]
                if cwd_initial is None:
                    cwd_initial = cwd_value
                cwd_last = cwd_value
            ts = record.get("timestamp")
            if ts:
                if created_at is None or ts < created_at:
                    created_at = ts
                if updated_at is None or ts > updated_at:
                    updated_at = ts

            message = record.get("message") or {}
            if rtype == "user":
                user_msgs += 1
                if first_prompt is None:
                    text = _text_from_content(message.get("content")).strip()
                    if text and not text.startswith("/"):
                        first_prompt = " ".join(text.split())[:500]
            else:
                assistant_msgs += 1
                model = message.get("model")
                if model:
                    models[model] += 1

            rows, record_images, record_has_images = _normalize_content(
                message.get("content"),
                rtype,
                ts,
                message.get("model") if rtype == "assistant" else None,
                len(messages),
            )
            messages.extend(rows)
            images.extend(record_images)
            has_images = has_images or record_has_images

    if cwd_initial is None:
        cwd_initial = cwd_last
        if cwd_initial is None and history_map:
            cwd_initial = history_map.get(session_id)
    if cwd_last is None:
        cwd_last = cwd_initial

    if last_title:
        title, title_source = last_title, "ai"
    elif first_prompt:
        title, title_source = first_prompt[:80], "first_prompt"
    else:
        title, title_source = session_id[:8], "fallback"

    return ParsedSession(
        session_id=session_id,
        project_dir=project_dir,
        cwd_initial=cwd_initial,
        cwd_last=cwd_last,
        title=title,
        title_source=title_source,
        first_prompt=first_prompt,
        created_at=created_at,
        updated_at=updated_at,
        file_size=stat.st_size,
        file_mtime=stat.st_mtime,
        user_msgs=user_msgs,
        assistant_msgs=assistant_msgs,
        has_images=has_images,
        model=models.most_common(1)[0][0] if models else None,
        is_empty=user_msgs == 0 and assistant_msgs == 0,
        bad_lines=bad_lines,
        messages=messages,
        images=images,
    )
