"""claude CLI のログイン切れを、毎朝の自動生成より先に見つける（issue #36）。

台本づくりは `claude` CLI をヘッドレスで呼んでいて、OAuth のセッションが切れると
06:00 の自動生成が台本の手前で落ちる。2026-09-04〜05 と 2026-12-04 にそうなり、
どちらも**切れたと分かったのは翌朝の自動生成が落ちた時**だった。

そこで Bot が普段から（既定3時間おきに）1回だけ短い質問を投げて、答えが返るか見る。
切れていればその場でDiscordに名指しで知らせる。夜のうちに分かれば朝までに直せる。

ここにあるのは「いつ確かめるか」「結果をどう受け止めて何を言うか」だけ。
実際に送るのは bot.py。状態は state.json の `llm_watch` に置く:

    checked_at  最後に確かめた時刻（ISO）。再起動しても間隔を守るため
    fails       続けて失敗した回数
    alerted_at  知らせた時刻（ISO）。空＝今は知らせていない
"""
from __future__ import annotations

import importlib
import re
import sys
from datetime import datetime, timedelta

import config

# 失敗が続いている間は間隔を詰める。ネットの一時的な不調か見極めるのと、
# ログインし直した後に「戻りました」をすぐ出すため。
RETRY_AFTER = timedelta(minutes=15)
# 直らないまま放っておかれた時の再通知の間隔。夜に切れて朝まで鳴り続けないよう長めに取る。
REMIND_AFTER = timedelta(hours=12)

# 人が手を動かすまで直らない失敗。この時は1回目から知らせる（ネットの不調は2回続いたら）。
_HUMAN_WORDS = ("ログイン", "組織", "oauth", "authenticate", "unauthorized", "401",
                "log in", "login")


def probe() -> tuple[bool, str]:
    """台本づくりと同じ経路（2_台本生成/scripts/llm.py）で1回だけ質問して確かめる。

    `claude auth status` ではなく実際に呼ぶのは、selftest と同じ理由:
    コマンドがあるか・ログイン情報があるかではなく、**答えが返るか**が知りたい。
    """
    gen = str(config.GEN_SCRIPTS)
    if gen not in sys.path:
        sys.path.insert(0, gen)
    try:
        import llm  # noqa: PLC0415
        # Bot は何日も動き続けるので、llm.py が直された時に古いまま確かめないよう毎回読み直す
        llm = importlib.reload(llm)
        return llm.check()
    except Exception as e:  # noqa: BLE001
        return False, f"確認できませんでした({e})"


def needs_human(detail: str) -> bool:
    low = detail.lower()
    return any(w in low for w in _HUMAN_WORDS)


def via_api(detail: str) -> bool:
    """従量課金API（ANTHROPIC_API_KEY）の経路か。llm.check() は経路名を先頭に付けて返す。"""
    return detail.startswith("api(")


# `ログイン確認` として受けるのはこの形だけ。「ログイン」を含むだけで拾うと、
# `036 直して マイナポータルにログインする所を消して` のような手直しの指示を横取りする。
_COMMAND = re.compile(r"\s*(ログイン|claude)\s*(確認|チェック|確かめて|見て|大丈夫)?\s*[?？!！。]*\s*",
                      re.IGNORECASE)


def is_command(text: str) -> bool:
    return bool(_COMMAND.fullmatch(text))


def _fails(st: dict) -> int:
    """続けて失敗した回数。state.json を手で直して形が崩れていても 0 として読む。"""
    try:
        return max(int(st.get("fails") or 0), 0)
    except (TypeError, ValueError):
        return 0


