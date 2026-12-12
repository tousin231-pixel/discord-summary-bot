import builtins
import csv
from datetime import datetime, timedelta, timezone
import io
import json
import os
import random
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
import tomllib

from bs4 import BeautifulSoup
from google import genai
from google.genai import types
import requests

# =========================================================
# 1. 設定 & 定数管理
# =========================================================

secrets = {}
if os.path.exists("secrets.toml"):
    with open("secrets.toml", "rb") as f:
        secrets = tomllib.load(f)

GEMINI_API_KEY = secrets.get("GEMINI_API_KEY") or os.environ.get("GEMINI_API_KEY")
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
SHEET_NEWS = "ニュース・公式情報"
GOOGLE_NEWS_TOPIC_RSS_URL = "https://news.google.com/rss/topics/CAAqKAgKIiJDQkFTRXdvTkwyY3ZNVEZ4ZVc0ek56ZGlNaElDYW1Fb0FBUAE?hl=ja&gl=JP&ceid=JP:ja"

HTTP_TIMEOUT = (6.0, 20.0)
GEMINI_HTTP_TIMEOUT_MS = 240000
MAX_RETRIES_PER_MODEL = 3
RETRY_WAIT_SEC = 15

DISCORD_BOT_TOKEN = secrets.get("DISCORD_BOT_TOKEN") or os.environ.get("DISCORD_BOT_TOKEN")
FORUM_CHANNEL_ID = "1419978214394167296"  # 雑多フォーラム親ID

GEMINI_MODELS = [
    "gemini-4-hydrogen",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ja,en-US;q=0.7,en;q=0.3",
}

JST = timezone(timedelta(hours=9))


def get_now_jst() -> datetime:
    return datetime.now(JST)


def print(*args, **kwargs):
    builtins.print(get_now_jst().strftime("[%H:%M:%S]"), end=" ")
    builtins.print(*args, **kwargs)


# =========================================================
# 2. スプレッドシート現在値の読込（前回データ引き継ぎ用）
# =========================================================

def load_current_events_from_sheet() -> list[dict]:
    """現在のスプレッドシート『ブルアカイベント一覧』を読み込み、前回データとして取得する"""
    encoded_sheet = urllib.parse.quote(SHEET_EVENTS)
    url = f"https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}/gviz/tq?tqx=out:csv&sheet={encoded_sheet}"
    try:
        res = requests.get(url, timeout=HTTP_TIMEOUT)
        if res.status_code != 200:
            print(f"  ⚠️ [シート読込] HTTP {res.status_code} のため初回扱いで進めます", flush=True)
            return []
        res.encoding = "utf-8"
        reader = csv.DictReader(io.StringIO(res.text))
        events = []
        for row in reader:
            title = (row.get("タイトル") or "").strip()
            if not title:
                continue
            events.append({
                "status": (row.get("状態") or "").strip(),
                "category": (row.get("カテゴリ") or "イベント").strip(),
                "title": title,
                "start_dt": (row.get("開始日時") or "").strip() or None,
                "end_dt": (row.get("終了日時") or "").strip() or None,
                "exchange_end_dt": (row.get("受取終了日時") or "").strip() or None,
                "has_daily": str(row.get("デイリー有無") or "").upper() == "TRUE",
                "thread_id": (row.get("感想スレッドID") or "").strip() or None,
                "note": (row.get("補足・メモ") or "").strip() or None,
                "url": (row.get("URL") or "").strip() or None,
            })
        print(f"  └ [既存シート読込成功] 現在 {len(events)} 件のイベントを保持中", flush=True)
        return events
    except Exception as e:
        print(f"  ⚠️ [既存シート読込エラー] {e}", flush=True)
        return []


