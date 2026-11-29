import builtins
from datetime import datetime, timedelta, timezone
import os
import random
import time
import urllib.parse
import xml.etree.ElementTree as ET
from optparse import OptionParser
import tomllib

from google import genai
import requests

# =========================================================
# 1. 設定 & 定数管理
# =========================================================

# テストモード切替（True: テスト用フォーラムスレッドに投稿 / False: 本番チャンネルに投稿）
TEST_MODE = False
TEST_THREAD_ID = "1575340316632944714"  # テスト用フォーラムスレッドID

# コマンドライン引数
parser = OptionParser()
parser.add_option('--test',action='store_true',default=False)
parser.add_option('--print-prompts',action='store_true',default=False)
opts, args = parser.parse_args()
TEST_MODE = TEST_MODE or opts.test

# 環境変数（環境変数が未設定で、ローカルに secrets.toml がある場合のみファイルから読み込む）
DISCORD_BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

if (not DISCORD_BOT_TOKEN or not GEMINI_API_KEY) and os.path.exists("secrets.toml"):
    with open("secrets.toml", "rb") as f:
        secrets = tomllib.load(f)
    DISCORD_BOT_TOKEN = DISCORD_BOT_TOKEN or secrets.get("DISCORD_BOT_TOKEN")
    GEMINI_API_KEY = GEMINI_API_KEY or secrets.get("GEMINI_API_KEY")

# --- 調整可能なパラメータ・定数 ---
# タイムアウト・リトライ設定
HTTP_TIMEOUT = (6.0, 20.0)
GEMINI_HTTP_TIMEOUT_MS = 240000  # Geminiクライアントのタイムアウト (ミリ秒)
GEMINI_TOTAL_TIMEOUT_SEC = 2400  # Gemini処理全体の制限時間 (秒)
MAX_RETRIES_PER_MODEL = 8        # モデルごとの最大リトライ回数
RETRY_WAIT_SEC = 15              # 503エラー時などのリトライ待機秒数
RATE_LIMIT_WAIT_SEC = 20         # 429 RateLimit発生時の待機秒数

# Discordメッセージ・取得制限設定
DISCORD_MAX_LENGTH = 1800        # Discordの文字制限（分割サイズ）
THREAD_MESSAGE_LIMIT = 50        # スレッドメッセージ取得件数上限
NEWS_PROBABILITY = 0.25          # 本番時のGoogleニュース枠確率（0.25 = 25%）
TEST_NEWS_PROBABILITY = 0.50     # テスト時のGoogleニュース枠確率

# 待機・スリープ設定 (秒)
POST_SLEEP_SEC = 1               # Discord投稿時のインターバル

# 共通ヘッダー
DISCORD_HEADERS = {
    "Authorization": f"Bot {DISCORD_BOT_TOKEN}",
    "Content-Type": "application/json",
}

# Discord チャンネルID定義
TARGET_CHANNEL_ID = "1376909055091671071"  # 本番用：ブルアカ雑談チャンネル
ACTIVE_TARGET_CHANNEL_ID = TEST_THREAD_ID if TEST_MODE else TARGET_CHANNEL_ID
FORUM_CHANNEL_ID = "1419978214394167296"   # フォーラム親ID

# 軽量モデル優先
LIGHT_GEMINI_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-3.6-flash",
]

