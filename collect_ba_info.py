import builtins
from datetime import datetime, timedelta, timezone
import json
import os
import random
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
import tomllib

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

RAW_FILE_PATH = "data/ba_raw_info.json"
CLEAN_FILE_PATH = "data/ba_clean_summary.json"

HTTP_TIMEOUT = (6.0, 20.0)
GEMINI_HTTP_TIMEOUT_MS = 240000
MAX_RETRIES_PER_MODEL = 3
RETRY_WAIT_SEC = 15

GEMINI_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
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
# 3. データ収集モジュール
# =========================================================

def fetch_official_news(limit: int = 12) -> list[dict]:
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
                    # ミリ秒エポックまたはISO文字列に対応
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
    queries = [
        {"label": "公式Xポスト", "q": "site:x.com/Blue_ArchiveJP"},
        {
            "label": "コラボ・スタンプラリー・リアルイベント",
            "q": "ブルーアーカイブ (スタンプラリー OR コラボ OR ふぇす OR ポップアップ OR キャンペーン)",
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
            for el in items[:8]:
                title = (el.findtext("title") or "").strip()
                desc_raw = el.findtext("description") or ""
                desc = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", desc_raw)).strip()[:200]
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
# 4. Gemini API による情報精査・構造化
# =========================================================

def refine_with_gemini(raw_data: dict, prev_clean_data: dict | None, now_jst_str: str) -> dict | None:
    if not GEMINI_API_KEY:
        print("❌ GEMINI_API_KEY が設定されていません。", flush=True)
        return None

    client = genai.Client(
        api_key=GEMINI_API_KEY,
        http_options={"timeout": GEMINI_HTTP_TIMEOUT_MS},
    )

    prev_json_str = json.dumps(prev_clean_data, ensure_ascii=False) if prev_clean_data else "なし（初回実行）"
    raw_json_str = json.dumps(raw_data, ensure_ascii=False)

    prompt = f"""
あなたは「ブルーアーカイブ」の情報整理アシスタントです。
現在日時（JST）は【{now_jst_str}】です。
【前回の精査済みデータ】をベースにしつつ、【今回の収集生データ】から見つかった新情報や続報（終了日の判明など）を統合（マージ）し、現在有効な最新状態のJSONのみを出力してください。Markdownのコードブロック（```json 等）は付けず、純粋なJSON文字列のみを返してください。

【統合（マージ）＆精査ルール】
1. **既存データの引き継ぎと重複排除（最重要）**
  - 【前回の精査済みデータ】にある `game_events` や `real_events` は、**終了日時が現在日時【{now_jst_str}】を過ぎていない限り必ず引き継いで残して**ください（今回の生データから押し出されて消えていても消さないこと）。
  - 同じイベント・コラボが前回と今回の両方にある場合は、重複させず1つにまとめ、より新しい情報・詳細な日付（`null` だった終了日が判明した場合など）で上書き更新してください。
  - 終了日時が【{now_jst_str}】をすでに過ぎている項目は除外してください。

2. **game_events（ゲーム内イベント・総力戦・大決戦・合同火力演習・ガチャ・メンテ等）**
  - イベント本編が終わっていても「報酬交換期間」がまだ残っている場合は、タイトルに「（報酬交換期間）」と付けて残してください。
  - メンテナンスのお知らせ記事の中に「新イベント開催」「総力戦予告」「ガチャ開催」等の情報が含まれている場合は、それぞれ独立したイベント項目として分解して抽出してください。
  - 開始日時（start_dt）と終了日時（end_dt）は必ず `YYYY-MM-DD HH:mm` 形式に正規化してください（不明時のみ `null`）。

3. **real_events（スタンプラリー・リアルコラボ・ふぇす・キャンペーン等）**
  - 開催中またはこれから開催されるものを保持してください。
  - 続報記事などで終了日が判明した場合は `end_date` を更新してください。
  - `_fetched_article_snippet` が付与されている項目は、その本文テキストの中から開催終了日（`end_date`）を読み取って更新し、出力JSONからは `_fetched_article_snippet` キーを削除してください。

4. **recent_videos（公式YouTube新着動画）**
  - 公開日時が現在日時から**過去48時間以内**の動画のみを抽出してください。

5. **recent_x_posts（公式Xの新着・注目ポスト）**
  - アカウントトップページのようなノイズを除外し、直近1週間以内の具体的な告知を最大5件まで要約して抽出してください。

【出力JSONスキーマ】
{{
  "updated_at": "{now_jst_str}",
  "game_events": [
    {{
      "type": "イベント | バトル(総力戦/大決戦/合火演等) | ピックアップ募集 | メンテナンス | その他",
      "title": "イベントやコンテンツの正式名称",
      "start_dt": "YYYY-MM-DD HH:mm または null",
      "end_dt": "YYYY-MM-DD HH:mm または null",
      "url": "関連URL"
    }}
  ],
  "real_events": [
    {{
      "title": "コラボやスタンプラリーの名称",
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
# 5. メイン実行部
# =========================================================

def main():
    now_jst = get_now_jst()
    now_jst_str = now_jst.strftime("%Y-%m-%d %H:%M:%S")
    print(f"🚀 収集＆精査パイプライン開始 ({now_jst_str})", flush=True)

    os.makedirs("data", exist_ok=True)

    # 0. 前回の精査済みJSONを読み込み、終了日が未定のコラボ記事を補完
    prev_clean_data = load_prev_clean_data(CLEAN_FILE_PATH)
    prev_clean_data = enrich_missing_end_dates(prev_clean_data)

    # 1. 各ソースから生データを収集
    print("[1/3] 公式HP・YouTube・GoogleニュースRSSから情報収集中...", flush=True)
    raw_data = {
        "updated_at": now_jst_str,
        "official_news": fetch_official_news(12),
        "youtube_videos": fetch_official_youtube(8),
        "rss_topics": fetch_google_rss_queries(),
    }

    with open(RAW_FILE_PATH, "w", encoding="utf-8") as f:
        json.dump(raw_data, f, ensure_ascii=False, indent=2)
    print(f"  └ 生データ保存完了: {RAW_FILE_PATH}", flush=True)

    # 2. 前回データ＋今回の生データをGeminiに渡してマージ＆精査
    print("[2/3] Gemini APIによる情報マージ＆精査を実行中...", flush=True)
    clean_data = refine_with_gemini(raw_data, prev_clean_data, now_jst_str)
    if not clean_data:
        print("❌ Geminiによる精査に失敗したため、前回のデータを維持して終了します。", flush=True)
        return

    # 3. 精査済みデータを保存
    print("[3/3] 精査済みJSONを保存中...", flush=True)
    with open(CLEAN_FILE_PATH, "w", encoding="utf-8") as f:
        json.dump(clean_data, f, ensure_ascii=False, indent=2)
    print(f"✅ 精査済みJSONの保存完了: {CLEAN_FILE_PATH}", flush=True)


if __name__ == "__main__":
    main()