def load_recent_news_titles(limit: int = 35) -> list[str]:
    """現在の『ニュース・公式情報』シートの直近タイトルを取得（重複防止用）"""
    encoded_sheet = urllib.parse.quote(SHEET_NEWS)
    url = f"https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}/gviz/tq?tqx=out:csv&sheet={encoded_sheet}"
    try:
        res = requests.get(url, timeout=HTTP_TIMEOUT)
        if res.status_code != 200:
            return []
        res.encoding = "utf-8"
        reader = csv.DictReader(io.StringIO(res.text))
        titles = [(row.get("タイトル") or "").strip() for row in reader if (row.get("タイトル") or "").strip()]
        return titles[-limit:]
    except Exception:
        return []


# =========================================================
# 3. データ収集モジュール (1:Wiki優先 + 2〜5:公式API/YT/X/RSS補完)
# =========================================================

def fetch_wiki_events() -> dict:
    """1. bluearchive.wikiru.jp から開催中・開催予定のイベント・募集・生放送を取得（最優先ソース）"""
    base_url = "https://bluearchive.wikiru.jp/"
    urls_to_check = [
        ("イベント一覧", f"{base_url}?%E3%82%A4%E3%83%99%E3%83%B3%E3%83%88%E4%B8%80%E8%A6%A7"),
        ("トップページ", base_url),
    ]

    extracted_items = []
    seen_texts = set()
    any_success = False

    for page_label, url in urls_to_check:
        try:
            res = requests.get(url, headers=BROWSER_HEADERS, timeout=HTTP_TIMEOUT)
            if res.status_code != 200:
                print(f"  ⚠️ [Wiki取得:{page_label}] HTTP {res.status_code}", flush=True)
                continue

            any_success = True
            res.encoding = res.apparent_encoding or "utf-8"
            soup = BeautifulSoup(res.text, "html.parser")
            body_div = soup.find("div", id="body") or soup

            def _extract_from_tag(tag, section_hint: str = ""):
                t = tag.get_text(separator=" ", strip=True)
                if not t or len(t) < 5:
                    return
                has_period = ("～" in t or "~" in t)
                has_broadcast = any(k in t for k in ["生放送", "ブルアカらいぶ", "配信"]) and re.search(r"\d{1,2}/\d{1,2}", t)
                if not (has_period or has_broadcast):
                    return
                if any(k in t for k in ["過去のイベント", "終了したイベント", "キヴォトス巡回踏査"]):
                    return
                if t in seen_texts:
                    return
                seen_texts.add(t)

                link_url = url
                a_tag = tag.find("a", href=True)
                if a_tag:
                    href = a_tag["href"]
                    if href.startswith("http"):
                        link_url = href
                    elif href.startswith("?"):
                        link_url = f"{base_url}{href}"

                extracted_items.append({
                    "source_section": section_hint or page_label,
                    "raw_text": t,
                    "url": link_url,
                })

            target_headings = ["開催中のイベント", "開催予定", "開催中", "ピックアップ", "生放送", "スケジュール", "報酬受け取り", "報酬交換"]
            stop_headings = ["過去のイベント", "終了したイベント", "常設"]

            for h in body_div.find_all(["h2", "h3", "h4", "p", "strong"]):
                h_text = h.get_text(strip=True)
                if any(k in h_text for k in target_headings) and not any(s in h_text for s in stop_headings):
                    curr = h
                    while curr:
                        curr = curr.find_next_sibling()
                        if not curr:
                            break
                        c_text = curr.get_text()
                        if any(s in c_text for s in stop_headings):
                            break
                        if curr.name in ["h2", "h3", "h4"] and not any(k in c_text for k in target_headings):
                            break

                        items = curr.find_all(["li", "tr"])
                        if not items and curr.name in ["li", "tr", "p"]:
                            items = [curr]
                        for item in items:
                            _extract_from_tag(item, section_hint=h_text[:20])

            time.sleep(0.5)
        except Exception as e:
            print(f"  ⚠️ [Wiki取得エラー:{page_label}] {e}", flush=True)

    if not any_success:
        print("  ⚠️ [Wiki取得] 全ページ取得失敗 → 公式HP・既存シートから保険で補完します", flush=True)
        return {"status": "error", "reason": "fetch_failed", "items": []}

    if not extracted_items:
        print("  ⚠️ [Wiki取得] 該当行0件 → 公式HP・既存シートから保険で補完します", flush=True)
        return {"status": "empty", "reason": "no_items_parsed", "items": []}

    print(f"  └ [Wiki取得成功] {len(extracted_items)} 件のイベント・予定行を抽出（最優先ソース）", flush=True)
    return {"status": "ok", "items": extracted_items}