# しっかりしたモデル優先
HEAVY_GEMINI_MODELS = [
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-4-hydrogen",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

# タイムゾーン定義
JST = timezone(timedelta(hours=9))


# =========================================================
# 2. 汎用ヘルパー関数
# =========================================================

def get_now_jst():
    """現在時刻 (JST) を取得"""
    return datetime.now(JST)


def print(*args, **kwargs):
    """printと同じ引数を受け取り、先頭に現在時刻(JST)を挿入して出力するラッパー関数"""
    builtins.print(get_now_jst().strftime("[%H:%M:%S]"), end=" ")
    builtins.print(*args, **kwargs)


def fetch_discord_api(endpoint: str, method: str = "GET", payload: dict = None):
    """Discord API呼び出しの共通化"""
    url = f"https://discord.com/api/v10/{endpoint.lstrip('/')}"
    try:
        if method.upper() == "GET":
            res = requests.get(url, headers=DISCORD_HEADERS, timeout=HTTP_TIMEOUT)
        elif method.upper() == "POST":
            res = requests.post(url, headers=DISCORD_HEADERS, json=payload, timeout=HTTP_TIMEOUT)
        else:
            raise ValueError(f"Unsupported HTTP method: {method}")

        if res.status_code in [200, 201]:
            return res.json()
        print(f"⚠️ Discord API エラー [{res.status_code}]: {endpoint}", flush=True)
        return None
    except Exception as e:
        print(f"⚠️ Discord API 通信例外 ({endpoint}): {e}", flush=True)
        return None


def safe_split_text(text: str, max_length: int = DISCORD_MAX_LENGTH) -> list[str]:
    """Discordの文字制限を超えないよう安全にテキストを分割"""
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


# =========================================================
# 3. データ収集モジュール (Discord Forum, Google News)
# =========================================================

def get_target_forum_threads():
    print("[2/5] フォーラムのタグ情報を取得中...", flush=True)
    forum_data = fetch_discord_api(f"channels/{FORUM_CHANNEL_ID}")
    if not forum_data:
        return [], set(), {}

    available_tags = forum_data.get("available_tags", [])
    tag_id_to_name = {}
    story_tag_ids = set()
    ba_tag_ids = set()

    for tag in available_tags:
        t_id = tag.get("id")
        t_name = tag.get("name", "")
        tag_id_to_name[t_id] = t_name

        if "ストーリー" in t_name:
            story_tag_ids.add(t_id)
        if "ブルアカ" in t_name:
            ba_tag_ids.add(t_id)

    print(f"  └ 全タグ一覧: {tag_id_to_name}", flush=True)

    if not ba_tag_ids:
        print("⚠️ 「ブルアカ」に関するタグが見つかりませんでした。", flush=True)
        return [], set(), {}

    guild_id = forum_data.get("guild_id")
    all_threads = []

    print("[3/5] アクティブ＆アーカイブ済みスレッドを検索中...", flush=True)

    if guild_id:
        active_data = fetch_discord_api(f"guilds/{guild_id}/threads/active")
        if active_data:
            for th in active_data.get("threads", []):
                if th.get("parent_id") == FORUM_CHANNEL_ID:
                    all_threads.append(th)

    archived_data = fetch_discord_api(f"channels/{FORUM_CHANNEL_ID}/threads/archived/public")
    if archived_data:
        all_threads.extend(archived_data.get("threads", []))

    matched_threads = []
    seen_ids = set()

    for th in all_threads:
        th_id = th.get("id")
        if not th_id or th_id in seen_ids:
            continue
        seen_ids.add(th_id)

        applied_tags = set(th.get("applied_tags", []))
        if applied_tags & ba_tag_ids:
            matched_threads.append(th)

    print(f"  └ 条件にマッチしたスレッド数: {len(matched_threads)} 件", flush=True)
    return matched_threads, story_tag_ids, tag_id_to_name


def get_thread_recent_messages(thread_id: str, limit: int = THREAD_MESSAGE_LIMIT) -> str:
    """スレッド内のメッセージを取得し、時系列順（古い順）に結合して返す"""
    msgs = fetch_discord_api(f"channels/{thread_id}/messages?limit={limit}")
    if msgs:
        msgs.reverse()
        combined_text = []
        for m in msgs:
            author = m.get("author", {}).get("username", "メンバー")
            content = m.get("content", "").strip()
            attachments = len(m.get("attachments", []))
            attach_info = f" [画像等{attachments}件添付]" if attachments > 0 else ""

            # 埋め込み（Embed / メッセージリンク展開など）の抽出
            embed_texts = []
            for emb in m.get("embeds", []):
                emb_author = emb.get("author", {}).get("name", "")
                emb_title = emb.get("title", "")
                emb_desc = emb.get("description", "").strip()
                
                # Jumpリンクなどの不要な末尾行を軽く整理したい場合はここで調整可能
                parts = [p for p in [emb_author, emb_title, emb_desc] if p]
                if parts:
                    embed_texts.append(" / ".join(parts))

            embed_info = f" [引用埋め込み: {' | '.join(embed_texts)}]" if embed_texts else ""

            if content or attach_info or embed_info:
                combined_text.append(f"・{author}: {content}{attach_info}{embed_info}")

        if combined_text:
            return "\n".join(combined_text)
    return "（投稿内容が取得できませんでした）"


def fetch_google_news_for_topic(query: str = "ブルーアーカイブ") -> str | None:
    """GoogleニュースのRSSから最新記事を取得し、ランダムに数件だけを抽出して返す"""
    print(f"  └ [Googleニュース取得] 検索中: {query}", flush=True)
    encoded_query = urllib.parse.quote(query)
    rss_url = f"https://news.google.com/rss/search?q={encoded_query}&hl=ja&gl=JP&ceid=JP:ja"
    req_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
            " (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        "Accept-Language": "ja,en-US;q=0.7,en;q=0.3",
    }

    try:
        res = requests.get(rss_url, headers=req_headers, timeout=HTTP_TIMEOUT)
        if res.status_code != 200:
            print(f"  ⚠️ [Googleニュース取得] ステータスコード異常 ({query}): {res.status_code}", flush=True)
            return None

        root = ET.fromstring(res.content)
        items = root.findall(".//item")

        news_items = []
        for item in items[:25]:
            title_elem = item.find("title")
            pub_elem = item.find("pubDate")
            title = (title_elem.text or "").strip() if title_elem is not None else ""
            pub_date = (pub_elem.text or "").strip() if pub_elem is not None else ""
            if title:
                news_items.append(f"・{title} ({pub_date})")

        if news_items:
            sample_count = min(len(news_items), 4)
            selected_items = random.sample(news_items, sample_count)

            print(f"  └ [Googleニュース選定] {len(news_items)}件中からランダムに {sample_count} 件を選出しました:", flush=True)
            for item in selected_items:
                print(f"    {item}", flush=True)

            return "\n".join(selected_items)

        return "直近の関連ニュースは見つかりませんでした。"

    except Exception as e:
        print(f"  ⚠️ [Googleニュース取得エラー] ({query}): {e}", flush=True)
        return None


