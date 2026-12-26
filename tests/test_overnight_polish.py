"""Creator workflow regressions, with offline model responses and isolated project files."""

from http.server import ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import subprocess
import tempfile
import unicodedata
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import director_pipeline as director
import review_publish
import server
import test_phase3 as publish_fixtures
import test_phase4_skins_and_director_ui as http_fixtures


NEWS_TOPIC = "《黑神话：悟空》制作人冯骥：团队回应玩家关心的几个问题，聊了很久。"
MODEL_COPY = {
    "cover_headline": "六点整谁又发了消息",
    "cover_subtitle": "包都背好了却没人敢先走",
    "cover_badge": "打工人日记",
    "publish_titles": ["下班前一分钟，工作群又响了", "那条收到，删了又打了几遍", "六点整，你敢第一个起身吗？"],
    "hashtags": ["#职场日常", "#打工人", "#下班", "#职场沟通"],
    "pinned_comments": ["你们公司谁最先关电脑？", "群里弹出在吗，你会怎么回？"],
}


def project(**updates):
    return {"title": "下班前一分钟", "lines": [{"text": "我把包都背好了，工作群又响了。"}],
            "mode": "daily", "style": "复古剪纸", **updates}


class PublishKitTest(unittest.TestCase):
    def assert_paired(self, value):
        pairs = {"《": "》", "“": "”", "「": "」", "（": "）", "(": ")", "‘": "’"}
        expected = []
        for char in value:
            if char in pairs:
                expected.append(pairs[char])
            elif char in pairs.values():
                self.assertTrue(expected, value)
                self.assertEqual(char, expected.pop(), value)
        self.assertFalse(expected, value)

    def assert_complete(self, kit):
        self.assertTrue(6 <= len(kit["cover_headline"]) <= 12, kit)
        self.assert_paired(kit["cover_headline"])
        self.assertNotRegex(kit["cover_headline"], r"^[，。、：:；]|[，、：:；]$")
        self.assertTrue(10 <= len(kit["cover_subtitle"]) <= 18, kit)
        self.assertTrue(kit["cover_badge"].strip())
        for field, count in [("publish_titles", 3), ("pinned_comments", 2)]:
            self.assertIsInstance(kit[field], list)
            self.assertEqual(len(kit[field]), count)
            self.assertEqual(len({entry.strip() for entry in kit[field] if entry.strip()}), count)
        tags = kit["hashtags"]
        self.assertIsInstance(tags, list)
        self.assertTrue(4 <= len(tags) <= 6)
        self.assertEqual(len(tags), len(set(tags)))
        for tag in tags:
            if tag != review_publish.suibian.TITLE_TAG:
                self.assertRegex(tag, r"^#[^#\s]+$")
            self.assertIn(tag, kit["copy_ready_text"])
        self.assertIn(kit["publish_titles"][0], kit["copy_ready_text"])

    def test_fast_daily_has_complete_project_specific_copy(self):
        work = project()
        kit = director.generate_publish_kit(work, engine="fast")
        self.assert_complete(kit)
        self.assertEqual(kit["engine_used"], "fast")
        self.assertEqual(work["publish_kit"], kit)
        other = project(title="录音怎么写会议纪要", lines=[{"text": "这段录音只说再议，没有说定稿。"}])
        self.assertNotEqual(director.generate_publish_kit(other, engine="fast")["copy_ready_text"],
                            kit["copy_ready_text"])

    def test_fast_suibian_filters_project_title_and_lines(self):
        work = project(mode="suibian", title="剪映与Ｂ站下班后再聊",
                       lines=[{"text": "可灵和Ｓｅｅｄａｎｃｅ的稿子，改完记得去小红书。"}])
        kit = director.generate_publish_kit(work, engine="fast")
        self.assert_complete(kit)
        self.assert_restricted_terms_absent(kit)

    def test_sparse_titles_with_trailing_punctuation_still_produce_a_kit(self):
        for title in ("AI", "今天的我：                   ---", "……？！"):
            with self.subTest(title=title):
                kit = director.generate_publish_kit(project(title=title, lines=[]), engine="fast")
                self.assert_complete(kit)

    def assert_restricted_terms_absent(self, kit):
        for field in (*MODEL_COPY, "copy_ready_text"):
            entries = kit[field] if isinstance(kit[field], list) else [kit[field]]
            for entry in entries:
                warnings = director.check_script_health(entry, mode="suibian")["suibian_warnings"]
                self.assertFalse([row for row in warnings if row["code"] == "restricted_term"], entry)

    def test_suibian_rechecks_model_hashtags_before_building_copy(self):
        unsafe = {**MODEL_COPY, "hashtags": ["#职场", "#小D随变剧", "#Ｂ站", "#kLiNg", "#剪映", "#Ｓｅｅｄａｎｃｅ2"]}
        kit = director.generate_publish_kit(project(mode="suibian"), engine="codex",
                                            codex_runner=Mock(return_value=unsafe))
        self.assert_complete(kit)
        self.assert_restricted_terms_absent(kit)
        ready = unicodedata.normalize("NFKC", kit["copy_ready_text"]).casefold()
        for term in ("b站", "kling", "剪映", "seedance"):
            self.assertNotIn(term, ready)

    def test_codex_uses_fast_astra_and_the_returned_copy(self):
        response = {"type": "item.completed", "item": {"type": "agent_message",
                    "text": json.dumps(MODEL_COPY, ensure_ascii=False)}}
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, json.dumps(response), ""))
        work = project()
        kit = director.generate_publish_kit(work, engine="codex", codex_runner=runner)
        self.assertEqual(kit["engine_used"], "codex")
        self.assert_complete(kit)
        self.assertEqual(kit["cover_headline"], MODEL_COPY["cover_headline"])
        runner.assert_called_once()
        command = runner.call_args.args[0]
        self.assertEqual(command[command.index("-m") + 1], "gpt-6.2-astra")
        self.assertIn(("-c", 'service_tier="fast"'), list(zip(command, command[1:])))
        for context in (work["title"], work["mode"], work["style"], work["lines"][0]["text"]):
            self.assertIn(context, runner.call_args.kwargs["input"])

    def test_codex_timeout_and_invalid_output_fall_back_to_fast(self):
        for runner in (Mock(side_effect=subprocess.TimeoutExpired(["codex"], 1)),
                       Mock(return_value={"cover_headline": "半成品"})):
            with self.subTest(runner=runner):
                kit = director.generate_publish_kit(project(), engine="codex", codex_runner=runner)
                runner.assert_called_once()
                self.assertEqual(kit["engine_used"], "fast")
                self.assert_complete(kit)

    def test_openai_compatible_response_without_network(self):
        config = {"base_url": "https://fixture.invalid/v1", "api_key": uuid4().hex, "model": "fixture"}
        response = {"choices": [{"message": {"content": json.dumps(MODEL_COPY)}}]}
        with patch.object(director, "urlopen", return_value=BytesIO(json.dumps(response).encode())) as opener:
            kit = director.generate_publish_kit(project(), engine="openai_compatible", llm_config=config)
        self.assertEqual(kit["engine_used"], "openai_compatible")
        self.assertEqual(kit["publish_titles"], MODEL_COPY["publish_titles"])
        self.assert_complete(kit)
        self.assertEqual(opener.call_args.args[0].full_url, "https://fixture.invalid/v1/chat/completions")

    def test_news_title_and_script_lines_have_no_orphan_marks(self):
        for topic in (NEWS_TOPIC, "“新闻——全景”）项目：更多更新将在明天正式上线首映",
                      "评测「新款：手机」发布会：官方说明昨晚直播时出现的几个问题"):
            with self.subTest(topic=topic):
                options = director.generate_hooks(topic, engine="fast")
                if topic == NEWS_TOPIC:
                    self.assertTrue(all("黑神话：悟空" in row["text"] for row in options["titles"]))
                script = director.expand_script(topic, options["hooks"][0], engine="fast", save_draft=False)
                for row in options["titles"] + options["hooks"] + script["lines"]:
                    self.assert_paired(row["text"])
                self.assert_paired(script["title"])
                self.assert_complete(director.generate_publish_kit(project(title=topic), engine="fast"))


