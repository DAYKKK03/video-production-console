"""Phase B checks using local fixtures, stubbed Codex, and the real HTTP handler."""

from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import socket
import subprocess
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock, patch

import director_pipeline as director
from server import ALIGN, Handler, ProjectStore


STUDIO = "/api/director/studio"
TOPIC = "下班前组长又来派活"
KR = "https://36kr.com/feed"
ITHOME = "https://www.ithome.com/rss/"
V2EX = "https://www.v2ex.com/api/topics/hot.json"
BILIBILI = "https://api.bilibili.com/x/web-interface/popular?ps=20&pn=1"
SSPAI = "https://sspai.com/feed"


def rss(title, encoding="utf-8"):
    return (f'<?xml version="1.0" encoding="{encoding}"?>'
            f'<rss><channel><item><title>{title}</title>'
            '<link>/article?id=1&from=rss&amp;sort=hot</link>'
            '<description><![CDATA[<b>对照</b> & A&#66;]]></description>'
            '</item></channel></rss>').encode(encoding)


class StudioPipelineTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)

    def test_public_feeds_and_malformed_rss(self):
        fixtures = {
            KR: rss("36Kr：AI & 工作流 &#50; &amp; 笔记"),
            ITHOME: rss("IT之家：电脑更新 & 优化", "gb18030"),
            V2EX: json.dumps([{"title": "办公桌话题", "url": "/t/12", "content": "比较方案"}]).encode(),
            BILIBILI: b'{"data":{"list":[{"title":"bilibili fixture","bvid":"BV123"}]}}',
            SSPAI: b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>SSPAI</title></entry></feed>',
        }

        def open_fixture(request, *, timeout):
            return BytesIO(fixtures[request.full_url])

        with patch.object(director, "urlopen", side_effect=open_fixture) as opener:
            result = director.fetch_trends(["AI"], data_dir=self.data)
        self.assertEqual(opener.call_count, 5)
        self.assertEqual(result["source_errors"], {})
        self.assertEqual(director.get_cached_trends(self.data), result)
        items = {item["source"]: item for item in result["items"]}
        self.assertEqual(set(items), {"36kr", "ithome", "v2ex", "bilibili", "sspai"})
        self.assertEqual(items["36kr"]["title"], "36Kr：AI & 工作流 2 & 笔记")
        self.assertEqual(items["36kr"]["url"], "https://36kr.com/article?id=1&from=rss&sort=hot")
        self.assertEqual(items["36kr"]["summary"], "对照 & AB")
        self.assertEqual(items["ithome"]["title"], "IT之家：电脑更新 & 优化")
        self.assertEqual(items["v2ex"]["url"], "https://www.v2ex.com/t/12")
        self.assertEqual(items["v2ex"]["summary"], "比较方案")
        [(title, _, description)] = director._rss(rss("研发 & 运维", "utf-16"))
        self.assertEqual(title, "研发 & 运维")
        self.assertEqual(description, "<b>对照</b> & A&#66;")

    def test_three_modes_hooks_and_expand(self):
        examples = {
            "graduate_rant": (TOPIC, "daily", "复古剪纸", 30, 45, {"旁白"}),
            "xiaod_drama": ("下班前用Ｂ站、剪映和 Seedance 加活", "suibian", "立体卡通", 35, 50,
                            {"阿凯", "小D", "加一组长"}),
            "ai_knowledge": ("AI 怎么整理会议纪要", "daily", "超现实拼贴", 35, 55, {"旁白"}),
        }
        for mode, (topic, project_mode, skin, minimum, maximum, speakers) in examples.items():
            with self.subTest(mode=mode):
                result = director.generate_hooks(topic, mode)
                self.assertEqual(result["engine_used"], "fast")
                self.assertEqual((result["mode"], result["project_mode"], result["recommended_skin"]),
                                 (mode, project_mode, skin))
                self.assertEqual(len({hook["angle"] for hook in result["hooks"]}), 3)
                self.assertEqual(len({title["text"] for title in result["titles"]}), 3)
                for hook in result["hooks"]:
                    self.assertLessEqual(director._spoken_chars(hook["text"]), 13)
                    self.assertEqual(hook["recommended_skin"], skin)
                    script = director.expand_script(topic, hook, result["titles"][1], mode,
                                                    data_dir=self.data, save_draft=False)
                    self.assertEqual(script["title"], result["titles"][1]["text"])
                    self.assertEqual(script["lines"][0]["text"], hook["text"])
                    self.assertEqual(script["health"], director.check_script_health(script["full_text"], project_mode))
                    self.assertLessEqual(minimum, script["health"]["est_duration_sec"])
                    self.assertLessEqual(script["health"]["est_duration_sec"], maximum)
                    self.assertEqual({line["speaker"] for line in script["lines"]}, speakers)
                    for line in script["lines"]:
                        self.assertLessEqual(len(line["text"]), 22)
                        self.assertTrue(1 <= len(line["emphasis"]) <= 2)
                        self.assertTrue(all(word in line["text"] for word in line["emphasis"]))
                        self.assertGreater(line["est_sec"], 0)
                    if project_mode == "suibian":
                        self.assertFalse(script["health"]["suibian_warnings"])
                        self.assertTrue(165 <= script["health"]["spoken_chars"] <= 220)
        self.assertFalse((self.data / "drafts.json").exists())

    def test_reference_influences_offline_order(self):
        hook = director.generate_hooks(TOPIC)["hooks"][0]
        plain = director.expand_script(TOPIC, hook, save_draft=False)
        reference = "前 3 秒｜冲突\n痛点放大｜先说代价\n场景代入｜补场景"
        self.assertNotEqual(director.generate_hooks(TOPIC)["hooks"][0]["text"],
                            director.generate_hooks(TOPIC, skeleton=reference)["hooks"][0]["text"])
        self.assertNotEqual(plain["full_text"],
                            director.expand_script(TOPIC, hook, skeleton=reference, save_draft=False)["full_text"])

    def test_codex_jsonl_and_fallback(self):
        defaults = director.generate_hooks(TOPIC)
        event = {"type": "item.completed", "item": {"type": "agent_message",
                 "text": json.dumps({"hooks": defaults["hooks"], "titles": defaults["titles"]})}}
        output = '\n'.join([json.dumps({"type": "thread.started"}), json.dumps(event),
                            json.dumps({"type": "turn.completed"})])
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, output, ""))
        deep = director.generate_hooks(TOPIC, engine="codex", codex_runner=runner)
        self.assertEqual(deep["engine_used"], "codex")
        command = runner.call_args.args[0]
        self.assertEqual(command[:8], ["codex", "-a", "never", "exec", "--skip-git-repo-check",
                                       "--sandbox", "read-only", "--json"])
        self.assertEqual(command[-1], "-")
        self.assertIn(TOPIC, runner.call_args.kwargs["input"])
        self.assertGreater(runner.call_args.kwargs["timeout"], 0)
        short = Mock(return_value={"lines": [{"text": "我先走了。", "speaker": "阿凯"}]})
        fallbacks = (subprocess.TimeoutExpired(command, 1), FileNotFoundError("codex"), ValueError("bad json"))
        for failure in fallbacks:
            with self.subTest(failure=failure):
                mock = Mock(side_effect=failure)
                result = director.generate_hooks(TOPIC, engine="codex", codex_runner=mock)
                self.assertEqual(result["engine_used"], "fast")
                self.assertTrue(result["fallback_reason"])
                self.assertEqual(result["hooks"], defaults["hooks"])
        hook = "下班了，还要我用剪映？"
        script = director.expand_script(TOPIC, hook, mode="xiaod_drama", engine="codex",
                                        codex_runner=short, save_draft=False)
        self.assertEqual(script["engine_used"], "fast")
        self.assertFalse(script["health"]["suibian_warnings"])
        self.assertNotIn("剪映", script["full_text"])
        deep_script = director.expand_script(TOPIC, script["selected_hook"], mode="xiaod_drama", engine="codex",
                                             codex_runner=Mock(return_value={"lines": script["lines"]}),
                                             save_draft=False)
        self.assertEqual(deep_script["engine_used"], "codex")

    def test_draft_store_markdown_and_delete(self):
        first = director.expand_script(TOPIC, "组长，我电脑都关了。", mode="xiaod_drama", data_dir=self.data)
        second = director.expand_script("AI 写纪要", "先别写提示词。", mode="ai_knowledge", data_dir=self.data)
        self.assertEqual(director.list_drafts(self.data), [second, first])
        export = self.data / "exports" / f"script_{first['id']}.md"
        self.assertIn("阿凯", export.read_text(encoding="utf-8"))
        self.assertTrue(director.delete_draft(first["id"], self.data))
        self.assertFalse(export.exists())
        self.assertFalse(director.delete_draft(first["id"], self.data))
        self.assertEqual(director.list_drafts(self.data), [second])


