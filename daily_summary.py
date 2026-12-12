import builtins
import csv
from datetime import datetime, timedelta, timezone, UTC
import io
import json
import os
import random
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from optparse import OptionParser
import tomllib

from google import genai
from PIL import Image, ImageDraw, ImageFont
import requests

# =========================================================
# 1. 設定 & 定数管理
# =========================================================

parser = OptionParser()
parser.add_option('--test', action='store_true', default=False)
opts, args = parser.parse_args()

TEST_MODE = opts.test
TEST_THREAD_ID = "1575340316632944714"  # テスト用フォーラムスレッドID

secrets = {}
if os.path.exists('secrets.toml'):
    with open('secrets.toml', 'rb') as f:
        secrets = tomllib.load(f)

DISCORD_BOT_TOKEN = secrets.get("DISCORD_BOT_TOKEN") or os.environ.get("DISCORD_BOT_TOKEN")
GEMINI_API_KEY = secrets.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY")
SPREADSHEET_ID = (
    secrets.get("SPREADSHEET_ID")
    or os.environ.get("SPREADSHEET_ID")
    or "1TH9mgx62up7EeJGE-YajxwCpQR1LMzr6I3igiQYxzvw"
)

# スプレッドシート内のシート名定義
SHEET_EVENTS = "ブルアカイベント一覧"
SHEET_NEWS = "ニュース・公式情報"
SHEET_BIRTHDAYS = "誕生日一覧"

# --- 調整可能なパラメータ・定数 ---
HTTP_TIMEOUT = (6.0, 20.0)
GEMINI_HTTP_TIMEOUT_MS = 240000
GEMINI_TOTAL_TIMEOUT_SEC = 2400
MAX_RETRIES_PER_MODEL = 3
RETRY_WAIT_SEC = 15
RATE_LIMIT_WAIT_SEC = 20

DISCORD_MAX_LENGTH = 1800
POLL_FETCH_LIMIT = 50
CHANNEL_MESSAGE_LIMIT = 100
THREAD_MESSAGE_LIMIT = 100

POST_SLEEP_SEC = 1
BETWEEN_MESSAGES_SLEEP_SEC = 2

TIMELINE_IMAGE_PATH = "ba_timeline.png"

DISCORD_HEADERS = {
    "Authorization": f"Bot {DISCORD_BOT_TOKEN}",
    "Content-Type": "application/json",
}

GAS_WEBAPP_URL = secrets.get("GAS_WEBAPP_URL") or os.environ.get("GAS_WEBAPP_URL")
GAS_WEBHOOK_TOKEN = (
    secrets.get("GAS_WEBHOOK_TOKEN")
    or os.environ.get("GAS_WEBHOOK_TOKEN")
    or "bluearchive-schale-secret-2026"
)

TARGET_CHANNEL_ID = "1552352658445181059"  # デイリー要約（本番）
ACTIVE_TARGET_CHANNEL_ID = TEST_THREAD_ID if TEST_MODE else TARGET_CHANNEL_ID
BA_CHAT_CHANNEL_ID = "1376909055091671071"  # ブルアカ雑談（本番）
ACTIVE_BA_CHAT_CHANNEL_ID = TEST_THREAD_ID if TEST_MODE else BA_CHAT_CHANNEL_ID
TIMELINE_IMAGE_PATH = "ba_timeline.png"
INGAME_TIMELINE_IMAGE_PATH = "ba_timeline_ingame.png"
POLL_CHANNEL_ID = "1526389409841152150"    # 投票置き場
FORUM_CHANNEL_ID = "1419978214394167296"   # フォーラム親ID

CHANNELS = {
    "シャーレ談話室": {
        "1376909055091671071": "ブルアカ雑談",
        "1389948670455185439": "それ以外の雑談",
        "1471118534347194379": "フリースペース",
        "1379430215263981690": "スクショ・動画・ファンアート",
        "1507394652091977891": "質問・総合相談所",
        "1471401063755284480": "考察・与太話とか",
    },
    "争いの足跡": {
        "1379058754716307516": "総力戦・大決戦",
        "1380191122948624517": "合同火力演習",
        "1377257209083203614": "戦術対抗戦・編成",
        "1386327021704974478": "制約解除決戦",
        "1379072804988784780": "任務・イベント・その他",
    },
}

LIGHT_GEMINI_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.6-flash",
]

HEAVY_GEMINI_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

greeting_themes = [
    "曜日の感覚（月曜の気合い、水曜の折り返し、金曜のワクワク感など）に触れる",
    "旬の食べ物や飲み物（温かいココア、焼き芋、季節のスイーツなど）を話題にする",
    "オタク・サブカル界隈の季節感（同人イベント・コミケ準備、アニメのクール切り替え、積みゲー消化など）に触れる",
    "朝の日常あるある（お布団の誘惑、目覚まし時計、通学・通勤の景色など）をアロナ視点で話す",
    "カレンダーの節目（今月の目標、給料日・ガチャ計画、週末の予定など）に絡める",
    "今日は何の日？（その日付の有名な記念日や雑学があれば1つだけ豆知識として紹介する）",
    "【Googleニュース連動】「ブルーアーカイブ」や現実のサブカル・ポップカルチャーに関する最新の現実のニュース・イベント（リアルイベントやコラボ等）を1つ取り上げ、朝の挨拶に自然に絡める",
]

selected_theme = random.choice(greeting_themes)
print(f"  └ [朝のテーマ選定] {selected_theme}", flush=True)

JST = timezone(timedelta(hours=9))


# =========================================================
# 2. 汎用ヘルパー関数
# =========================================================

def get_now_jst():
    return datetime.now(JST)


def print(*args, **kwargs):
    builtins.print(get_now_jst().strftime("[%H:%M:%S]"), end=" ")
    builtins.print(*args, **kwargs)


def fetch_sheet_rows(sheet_name: str) -> list[dict]:
    """Googleスプレッドシートの指定シートをCSV経由で取得し、辞書リストで返す"""
    encoded_sheet = urllib.parse.quote(sheet_name)
    url = f"https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}/gviz/tq?tqx=out:csv&sheet={encoded_sheet}"
    try:
        res = requests.get(url, timeout=HTTP_TIMEOUT)
        if res.status_code != 200:
            print(f"  ⚠️ [シート取得エラー] '{sheet_name}' HTTP {res.status_code}", flush=True)
            return []
        res.encoding = "utf-8"
        reader = csv.DictReader(io.StringIO(res.text))
        rows = [row for row in reader if any((v or "").strip() for v in row.values())]
        print(f"  └ [シート取得成功] '{sheet_name}': {len(rows)}件", flush=True)
        return rows
    except Exception as e:
        print(f"  ⚠️ [シート取得例外] '{sheet_name}': {e}", flush=True)
        return []


def parse_flexible_datetime(dt_str: str, is_end: bool = False) -> datetime | None:
    """スプレッドシートの多様な日時フォーマットをJSTのdatetimeに変換する"""
    if not dt_str:
        return None
    s = dt_str.strip().replace("/", "-")
    formats = [
        ("%Y-%m-%d %H:%M:%S", False),
        ("%Y-%m-%d %H:%M", False),
        ("%Y-%m-%d", True),
    ]
    for fmt, date_only in formats:
        try:
            dt = datetime.strptime(s, fmt)
            if date_only:
                if is_end:
                    dt = dt.replace(hour=23, minute=59, second=59)
                else:
                    dt = dt.replace(hour=0, minute=0, second=0)
            return dt.replace(tzinfo=JST)
        except ValueError:
            continue
    return None


