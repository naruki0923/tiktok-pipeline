#!/usr/bin/env python3
"""auto_research の時間切れ対策を外部通信なしで確認する。"""
import subprocess
import unittest
from unittest.mock import Mock, patch

import auto_research


class ProbeTest(unittest.TestCase):
    def test_yt_dlp_fallback_times_out_once_and_returns_none(self):
        with patch.object(
            auto_research.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(["yt-dlp"], 45),
        ) as run:
            self.assertIsNone(auto_research.probe("https://example.invalid/video/1"))

        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.kwargs["timeout"],
                         auto_research.YT_DLP_FALLBACK_TIMEOUT)

    def test_navigation_race_retries_evaluate_without_yt_dlp(self):
        page = Mock()
        page.evaluate.side_effect = [
            RuntimeError("Execution context was destroyed, most likely because of a navigation"),
            {
                "views": 62100,
                "duration": 87,
                "create_time": None,
                "likes": 100,
                "comments": 5,
                "author": "test",
                "followers": 1000,
                "title": "title",
            },
        ]

        result = auto_research.probe_page(page, "https://example.invalid/video/1")

        self.assertEqual(result["views"], 62100)
        self.assertEqual(page.evaluate.call_count, 2)
        page.goto.assert_called_once_with(
            "https://example.invalid/video/1",
            timeout=45_000,
            wait_until="domcontentloaded",
        )


class SearchGridTest(unittest.TestCase):
    def test_waits_for_late_search_cards(self):
        page = Mock()
        # カード0枚 → ログイン壁ではない → 2秒待って再確認でカードが出る
        page.evaluate.side_effect = [[], False,
                                     [{"url": "https://example.invalid/video/1", "author": "test"}]]

        result = auto_research.search_grid(page, "退職", wait=0)

        self.assertEqual(len(result), 1)
        page.goto.assert_called_once()
        page.wait_for_timeout.assert_any_call(2_000)

    def test_retries_navigation_error_and_encodes_keyword(self):
        page = Mock()
        page.goto.side_effect = [RuntimeError("net::ERR_HTTP2_PROTOCOL_ERROR"), None]
        page.evaluate.return_value = [{"url": "https://example.invalid/video/1", "author": "test"}]

        result = auto_research.search_grid(page, "退職 給付金", wait=0)

        self.assertEqual(len(result), 1)
        self.assertEqual(page.goto.call_count, 2)
        page.goto.assert_called_with(
            "https://www.tiktok.com/search/video?q=%E9%80%80%E8%81%B7%20%E7%B5%A6%E4%BB%98%E9%87%91",
            timeout=45_000, wait_until="domcontentloaded",
        )

    def test_returns_empty_after_navigation_errors_on_both_pages(self):
        page = Mock()
        page.goto.side_effect = RuntimeError("net::ERR_HTTP2_PROTOCOL_ERROR")

        self.assertEqual(auto_research.search_grid(page, "退職", wait=0), [])
        # 検索2回 → タグ #退職 2回
        self.assertEqual(page.goto.call_count, 4)
        self.assertIn("/tag/", page.goto.call_args.args[0])

    def test_blocked_search_goes_straight_to_tag_pages(self):
        """2026-12-13〜 未ログインの検索は塞がれた。再試行で待たずにタグへ（issue #38）。"""
        page = Mock()
        page.evaluate.side_effect = [
            [], True,  # 検索: カード0枚・ログイン壁/認証
            [{"url": "https://www.tiktok.com/@a/video/1", "author": "a"}],  # #国民健康保険
        ]

        result = auto_research.search_grid(page, "退職後 国民健康保険 減免", wait=0)

        self.assertEqual(len(result), 1)
        self.assertEqual(page.goto.call_count, 2)
        self.assertEqual(page.goto.call_args.args[0],
                         "https://www.tiktok.com/tag/%E5%9B%BD%E6%B0%91%E5%81%A5%E5%BA%B7%E4%BF%9D%E9%99%BA")
        self.assertNotIn(5_000, [c.args[0] for c in page.wait_for_timeout.call_args_list])

    def test_same_tag_is_not_opened_twice_in_one_run(self):
        page = Mock()
        page.evaluate.side_effect = [[], True, [{"url": "u1", "author": "a"}], [], True]
        seen: set[str] = set()

        auto_research.search_grid(page, "失業手当 申請 条件", wait=0, seen_tags=seen)
        again = auto_research.search_grid(page, "失業手当 条件", wait=0, seen_tags=seen)

        self.assertEqual(again, [])
        self.assertEqual(page.goto.call_count, 3)  # 検索・#失業手当・検索

    def test_search_cards_are_used_when_search_works(self):
        page = Mock()
        page.evaluate.return_value = [{"url": "https://www.tiktok.com/@a/video/1", "author": "a"}]

        auto_research.search_grid(page, "退職", wait=0)

        page.goto.assert_called_once()
        self.assertIn("/search/video?q=", page.goto.call_args.args[0])


class TagNamesTest(unittest.TestCase):
    def test_keeps_only_words_that_work_as_hashtags(self):
        tn = auto_research.tag_names
        self.assertEqual(tn("退職後 国民健康保険 減免"), ["国民健康保険"])
        self.assertEqual(tn("60歳 高年齢雇用継続給付 条件"), ["高年齢雇用継続給付"])
        self.assertEqual(tn("退職 住民税 安くする"), ["退職", "住民税"])
        self.assertEqual(tn("退職給付金"), ["退職給付金"])

    def test_falls_back_to_joined_phrase(self):
        self.assertEqual(auto_research.tag_names("申請 条件"), ["申請条件"])


class SearchKeywordsTest(unittest.TestCase):
    """65歳系の語は商材の対象外。検索語.json に残っていても使わない。"""

    def test_drops_65_words_from_the_json(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as d:
            kw = Path(d) / "検索語.json"
            kw.write_text(json.dumps({"keywords": ["退職給付金", "65歳 退職 失業保険",
                                                   "60歳 給付金 申請"]}, ensure_ascii=False),
                          encoding="utf-8")
            with patch.object(auto_research, "KEYWORDS_JSON", kw):
                self.assertEqual(["退職給付金", "60歳 給付金 申請"],
                                 auto_research.search_keywords())

    def test_defaults_have_no_65_words(self) -> None:
        self.assertFalse([k for k in auto_research.DEFAULT_KEYWORDS
                          if auto_research.off_target(k)])


if __name__ == "__main__":
    unittest.main()
