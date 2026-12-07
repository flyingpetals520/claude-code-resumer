"""Tests for the session indexer (parsing, indexing, search)."""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

SESSION_ID = "11111111-2222-3333-4444-555555555555"


def write_jsonl(path: Path, records):
    with open(path, "w", encoding="utf-8") as f:
        for record in records:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")


def user_record(text, ts="2026-11-20T10:00:00.000Z", cwd="F:\\demo"):
    return {
        "type": "user",
        "sessionId": SESSION_ID,
        "cwd": cwd,
        "timestamp": ts,
        "isMeta": False,
        "message": {"role": "user", "content": text},
    }


def assistant_record(blocks, ts="2026-11-20T10:00:05.000Z", cwd="F:\\demo",
                     model="claude-test", session_id=SESSION_ID):
    return {
        "type": "assistant",
        "sessionId": session_id,
        "cwd": cwd,
        "timestamp": ts,
        "isMeta": False,
        "message": {"role": "assistant", "model": model, "content": blocks},
    }


class IndexerTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.projects = self.root / "projects"
        self.projects.mkdir()
        self.project_dir = self.projects / "F--demo"
        self.project_dir.mkdir()
        self.db_path = self.root / "index.db"
        self.trash = self.root / "trash"
        self.session_file = self.project_dir / f"{SESSION_ID}.jsonl"
        self._dbs = []

    def tearDown(self):
        for db in self._dbs:
            db.close()
        self.tmp.cleanup()

    def _parse(self):
        import indexer
        return indexer.parse_session_file(self.session_file, "F--demo")

    def _db(self):
        import indexer
        db = indexer.connect(self.db_path)
        self._dbs.append(db)
        return db


class ParseMetadataTests(IndexerTestCase):
    def test_parses_core_metadata_from_session_file(self):
        write_jsonl(self.session_file, [
            {"type": "ai-title", "aiTitle": "字体安装", "sessionId": SESSION_ID},
            user_record("帮我安装字体并重新编译 PDF"),
            assistant_record([{"type": "text", "text": "好的，我来处理。"}]),
            {"type": "ai-title", "aiTitle": "Noto CJK 字体安装", "sessionId": SESSION_ID},
        ])

        parsed = self._parse()

        self.assertEqual(parsed.session_id, SESSION_ID)
        self.assertEqual(parsed.cwd_initial, "F:\\demo")
        self.assertEqual(parsed.cwd_last, "F:\\demo")
        self.assertEqual(parsed.title, "Noto CJK 字体安装")
        self.assertEqual(parsed.title_source, "ai")
        self.assertEqual(parsed.first_prompt, "帮我安装字体并重新编译 PDF")
        self.assertEqual(parsed.user_msgs, 1)
        self.assertEqual(parsed.assistant_msgs, 1)
        self.assertEqual(parsed.model, "claude-test")
        self.assertEqual(parsed.created_at, "2026-11-20T10:00:00.000Z")
        self.assertEqual(parsed.updated_at, "2026-11-20T10:00:05.000Z")
        self.assertFalse(parsed.is_empty)
        self.assertEqual(parsed.bad_lines, 0)
        self.assertGreater(parsed.file_size, 0)

    def test_tracks_initial_and_last_cwd_separately(self):
        write_jsonl(self.session_file, [
            user_record("从 F:\\start 开始", cwd="F:\\start"),
            assistant_record([{"type": "text", "text": "好"}], cwd="F:\\start"),
            user_record("切换目录", cwd="F:\\other",
                        ts="2026-11-20T10:01:00.000Z"),
            assistant_record([{"type": "text", "text": "已切换"}],
                             cwd="F:\\other",
                             ts="2026-11-20T10:01:05.000Z"),
        ])

        parsed = self._parse()

        self.assertEqual(parsed.cwd_initial, "F:\\start")
        self.assertEqual(parsed.cwd_last, "F:\\other")