def fetch_official_news(limit: int = 12) -> list[dict]:
    """2. 公式HP APIからお知らせ・メンテナンス詳細を取得"""
    list_api_url = f"https://api-web.bluearchive.jp/api/news/list?typeId=0&pageNum={limit}&pageIndex=1"
    results = []

    try:
        res = requests.get(list_api_url, headers=BROWSER_HEADERS, timeout=HTTP_TIMEOUT)
        res.raise_for_status()
        data = res.json()
        rows = (data.get("data") or {}).get("rows") or (data.get("data") or {}).get("list") or data.get("data") or []

        for item in rows[:limit]:
            news_id = item.get("id")
            category = item.get("title") or "お知らせ"
            summary_title = item.get("summary") or item.get("title") or "タイトル不明"

            pub_time_raw = item.get("publishTime")
            pub_time = ""
            if pub_time_raw:
                try:
                    if isinstance(pub_time_raw, (int, float)):
                        ts = pub_time_raw / 1000.0 if pub_time_raw > 1e11 else pub_time_raw
                        pub_time = datetime.fromtimestamp(ts, tz=JST).strftime("%Y-%m-%d %H:%M")
                    else:
                        dt = datetime.fromisoformat(str(pub_time_raw).replace("Z", "+00:00"))
                        pub_time = dt.astimezone(JST).strftime("%Y-%m-%d %H:%M")
                except Exception:
                    pub_time = str(pub_time_raw)

            detail_url = f"https://bluearchive.jp/news/newsJump/{news_id}" if news_id else ""
            body_text_clean = ""

            if news_id:
                try:
                    detail_api_url = f"https://api-web.bluearchive.jp/api/news/detail?id={news_id}"
                    d_res = requests.get(
                        detail_api_url,
                        headers=BROWSER_HEADERS,
                        timeout=HTTP_TIMEOUT,
                        allow_redirects=False,
                    )
                    if d_res.status_code == 200:
                        d_json = d_res.json()
                        news_obj = (d_json.get("data") or {}).get("news") or {}
                        content_html = news_obj.get("content") or ""
                        if content_html:
                            text = re.sub(r"<br\s*/?>", "\n", content_html, flags=re.IGNORECASE)
                            text = re.sub(r"</p>", "\n", text, flags=re.IGNORECASE)
                            text = re.sub(r"<[^>]+>", "", text)
                            text = text.replace("&nbsp;", " ").replace("&amp;", "&")
                            text = re.sub(r"\n{2,}", "\n", text).strip()
                            body_text_clean = text
                    time.sleep(0.25)
                except Exception as de:
                    print(f"  ⚠️ 詳細取得スキップ (id={news_id}): {de}", flush=True)

            results.append({
                "id": news_id,
                "category": category,
                "title": summary_title,
                "published": pub_time,
                "url": detail_url,
                "body_text": body_text_clean[:1500],
            })

        print(f"  └ [公式HP取得] {len(results)} 件取得完了", flush=True)
    except Exception as e:
        print(f"  ⚠️ 公式HP取得エラー: {e}", flush=True)

    return results


