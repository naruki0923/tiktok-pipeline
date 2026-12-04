"""claude CLI のログイン切れを、翌朝の自動生成より先に知らせる（issue #36）。

見るのは4つ。
  ・ログイン切れは1回目で知らせる。ネットの一時的な不調は2回続いたら
  ・同じ切れっぱなしを30秒ごとに鳴らさない（12時間あけて念押し1回）
  ・直ったら「戻りました」を1回だけ出す
  ・確かめる間隔を守る（再起動しても state に残る）。生成の最中は確かめない
  ・`ログイン確認` は短い形だけ受ける（手直しの指示を横取りしない）。裏の確認と並べて走らせない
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


class StatusTest(TestCase):
    def test_status_line_shows_the_last_result(self) -> None:
        self.assertIn("まだ確かめていません", llm_watch.status_line({}))
        st, _ = llm_watch.judge({}, False, EXPIRED, NOW)
        self.assertIn("12/04 22:00 ⚠️ 応答なし", llm_watch.status_line(st))
        with patch.object(config, "LLM_CHECK_HOURS", 0):
            self.assertIn("オフ", llm_watch.status_line(st))

    def test_hand_edited_state_does_not_break(self) -> None:
        st = {"checked_at": 123, "fails": "x", "alerted_at": None}
        self.assertTrue(llm_watch.is_due(st, NOW, timedelta(hours=3)))
        new, kind = llm_watch.judge(st, False, EXPIRED, NOW)
        self.assertEqual((1, "alert"), (new["fails"], kind))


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


class CommandTest(TestCase):
    def test_only_the_short_forms_are_the_command(self) -> None:
        for text in ("ログイン確認", "ログイン", "ログインチェック", "ログイン確認？", "claude 確認"):
            self.assertTrue(llm_watch.is_command(text), text)

    def test_revise_instruction_mentioning_login_is_not_taken(self) -> None:
        for text in ("036 直して マイナポータルにログインする所を消して",
                     "ログイン画面の話は要らない", "作って ログイン"):
            self.assertFalse(llm_watch.is_command(text), text)


class ApiRouteTest(TestCase):
    def test_api_key_failure_does_not_ask_to_log_in_to_the_cli(self) -> None:
        detail = "api(claude-sonnet-5): Anthropic APIエラー 401: invalid x-api-key"
        _, kind = llm_watch.judge({}, False, detail, NOW)
        text = llm_watch.message(kind, detail)
        self.assertNotIn("claude auth login", text)
        self.assertIn("ANTHROPIC_API_KEY", text)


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

    def test_a_crashed_check_waits_instead_of_retrying_every_30_seconds(self) -> None:
        calls = []

        def probe():
            calls.append(1)
            raise RuntimeError("boom")

        async def go(now) -> None:
            await bot.llm_watch_tick(now)
            if bot._llm_task is not None:
                await bot._llm_task
            bot._llm_task = None

        self.addCleanup(setattr, bot, "_llm_crashed_at", None)
        with patch.object(llm_watch, "probe", side_effect=probe):
            asyncio.run(go(datetime.now()))
            asyncio.run(go(datetime.now() + timedelta(seconds=30)))
            self.assertEqual(1, len(calls))
            asyncio.run(go(datetime.now() + timedelta(minutes=16)))
        self.assertEqual(2, len(calls))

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

    def test_manual_check_waits_for_the_running_one_instead_of_doubling(self) -> None:
        """裏の確認が走っている最中の `ログイン確認` は、もう1回は聞かずにその結果を返す。"""
        ch, home = AsyncMock(), AsyncMock()
        calls = []

        def probe():
            calls.append(1)
            return (False, NETWORK)

        async def go() -> None:
            await bot.llm_watch_tick(NOW)
            await bot.check_llm_now(ch)

        with patch.object(llm_watch, "probe", side_effect=probe), \
                patch.object(bot, "_channel", return_value=home):
            asyncio.run(go())
        bot._llm_task = None
        self.assertEqual(1, len(calls))
        self.assertEqual(1, runner.load_state()["llm_watch"]["fails"])
        self.assertIn("答えが返りませんでした", ch.send.call_args.args[0])
        home.send.assert_not_called()       # 1回だけの不調はチャンネルに知らせない

    def test_manual_check_asks_again_if_the_running_one_left_nothing(self) -> None:
        """待った裏の確認が state を書く前に落ちていたら、古い結果を返さず自分で確かめる。"""
        ch = AsyncMock()

        async def go() -> None:
            async def broken() -> None:     # 落ちて state に何も残さなかった確認
                return None
            bot._llm_task = asyncio.create_task(broken())
            await asyncio.sleep(0)
            await bot.check_llm_now(ch)

        with patch.object(llm_watch, "probe", return_value=(True, "claude-cli: 応答あり")):
            asyncio.run(go())
        bot._llm_task = None
        self.assertIn("答えました", ch.send.call_args.args[0])

    def test_manual_check_replies_even_when_nothing_changed(self) -> None:
        ch = AsyncMock()
        with patch.object(llm_watch, "probe", return_value=(True, "claude-cli: 応答あり")):
            asyncio.run(bot.check_llm_now(ch))
        self.assertIn("答えました", ch.send.call_args.args[0])
        self.assertIn("llm_watch", runner.load_state())


class AutoRunTest(TestCase):
    """切れていると分かっている朝は、自動生成を飛ばして知らせる（社長判断 2026-12-04）。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        old = config.STATE
        config.STATE = Path(self._tmp.name) / "state.json"
        self.addCleanup(setattr, config, "STATE", old)
        bot._llm_task = None

    def fire(self, state: dict, probe=(False, EXPIRED)) -> tuple[AsyncMock, AsyncMock, list]:
        runner.save_state({"llm_watch": state})
        now = datetime.now()
        ch, make, calls = AsyncMock(), AsyncMock(), []

        def fake_probe():
            calls.append(1)
            return probe

        with patch.object(bot, "_auto", return_value={"enabled": True, "time": f"{now:%H:%M}",
                                                     "last_fired": ""}), \
                patch.object(bot, "_save_auto"), \
                patch.object(bot, "_channel", return_value=ch), \
                patch.object(bot, "mention", return_value="<@1> "), \
                patch.object(bot, "close_due_threads", AsyncMock()), \
                patch.object(bot, "purge_tick", AsyncMock()), \
                patch.object(bot, "llm_watch_tick", AsyncMock()), \
                patch.object(bot, "weekly_tick", AsyncMock(return_value=False)), \
                patch.object(bot, "do_make", make), \
                patch.object(llm_watch, "probe", side_effect=fake_probe):
            asyncio.run(bot.clock.coro())
        bot._llm_task = None
        return ch, make, calls

    def broken(self) -> dict:
        st, _ = llm_watch.judge({}, False, EXPIRED, NOW)
        return st

    def test_known_expired_login_skips_the_run_and_says_why(self) -> None:
        ch, make, calls = self.fire(self.broken())
        make.assert_not_called()
        self.assertEqual(1, len(calls))                 # 記録だけで決めず、1回聞き直す
        text = ch.send.call_args.args[0]
        self.assertIn("自動生成を飛ばしました", text)
        self.assertIn("claude auth login", text)

    def test_logged_in_again_since_the_last_check_makes_as_usual(self) -> None:
        _, make, _ = self.fire(self.broken(), probe=(True, "claude-cli: 応答あり"))
        make.assert_called_once()

    def test_healthy_state_makes_without_asking_again(self) -> None:
        st, _ = llm_watch.judge({}, True, "claude-cli: 応答あり", NOW)
        _, make, calls = self.fire(st)
        make.assert_called_once()
        self.assertEqual([], calls)

    def test_one_network_hiccup_is_not_a_reason_to_skip(self) -> None:
        st, _ = llm_watch.judge({}, False, NETWORK, NOW)
        _, make, calls = self.fire(st)
        make.assert_called_once()
        self.assertEqual([], calls)


if __name__ == "__main__":
    main()