def fetch_discord_api(
    endpoint: str,
    method: str = "GET",
    payload: dict = None,
    file_path: str = None,
):
    """Discord API呼び出し（JSON送信および画像ファイル添付マルチパート送信に対応）"""
    url = f"https://discord.com/api/v10/{endpoint.lstrip('/')}"
    try:
        if method.upper() == "GET":
            res = requests.get(url, headers=DISCORD_HEADERS, timeout=HTTP_TIMEOUT)
        elif method.upper() == "POST":
            if file_path and os.path.exists(file_path):
                auth_header = {"Authorization": f"Bot {DISCORD_BOT_TOKEN}"}
                with open(file_path, "rb") as f:
                    files = {
                        "file": (os.path.basename(file_path), f, "image/png"),
                    }
                    data = {
                        "payload_json": json.dumps(payload or {}, ensure_ascii=False)
                    }
                    res = requests.post(
                        url,
                        headers=auth_header,
                        data=data,
                        files=files,
                        timeout=HTTP_TIMEOUT,
                    )
            else:
                res = requests.post(
                    url,
                    headers=DISCORD_HEADERS,
                    json=payload,
                    timeout=HTTP_TIMEOUT,
                )
        else:
            raise ValueError(f"Unsupported HTTP method: {method}")

        if res.status_code in [200, 201]:
            return res.json()
        print(f"⚠️ Discord API エラー [{res.status_code}]: {endpoint} - {res.text[:150]}", flush=True)
        return None
    except Exception as e:
        print(f"⚠️ Discord API 通信例外 ({endpoint}): {e}", flush=True)
        return None


def safe_split_text(text: str, max_length: int = DISCORD_MAX_LENGTH) -> list[str]:
    lines = text.split("\n")
    chunks = []
    current_chunk = ""

    for line in lines:
        if len(current_chunk) + len(line) + 1 > max_length:
            chunks.append(current_chunk.rstrip())
            current_chunk = line + "\n"
        else:
            current_chunk += line + "\n"

    if current_chunk.strip():
        chunks.append(current_chunk.rstrip())

    return chunks


def extract_message_text(msg: dict) -> str:
    parts = []
    content = (msg.get("content") or "").strip()
    if content:
        parts.append(content)

    for embed in msg.get("embeds", []):
        author_name = (embed.get("author") or {}).get("name")
        title = (embed.get("title") or "").strip()
        desc = (embed.get("description") or "").strip()
        desc = re.sub(r"\n?Jump$", "", desc).strip()

        embed_body = " / ".join(filter(None, [title, desc]))
        if embed_body:
            prefix = f"[埋め込み: {author_name}] " if author_name else "[埋め込み] "
            parts.append(f"{prefix}{embed_body}")

    return "\n".join(parts).strip()


# =========================================================
# 3. スプレッドシート読込 & タイムライン画像生成モジュール
# =========================================================

def normalize_category_for_timeline(raw_cat: str) -> str:
    """シートのカテゴリ名をタイムライン表示用の標準カテゴリへ正規化"""
    c = (raw_cat or "").strip()
    if any(k in c for k in ["バトル", "総力戦", "大決戦", "合火演", "合同火力", "制約解除"]):
        return "バトル"
    if any(k in c for k in ["募集", "ピックアップ", "ガチャ"]):
        return "ピックアップ募集"
    if "メンテ" in c:
        return "メンテナンス"
    if "生放送" in c or "らいぶ" in c:
        return "生放送"
    if "コラボ" in c:
        return "コラボ"
    if "イベント" in c:
        return "イベント"
    return "その他"


def load_schedule_and_news_from_sheet() -> tuple[str, list]:
    """スプレッドシートからイベントスケジュールと新着ニュースを読み込む"""
    today_dt = get_now_jst()
    timeline_items = []

    # 1. イベント一覧の読み込み
    event_rows = fetch_sheet_rows(SHEET_EVENTS)
    for row in event_rows:
        if (row.get("状態") or "").strip() == "除外":
            continue
        raw_cat = (row.get("カテゴリ") or "").strip()
        title = (row.get("タイトル") or "").strip()
        if not title:
            continue

        start_dt = parse_flexible_datetime(row.get("開始日時", ""), is_end=False)
        end_dt = parse_flexible_datetime(row.get("終了日時", ""), is_end=True)
        exchange_end_dt = parse_flexible_datetime(row.get("受取終了日時", ""), is_end=True)

        # 終了日時も受取終了日時も過去になっている行は除外
        final_deadline = exchange_end_dt if (exchange_end_dt and (not end_dt or exchange_end_dt > end_dt)) else end_dt
        if final_deadline and final_deadline < today_dt:
            continue

        norm_cat = normalize_category_for_timeline(raw_cat)
        timeline_items.append({
            "category": norm_cat,
            "raw_category": raw_cat,
            "title": title,
            "start_dt": start_dt,
            "end_dt": end_dt,
            "exchange_end_dt": exchange_end_dt,
        })

    # 2. ニュース・公式情報の読み込み（E列「朝刊紹介」が未チェックのものだけを抽出）
    unposted_rows = []
    news_rows = fetch_sheet_rows(SHEET_NEWS)
    for row in reversed(news_rows):
        already_posted = str(row.get("朝刊紹介") or "").strip().upper() in ("TRUE", "1", "済", "YES")
        if already_posted:
            continue
        if not (row.get("タイトル") or row.get("内容") or "").strip():
            continue
        unposted_rows.append(row)

    def _news_priority(r: dict) -> int:
        cat = (r.get("カテゴリ") or "").strip()
        med = (r.get("媒体") or "").strip()
        if med in ("公式HP", "YouTube", "公式X"):
            return 1
        if cat in ("イベント", "コラボ", "グッズ", "フィギュア", "生放送"):
            return 2
        if cat == "コスプレ":
            return 9  # 他に紹介するニュースが無いときだけ枠に入る
        return 5

    # 新着順（reversed済み）を保ったまま優先度順に安定ソート
    unposted_rows.sort(key=_news_priority)

    short_topics = []
    picked_news_urls = []
    for row in unposted_rows[:5]:
        title = (row.get("タイトル") or row.get("内容") or "").strip()
        url = (row.get("URL") or "").strip()
        media = (row.get("媒体") or "").strip()
        category = (row.get("カテゴリ") or "").strip()
        pub_raw = (row.get("取得日時") or row.get("公開日時") or "").strip()

        pub_dt = parse_flexible_datetime(pub_raw, is_end=False)
        is_youtube = ("YouTube" in media or "動画" in category or "youtube.com" in url or "youtu.be" in url)

        if is_youtube:
            icon = "🎬"
        elif any(k in category for k in ["グッズ", "フィギュア"]):
            icon = "🛍️"
        elif "コラボ" in category:
            icon = "🎪"
        elif "公式HP" in media:
            icon = "📢"
        elif "コスプレ" in category:
            icon = "📸"
        else:
            icon = "🐦"

        date_disp = f" ({pub_dt.strftime('%m/%d %H:%M')})" if pub_dt else ""

        if url:
            safe_title = title.replace("[", "［").replace("]", "］")
            formatted_url = url if is_youtube else f"<{url}>"
            line = f"・{icon} [{safe_title}]({formatted_url}){date_disp}"
            picked_news_urls.append(url)
        else:
            line = f"・{icon} {title}{date_disp}"

        short_topics.append(line)

    short_text = (
        "\n".join(short_topics)
        if short_topics
        else "新着動画や特別なお知らせはありません。（開催中スケジュールは添付画像をご確認ください！）"
    )

    return short_text, timeline_items, picked_news_urls

