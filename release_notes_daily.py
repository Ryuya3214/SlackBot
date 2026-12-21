"""
Salesforce リリースノート変更ログの日次サマリ → Slack 投稿

流れ:
  1. 変更ログ（英語版）を取得し、前回状態（release_notes_state.json）との差分を求める
  2. 差分があれば Gemini で日本語に要約する（失敗時は英語の原文のまま整形）
  3. Slack ワークフロー Webhook に投稿する（差分なしの日は投稿しない）

状態は Slack 投稿が成功した後にだけ更新する（投稿失敗時は翌日に再通知される）。
"""

import json
import os
import sys
from pathlib import Path

import requests

import release_notes

SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
STATE_FILE = Path(os.environ.get("RELEASE_NOTES_STATE_FILE", "release_notes_state.json"))

# 優先して使うモデル。利用できない場合は models.list() の結果から flash 系を順に試す
PREFERRED_MODELS = ["gemini-3.8-flash", "gemini-2.5-flash", "gemini-2.0-flash"]

MAX_ITEMS_FOR_AI = 60  # 1 回の要約に渡す最大件数
MAX_MESSAGE_CHARS = 3500

PROMPT = """あなたは Salesforce 管理者向けに、リリースノートの変更ログを日本語で要約する担当者です。
読み手は、これを読んで「自分の組織で何か対応が要るか」を数秒で判断したい管理者です。

以下は、前回の確認以降に変更ログへ載った項目です。区分は「追加」「更新」「追加後に更新」「削除」「掲載（日付表記なし）」のいずれかです。
各項目は「機能分野: 件名」の形式で、更新・削除には説明が付いていることがあります。
「削除」は、いったん公開されたリリースノートが取り下げられたことを表します。

【出力形式】（この形式だけを出力する。前置き・結びは書かない）
■ 要注意（確認・対応が必要になり得るもの）
・【機能分野】日本語の件名
　└ 何が変わるか／何に影響するかを 1 文で

■ その他
・【機能分野】日本語の件名 ― 要点を 1 文で

【ルール】
- 「要注意」に入れるのは次に該当するものだけ:
  ログイン・認証・MFA・SSO・API 連携・接続アプリ・権限・セキュリティ・Release Update（強制適用）・廃止（retire / deprecate / end of life）・既存の動作が変わるもの
- 新機能の追加や、機能の一般提供開始（GA）、対応国・言語の追加は「その他」に入れる
- 該当がない区分は、見出しごと書かない
- 同じ機能が複数回出てきたら、1 つにまとめる（追加と更新が両方ある場合は、更新内容を踏まえて 1 項目にする）
- 件名は日本語に訳す。製品名・機能名（Agentforce、Release Update など）は英語のまま残す
- 要点は原文に書かれていることだけで書く。書かれていない影響や、対応方法を推測しない
- 太字記号（アスタリスク）や Markdown は使わない

【項目】
{items}
"""


def render_items_for_prompt(items: list[dict]) -> str:
    lines = []
    for it in items:
        kind = release_notes.TAG_LABEL.get(it["tag"], it["tag"])
        when = f", {it['week']} の週" if it["week"] else ""
        line = f"- ({kind}{when}) {it['title']}"
        if it["detail"]:
            line += f"\n  説明(原文): {it['detail']}"
        lines.append(line)
    return "\n".join(lines)


def candidate_models(client) -> list[str]:
    available: list[str] = []
    try:
        for m in client.models.list():
            name = (getattr(m, "name", "") or "").replace("models/", "")
            if name.startswith("gemini") and "flash" in name and "image" not in name and "tts" not in name:
                available.append(name)
    except Exception as e:  # noqa: BLE001
        print(f"モデル一覧の取得に失敗: {e}", file=sys.stderr)
    ordered = [m for m in PREFERRED_MODELS if m in available] + available + PREFERRED_MODELS
    return list(dict.fromkeys(ordered))


def summarize_with_gemini(items: list[dict]) -> str:
    """Gemini で日本語要約する。失敗したら例外を送出する。

    同じ機能の「追加」と「更新」を 1 項目にまとめ、見出しも 1 組にするため、
    分割せず 1 回の呼び出しで全件を渡す。
    """
    from google import genai

    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY が設定されていません")

    client = genai.Client(api_key=GEMINI_API_KEY)
    prompt = PROMPT.format(items=render_items_for_prompt(items))
    last_error: Exception | None = None
    for model in candidate_models(client):
        try:
            resp = client.models.generate_content(model=model, contents=prompt)
            text = (resp.text or "").strip()
            if text:
                return text
            last_error = RuntimeError(f"モデル '{model}' の応答が空でした")
        except Exception as e:  # noqa: BLE001
            last_error = e
            print(f"モデル '{model}' で失敗: {e}", file=sys.stderr)
    raise RuntimeError(f"Gemini での要約に失敗しました: {last_error}")


