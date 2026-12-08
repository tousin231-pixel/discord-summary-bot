import builtins
from datetime import datetime, timedelta, timezone, UTC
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
BA_SHARED_CALENDAR_ICS_URL = secrets.get("BA_SHARED_CALENDAR_ICS_URL") or os.environ.get("BA_SHARED_CALENDAR_ICS_URL")

RAW_FILE_PATH = "data/ba_raw_info.json"
CLEAN_FILE_PATH = "data/ba_clean_summary.json"

HTTP_TIMEOUT = (6.0, 20.0)
GEMINI_HTTP_TIMEOUT_MS = 240000
MAX_RETRIES_PER_MODEL = 3
RETRY_WAIT_SEC = 15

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
# 2. ローカルJSON読込 & 記事本文補完モジュール
# =========================================================

def load_prev_clean_data(file_path: str = CLEAN_FILE_PATH) -> dict | None:
    if not os.path.exists(file_path):
        print(f"  └ [前回JSON読込] {file_path} が存在しないため初回実行として扱います。", flush=True)
        return None
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"  ⚠️ 前回JSONの読み込みスキップ: {e}", flush=True)
        return None


def enrich_missing_end_dates(prev_clean_data: dict | None) -> dict | None:
    """end_date が null の real_events について、元記事の本文スニペットを取得して補足情報を付与する"""
    if not prev_clean_data or not isinstance(prev_clean_data.get("real_events"), list):
        return prev_clean_data

    for ev in prev_clean_data["real_events"]:
        if ev.get("end_date") or not ev.get("url"):
            continue

        title = ev.get("title", "名称不明")
        url = ev["url"]
        try:
            print(f"  └ 🔍 終了日補完のため元記事を確認中: {title}", flush=True)
            res = requests.get(url, headers=BROWSER_HEADERS, timeout=HTTP_TIMEOUT, allow_redirects=True)
            if res.status_code == 200:
                res.encoding = res.apparent_encoding or "utf-8"
                html = res.text
                plain_text = re.sub(r"<script[\s\S]*?</script>", "", html, flags=re.IGNORECASE)
                plain_text = re.sub(r"<style[\s\S]*?</style>", "", plain_text, flags=re.IGNORECASE)
                plain_text = re.sub(r"<[^>]+>", " ", plain_text)
                plain_text = re.sub(r"\s+", " ", plain_text).strip()

                period_match = re.search(
                    r".{0,100}(?:開催期間|実施期間|期間|日程|2026年|2027年).{0,600}",
                    plain_text,
                )
                ev["_fetched_article_snippet"] = (
                    period_match.group(0) if period_match else plain_text[:1200]
                )
            time.sleep(1.0)
        except Exception as e:
            print(f"  ⚠️ 記事本文の取得スキップ ({title}): {e}", flush=True)

    return prev_clean_data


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
                # 期間表記(～)または生放送・開催予定の日時表記を含む行を対象
                has_period = ("～" in t or "~" in t)
                has_broadcast = any(k in t for k in ["生放送", "ブルアカらいぶ", "配信"]) and re.search(r"\d{1,2}/\d{1,2}", t)
                if not (has_period or has_broadcast):
                    return
                # 過去・終了済み・常設コンテンツのノイズを除外
                if any(k in t for k in ["報酬受け取り", "報酬交換", "過去のイベント", "終了したイベント", "キヴォトス巡回踏査"]):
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

            # 「開催中のイベント」「開催予定」「ピックアップ」「生放送」などの見出し配下を走査
            target_headings = ["開催中のイベント", "開催予定", "開催中", "ピックアップ", "生放送", "スケジュール"]
            stop_headings = ["報酬受け取り", "報酬交換", "過去のイベント", "終了したイベント", "常設"]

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
        print("  ⚠️ [Wiki取得] 全ページ取得失敗 → 公式HP・前回JSONから保険で補完します", flush=True)
        return {"status": "error", "reason": "fetch_failed", "items": []}

    if not extracted_items:
        print("  ⚠️ [Wiki取得] 該当行0件 → 公式HP・前回JSONから保険で補完します", flush=True)
        return {"status": "empty", "reason": "no_items_parsed", "items": []}

    print(f"  └ [Wiki取得成功] {len(extracted_items)} 件のイベント・予定行を抽出（最優先ソース）", flush=True)
    return {"status": "ok", "items": extracted_items}