def _at(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except (TypeError, ValueError):
        return None


def is_due(st: dict, now: datetime, interval: timedelta) -> bool:
    """確かめる時か。初回・間隔が空いた時。失敗が続いている間は RETRY_AFTER で出直す。"""
    last = _at(st.get("checked_at", ""))
    if last is None:
        return True
    wait = RETRY_AFTER if _fails(st) else interval
    return now - last >= wait


def judge(st: dict, ok: bool, detail: str, now: datetime) -> tuple[dict, str]:
    """確かめた結果から新しい状態と、言うべきこと（"" / alert / remind / recovered）を返す。"""
    new = {"checked_at": now.isoformat(timespec="seconds"), "ok": ok, "detail": detail[:400],
           "fails": 0, "alerted_at": st.get("alerted_at", "")}
    if ok:
        kind = "recovered" if new["alerted_at"] else ""
        new["alerted_at"] = ""
        return new, kind
    new["fails"] = _fails(st) + 1
    if not (needs_human(detail) or new["fails"] >= 2):
        return new, ""          # 1回だけの不調は様子を見る（15分後にもう一度）
    alerted = _at(new["alerted_at"])
    if alerted is None:
        kind = "alert"
    elif now - alerted >= REMIND_AFTER:
        kind = "remind"
    else:
        return new, ""
    new["alerted_at"] = now.isoformat(timespec="seconds")
    return new, kind


def message(kind: str, detail: str, mention: str = "", next_run: str = "") -> str:
    """Discordに出す文。kind は judge の返した値。"""
    if kind == "recovered":
        return "✅ **claude CLI が戻りました**（台本づくりのAIに答えが返ります）。自動生成はこのまま動きます"
    if not kind:
        return ""
    again = "（まだ直っていません）" if kind == "remind" else ""
    when = f"次の自動生成（{next_run}）" if next_run else "次の動画づくり"
    if via_api(detail):
        head = "🔑 **台本づくりのAI（API）に繋がりません**"
        fix = "設定してある `ANTHROPIC_API_KEY` が有効か確かめてください。"
    elif needs_human(detail):
        head = "🔑 **claude CLI のログインが切れています**"
        fix = "Macのターミナルで `claude auth login` を打ち、開いたブラウザでログインしてください。"
    else:
        head = "⚠️ **claude CLI から答えが返りません**（2回続けて）"
        fix = ("ネットにつながっているか、Macのターミナルで "
               "`claude -p \"1+1は？数字だけ答えて\"` が答えるか見てください。")
    return (f"{mention}{head}{again}\n"
            f"台本づくりに使うAIです。このままだと{when}が台本の手前で止まります。\n"
            f"{fix}\n"
            "直ると「✅ 戻りました」とここに出ます（`ログイン確認` ですぐ確かめられます）。\n"
            f"```\n{detail[:400]}\n```")


def is_broken(st: dict) -> bool:
    """切れていると知らせ済みで、まだ戻っていないか（自動生成を飛ばす判断に使う）。"""
    return bool(st.get("alerted_at")) and _fails(st) > 0


def skip_message(st: dict, at: str, mention: str = "") -> str:
    """切れている朝に自動生成を飛ばした時の文。"""
    detail = str(st.get("detail", ""))
    why = ("台本づくりのAI（API）に繋がらないため" if via_api(detail) else
           "claude CLI のログインが切れているため" if needs_human(detail) else
           "台本づくりのAI（claude CLI）から答えが返らないため")
    fix = ("`ANTHROPIC_API_KEY` を直したら" if via_api(detail) else
           "`claude auth login` でログインし直したら" if needs_human(detail) else
           "答えが返るようになったら")
    return (f"{mention}⏭ **{at} の自動生成を飛ばしました** — {why}（作っても台本の手前で止まるので）。\n"
            f"{fix} `作って` で今日の1本を作れます")


def reply(ok: bool, detail: str) -> str:
    """`ログイン確認` への返事（知らせることが無い時）。"""
    if ok:
        return f"✅ claude CLI は答えました（{detail}）"
    return ("⚠️ claude CLI から答えが返りませんでした。15分後にもう一度確かめます\n"
            f"```\n{detail[:400]}\n```")


def status_line(st: dict) -> str:
    """`状態` に添える1行。"""
    if config.LLM_CHECK_HOURS <= 0:
        return "🔑 ログイン確認: オフ"
    last = _at(st.get("checked_at", ""))
    if last is None:
        return f"🔑 ログイン確認: {config.LLM_CHECK_HOURS:g}時間おき（まだ確かめていません）"
    mark = "⚠️ 応答なし" if _fails(st) else "✅ 応答あり"
    return (f"🔑 ログイン確認: {config.LLM_CHECK_HOURS:g}時間おき"
            f"（最後 {last:%m/%d %H:%M} {mark}）")