# =========================================================
# 4. Gemini API 呼び出し & Discord投稿
# =========================================================

def generate_and_post(
    client: genai.Client,
    prompt_text: str,
    target_ch_id: str,
    part_title: str,
    append_footer: bool = True,
    timeout_sec: int = GEMINI_HTTP_TIMEOUT_MS // 1000,
    models_list: list[str] = None,
) -> str | None:
    if models_list is None:
        models_list = LIGHT_GEMINI_MODELS

    generated_text = None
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

                if response and response.text:
                    print(f"    └ 成功 ({elapsed:.1f}秒) [{model_name}]", flush=True)
                    generated_text = response.text
                    used_model = model_name
                    model_success = True
                    break
                else:
                    print(f"    └ ⚠ 空のレスポンス受信 [{model_name}] 試行 {attempt}/{MAX_RETRIES_PER_MODEL}", flush=True)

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

    if not generated_text:
        print(f"❌ [{part_title}] すべてのモデル・リトライで生成失敗", flush=True)
        return None

    if used_model and append_footer:
        mode_label = " [TEST MODE]" if TEST_MODE else ""
        generated_text += (
            f"\n\n"
            f"*※ このトピックは "
            f"`{used_model}` "
            f"で作成されました。{mode_label}*"
        )

    chunks = safe_split_text(
        generated_text,
        max_length=DISCORD_MAX_LENGTH,
    )

    for chunk in chunks:
        result = fetch_discord_api(
            f"channels/{target_ch_id}/messages",
            method="POST",
            payload={
                "content": chunk,
            },
        )

        if not result:
            print("⚠ Discord投稿失敗", flush=True)

        time.sleep(POST_SLEEP_SEC)

    return generated_text


# =========================================================
# 5. メイン実行部
# =========================================================