def fetch_official_news(limit: int = 12) -> list[dict]:
    """2. 公式HP APIからお知らせ・メンテナンス詳細を取得（Wiki未掲載・障害時の保険）"""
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
                "body_text": body_text_clean[:1200],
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


def fetch_google_rss_queries() -> list[dict]:
    """4. 公式Xポスト & 5. ブルアカ関連ニュース（リアルイベント・コラボ・グッズ等）を取得"""
    queries = [
        {"label": "公式Xポスト", "q": "site:x.com/Blue_ArchiveJP"},
        {
            "label": "コラボ・スタンプラリー・リアルイベント・グッズ",
            "q": "ブルーアーカイブ (スタンプラリー OR コラボ OR ふぇす OR ポップアップ OR キャンペーン OR グッズ)",
        },
    ]
    results = []

    for idx, item in enumerate(queries):
        if idx > 0:
            time.sleep(2.5)  # 429対策

        rss_url = (
            f"https://news.google.com/rss/search?q={urllib.parse.quote(item['q'])}"
            "&hl=ja&gl=JP&ceid=JP:ja"
        )
        try:
            res = requests.get(rss_url, headers=BROWSER_HEADERS, timeout=HTTP_TIMEOUT)
            if res.status_code != 200:
                print(f"  ⚠️ Google RSS HTTP {res.status_code} ({item['label']})", flush=True)
                continue

            root = ET.fromstring(res.content)
            items = root.findall(".//item")

            articles = []
            for el in items[:10]:
                title = (el.findtext("title") or "").strip()
                desc_raw = el.findtext("description") or ""
                desc = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", desc_raw)).strip()[:250]
                link = (el.findtext("link") or "").strip()
                pub_date = (el.findtext("pubDate") or "").strip()

                articles.append({
                    "title": title,
                    "description": desc,
                    "link": link,
                    "pubDate": pub_date,
                })

            results.append({"category": item["label"], "articles": articles})
            print(f"  └ [Google RSS取得: {item['label']}] {len(articles)} 件抽出", flush=True)
        except Exception as e:
            print(f"  ⚠️ Google RSS取得エラー ({item['label']}): {e}", flush=True)

    return results


# =========================================================
# 4. 共有Googleカレンダー (.ics) 読込＆マージモジュール
# =========================================================

