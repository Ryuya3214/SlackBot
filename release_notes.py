"""
Salesforce リリースノート「変更ログ」ヘルプページ監視

対象ページは Aura 製 SPA のため、HTTP 取得では本文が得られない。
Playwright（Chrome）で描画した後の本文から
  「<件名> (Added the week of <日付>)」
  「<件名> (Updated the week of <日付>)」
の行を抽出し、前回状態との差分を返す。Removed / "the" 無し / 月の略記などの表記ゆれと、
日付表記の無い「分野: 件名」だけの行（タグ名 "Listed"）も項目として拾う（parse_items）。

メジャーバージョンアップ（Spring/Summer/Winter）ごとにページの URL の release= が
2 ずつ増える（260 → 262 → 264 …）。存在しない release を指定してもエラーにはならず
最新版のページが返るため、release+2 のページを開いて見出し
「Salesforce <Season> 'YY Release Notes」が現行と変わるかどうかで新リリースを検知する。
初期 URL は環境変数 RELEASE_NOTES_URL で指定できる。
"""

import os
import re

from playwright.sync_api import TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

# 英語版（最新）を巡回する。日本語版は反映が遅れる。
DEFAULT_RELEASE_NOTES_URL = (
    "https://help.salesforce.com/s/articleView"
    "?id=release-notes.rn_change_log.htm&release=264&type=5&language=en_US"
)
RELEASE_NOTES_URL = os.environ.get("RELEASE_NOTES_URL") or DEFAULT_RELEASE_NOTES_URL

# 標準形: 「<件名> (Added the week of <日付>)」。次の表記ゆれも拾う。
#   Added week of / added the week of / Removed / Added and then updated /
#   Nov. 2 / 19th / 末尾の "." や ">" / "week of" の無い (Added November 15, 2026) /
#   括弧の後ろに説明文が続く行
_DATE = r"[A-Z][a-z]{2,8}\.?\s*\d[^()]*?"
TAGGED_RE = re.compile(
    r"\((?P<tag>(?i:added and then updated|added|updated|removed))\b[\s.]*"
    r"(?:(?i:the)\s+)?(?:(?i:week)\s+(?i:of)\s+)?(?P<week>" + _DATE + r")\s*>?\)"
)
# 括弧が無く「… Added the week of November 9, 2026.」で終わる行
BARE_TAGGED_RE = re.compile(
    r"^(?P<title>[^:]{2,80}: .+?)\s+(?P<tag>Added|Updated|Removed)\s+(?:the\s+)?week\s+of\s+"
    r"(?P<week>" + _DATE + r")\.?\s*$"
)
# タグも日付も無い「分野: 件名」だけの行（Field Service Maps の項目など）
UNTAGGED_RE = re.compile(r"^[A-Z][^:]{1,80}: \S")
MONTH_HEADING_RE = re.compile(r"^[A-Z][a-z]+ \d{4}$")

TAG_CANON = {
    "added": "Added",
    "updated": "Updated",
    "removed": "Removed",
    "added and then updated": "Added and then updated",
}
UNTAGGED = "Listed"
# Slack 通知・AI 要約で使う日本語ラベル
TAG_LABEL = {
    "Added": "追加",
    "Updated": "更新",
    "Removed": "削除",
    "Added and then updated": "追加後に更新",
    UNTAGGED: "掲載（日付表記なし）",
}
# 状態ファイルの解析方式。変えたら状態を作り直す（大量の誤通知を避ける）
PARSER_VERSION = 2
RELEASE_PARAM_RE = re.compile(r"release=(\d+)")
RELEASE_NAME_RE = re.compile(r"^Salesforce\s+(?:Spring|Summer|Winter)\s*['’‘]?\s*\d{2}\s+Release Notes\s*$", re.M)

RELEASE_STEP = 2  # メジャーバージョンごとに release= が増える幅
MAX_RELEASE_JUMPS = 3  # 1 回の実行で先に進めるリリース数の上限

# 取得結果がこの件数未満、または前回の 80% 未満なら取得失敗とみなす
MIN_ITEMS = 100
MIN_RATIO = 0.8


def release_number(url: str) -> int:
    m = RELEASE_PARAM_RE.search(url)
    return int(m.group(1)) if m else 0


def with_release(url: str, number: int) -> str:
    return RELEASE_PARAM_RE.sub(f"release={number}", url)


def _render_text(browser, url: str, wait_js: str, timeout_ms: int = 60_000) -> str:
    """ページを描画して本文を返す。wait_js が真にならなくても取得できた本文は返す。"""
    page = browser.new_context(locale="en-US").new_page()
    try:
        page.goto(url, wait_until="networkidle", timeout=90_000)
        try:
            page.wait_for_function(wait_js, timeout=timeout_ms)
        except PlaywrightTimeout:
            pass
        return page.inner_text("body")
    finally:
        page.close()


