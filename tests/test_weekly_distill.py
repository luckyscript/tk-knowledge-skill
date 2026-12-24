from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import subprocess

from scripts.build_star_map import parse_topic
from scripts.distill import main, refresh_index_md, run_stage2_compile
from scripts.schema import CST, Document, TagRecord
from scripts.storage import KBStorage
from scripts.weekly_distill import enqueue_pending, load_pending, run_weekly_compile

TOPIC = "AI与大模型"


class WeeklyDistillTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.storage = KBStorage(self.root)
        self.now = datetime.now(CST).strftime("%Y-%m-%d")
        self.doc = Document("weibo:test", "weibo", self.now, "A new source document", "https://example.test/source")
        self.storage.upsert_documents([self.doc])
        self.topic_path = self.storage.topics_dir / "ai-llm.md"
        self.old = "# AI与大模型\n\n## 核心方法论与第一性原理\n\n### 既有观点\n\n- 必须原样保留已有的文字和引用 [2026-01-01 | weibo:older]\n"
        self.topic_path.write_text(self.old, encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def tag(self):
        self.storage.upsert_tags(
            [TagRecord(id=self.doc.id, value_score=4, topics=[TOPIC], takeaway="新观点")],
            {self.doc.id: self.doc.year_month},
        )
        return enqueue_pending(self.storage, {self.doc.id})

    def test_daily_calls_fast_only_and_durably_queues(self):
        calls = []
        def llm(_self, _system, _user, model):
            calls.append(model)
            return json.dumps([{"id": self.doc.id, "value_score": 4, "topics": [TOPIC], "takeaway": "有用的新观点"}])
        with patch("scripts.distill.StdlibLLMClient.complete", llm), patch.dict(
            "os.environ", {"TK_LLM_MODEL_FAST": "fast", "TK_LLM_MODEL_STRONG": "strong"}
        ):
            self.assertEqual(main(["--kb-dir", str(self.root), "--mode", "daily", "--limit", "60"]), 0)
        self.assertEqual(calls, ["fast"])
        self.assertEqual(load_pending(self.storage), {(TOPIC, self.doc.id)})
        self.assertEqual(self.topic_path.read_text(), self.old)
        self.assertTrue((self.storage.distilled_dir / "INDEX.md").exists())

    def test_weekly_timeout_then_resume_preserves_existing_and_raw(self):
        self.assertEqual(self.tag(), 1)
        def timeout(*_):
            raise TimeoutError("injected read timeout")
        result = run_weekly_compile(self.storage, timeout, "strong")
        self.assertTrue(result["failures"])
        self.assertEqual(load_pending(self.storage), {(TOPIC, self.doc.id)})
        self.assertEqual(self.topic_path.read_text(), self.old)
        self.assertIn(self.doc.id, {d.id for d in self.storage.iter_documents()})
        def success(_system, prompt, _model):
            self.assertNotIn("必须原样保留已有的文字", prompt)
            self.assertIn(self.doc.body, prompt)
            return json.dumps([{"id": self.doc.id, "title": "既有观点", "summary": "新材料为已有判断补充了一个可核实的实例。"}], ensure_ascii=False)
        result = run_weekly_compile(self.storage, success, "strong")
        self.assertEqual(result["pending"], 0)
        new_text = self.topic_path.read_text()
        self.assertTrue(new_text.startswith(self.old))
        self.assertIn(f"[{self.now} | {self.doc.id}]", new_text)
        concepts = parse_topic(self.topic_path)
        self.assertEqual(len(concepts), 2)
        self.assertTrue(any("example" not in ref["url"] and "test" in ref["url"] for concept in concepts for ref in concept["refs"]))
        # A lost acknowledgement/retry does not append the same source twice.
        self.tag()
        self.assertEqual(run_weekly_compile(self.storage, timeout, "strong")["pending"], 0)
        self.assertEqual(self.topic_path.read_text(), new_text)

    def test_invalid_edit_preserves_queue_and_topic(self):
        self.tag()
        def invalid(*_):
            return json.dumps([{"id": "weibo:unknown", "title": "错误来源", "summary": "不应写入这个没有提供的来源"}])
        self.assertTrue(run_weekly_compile(self.storage, invalid, "strong")["failures"])
        self.assertEqual(load_pending(self.storage), {(TOPIC, self.doc.id)})
        self.assertEqual(self.topic_path.read_text(), self.old)

    def test_eligible_new_doc_below_historical_top_160(self):
        historical = [
            Document(f"weibo:older{i}", "weibo", "2026-01-01", "historical", "https://example.test/older")
            for i in range(160)
        ]
        self.storage.upsert_documents(historical)
        self.storage.upsert_tags(
            [TagRecord(id=d.id, value_score=5, topics=[TOPIC]) for d in historical],
            {d.id: d.year_month for d in historical},
        )
        self.tag()
        # Full compile ranking is unchanged; incremental selection filters before slicing.
        result = run_stage2_compile(
            self.storage, lambda *_: "# AI与大模型\n\nnew", "strong",
            incremental=True, only_doc_ids={self.doc.id}, max_entries_per_topic=160, dry_run=True,
        )
        self.assertEqual(result["topics_matched"][TOPIC]["entries"], 1)

    def test_index_noop_keeps_prior_bytes(self):
        with patch("scripts.distill.now_iso", return_value="2026-12-24T00:00:00+08:00"):
            path = refresh_index_md(self.storage)
        first = path.read_bytes()
        with patch("scripts.distill.now_iso", return_value="2026-12-25T00:00:00+08:00"):
            refresh_index_md(self.storage)
        self.assertEqual(first, path.read_bytes())

    def test_raw_publish_survives_later_model_failure(self):
        base = self.root / "git"
        base.mkdir()
        remote = self.root / "origin.git"
        script = Path(__file__).resolve().parent.parent / "scripts" / "publish_kb.sh"
        def run(*args, cwd=base):
            return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout
        run("git", "init", "--bare", str(remote), cwd=self.root)
        run("git", "init", "-b", "main")
        run("git", "config", "user.name", "Test")
        run("git", "config", "user.email", "test@example.invalid")
        for d in ("kb/raw", "kb/meta", "kb/distilled", "docs"):
            (base / d).mkdir(parents=True, exist_ok=True)
        (base / "kb/raw/new.jsonl").write_text(json.dumps({"id":"weibo:fixture"})+"\n")
        (base / "kb/meta/sync_state.json").write_text("{}\n")
        (base / "kb/distilled/INDEX.md").write_text("1 source\n")
        (base / "docs/index.html").write_text("existing map\n")
        run("git", "remote", "add", "origin", str(remote))
        run("bash", str(script), "raw phase", "main")
        # A separate failing compiler must not roll back the remote raw commit.
        failing = subprocess.run(["python", "-c", "raise TimeoutError('mock')"], cwd=base, capture_output=True)
        self.assertNotEqual(failing.returncode, 0)
        self.assertIn("weibo:fixture", run("git", "--git-dir", str(remote), "show", "main:kb/raw/new.jsonl"))
        self.assertEqual(run("git", "--git-dir", str(remote), "show", "main:kb/distilled/INDEX.md"), "1 source\n")


if __name__ == "__main__":
    unittest.main()
