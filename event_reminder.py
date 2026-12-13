import builtins
import csv
from datetime import datetime, timedelta, timezone
import io
import os
import time
import urllib.parse
import tomllib

import requests

# =========================================================
# 1. 設定 & 定数管理
# =========================================================

secrets = {}
if os.path.exists("secrets.toml"):
    with open("secrets.toml", "rb") as f:
        secrets = tomllib.load(f)

DISCORD_BOT_TOKEN = secrets.get("DISCORD_BOT_TOKEN") or os.environ.get("DISCORD_BOT_TOKEN")
SPREADSHEET_ID = (
    secrets.get("SPREADSHEET_ID")
    or os.environ.get("SPREADSHEET_ID")
    or "1TH9mgx62up7EeJGE-YajxwCpQR1LMzr6I3igiQYxzvw"
)
GAS_WEBAPP_URL = secrets.get("GAS_WEBAPP_URL") or os.environ.get("GAS_WEBAPP_URL")
GAS_WEBHOOK_TOKEN = (
    secrets.get("GAS_WEBHOOK_TOKEN")
    or os.environ.get("GAS_WEBHOOK_TOKEN")
    or "bluearchive-schale-secret-2026"
)

SHEET_EVENTS = "ブルアカイベント一覧"

# 投稿先チャンネルID
CHANNEL_GENERAL = "1376909055091671071"          # ブルアカ雑談
CHANNEL_RAID = "1379058754716307516"             # 総力戦・大決戦
CHANNEL_JOINT_FIRING = "1380191122948624517"     # 合同火力演習
CHANNEL_TACTICAL = "1377257209083203614"         # 戦術対抗戦・編成
CHANNEL_FINAL_RESTRICTION = "1386327021704974478" # 制約解除決戦

# カテゴリ別のバトル投稿先マッピング
BATTLE_CHANNEL_MAP = {
    "総力戦": CHANNEL_RAID,
    "大決戦": CHANNEL_RAID,
    "合火演": CHANNEL_JOINT_FIRING,
    "制約解除": CHANNEL_FINAL_RESTRICTION,
    "バトル": CHANNEL_RAID,
}

# カスタムスタンプID
STICKER = {
    "LOVE":          "1580821250626818079",  # ラブ（夜デイリー）
    "RENA":          "1580829044046569532",  # レナ（バトル最終日前日）
    "MAGICAL_REISA": "1580825922313912400",  # マジカルレイサ（イベント開始・スレッド誘導）
    "KANOE":         "1580824433235468288",  # カノエ（イベント終了前日）
    "MIYAKO":        "1569868633989972049",  # ミヤコ（受取期限前日）
    "REISA":         "1574979359591374999",  # レイサ（メンテ予告）
    "ARONA":         "1580966560762429480",  # 紫封筒（ガチャ終了前日）
}

# リアクション用カスタム絵文字
EMOJI = {
    "NO":         "no:1569715709473329232",          # NO!（モモイ）
    "YES":        "yes:1569715675998584903",         # YES!（ミドリ）
    "PURPLE_ENV": "purple_archive:1575147263578083348",  # 紫封筒
    "BLUE_ENV":   "blue_archive:1575147305336709200",    # 青封筒
    "YOSI":       "yosi:1581305058459386019",        #ヨシ！（シロコ）
    
}

JST = timezone(timedelta(hours=9))


def get_now_jst() -> datetime:
    return datetime.now(JST)


def print(*args, **kwargs):
    builtins.print(get_now_jst().strftime("[%H:%M:%S]"), end=" ")
    builtins.print(*args, **kwargs)


def parse_dt(val: str | None) -> datetime | None:
    if not val:
        return None
    s = val.strip().replace("/", "-")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=JST)
        except ValueError:
            continue
    return None


def add_flag(current_flags: str, new_flag: str) -> str:
    items = [x.strip() for x in current_flags.split(",") if x.strip()]
    if new_flag not in items:
        items.append(new_flag)
    return ",".join(items)


# =========================================================
# 2. Discord REST API 送信＆リアクション付与
# =========================================================

