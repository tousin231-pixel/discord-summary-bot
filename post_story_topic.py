import os
import random
import time
from google import genai
import requests
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET

DISCORD_BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

FORUM_CHANNEL_ID = "1419978214394167296"

# --- 調整可能なパラメータ・定数 ---
FORCE_TEST_MODE = True  # ★ テスト時は True、本番運用時は False にする

PROD_TARGET_CHANNEL_ID = "1376909055091671071"  # 本番用：雑談チャンネル
TEST_TARGET_CHANNEL_ID = "1575340316632944714"  # テスト用：作成済みフォーラムスレッド

HTTP_TIMEOUT = (6.0, 20.0)
GEMINI_HTTP_TIMEOUT_MS = 90000  # 高性能モデル向けにタイムアウトを90秒へ延長

# 本命モデルを優先し、粘り強くリトライしてから軽量モデルへフォールバックする設定
MODEL_CONFIGS = [
    {"name": "gemini-3.8-flash", "max_retries": 4, "base_wait": 6},
    {"name": "gemini-3.6-flash", "max_retries": 4, "base_wait": 6},
    {"name": "gemini-3.5-flash-lite", "max_retries": 2, "base_wait": 3},
]

# 設定定数（0.25 = 25%の確率でニュース枠。テスト時の確率は main() 内で調整可能）
NEWS_PROBABILITY = 0.25


def is_test_mode() -> bool:
    """テストモードかどうかを判別する（コード内フラグ または 環境変数 IS_TEST_MODE）"""
    env_flag = os.environ.get("IS_TEST_MODE", "").strip().lower() in ("1", "true", "yes", "on")
    return FORCE_TEST_MODE or env_flag


def get_target_channel_id() -> str:
    """テスト判定に応じて投稿先チャンネル／スレッドIDを返す"""
    return TEST_TARGET_CHANNEL_ID if is_test_mode() else PROD_TARGET_CHANNEL_ID


headers = {
    "Authorization": f"Bot {DISCORD_BOT_TOKEN}",
    "Content-Type": "application/json",
}


def get_target_forum_threads():
    print("[1/4] フォーラムのタグ情報を取得中...", flush=True)
    forum_res = requests.get(
        f"https://discord.com/api/v10/channels/{FORUM_CHANNEL_ID}",
        headers=headers,
        timeout=10,
    )
    if forum_res.status_code != 200:
        print(f"⚠️ フォーラム情報取得失敗: {forum_res.status_code}", flush=True)
        return [], set(), {}

    forum_data = forum_res.json()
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

    print("[2/4] アクティブ＆アーカイブ済みスレッドを検索中...", flush=True)

    if guild_id:
        active_res = requests.get(
            f"https://discord.com/api/v10/guilds/{guild_id}/threads/active",
            headers=headers,
            timeout=10,
        )
        if active_res.status_code == 200:
            threads = active_res.json().get("threads", [])
            for th in threads:
                if th.get("parent_id") == FORUM_CHANNEL_ID:
                    all_threads.append(th)

    archived_res = requests.get(
        f"https://discord.com/api/v10/channels/{FORUM_CHANNEL_ID}/threads/archived/public",
        headers=headers,
        timeout=10,
    )
    if archived_res.status_code == 200:
        archived_threads = archived_res.json().get("threads", [])
        all_threads.extend(archived_threads)

    matched_threads = []
    seen_ids = set()

    for th in all_threads:
        th_id = th.get("id")
        if th_id in seen_ids:
            continue
        seen_ids.add(th_id)

        applied_tags = set(th.get("applied_tags", []))
        if applied_tags & ba_tag_ids:
            matched_threads.append(th)

    print(f"  └ 条件にマッチしたスレッド数: {len(matched_threads)} 件", flush=True)
    return matched_threads, story_tag_ids, tag_id_to_name


def get_thread_recent_messages(thread_id, limit=50):
    """スレッド内のメッセージを取得し、時系列順（古い順）に結合して返す"""
    res = requests.get(
        f"https://discord.com/api/v10/channels/{thread_id}/messages?limit={limit}",
        headers=headers,
        timeout=10,
    )
    if res.status_code == 200:
        msgs = res.json()
        if msgs:
            msgs.reverse()
            combined_text = []
            for m in msgs:
                author = m.get("author", {}).get("username", "メンバー")
                content = m.get("content", "").strip()
                attachments = len(m.get("attachments", []))
                attach_info = f" [画像等{attachments}件添付]" if attachments > 0 else ""

                if content or attach_info:
                    combined_text.append(f"・{author}: {content}{attach_info}")

            return "\n".join(combined_text)
    return "（投稿内容が取得できませんでした）"


def fetch_google_news_for_topic(query="ブルーアーカイブ"):
    """GoogleニュースのRSSから最新記事を取得し、ランダムに数件だけを抽出して返す"""
    print(f"  └ [Googleニュース取得] 検索中: {query}", flush=True)
    encoded_query = urllib.parse.quote(query)
    rss_url = f"https://news.google.com/rss/search?q={encoded_query}&hl=ja&gl=JP&ceid=JP:ja"
    req = urllib.request.Request(rss_url, headers={"User-Agent": "Mozilla/5.0"})

    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            xml_data = res.read()
        root = ET.fromstring(xml_data)
        items = root.findall(".//item")

        news_items = []
        for item in items[:25]:
            title = item.find("title").text if item.find("title") is not None else ""
            pub_date = item.find("pubDate").text if item.find("pubDate") is not None else ""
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
        print(f"  └ ⚠️ Googleニュース取得失敗: {e}", flush=True)
        return None


