"""HTTP API tests: run a real server on an ephemeral port."""

import base64
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import indexer
import server

SESSION_ID = "abcdef00-1111-2222-3333-444444444444"
PNG_BYTES = b"\x89PNG\r\n\x1a\nfake-image"


def write_jsonl(path: Path, records):
    with open(path, "w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.projects = self.root / "projects"
        project_dir = self.projects / "F--demo"
        project_dir.mkdir(parents=True)
        self.session_file = project_dir / f"{SESSION_ID}.jsonl"
        write_jsonl(self.session_file, [
            {"type": "ai-title", "aiTitle": "测试会话", "sessionId": SESSION_ID},
            {
                "type": "user", "sessionId": SESSION_ID, "cwd": "F:\\demo",
                "timestamp": "2026-11-20T10:00:00.000Z", "isMeta": False,
                "message": {"role": "user", "content": [
                    {"type": "text", "text": "帮我安装字体"},
                    {"type": "image", "source": {
                        "type": "base64", "media_type": "image/png",
                        "data": base64.b64encode(PNG_BYTES).decode(),
                    }},
                ]},
            },
            {
                "type": "assistant", "sessionId": SESSION_ID, "cwd": "F:\\demo\\sub",
                "timestamp": "2026-11-20T10:00:05.000Z", "isMeta": False,
                "message": {"role": "assistant", "model": "claude-test",
                            "content": [{"type": "text", "text": "好的，字体已安装"}]},
            },
        ])
        self.db_path = self.root / "index.db"
        db = indexer.connect(self.db_path)
        indexer.scan(db, self.projects)
        db.close()

        self.trash = self.root / "trash"
        self.state = server.AppState(
            projects_dir=self.projects,
            db_path=self.db_path,
            history_path=self.root / "history.jsonl",
            trash_dir=self.trash,
        )
        self.httpd = server.create_server("127.0.0.1", 0, self.state)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def get_json(self, path):
        url = f"http://127.0.0.1:{self.port}{path}"
        with urllib.request.urlopen(url, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))

    def post_json(self, path, payload=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(payload or {}).encode("utf-8")
        request = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))


class TreeApiTests(ApiTestCase):
    def test_tree_returns_folders_and_sessions(self):
        tree = self.get_json("/api/tree")
        self.assertEqual(tree["stats"]["sessions"], 1)
        self.assertEqual(tree["folders"][0]["path"], "F:\\demo")
        session = tree["folders"][0]["sessions"][0]
        self.assertEqual(session["id"], SESSION_ID)
        self.assertEqual(session["title"], "测试会话")
        self.assertEqual(session["cwdInitial"], "F:\\demo")
        self.assertEqual(session["cwdLast"], "F:\\demo\\sub")

    def test_unknown_session_returns_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get_json("/api/session/does-not-exist")
        self.assertEqual(ctx.exception.code, 404)