def fetch_official_youtube(limit: int = 8) -> list[dict]:
    """3. 公式YouTubeチャンネルのRSSから最新動画・生放送枠を取得"""
    channel_id = "UCmgf8DJrAXFnU7j3u0kklUQ"
    rss_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    results = []

    try:
        res = requests.get(rss_url, headers=BROWSER_HEADERS, timeout=HTTP_TIMEOUT)
        res.raise_for_status()
        root = ET.fromstring(res.content)
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        entries = root.findall("atom:entry", ns)

        for entry in entries[:limit]:
            title_el = entry.find("atom:title", ns)
            pub_el = entry.find("atom:published", ns)
            link_el = entry.find("atom:link", ns)

            title = title_el.text.strip() if title_el is not None and title_el.text else ""
            pub_raw = pub_el.text.strip() if pub_el is not None and pub_el.text else ""
            link = link_el.attrib.get("href", "") if link_el is not None else ""

            pub_jst = ""
            if pub_raw:
                dt = datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
                pub_jst = dt.astimezone(JST).strftime("%Y-%m-%d %H:%M")

            results.append({"published": pub_jst, "title": title, "url": link})

        print(f"  └ [YouTube RSS取得] {len(results)} 件取得完了", flush=True)
    except Exception as e:
        print(f"  ⚠️ YouTube RSS取得エラー: {e}", flush=True)

    return results


def _fetch_article_meta_desc(article_url: str) -> str:
    """期間・予約締切情報が含まれそうな記事ページの meta description を軽く補完取得する"""
    try:
        r = requests.get(article_url, headers=BROWSER_HEADERS, timeout=(4.0, 8.0), allow_redirects=True)
        if r.status_code != 200:
            return ""
        r.encoding = r.apparent_encoding or "utf-8"
        soup = BeautifulSoup(r.text, "html.parser")
        for attr in [{"name": "description"}, {"property": "og:description"}]:
            tag = soup.find("meta", attrs=attr)
            if tag and tag.get("content"):
                return re.sub(r"\s+", " ", tag["content"]).strip()[:300]
    except Exception:
        pass
    return ""


def fetch_google_rss_queries() -> list[dict]:
    """4. 公式Xポスト & 5. ブルアカ関連ニュース（素の検索RSS + トピックRSS + 重複除去 + 期間補完）"""
    feeds = [
        {
            "label": "公式Xポスト",
            "url": "https://news.google.com/rss/search?q=site%3Ax.com%2FBlue_ArchiveJP&hl=ja&gl=JP&ceid=JP:ja",
            "limit": 25,
        },
        {
            "label": "Googleニュース(ブルーアーカイブ)",
            "url": f"https://news.google.com/rss/search?q={urllib.parse.quote('ブルーアーカイブ')}&hl=ja&gl=JP&ceid=JP:ja",
            "limit": 25,
        },
        {
            "label": "Googleニュース(ブルアカ)",
            "url": f"https://news.google.com/rss/search?q={urllib.parse.quote('ブルアカ')}&hl=ja&gl=JP&ceid=JP:ja",
            "limit": 25,
        },
    ]

    if GOOGLE_NEWS_TOPIC_RSS_URL and "ここにトピックIDを貼る" not in GOOGLE_NEWS_TOPIC_RSS_URL:
        feeds.append({
            "label": "Googleニューストピック(ブルーアーカイブ)",
            "url": GOOGLE_NEWS_TOPIC_RSS_URL,
            "limit": 45,
        })

    results = []
    seen_norm_titles = set()
    detail_fetch_count = 0
    period_keywords = ["特設展", "ポップアップ", "コラボ", "予約", "受注", "開催", "ブース", "スタンプラリー", "グッズ"]

    def _norm_news_title(t: str) -> str:
        t = re.sub(r"\s*[-－―|｜]\s*[^-－―|｜]+$", "", t)
        return re.sub(r"[\s「」『』【】()（）・：:!?！？]", "", t).lower()

    for idx, feed in enumerate(feeds):
        if idx > 0:
            time.sleep(1.5)

        try:
            res = requests.get(feed["url"], headers=BROWSER_HEADERS, timeout=HTTP_TIMEOUT)
            if res.status_code != 200:
                print(f"  ⚠️ Google RSS HTTP {res.status_code} ({feed['label']})", flush=True)
                continue

            root = ET.fromstring(res.content)
            items = root.findall(".//item")

            articles = []
            for el in items[:feed["limit"]]:
                title = (el.findtext("title") or "").strip()
                if not title:
                    continue

                norm_t = _norm_news_title(title)
                if norm_t in seen_norm_titles:
                    continue
                seen_norm_titles.add(norm_t)

                desc_raw = el.findtext("description") or ""
                desc = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", desc_raw)).strip()[:300]
                link = (el.findtext("link") or "").strip()
                pub_date = (el.findtext("pubDate") or "").strip()

                # 公式X以外で期間情報がありそうな記事（最大8件まで）は meta description を補完して終了日を取りやすくする
                if (
                    feed["label"] != "公式Xポスト"
                    and link
                    and detail_fetch_count < 8
                    and any(k in title for k in period_keywords)
                ):
                    meta_desc = _fetch_article_meta_desc(link)
                    if meta_desc and meta_desc not in desc:
                        desc = f"{desc} / {meta_desc}".strip(" /")
                    detail_fetch_count += 1
                    time.sleep(0.25)

                articles.append({
                    "title": title,
                    "description": desc,
                    "link": link,
                    "pubDate": pub_date,
                })

            results.append({"category": feed["label"], "articles": articles})
            print(f"  └ [Google RSS取得: {feed['label']}] {len(articles)} 件抽出（重複除外後）", flush=True)
        except Exception as e:
            print(f"  ⚠️ Google RSS取得エラー ({feed['label']}): {e}", flush=True)

    return results


