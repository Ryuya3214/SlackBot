# Salesforce Status Slack Bot

Salesforce Services の日本インスタンス（`countryCode: JP`）のステータスを 15 分ごとに監視し、障害発生・復旧時に Slack へ自動通知する GitHub Actions ボットです。

**Slack ワークフロービルダーの Webhook** を使うため、ワークスペース管理者の許可不要で動作します。

## 仕組み

```
GitHub Actions (Cron: */15 * * * *)
  └─ check_status.py
       ├─ Salesforce Status API から JP インスタンスを取得
       ├─ state.json（Actions Cache）と差分比較
       └─ 変化あり → Slack ワークフロー Webhook URL に POST → チャンネルへ投稿

cron-job.org（平日朝）→ GitHub API workflow_dispatch
  └─ release_notes_daily.py（リリースノート変更ログの日次サマリ）
       ├─ 変更ログ（英語版）を Playwright で取得
       ├─ release_notes_state.json（Actions Cache）と差分比較
       └─ 差分あり → Gemini で日本語要約 → Slack ワークフロー Webhook に POST
```

---

## セットアップ

### 1. Slack ワークフローを作成して Webhook URL を取得する

1. Slack で **ワークフロービルダー** を開く（左サイドバー「その他」→「自動化」）
2. 「新しいワークフロー」→「ゼロから作成」
3. トリガーに **「Webhook から」** を選択
4. データ変数を追加：
   - キー: `message`
   - データタイプ: `テキスト`
5. 「続行する」→ 次のステップで **「メッセージを送信する」** を追加
6. 投稿先チャンネルを選択し、本文に `{{message}}` を入力
7. ワークフローを公開 → 表示された **Webhook URL** をコピー

### 2. GitHub Secrets に登録する

```
リポジトリ → Settings → Secrets and variables → Actions → New repository secret
```