class SessionApiTests(ApiTestCase):
    def test_session_messages_paginate(self):
        page = self.get_json(f"/api/session/{SESSION_ID}?offset=0&limit=2")
        self.assertEqual(page["total"], 3)
        self.assertEqual(len(page["messages"]), 2)
        self.assertEqual(page["messages"][0]["kind"], "text")
        self.assertEqual(page["messages"][1]["kind"], "image")

    def test_image_endpoint_returns_bytes(self):
        url = f"http://127.0.0.1:{self.port}/api/image/{SESSION_ID}/1"
        with urllib.request.urlopen(url, timeout=10) as response:
            self.assertEqual(response.headers["Content-Type"], "image/png")
            self.assertEqual(response.read(), PNG_BYTES)

    def test_search_finds_chinese_text(self):
        results = self.get_json("/api/search?q=%E5%AD%97%E4%BD%93")
        self.assertEqual(len(results["results"]), 1)
        self.assertEqual(results["results"][0]["sessionId"], SESSION_ID)

    def test_search_without_query_returns_400(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.get_json("/api/search")
        self.assertEqual(ctx.exception.code, 400)


class ActionApiTests(ApiTestCase):
    def test_resume_dry_run_returns_command_without_launching(self):
        result = self.post_json("/api/resume",
                                {"sessionId": SESSION_ID, "dryRun": True})
        self.assertTrue(result["ok"])
        self.assertEqual(result["method"], "dry-run")
        self.assertIn("claude --resume " + SESSION_ID, result["command"])
        self.assertNotIn("--dangerously-skip-permissions", result["command"])
        # Resume must use the initial cwd, not the model's later cwd.
        self.assertIn('"F:\\demo"', result["command"])
        self.assertNotIn('"F:\\demo\\sub"', result["command"])

    def test_resume_dry_run_full_permission_is_opt_in(self):
        result = self.post_json("/api/resume", {
            "sessionId": SESSION_ID,
            "dryRun": True,
            "fullPermission": True,
        })
        self.assertTrue(result["ok"])
        self.assertEqual(result["method"], "dry-run")
        self.assertIn("--dangerously-skip-permissions", result["command"])
        self.assertIn('"F:\\demo"', result["command"])

    def test_resume_unknown_session_returns_404(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post_json("/api/resume", {"sessionId": "nope", "dryRun": True})
        self.assertEqual(ctx.exception.code, 404)

    def test_delete_moves_file_and_removes_session(self):
        result = self.post_json(f"/api/session/{SESSION_ID}/delete")
        self.assertTrue(result["ok"])
        self.assertFalse(self.session_file.exists())
        self.assertTrue(Path(result["trashedTo"]).exists())
        tree = self.get_json("/api/tree")
        self.assertEqual(tree["stats"]["sessions"], 0)

    def test_status_reports_idle_state(self):
        status = self.get_json("/api/status")
        self.assertIn("scanning", status)
        self.assertFalse(status["scanning"])

    def test_cross_origin_post_is_rejected(self):
        url = f"http://127.0.0.1:{self.port}/api/session/{SESSION_ID}/delete"
        request = urllib.request.Request(
            url, data=b"{}", method="POST",
            headers={
                "Content-Type": "application/json",
                "Origin": "https://evil.example",
            },
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(ctx.exception.code, 403)
        self.assertTrue(self.session_file.exists())


class LaunchTerminalTests(unittest.TestCase):
    def test_build_resume_command_default_and_full(self):
        default = server.build_resume_command(r"F:\demo", "sid-123")
        full = server.build_resume_command(r"F:\demo", "sid-123",
                                           full_permission=True)
        self.assertNotIn("--dangerously-skip-permissions", default)
        self.assertIn("--dangerously-skip-permissions", full)

    def test_non_windows_returns_copy_without_spawning(self):
        from unittest import mock
        with mock.patch("server.os.name", "posix"), \
                mock.patch("server.subprocess.Popen") as popen:
            method, command = server.launch_resume_terminal("/home/me/project", "sid-123")
        self.assertEqual(method, "copy")
        self.assertIn("claude --resume sid-123", command)
        self.assertNotIn("--dangerously-skip-permissions", command)
        self.assertFalse(command.startswith("cd /d"))
        popen.assert_not_called()

    def test_non_windows_full_permission_adds_flag(self):
        from unittest import mock
        with mock.patch("server.os.name", "posix"), \
                mock.patch("server.subprocess.Popen") as popen:
            method, command = server.launch_resume_terminal(
                "/home/me/project", "sid-123", full_permission=True)
        self.assertEqual(method, "copy")
        self.assertIn("--dangerously-skip-permissions", command)
        popen.assert_not_called()

    def test_windows_prefers_windows_terminal(self):
        from unittest import mock
        with mock.patch("server.os.name", "nt"), \
                mock.patch("server.subprocess.Popen") as popen:
            method, command = server.launch_resume_terminal(r"F:\demo", "sid-123")
        self.assertEqual(method, "wt")
        args, kwargs = popen.call_args
        self.assertEqual(args[0][0], "wt.exe")
        self.assertIn("sid-123", " ".join(args[0]))
        self.assertNotIn("--dangerously-skip-permissions", " ".join(args[0]))
        self.assertNotIn("CLAUDE_CODE_CHILD_SESSION", kwargs["env"])

    def test_windows_prefers_windows_terminal_full_permission(self):
        from unittest import mock
        with mock.patch("server.os.name", "nt"), \
                mock.patch("server.subprocess.Popen") as popen:
            method, command = server.launch_resume_terminal(
                r"F:\demo", "sid-123", full_permission=True)
        self.assertEqual(method, "wt")
        args, kwargs = popen.call_args
        self.assertIn("--dangerously-skip-permissions", " ".join(args[0]))

    def test_windows_falls_back_to_cmd_when_wt_missing(self):
        from unittest import mock
        calls = []

        def fake_popen(cmd, **kwargs):
            calls.append(cmd)
            if len(calls) == 1:
                raise FileNotFoundError("wt.exe")
            return object()

        with mock.patch("server.os.name", "nt"), \
                mock.patch("server.subprocess.Popen", side_effect=fake_popen):
            method, command = server.launch_resume_terminal(r"F:\demo", "sid-123")

        self.assertEqual(method, "cmd")
        self.assertEqual(len(calls), 2)
        self.assertIn("claude --resume sid-123", command)
        self.assertNotIn("--dangerously-skip-permissions", command)


class LaunchEnvTests(unittest.TestCase):
    def test_launch_env_strips_inherited_session_markers(self):
        source = {
            "PATH": r"C:\Windows",
            "CLAUDE_CODE_CHILD_SESSION": "1",
            "CLAUDECODE": "1",
            "CLAUDE_CODE_SESSION_ID": "parent-session",
            "CLAUDE_CODE_ENTRYPOINT": "sdk-cli",
            "CLAUDE_CODE_MESSAGING_SOCKET": "socket",
            "CLAUDE_CODE_MESSAGING_TOKEN": "token",
            "CLAUDE_CODE_SESSION_ATTENDED": "1",
            "CLAUDE_PID": "1234",
            "CLAUDE_CODE_EFFORT_LEVEL": "high",
        }

        cleaned = server.build_launch_env(source)

        for marker in (
            "CLAUDE_CODE_CHILD_SESSION",
            "CLAUDECODE",
            "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_CODE_ENTRYPOINT",
            "CLAUDE_CODE_MESSAGING_SOCKET",
            "CLAUDE_CODE_MESSAGING_TOKEN",
            "CLAUDE_CODE_SESSION_ATTENDED",
            "CLAUDE_PID",
        ):
            self.assertNotIn(marker, cleaned)
        self.assertEqual(cleaned["PATH"], r"C:\Windows")
        self.assertEqual(cleaned["CLAUDE_CODE_EFFORT_LEVEL"], "high")

    def test_launch_env_strips_markers_case_insensitively(self):
        cleaned = server.build_launch_env({"claude_code_child_session": "1", "Path": "x"})
        self.assertNotIn("claude_code_child_session", cleaned)
        self.assertEqual(cleaned["Path"], "x")


if __name__ == "__main__":
    unittest.main()
