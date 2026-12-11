// =========================================================
// スプレッドシート連携・API受信・リマインド基盤 (GAS)
// =========================================================

const SHEET_EVENTS = "ブルアカイベント一覧";
const SHEET_NEWS = "ニュース・公式情報";
const SHEET_BIRTHDAYS = "誕生日一覧";
const SHEET_ARCHIVE = "イベント過去アーカイブ";

// セキュリティ用の簡易トークン（GitHub Secretsの GAS_WEBHOOK_TOKEN と同じ文字列にする）
// ※スクリプトプロパティに "API_TOKEN" を設定するか、下の文字列を変更してください
function getApiToken() {
  return PropertiesService.getScriptProperties().getProperty("API_TOKEN") || "bluearchive-schale-secret-2026";
}

/**
 * Python (collect_ba_info.py) からのデータ同期リクエストを受け取る窓口
 */
function doPost(e) {
  try {
    const payload = JSON.parse(e.postData.contents);
    if (payload.token !== getApiToken()) {
      return createJsonResponse({ status: "error", message: "Unauthorized token" });
    }

    const action = payload.action || "sync_all";
    const result = {};

    if (action === "sync_all" || action === "sync_events") {
      result.events = syncEventsToSheet(payload.events || []);
    }
    if (action === "sync_all" || action === "sync_news") {
      result.news = appendNewsToSheet(payload.news || []);
    }

    return createJsonResponse({ status: "ok", result: result });
  } catch (err) {
    return createJsonResponse({ status: "error", message: err.toString() });
  }
}

function createJsonResponse(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}

/**
 * 「ブルアカイベント一覧」シートの同期
 * ・状態が「手動編集」「除外」の行はそのまま保護
 * ・状態が「自動」の行を最新データで更新（既存の通知履歴フラグやスレッドIDは引き継ぐ）
 */
function syncEventsToSheet(incomingEvents) {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const sheet = ss.getSheetByName(SHEET_EVENTS);
  if (!sheet) throw new Error("シートが見つかりません: " + SHEET_EVENTS);

  const lastRow = sheet.getLastRow();
  // ヘッダー: 状態(1), カテゴリ(2), タイトル(3), 開始日時(4), 終了日時(5), 受取終了日時(6), デイリー有無(7), 感想スレッドID(8), 通知履歴フラグ(9), 補足・メモ(10), URL(11)
  // ※現在のシート構成（A:状態, B:カテゴリ, C:タイトル, D:開始日時, E:終了日時, F:受取終了日時, G:デイリー有無, H:感想スレッドID, I:通知履歴フラグ）に合わせ、J以降があれば保持
  const existingData = lastRow >= 2 ? sheet.getRange(2, 1, lastRow - 1, Math.max(9, sheet.getLastColumn())).getValues() : [];

  const preservedRows = [];
  const autoMetaMap = {}; // 既存の自動行から「感想スレッドID」「通知履歴フラグ」「手動で入れた受取終了/デイリー」を引き継ぐ

  for (let i = 0; i < existingData.length; i++) {
    const row = existingData[i];
    const status = String(row[0] || "").trim();
    const title = String(row[2] || "").trim();
    if (!title) continue;

    if (status === "手動編集" || status === "除外") {
      preservedRows.push(row.slice(0, 9));
    } else {
      const normKey = normalizeTitle(title);
      autoMetaMap[normKey] = {
        exchangeEnd: row[5] || "",
        dailyFlag: row[6] === true || String(row[6]).toUpperCase() === "TRUE",
        threadId: String(row[7] || "").trim(),
        notifiedFlags: String(row[8] || "").trim(),
      };
    }
  }

  // 保護行（手動編集・除外）のタイトル一覧（重複登録防止用）
  const preservedNormTitles = preservedRows.map(r => normalizeTitle(String(r[2] || "")));

  const newAutoRows = [];
  for (let j = 0; j < incomingEvents.length; j++) {
    const ev = incomingEvents[j];
    const title = String(ev.title || "").trim();
    if (!title) continue;

    const normKey = normalizeTitle(title);
    // 手動編集または除外に登録済みのイベントは自動行として追加しない
    const isOverridden = preservedNormTitles.some(p => p && (p === normKey || p.includes(normKey) || normKey.includes(p)));
    if (isOverridden) continue;

    const prevMeta = autoMetaMap[normKey] || {};
    const exchangeEnd = ev.exchange_end_dt || prevMeta.exchangeEnd || "";
    const hasDaily = Boolean(ev.has_daily) || Boolean(prevMeta.dailyFlag);
    const threadId = prevMeta.threadId || "";
    const notifiedFlags = prevMeta.notifiedFlags || "";

    newAutoRows.push([
      "自動",
      ev.category || "イベント",
      title,
      ev.start_dt || "",
      ev.end_dt || "",
      exchangeEnd,
      hasDaily,
      threadId,
      notifiedFlags,
    ]);
  }

  const finalRows = preservedRows.concat(newAutoRows);

  // 2行目以降をクリアして書き戻し
  if (lastRow >= 2) {
    sheet.getRange(2, 1, lastRow - 1, 9).clearContent();
  }
  if (finalRows.length > 0) {
    sheet.getRange(2, 1, finalRows.length, 9).setValues(finalRows);
    // G列（デイリー有無）をチェックボックス書式に統一
    sheet.getRange(2, 7, finalRows.length, 1).insertCheckboxes();
  }

  return { preserved: preservedRows.length, autoUpdated: newAutoRows.length };
}

/**
 * 「ニュース・公式情報」シートへの重複なし追記
 * ヘッダー: A:取得日時, B:媒体, C:タイトル, D:URL, E:朝刊紹介
 */
function appendNewsToSheet(incomingNews) {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const sheet = ss.getSheetByName(SHEET_NEWS);
  if (!sheet) throw new Error("シートが見つかりません: " + SHEET_NEWS);

  const lastRow = sheet.getLastRow();
  const existingRows = lastRow >= 2 ? sheet.getRange(2, 1, lastRow - 1, 5).getValues() : [];

  const existingUrls = new Set();
  const existingTitles = new Set();
  for (let i = 0; i < existingRows.length; i++) {
    const t = String(existingRows[i][2] || "").trim();
    const u = String(existingRows[i][3] || "").trim();
    if (u) existingUrls.add(u);
    if (t) existingTitles.add(t);
  }

  const rowsToAppend = [];
  for (let j = 0; j < incomingNews.length; j++) {
    const item = incomingNews[j];
    const title = String(item.title || "").trim();
    const url = String(item.url || "").trim();
    if (!title) continue;
    if ((url && existingUrls.has(url)) || existingTitles.has(title)) continue;

    rowsToAppend.push([
      item.fetched_at || Utilities.formatDate(new Date(), "Asia/Tokyo", "yyyy-MM-dd HH:mm"),
      item.media || "公式",
      title,
      url,
      "", // 朝刊紹介フラグ（空欄＝未紹介）
    ]);
    if (url) existingUrls.add(url);
    existingTitles.add(title);
  }

  if (rowsToAppend.length > 0) {
    sheet.getRange(lastRow + 1, 1, rowsToAppend.length, 5).setValues(rowsToAppend);
  }

  return { added: rowsToAppend.length };
}

function normalizeTitle(str) {
  return String(str || "")
    .replace(/【復刻】|\[復刻\]/g, "")
    .replace(/[\s「」『』【】()（）・：:]/g, "")
    .trim();
}
