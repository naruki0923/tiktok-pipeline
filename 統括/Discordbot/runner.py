"""既存パイプライン（3_動画生成 / 4_投稿）を subprocess で呼ぶ薄いラッパ。

Bot はここ経由でしか各工程を触らない。工程スクリプト自体は変更しない
（手動運用のフォールバックを常に残す方針）。

LINEbot/runner.py からの変更点は2つ:
  ・make_video に **--title-lines を必ず渡す**（LINE版はこれが抜けていてフックがバラけた）
  ・TikTok投稿のキャプションに **本番_NNN_TikTok.txt**（短い形式）を優先して使う

TikTokは2026-09-09から手動投稿。Botの仕事は「貼る投稿文を渡す」ことと、
5_分析 が回を突合できるよう post_log.csv に行を残すことまで。
"""
from __future__ import annotations

import csv
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import config

if str(config.GEN_SCRIPTS) not in sys.path:   # importlib.reload で読み直しても1回だけ足す
    sys.path.append(str(config.GEN_SCRIPTS))   # target_age（65歳系の判定）だけ借りる
from target_age import off_target  # noqa: E402

# 投稿スロット→予約時刻。**TikTokとYouTubeで時刻が違う**（2026-08-05 社長指示で
# TikTokの朝だけ8:30へ。YouTubeは6:30のまま）。1日2本運用（朝／夜＝18:30）。
SLOTS = {
    "am": {"tiktok": "08:30", "youtube": "06:30"},
    "pm": {"tiktok": "18:30", "youtube": "18:30"},
}
SLOT_WHEN = {"am": "翌朝", "pm": "夜"}
MAX_TITLE_LINES = 3   # タイトルテロップに統合できる上限（台本作成ルール.md）


def slot_time(slot: str, where: str) -> str:
    """その媒体の予約時刻（HH:MM）。"""
    return SLOTS.get(slot, SLOTS["am"]).get(where, SLOTS.get(slot, SLOTS["am"])["youtube"])


def slot_label(slot: str, where: str | None = None) -> str:
    """人に見せる予約時刻。媒体で違うので where を渡せば片方だけを出す。

    where 未指定（＝両方まとめて言う時）は、時刻が違えば両方を併記する。
    「翌朝6:30に出したつもりがTikTokは8:30」と食い違って見えないようにするため。
    """
    when, times = SLOT_WHEN.get(slot, "翌朝"), SLOTS.get(slot, SLOTS["am"])
    if where in times:
        return f"{when}{times[where]}"
    if len(set(times.values())) == 1:
        return f"{when}{next(iter(times.values()))}"
    return f"{when}（TikTok {times['tiktok']}／YouTube {times['youtube']}）"


def _slot_cli(slot: str, where: str) -> list[str]:
    """スロットを post_*.py 共通の --schedule-time / --schedule-days に変換。

    am: 翌日のその時刻。pm: 次の18:30（その時刻まで15分未満なら翌日へ送る。
    TikTokは直近すぎる予約を弾くため）。
    """
    time_str = slot_time(slot, where)
    hh, mm = (int(x) for x in time_str.split(":"))
    if slot == "pm":
        now = datetime.now()
        cutoff = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        days = 0 if now < cutoff - timedelta(minutes=15) else 1
    else:
        days = 1
    return ["--schedule-time", time_str, "--schedule-days", str(days)]


# 工程ログのうち、末尾に無くても必ず残す行（警告と各工程の判定結果）。
_KEEP_LINE = re.compile(r"^(⚠️|❌|✅|\s*\[(BGM|音量|予約|保存)\])")


def _trim_log(text: str, limit: int = 1800) -> str:
    """ログを縮める。ただし序盤の警告行は末尾に関係なく残す。

    単純な ``text[-1800:]`` だと、**序盤に出るBGM・キャプションの警告が落ちる**。
    2026-08-20〜09-04のTikTok投稿は15本ともBGM無しだったが、`manual_fixups` が
    見るのはこの縮めたログなので「BGM追加を確認できず」が届かず、Discordに
    ⚠️が一度も出ないまま公開され続けた（2026-09-05に発覚）。
    """
    if len(text) <= limit:
        return text
    tail = text[-limit:]
    head = text[: len(text) - len(tail)]
    kept = [ln for ln in head.splitlines() if _KEEP_LINE.match(ln)]
    return ("\n".join(kept) + "\n…（中略）…\n" + tail) if kept else tail