def fetch_forum_threads() -> list[dict]:
    if not DISCORD_BOT_TOKEN:
        return []
    headers = {"Authorization": f"Bot {DISCORD_BOT_TOKEN}"}
    try:
        ch_res = requests.get(f"https://discord.com/api/v10/channels/{FORUM_CHANNEL_ID}", headers=headers, timeout=HTTP_TIMEOUT)
        guild_id = ch_res.json().get("guild_id") if ch_res.status_code == 200 else None
        if not guild_id:
            return []
        th_res = requests.get(f"https://discord.com/api/v10/guilds/{guild_id}/threads/active", headers=headers, timeout=HTTP_TIMEOUT)
        if th_res.status_code != 200:
            return []
        return [
            {"id": th["id"], "name": th.get("name", "")}
            for th in th_res.json().get("threads", [])
            if th.get("parent_id") == FORUM_CHANNEL_ID
        ]
    except Exception:
        return []


def match_threads_to_events(events: list[dict], threads: list[dict]) -> list[dict]:
    if not threads:
        return events

    def _norm(s: str) -> str:
        s = re.sub(r"【[^】]+】|\[[^\]]+\]", "", s)
        return re.sub(r"[\s ・〜～!！?？\-―_（）()「」『』]", "", s).lower()

    norm_threads = [(th["id"], th["name"], _norm(th["name"])) for th in threads if len(_norm(th["name"])) >= 3]
    for ev in events:
        if ev.get("thread_id"):
            continue
        ev_norm = _norm(ev.get("title", ""))
        if len(ev_norm) < 3:
            continue
        for th_id, th_name, th_norm in norm_threads:
            if ev_norm in th_norm or th_norm in ev_norm:
                ev["thread_id"] = th_id
                print(f"  └ [スレッド自動紐付け] 『{ev['title']}』 → #{th_name} ({th_id})", flush=True)
                break
    return events


# =========================================================
# 4. Gemini API による情報精査・構造化（新シートスキーマ対応）
# =========================================================