def _launch(p):
    try:
        return p.chromium.launch(channel="chrome", headless=True)
    except Exception:
        return p.chromium.launch(headless=True)


def _release_name(text: str) -> str | None:
    m = RELEASE_NAME_RE.search(text)
    return m.group(0).strip() if m else None


_NAME_WAIT_JS = (
    "/Salesforce\\s+(Spring|Summer|Winter)\\s*['’‘]?\\s*\\d{2}\\s+Release Notes/"
    ".test(document.body.innerText)"
)


def detect_new_release_url(url: str) -> str | None:
    """現行より新しいリリースのページがあれば、その URL を返す（無ければ None）。

    release+2 のページの見出しが現行ページと異なれば新リリースとみなす。
    見出しを読み取れない場合は誤検知を避けて None を返す。
    """
    current_url = url
    with sync_playwright() as p:
        browser = _launch(p)
        try:
            current_name = _release_name(_render_text(browser, current_url, _NAME_WAIT_JS))
            if not current_name:
                return None
            for _ in range(MAX_RELEASE_JUMPS):
                candidate = with_release(current_url, release_number(current_url) + RELEASE_STEP)
                name = _release_name(_render_text(browser, candidate, _NAME_WAIT_JS))
                if not name or name == current_name:
                    break
                print(f"新リリースを検出: {current_name} → {name} ({candidate})")
                current_url, current_name = candidate, name
        finally:
            browser.close()
    return current_url if current_url != url else None


def fetch_release_note_items(url: str = RELEASE_NOTES_URL) -> dict[str, dict]:
    """変更ログの項目を {キー: {title, tag, week, detail}} で返す。

    新リリース直後は項目が 0 件のことがあるため、項目が現れなくても例外にはしない。
    """
    with sync_playwright() as p:
        browser = _launch(p)
        try:
            text = _render_text(browser, url, "document.body.innerText.includes('the week of')")
        finally:
            browser.close()

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return parse_items(lines)


def _parse_line(line: str) -> dict | None:
    """1 行が変更ログの項目なら {title, tag, week, tail} を返す。"""
    m = TAGGED_RE.search(line)
    if m:
        return {
            "title": line[: m.start()].strip(),
            "tag": TAG_CANON[m["tag"].lower()],
            "week": m["week"].strip(),
            "tail": line[m.end():].strip(" ."),
        }
    m = BARE_TAGGED_RE.match(line)
    if m:
        return {"title": m["title"].strip(), "tag": m["tag"].capitalize(), "week": m["week"].strip(), "tail": ""}
    if UNTAGGED_RE.match(line):
        return {"title": line, "tag": UNTAGGED, "week": "", "tail": ""}
    return None


def parse_items(lines: list[str]) -> dict[str, dict]:
    """本文の行リストから項目を抽出する（通信なし）。

    最初の月見出し（例: "December 2026"）より前はナビゲーション等なので対象外。
    項目の直後の 1 行が項目でも月見出しでもなければ、その項目の説明文として扱い、
    項目としては数えない。ただし Added の直後の行が「分野: 件名」形式なら、
    日付表記の無い別項目とみなして読み飛ばさない。
    """
    start = next((i for i, ln in enumerate(lines) if MONTH_HEADING_RE.match(ln)), None)
    if start is None:
        return {}
    items: dict[str, dict] = {}
    i = start
    while i < len(lines):
        parsed = _parse_line(lines[i]) if not MONTH_HEADING_RE.match(lines[i]) else None
        i += 1
        if not parsed:
            continue
        detail = parsed["tail"]
        if i < len(lines) and parsed["tag"] != UNTAGGED:
            nxt = lines[i]
            nxt_is_item = MONTH_HEADING_RE.match(nxt) or TAGGED_RE.search(nxt) or BARE_TAGGED_RE.match(nxt)
            if parsed["tag"] == "Added" and UNTAGGED_RE.match(nxt):
                nxt_is_item = True
            if not nxt_is_item:
                if parsed["tag"] != "Added" and not detail:
                    detail = nxt
                i += 1  # 説明文は項目として数えない
        key = f"{parsed['title']} | {parsed['tag']} | {parsed['week']}"
        items[key] = {
            "title": parsed["title"],
            "tag": parsed["tag"],
            "week": parsed["week"],
            "detail": detail,
        }
    return items


def is_plausible(items: dict, prev_items: dict, allow_small: bool = False) -> bool:
    """部分的な取得結果で状態を上書きしないための検査。

    allow_small: 新リリース直後など、件数が少ないのが正常な場合に True。
    """
    if prev_items:
        return len(items) >= len(prev_items) * MIN_RATIO
    return allow_small or len(items) >= MIN_ITEMS


def diff_items(prev_items: dict, curr_items: dict) -> list[dict]:
    """前回に無かった項目（新規追記・更新）を返す。"""
    return [v for k, v in curr_items.items() if k not in prev_items]
