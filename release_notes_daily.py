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
BATCH_SIZE = 30  # Gemini に 1 回で渡す件数（出力長の上限対策）
MAX_MESSAGE_CHARS = 3500

PROMPT = """あなたは Salesforce の管理者向けに、リリースノートの変更ログを日本語で要約する担当者です。
以下は、前回の確認以降に追加（Added）または更新（Updated）された項目です。
「機能: 件名」の形式で、機能分野が先頭に付いています。

【出力ルール】
- 重要度の高い順に並べる。次に該当するものは「要注意」として先頭に置く:
  ログイン・認証・MFA・SSO・API 連携・接続アプリ・権限・セキュリティ・Release Update（強制適用）・廃止（retire / deprecate / end of life）
- 各項目は次の形式で、1 項目あたり 2 行以内にする:
  ・[要注意] か [通常] 【機能分野】日本語の件名
    何が変わるか・影響を 1 文で（原文に書かれていないことは推測しない）
- 更新（Updated）の項目は、更新内容（detail）を踏まえて何が更新されたかを書く
- 固有名詞（製品名・機能名）は英語のまま残してよい
- 前置き・結びの文章は書かない

【項目】
{items}
"""


def render_items_for_prompt(items: list[dict]) -> str:
    lines = []
    for it in items:
        kind = "追加" if it["tag"] == "Added" else "更新"
        line = f"- ({kind}, {it['week']}週) {it['title']}"
        if it["detail"]:
            line += f"\n  更新内容: {it['detail']}"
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
    """Gemini で日本語要約する。失敗したら例外を送出する。"""
    from google import genai

    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY が設定されていません")

    client = genai.Client(api_key=GEMINI_API_KEY)
    models = candidate_models(client)
    parts: list[str] = []
    for start in range(0, len(items), BATCH_SIZE):
        prompt = PROMPT.format(items=render_items_for_prompt(items[start:start + BATCH_SIZE]))
        last_error: Exception | None = None
        for model in models:
            try:
                resp = client.models.generate_content(model=model, contents=prompt)
                text = (resp.text or "").strip()
                if text:
                    parts.append(text)
                    break
            except Exception as e:  # noqa: BLE001
                last_error = e
                print(f"モデル '{model}' で失敗: {e}", file=sys.stderr)
        else:
            raise RuntimeError(f"Gemini での要約に失敗しました: {last_error}")
    return "\n".join(parts)


def format_fallback(items: list[dict]) -> str:
    """AI を使えないときの英語原文表示。"""
    lines = []
    for it in items:
        label = "追記" if it["tag"] == "Added" else "更新"
        entry = f"・[{label}]（{it['week']}週）{it['title']}"
        if it["detail"]:
            entry += f"\n    {it['detail']}"
        lines.append(entry)
    return "\n".join(lines)


def build_message(items: list[dict], summary_text: str, ai_ok: bool, omitted: int, url: str) -> str:
    added = sum(1 for i in items if i["tag"] == "Added")
    updated = len(items) - added
    head = f"*Salesforce リリースノート変更ログ（{added} 件追加 / {updated} 件更新）*"
    if not ai_ok:
        head += "\n※ AI 要約に失敗したため原文（英語）のまま表示します"
    body = summary_text
    if omitted > 0:
        body += f"\n…ほか {omitted} 件は下記ページで確認してください"
    msg = f"{head}\n\n{body}\n\n詳細: {url}"
    if len(msg) > MAX_MESSAGE_CHARS:
        msg = msg[: MAX_MESSAGE_CHARS - 40] + f"\n…（省略）\n詳細: {url}"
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
        json.dumps({"url": url, "items": items}, ensure_ascii=False, indent=2),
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


def main() -> None:
    url = release_notes.RELEASE_NOTES_URL
    print(f"リリースノート変更ログを取得中… {url}")
    items = release_notes.fetch_release_note_items(url)
    print(f"  取得: {len(items)} 件")

    state = load_state()
    prev_items = state.get("items")
    url_changed = prev_items is not None and state.get("url") != url

    if not release_notes.is_plausible(items, {} if url_changed else (prev_items or {})):
        print(f"ERROR: 取得件数が異常です（{len(items)} 件）。状態を更新せず終了します。", file=sys.stderr)
        sys.exit(1)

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