def refine_with_gemini(
    raw_data: dict,
    prev_events: list[dict],
    recent_news_titles: list[str],
    now_jst_str: str,
) -> dict | None:
    if not GEMINI_API_KEY:
        print("❌ GEMINI_API_KEY が設定されていません。", flush=True)
        return None

    client = genai.Client(
        api_key=GEMINI_API_KEY,
        http_options={"timeout": GEMINI_HTTP_TIMEOUT_MS},
    )

    wiki_ok = raw_data.get("wiki_events", {}).get("status") == "ok"
    source_priority_instruction = (
        """- **【最優先】`wiki_events`（wikiru.jp）の取得に成功しています！**
    - ゲーム内イベント・開催予定イベント・総力戦・大決戦・合火演・ガチャ・公式生放送の開催期間や名称は、**`wiki_events` の情報を最優先**として採用してください。
    - Wikiに年号が省略されている日付は、現在日時【""" + now_jst_str + """】を基準に正しい年（年跨ぎ含む）を補完してください。"""
        if wiki_ok
        else """- **⚠️ 今回は Wiki（wikiru.jp）からの取得が失敗しました。**
    - **【現在のスプレッドシート登録データ（`prev_events`）】** をベースとして引き継ぎつつ、今回取得した **`official_news`（公式HP詳細）** と照らし合わせて更新してください。"""
    )

    prev_json_str = json.dumps(prev_events, ensure_ascii=False) if prev_events else "なし（初回実行）"
    recent_news_str = json.dumps(recent_news_titles, ensure_ascii=False) if recent_news_titles else "なし"
    raw_json_str = json.dumps(raw_data, ensure_ascii=False)

    prompt = f"""
あなたは「ブルーアーカイブ」の情報整理アシスタントです。
現在日時（JST）は【{now_jst_str}】です。
【現在のスプレッドシート登録データ】をベースにしつつ、【今回の収集生データ】から最新情報を統合・精査し、スプレッドシートへ書き込むためのJSONのみを出力してください。Markdownのコードブロック（```json 等）は付けず、純粋なJSON文字列のみを返してください。

【情報ソースの優先順位】
{source_priority_instruction}

【精査・抽出ルール】
1. **events（『ブルアカイベント一覧』シートへ書き込む全スケジュール）**
  - 既存の `prev_events` にある項目は、終了日時（または受取終了日時）が現在日時【{now_jst_str}】を過ぎていない限り引き継いで残してください（`thread_id`、`note`、`url` が入っている場合はそのまま引き継ぐ）。
  - `category` は必ず次のいずれかから最も適切なものを1つ選んでください：
    `イベント` / `募集` / `総力戦` / `大決戦` / `合火演` / `制約解除` / `バトル` / `倍CP` / `メンテ` / `生放送` / `コラボ` / `その他`
  - **リアルイベント・コラボ・期間限定グッズ/展示の抽出（重要）**:
    - `rss_topics` から、開催期間や開始日・予約締切日が明確なリアルイベント、特設展、ポップアップストア、コラボグッズ販売、スマートウォッチ/コラボ商品受注などを抽出し、`コラボ` カテゴリとして登録してください。
    - `description` や `title` に終了日・予約締切日（「12月19日から2027年1月31日まで」「○月○日まで受付」など）が書かれている場合は、必ず `end_dt`（`YYYY-MM-DD 23:59`）に入れてください。本当に終了日が未定・記載なしの場合のみ `null` にしてください。
  - **URL（`url`）と補足（`note`）の出力**:
    - `url` には必ずその項目の情報元URL（Wiki URL、公式HP URL、公式X URL、またはニュース記事URL）を入れてください（`null` にしない）。
    - 開催場所（例：アニメイト秋葉原ANNEX 7F）や簡潔な補足があれば `note` に入れ、特になければ `null`。
  - **報酬受取期間（`exchange_end_dt`）の抽出（重要）**:
    - ストーリーイベント等で「イベント開催期間」と別に「報酬交換期間」が記載されている場合、`end_dt` にイベント本編の終了日時、`exchange_end_dt` に報酬交換期間の終了日時を入れてください（1行にまとめる）。該当がない場合は `null`。
  - **デイリーミッション有無（`has_daily`）の判定**:
    - イベント詳細文（`body_text`）やWikiテキストに「デイリーミッション」の記載があるイベントは `true`、それ以外は `false`。
  - 日時はすべて `YYYY-MM-DD HH:mm` 形式に統一してください（日単位のコラボ等は開始 `00:00`、終了 `23:59`）。

2. **news（『ニュース・公式情報』シートへ追記する新着トピック）**
  - `official_news`、`youtube_videos`、`rss_topics` から、直近7日以内の主要トピックを**最大30件**まで抽出してください（グッズ・フィギュア・一番くじ・動画・公式告知など）。
  - **【重要】`ブルアカイベント一覧` との重複除外**:
    - 上記 `events` に登録したコラボ・特設展・受注販売・イベントや、すでに【現在のスプレッドシート登録データ（イベント一覧）】に載っているものと同一トピックの記事は、`news` 側には重複登録しないでください。
  - **【重要】公式Xと公式HPの重複統合（公式HP優先）**:
    - 同じピックアップ募集、同じイベント紹介、同じメンテナンス告知などが「公式X」と「公式HP」の両方にある場合は、**「公式HP」のみを採用し、「公式X」側は重複として除外**してください（「詳しくは公式HPへ」のような誘導ポストも同様）。
    - また、【直近登録済みニュースタイトル一覧】にすでに同一内容の告知が登録されている場合も重複登録しないでください。
  - **【重要】別トピックとして必ず分けて登録するもの**:
    - 同じ生徒やイベントが題材であっても、目的が異なる以下のものは統合せず**別々の行**として登録してください：
      1. 「生徒紹介（立ち絵・プロフィール）」と「生徒紹介・スキル編（動画）」
      2. 「生徒紹介 / イベント告知」と「サイン色紙などのプレゼントキャンペーン」
      3. 「開催予告」と「開催開始（別日に出た場合）」
  - **【重要】複数メディアの重複統合**:
    - 同じグッズ・同じフィギュアについて複数のニュースメディアが報じている場合は、**最も情報量が詳しく具体的な1記事のみ**を採用し、他メディアの同内容記事は重複として除外してください。
    - 個人ブログや単なる攻略サイトの記事は除外してください。
  - **分類ルール**:
    - `media`（媒体）：`公式HP` / `YouTube` / `公式X` / `メディア` のいずれか
    - `category`（カテゴリ）：`イベント` / `募集` / `メンテ` / `生放送` / `グッズ` / `コラボ` / `フィギュア` / `キャンペーン` / `漫画・動画` / `コスプレ` / `その他` から最も適切なものを1つ選択

【出力JSONスキーマ】
{{
  "events": [
    {{
      "category": "イベント",
      "title": "イベントやコンテンツの正式名称",
      "start_dt": "YYYY-MM-DD HH:mm または null",
      "end_dt": "YYYY-MM-DD HH:mm または null",
      "exchange_end_dt": "YYYY-MM-DD HH:mm または null",
      "has_daily": true,
      "thread_id": "既存thread_id または null",
      "note": "開催場所や補足メモ または null",
      "url": "情報元URL"
    }}
  ],
  "news": [
    {{
      "fetched_at": "YYYY-MM-DD HH:mm",
      "media": "公式HP | YouTube | 公式X | メディア",
      "category": "イベント | 募集 | メンテ | 生放送 | グッズ | コラボ | フィギュア | キャンペーン | 漫画・動画 | コスプレ | その他",
      "title": "タイトルまたはポスト要約",
      "url": "URL"
    }}
  ]
}}

【現在のスプレッドシート登録データ（イベント一覧）】
{prev_json_str}

【直近登録済みニュースタイトル一覧】
{recent_news_str}

【今回の収集生データ】
{raw_json_str}
"""

    for model_name in GEMINI_MODELS:
        print(f"  └ [Gemini精査] モデル試行中: {model_name}", flush=True)
        for attempt in range(1, MAX_RETRIES_PER_MODEL + 1):
            try:
                start = time.time()
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        temperature=0.1,
                        response_mime_type="application/json",
                    ),
                )
                elapsed = time.time() - start
                parsed = json.loads(response.text)
                print(f"✨ Gemini精査・マージ成功 ({model_name} / {elapsed:.1f}秒 / 試行{attempt}回目)", flush=True)
                return parsed

            except Exception as e:
                err = str(e)
                if ("503" in err or "429" in err or "UNAVAILABLE" in err or "RESOURCE_EXHAUSTED" in err) and attempt < MAX_RETRIES_PER_MODEL:
                    wait_sec = RETRY_WAIT_SEC + random.uniform(0, 3)
                    print(f"  ⚠️ Gemini一時混雑 ({model_name} / 試行{attempt}回目) → {wait_sec:.1f}秒後にリトライします...", flush=True)
                    time.sleep(wait_sec)
                    continue

                print(f"  ⚠️ Geminiモデル失敗 ({model_name} / 試行{attempt}回目): {e}", flush=True)
                if attempt < MAX_RETRIES_PER_MODEL:
                    time.sleep(5)
                else:
                    break

    return None


