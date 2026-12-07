"""Local web server for browsing Claude Code sessions."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import indexer

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

DEFAULT_PROJECTS_DIR = Path.home() / ".claude" / "projects"
DEFAULT_HISTORY_PATH = Path.home() / ".claude" / "history.jsonl"

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}

# Windows process creation flags (constants are absent on other platforms).
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200

# Environment markers inherited when this server itself runs inside a Claude
# Code session. Passing them on makes the launched `claude --resume` treat
# itself as a nested child session and disable transcript saving.
INHERITED_SESSION_ENV = frozenset({
    "CLAUDECODE",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    "CLAUDE_CODE_RESUME_SOURCE_ALIVE",
    "CLAUDE_PID",
})


def build_launch_env(environ=None) -> dict:
    """Copy an environment dict without parent-session markers."""
    source = os.environ if environ is None else environ
    return {
        key: value for key, value in source.items()
        if key.upper() not in INHERITED_SESSION_ENV
    }


def build_resume_command(cwd: str, session_id: str,
                         full_permission: bool = False) -> str:
    prefix = "cd /d " if os.name == "nt" else "cd "
    command = f'{prefix}"{cwd}" && claude --resume {session_id}'
    if full_permission:
        command += " --dangerously-skip-permissions"
    return command


def launch_resume_terminal(cwd: str, session_id: str,
                           full_permission: bool = False) -> tuple[str, str]:
    """Open a terminal resuming the session. Returns (method, copy_command).

    Methods: "wt" (Windows Terminal), "cmd" (cmd.exe fallback),
    or "copy" when the caller should copy the command manually.
    """
    command = build_resume_command(cwd, session_id, full_permission)
    if os.name != "nt":
        return "copy", command

    resume_args = f"claude --resume {session_id}"
    if full_permission:
        resume_args += " --dangerously-skip-permissions"
    launch_env = build_launch_env()
    try:
        subprocess.Popen(
            ["wt.exe", "-d", cwd, "cmd", "/k", resume_args],
            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
            env=launch_env,
        )
        return "wt", command
    except OSError:
        try:
            subprocess.Popen(f'start "" cmd /k "{command}"', shell=True,
                             env=launch_env)
            return "cmd", command
        except OSError:
            return "copy", command


class AppState:
    def __init__(self, projects_dir, db_path, history_path, trash_dir):
        self.projects_dir = Path(projects_dir)
        self.db_path = Path(db_path)
        self.history_path = Path(history_path) if history_path else None
        self.trash_dir = Path(trash_dir)
        self.scan_lock = threading.Lock()
        self.status_lock = threading.Lock()
        self.status = {
            "scanning": False,
            "total": 0,
            "done": 0,
            "errors": 0,
            "lastScan": None,
            "lastStats": None,
            "error": None,
        }

    def connection(self):
        return indexer.connect(self.db_path)

    def _set_status(self, **changes):
        with self.status_lock:
            self.status.update(changes)

    def snapshot(self):
        with self.status_lock:
            return dict(self.status)

    def start_scan(self) -> bool:
        if not self.scan_lock.acquire(blocking=False):
            return False
        threading.Thread(target=self._scan, daemon=True).start()
        return True

    def _scan(self):
        db = None
        try:
            self._set_status(scanning=True, total=0, done=0, errors=0, error=None)
            db = self.connection()

            def progress(done, total, _title):
                self._set_status(done=done, total=total)

            stats = indexer.scan(
                db, self.projects_dir, self.history_path, progress
            )
            self._set_status(
                scanning=False,
                lastStats=stats,
                lastScan=time.time(),
                errors=stats["errors"],
            )
        except Exception as exc:  # keep the server alive on indexing failures
            self._set_status(scanning=False, error=str(exc))
            print(f"[index] failed: {exc}", file=sys.stderr)
        finally:
            if db is not None:
                db.close()
            self.scan_lock.release()


class RequestHandler(BaseHTTPRequestHandler):
    state: AppState = None  # set by create_server
    server_version = "ClaudeSessionViz/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[http] " + (fmt % args) + "\n")

    # ---------- helpers ----------

    def _send_bytes(self, status, body: bytes, content_type: str):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _error(self, status, message: str):
        self._send_json(status, {"ok": False, "error": message})

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            value = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
        return value if isinstance(value, dict) else None

    def _with_db(self, fn):
        db = self.state.connection()
        try:
            return fn(db)
        finally:
            db.close()

    def _origin_allowed(self):
        """Reject browser POSTs from other origins (CSRF protection)."""
        origin = self.headers.get("Origin")
        if not origin:
            return True
        host = self.headers.get("Host") or ""
        if not host:
            return False
        return origin in (f"http://{host}", f"https://{host}")

    def _serve_static(self, url_path: str):
        if url_path == "/":
            candidate = STATIC_DIR / "index.html"
        else:
            candidate = (STATIC_DIR / url_path.lstrip("/")).resolve()
            static_root = STATIC_DIR.resolve()
            if not candidate.is_relative_to(static_root):
                self._error(404, "Not found")
                return
        if not candidate.is_file():
            self._error(404, "Not found")
            return
        body = candidate.read_bytes()
        self._send_bytes(200, body,
                         CONTENT_TYPES.get(candidate.suffix.lower(),
                                           "application/octet-stream"))

    # ---------- GET ----------

    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            if path == "/api/status":
                self._send_json(200, self.state.snapshot())
                return
            if path == "/api/tree":
                tree = self._with_db(lambda db: indexer.get_tree(db))
                tree["scanning"] = self.state.snapshot()["scanning"]
                self._send_json(200, tree)
                return
            if path == "/api/search":
                term = (query.get("q") or [""])[0].strip()
                if not term:
                    self._error(400, "缺少搜索关键词 q")
                    return
                results = self._with_db(lambda db: indexer.search(db, term))
                self._send_json(200, {"q": term, "results": results})
                return

            match = re.fullmatch(r"/api/image/([^/]+)/(\d+)", path)
            if match:
                session_id = unquote(match.group(1))
                ordinal = int(match.group(2))
                if not SESSION_ID_RE.fullmatch(session_id):
                    self._error(400, "非法 sessionId")
                    return

                def fetch_image(db):
                    return db.execute(
                        "SELECT media_type, data FROM images "
                        "WHERE session_id=? AND ordinal=?",
                        (session_id, ordinal),
                    ).fetchone()

                row = self._with_db(fetch_image)
                if row is None:
                    self._error(404, "图片不存在")
                    return
                self.send_response(200)
                self.send_header("Content-Type", row["media_type"])
                self.send_header("Content-Length", str(len(row["data"])))
                self.send_header("Cache-Control", "private, max-age=3600")
                self.end_headers()
                self.wfile.write(row["data"])
                return

            match = re.fullmatch(r"/api/session/([^/]+)", path)
            if match:
                session_id = unquote(match.group(1))
                if not SESSION_ID_RE.fullmatch(session_id):
                    self._error(400, "非法 sessionId")
                    return
                try:
                    offset = int((query.get("offset") or ["0"])[0])
                    limit = int((query.get("limit") or ["100"])[0])
                except ValueError:
                    self._error(400, "offset/limit 必须是整数")
                    return
                offset = max(0, offset)
                limit = max(1, min(limit, 500))
                page = self._with_db(
                    lambda db: indexer.get_session(db, session_id, offset, limit))
                if page is None:
                    self._error(404, "会话不存在")
                    return
                self._send_json(200, page)
                return

            if path == "/favicon.ico":
                self._send_bytes(204, b"", "image/x-icon")
                return

            if path.startswith("/api/"):
                self._error(404, "Not found")
                return
            self._serve_static(path)
        except Exception as exc:
            self._error(500, str(exc))

    # ---------- POST ----------

    def do_POST(self):
        try:
            if not self._origin_allowed():
                self._error(403, "拒绝跨站请求")
                return
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/rescan":
                started = self.state.start_scan()
                self._send_json(200, {"started": started,
                                      "scanning": self.state.snapshot()["scanning"]})
                return

            if path == "/api/resume":
                self._handle_resume()
                return

            match = re.fullmatch(r"/api/session/([^/]+)/delete", path)
            if match:
                self._handle_delete(unquote(match.group(1)))
                return

            self._error(404, "Not found")
        except Exception as exc:
            self._error(500, str(exc))

    def _handle_resume(self):
        payload = self._read_json_body()
        if payload is None:
            self._error(400, "请求体必须是 JSON 对象")
            return
        session_id = str(payload.get("sessionId") or "")
        if not SESSION_ID_RE.fullmatch(session_id):
            self._error(400, "非法 sessionId")
            return

        def lookup(db):
            return db.execute(
                "SELECT cwd_initial, cwd_last, project_dir FROM sessions "
                "WHERE session_id=?",
                (session_id,),
            ).fetchone()

        row = self._with_db(lookup)
        if row is None:
            self._error(404, "会话不存在")
            return

        cwd = row["cwd_initial"] or row["cwd_last"] or row["project_dir"]
        full_permission = bool(payload.get("fullPermission"))
        command = build_resume_command(cwd, session_id, full_permission)

        if payload.get("dryRun"):
            self._send_json(200, {"ok": True, "method": "dry-run",
                                  "command": command})
            return
        if not cwd or not os.path.isdir(cwd):
            self._send_json(200, {
                "ok": False, "method": "none", "command": command,
                "error": "会话所在目录不存在，已复制命令",
            })
            return

        method, command = launch_resume_terminal(cwd, session_id,
                                                 full_permission)
        self._send_json(200, {"ok": method != "copy", "method": method,
                              "command": command})

    def _handle_delete(self, session_id: str):
        if not SESSION_ID_RE.fullmatch(session_id):
            self._error(400, "非法 sessionId")
            return
        try:
            result = self._with_db(
                lambda db: indexer.delete_session(
                    db, session_id, self.state.trash_dir))
        except OSError as exc:
            self._send_json(409, {
                "ok": False,
                "error": f"无法移动会话文件（可能正在使用中）：{exc}",
            })
            return
        if result is None:
            self._error(404, "会话不存在")
            return
        self._send_json(200, {"ok": True, **result})


def create_server(host: str, port: int, state: AppState) -> ThreadingHTTPServer:
    class BoundHandler(RequestHandler):
        pass

    BoundHandler.state = state
    return ThreadingHTTPServer((host, port), BoundHandler)


def _bind_server(state: AppState, preferred_port: int) -> ThreadingHTTPServer:
    last_error = None
    for port in range(preferred_port, preferred_port + 35):
        try:
            return create_server("127.0.0.1", port, state)
        except OSError as exc:
            last_error = exc
    raise last_error


def main(argv=None):
    parser = argparse.ArgumentParser(description="Claude session visualizer")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--projects-dir", default=str(DEFAULT_PROJECTS_DIR))
    parser.add_argument("--history", default=str(DEFAULT_HISTORY_PATH))
    parser.add_argument("--db", default=str(BASE_DIR / "data" / "index.db"))
    parser.add_argument("--trash", default=str(BASE_DIR / "trash"))
    args = parser.parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    state = AppState(args.projects_dir, args.db, args.history, args.trash)
    state.start_scan()
    httpd = _bind_server(state, args.port)
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    print(f"Claude Session Visualizer running at {url}")
    print(f"   projects: {state.projects_dir}")
    print(f"   index:    {state.db_path}")
    print("   Ctrl+C to stop")

    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        print("stopped")


if __name__ == "__main__":
    main()
