"""Offline tests for the director workbench's Phase A backend."""

from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import director_pipeline as director


ZHIHU = "https://www.zhihu.com/api/v3/feed/topstory/hot-lists/total?limit=30"
WEIBO = "https://weibo.com/ajax/side/hotSearch"
BILIBILI = "https://api.bilibili.com/x/web-interface/popular?ps=20&pn=1"
KR = "https://36kr.com/feed"
SSPAI = "https://sspai.com/feed"


class DirectorTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / "director"

    def fixtures(self):
        return {
            ZHIHU: {"data": [
                {"target": {"title": " <b>ＡＩ</b> &amp; 自动化怎么省时间？", "excerpt": "有实测",
                            "url": "https://api.zhihu.com/questions/123"}},
                {"target": {"title": "下班前被要求加班", "id": 456}},
            ]},
            WEIBO: {"ok": 1, "data": {"realtime": [
                {"word": "#AI & 自动化怎么省时间#", "label_name": "热"},
                {"word": "一家人看日落"},
                {"word": "广告位", "is_ad": 1},
            ]}},
            BILIBILI: {"code": 0, "data": {"list": [
                {"title": "用快捷键收好文件", "bvid": "BV123", "desc": "五个好用的快捷键"},
            ]}},
            KR: """<rss version="2.0"><channel><item>
                <title>芯片行业报告</title><link>https://36kr.com/p/42?utm_medium=rss</link>
                <description><![CDATA[<p>上游供应动态</p>]]></description>
                </item><item><title>另一篇</title>
                <link>https://36kr.com/p/42#top</link></item></channel></rss>""".encode(),
            SSPAI: """<feed xmlns="http://www.w3.org/2005/Atom"><entry>
                <title>手机整理步骤</title><link rel="self" href="/feed"/>
                <link rel="alternate" href="/post/87"/><summary>昨天刚试的技巧</summary>
                </entry></feed>""".encode(),
        }

    def opener(self, fixtures):
        def mock_open(request, *, timeout):
            self.assertTrue(request.get_header("User-agent"))
            self.assertEqual(timeout, 0.25)
            response = fixtures[request.full_url]
            if isinstance(response, BaseException):
                raise response
            return io.BytesIO(response if isinstance(response, bytes)
                              else json.dumps(response).encode())
        return Mock(side_effect=mock_open)

    def test_trends_all_sources_clean_deduplicate_score_and_cache(self):
        self.assertEqual(director.get_cached_trends(self.data), {
            "fetched_at": None, "keywords": director.DEFAULT_KEYWORDS, "items": [], "source_errors": {},
        })
        opener = self.opener(self.fixtures())
        result = director.fetch_trends(["AI", "自动化", " ai "], self.data, 0.25, opener)
        self.assertEqual(opener.call_count, 5)
        self.assertEqual(result["source_errors"], {})
        self.assertEqual(result["keywords"], ["AI", "自动化"])
        self.assertEqual(len(result["items"]), 6)
        self.assertEqual({item["source"] for item in result["items"]}, {
            "zhihu", "weibo", "bilibili", "36kr", "sspai",
        })
        scores = [item["score"] for item in result["items"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        first = result["items"][0]
        self.assertEqual(first["title"], "ＡＩ & 自动化怎么省时间？")
        self.assertEqual(first["url"], "https://www.zhihu.com/question/123")
        self.assertEqual(first["matched_keywords"], ["AI", "自动化"])
        self.assertEqual(first["sources"], ["zhihu", "weibo"])
        self.assertIn(first["recommended_skin"], ("黑底科技", "超现实拼贴"))
        self.assertTrue(first["suggested_angle"])
        items = {item["source"]: item for item in result["items"] if item["source"] != "zhihu"}
        self.assertEqual(items["sspai"]["url"], "https://sspai.com/post/87")
        self.assertEqual(items["sspai"]["recommended_skin"], "扁平流程图")
        self.assertEqual(items["36kr"]["summary"], "上游供应动态")
        self.assertEqual(items["bilibili"]["url"], "https://www.bilibili.com/video/BV123")
        self.assertEqual(director.get_cached_trends(self.data), result)
        self.assertEqual(json.loads((self.data / "director_config.json").read_text())["keywords"], ["AI", "自动化"])
        report = (self.data / "今日热点简报.md").read_text()
        self.assertIn("今日可拍", report)
        self.assertIn("知乎、微博", report)
        self.assertEqual(director.fetch_trends(data_dir=self.data, timeout=0.25, opener=opener)["keywords"],
                         ["AI", "自动化"])

    def test_trends_isolates_timeout_http_error_and_bad_payload(self):
        fixtures = self.fixtures()
        fixtures[ZHIHU] = TimeoutError("请求超时")
        fixtures[WEIBO] = HTTPError(WEIBO, 403, "Denied", {}, None)
        fixtures[KR] = b"<html>not a feed</html>"
        opener = self.opener(fixtures)
        class_opener = type("OfflineOpener", (), {"open": staticmethod(opener)})()
        with patch.object(director, "urlopen", side_effect=AssertionError("Real network access")):
            result = director.fetch_trends(data_dir=self.data, timeout=0.25, opener=class_opener)
        self.assertEqual({item["source"] for item in result["items"]}, {"bilibili", "sspai"})
        self.assertEqual(set(result["source_errors"]), {"zhihu", "weibo", "36kr"})
        self.assertIn("TimeoutError", result["source_errors"]["zhihu"])
        self.assertIn("403", result["source_errors"]["weibo"])
        self.assertEqual(director.get_cached_trends(self.data), result)
        self.assertIn("来源异常", (self.data / "今日热点简报.md").read_text())

    def test_trend_scoring_prefers_keyword_matches_and_uses_emotion(self):
        score = director.score_trend_item
        relevance = score({"title": "AI 工具教程", "summary": "打开后可以自动化"}, ["自动化", "AI"])
        generic = score({"title": "Mail 收到了一封信"}, ["AI"])
        emotional = score({"title": "加班到半夜还被骂！"}, ["加班"])
        self.assertEqual(relevance["matched_keywords"], ["自动化", "AI"])
        self.assertEqual(generic["matched_keywords"], [])
        self.assertGreater(relevance["score"], generic["score"])
        self.assertEqual(emotional["emotion_tag"], "委屈")
        self.assertEqual(emotional["recommended_skin"], "复古剪纸")

    def test_inspiration_crud_and_markdown_sync(self):
        self.assertEqual(director.list_inspirations(self.data), [])
        first = director.add_inspiration("领导让我周末改 PPT", data_dir=self.data)
        other = director.add_inspiration("写备忘录的窍门", tag="干货", source="选题会",
                                         title="记录方法", data_dir=self.data)
        self.assertEqual(first["tag"], "荒诞")
        self.assertEqual(director.list_inspirations(self.data, "干货"), [other])
        changed = director.update_inspiration(first["id"], {
            "tag": None, "text": "项目翻车了我还得背锅", "title": "周会背锅", "id": "ignored",
        }, self.data)
        self.assertEqual(changed["id"], first["id"])
        self.assertEqual(changed["created_at"], first["created_at"])
        self.assertEqual(changed["tag"], "委屈")
        self.assertEqual(director.list_inspirations(self.data), [other, changed])
        markdown = self.data / "灵感库.md"
        self.assertIn("周会背锅", markdown.read_text())
        self.assertNotIn("周末改 PPT", markdown.read_text())
        self.assertTrue(director.delete_inspiration(first["id"], self.data))
        self.assertFalse(director.delete_inspiration(first["id"], self.data))
        self.assertIsNone(director.update_inspiration(first["id"], {}, self.data))
        self.assertNotIn("周会背锅", markdown.read_text())
        self.assertTrue(director.delete_inspiration(other["id"], self.data))
        self.assertIn("暂无灵感", markdown.read_text())

    def test_inspiration_writes_preserve_records_across_threads(self):
        with ThreadPoolExecutor(max_workers=5) as executor:
            saved = list(executor.map(lambda index: director.add_inspiration(
                f"第{index}条灵感", data_dir=self.data), range(12)))
        self.assertCountEqual(director.list_inspirations(self.data), saved)
        markdown = (self.data / "灵感库.md").read_text()
        for item in saved:
            self.assertIn(item["text"], markdown)

    def test_markdown_restored_if_json_commit_fails(self):
        first = director.add_inspiration("第一条", data_dir=self.data)
        markdown = self.data / "灵感库.md"
        original = markdown.read_bytes()
        atomic_write = director._atomic_write

        def fail_json(path, content):
            if path.suffix == ".json":
                raise OSError("模拟 JSON 写入失败")
            atomic_write(path, content)

        with patch.object(director, "_atomic_write", side_effect=fail_json):
            with self.assertRaises(OSError):
                director.add_inspiration("第二条", data_dir=self.data)
        self.assertEqual(director.list_inspirations(self.data), [first])
        self.assertEqual(markdown.read_bytes(), original)

    def test_text_breakdown_hook_rhythm_formula_and_storage(self):
        script = ("开会没关麦，我当众说了老板坏话。那天办公室坐满了同事。"
                  "领导让我背锅，工资还被扣了。结果，主管也在吐槽这件事。"
                  "第一步先把通知关掉。换成你，会承认吗？")
        result = director.analyze_viral_content(script, "开会没关麦", "https://example.test/post",
                                                data_dir=self.data)
        self.assertEqual(result["hook_analysis"]["type"], "社死现场")
        self.assertIn("没关麦", result["hook_analysis"]["conflict_words"])
        self.assertGreater(result["hook_analysis"]["hook_score"], 70)
        self.assertLessEqual(result["hook_analysis"]["spoken_chars"], 20)
        self.assertEqual([row["role"] for row in result["rhythm_table"]], [
            "Hook钩子", "场景代入", "痛点放大", "观点反转", "干货拆解", "评论区抛问",
        ])
        first = result["rhythm_table"][0]
        self.assertEqual(first["est_sec"], round(first["spoken_chars"] / 4.5, 1))
        steps = result["skeleton_formula"]["steps"]
        self.assertEqual(len(steps), len(result["rhythm_table"]))
        self.assertEqual(steps[0]["example"], first["text"])
        self.assertIn("【具体场景】", result["skeleton_formula"]["template_text"])
        self.assertEqual(director.list_breakdowns(self.data), [result])
        self.assertEqual(director.get_breakdown(result["id"], self.data), result)
        export = self.data / "exports" / f"breakdown_{result['id']}.md"
        self.assertIn("填空骨架", export.read_text())
        self.assertIn("https://example.test/post", export.read_text())
        self.assertTrue(director.delete_breakdown(result["id"], self.data))
        self.assertFalse(export.exists())
        self.assertIsNone(director.get_breakdown(result["id"], self.data))
        self.assertFalse(director.delete_breakdown(result["id"], self.data))

    def test_srt_subtitle_times_and_delayed_opening(self):
        path = self.root / "访谈.srt"
        path.write_text("1\r\n00:00:00,500 --> 00:00:02,850\r\n<i>老板让我现在回公司。</i>\r\n"
                        "\r\n2\r\n00:00:04,100 --> 00:00:05,900\r\n其实我已经在家了。\r\n",
                        encoding="utf-8-sig")
        result = director.analyze_viral_content(media_path=path, data_dir=self.data, save=False)
        self.assertEqual(result["media_info"]["duration_sec"], 5.9)
        self.assertEqual(result["hook_analysis"]["type"], "角色冲突")
        self.assertNotIn("其实", result["hook_analysis"]["text"])
        self.assertEqual(result["rhythm_table"][0]["start_sec"], 0.5)
        self.assertEqual(result["rhythm_table"][0]["end_sec"], 2.85)
        self.assertIn("老板让我现在回公司。", result["text"])
        self.assertNotIn("<i>", result["text"])
        self.assertFalse(self.data.exists())

        path.write_text("1\n00:00:03,100 --> 00:00:05,000\n我刚到公司。\n")
        delayed = director.analyze_viral_content(media_path=path, save=False)
        self.assertEqual(delayed["hook_analysis"]["hook_score"], 0)
        self.assertNotEqual(delayed["rhythm_table"][0]["role"], "Hook钩子")

    def test_breakdown_hook_types_and_writing_modes(self):
        cases = (
            ("我当众忘词了。", "社死现场", "graduate_rant"),
            ("离谱，活干完了还要装忙！", "荒诞共鸣", "graduate_rant"),
            ("我真的很委屈，凭什么啊？", "情绪直给", "graduate_rant"),
            ("AI 做这张表快了 50%。", "反常识数据", "ai_knowledge"),
            ("组长让我加班，小 D 听到了。", "角色冲突", "xiaod_drama"),
            ("交了三遍表还没过。", "痛点直戳", "graduate_rant"),
        )
        for text, hook_type, mode in cases:
            with self.subTest(text=text):
                result = director.analyze_viral_content(text, data_dir=self.data, save=False)
                self.assertEqual(result["hook_analysis"]["type"], hook_type)
                self.assertEqual(result["recommended_mode"], mode)
                self.assertIn(result["recommended_skin"], director.SKINS)

    def test_media_timing_and_missing_audio_tools(self):
        path = self.root / "sample.mp4"
        path.touch()
        probe = subprocess.CompletedProcess([], 0, stdout=json.dumps({
            "format": {"duration": "12.5"}, "streams": [{"codec_type": "audio"}],
        }))
        silence = subprocess.CompletedProcess([], 0, stderr=(
            "Duration: 00:00:12.50, start: 0.000000\n"
            "silence_start: 2.1\nsilence_end: 3.2 | silence_duration: 1.1\n"
            "silence_start: 11\nsilence_end: 12.525"))
        with patch.object(director.shutil, "which", side_effect=lambda name: f"/mock/{name}"), \
                patch.object(director.subprocess, "run", side_effect=[probe, silence]) as run:
            info = director.analyze_viral_content(media_path=path, save=False)["media_info"]
        self.assertEqual(info["duration_sec"], 12.5)
        self.assertEqual(info["silence_segments"], [
            {"start_sec": 2.1, "end_sec": 3.2}, {"start_sec": 11.0, "end_sec": 12.5},
        ])
        self.assertEqual(run.call_count, 2)
        with patch.object(director.shutil, "which", side_effect=lambda name: (
                "/mock/ffmpeg" if name == "ffmpeg" else None
        )), patch.object(director.subprocess, "run", return_value=silence):
            ffmpeg_only = director.analyze_viral_content(media_path=path, save=False)["media_info"]
        self.assertEqual(ffmpeg_only, info)
        with patch.object(director.shutil, "which", return_value=None):
            result = director.analyze_viral_content("开会没关麦。", media_path=path, save=False)
        self.assertEqual(result["hook_analysis"]["type"], "社死现场")
        self.assertIn("未找到 ffprobe", result["media_info"]["warnings"][0])

        video_only = subprocess.CompletedProcess([], 0, stdout=json.dumps({
            "format": {"duration": "3"}, "streams": [{"codec_type": "video"}],
        }))
        with patch.object(director.shutil, "which", return_value="/mock/tool"), \
                patch.object(director.subprocess, "run", return_value=video_only) as run:
            info = director.analyze_viral_content(media_path=path, save=False)["media_info"]
        self.assertEqual(info["duration_sec"], 3)
        self.assertIs(info["has_audio"], False)
        self.assertIn("没有音轨", info["warnings"][0])
        self.assertEqual(run.call_count, 1)

    def test_editing_checks_rate_positions_score_and_replacements(self):
        artificial = ("大家好，今天聊聊。在这个快节奏的时代，不可否认，"
                      "你应该关注底层逻辑。这不仅能赋能团队，而且能打通闭环。综上所述，我们必须行动。")
        natural = "六点一到，领导就发来个活。\n我包都背上了，又坐回去了。"
        checked = director.check_script_health(artificial)
        spoken = director.check_script_health(natural)
        self.assertGreater(spoken["score"], checked["score"])
        self.assertEqual(checked["grade"], "AI味偏重")
        self.assertEqual(spoken["grade"], "人话过关")
        self.assertTrue(checked["hook_check"]["slow_opening"])
        self.assertTrue(spoken["hook_check"]["passed"])
        self.assertEqual({issue["category"] for issue in checked["issues"]},
                         {"ai_cliche", "preaching", "parallelism"})
        for issue in checked["issues"]:
            self.assertEqual(artificial[issue["start"]:issue["end"]], issue["text"])
        cleaned = checked["auto_cleaned_text"]
        for term in ("不仅", "而且", "赋能", "闭环", "不可否认", "你应该"):
            self.assertNotIn(term, cleaned)
        self.assertIn("你可以试试", cleaned)
        self.assertIn("还可以省时间", director.check_script_health(
            "不但少写两遍，还可以省时间。")["auto_cleaned_text"])
        duration = director.check_script_health("今天好累啊， 我想回家！")
        self.assertEqual(duration["spoken_chars"], 9)
        self.assertEqual(duration["est_duration_sec"], 2.0)
        self.assertEqual(spoken["auto_cleaned_text"], natural)

    def test_suibian_restricted_words_and_duration_gate(self):
        text = "想看小红书和Ｂ站，剪映或Kling教程，私信领吧。"
        strict = director.check_script_health(text, "suibian")
        daily = director.check_script_health(text, "daily")
        terms = {warning["term"] for warning in strict["suibian_warnings"] if warning["code"] == "restricted_term"}
        self.assertEqual(terms, {"小红书", "Ｂ站", "剪映", "Kling", "私信领"})
        short = next(warning for warning in strict["suibian_warnings"] if warning["code"] == "duration_too_short")
        self.assertIn("30 秒", short["message"])
        self.assertIn("35–50", short["message"])
        self.assertTrue(strict["suibian_blocked"])
        self.assertFalse(daily["suibian_blocked"])
        self.assertTrue(all(not warning["blocking"] for warning in daily["suibian_warnings"]))
        self.assertTrue(director.check_script_health("字" * 134, "suibian")["suibian_blocked"])
        exact = director.check_script_health("字" * 135, "suibian")
        self.assertEqual(exact["est_duration_sec"], 30.0)
        self.assertEqual(exact["suibian_warnings"], [])
        self.assertFalse(exact["suibian_blocked"])


if __name__ == "__main__":
    unittest.main()