# =========================================================
# 5. GAS Webアプリ経由でスプレッドシートへ書き込み
# =========================================================

def push_to_google_sheet_via_gas(clean_data: dict) -> bool:
    if not GAS_WEBAPP_URL:
        print("❌ GAS_WEBAPP_URL が設定されていないためスプレッドシートへ書き込めません。", flush=True)
        return False

    payload = {
        "token": GAS_WEBHOOK_TOKEN,
        "action": "sync_all",
        "events": clean_data.get("events", []),
        "news": clean_data.get("news", []),
    }

    try:
        res = requests.post(
            GAS_WEBAPP_URL,
            json=payload,
            timeout=(10.0, 30.0),
            allow_redirects=True,
        )
        if res.status_code == 200:
            res_json = res.json()
            if res_json.get("status") == "ok":
                print(f"  └ [スプレッドシート同期成功] 結果: {res_json.get('result')}", flush=True)
                return True
            print(f"  ⚠️ [GASエラー応答] {res_json}", flush=True)
            return False

        print(f"  ⚠️ [GAS HTTPエラー] {res.status_code}: {res.text[:200]}", flush=True)
        return False
    except Exception as e:
        print(f"  ⚠️ [GAS通信例外] {e}", flush=True)
        return False


# =========================================================
# 6. メイン実行部
# =========================================================