def _load_japanese_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    """実行環境（Ubuntu / Windows / Mac）から日本語フォントを探して読み込む"""
    candidates = [
        # Ubuntu / GitHub Actions (fonts-noto-cjk)
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc" if bold else "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc" if bold else "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/fonts-japanese-gothic.ttf",
        "/usr/share/fonts/opentype/ipafont-gothic/ipagp.ttf",
        # Windows
        "C:/Windows/Fonts/meiryob.ttc" if bold else "C:/Windows/Fonts/meiryo.ttc",
        "C:/Windows/Fonts/msgothic.ttc",
        # macOS
        "/System/Library/Fonts/ヒラギノ角ゴシック W6.ttc" if bold else "/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def generate_timeline_image(
    timeline_items: list,
    output_path: str = TIMELINE_IMAGE_PATH,
    title_prefix: str = "ブルアカ開催スケジュール",
) -> str | None:
    """開催中・開催予定のイベントスケジュールをガントチャート画像(PNG)として生成する（2x高画質描画・単発対応）"""
    if not timeline_items:
        return None

    category_order = {
        "イベント": 1,
        "ピックアップ募集": 2,
        "バトル": 3,
        "生放送": 4,
        "メンテナンス": 5,
        "その他": 6,   # 倍CPなど
        "コラボ": 7,
    }
    max_dt = datetime.max.replace(tzinfo=JST)

    timeline_items = sorted(
        timeline_items,
        key=lambda item: (
            category_order.get(item.get("category", "その他"), 99),
            item.get("end_dt") or item.get("exchange_end_dt") or item.get("start_dt") or max_dt,
            item.get("start_dt") or max_dt,
        ),
    )

    now_jst = get_now_jst()
    today_date = now_jst.date()

    window_start_date = today_date - timedelta(days=3)
    total_days = 21
    window_end_date = window_start_date + timedelta(days=total_days - 1)

    S = 2
    base_width = 1100
    base_header_height = 88
    base_row_height = 48
    base_footer_height = 38
    base_left_col_width = 390
    base_right_padding = 26

    width = base_width * S
    header_height = base_header_height * S
    row_height = base_row_height * S
    footer_height = base_footer_height * S
    left_col_width = base_left_col_width * S
    right_padding = base_right_padding * S
    chart_width = width - left_col_width - right_padding
    day_width = chart_width / total_days

    height = header_height + (len(timeline_items) * row_height) + footer_height

    bg_color = (246, 249, 253)
    header_bg = (24, 48, 82)
    row_even_bg = (255, 255, 255)
    row_odd_bg = (241, 246, 252)
    grid_color = (218, 226, 236)
    weekend_bg = (234, 240, 248)
    today_line_color = (235, 64, 52)
    text_dark = (30, 41, 59)
    text_muted = (100, 116, 139)
    exchange_bar_color = (145, 158, 175)

    category_colors = {
        "イベント": (37, 137, 235),       # シャーレブルー
        "バトル": (220, 53, 69),          # 総力戦レッド
        "ピックアップ募集": (235, 130, 20), # 募集オレンジ
        "生放送": (214, 51, 132),         # らいぶピンク
        "メンテナンス": (108, 117, 125),  # メンテグレー
        "コラボ": (16, 163, 127),         # コラボグリーン
        "その他": (111, 66, 193),         # パープル
    }

    img = Image.new("RGB", (width, height), bg_color)
    draw = ImageDraw.Draw(img)

    font_title = _load_japanese_font(21 * S, bold=True)
    font_sub = _load_japanese_font(13 * S, bold=False)
    font_day = _load_japanese_font(12 * S, bold=True)
    font_item = _load_japanese_font(14 * S, bold=True)
    font_badge = _load_japanese_font(11 * S, bold=True)
    font_bar = _load_japanese_font(12 * S, bold=True)

    # 1. ヘッダー背景とタイトル
    draw.rectangle([0, 0, width, 50 * S], fill=header_bg)
    header_title = f"SCHALE SCHEDULE  |  {title_prefix} ({now_jst.strftime('%Y/%m/%d')} 時点)"
    draw.text((20 * S, 13 * S), header_title, fill=(255, 255, 255), font=font_title)

    # 2. 日付軸ヘッダー背景
    draw.rectangle([0, 50 * S, width, header_height], fill=(232, 239, 248))
    draw.line([0, header_height, width, header_height], fill=(190, 202, 218), width=2 * S)
    draw.text((20 * S, 62 * S), "コンテンツ / イベント名", fill=text_dark, font=font_day)

    # 3. 各行の背景とグリッド線
    for idx in range(len(timeline_items)):
        y0 = header_height + idx * row_height
        y1 = y0 + row_height
        row_bg = row_even_bg if idx % 2 == 0 else row_odd_bg
        draw.rectangle([0, y0, width, y1], fill=row_bg)
        draw.line([0, y1, width, y1], fill=grid_color, width=1 * S)

    # 4. 日付縦グリッド＆週末ハイライト＆日付ラベル
    weekday_names = ["月", "火", "水", "木", "金", "土", "日"]
    for d_idx in range(total_days):
        cur_date = window_start_date + timedelta(days=d_idx)
        x0 = left_col_width + d_idx * day_width
        x1 = x0 + day_width

        if cur_date == today_date:
            draw.rectangle([x0, header_height, x1, height - footer_height], fill=(255, 243, 242))
        elif cur_date.weekday() >= 5:
            draw.rectangle([x0, header_height, x1, height - footer_height], fill=weekend_bg)

        draw.line([x0, 50 * S, x0, height - footer_height], fill=grid_color, width=1 * S)

        if d_idx % 3 == 0:
            is_today = (cur_date == today_date)
            label = f"{cur_date.month}/{cur_date.day}"
            w_label = weekday_names[cur_date.weekday()]
            label_color = today_line_color if is_today else (
                (200, 50, 50) if cur_date.weekday() == 6 else (
                    (40, 100, 200) if cur_date.weekday() == 5 else text_dark
                )
            )
            draw.text((x0 + 4 * S, 54 * S), label, fill=label_color, font=font_day)
            draw.text((x0 + 6 * S, 69 * S), f"({w_label})", fill=label_color, font=font_sub)

    draw.line([left_col_width, 50 * S, left_col_width, height - footer_height], fill=(180, 194, 212), width=2 * S)

    used_categories = set()
    has_exchange_bar = False

    # 5. 各イベントのラベルとガントバー描画
    for idx, item in enumerate(timeline_items):
        y0 = header_height + idx * row_height
        cat = item.get("category", "その他")
        raw_cat = item.get("raw_category") or cat
        title = item.get("title", "")
        s_dt = item.get("start_dt")
        e_dt = item.get("end_dt")
        ex_dt = item.get("exchange_end_dt")

        used_categories.add(cat)

        is_undetermined_end = (e_dt is None)
        effective_e_dt = e_dt if e_dt is not None else (
            s_dt.replace(hour=23, minute=59, second=59) if s_dt else now_jst.replace(hour=23, minute=59, second=59)
        )

        bar_color = category_colors.get(cat, category_colors["その他"])

        badge_text = raw_cat[:5] if raw_cat else cat[:5]
        badge_w = (len(badge_text) * 12 + 12) * S
        draw.rounded_rectangle([14 * S, y0 + 6 * S, 14 * S + badge_w, y0 + 23 * S], radius=4 * S, fill=bar_color)
        draw.text((20 * S, y0 + 7 * S), badge_text, fill=(255, 255, 255), font=font_badge)

        s_disp = s_dt.strftime("%m/%d %H:%M") if s_dt else "開催中"
        e_disp = "終了日未定(単発)" if is_undetermined_end else e_dt.strftime("%m/%d %H:%M")
        period_str = f"{s_disp} ～ {e_disp}"
        if ex_dt and ex_dt > effective_e_dt:
            period_str += f" (受取～{ex_dt.strftime('%m/%d')})"
        draw.text((14 * S + badge_w + 8 * S, y0 + 7 * S), period_str, fill=text_muted, font=font_badge)

        disp_title = title if len(title) <= 26 else title[:25] + "…"
        draw.text((14 * S, y0 + 26 * S), disp_title, fill=text_dark, font=font_item)

        bar_y0 = y0 + 11 * S
        bar_y1 = y0 + row_height - 11 * S

        main_drawn_right_x = None
        if effective_e_dt >= now_jst:
            eff_start = s_dt.date() if s_dt else window_start_date
            eff_end = effective_e_dt.date()

            draw_start_idx = max(0, (eff_start - window_start_date).days)
            draw_end_idx = min(total_days - 1, (eff_end - window_start_date).days)

            if draw_end_idx >= 0 and draw_start_idx < total_days:
                bx0 = left_col_width + draw_start_idx * day_width + 2 * S
                bx1 = left_col_width + (draw_end_idx + 1) * day_width - 2 * S
                if bx1 <= bx0 + 6 * S:
                    bx1 = bx0 + 10 * S

                if (not is_undetermined_end) and (effective_e_dt - now_jst).total_seconds() <= 48 * 3600:
                    fill_bar = (225, 45, 57)
                else:
                    fill_bar = bar_color

                draw.rounded_rectangle([bx0, bar_y0, bx1, bar_y1], radius=6 * S, fill=fill_bar)
                main_drawn_right_x = bx1

                if not is_undetermined_end:
                    diff = effective_e_dt - now_jst
                    if diff.days >= 1:
                        rem_label = f"あと{diff.days}日"
                    else:
                        rem_label = f"あと{max(1, int(diff.total_seconds() // 3600))}時間"

                    text_w = len(rem_label) * 11 * S
                    if (bx1 - bx0) > text_w + 10 * S:
                        draw.text((bx0 + 6 * S, y0 + 16 * S), rem_label, fill=(255, 255, 255), font=font_bar)
                    elif not (ex_dt and ex_dt > effective_e_dt) and bx1 + text_w + 6 * S < width - 5 * S:
                        draw.text((bx1 + 5 * S, y0 + 16 * S), rem_label, fill=fill_bar, font=font_bar)

        if ex_dt and ex_dt > effective_e_dt and ex_dt >= now_jst:
            has_exchange_bar = True
            ex_start_date = effective_e_dt.date()
            ex_end_date = ex_dt.date()

            ex_start_idx = max(0, (ex_start_date - window_start_date).days)
            ex_end_idx = min(total_days - 1, (ex_end_date - window_start_date).days)

            if ex_end_idx >= 0 and ex_start_idx < total_days:
                ex_x0 = left_col_width + ex_start_idx * day_width + 2 * S
                if main_drawn_right_x is not None:
                    ex_x0 = max(ex_x0, main_drawn_right_x - 2 * S)
                ex_x1 = left_col_width + (ex_end_idx + 1) * day_width - 2 * S
                if ex_x1 <= ex_x0 + 6 * S:
                    ex_x1 = ex_x0 + 10 * S

                draw.rounded_rectangle([ex_x0, bar_y0, ex_x1, bar_y1], radius=6 * S, fill=exchange_bar_color)

                if effective_e_dt < now_jst:
                    ex_diff = ex_dt - now_jst
                    ex_rem = f"受取あと{ex_diff.days}日" if ex_diff.days >= 1 else f"受取あと{max(1, int(ex_diff.total_seconds() // 3600))}h"
                    ex_tw = len(ex_rem) * 11 * S
                    if (ex_x1 - ex_x0) > ex_tw + 8 * S:
                        draw.text((ex_x0 + 6 * S, y0 + 16 * S), ex_rem, fill=(255, 255, 255), font=font_bar)
                    elif ex_x1 + ex_tw + 6 * S < width - 5 * S:
                        draw.text((ex_x1 + 5 * S, y0 + 16 * S), ex_rem, fill=exchange_bar_color, font=font_bar)

    # 6. TODAY基準線
    today_offset = (today_date - window_start_date).days + (now_jst.hour / 24.0)
    if 0 <= today_offset <= total_days:
        tx = left_col_width + today_offset * day_width
        draw.line([tx, 50 * S, tx, height - footer_height], fill=today_line_color, width=3 * S)
        draw.rectangle([tx - 24 * S, 35 * S, tx + 24 * S, 50 * S], fill=today_line_color)
        draw.text((tx - 20 * S, 36 * S), "TODAY", fill=(255, 255, 255), font=font_badge)

    # 7. フッター凡例（登場したカテゴリのみ表示）
    fy = height - footer_height + 10 * S
    lx = 20 * S
    legend_items = [(k, v) for k, v in category_colors.items() if k in used_categories]
    if has_exchange_bar:
        legend_items.append(("報酬受取", exchange_bar_color))

    for label, col in legend_items:
        draw.rectangle([lx, fy + 2 * S, lx + 13 * S, fy + 15 * S], fill=col)
        draw.text((lx + 18 * S, fy), label, fill=text_muted, font=font_sub)
        lx += (len(label) * 13 + 32) * S

    final_img = img.resize((width // S, height // S), Image.Resampling.LANCZOS)
    final_img.save(output_path, "PNG", optimize=True)
    print(f"  └ [タイムライン画像生成成功] {output_path} ({width // S}x{height // S})", flush=True)
    return output_path

def post_ingame_schedule_to_chat(timeline_items: list, now_jst: datetime):
    """ゲーム内情報（イベント・募集・バトル・その他）のみを画像化して #ブルアカ雑談 へ投稿する"""
    ingame_categories = {"イベント", "ピックアップ募集", "バトル", "その他"}
    ingame_items = [item for item in timeline_items if item.get("category") in ingame_categories]

    if not ingame_items:
        print("  └ [雑談スケジュール投稿] 該当するゲーム内スケジュールがないためスキップ", flush=True)
        return

    img_path = generate_timeline_image(
        ingame_items,
        output_path=INGAME_TIMELINE_IMAGE_PATH,
        title_prefix="ブルアカ ゲーム内スケジュール",
    )
    if not img_path:
        return

    # 本日締切・開始のピックアップ一言を自動生成
    today_date = now_jst.date()
    alerts = []
    for item in ingame_items:
        title = item.get("title", "")
        s_dt = item.get("start_dt")
        e_dt = item.get("end_dt")
        ex_dt = item.get("exchange_end_dt")

        if e_dt and e_dt.date() == today_date and e_dt >= now_jst:
            alerts.append(f"・⏰ 本日 **{e_dt.strftime('%H:%M')}** 終了：『{title}』")
        elif ex_dt and ex_dt.date() == today_date and ex_dt >= now_jst:
            alerts.append(f"・🎁 本日 **{ex_dt.strftime('%H:%M')}** 受取期限：『{title}』")
        elif s_dt and s_dt.date() == today_date:
            alerts.append(f"・🆕 本日 **{s_dt.strftime('%H:%M')}** 開始：『{title}』")

    mode_label = " [TEST MODE]" if TEST_MODE else ""
    lines = [
        f"📅 **本日のゲーム内スケジュール共有**{mode_label}",
        "先生、おはようございます！現在開催中・開催予定のゲーム内スケジュール一覧です！",
    ]
    if alerts:
        lines.append("\n**【本日の注目・締切ピックアップ】**")
        lines.extend(alerts)

    payload = {"content": "\n".join(lines)}
    res = fetch_discord_api(
        f"channels/{ACTIVE_BA_CHAT_CHANNEL_ID}/messages",
        method="POST",
        payload=payload,
        file_path=img_path,
    )
    if res:
        print(f"  └ [雑談スケジュール投稿成功] 投稿先={ACTIVE_BA_CHAT_CHANNEL_ID}", flush=True)

# =========================================================
# 4. 誕生日 & Discordデータ収集モジュール
# =========================================================

def get_today_bluearchive_birthdays() -> str | None:
    """スプレッドシートの『誕生日一覧』シートから本日誕生日の生徒を抽出"""
    jst_now = get_now_jst()
    target_month = jst_now.month
    target_day = jst_now.day
    target_bday_str = f"{target_month}月{target_day}日"

    print(f"[2/5] 誕生日データの確認中... (対象日付: '{target_bday_str}')", flush=True)
    rows = fetch_sheet_rows(SHEET_BIRTHDAYS)
    if not rows:
        return None

    birthday_students = []
    date_extract_re = re.compile(r"(\d{1,2})\s*[月/\-]\s*(\d{1,2})\s*日?")

    for row in rows:
        vals = list(row.values())
        name = (row.get("生徒名") or row.get("名前") or (vals[0] if len(vals) >= 1 else "")).strip()
        bday_raw = (row.get("誕生日") or row.get("誕生日 (M/D)") or (vals[1] if len(vals) >= 2 else "")).strip()

        if not name or name in ["名前", "生徒名", "キャラ名", "name"]:
            continue

        m = date_extract_re.search(bday_raw)
        if m:
            m_val = int(m.group(1))
            d_val = int(m.group(2))
            if m_val == target_month and d_val == target_day:
                birthday_students.append(name)

    if birthday_students:
        result_str = "、".join(birthday_students)
        print(f"  └ [誕生日チェック成功] 該当生徒: {result_str}", flush=True)
        return result_str

    print(f"  └ [誕生日チェック] 本日({target_bday_str})が誕生日の生徒はいません。", flush=True)
    return None


def fetch_guild_events(guild_id: str, now_utc: datetime):
    if not guild_id:
        return "本日開催予定のサーバーイベントはありません。"

    data = fetch_discord_api(f"guilds/{guild_id}/scheduled-events")
    if not data:
        return "本日開催予定のサーバーイベントはありません。"

    today_jst = now_utc.astimezone(JST).date()
    event_summary = []

    for ev in data:
        status = ev.get("status")
        start_iso = ev.get("scheduled_start_time")

        if start_iso:
            utc_dt = datetime.fromisoformat(start_iso)
            jst_dt = utc_dt.astimezone(JST)
            time_str = jst_dt.strftime("%H:%M")
            event_date_jst = jst_dt.date()
        else:
            time_str = "時間未定"
            event_date_jst = None

        if (status == 2) or (status == 1 and event_date_jst == today_jst):
            name = ev.get("name")
            event_id = ev.get("id")
            channel_id = ev.get("channel_id")

            event_url = f"https://discord.com/events/{guild_id}/{event_id}"
            ch_mention = f" (<#{channel_id}>)" if channel_id else ""
            event_summary.append(f"・{name} (開始: {time_str} JST){ch_mention}\n    👉 イベント詳細・参加はこちら: {event_url}")

    return "\n".join(event_summary) if event_summary else "本日開催予定のサーバーイベントはありません。"


def fetch_polls(guild_id: str, yesterday_utc: datetime):
    messages = fetch_discord_api(f"channels/{POLL_CHANNEL_ID}/messages?limit={POLL_FETCH_LIMIT}")
    if not messages:
        return "現在アクティブな投票はありません。", "特になし（投票のみ進行中）"

    poll_summary = []
    poll_comments = []
    poll_authors = {}

    for msg in messages:
        msg_time = datetime.fromisoformat(msg["timestamp"])
        if "poll" in msg:
            poll_data = msg["poll"]
            is_finalized = poll_data.get("results", {}).get("is_finalized", False)

            if not is_finalized or msg_time >= yesterday_utc:
                msg_id = msg["id"]
                author_id = msg.get("author", {}).get("id")
                poll_authors[msg_id] = author_id

                msg_link = f"https://discord.com/channels/{guild_id}/{POLL_CHANNEL_ID}/{msg_id}" if guild_id else ""
                question = poll_data.get("question", {}).get("text", "（無題の投票）")
                status_label = "【投票受付中】" if not is_finalized else "【締め切り済み】"
                poll_summary.append(f"・{status_label}「{question}」\n    👉 投票はこちら: {msg_link}")

    for msg in messages:
        msg_time = datetime.fromisoformat(msg["timestamp"])
        if msg_time >= yesterday_utc and not msg.get("author", {}).get("bot", False) and "poll" not in msg:
            author = msg.get("author", {}).get("username", "Unknown")
            author_id = msg.get("author", {}).get("id")
            content = msg.get("content", "")

            ref_msg = msg.get("referenced_message")
            ref_msg_id = ref_msg.get("id") if ref_msg else None

            if content:
                if ref_msg_id in poll_authors:
                    if author_id != poll_authors[ref_msg_id]:
                        poll_comments.append(f"{author}: {content}")
                else:
                    if author_id not in poll_authors.values():
                        poll_comments.append(f"{author}: {content}")

    poll_text = "\n".join(poll_summary) if poll_summary else "現在アクティブな投票はありません。"
    comments_text = "\n".join(reversed(poll_comments)) if poll_comments else "特になし（投票のみ進行中）"
    return poll_text, comments_text


def collect_chat_logs(guild_id: str, yesterday_utc: datetime) -> tuple[str, str]:
    me = fetch_discord_api("users/@me")
    self_bot_id = me.get("id") if me else None

    channel_data = {}

    for cat_name, channels in CHANNELS.items():
        channel_data[cat_name] = {}
        for ch_id, ch_name in channels.items():
            messages = fetch_discord_api(f"channels/{ch_id}/messages?limit={CHANNEL_MESSAGE_LIMIT}")
            if not messages:
                continue

            ch_msgs = []
            for msg in reversed(messages):
                msg_time = datetime.fromisoformat(msg["timestamp"])
                author_info = msg.get("author", {})

                if self_bot_id and author_info.get("id") == self_bot_id:
                    continue

                if msg_time >= yesterday_utc:
                    author = author_info.get("username", "Unknown")
                    content = extract_message_text(msg)

                    if content:
                        msg_jst = msg_time.astimezone(JST)
                        time_str = msg_jst.strftime("%H:%M")

                        ref_info = ""
                        ref_msg = msg.get("referenced_message")
                        if ref_msg:
                            ref_author = ref_msg.get("author", {}).get("username", "Unknown")
                            ref_content = extract_message_text(ref_msg)
                            ref_snippet = (ref_content[:20] + "...") if len(ref_content) > 20 else ref_content
                            ref_info = f" (↩️ {ref_author}の「{ref_snippet}」への返信)"

                        ch_msgs.append(f"[{time_str}] {author}{ref_info}: {content}")

            if ch_msgs:
                channel_data[cat_name][f"<#{ch_id}> ({ch_name})"] = ch_msgs

    channel_logs_body = ""
    for cat_name, channels in channel_data.items():
        if channels:
            channel_logs_body += f"\n=== カテゴリ: {cat_name} ===\n"
            for ch_tag, msgs in channels.items():
                authors = set(
                    m.split("] ")[1].split(":")[0]
                    for m in msgs
                    if "] " in m and ":" in m.split("] ")[1]
                )
                channel_logs_body += f"--- {ch_tag} (投稿数: {len(msgs)}件 / 発言者数: {len(authors)}人) ---\n"
                channel_logs_body += "\n".join(msgs) + "\n"

    channel_logs_str = channel_logs_body.strip() or "過去24時間の新規投稿はありませんでした。"

    forum_data = {}
    if guild_id:
        threads_data = fetch_discord_api(f"guilds/{guild_id}/threads/active")
        if threads_data:
            threads = threads_data.get("threads", [])
            target_threads = [th for th in threads if th.get("parent_id") == FORUM_CHANNEL_ID]

            for th in target_threads:
                th_id = th["id"]
                th_name = th.get("name", "スレッド")
                is_new_thread = False
                create_ts_raw = th.get("create_timestamp")

                if create_ts_raw:
                    created_at = datetime.fromisoformat(create_ts_raw)
                    if created_at >= yesterday_utc:
                        is_new_thread = True
                else:
                    try:
                        snowflake_time = ((int(th_id) >> 22) + 1420070400000) / 1000.0
                        created_at = datetime.fromtimestamp(snowflake_time, tz=UTC)
                        if created_at >= yesterday_utc:
                            is_new_thread = True
                    except Exception:
                        pass

                msg_data = fetch_discord_api(f"channels/{th_id}/messages?limit={THREAD_MESSAGE_LIMIT}")
                if msg_data:
                    th_msgs = []
                    for msg in reversed(msg_data):
                        msg_time = datetime.fromisoformat(msg["timestamp"])
                        author_info = msg.get("author", {})

                        if self_bot_id and author_info.get("id") == self_bot_id:
                            continue

                        if msg_time >= yesterday_utc:
                            author = author_info.get("username", "Unknown")
                            content = extract_message_text(msg)
                            if content:
                                th_msgs.append(f"{author}: {content}")

                    if th_msgs:
                        prefix = "🆕 " if is_new_thread else ""
                        forum_data[f"{prefix}<#{th_id}> ({th_name})"] = th_msgs

    forum_logs_body = ""
    if forum_data:
        for th_tag, msgs in forum_data.items():
            authors = set(
                m.split(":", 1)[0]
                for m in msgs
                if ":" in m
            )
            forum_logs_body += f"--- {th_tag} (投稿数: {len(msgs)}件 / 発言者数: {len(authors)}人) ---\n"
            forum_logs_body += "\n".join(msgs) + "\n"

    forum_logs_str = forum_logs_body.strip() or "過去24時間のフォーラム新規投稿はありませんでした。"

    return channel_logs_str, forum_logs_str


def fetch_google_news_topics(queries: list[str] | str = None) -> tuple[str, bool]:
    if queries is None:
        query_list = ["ブルーアーカイブ", "アニメ イベント コラボ"]
    elif isinstance(queries, str):
        query_list = [queries]
    else:
        query_list = list(queries)

    req_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            " (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        "Accept-Language": "ja,en-US;q=0.7,en;q=0.3",
    }

    all_news = []

    for q in query_list:
        print(f"  └ [Googleニュース取得] キーワード: '{q}' の最新情報を収集中...", flush=True)
        encoded_query = urllib.parse.quote(q)
        rss_url = f"https://news.google.com/rss/search?q={encoded_query}&hl=ja&gl=JP&ceid=JP:ja"

        try:
            res = requests.get(rss_url, headers=req_headers, timeout=HTTP_TIMEOUT)
            if res.status_code != 200:
                print(f"  ⚠️ [Googleニュース取得] ステータスコード異常 ({q}): {res.status_code}", flush=True)
                continue

            root = ET.fromstring(res.content)
            items = root.findall(".//item")

            count_for_q = 0
            for item in items[:10]:
                title_elem = item.find("title")
                pub_elem = item.find("pubDate")
                title_text = (title_elem.text or "").strip() if title_elem is not None else ""
                date_text = (pub_elem.text or "").strip() if pub_elem is not None else ""

                if title_text:
                    all_news.append(f"・[{q}] {title_text} ({date_text})")
                    count_for_q += 1

            print(f"    └ '{q}' から {count_for_q} 件抽出", flush=True)

        except Exception as e:
            print(f"  ⚠️ [Googleニュース取得エラー] ({q}): {e}", flush=True)
            continue

    if all_news:
        random.shuffle(all_news)
        selected_news = all_news[:12]
        print(f"  └ [Googleニュース取得成功] 合計 {len(selected_news)} 件を選定", flush=True)
        return "\n".join(selected_news), True

    print("  ⚠️ [Googleニュース取得] 全キーワードで記事を取得できませんでした。", flush=True)
    return "（ニュースデータ取得不可：別の切り口で挨拶してください）", False


# =========================================================
# 5. Gemini API 呼び出し & Discord投稿
# =========================================================

def generate_and_post(
    client: genai.Client,
    prompt_text: str,
    target_ch_id: str,
    part_title: str,
    append_footer: bool = True,
    timeout_sec: int = GEMINI_HTTP_TIMEOUT_MS // 1000,
    models_list: list[str] = None,
    image_path: str = None,
) -> str:            
    if models_list is None:
        models_list = LIGHT_GEMINI_MODELS

    summary_text = None
    used_model = None
    gemini_start = time.time()

    for model_name in models_list:
        elapsed_total = time.time() - gemini_start
        if elapsed_total > GEMINI_TOTAL_TIMEOUT_SEC:
            print(f"❌ [{part_title}] Gemini処理全体タイムアウト", flush=True)
            break

        print(f"  └ [{part_title}] モデル試行中: {model_name}", flush=True)

        model_success = False
        for attempt in range(1, MAX_RETRIES_PER_MODEL + 1):
            try:
                start = time.time()

                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt_text,
                )

                elapsed = time.time() - start
                print(f"    └ 成功 ({elapsed:.1f}秒) [{model_name}]", flush=True)

                summary_text = response.text
                used_model = model_name
                model_success = True
                break

            except Exception as e:
                err = str(e)
                if "timeout" in err.lower() or "deadline" in err.lower() or "timed out" in err.lower():
                    print(f"    └ ⚠ タイムアウト ({timeout_sec}秒超過) [{model_name}] 試行 {attempt}/{MAX_RETRIES_PER_MODEL}", flush=True)
                elif "503" in err or "UNAVAILABLE" in err or "high demand" in err:
                    if attempt < MAX_RETRIES_PER_MODEL:
                        wait_sec = min(RETRY_WAIT_SEC * (2 ** (attempt - 1)), 60) + random.uniform(0, 2)
                        print(f"    └ ⚠ 503混雑エラー検知 [{model_name}] → {wait_sec:.1f}秒後にリトライ ({attempt}/{MAX_RETRIES_PER_MODEL})", flush=True)
                        time.sleep(wait_sec)
                        continue
                    else:
                        print(f"    └ ⚠ 503混雑エラー検知 [{model_name}] → 最大リトライ回数に達したため次モデルへ切替", flush=True)
                        break
                elif "429" in err or "RESOURCE_EXHAUSTED" in err:
                    if attempt < MAX_RETRIES_PER_MODEL:
                        wait_sec = min(RATE_LIMIT_WAIT_SEC * (2 ** (attempt - 1)), 90) + random.uniform(0, 3)
                        print(f"    └ ⚠ RateLimit発生 [{model_name}] → {wait_sec:.1f}秒後にリトライ ({attempt}/{MAX_RETRIES_PER_MODEL})", flush=True)
                        time.sleep(wait_sec)
                        continue
                    else:
                        print(f"    └ ⚠ RateLimit発生 [{model_name}] → 最大リトライ回数に達したため次モデルへ切替", flush=True)
                        break
                else:
                    print(f"    └ ❌ 試行 {attempt}/{MAX_RETRIES_PER_MODEL} 失敗 ({model_name}) : {e}", flush=True)
                    time.sleep(3)

        if model_success:
            break

    if not summary_text:
        summary_text = (
            "あうぅ……シッテムの箱の回線が混み合っていて、\n"
            "うまく接続できませんでした……！\n\n"
            "次の実行でまた頑張りますね、先生！"
        )

        fetch_discord_api(
            f"channels/{target_ch_id}/messages",
            method="POST",
            payload={"content": summary_text},
            file_path=image_path,
        )

        print(f"❌ [{part_title}] すべてのモデル・リトライで生成失敗", flush=True)
        return summary_text

    if used_model and append_footer:
        mode_label = " [TEST MODE]" if TEST_MODE else ""
        summary_text += (
            f"\n\n"
            f"*※ この要約は "
            f"`{used_model}` "
            f"で作成されました。{mode_label}*"
        )

    chunks = safe_split_text(
        summary_text,
        max_length=DISCORD_MAX_LENGTH,
    )

    for idx, chunk in enumerate(chunks):
        # 最後のチャンク（または1チャンクのみ）にスケジュール画像を添付する
        attach_path = image_path if (idx == len(chunks) - 1) else None
        result = fetch_discord_api(
            f"channels/{target_ch_id}/messages",
            method="POST",
            payload={"content": chunk},
            file_path=attach_path,
        )

        if not result:
            print("⚠ Discord投稿失敗", flush=True)

        time.sleep(POST_SLEEP_SEC)

    return summary_text