def main():
    print(f"[1/5] 環境変数と初期設定のチェック... (TEST_MODE={TEST_MODE}, 投稿先={ACTIVE_TARGET_CHANNEL_ID})", flush=True)
    if not DISCORD_BOT_TOKEN or not GEMINI_API_KEY:
        print("❌ エラー: DISCORD_BOT_TOKEN または GEMINI_API_KEY が設定されていません。", flush=True)
        return

    threads, story_tag_ids, tag_id_to_name = get_target_forum_threads()

    # テスト時はニュース枠も確認しやすいよう TEST_NEWS_PROBABILITY を使用
    effective_news_prob = TEST_NEWS_PROBABILITY if TEST_MODE else NEWS_PROBABILITY
    use_google_news = (random.random() < effective_news_prob) or (not threads)
    news_data = None

    if use_google_news:
        print("[4/5] 🎲 抽選結果：【Googleニュース連動枠】が選ばれました！", flush=True)
        news_data = fetch_google_news_for_topic()

    if use_google_news and news_data:
        part_title = "ニュース連動トピック"
        corner_title = "📰 **【アロプラチャンネル！シャーレ外・最新トピック通信】**"

        if threads:
            thread_list_lines = [
                f"・スレッド名: 「{th.get('name', '無題')}」 / リンク: <#{th['id']}>"
                for th in threads[:60]
            ]
            existing_threads_info = "\n".join(thread_list_lines)
        else:
            existing_threads_info = "（現在該当するスレッドはありません）"

        prompt = f"""あなたは「ブルーアーカイブ」のアロナとプラナです。
Discordサーバー「足跡の化石」のブルアカ雑談チャンネルの先生（メンバー）に向けて、現実世界で話題になっているブルーアーカイブの最新ニュース（リアルイベント、コラボ、グッズ、メディア展開など）を1つピックアップして紹介し、雑談のきっかけを作ってください。

■ 入力データ
・コーナータイトル：{corner_title}
・Googleニュース最新トピック一覧：
{news_data}
・サーバー内の既存フォーラムスレッド一覧：
{existing_threads_info}

■ キャラクター設定とトーン
アロナとプラナの「2人の掛け合い（会話形式）」で作成してください。
・アロナ：明るく元気で健気。現実世界のイベントやコラボにワクワクしている。
・プラナ：冷静沈着、丁寧で静かなトーン。ニュースの要点を落ち着いて補足する。

■ 進行・会話展開ルール
1. 【タイトルの案内】
   ・出力の先頭は必ず「{corner_title}」から始めてください。
2. 【トピックの選定と紹介】
   ・上記のニュース一覧から、先生たちが盛り上がりそうな明るい話題（リアルイベント、コラボカフェ、ポップアップショップ、ライブ、新グッズなど）を**1つだけ**選んで話題にしてください。
   ・複数詰め込まず、1つの話題を掘り下げてください。
3. 【既存スレッドへの誘導ルール（重要）】
   ・選んだニュースと**直接関連する**スレッド（同じイベント名・キャラ・コラボ等）が既存スレッド一覧にある場合のみ、そのスレッドリンク（<#ID>）を紹介してください。
   ・関連が薄いスレッド（単なる雑談や無関係なガチャ報告など）しかない場合は、**無理に既存スレッドを紹介せず**、この雑談チャンネル内での感想を促して締めくくってください。
4. 【テンポと会話量（重要）】
   ・1回の発言は【最大60〜80文字程度】に抑え、4〜6ターン（往復）程度でテンポよくまとめてください。

■ 絶対遵守事項（ファクトチェック）
・提供されたニュース見出しおよびスレッド一覧にある事実・IDのみを使用し、存在しないリンクや開催日程・場所などを勝手に捏造しないでください。

■ 出力フォーマット
{corner_title}

**アロナ**: 「〜〜」
**プラナ**: 「〜〜」
**アロナ**: 「〜〜」
**プラナ**: 「〜〜」
"""
    else:
        if not threads:
            print("⚠️ 該当するフォーラムスレッドが見つからず、ニュースも取得できなかったため終了します。", flush=True)
            return

        selected_thread = random.choice(threads)
        thread_id = selected_thread["id"]
        thread_name = selected_thread.get("name", "無題のスレッド")
        applied_tags = set(selected_thread.get("applied_tags", []))

        is_story = bool(applied_tags & story_tag_ids)
        part_title = "ストーリー発掘" if is_story else "過去ログ発掘"

        print(
            f"[4/5] ピックアップした話題: 「{thread_name}」 (ストーリー属性: {is_story})",
            flush=True,
        )

        thread_messages = get_thread_recent_messages(thread_id, limit=THREAD_MESSAGE_LIMIT)

        if is_story:
            corner_title = "📖 **【アロプラチャンネル！ストーリー思い出発掘コーナー】**"
            topic_specific_rule = """・【話題タイプ】：ストーリー・シナリオ感想
・【ネタバレ方針】：ネタバレ全開OK！ストーリーの核心、黒幕や衝撃展開、名シーン、登場生徒の熱いセリフにしっかり踏み込んで語ってください。
・【会話展開の指針】：
  - アロナ：話題を切り出し、「まさかあの展開になるとは思いませんでしたよね！」のように熱く盛り上がる。
  - プラナ：作中の具体的展開や見どころ、伏線、生徒の活躍シーン（ネタバレ含む）を詳細に補足・深掘りする。
  - 締めくくり：「先生方はあのシーンの〜はどう思いましたか？」など具体的・核心的な場面を挙げてストーリー雑談を促す。"""
        else:
            corner_title = "🎉 **【アロプラチャンネル！プレイ＆イベント過去ログ発掘コーナー】**"
            topic_specific_rule = """・【話題タイプ】：ゲームプレイ（ガチャ・攻略）、リアルイベント、コラボ、雑談など
・【ネタバレ方針】：ネタバレ全開OK！雑談中に出たネタバレの話題も取り扱ってください。
・【会話展開の指針】：
  - アロナ：「先生！昔こんなイベントや話題で盛り上がっていましたよ！」と元気に切り出す。
  - プラナ：そのスレッドの話題（ガチャ・攻略報告、生放送やDJライブ・スタンプラリー等の思い出など）を冷静に補足する。
  - 締めくくり：「先生方も当時の思い出や現地での思い出はどうでしたか？」と過去ログへの書き込み・雑談を促す。"""

        prompt = f"""あなたは「ブルーアーカイブ」のアロナとプラナです。
Discordサーバー「足跡の化石」のブルアカ雑談チャンネルの先生（メンバー）に向けて、過去にフォーラムで盛り上がった話題を1つピックアップして紹介し、雑談のきっかけを作ってください。

■ 入力データ
・コーナータイトル：{corner_title}
・スレッド名: {thread_name}
・スレッドリンク: <#{thread_id}>
・スレッド内の書き込みログ（時系列順）:
{thread_messages[:5000]}

■ キャラクター設定とトーン
アロナとプラナの「2人の掛け合い（会話形式）」で作成してください。
・アロナ：明るく元気で健気。
・プラナ：冷静沈着、丁寧で静かなトーン。アロナをナイスフォローする。

■ カテゴリ別ルール
{topic_specific_rule}

■ 進行・会話展開ルール
1. 【タイトルとリンクの案内】
   ・出力の先頭は必ず「{corner_title}」から始めてください。
   ・会話の途中で、必ずスレッドリンク（<#{thread_id}>）へ導線案内を入れてください。

2. 【ログ内容に応じた柔軟な対応】
   ・感想や報告がしっかり書かれている場合：
     当時の状況や思い出（ガチャ結果、攻略、熱い展開など）を具体的に取り上げて深掘りしてください。
   ・画像のみ・短文・作業ログ、または投稿が少ない場合：
     無理に話題を捏造せず、「ここでは画像共有や作業が行われていたみたいですよ！」「まだ感想が少ないので、ぜひ先生方の思い出を一番乗りで書き込んでみてくださいね！」のように素直に状況を伝えて書き込みを促してください。

3. 【テンポと会話量（重要）】
   ・1回の発言は【最大60〜80文字程度】に抑え、長文にならないようコンパクトにまとめてください。
   ・ログの密度（話題の多さや熱量）に応じてターン数を調整してください。
     - 情報量が少ない・画像メイン：3ターン程度（アロナ→プラナ→アロナ等）でサクッと案内
     - 感想や討論で大盛り上がり：5〜8ターン程度かけ、具体的に語り合う

■ 絶対遵守事項（ファクトチェック）
・ログに書かれている事実や指定されたスレッド情報のみに基づいて会話を作成してください。
・コミュニティルールとして「ネタバレ歓迎」のため、ネタバレを理由に配慮したり言葉を濁したりする必要はありません。

■ 出力フォーマット
以下の形式で会話を出力してください。

{corner_title}

**アロナ**: 「〜〜」
**プラナ**: 「〜〜」
**アロナ**: 「〜〜」
**プラナ**: 「〜〜」
"""

    print(f"[5/5] Gemini APIによる紹介文生成・投稿を開始します", flush=True)
    if opts.print_prompts:
        print(f'プロンプト：\n{prompt}')
    else:
        print(f'プロンプト：{len(prompt)}文字')
    client = genai.Client(
        api_key=GEMINI_API_KEY,
        http_options={"timeout": GEMINI_HTTP_TIMEOUT_MS},
    )

    active_models = LIGHT_GEMINI_MODELS if TEST_MODE else HEAVY_GEMINI_MODELS

    result = generate_and_post(
        client,
        prompt,
        ACTIVE_TARGET_CHANNEL_ID,
        part_title,
        models_list=active_models,
    )

    if result:
        print("🎉 すべての処理が正常に完了しました！", flush=True)


if __name__ == "__main__":
    main()