def send_discord_message(channel_id: str, content: str, sticker_id: str | None, reaction_emojis: list[str]) -> bool:
    if not DISCORD_BOT_TOKEN:
        print("❌ DISCORD_BOT_TOKEN が未設定です。", flush=True)
        return False

    url = f"https://discord.com/api/v10/channels/{channel_id}/messages"
    headers = {
        "Authorization": f"Bot {DISCORD_BOT_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {"content": content}
    if sticker_id:
        payload["sticker_ids"] = [str(sticker_id)]

    res = requests.post(url, headers=headers, json=payload, timeout=15)
    if res.status_code not in (200, 201):
        print(f"  ⚠️ Discord送信エラー ({res.status_code}): {res.text}", flush=True)
        return False

    msg_id = res.json().get("id")
    if msg_id and reaction_emojis:
        for emoji in reaction_emojis:
            time.sleep(0.4)
            encoded = urllib.parse.quote(emoji)
            r_url = f"https://discord.com/api/v10/channels/{channel_id}/messages/{msg_id}/reactions/{encoded}/@me"
            r_res = requests.put(r_url, headers={"Authorization": f"Bot {DISCORD_BOT_TOKEN}"}, timeout=10)
            if r_res.status_code != 204:
                print(f"  ⚠️ リアクション付与エラー [{emoji}] ({r_res.status_code}): {r_res.text}", flush=True)

    return True


# =========================================================
# 3. メイン判定＆スプレッドシート更新
# =========================================================

def main():
    now = get_now_jst()
    hour = now.hour
    today_str = now.strftime("%Y-%m-%d")
    tomorrow_str = (now + timedelta(days=1)).strftime("%Y-%m-%d")

    print(f"🔔 イベントリマインド判定開始 ({now.strftime('%Y-%m-%d %H:%M:%S')} / {hour}時台)", flush=True)

    # 1. スプレッドシート読み込み
    encoded_sheet = urllib.parse.quote(SHEET_EVENTS)
    csv_url = f"https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}/gviz/tq?tqx=out:csv&sheet={encoded_sheet}"
    res = requests.get(csv_url, timeout=15)
    res.raise_for_status()
    res.encoding = "utf-8"

    reader = csv.DictReader(io.StringIO(res.text))
    daily_events_today = []
    flag_updates = []

    for row in reader:
        status = (row.get("状態") or "").strip()
        if status == "除外":
            continue

        category = (row.get("カテゴリ") or "").strip()
        title = (row.get("タイトル") or "").strip()
        if not title:
            continue

        start_dt = parse_dt(row.get("開始日時"))
        end_dt = parse_dt(row.get("終了日時"))
        ex_end_dt = parse_dt(row.get("受取終了日時"))
        has_daily = str(row.get("デイリー有無") or "").upper() == "TRUE"
        thread_id = (row.get("感想スレッドID") or "").strip()
        orig_flags = (row.get("通知履歴フラグ") or "").strip()
        flags = orig_flags

        start_str = start_dt.strftime("%Y-%m-%d") if start_dt else ""
        start_label = start_dt.strftime("%m/%d %H:%M") if start_dt else ""
        end_str = end_dt.strftime("%Y-%m-%d") if end_dt else ""
        end_label = end_dt.strftime("%m/%d %H:%M") if end_dt else ""
        ex_end_str = ex_end_dt.strftime("%Y-%m-%d") if ex_end_dt else ""
        ex_end_label = ex_end_dt.strftime("%m/%d %H:%M") if ex_end_dt else ""

        is_ongoing = (not start_dt or start_dt <= now) and (not end_dt or end_dt > now)

        # A. 21時台：デイリーミッション対象イベントの収集（ブルアカ雑談へまとめて送信）
        if hour in (21, 22) and has_daily and is_ongoing and f"DAILY_{today_str}" not in flags:
            daily_events_today.append({"title": title, "thread_id": thread_id})
            flags = add_flag(flags, f"DAILY_{today_str}")

        # B. イベント開始時（開始時刻を過ぎた当日中に1回）
        if category == "イベント" and start_dt and start_dt <= now and start_str == today_str and "STARTED" not in flags:
            msg = f"🎉 **イベント開催中！**\n**『{title}』** がスタートしました！（〜{end_label}）"
            if thread_id:
                msg += f"\n💬 ストーリーの感想や攻略メモはこちらのスレッドへどうぞ！ → <#{thread_id}>"
            if send_discord_message(CHANNEL_GENERAL, msg, STICKER["MAGICAL_REISA"], []):
                flags = add_flag(flags, "STARTED")

        # C. メンテナンス予告（開始3時間前〜開始直前に1回）
        if category == "メンテ" and start_dt and start_dt > now and "MAINT_PRE" not in flags:
            diff_hours = (start_dt - now).total_seconds() / 3600.0
            if diff_hours <= 3.0:
                msg = (
                    f"🔧 **メンテナンス予告**\n"
                    f"本日 **{start_label}〜{end_label}** にメンテナンスが予定されています！\n"
                    f"APの溢れやカフェタッチ、戦術対抗戦の消化はお早めにどうぞ先生！"
                )
                if send_discord_message(CHANNEL_GENERAL, msg, STICKER["REISA"], []):
                    flags = add_flag(flags, "MAINT_PRE")

        # D. ガチャ（ピックアップ募集）終了前日（前日21時台に1回）
        if category == "募集" and end_dt and end_dt > now and end_str == tomorrow_str and hour in (21, 22) and "GACHA_LAST" not in flags:
            msg = (
                f"💎 **ピックアップ募集 終了前日リマインド！**\n"
                f"**『{title}』** は **明日 {end_label}** までです！\n"
                f"引き忘れや呼び出しポイント（天井）の交換漏れにご注意ください！"
            )
            if send_discord_message(CHANNEL_GENERAL, msg, STICKER["ARONA"], [EMOJI["PURPLE_ENV"], EMOJI["BLUE_ENV"]]):
                flags = add_flag(flags, "GACHA_LAST")

        # E. イベント終了前日（前日21時台に1回）
        if category == "イベント" and end_dt and end_dt > now and end_str == tomorrow_str and hour in (21, 22) and "END_PRE" not in flags:
            msg = (
                f"⏳ **イベント終了前日リマインド**\n"
                f"**『{title}』** の本編開催は **明日 {end_label}** までです！\n"
                f"AP消化・ストーリー読了・チャレンジミッションの回収はお済みですか？"
            )
            if thread_id:
                msg += f"\n感想スレッド: <#{thread_id}>"
            if send_discord_message(CHANNEL_GENERAL, msg, STICKER["KANOE"], [EMOJI["YOSI"]]):
                flags = add_flag(flags, "END_PRE")

        # F. イベント報酬受取期限前日（前日21時台に1回）
        if ex_end_dt and ex_end_dt > now and ex_end_str == tomorrow_str and hour in (21, 22) and "EXCHANGE_PRE" not in flags:
            msg = (
                f"🎁 **報酬交換・受取期限 前日リマインド**\n"
                f"**『{title}』** のショップ報酬交換は **明日 {ex_end_label}** で終了します！\n"
                f"交換アイテムの取り忘れがないか今のうちにチェックしましょう！"
            )
            if send_discord_message(CHANNEL_GENERAL, msg, STICKER["MIYAKO"], [EMOJI["YOSI"]]):
                flags = add_flag(flags, "EXCHANGE_PRE")

        # G. バトル系（総力戦・大決戦・合火演・制約解除）終了前日（各専用チャンネルへ前日21時台に1回）
        if category in BATTLE_CHANNEL_MAP and end_dt and end_dt > now and end_str == tomorrow_str and hour in (21, 22) and "BATTLE_PRE" not in flags:
            target_battle_ch = BATTLE_CHANNEL_MAP[category]
            msg = (
                f"⚔️ **{category} 終了前日リマインド**\n"
                f"**『{title}』** は **明日 {end_label}** に終了します！\n"
                f"チケットの消化漏れや模擬戦・本番の詰め忘れはありませんか？"
            )
            if send_discord_message(target_battle_ch, msg, STICKER["RENA"], [EMOJI["YOSI"]]):
                flags = add_flag(flags, "BATTLE_PRE")

        if flags != orig_flags:
            flag_updates.append({"title": title, "flags": flags})

    # 21時台のデイリーミッション確認まとめ投稿（ブルアカ雑談へ）
    if hour in (21, 22) and daily_events_today:
        lines = [
            f"・**{ev['title']}**（<#{ev['thread_id']}>）" if ev["thread_id"] else f"・**{ev['title']}**"
            for ev in daily_events_today
        ]
        msg = (
            "🌙 **本日のイベントデイリーミッション確認！**\n"
            "以下のイベントでデイリーミッションが開催中です。受け取り忘れはありませんか？\n"
            + "\n".join(lines)
        )
        send_discord_message(CHANNEL_GENERAL, msg, STICKER["LOVE"], [EMOJI["YOSI"]])

    # 2. 通知履歴フラグをスプレッドシートへ書き戻し
    if flag_updates and GAS_WEBAPP_URL:
        payload = {
            "token": GAS_WEBHOOK_TOKEN,
            "action": "update_flags",
            "updates": flag_updates,
        }
        g_res = requests.post(GAS_WEBAPP_URL, json=payload, timeout=20, allow_redirects=True)
        print(f"  └ [フラグ更新結果] {g_res.text}", flush=True)
    else:
        print("  └ 本時間帯に送信するリマインドはありませんでした。", flush=True)


if __name__ == "__main__":
    main()