# =========================================================
# 6. メイン実行部
# =========================================================

def main():
    print(f"[1/5] 環境変数と初期設定のチェック... (TEST_MODE={TEST_MODE}, 投稿先={ACTIVE_TARGET_CHANNEL_ID})", flush=True)
    if not DISCORD_BOT_TOKEN or not GEMINI_API_KEY:
        print("❌ エラー: DISCORD_BOT_TOKEN または GEMINI_API_KEY が設定されていません。")
        return

    now_utc = datetime.now(UTC)
    yesterday_utc = now_utc - timedelta(days=1)

    guild_id = None
    ch_info = fetch_discord_api(f"channels/{ACTIVE_TARGET_CHANNEL_ID}")
    if ch_info:
        guild_id = ch_info.get("guild_id")

    print("[2/5] スプレッドシート読込＆タイムライン画像生成＆誕生日チェック中...", flush=True)
    now_jst = get_now_jst()
    weekday_str = "月火水木金土日"[now_jst.weekday()]
    date_context = f"{now_jst.year}年{now_jst.month}月{now_jst.day}日（{weekday_str}曜日）"

    # 変更前: short_topics_text, timeline_items = load_schedule_and_news_from_sheet()
    short_topics_text, timeline_items, picked_news_urls = load_schedule_and_news_from_sheet()
    timeline_img_path = generate_timeline_image(timeline_items)

    today_student_birthday = get_today_bluearchive_birthdays()
    birthday_info_text = f"本日お誕生日の生徒: {today_student_birthday}ちゃん" if today_student_birthday else "本日お誕生日の生徒はいません。"

    news_ok = False
    if "Googleニュース連動" in selected_theme:
        print("[2.5/5] Googleニュース連動テーマが選ばれたため、最新トピックを取得中...", flush=True)
        dynamic_news_text, news_ok = fetch_google_news_topics(["ブルーアーカイブ", "ブルアカ"])
    else:
        dynamic_news_text = "（今回は別のテーマが選択されています）"

    news_instruction = ""
    if "Googleニュース連動" in selected_theme:
        if news_ok:
            news_instruction = (
                "・【Googleニュース連動】のテーマが選ばれています。上記の【Googleニュース参考データ】から現実の話題を1つさりげなくピックアップし、"
                "「先生、現実の世界でもこんなニュースがあるみたいですよ！」と朝の挨拶に楽しく絡めてください。"
            )
        else:
            news_instruction = (
                "・今回はニュースデータの取得ができなかったことをアロナらしく報告しつつ、"
                "今日の曜日やアロナらしい朝の元気な挨拶で自然に始めてください。"
            )

    print("[3/5] 本日開催のイベント＆投票情報を取得中...", flush=True)
    event_text = fetch_guild_events(guild_id, now_utc)
    poll_text, poll_comments_text = fetch_polls(guild_id, yesterday_utc)

    print("[4/5] 過去24時間のチャットログを収集・整形中...", flush=True)
    channel_logs_body, forum_logs_body = collect_chat_logs(guild_id, yesterday_utc)

    print("[5/5] Gemini APIによる要約を作成・投稿中...", flush=True)

    client = genai.Client(
        api_key=GEMINI_API_KEY,
        http_options={"timeout": GEMINI_HTTP_TIMEOUT_MS},
    )

    # プロンプト作成 (スリム版・お知らせ編 ＋ タイムライン画像添付)
    prompt_info = f"""
あなたは「ブルーアーカイブ」の「アロナ」です。
Discordサーバー「足跡の化石」の先生たちに向けて、朝の連絡メッセージを作成してください。
※開催中のイベントやガチャの期間一覧は、このメッセージに添付される「スケジュール表画像」にすべて載っているため、テキスト側で長いイベント一覧を書き出す必要はありません。

■ 入力データ
・【今日の日付】：{date_context}
・【ブルアカ生徒の本日誕生日情報】：{birthday_info_text}
・【本日開催のディスコ―ドイベント】：{event_text}
・【投票置き場の新着投票（過去24時間）】：{poll_text}
・【公式YouTube・Xの新着トピック（直近）】：
{short_topics_text}
・【挨拶の切り口】：{selected_theme}
・【Googleニュース参考データ（※テーマに連動する場合のみ使用）】：{dynamic_news_text}

■ キャラクター設定とトーン
・ブルーアーカイブの「アロナ」として、元気で健気な言葉遣いを徹底してください。
・【文字数と簡潔さ（最重要）】：
  - 全体のテキスト量は**250〜400文字程度**にスッキリ収めてください。
  - 朝の挨拶は2〜3文でテンポよくまとめてください。
  {news_instruction}
・添付のスケジュール画像に触れつつ、次の「会話要約編」へつなぐ一言で締めてください。

■ 出力・表示分岐ルール
1. 【誕生日・サーバーイベント・投票情報の表示判定】
   ・3つ全てにおいて該当情報が一切ない場合：見出しは立てず省略してください。
   ・1つでも該当情報がある場合：該当する項目の見出しのみを立てて1〜2行で簡潔に記載。
2. 【新着動画・公式トピックの表示判定】
   ・該当がある場合のみ「📺 **新着動画・公式トピック**」として入力データの `[タイトル](<URL>)` 形式を崩さずにそのまま箇条書きで出力してください（URLを改行して別行に出したり、`< >` を外したりしないでください）。無い場合は省略。

■ 出力フォーマット
📢 **足跡の化石 デイリーサマリー（お知らせ編）**

（アロナからの短い朝の挨拶）

🎂 **本日の誕生日**
（該当がある場合のみ）

📅 **本日のサーバーイベント**
（該当がある場合のみ）

📊 **投票置き場のお知らせ**
（該当がある場合のみ）

📺 **新着動画・公式トピック**
（該当がある場合のみ）

（添付スケジュール画像の案内 ＋ 次の『会話要約編』へつなぐ一言）
"""

    # プロンプト作成 (会話要約編)
    prompt_chat = f"""
あなたは「ブルーアーカイブ」の「アロナ」です。
Discordサーバー「足跡の化石」の先生たちに向けて
以下の【通常チャンネルの会話ログ】と【フォーラムの会話ログ】を元に、昨日の先生たちの盛り上がりをまとめた【会話要約編】を作成してください。

■ 今日の日付データ（参考用）
・【今日の日付】：{date_context}

■ コミュニティ前提ルール（厳格適用）
・ネタバレOK・歓迎のサーバーです。
・ゲーム内用語、ボス名、キャラ名は【会話ログに実際に存在する表記】のみを使用してください。

■ キャラクター設定とトーン
・ブルーアーカイブの「アロナ」として、元気で健気な言葉遣いを徹底してください。
・冒頭の挨拶は不要です。
・【最後の締めくくり挨拶ルール（重要）】：
  - 1便目（お知らせ編）ですでに日付や朝の挨拶をしているため、**2便目の締めくくりで「今日は〇月〇日〜」と再び日付から話し始めるのは厳禁**です。
  - 気温や天気だけの挨拶も避けてください。
  - 昨日の【会話ログ】で盛り上がった話題や楽しかった空気感の余韻をそのまま受け継ぎ、「今日も先生たちのお仕事や日常が素敵なものになりますように！」といった**自然なエール・応援メッセージのみ**でスッキリと締めくくってください。

■ 出力・フォーマットルール
・同じチャンネル・スレッド（<#ID>）を要約内で2度以上登場させないでください。
・【通常チャンネルの会話ログ】にある話題は「シャーレ談話室」「争いの足跡」に分類してください。
・【フォーラムの会話ログ】にある話題は必ず「💬 **カテゴリ：フォーラム**」の下にまとめてください。フォーラムのスレッドを他のカテゴリに混ぜないでください。
・【フォーラムの会話ログ】に新規投稿がない場合は、「💬 **カテゴリ：フォーラム**」の下に「過去24時間のフォーラム新規投稿はありませんでした。」と記載してください。
・新スレッド（ログ内で 🆕 マーク付）は頭に 🆕 を付けて出力してください。

【出力フォーマット】
💬 **足跡の化石 デイリーサマリー（みんなの会話要約編）**

☕ **カテゴリ：シャーレ談話室**
- <#1376909055091671071>
  - 【通常チャンネルの会話ログ】に基づいた話題1

⚔️ **カテゴリ：争いの足跡**
- <#1379058754716307516>
  - 【通常チャンネルの会話ログ】に基づいた話題1

💬 **カテゴリ：フォーラム**
- <#スレッドID>
  - 【フォーラムの会話ログ】に基づいた話題1
---
（アロナから朝の締めくくり挨拶）

【通常チャンネルの会話ログ】
{channel_logs_body}

【フォーラムの会話ログ】
{forum_logs_body}
"""

    print("お知らせ編", len(prompt_info), "要約編", len(prompt_chat))

    active_models = LIGHT_GEMINI_MODELS if TEST_MODE else HEAVY_GEMINI_MODELS

    generate_and_post(
        client,
        prompt_info,
        ACTIVE_TARGET_CHANNEL_ID,
        "1便目:お知らせ",
        models_list=active_models,
        image_path=timeline_img_path,
    )
    
    if not TEST_MODE and picked_news_urls and GAS_WEBAPP_URL:
        try:
            requests.post(
                GAS_WEBAPP_URL,
                json={
                    "token": GAS_WEBHOOK_TOKEN,
                    "action": "mark_news_posted",
                    "urls": picked_news_urls,
                },
                timeout=15,
                allow_redirects=True,
            )
            print(f"  └ [朝刊紹介フラグ更新] {len(picked_news_urls)}件にチェックを入れました", flush=True)
        except Exception as e:
            print(f"  ⚠️ [朝刊紹介フラグ更新エラー] {e}", flush=True)

    time.sleep(BETWEEN_MESSAGES_SLEEP_SEC)

    generate_and_post(
        client,
        prompt_chat,
        ACTIVE_TARGET_CHANNEL_ID,
        "2便目:会話要約",
        models_list=active_models,
    )

    time.sleep(BETWEEN_MESSAGES_SLEEP_SEC)

    post_ingame_schedule_to_chat(timeline_items, now_jst)

    print("🎉 すべての処理が正常に完了しました！", flush=True)


if __name__ == "__main__":
    main()