def format_fallback(items: list[dict]) -> str:
    """AI を使えないときの原文（英語）表示。同じ件名は 1 つにまとめる。"""
    grouped: dict[str, list[dict]] = {}
    for it in items:
        grouped.setdefault(it["title"], []).append(it)
    lines = []
    for title, group in grouped.items():
        lines.append(f"・{title}")
        for it in group:
            label = release_notes.TAG_LABEL.get(it["tag"], it["tag"])
            when = f"（{it['week']} の週）" if it["week"] else ""
            lines.append(f"　└ {label}{when}" + (f" {it['detail']}" if it["detail"] else ""))
    return "\n".join(lines)


def build_message(items: list[dict], summary_text: str, ai_ok: bool, omitted: int, url: str) -> str:
    """Slack ワークフローは太字記法を解釈しないため、記号による装飾は使わない。"""
    titles = len({i["title"] for i in items})
    head = f"【Salesforce リリースノート 変更ログ】新しい変更が {titles} 件ありました"
    if not ai_ok:
        head += "\n※ AI 要約に失敗したため、原文（英語）のまま表示します"
    body = summary_text
    if omitted > 0:
        body += f"\n\n…ほか {omitted} 件は下記ページで確認してください"
    msg = f"{head}\n\n{body}\n\n▼ 変更ログ（英語版）\n{url}"
    if len(msg) > MAX_MESSAGE_CHARS:
        msg = msg[: MAX_MESSAGE_CHARS - 60] + f"\n…（省略）\n\n▼ 変更ログ（英語版）\n{url}"
    return msg


def post_to_slack(message: str) -> None:
    if not SLACK_WEBHOOK_URL:
        print("ERROR: SLACK_WEBHOOK_URL が設定されていません。", file=sys.stderr)
        sys.exit(1)
    resp = requests.post(
        SLACK_WEBHOOK_URL,
        json={"message": message},
        headers={"Content-Type": "application/json"},
        timeout=15,
    )
    resp.raise_for_status()


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def save_state(url: str, items: dict) -> None:
    STATE_FILE.write_text(
        json.dumps(
            {"url": url, "parser": release_notes.PARSER_VERSION, "items": items},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def prioritize(items: list[dict]) -> list[dict]:
    """AI に渡す件数を絞る際、認証・API 系を先に残す。"""
    def score(it: dict) -> int:
        t = it["title"].lower()
        keys = ("identity", "login", "authentication", "mfa", "sso", "api", "security",
                "connected app", "permission", "release update", "retire", "deprecat")
        return 0 if any(k in t for k in keys) else 1
    return sorted(items, key=score)


def resolve_start_url(state: dict) -> str:
    """監視開始 URL を決める。状態に保存した URL と設定 URL のうち release が新しい方を使う。"""
    configured = release_notes.RELEASE_NOTES_URL
    saved = state.get("url")
    if saved and release_notes.release_number(saved) >= release_notes.release_number(configured):
        return saved
    return configured


def main() -> None:
    state = load_state()
    url = resolve_start_url(state)

    switched = False
    try:
        new_url = release_notes.detect_new_release_url(url)
    except Exception as e:  # noqa: BLE001
        print(f"WARNING: 新リリースの検知に失敗しました（現行 URL で続行）: {e}", file=sys.stderr)
        new_url = None
    if new_url:
        print(f"監視 URL を切り替えます: {url} → {new_url}")
        url, switched = new_url, True

    print(f"リリースノート変更ログを取得中… {url}")
    items = release_notes.fetch_release_note_items(url)
    print(f"  取得: {len(items)} 件")

    prev_items = state.get("items")
    # URL または解析方式が変わると項目キーが一致しないため、通知せずベースラインを作り直す
    url_changed = prev_items is not None and (
        state.get("url") != url or state.get("parser") != release_notes.PARSER_VERSION
    )

    # 新リリース直後は項目が少ない（0 件のこともある）ため件数検査を緩める
    allow_small = switched or prev_items == {}
    if not release_notes.is_plausible(items, {} if url_changed else (prev_items or {}), allow_small):
        print(f"ERROR: 取得件数が異常です（{len(items)} 件）。状態を更新せず終了します。", file=sys.stderr)
        sys.exit(1)

    if switched:
        post_to_slack(
            "【Salesforce リリースノート】新しいリリースのページを検知しました。"
            f"今後の変更ログはこちらから取得します。\n\n{url}"
        )
        print("新リリース検知を Slack に通知しました。ベースラインを保存します。")
        save_state(url, items)
        return

    if prev_items is None or url_changed:
        print("初回取得または URL 変更のため、ベースライン保存のみ行います（通知なし）。")
        save_state(url, items)
        return

    new_items = release_notes.diff_items(prev_items, items)
    if not new_items:
        print("差分なし。投稿しません。")
        save_state(url, items)
        return

    print(f"差分: {len(new_items)} 件")
    target = prioritize(new_items)[:MAX_ITEMS_FOR_AI]
    omitted = len(new_items) - len(target)

    try:
        summary = summarize_with_gemini(target)
        ai_ok = True
    except Exception as e:  # noqa: BLE001
        print(f"WARNING: {e}", file=sys.stderr)
        summary = format_fallback(target)
        ai_ok = False

    post_to_slack(build_message(new_items, summary, ai_ok, omitted, url))
    print("Slack への投稿が完了しました。")
    save_state(url, items)  # 投稿成功後にのみ状態を更新する


if __name__ == "__main__":
    main()
