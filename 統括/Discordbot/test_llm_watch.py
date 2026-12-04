"""claude CLI のログイン切れを、翌朝の自動生成より先に知らせる（issue #36）。

見るのは4つ。
  ・ログイン切れは1回目で知らせる。ネットの一時的な不調は2回続いたら
  ・同じ切れっぱなしを30秒ごとに鳴らさない（12時間あけて念押し1回）
  ・直ったら「戻りました」を1回だけ出す
  ・確かめる間隔を守る（再起動しても state に残る）。生成の最中は確かめない
"""
import asyncio
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import AsyncMock, patch

import bot
import config
import llm_watch
import runner

NOW = datetime(2026, 12, 4, 22, 0)
EXPIRED = ("claude-cli: claude CLI のログインが切れています（コードの問題ではありません）。"
           "\n元のメッセージ: Failed to authenticate: OAuth session expired")
NETWORK = "claude-cli: claude CLI が失敗: Connection error"


class JudgeTest(TestCase):
    def test_expired_login_alerts_on_the_first_failure(self) -> None:
        st, kind = llm_watch.judge({}, False, EXPIRED, NOW)
        self.assertEqual("alert", kind)
        self.assertEqual(1, st["fails"])

    def test_one_network_hiccup_waits_and_the_second_alerts(self) -> None:
        st, kind = llm_watch.judge({}, False, NETWORK, NOW)
        self.assertEqual("", kind)
        _, kind = llm_watch.judge(st, False, NETWORK, NOW + timedelta(minutes=15))
        self.assertEqual("alert", kind)

    def test_does_not_repeat_until_12_hours_have_passed(self) -> None:
        st, _ = llm_watch.judge({}, False, EXPIRED, NOW)
        st, kind = llm_watch.judge(st, False, EXPIRED, NOW + timedelta(hours=6))
        self.assertEqual("", kind)
        _, kind = llm_watch.judge(st, False, EXPIRED, NOW + timedelta(hours=12))
        self.assertEqual("remind", kind)

    def test_recovery_is_said_once(self) -> None:
        st, _ = llm_watch.judge({}, False, EXPIRED, NOW)
        st, kind = llm_watch.judge(st, True, "claude-cli: 応答あり", NOW + timedelta(minutes=15))
        self.assertEqual("recovered", kind)
        _, kind = llm_watch.judge(st, True, "claude-cli: 応答あり", NOW + timedelta(hours=3))
        self.assertEqual("", kind)

    def test_silent_hiccup_that_clears_says_nothing(self) -> None:
        st, _ = llm_watch.judge({}, False, NETWORK, NOW)
        _, kind = llm_watch.judge(st, True, "claude-cli: 応答あり", NOW + timedelta(minutes=15))
        self.assertEqual("", kind)


class DueTest(TestCase):
    def test_interval_and_quicker_retry_while_failing(self) -> None:
        every = timedelta(hours=3)
        self.assertTrue(llm_watch.is_due({}, NOW, every))
        ok = {"checked_at": NOW.isoformat(), "fails": 0}
        self.assertFalse(llm_watch.is_due(ok, NOW + timedelta(hours=2), every))
        self.assertTrue(llm_watch.is_due(ok, NOW + timedelta(hours=3), every))
        bad = {"checked_at": NOW.isoformat(), "fails": 1}
        self.assertTrue(llm_watch.is_due(bad, NOW + timedelta(minutes=15), every))

    def test_broken_timestamp_counts_as_never_checked(self) -> None:
        self.assertTrue(llm_watch.is_due({"checked_at": "?"}, NOW, timedelta(hours=3)))


class MessageTest(TestCase):
    def test_expired_message_says_how_to_log_in_and_when_it_would_break(self) -> None:
        text = llm_watch.message("alert", EXPIRED, "<@1> ", "06:00")
        self.assertTrue(text.startswith("<@1> 🔑"))
        self.assertIn("claude auth login", text)
        self.assertIn("次の自動生成（06:00）", text)

    def test_network_message_does_not_ask_to_log_in(self) -> None:
        text = llm_watch.message("alert", NETWORK)
        self.assertNotIn("claude auth login", text)
        self.assertIn("答えが返りません", text)


class BotTickTest(TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        old = config.STATE
        config.STATE = Path(self._tmp.name) / "state.json"
        self.addCleanup(setattr, config, "STATE", old)
        bot._llm_task = None

    def run_tick(self, now: datetime, probe=(False, EXPIRED)) -> AsyncMock:
        ch = AsyncMock()

        async def go() -> None:
            await bot.llm_watch_tick(now)
            if bot._llm_task is not None:
                await bot._llm_task

        with patch.object(llm_watch, "probe", return_value=probe), \
                patch.object(bot, "_channel", return_value=ch), \
                patch.object(bot, "mention", return_value="<@1> "):
            asyncio.run(go())
        bot._llm_task = None
        return ch

    def sent(self, ch: AsyncMock) -> list[str]:
        return [c.args[0] for c in ch.send.call_args_list]

    def test_alerts_once_then_stays_quiet_and_reports_recovery(self) -> None:
        ch = self.run_tick(NOW)
        self.assertEqual(1, len(self.sent(ch)))
        self.assertIn("ログインが切れています", self.sent(ch)[0])

        # 15分後もまだ切れている → 黙る
        self.assertEqual([], self.sent(self.run_tick(NOW + timedelta(minutes=15))))
        # 5分後は確かめもしない（間隔内）
        with patch.object(llm_watch, "probe") as probe:
            self.run_tick(NOW + timedelta(minutes=20))
        probe.assert_not_called()
        # ログインし直した後 → 戻りました
        ch = self.run_tick(NOW + timedelta(minutes=30), probe=(True, "claude-cli: 応答あり"))
        self.assertIn("戻りました", self.sent(ch)[0])

    def test_skips_while_making_a_video(self) -> None:
        async def go() -> None:
            async with bot._busy:
                await bot.llm_watch_tick(NOW)

        with patch.object(llm_watch, "probe") as probe:
            asyncio.run(go())
        probe.assert_not_called()
        self.assertIsNone(bot._llm_task)

    def test_off_when_hours_is_zero(self) -> None:
        with patch.object(config, "LLM_CHECK_HOURS", 0), \
                patch.object(llm_watch, "probe") as probe:
            asyncio.run(bot.llm_watch_tick(NOW))
        probe.assert_not_called()

    def test_manual_check_replies_even_when_nothing_changed(self) -> None:
        ch = AsyncMock()
        with patch.object(llm_watch, "probe", return_value=(True, "claude-cli: 応答あり")):
            asyncio.run(bot.check_llm(reply=ch))
        self.assertIn("答えました", ch.send.call_args.args[0])
        self.assertIn("llm_watch", runner.load_state())


if __name__ == "__main__":
    main()