def main():
    now_jst = get_now_jst()
    now_jst_str = now_jst.strftime("%Y-%m-%d %H:%M:%S")
    print(f"🚀 収集＆スプレッドシート同期パイプライン開始 ({now_jst_str})", flush=True)

    # 1. 現在のスプレッドシート内容を読み込む
    print("[1/4] 現在のスプレッドシートから既存データを取得中...", flush=True)
    prev_events = load_current_events_from_sheet()
    recent_news_titles = load_recent_news_titles(35)

    # 2. 各ソースから最新情報を収集
    print("[2/4] Wiki・公式HP・YouTube・公式X・ニュースRSSから情報収集中...", flush=True)
    raw_data = {
        "updated_at": now_jst_str,
        "wiki_events": fetch_wiki_events(),
        "official_news": fetch_official_news(12),
        "youtube_videos": fetch_official_youtube(8),
        "rss_topics": fetch_google_rss_queries(),
    }

    # 3. Gemini APIで精査＆構造化
    print("[3/4] Gemini APIによる情報マージ＆精査を実行中...", flush=True)
    clean_data = refine_with_gemini(raw_data, prev_events, recent_news_titles, now_jst_str)
    if not clean_data:
        print("❌ Geminiによる精査に失敗したため終了します。", flush=True)
        return

    # 3.5. 雑多フォーラムのアクティブスレッドとイベントを自動紐付け
    forum_threads = fetch_forum_threads()
    if forum_threads:
        clean_data["events"] = match_threads_to_events(clean_data.get("events", []), forum_threads)

    # 4. GAS経由でスプレッドシートへ直接反映
    print("[4/4] GAS経由でスプレッドシートを更新中...", flush=True)
    ok = push_to_google_sheet_via_gas(clean_data)
    if ok:
        print("✅ スプレッドシートの同期がすべて完了しました！", flush=True)


if __name__ == "__main__":
    main()