def _run(cmd: list[str], cwd: Path, timeout: int) -> tuple[bool, str]:
    """コマンドを実行し (成否, ログ末尾) を返す。

    **caffeinate で包む**。無人実行（既定06:30）はMacが寝ている時間帯で、
    darkwakeの隙にBotが起きて動画生成を始めても途中で再びスリープに入る。
    子プロセスは止まるがtimeoutは実時間で進むので、2026-08-08の本番_040は
    音声だけできた状態で「タイムアウト（2400秒）」になった。
    """
    cmd = ["/usr/bin/caffeinate", "-i", "-m", "-s", *cmd]
    # capture_output のパイプ先では Python の print がブロックバッファリングされる。
    # タイムアウト時にも停止工程を特定できるよう、子Pythonの途中ログを即時に流す。
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    try:
        p = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True,
                           timeout=timeout, env=env)
    except subprocess.TimeoutExpired as e:
        stdout = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        stderr = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        log = _trim_log(stdout + stderr)
        return False, f"タイムアウト（{timeout}秒）" + (f"\n{log}" if log else "")
    except OSError as e:
        return False, f"起動できません: {e}"
    log = (p.stdout or "") + (p.stderr or "")
    return p.returncode == 0, _trim_log(log)


# --- パス ------------------------------------------------------------------
def script_txt(name: str) -> Path:
    return config.SCRIPT_TXT_DIR / f"{name}.txt"


def tiktok_mp4(name: str) -> Path:
    return config.OUTPUT_DIR / f"{name}_TikTok.mp4"


def youtube_mp4(name: str) -> Path:
    return config.OUTPUT_DIR / f"{name}_YouTube.mp4"


def caption_txt(name: str, platform: str = "youtube") -> Path:
    """キャプション。TikTokは短い専用ファイルがあればそれを使う。"""
    if platform == "tiktok":
        tk = config.CAPTION_DIR / f"{name}_TikTok.txt"
        if tk.exists():
            return tk
    return config.CAPTION_DIR / f"{name}.txt"


def tiktok_caption(name: str) -> str:
    """TikTokの投稿欄にそのまま貼る1行。無ければ空文字。

    TikTokは手動投稿にしたので（2026-09-09 社長判断）、Botの仕事は
    「貼る文をそのまま渡す」ことになった。Discordには単独のメッセージで
    素のまま送るので、長押し1回でまるごとコピーできるよう改行は潰して1行で返す。
    """
    p = caption_txt(name, "tiktok")
    if not p.exists():
        return ""
    return " ".join(p.read_text(encoding="utf-8").split())


# 手動投稿ぶんの post_log 行。post_tiktok.py の CONFIRMED_STATUSES とは
# わざと重ねない（あとで `おまかせ投稿` に切り替えた時、重複投稿防止に
# 引っかかって投稿できなくならないように）。
MANUAL_STATUS = "manual"


def off_target_reason(name: str) -> str:
    """65歳系の動画なら引っかかった語を返す。投稿してよければ空文字。

    65歳系は商材の対象外なので作らなくした（2026-09-29 社長判断）が、それ以前に
    作った動画が投稿待ちで残る。番号なしの `投稿` は番号が一番大きい動画を選ぶので、
    うっかり出さないよう投稿の入口でも止める。
    見るのは**いま実際に出るもの**＝台本・タイトル・キャプション。state の角度は見ない
    （`直して` で65歳の部分を消しても角度は作った時のまま残るので、直した動画まで断ってしまう）。
    """
    v = load_state().get("videos", {}).get(name, {})
    texts = [str(v.get("title") or "")]
    for p in (script_txt(name), caption_txt(name, "tiktok"), caption_txt(name, "youtube")):
        if p.exists():
            texts.append(p.read_text(encoding="utf-8"))
    return off_target("\n".join(texts))