class PublishKitHTTPTest(unittest.TestCase):
    request = http_fixtures.PhaseFourTest.request

    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.root = Path(state.name)
        self.service = ThreadingHTTPServer(("127.0.0.1", 0), http_fixtures.QuietHandler,
                                           bind_and_activate=False)
        self.addCleanup(self.service.server_close)
        with patch.object(server.ProjectStore, "initial_samples", return_value={}):
            self.store = self.service.store = server.ProjectStore(self.root)

    def test_post_get_and_reload_project_from_disk(self):
        created, _, item = self.request("/api/projects", "POST", project())
        self.assertEqual(created, 201, item)
        route = "/api/projects/" + item["id"]
        status, mime, result = self.request(route + "/publish-kit", "POST", {"engine": "fast"})
        self.assertEqual((status, mime), (200, "application/json"), result)
        kit = result["publish_kit"]
        self.assertEqual(kit["engine_used"], "fast")
        self.assertEqual(result["project"]["publish_kit"], kit)
        self.assertEqual(self.request(route)[2], result["project"])
        self.service.store = server.ProjectStore(self.root)
        status, _, restored = self.request(route)
        self.assertEqual(status, 200)
        self.assertEqual(restored["publish_kit"], kit)
        self.assertEqual(restored["lines"], item["lines"])
        self.assertEqual(restored["status"], item["status"])
        status, _, archived = self.request(route, "PATCH", {"status": "archived"})
        self.assertEqual(status, 200)
        self.assertEqual(archived["publish_kit"], kit)
        status, _, renamed = self.request(route, "PATCH", {"title": "工作群里的最后一条消息"})
        self.assertEqual(status, 200)
        self.assertFalse(renamed.get("publish_kit"))
        self.assertFalse(self.request(route)[2].get("publish_kit"))

    def test_export_uses_project_kit_only_for_its_own_mode(self):
        created, _, item = self.request("/api/projects", "POST", project(mode="suibian"))
        self.assertEqual(created, 201, item)
        route = "/api/projects/" + item["id"]
        publish_fixtures.PhaseThreeTest.seed_project(self, item, self.store.directory(item["id"]), seconds=1)
        tag = review_publish.suibian.TITLE_TAG
        copy = {**MODEL_COPY, "hashtags": [tag, "#小D随变剧", "#职场日常", "#下班"]}
        with patch.object(director.subprocess, "run", return_value=copy):
            status, _, result = self.request(route + "/publish-kit", "POST", {"engine": "codex"})
        self.assertEqual(status, 200, result)
        kit = result["publish_kit"]
        self.assertEqual(kit["engine_used"], "codex")
        self.assertEqual(kit["hashtags"][0], tag)
        status, _, receipt = self.request(route + "/publish", "POST", {"mode": "suibian", "pad_short": False})
        self.assertEqual(status, 200, receipt)
        expected_topics = " ".join(copy["hashtags"])
        self.assertEqual(receipt["topics"], expected_topics)
        self.assertEqual(receipt["title"], kit["publish_titles"][0])
        self.assertEqual(receipt["copy_text"], kit["copy_ready_text"])
        self.assertEqual(receipt["copy_text"], receipt["title"] + "\n" + expected_topics)
        status, _, checklist = self.request(receipt["urls"]["checklist"])
        self.assertEqual(status, 200)
        self.assertIn(receipt["title"] + " " + expected_topics, checklist.decode())

        status, _, daily = self.request(route + "/publish", "POST", {"mode": "daily"})
        self.assertEqual(status, 200, daily)
        self.assertEqual(daily["title"], item["title"])
        self.assertNotIn(tag, daily["copy_text"])
        self.assertNotIn(kit["publish_titles"][0], daily["copy_text"])
        status, _, daily_checklist = self.request(daily["urls"]["checklist"])
        self.assertEqual(status, 200)
        self.assertIn(daily["title"], daily_checklist.decode())
        self.assertNotIn(kit["publish_titles"][0], daily_checklist.decode())


if __name__ == "__main__":
    unittest.main()