def _parse_ics_datetime(dt_str: str, is_end: bool = False) -> datetime | None:
    dt_str = dt_str.strip()
    try:
        if len(dt_str) == 8 and dt_str.isdigit():
            dt = datetime.strptime(dt_str, "%Y%m%d").replace(tzinfo=JST)
            if is_end:
                dt = dt - timedelta(days=1) + timedelta(hours=23, minutes=59)
            return dt
        if dt_str.endswith("Z"):
            utc_dt = datetime.strptime(dt_str, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
            return utc_dt.astimezone(JST)
        if "T" in dt_str:
            return datetime.strptime(dt_str[:15], "%Y%m%dT%H%M%S").replace(tzinfo=JST)
    except Exception:
        return None
    return None


def apply_google_calendar_overrides(clean_data: dict, ics_url: str | None) -> dict:
    """共有Googleカレンダー(.ics)の予定を読み込み、clean_data を上書き・追加・除外して返す"""
    if not ics_url:
        return clean_data

    try:
        res = requests.get(ics_url, timeout=HTTP_TIMEOUT)
        if res.status_code != 200:
            print(f"  ⚠️ [共有カレンダー読込] HTTP {res.status_code} のためスキップします", flush=True)
            return clean_data

        raw_text = re.sub(r"\r?\n[ \t]", "", res.text)
        vevents = re.findall(r"BEGIN:VEVENT([\s\S]*?)END:VEVENT", raw_text)

        today_dt = get_now_jst()
        manual_game_events = []
        manual_real_events = []
        exclude_keywords = []

        tag_to_game_type = {
            "イベント": "イベント",
            "バトル": "バトル(総力戦/大決戦/合火演等)",
            "総力戦": "バトル(総力戦/大決戦/合火演等)",
            "大決戦": "バトル(総力戦/大決戦/合火演等)",
            "合火演": "バトル(総力戦/大決戦/合火演等)",
            "募集": "ピックアップ募集",
            "ガチャ": "ピックアップ募集",
            "メンテ": "メンテナンス",
            "メンテナンス": "メンテナンス",
            "生放送": "生放送",
            "放送": "生放送",
            "その他": "その他",
        }

        for block in vevents:
            summary_m = re.search(r"^SUMMARY(?:;[^:]*)?:(.*)$", block, re.MULTILINE)
            dtstart_m = re.search(r"^DTSTART(?:;[^:]*)?:(.*)$", block, re.MULTILINE)
            dtend_m = re.search(r"^DTEND(?:;[^:]*)?:(.*)$", block, re.MULTILINE)
            desc_m = re.search(r"^DESCRIPTION(?:;[^:]*)?:(.*)$", block, re.MULTILINE)

            if not summary_m or not dtstart_m:
                continue

            raw_title = summary_m.group(1).replace("\\,", ",").replace("\\n", " ").strip()
            start_dt = _parse_ics_datetime(dtstart_m.group(1), is_end=False)
            end_dt = _parse_ics_datetime(dtend_m.group(1), is_end=True) if dtend_m else None
            desc_text = desc_m.group(1).replace("\\,", ",").replace("\\n", " ").strip() if desc_m else ""

            if end_dt and end_dt < today_dt:
                continue

            # 説明欄にURLがあれば抽出
            url_m = re.search(r"https?://[^\s]+", desc_text)
            ev_url = url_m.group(0) if url_m else ""

            cat_tag = "イベント"
            clean_title = raw_title
            tag_m = re.match(r"^[【\[]([^】\]]+)[】\]]\s*(.+)$", raw_title)
            if tag_m:
                cat_tag = tag_m.group(1).strip()
                clean_title = tag_m.group(2).strip()

            if cat_tag in ["除外", "削除", "非表示"]:
                exclude_keywords.append(clean_title)
                continue

            if cat_tag in ["コラボ", "リアル", "イベント(リアル)", "グッズ"]:
                manual_real_events.append({
                    "title": clean_title,
                    "start_date": start_dt.strftime("%Y-%m-%d") if start_dt else None,
                    "end_date": end_dt.strftime("%Y-%m-%d") if end_dt else None,
                    "note": desc_text[:100] if desc_text else "共有カレンダー登録",
                    "url": ev_url,
                })
            else:
                g_type = tag_to_game_type.get(cat_tag, "イベント")
                manual_game_events.append({
                    "type": g_type,
                    "title": clean_title,
                    "start_dt": start_dt.strftime("%Y-%m-%d %H:%M") if start_dt else None,
                    "end_dt": end_dt.strftime("%Y-%m-%d %H:%M") if end_dt else None,
                    "url": ev_url,
                })

        def _norm(s: str) -> str:
            return re.sub(r"[\s「」『』【】()（）・]", "", s)

        def _should_drop(title_str: str, manual_list: list[dict]) -> bool:
            if any(kw and kw in title_str for kw in exclude_keywords):
                return True
            t_n = _norm(title_str)
            for m in manual_list:
                m_n = _norm(m["title"])
                if m_n and (m_n in t_n or t_n in m_n):
                    return True
            return False

        # 既存リストから除外指定・カレンダー上書き対象を除去し、カレンダー側の項目を追加
        filtered_game = [
            ev for ev in clean_data.get("game_events", [])
            if not _should_drop(ev.get("title", ""), manual_game_events)
        ]
        filtered_real = [
            ev for ev in clean_data.get("real_events", [])
            if not _should_drop(ev.get("title", ""), manual_real_events)
        ]

        clean_data["game_events"] = filtered_game + manual_game_events
        clean_data["real_events"] = filtered_real + manual_real_events
        clean_data["calendar_merged"] = True

        print(
            f"  └ [共有カレンダー反映成功] ゲーム予定:{len(manual_game_events)}件 / リアル予定:{len(manual_real_events)}件 / 除外指定:{len(exclude_keywords)}件",
            flush=True,
        )
        return clean_data

    except Exception as e:
        print(f"  ⚠️ [共有カレンダー読込エラー] {e}", flush=True)
        return clean_data


# =========================================================
# 5. Gemini API による情報精査・構造化
# =========================================================

def refine_with_gemini(raw_data: dict, prev_clean_data: dict | None, now_jst_str: str) -> dict | None:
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
    - ゲーム内イベント・開催予定イベント・総力戦・大決戦・合火演・ガチャ・公式生放送の開催期間や名称は、**`wiki_events` の情報を絶対的な正（最優先）**として採用してください。
    - Wikiに年号が省略されている日付は、現在日時【""" + now_jst_str + """】を基準に正しい年（年跨ぎ含む）を補完してください。
    - Wikiに載っていないメンテナンス情報や新規告知のみ、`official_news` や `prevCleanData` から補完してください。"""
        if wiki_ok
        else """- **⚠️ 今回は Wiki（wikiru.jp）からの取得がブロック/失敗しました。**
    - **【前回の精査済みデータ（`prevCleanData`）】にある開催中の `game_events` をベースとして確実に引き継ぎつつ**、今回取得した **`official_news`（公式HP詳細）** と照らし合わせてください。
    - 公式HP側に新しいイベント・ガチャ・メンテナンス情報があれば追加し、既存イベントの期間変更や終了間際の期限ズレがあれば公式HPの正確な日時で更新してください。"""
    )

    prev_json_str = json.dumps(prev_clean_data, ensure_ascii=False) if prev_clean_data else "なし（初回実行）"
    raw_json_str = json.dumps(raw_data, ensure_ascii=False)

    prompt = f"""
あなたは「ブルーアーカイブ」の情報整理アシスタントです。
現在日時（JST）は【{now_jst_str}】です。
【前回の精査済みデータ】をベースにしつつ、【今回の収集生データ】から見つかった最新情報を統合（マージ）し、現在有効な最新状態のJSONのみを出力してください。Markdownのコードブロック（```json 等）は付けず、純粋なJSON文字列のみを返してください。

【情報ソースの優先順位（最重要）】
{source_priority_instruction}

【統合（マージ）＆精査ルール】
1. **既存データの引き継ぎと重複排除**
  - 【前回の精査済みデータ】にある `game_events` や `real_events` は、**終了日時が現在日時【{now_jst_str}】を過ぎていない限り引き継いで残して**ください（ただし Wiki や公式HPの最新情報で終了日時が修正されている場合は最新情報で上書き）。
  - 同じイベント・コラボが複数ソースにある場合は重複させず1つにまとめ、より正確な日時で更新してください。
  - 終了日時が【{now_jst_str}】をすでに過ぎている項目は除外してください。

2. **game_events（開催中・開催予定のゲーム内イベント・総力戦/大決戦/合火演・ガチャ・メンテ・公式生放送）**
  - イベントの終了日時（`end_dt`）は、必ず**イベント本編（AP消費・ステージ周回ができる期間）の終了日時**を設定してください。**ショップの「報酬交換期間」や「アンケート」「パッケージ販売」は含めないでください**。
  - 「メンテナンス後」と記載されている開始日時は、メンテナンスお知らせ（`official_news`）に記載された同日のメンテナンス終了予定時刻（例：`17:00` や `19:00`）を補完してください。
  - メンテナンスのお知らせ記事の中に「開催予定の新イベント」「大決戦予告」「合同火力演習」等が含まれている場合は、それぞれ独立した項目として分解して抽出してください。
  - 公式生放送（ブルアカらいぶ等）の配信予定が Wiki / YouTube / 公式X に見つかった場合は、`type: "生放送"` として日時付きで登録してください。
  - 開始日時（`start_dt`）と終了日時（`end_dt`）は必ず `YYYY-MM-DD HH:mm` 形式に正規化してください（不明時のみ `null`）。

3. **real_events（スタンプラリー・リアルコラボ・ふぇす・限定グッズ・チケット抽選等）**
  - `rss_topics`（コラボニュースおよび公式Xポスト）から、開催中またはこれから開催されるリアルイベント・コラボ・限定グッズ販売・リアルイベントのチケット抽選期間などを抽出してください。
  - 続報記事などで終了日が判明した場合は `end_date` を更新してください。
  - `_fetched_article_snippet` が付与されている項目は、その本文テキストの中から開催終了日（`end_date`）を読み取って更新し、出力JSONからは `_fetched_article_snippet` キーを削除してください。

4. **recent_videos（公式YouTube新着動画）**
  - 2日連続で同じ動画が紹介されるのを防ぐため、公開日時が現在日時から**過去26時間以内**の動画のみを抽出してください。

5. **recent_x_posts（公式Xの新着・注目ポスト）**
  - アカウントトップページのようなノイズを除外し、直近1週間以内の具体的な告知（生放送告知・チケット情報・キャンペーン等）を最大5件まで要約して抽出してください。

【出力JSONスキーマ】
{{
  "updated_at": "{now_jst_str}",
  "wiki_used": {"true" if wiki_ok else "false"},
  "game_events": [
    {{
      "type": "イベント | バトル(総力戦/大決戦/合火演等) | ピックアップ募集 | メンテナンス | 生放送 | その他",
      "title": "イベントやコンテンツの正式名称",
      "start_dt": "YYYY-MM-DD HH:mm または null",
      "end_dt": "YYYY-MM-DD HH:mm または null",
      "url": "関連URL"
    }}
  ],
  "real_events": [
    {{
      "title": "コラボやスタンプラリー・グッズの名称",
      "start_date": "YYYY-MM-DD または null",
      "end_date": "YYYY-MM-DD または null",
      "note": "場所や概要の短い補足",
      "url": "記事URL"
    }}
  ],
  "recent_videos": [
    {{
      "published": "YYYY-MM-DD HH:mm",
      "title": "動画タイトル",
      "url": "YouTube URL"
    }}
  ],
  "recent_x_posts": [
    {{
      "pub_date": "公開日",
      "summary": "ポスト内容の要点"
    }}
  ]
}}

【前回の精査済みデータ】
{prev_json_str}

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
# 6. メイン実行部
# =========================================================

def main():
    now_jst = get_now_jst()
    now_jst_str = now_jst.strftime("%Y-%m-%d %H:%M:%S")
    print(f"🚀 収集＆精査パイプライン開始 ({now_jst_str})", flush=True)

    os.makedirs("data", exist_ok=True)

    # 0. 前回の精査済みJSONを読み込み、終了日が未定のコラボ記事を補完
    prev_clean_data = load_prev_clean_data(CLEAN_FILE_PATH)
    prev_clean_data = enrich_missing_end_dates(prev_clean_data)

    # 1. 各ソースから生データを収集（1:Wiki最優先 / 2:公式HP / 3:YouTube / 4:公式X / 5:ニュース）
    print("[1/4] Wiki・公式HP・YouTube・公式X・ニュースRSSから情報収集中...", flush=True)
    raw_data = {
        "updated_at": now_jst_str,
        "wiki_events": fetch_wiki_events(),
        "official_news": fetch_official_news(12),
        "youtube_videos": fetch_official_youtube(8),
        "rss_topics": fetch_google_rss_queries(),
    }

    with open(RAW_FILE_PATH, "w", encoding="utf-8") as f:
        json.dump(raw_data, f, ensure_ascii=False, indent=2)
    print(f"  └ 生データ保存完了: {RAW_FILE_PATH}", flush=True)

    # 2. 前回データ＋今回の生データをGeminiに渡してマージ＆精査
    print("[2/4] Gemini APIによる情報マージ＆精査を実行中...", flush=True)
    clean_data = refine_with_gemini(raw_data, prev_clean_data, now_jst_str)
    if not clean_data:
        print("❌ Geminiによる精査に失敗したため、前回のデータを維持して終了します。", flush=True)
        return

    # 3. 共有Googleカレンダー(.ics)の手動登録・修正・除外を反映
    print("[3/4] 共有Googleカレンダーの予定をマージ中...", flush=True)
    clean_data = apply_google_calendar_overrides(clean_data, BA_SHARED_CALENDAR_ICS_URL)

    # 4. 精査済みデータを保存
    print("[4/4] 精査済みJSONを保存中...", flush=True)
    with open(CLEAN_FILE_PATH, "w", encoding="utf-8") as f:
        json.dump(clean_data, f, ensure_ascii=False, indent=2)
    print(f"✅ 精査済みJSONの保存完了: {CLEAN_FILE_PATH}", flush=True)


if __name__ == "__main__":
    main()