def log_manual_tiktok(name: str, caption: str) -> bool:
    """TikTokの投稿文を社長に渡したことを post_log.csv に残す。

    手動投稿にすると post_tiktok.py が走らないので、放っておくとこのログが
    途切れる。5_分析 は post_log の**キャプション→本番_NNN の対応**を使って
    TikTok Studioの実測を回に紐づけているので（`update_results.caption_index`）、
    途切れると新しい回が 実績.tsv に載らず、週次レビューと write_script.py の
    勝ち筋判定が新しいデータを見なくなる。ここが繋がっていないと、
    2026-09-04に直した「重複判定が勝ち筋を弾く」問題がそのまま再発する。

    実際に投稿したかどうかは分からないので status は `manual`（＝渡しただけ）。
    実測そのものはTikTok Studio側から取るので、出さなかった回の行が残っていても
    突合表に載らないだけで害は無い。
    """
    row = [datetime.now().isoformat(timespec="seconds"),
           f"{name}_TikTok.mp4", MANUAL_STATUS, "", caption.replace("\n", " ")]
    try:
        config.POST_LOG.parent.mkdir(parents=True, exist_ok=True)
        new_file = not config.POST_LOG.exists()
        with config.POST_LOG.open("a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(["datetime", "video", "status", "url", "caption"])
            w.writerow(row)
        return True
    except OSError:
        return False   # ログが書けないだけで投稿文の受け渡しは止めない


# post_tiktok.py の CONFIRMED_STATUSES（おまかせで確定まで押せた）と、手動投稿の manual。
# どちらかがあれば「この回はもうTikTokに出ている（か、出すために渡した）」とみなす。
# post_tiktok.py は別の venv なので import せず写している。ずれは test_purge.py が見張る。
TIKTOK_DONE_STATUSES = {MANUAL_STATUS, "予約_auto", "投稿_auto", "予約_semi_auto", "投稿_semi_auto"}


def tiktok_handed_on(name: str) -> str | None:
    """その回の投稿文を前に渡した（または投稿を確定した）日。無ければ None。

    消えた回を作り直して `投稿` すると、手動投稿では投稿文をもう一度渡すことになる。
    YouTube のように止めはしない（出し直しが要る場合もある）が、黙って渡すと
    TikTok に同じ動画が2本並ぶので、前に渡した日を添えて気づけるようにする。
    """
    if not config.POST_LOG.exists():
        return None
    try:
        with config.POST_LOG.open(newline="", encoding="utf-8") as f:
            for row in reversed(list(csv.DictReader(f))):
                if row.get("video") == f"{name}_TikTok.mp4" \
                        and row.get("status") in TIKTOK_DONE_STATUSES:
                    return (row.get("datetime") or "")[:10] or "日付不明"
    except (OSError, csv.Error):
        return None
    return None


# --- 状態（title_lines 等の持ち回り） --------------------------------------
def load_state() -> dict:
    if config.STATE.exists():
        try:
            return json.loads(config.STATE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def save_state(s: dict) -> None:
    config.STATE.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")


def remember(name: str, **fields) -> None:
    """動画1本ぶんのメタ（title_lines・角度・参考URL）を残す。"""
    s = load_state()
    s.setdefault("videos", {}).setdefault(name, {}).update(fields)
    save_state(s)


# 投稿を済ませた回のスレッドを後で閉じる予約。{スレッドID: 閉じる時刻(ISO)}。
# Botを再起動しても忘れないよう state に置く（時計は bot.clock が30秒ごとに見る）。
def _closes(s: dict) -> dict:
    """state の中の閉じる予約。手で壊した等で dict でなければ空にして返す。"""
    if not isinstance(s.get("thread_close"), dict):
        s["thread_close"] = {}
    return s["thread_close"]


def schedule_close(thread_id: int, at: datetime) -> None:
    s = load_state()
    _closes(s)[str(thread_id)] = at.isoformat(timespec="seconds")
    save_state(s)


def cancel_close(thread_id: int) -> None:
    """そのスレッドでまた作業が始まった時に呼ぶ（手直し中に閉じないように）。"""
    s = load_state()
    if _closes(s).pop(str(thread_id), None) is not None:
        save_state(s)


def take_due_closes(now: datetime) -> list[int]:
    """閉じる時刻が来たスレッドIDを返し、予約から消す。

    返した時点で消すのは、閉じるのに失敗（権限不足・スレッド削除済み）しても
    30秒ごとに同じ失敗を繰り返さないため。壊れた値も黙って捨てる。
    """
    s = load_state()
    broken = not isinstance(s.get("thread_close", {}), dict)
    pending = _closes(s)
    due, dropped = [], broken
    for tid, at in list(pending.items()):
        try:
            if datetime.fromisoformat(at) > now:
                continue
            if tid.isdigit():
                due.append(int(tid))
        except (TypeError, ValueError):
            pass
        del pending[tid]
        dropped = True
    if dropped:
        save_state(s)
    return due


def title_lines_for(name: str) -> int:
    """--title-lines に渡す値。state に無ければ整形済み台本から計算する。

    整形済み台本は「句点＝空行」なので、先頭の空行までが1文目＝フック。
    2文目以降は含めない（台本作成ルール.md／上限3）。
    """
    saved = load_state().get("videos", {}).get(name, {}).get("title_lines")
    if isinstance(saved, int) and saved > 0:
        return min(saved, MAX_TITLE_LINES)
    txt = script_txt(name)
    if not txt.exists():
        return 1
    block = 0
    for ln in txt.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            break
        block += 1
    return min(max(block, 1), MAX_TITLE_LINES)


# --- 動画生成 ---------------------------------------------------------------
# フック1文目の行数。過去18本すべて2行、修正後の036が3行。**1行は起こり得ない**
# （＝台本が句読点なしの改行で書かれているサイン。本番_036で実際に起きた）。
HOOK_MIN_LINES, HOOK_MAX_LINES = 2, 3


def hook_block(name: str) -> list[str]:
    """整形済み台本の先頭ブロック＝フックの1文目（句点が空行になっている）。"""
    txt = script_txt(name)
    if not txt.exists():
        return []
    block = []
    for ln in txt.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            break
        block.append(ln.strip())
    return block


def title_problems(name: str, title_lines: int | None = None) -> list[str]:
    """タイトルカードが壊れる条件を機械的に弾く。問題が無ければ空リスト。

    compose_video は**文の境界を無視して先頭 title_lines 行**を1枚にまとめるので、
    ここがズレると必ず事故る。ありうる壊れ方は2つで、どちらもここで捕まえる:
      ・title_lines が小さい → フックがバラけて1行だけのタイトルになる（本番_036）
      ・title_lines が大きい → 2文目（保存煽り）がタイトルに混ざる（本番_032）
    """
    block = hook_block(name)
    if not block:
        return [f"台本が読めない/空: {name}.txt"]
    k = len(block)
    tl = title_lines if title_lines is not None else title_lines_for(name)
    probs = []
    if k < HOOK_MIN_LINES:
        probs.append(
            f"フックの1文目が{k}行しかありません（過去作は全部2〜3行）。"
            f"台本が句読点なしの改行で書かれている疑いがあります → 「{block[0]}」")
    elif k > HOOK_MAX_LINES:
        probs.append(
            f"フックの1文目が{k}行あります（タイトルカードは3行まで）。"
            f"読点を減らすか、文を2つに分けてください")
    want = min(k, MAX_TITLE_LINES)
    if tl != want:
        probs.append(f"--title-lines が {tl} ですが、1文目は{k}行なので {want} であるべきです")
    return probs


def spec_3d(name: str) -> Path:
    """もしも型3D動画の spec（write_moshimo.py が作る）。これがある回は3Dで作る。"""
    return config.SCRIPT_TXT_DIR / f"{name}.3d.json"


def is_3d(name: str) -> bool:
    return spec_3d(name).exists()


# 3Dで作れず旧形式に切り替えた時、ログの先頭に付ける。pipeline がこれを見て社長に知らせる
FALLBACK_MARK = "⚠️ 3Dで作れなかったので、今までの形式（散歩背景）で作りました"


def make_video(name: str) -> tuple[bool, str]:
    """台本 name.txt から TikTok/YouTube 2本を生成。VOICEVOXが前提。

    3D（もしも型）の回は make_3d.py で作り、**失敗したら旧形式（散歩背景）で作り直す**
    （2026-11-17 社長判断。その日の1本を落とさない）。旧形式の時は FALLBACK_MARK を先頭に付ける。
    """
    if not is_3d(name):
        return make_video_classic(name)
    ok, log = make_video_3d(name)
    if ok:
        return True, log
    reason = _short_reason(log)
    # 3Dの1時間のあいだに背景素材が読めなくなっていると、旧形式は許可待ちで最大2時間固まる
    bg = bg_dir_problem()
    if bg:
        return False, f"3Dで作れず、旧形式でも作れません（背景素材）\n[3D] {reason}\n{bg}"
    ok2, log2 = make_video_classic(name)
    if ok2:
        return True, f"{FALLBACK_MARK}\n3Dの失敗理由: {reason}\n\n{log2}"
    return False, f"3Dでも旧形式でも作れませんでした\n[3D] {reason}\n[旧形式]\n{log2}"


def _short_reason(log: str) -> str:
    """3Dのログから、社長に見せる失敗理由の1〜3行。"""
    lines = [ln.strip() for ln in log.strip().splitlines() if ln.strip()]
    pick = [ln for ln in lines if any(k in ln for k in
            ("タイムアウト", "作れません", "失敗", "Error", "エラー", "届きません", "見つかりません"))]
    return " / ".join((pick or lines)[-3:])[:500] or "理由不明"


def make_video_3d(name: str) -> tuple[bool, str]:
    """make_3d.py で3D動画を作る（1時間前後）。2本とも新しく出来ていれば成功。"""
    if not config.MAKE_3D.exists():
        return False, f"3Dの仕組みが見つかりません: {config.MAKE_3D}"
    started = time.time()
    ok, log = _run_group(
        [str(config.VIDEO_PY), str(config.MAKE_3D), str(spec_3d(name)),
         "--name", name, "--out-dir", str(config.OUTPUT_DIR)],
        cwd=config.THREE_D_DIR, timeout=config.RENDER_3D_TIMEOUT)
    fresh = all(p.exists() and p.stat().st_mtime >= started for p in (tiktok_mp4(name), youtube_mp4(name)))
    if ok and not fresh:
        return False, log + "\n動画ファイルが出来ていません"
    return ok, log


def _run_group(cmd: list[str], cwd: Path, timeout: int) -> tuple[bool, str]:
    """_run と同じだが、時間切れの時は孫プロセス（Blender・ffmpeg）までまとめて止める。

    subprocess.run の timeout は直接の子（caffeinate）しか殺さず、Blender が裏で
    書き出しを続けて旧形式の作り直しとCPUを取り合う＆後から mp4 を上書きするため。
    """
    import signal
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    try:
        proc = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-m", "-s", *cmd], cwd=str(cwd),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                env=env, start_new_session=True)
    except OSError as e:
        return False, f"起動できません: {e}"
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, _ = proc.communicate()
        return False, f"タイムアウト（{timeout}秒）\n" + _trim_log(out or "")
    return proc.returncode == 0, _trim_log(out or "")


def make_video_classic(name: str) -> tuple[bool, str]:
    """旧形式（散歩背景）。台本 name.txt から TikTok/YouTube 2本を生成。

    レンダリング前に必ず title_problems() で止める。**タイトルは一番壊れやすく、
    壊れたまま出来上がると人が気づくまで分からない**ので、作らせない方が安全。
    """
    txt = script_txt(name)
    if not txt.exists():
        return False, f"台本が無い: {txt.name}"
    tl = title_lines_for(name)
    probs = title_problems(name, tl)
    if probs:
        return False, ("🚫 タイトルが壊れるので生成を止めました\n"
                       + "\n".join(f"・{p}" for p in probs)
                       + f"\n\n現在のフック1文目:\n" + "\n".join(f"  {b}" for b in hook_block(name)))
    started = time.time()
    ok, log = _run(
        [str(config.VIDEO_PY), "make_video.py", str(txt), "--title-lines", str(tl)],
        cwd=config.VIDEO_SCRIPTS,
        timeout=2400,     # 生成は数分〜。余裕を持って40分
    )
    if not ok and log.startswith("タイムアウト"):
        ok2, log2 = _wait_for_render(name, started)
        if ok2:
            return True, log2
        log = log + "\n" + log2
    return ok, log


# 背景素材が読めるかの下見にかける制限時間。
# 読めれば0.1秒で終わる処理なので、これを超えたら「待たされている」と断じてよい。
BG_CHECK_TIMEOUT = 25


def bg_dir_problem() -> str | None:
    """背景素材フォルダが読めない理由を返す。読めるなら None。

    **音声を作る前に、必ず別プロセスで確かめる。**

    いまの置き場はデスクトップ（make_video.py の DEFAULT_BG_DIR）で、ここもmacOSの保護対象。

    2026-09-10、外付けSSDにあった頃、これが無いせいで丸一日ぶんの生成を落とした。macOSは
    「リムーバブルボリューム内のファイル」の許可を持たないプロセスが
    /Volumes/… に触ると確認ダイアログを出し、**返事があるまで listdir を止める**。
    無人の06:00には誰も押さないので10分待って拒否になり、その繰り返しで
    make_video が `──② 背景素材の選定` の直後から進まなくなる。
    40分のタイムアウト＋90分の猶予を使い切って初めて失敗が分かり、
    自動作り直しでそれを3回繰り返す（1本あたり2時間11分×6回で本番_073〜078が全滅）。

    Bot本体で listdir を試すと同じダイアログに道連れにされるので、子プロセスに
    やらせて timeout で切り上げる。パスの持ち主は make_video.py 側（--check-bg）に
    任せ、ここでは二重に持たない。
    """
    if not config.VIDEO_PY.exists():
        return f"🚫 動画生成のPythonが見つかりません: `{config.VIDEO_PY}`"
    try:
        p = subprocess.run([str(config.VIDEO_PY), "make_video.py", "--check-bg"],
                           cwd=str(config.VIDEO_SCRIPTS), capture_output=True,
                           text=True, timeout=BG_CHECK_TIMEOUT)
    except subprocess.TimeoutExpired:
        return ("🚫 背景素材の中を読めませんでした"
                f"（{BG_CHECK_TIMEOUT}秒待っても返事なし）。動画は作らずに止めます。\n\n"
                "macOSのアクセス許可待ちで固まっている可能性が高いです。\n"
                "・画面に『Pythonが“デスクトップ”フォルダのファイルに"
                "アクセスしようとしています』というダイアログが出ていたら"
                "【許可】を押してください\n"
                "・無人でも動くようにするなら、システム設定 → プライバシーとセキュリティ →\n"
                "　フルディスクアクセス → ＋ →（⌘⇧Gで）次を追加してオンにし、Botを再起動:\n"
                f"```\n{_base_python()}\n```")
    except OSError as e:
        return f"🚫 背景素材の確認を実行できません: {e}"
    if p.returncode != 0:
        return ("🚫 背景素材が使えません。動画は作らずに止めます。\n"
                f"```\n{((p.stdout or '') + (p.stderr or '')).strip()[-800:]}\n```")
    return None


def _base_python() -> str:
    """このBotを動かしている本体のpython（venvのリンク先）。

    macOSの許可はvenvの中のリンクではなく**リンク先の実体**に付くので、
    設定画面に足すべきパスとしてこれを見せる。
    """
    return os.path.realpath(getattr(sys, "_base_executable", None) or sys.executable)


def _wait_for_render(name: str, started: float, grace: int = 5400) -> tuple[bool, str]:
    """タイムアウト後、レンダリングが本当に死んだのかを見に行く。

    タイムアウトの正体は**Macのスリープ**であることが多い（2026-08-08 本番_040、
    2026-08-14 本番_046）。caffeinate を噛ませても、06:30の無人実行は darkwake の
    隙に始まって途中でまた寝るので、子プロセスは止まったまま timeout の実時間だけ進む。
    しかも subprocess.run が殺すのは caffeinate だけで、**ffmpeg は生き残って
    起床後に完成する**（046はタイムアウト報告の3時間半後に出来上がっていた）。
    なので「タイムアウト＝失敗」と即断せず、mp4 が揃うまで grace ぶん待つ。
    """
    want = [tiktok_mp4(name), youtube_mp4(name)]
    deadline = time.time() + grace
    while time.time() < deadline:
        if all(p.exists() and p.stat().st_mtime >= started for p in want):
            time.sleep(20)   # 書き込み完了を待つ
            mins = int((time.time() - started) / 60)
            return True, f"（スリープで中断した様子。{mins}分かかりましたが2本とも完成しています）"
        time.sleep(60)
    return False, "動画も出来ていません（本当に失敗）"


def manual_fixups(log: str) -> list[str]:
    """post_tiktok.py のログから、押す前に人が直す必要がある点を拾う。

    どれも致命傷ではないので処理は続くが、黙って流すと予約日が今日のままだったり
    BGM無しのまま公開されたりする（2026-08-25 本番_055）。Discordに出して気づかせる。
    """
    notes = []
    if "日付 設定失敗" in log or "予約設定に不備" in log:
        notes.append("⚠️ **予約日が入っていません**（今日のままの可能性）。押す前に日付を直してください")
    if "BGM追加を確認できず" in log or "楽曲行が見つからない" in log:
        notes.append("⚠️ **BGMが入っていません**。編集画面で手動追加してください")
    if "キャプション欄が見つかりません" in log or "再入力しても内容が指定と一致" in log:
        notes.append("⚠️ **キャプションが入っていません**。画面で確認してください")
    return notes


# --- 投稿 -------------------------------------------------------------------
def post_tiktok(name: str, auto: bool = False, slot: str = "am") -> tuple[str, str]:
    """TikTokへ予約投稿。(状態, ログ) を返す。

    状態は3つ。**半自動でも「設定できた」と「実際に押された」は別物**なので、
    真偽値ではなく状態で返す（成功と誤報告しないための区別）。
      confirmed … 【投稿予約する】まで確定した
      awaiting  … 設定は完了。確定ボタンは人間待ち（Chromeは開いたまま）
      failed    … 途中で失敗

    auto=False（既定）は社長がChromeで自分で押す運用。押せない時だけ auto=True。
    """
    mp4, cap = tiktok_mp4(name), caption_txt(name, "tiktok")
    if not mp4.exists():
        return "failed", f"動画が無い: {mp4.name}"
    if not cap.exists():
        return "failed", f"キャプションが無い: {cap.name}"
    cmd = [str(config.POST_PY), "post_tiktok.py", str(mp4),
           "--caption-file", str(cap), "--yes", *_slot_cli(slot, "tiktok")]
    if auto:
        cmd.append("--auto")
    ok, log = _run(cmd, cwd=config.POST_SCRIPTS, timeout=1200)
    if not ok:
        return "failed", log
    # post_tiktok.py は確定できた時だけ「確定しました」「確定を確認しました」と出す。
    # どちらもTikTok Studioのコンテンツ一覧に載ったのを見てから出す文言で、
    # 画面遷移だけを根拠にした「確定を検知」は誤報告の元だったので使わない。
    # 半自動で10分待っても押されなかった場合も終了コードは0なので、ログで見分ける。
    if "確定しました" in log or "確定を確認" in log:
        return "confirmed", log
    return ("failed" if auto else "awaiting"), log


def post_youtube(name: str, slot: str = "am") -> tuple[bool, str]:
    """YouTube Shortsへ予約公開（公式API）。"""
    mp4, cap = youtube_mp4(name), caption_txt(name, "youtube")
    if not mp4.exists():
        return False, f"動画が無い: {mp4.name}"
    if not cap.exists():
        return False, f"キャプションが無い: {cap.name}"
    return _run(
        [str(config.POST_PY), "youtube_upload.py", str(mp4),
         "--caption-file", str(cap), *_slot_cli(slot, "youtube")],
        cwd=config.POST_SCRIPTS, timeout=1200,
    )


# youtube_upload.py が「同じ回は上げ済み」で何もせず終えた時に出す印（終了コードは0）
YT_ALREADY_MARK = "既にアップロード済み"
# そのうえで、上げた後に `直して` で作り直した動画だった時の印（直した版は上がっていない）
YT_REBUILT_MARK = "上げた後に作り直されています"


def youtube_already(log: str) -> str | None:
    """上げ済みで飛ばした時はその URL（分からなければ空文字）、上げた時は None。"""
    for line in log.splitlines():
        if YT_ALREADY_MARK in line:
            m = re.search(r"https://\S+", line)
            return m.group(0) if m else ""
    return None


# --- 週次レビュー -----------------------------------------------------------
WEEKLY_TIMEOUT = 1800     # CSV読み込み＋LLM1回ぶん（ブラウザはもう開かない）


# --- TikTok Studio の CSV 受け取り ------------------------------------------
# 週次レビューの実測は、社長が TikTok Studio → アナリティクス → コンテンツ →
# 「データをダウンロード」で落とした Content.csv を Discord に投げたものを使う
# （投稿用Chromeでのスクレイピングはやめた。issue #14）。

def csv_kind(name: str, head: bytes) -> str | None:
    """添付が Studio のどのCSVか。Content（動画ごと）/ Overview（日別）/ それ以外は None。"""
    n = name.lower()
    h = head[:400].decode("utf-8", "ignore").lower()
    if n.startswith("content") or "video link" in h or "video title" in h:
        return "Content"
    if n.startswith("overview") or ("date" in h and "video views" in h):
        return "Overview"
    return None


def save_csv(kind: str, data: bytes, when: datetime | None = None) -> Path:
    """取込/ に日付付きで保存する。

    7日版と60日版を1つのメッセージに2つ付けると同じ秒に来るので、名前が被ったら
    `_2` `_3` を足す（被ったまま書くと1つ目が消える。2026-09-13 のテストで発覚）。
    """
    when = when or datetime.now()
    config.INBOX.mkdir(parents=True, exist_ok=True)
    stem = f"{kind}_{when:%Y%m%d_%H%M%S}"
    path = config.INBOX / f"{stem}.csv"
    n = 1
    while path.exists():
        n += 1
        path = config.INBOX / f"{stem}_{n}.csv"
    path.write_bytes(data)
    return path


def csv_rows(path: Path) -> int:
    """データ行数（見出しを除く）。壊れていても落とさない。"""
    try:
        return max(sum(1 for _ in csv.reader(path.open(encoding="utf-8-sig"))) - 1, 0)
    except OSError:
        return 0


def csv_since(since: datetime) -> Path | None:
    """since 以降に届いた Content*.csv のうち一番新しいもの。無ければ None。"""
    if not config.INBOX.exists():
        return None
    cands = [p for p in config.INBOX.glob("Content*.csv")
             if datetime.fromtimestamp(p.stat().st_mtime) >= since]
    return max(cands, key=lambda p: p.stat().st_mtime) if cands else None


def _last_json(text: str) -> dict:
    """標準出力の最後のJSON行を取る。工程スクリプトの結果はここに載る。"""
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
    return {}


def weekly_review(fetch: bool = True) -> tuple[bool, dict, str]:
    """5_分析/scripts/weekly_review.py を回して (成否, 結果, ログ) を返す。

    分析→検索語・台本方針への反映まで向こうがやる。ここは呼ぶだけ。
    **投稿には触らない**ので、生成と違って社長の合図は要らない。

    weekly_review.py は標準ライブラリだけで動くので Bot と同じ python で呼べる
    （中で使う playwright 入りの venv は向こうが自分で呼び分ける）。
    """
    cmd = ["/usr/bin/caffeinate", "-i", "-m", "-s",
           sys.executable, str(config.WEEKLY_REVIEW)]
    if not fetch:
        cmd.append("--no-fetch")
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    try:
        p = subprocess.run(cmd, cwd=str(config.ANALYSIS_SCRIPTS), capture_output=True,
                           text=True, timeout=WEEKLY_TIMEOUT, env=env)
    except subprocess.TimeoutExpired:
        return False, {}, f"タイムアウト（{WEEKLY_TIMEOUT}秒）"
    except OSError as e:
        return False, {}, f"起動できません: {e}"
    res = _last_json(p.stdout)
    log = _trim_log((p.stderr or "") + (p.stdout or ""))
    if p.returncode != 0 or not res.get("ok"):
        return False, res, res.get("reason", "") or log
    return True, res, log


# --- プレビュー -------------------------------------------------------------
def preview_mp4(name: str) -> Path | None:
    """Discordに添付できるサイズまで落としたプレビューを作る。

    本番動画は70〜80MBありDiscordの添付上限を超えるので、540x960・低ビットレートに
    再エンコードして 8MB 以内に収める。中身の確認用なので画質は割り切る。
    """
    src = tiktok_mp4(name)
    if not src.exists():
        return None
    out = config.CACHE / f"{name}_preview.mp4"
    if out.exists() and out.stat().st_mtime >= src.stat().st_mtime:
        return out
    p = subprocess.run(
        ["ffmpeg", "-y", "-i", str(src),
         "-vf", "scale=540:-2", "-c:v", "libx264", "-preset", "veryfast",
         "-b:v", "700k", "-maxrate", "900k", "-bufsize", "1400k",
         "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", str(out)],
        capture_output=True, text=True, timeout=900,
    )
    if p.returncode != 0 or not out.exists():
        return None
    if out.stat().st_size > config.PREVIEW_MAX_MB * 1024 * 1024:
        return None   # それでも大きいなら添付を諦める（bot側でポスターに切り替える）
    return out


def poster_jpg(name: str, at: float = 1.2) -> Path | None:
    """タイトルカードが写るフレーム。**毎回これをDiscordに添付して目視確認できるようにする。**

    冒頭0秒ちょうどはフェードやSEで読みにくいので少し後ろ（既定1.2秒）を取る。
    動画を再生しなくても1枚見ればタイトルの崩れが分かる。
    """
    src = tiktok_mp4(name)
    if not src.exists():
        return None
    out = config.CACHE / f"{name}_title.jpg"
    if out.exists() and out.stat().st_mtime >= src.stat().st_mtime:
        return out
    subprocess.run(["ffmpeg", "-y", "-ss", str(at), "-i", str(src),
                    "-frames:v", "1", "-q:v", "3", str(out)],
                   capture_output=True, timeout=120)
    return out if out.exists() else None


def latest_ready() -> str | None:
    """投稿できる状態の最新の動画名（TikTok版mp4がある中で番号が一番大きいもの）。"""
    names = sorted(p.stem.replace("_TikTok", "") for p in config.OUTPUT_DIR.glob("本番_*_TikTok.mp4"))
    return names[-1] if names else None


# --- 古い動画の掃除 ---------------------------------------------------------
# 完成動画は1本120MB（TikTok版＋YouTube版）で、放っておくと月に3.5GBずつ溜まる。
# 作ってから PURGE_DAYS 日たった重いファイルだけを消す（投稿したかどうかは問わない。
# 2026-10-05 社長判断）。台本 txt・タイミング json・各種ログは残すので、連番・
# 参考動画の30日再利用禁止・角度の重複判定・二重投稿防止は今までどおり効く。
# 消した動画は txt から `NNN 作って` で作り直せる（背景は変わることがある）。

def purge_globs() -> list[tuple[Path, str]]:
    """消してよい重いファイルの場所と形。ここに無いものは決して消さない。"""
    return [
        (config.OUTPUT_DIR, "本番_*.mp4"),          # 完成動画（TikTok版・YouTube版）
        (config.CACHE, "*_preview.mp4"),            # Discord用の縮小プレビュー
        (config.CACHE, "*_title.jpg"),              # タイトルカードの静止画
        (config.SCRIPT_TXT_DIR, "本番_*.wav"),      # ナレーション（txtから作り直せる）
        (config.SCRIPT_TXT_DIR, "本番_*.mp3"),
    ]


def _video_name(path: Path) -> str:
    """本番_075_TikTok.mp4 → 本番_075。回に紐づかない名前はそのまま返す。"""
    m = re.match(r"本番_\d+", path.name)
    return m.group(0) if m else path.stem


def purge_old(now: datetime | None = None, days: int | None = None) -> list[tuple[str, Path, int]]:
    """作ってから days 日を過ぎたファイルを消し、(回, パス, バイト数) の一覧を返す。

    「作ってから」はファイルの更新時刻で見る（`直して` で作り直した動画はその日から数え直す）。
    1つ消せなくても残りは続け、消せたものだけ PURGE_LOG に残す。
    """
    days = config.PURGE_DAYS if days is None else days
    if days <= 0:
        return []
    now = now or datetime.now()
    cutoff = (now - timedelta(days=days)).timestamp()
    gone: list[tuple[str, Path, int]] = []
    for folder, pattern in purge_globs():
        if not folder.exists():
            continue
        for p in sorted(folder.glob(pattern)):
            try:
                st = p.stat()
                if not p.is_file() or st.st_mtime >= cutoff:
                    continue
                p.unlink()
            except OSError as e:
                print(f"[purge] {p} を消せませんでした: {e}")
                continue
            gone.append((_video_name(p), p, st.st_size))
    if gone:
        _log_purge(gone, now)
    return gone


def _log_purge(gone: list[tuple[str, Path, int]], now: datetime) -> None:
    try:
        config.PURGE_LOG.parent.mkdir(parents=True, exist_ok=True)
        new_file = not config.PURGE_LOG.exists()
        with config.PURGE_LOG.open("a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(["datetime", "video", "file", "bytes"])
            stamp = now.isoformat(timespec="seconds")
            for name, p, size in gone:
                w.writerow([stamp, name, p.name, size])
    except OSError as e:
        print(f"[purge] 削除ログを書けませんでした: {e}")   # 消した事実は変わらないので止めない


def purged_on(name: str) -> str | None:
    """その回の完成動画を掃除で消した日（YYYY-MM-DD）。消していなければ None。

    `投稿 040` の 040 が消えた回なのか、時刻表記の読み違いなのかを見分けるのに使う。
    """
    if not config.PURGE_LOG.exists():
        return None
    try:
        with config.PURGE_LOG.open(newline="", encoding="utf-8") as f:
            for row in reversed(list(csv.DictReader(f))):
                if row.get("file") == tiktok_mp4(name).name:
                    return (row.get("datetime") or "")[:10] or "日付不明"
    except (OSError, csv.Error):
        return None
    return None