class NormalizationTests(IndexerTestCase):
    def test_normalizes_message_blocks_in_order_and_skips_meta(self):
        import base64

        png_bytes = b"\x89PNG\r\n\x1a\nfake"
        png_b64 = base64.b64encode(png_bytes).decode()
        write_jsonl(self.session_file, [
            user_record("/help"),
            user_record("看看这个截图"),
            assistant_record([
                {"type": "thinking", "thinking": "内部推理"},
                {"type": "text", "text": "我看到了"},
                {"type": "tool_use", "id": "tu1", "name": "Read",
                 "input": {"file_path": "a.txt"}},
            ]),
            {
                "type": "user", "sessionId": SESSION_ID, "cwd": "F:\\demo",
                "timestamp": "2026-11-20T10:00:09.000Z", "isMeta": False,
                "message": {"role": "user", "content": [{
                    "type": "tool_result", "tool_use_id": "tu1",
                    "is_error": False, "content": "hello world",
                }]},
            },
            {
                "type": "user", "sessionId": SESSION_ID, "cwd": "F:\\demo",
                "timestamp": "2026-11-20T10:00:10.000Z", "isMeta": False,
                "message": {"role": "user", "content": [
                    {"type": "text", "text": "这是图片"},
                    {"type": "image", "source": {
                        "type": "base64", "media_type": "image/png",
                        "data": png_b64,
                    }},
                ]},
            },
            {
                "type": "user", "sessionId": SESSION_ID, "cwd": "F:\\demo",
                "timestamp": "2026-11-20T10:00:11.000Z", "isMeta": True,
                "message": {"role": "user", "content": "meta 内容不应出现"},
            },
        ])

        parsed = self._parse()

        kinds = [(m["role"], m["kind"]) for m in parsed.messages]
        self.assertEqual(kinds, [
            ("user", "text"),          # /help 命令保留在转录中
            ("user", "text"),
            ("assistant", "thinking"),
            ("assistant", "text"),
            ("assistant", "tool_use"),
            ("user", "tool_result"),
            ("user", "text"),
            ("user", "image"),
        ])
        self.assertEqual([m["ordinal"] for m in parsed.messages], list(range(8)))
        self.assertEqual(parsed.first_prompt, "看看这个截图")
        self.assertEqual(parsed.user_msgs, 4)
        self.assertEqual(parsed.assistant_msgs, 1)

        tool_use = parsed.messages[4]
        self.assertEqual(tool_use["tool_name"], "Read")
        self.assertIn("a.txt", tool_use["text"])

        tool_result = parsed.messages[5]
        self.assertEqual(tool_result["text"], "hello world")
        self.assertEqual(tool_result["meta"]["is_error"], False)

        self.assertTrue(parsed.has_images)
        self.assertEqual(len(parsed.images), 1)
        self.assertEqual(parsed.images[0]["ordinal"], 7)
        self.assertEqual(parsed.images[0]["media_type"], "image/png")
        self.assertEqual(parsed.images[0]["data"], png_bytes)


class SearchAndReadTests(IndexerTestCase):
    def _index(self):
        import indexer
        db = self._db()
        indexer.scan(db, self.projects)
        return db

    def test_chinese_full_text_search_returns_snippets(self):
        write_jsonl(self.session_file, [
            user_record("帮我安装 Noto 思源字体"),
            assistant_record([{"type": "text", "text": "字体已经安装完成"}]),
        ])
        db = self._index()

        import indexer
        results = indexer.search(db, "字体")

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["sessionId"], SESSION_ID)
        self.assertEqual(results[0]["cwd"], "F:\\demo")
        self.assertEqual(results[0]["cwdLast"], "F:\\demo")
        self.assertGreaterEqual(results[0]["matchCount"], 2)
        snippets = " ".join(hit["snippet"] for hit in results[0]["hits"])
        self.assertIn("<mark>字体</mark>", snippets)
        self.assertIsInstance(results[0]["hits"][0]["ordinal"], int)

    def test_short_query_falls_back_to_like(self):
        write_jsonl(self.session_file, [user_record("我要设置 AI 参数")])
        db = self._index()

        import indexer
        results = indexer.search(db, "AI")

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["sessionId"], SESSION_ID)

    def test_special_characters_are_escaped_in_like_fallback(self):
        write_jsonl(self.session_file, [
            user_record("进度 100% 完成"),
        ])
        db = self._index()

        import indexer
        self.assertEqual(len(indexer.search(db, "%")), 1)
        self.assertEqual(indexer.search(db, "_"), [])

    def test_get_session_paginates_messages(self):
        blocks = [{"type": "text", "text": f"回复 {i}"} for i in range(5)]
        write_jsonl(self.session_file, [
            user_record("问题"),
            assistant_record(blocks),
        ])
        db = self._index()

        import indexer
        page = indexer.get_session(db, SESSION_ID, offset=1, limit=2)

        self.assertEqual(page["total"], 6)
        self.assertEqual([m["ordinal"] for m in page["messages"]], [1, 2])
        self.assertEqual(page["messages"][0]["role"], "assistant")
        self.assertEqual(page["session"]["cwdInitial"], "F:\\demo")
        self.assertEqual(page["session"]["cwdLast"], "F:\\demo")
        self.assertIsNone(indexer.get_session(db, "missing", 0, 10))

    def test_delete_moves_session_file_to_trash_and_removes_index(self):
        write_jsonl(self.session_file, [user_record("要被删除的会话")])
        db = self._index()

        import indexer
        result = indexer.delete_session(db, SESSION_ID, self.trash)

        self.assertFalse(self.session_file.exists())
        moved = Path(result["trashedTo"])
        self.assertTrue(moved.exists())
        self.assertIn(SESSION_ID, moved.name)
        self.assertEqual(indexer.get_tree(db)["stats"]["sessions"], 0)
        self.assertIsNone(indexer.get_session(db, SESSION_ID, 0, 10))