class QuietHandler(Handler):
    def log_message(self, *args):
        pass


class StudioHTTPTest(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory(prefix="phase-b-")
        self.addCleanup(state.cleanup)
        self.service = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler, bind_and_activate=False)
        self.addCleanup(self.service.server_close)
        self.store = self.service.store = ProjectStore(Path(state.name))

    def request(self, path, method="GET", payload=None, status=200):
        client, worker = socket.socketpair()
        with client, worker:
            thread = Thread(target=self.service.finish_request, args=(worker, ("127.0.0.1", 0)), daemon=True)
            thread.start()
            connection = HTTPConnection("127.0.0.1", timeout=120)
            connection.sock = client
            client.settimeout(120)
            try:
                data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
                headers = {"Content-Type": "application/json"} if data is not None else {}
                connection.request(method, path, body=data, headers=headers)
                response = connection.getresponse()
                result = json.loads(response.read())
                self.assertEqual(response.status, status, result)
                return result
            finally:
                connection.close()
                thread.join(5)

    def test_radar_to_studio_to_project_and_audio(self):
        def open_fixture(request, *, timeout):
            return BytesIO(rss("下班前组长又来派活 & 临时改稿")) if request.full_url == ITHOME else BytesIO(b"")

        with patch.object(director, "urlopen", side_effect=open_fixture):
            radar = self.request("/api/director/trends/refresh", "POST", {"keywords": ["下班"]})
        [trend] = radar["items"]
        self.assertEqual(trend["source"], "ithome")
        modes = self.request(STUDIO + "/modes")["modes"]
        self.assertEqual(modes, director.WRITING_MODES)
        context = {"topic": trend["title"], "skeleton": trend["suggested_angle"], "mode": "xiaod_drama"}
        with patch.object(director.subprocess, "run", side_effect=FileNotFoundError("simulated missing CLI")) as cli:
            options = self.request(STUDIO + "/hooks", "POST", {**context, "engine": "codex"})
        self.assertEqual(options["engine_used"], "fast")
        cli.assert_called_once()
        script = self.request(STUDIO + "/expand", "POST", {
            **context, "selected_hook": options["hooks"][1], "selected_title": options["titles"][2],
        })
        self.assertEqual(script["health"]["suibian_warnings"], [])
        self.assertEqual(self.request(STUDIO + "/drafts"), [script])

        style = "复古剪纸"
        lines = script["lines"]
        lines[2] = {**lines[2], "text": "我把电源也拔了。", "emphasis": ["电源", "拔了"], "sfx": "砰"}
        created = self.request(STUDIO + "/push-to-production", "POST", {
            "title": script["title"], "style": style, "mode": script["project_mode"], "topic": script["topic"],
            "draft_id": script["id"], "lines": lines,
        }, status=201)
        project = created["project"]
        project_route = "/api/projects/" + created["project_id"]
        self.assertEqual((project["style"], project["mode"], project["aspect"]), (style, "suibian", "9x16"))
        self.assertEqual(project["director_source"], {"topic": script["topic"], "draft_id": script["id"]})
        self.assertIn(project, self.request("/api/projects"))
        self.assertEqual(self.request(project_route), project)
        storyboard = self.store.directory(project["id"]) / "分镜脚本表.md"
        storyboard_lines = ALIGN.parse_storyboard(storyboard)
        for source, target, row in zip(lines, project["lines"], storyboard_lines):
            self.assertEqual(target, {
                "text": source["text"], "keywords": "、".join(source["emphasis"]), "sfx_hint": source["sfx"],
                "speaker": source["speaker"], "mode": "动画", "visual": "",
            })
            self.assertEqual((row["text"], row["keywords"], row["sfx_hint"]),
                             (source["text"], source["emphasis"], "" if source["sfx"] == "无" else source["sfx"]))
        self.assertEqual(len(storyboard_lines), len(lines))
        preview = self.request(project_route + "/build-audio", "POST", {"voice_source": "demo_tts"})
        self.assertEqual(preview["status"], "audio_ready")
        self.assertEqual(len(preview["cues"]), len(lines))
        self.assertGreater(preview["duration"], 0)
        self.assertEqual(preview["unmatched_sfx"], [])
        self.assertTrue((self.store.directory(project["id"]) / "audio" / "audio_preview.wav").is_file())
        self.request(STUDIO + "/drafts/" + script["id"], "DELETE")
        self.assertEqual(self.request(STUDIO + "/drafts"), [])
        self.assertEqual(self.request(project_route)["lines"], project["lines"])

    def test_string_lines_default_style_and_live_cleaning(self):
        self.request(STUDIO + "/push-to-production", "POST", {"title": "空稿", "lines": []}, status=400)
        self.request(STUDIO + "/hooks", "POST", {"topic": "选题", "mode": "wrong"}, status=400)
        project = self.request(STUDIO + "/push-to-production", "POST",
                               {"title": "字符串兼容", "mode": "suibian", "lines": ["第一句。"]},
                               status=201)["project"]
        self.assertEqual(project["style"], "立体卡通")
        self.assertEqual(project["lines"], [
            {"text": "第一句。", "mode": "动画", "visual": "", "keywords": "", "sfx_hint": ""},
        ])
        result = self.request("/api/director/health-check", "POST",
                              {"lines": ["总而言之，先试一下。", "我先回家。"], "mode": "daily"})
        self.assertEqual(result["cleaned_lines"], ["说白了，先试一下。", "我先回家。"])


if __name__ == "__main__":
    unittest.main()