| Secret 名 | 内容 |
|---|---|
| `SLACK_WEBHOOK_URL` | 手順 1 でコピーした Webhook URL |
| `GEMINI_API_KEY` | リリースノートの日本語要約用。[Google AI Studio](https://aistudio.google.com/) で無料発行（日次サマリのみ使用） |

### 3. GitHub Actions を有効にして動作確認する

リポジトリの **Actions** タブを開き、ワークフローを有効化します。  
**Run workflow** ボタンで手動実行して Slack への投稿を確認してください。

> 初回実行時は `state.json` がないため、現在アクティブなインシデントと一般通知がすべて「新規」として通知されます。2 回目以降は差分のみ通知されます。

---

## 監視対象

- **製品**: Salesforce Services
- **対象インスタンス**: `JPN156`（本番環境）、`JPN6S`（Systest 環境）
- **通知条件**: インシデントの発生・復旧、一般通知（Security Advisory など）の新規公開・クローズ。ID の増減だけで判定するため、経過の文面が更新されただけでは通知しません

### 通知の内容

Slack ワークフローは `*…*` の太字記法を解釈しないため、記号による装飾は使わず、`【】` と全角スペースの字下げで整えています。AI（Gemini）は使わず、API の値を日本語ラベルに置き換えて表示します。

| 種別 | 表示する項目 |
|---|---|
| 障害の発生・復旧 | 環境、障害の種類、コア機能か、対象サービス、影響の種類と重大度、発生時刻（JST）、最終更新時刻（復旧時）、最新の経過（原文・英語）、詳細 URL |
| 一般通知の公開・クローズ | セキュリティ通知かお知らせか、件名、公開時刻（JST）、内容（原文・英語）または最終の経過（原文）、詳細 URL |

原文（英語）は 280 文字で切り詰めます。詳細は URL のページで確認してください。

> 旧形式の `state.json` に保存された項目（発生時刻などが無いもの）でも動作します。その場合、復旧通知の表示は旧来と同程度の簡素な内容になります。

---

## リリースノート変更ログの日次サマリ

リリースノートの変更ログ（`(Added the week of …)` / `(Updated the week of …)` が追記されるページ）を、**平日朝に 1 回**巡回し、前回から増えた項目を **Gemini で日本語に要約**して Slack に投稿します。ワークフローは `release-notes-daily.yml` です。

- 対象は**英語版**ページ（`language=en_US`）。日本語版は反映が遅れるため使いません
- ページは JavaScript で描画されるため、`release_notes.py` が Playwright（Chromium）で本文を取得します
- 差分がない日は**投稿しません**
- 要約は「[要注意]」を先頭に並べます。ログイン・認証・MFA・SSO・API 連携・権限・セキュリティ・Release Update・廃止に関わる項目が対象です
- Gemini が使えない場合は、英語の原文のまま投稿します（メッセージ冒頭に注記が付きます）
- 初回実行は**ベースライン保存のみ**で投稿しません（既存の約 900 件を一括投稿しないため）
- 取得件数が異常（100 件未満、または前回の 80% 未満）のときは、状態を更新せずワークフローを失敗させます
- 状態は Slack 投稿が成功した後にだけ更新します。投稿に失敗した場合は、翌日に同じ差分が再度通知されます
- 要約対象は 1 回あたり最大 60 件です。超えた分は件数のみ表示し、ページ URL で確認してもらいます

### 起動方法（cron-job.org）

GitHub の `schedule` は数時間の遅延・欠落が確認されたため使いません。ITNews と同じく、cron-job.org から `workflow_dispatch` を呼びます。

| 項目 | 設定値 |
|---|---|
| URL | `https://api.github.com/repos/Ryuya3214/SlackBot/actions/workflows/release-notes-daily.yml/dispatches` |
| Method | `POST` |
| Body | `{"ref":"main"}` |
| Headers | `Authorization: Bearer <PAT>` / `Accept: application/vnd.github+json` / `Content-Type: application/json` |
| Schedule | 月〜金、希望の時刻（`Asia/Tokyo`） |

PAT は Fine-grained token で、対象リポジトリを `Ryuya3214/SlackBot` にし、Actions を Read and write にします。

### メジャーバージョンアップ時の URL 変更（年 3 回: Spring / Summer / Winter）

ページ URL の `release=` の値がリリースごとに変わります。Spring '27（2027 年 2 月頃）などへ切り替えるときは、次の手順で更新してください。

1. 新しい変更ログページを英語版で開き、URL をコピーする（末尾に `&language=en_US` を付ける）
2. リポジトリ → Settings → Secrets and variables → Actions → **Variables** → `RELEASE_NOTES_URL` を新規作成（または更新）

保存済みの URL と現在の URL が異なる場合は、その回を**ベースライン保存のみ**（投稿なし）として扱うため、新しいページの項目が一括投稿されることはありません。Cache の削除も不要です。

URL を設定しない場合は `release_notes.py` の既定値（`release=264`）を使います。

---

## ファイル構成

```
SlackBot/
├── .github/
│   └── workflows/
│       ├── salesforce-status.yml    # 障害監視（15分ごと）
│       └── release-notes-daily.yml  # リリースノート日次サマリ（workflow_dispatch）
├── check_status.py                  # 障害監視スクリプト
├── release_notes.py                 # 変更ログの取得・差分
├── release_notes_daily.py           # 日次サマリ（Gemini 要約・Slack 投稿）
├── requirements.txt                 # 障害監視の依存（requests のみ）
├── requirements-release-notes.txt   # 日次サマリの依存（requests / playwright / google-genai）
└── README.md
```

---

## ローカルでのテスト

```bash
pip install -r requirements.txt
export SLACK_WEBHOOK_URL="https://hooks.slack.com/triggers/..."
python check_status.py
```

日次サマリ:

```bash
pip install -r requirements-release-notes.txt
playwright install chromium
export SLACK_WEBHOOK_URL="https://hooks.slack.com/triggers/..."
export GEMINI_API_KEY="..."
python release_notes_daily.py
```