class ScanTests(IndexerTestCase):
    def test_scan_indexes_sessions_and_only_reparses_changed_files(self):
        import indexer

        write_jsonl(self.session_file, [
            user_record("第一版问题"),
            assistant_record([{"type": "text", "text": "回答一"}]),
        ])
        db = self._db()

        stats1 = indexer.scan(db, self.projects)
        self.assertEqual(stats1["updated"], 1)
        self.assertEqual(stats1["skipped"], 0)
        self.assertEqual(stats1["errors"], 0)

        tree = indexer.get_tree(db)
        self.assertEqual(tree["stats"]["sessions"], 1)
        self.assertEqual(len(tree["folders"]), 1)
        folder = tree["folders"][0]
        self.assertEqual(folder["path"], "F:\\demo")
        self.assertEqual(folder["sessions"][0]["title"], "第一版问题")
        self.assertEqual(folder["sessions"][0]["titleSource"], "first_prompt")
        self.assertEqual(folder["sessions"][0]["cwd"], "F:\\demo")
        self.assertEqual(folder["sessions"][0]["cwdInitial"], "F:\\demo")
        self.assertEqual(folder["sessions"][0]["cwdLast"], "F:\\demo")
        self.assertEqual(folder["sessions"][0]["projectDir"], "F--demo")
        self.assertEqual(folder["sessions"][0]["messageCount"], 2)

        stats2 = indexer.scan(db, self.projects)
        self.assertEqual(stats2["updated"], 0)
        self.assertEqual(stats2["skipped"], 1)

        write_jsonl(self.session_file, [
            {"type": "ai-title", "aiTitle": "第二版标题", "sessionId": SESSION_ID},
            user_record("第一版问题"),
            assistant_record([{"type": "text", "text": "回答一"}]),
            user_record("追加的问题", ts="2026-11-20T11:00:00.000Z"),
        ])
        future = time.time() + 10
        os.utime(self.session_file, (future, future))

        stats3 = indexer.scan(db, self.projects)
        self.assertEqual(stats3["updated"], 1)
        self.assertEqual(stats3["skipped"], 0)

        tree = indexer.get_tree(db)
        session = tree["folders"][0]["sessions"][0]
        self.assertEqual(session["title"], "第二版标题")
        self.assertEqual(session["titleSource"], "ai")
        self.assertEqual(session["userMsgs"], 2)

    def test_tree_groups_by_initial_cwd_and_exposes_last_cwd(self):
        import indexer

        write_jsonl(self.session_file, [
            user_record("从 start 开始", cwd="F:\\start"),
            assistant_record([{"type": "text", "text": "好"}], cwd="F:\\start"),
            user_record("切换目录", cwd="F:\\other",
                        ts="2026-11-20T10:01:00.000Z"),
            assistant_record([{"type": "text", "text": "已切换"}],
                             cwd="F:\\other",
                             ts="2026-11-20T10:01:05.000Z"),
        ])
        db = self._db()
        indexer.scan(db, self.projects)

        tree = indexer.get_tree(db)

        self.assertEqual(len(tree["folders"]), 1)
        folder = tree["folders"][0]
        self.assertEqual(folder["path"], "F:\\start")
        session = folder["sessions"][0]
        self.assertEqual(session["cwdInitial"], "F:\\start")
        self.assertEqual(session["cwdLast"], "F:\\other")

    def test_scan_removes_sessions_whose_files_disappeared(self):
        import indexer

        write_jsonl(self.session_file, [user_record("问题")])
        db = self._db()
        indexer.scan(db, self.projects)
        self.assertEqual(indexer.get_tree(db)["stats"]["sessions"], 1)

        self.session_file.unlink()
        stats = indexer.scan(db, self.projects)
        self.assertEqual(stats["removed"], 1)
        self.assertEqual(indexer.get_tree(db)["stats"]["sessions"], 0)


class FallbackTests(IndexerTestCase):
    def test_empty_session_is_kept_and_marked_empty(self):
        write_jsonl(self.session_file, [
            {"type": "last-prompt", "leafUuid": "x", "sessionId": SESSION_ID},
            {"type": "attachment", "sessionId": SESSION_ID,
             "attachment": {"type": "hook_success", "content": ""}},
        ])

        parsed = self._parse()

        self.assertTrue(parsed.is_empty)
        self.assertEqual(parsed.title_source, "fallback")
        self.assertEqual(parsed.title, SESSION_ID[:8])

    def test_cwd_falls_back_to_history_map(self):
        write_jsonl(self.session_file, [{
            "type": "user", "sessionId": SESSION_ID,
            "timestamp": "2026-11-20T10:00:00.000Z",
            "message": {"role": "user", "content": "没有 cwd 字段"},
        }])

        import indexer
        parsed = indexer.parse_session_file(
            self.session_file, "F--demo", {SESSION_ID: "E:\\real\\folder"})

        self.assertEqual(parsed.cwd_initial, "E:\\real\\folder")
        self.assertEqual(parsed.cwd_last, "E:\\real\\folder")


if __name__ == "__main__":
    unittest.main()