def is_retryable_error(err_str: str) -> bool:
    """503混雑・504タイムアウト・429レート制限など一時的なエラーか判定する"""
    retryable_keywords = [
        "503", "UNAVAILABLE", "high demand", "overloaded",
        "504", "DEADLINE_EXCEEDED", "timeout", "timed out",
        "500", "502", "INTERNAL", "BAD_GATEWAY",
        "429", "RESOURCE_EXHAUSTED",
        "ConnectionError", "RemoteDisconnected",
    ]
    err_upper = err_str.upper()
    return any(kw.upper() in err_upper for kw in retryable_keywords)


def generate_content_with_fallback(client, prompt):
    """
    本命モデルを指数バックオフ＋ジッターで粘り強くリトライし、
    それでも失敗した場合のみ軽量モデルへフォールバックする
    """
    for cfg in MODEL_CONFIGS:
        model_name = cfg["name"]
        max_retries = cfg["max_retries"]
        base_wait = cfg["base_wait"]

        print(f"🤖 モデル [{model_name}] で生成を試みます (最大{max_retries}回)...", flush=True)

        for attempt in range(1, max_retries + 1):
            try:
                start = time.time()
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                )

                if response and response.text:
                    elapsed = time.time() - start
                    print(f"  └ ✅ 成功！ (モデル: {model_name}, 経過時間: {elapsed:.1f}秒)", flush=True)
                    return response.text
                else:
                    print(f"  └ ⚠️ 空のレスポンスを受信 [{model_name}] ({attempt}/{max_retries})", flush=True)

            except Exception as e:
                err = str(e)
                if is_retryable_error(err):
                    if attempt < max_retries:
                        wait_sec = base_wait * (2 ** (attempt - 1)) + random.uniform(0.5, 2.5)
                        if "429" in err or "RESOURCE_EXHAUSTED" in err:
                            wait_sec = max(wait_sec, 12.0)

                        print(
                            f"  └ ⚠️ 一時エラー検知 [{model_name}] ({attempt}/{max_retries}) "
                            f"→ {wait_sec:.1f}秒待機してリトライします | 詳細: {err[:120]}",
                            flush=True,
                        )
                        time.sleep(wait_sec)
                        continue
                    else:
                        print(
                            f"  └ ⚠️ [{model_name}] が最大リトライ回数({max_retries}回)に達しました。",
                            flush=True,
                        )
                        break
                else:
                    print(f"  └ ❌ 致命的エラー ({model_name}) : {e}", flush=True)
                    break

        print(f"🔄 [{model_name}] での生成を断念し、次のモデルへ切り替えます...", flush=True)

    return None


def main():
    test_mode = is_test_mode()
    target_channel_id = get_target_channel_id()
    print(
        f"=== 実行モード: {'🧪 テストモード' if test_mode else '🚀 本番モード'} "
        f"(投稿先ID: {target_channel_id}) ===",
        flush=True,
    )

    threads, story_tag_ids, tag_id_to_name = get_target_forum_threads()

    # テスト時はニュース枠も確認しやすいよう確率を 0.5 に設定（本番は NEWS_PROBABILITY を使用）
    effective_news_prob = 0.5 if test_mode else NEWS_PROBABILITY
    use_google_news = (random.random() < effective_news_prob) or (not threads)
    news_data = None

    if use_google_news:
        print("[3/4] 🎲 抽選結果：【Googleニュース連動枠】が選ばれました！", flush=True)
        news_data = fetch_google_news_for_topic()

    if use_google_news and news_data:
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

        print(
            f"[3/4] ピックアップした話題: 「{thread_name}」 (ストーリー属性: {is_story})",
            flush=True,
        )

        thread_messages = get_thread_recent_messages(thread_id, limit=50)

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

    print(f"プロンプト文字数: {len(prompt)}文字", flush=True)
    print("[4/4] Gemini APIによる紹介文生成を開始します...", flush=True)
    client = genai.Client(api_key=GEMINI_API_KEY, http_options={"timeout": GEMINI_HTTP_TIMEOUT_MS})

    generated_text = generate_content_with_fallback(client, prompt)

    if generated_text:
        res = requests.post(
            f"https://discord.com/api/v10/channels/{target_channel_id}/messages",
            headers=headers,
            json={"content": generated_text},
            timeout=10,
        )
        if res.status_code in [200, 201]:
            mode_label = "【テスト投稿】" if test_mode else "【本番投稿】"
            print(f"🎉 {mode_label} 正常に投稿完了しました！ (投稿先ID: {target_channel_id})", flush=True)
        else:
            print(f"⚠️ Discord投稿エラー: {res.status_code} - {res.text}", flush=True)
    else:
        print("❌ 全てのモデルとリトライで生成に失敗しました。", flush=True)


if __name__ == "__main__":
    main()
