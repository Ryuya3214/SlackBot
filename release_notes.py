"""
Salesforce リリースノート「変更ログ」ヘルプページ監視

対象ページは Aura 製 SPA のため、HTTP 取得では本文が得られない。
Playwright（Chrome）で描画した後の本文から
  「<件名> (Added the week of <日付>)」
  「<件名> (Updated the week of <日付>)」
の行を抽出し、前回状態との差分を返す。

メジャーバージョンアップ（Spring/Summer/Winter）ごとにページの URL が変わるため、
URL は環境変数 RELEASE_NOTES_URL で差し替える。
"""

import os
import re

from playwright.sync_api import sync_playwright

# 英語版（最新）を巡回する。日本語版は反映が遅れる。
DEFAULT_RELEASE_NOTES_URL = (
    "https://help.salesforce.com/s/articleView"
    "?id=release-notes.rn_change_log.htm&release=264&type=5&language=en_US"
)
RELEASE_NOTES_URL = os.environ.get("RELEASE_NOTES_URL") or DEFAULT_RELEASE_NOTES_URL

ITEM_RE = re.compile(r"^(?P<title>.+?)\s*\((?P<tag>Added|Updated) the week of (?P<week>[^)]+)\)\s*$")
MONTH_HEADING_RE = re.compile(r"^[A-Z][a-z]+ \d{4}$")

# 取得結果がこの件数未満、または前回の 80% 未満なら取得失敗とみなす
MIN_ITEMS = 100
MIN_RATIO = 0.8


def fetch_release_note_items(url: str = RELEASE_NOTES_URL) -> dict[str, dict]:
    """変更ログの項目を {キー: {title, tag, week, detail}} で返す。"""
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=True)
        except Exception:
            browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_context(locale="en-US").new_page()
            page.goto(url, wait_until="networkidle", timeout=90_000)
            page.wait_for_function(
                "document.body.innerText.includes('the week of')", timeout=60_000
            )
            text = page.inner_text("body")
        finally:
            browser.close()

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    items: dict[str, dict] = {}
    for i, line in enumerate(lines):
        m = ITEM_RE.match(line)
        if not m:
            continue
        detail = ""
        if m["tag"] == "Updated" and i + 1 < len(lines):
            nxt = lines[i + 1]
            if not ITEM_RE.match(nxt) and not MONTH_HEADING_RE.match(nxt):
                detail = nxt
        key = f"{m['title']} | {m['tag']} | {m['week']}"
        items[key] = {
            "title": m["title"],
            "tag": m["tag"],
            "week": m["week"],
            "detail": detail,
        }
    return items


def is_plausible(items: dict, prev_items: dict) -> bool:
    """部分的な取得結果で状態を上書きしないための検査。"""
    if len(items) < MIN_ITEMS:
        return False
    if prev_items and len(items) < len(prev_items) * MIN_RATIO:
        return False
    return True


def diff_items(prev_items: dict, curr_items: dict) -> list[dict]:
    """前回に無かった項目（新規追記・更新）を返す。"""
    return [v for k, v in curr_items.items() if k not in prev_items]


MAX_ITEMS_IN_MESSAGE = 20
MAX_MESSAGE_CHARS = 3500


def format_release_notes_message(new_items: list[dict], url: str = RELEASE_NOTES_URL) -> str:
    lines = ["*Salesforce リリースノート変更ログ 更新通知*"]
    for it in new_items[:MAX_ITEMS_IN_MESSAGE]:
        label = "🆕 追記" if it["tag"] == "Added" else "🔄 更新"
        entry = f"{label}（{it['week']}週） {it['title']}"
        if it["detail"]:
            entry += f"\n  {it['detail']}"
        lines.append(entry)
    rest = len(new_items) - MAX_ITEMS_IN_MESSAGE
    if rest > 0:
        lines.append(f"…ほか {rest} 件")
    lines.append(f"詳細: {url}")
    msg = "\n".join(lines)
    if len(msg) > MAX_MESSAGE_CHARS:
        msg = msg[: MAX_MESSAGE_CHARS - 20] + "\n…（省略）\n詳細: " + url
    return msg
