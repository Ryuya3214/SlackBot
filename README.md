# Salesforce Status Slack Bot

Salesforce Services の日本インスタンス（`countryCode: JP`）のステータスを 15 分ごとに監視し、障害発生・復旧時に Slack へ自動通知する GitHub Actions ボットです。

**Slack ワークフロービルダーの Webhook** を使うため、ワークスペース管理者の許可不要で動作します。

## 仕組み

```
GitHub Actions (Cron: */15 * * * *)
  └─ check_status.py
       ├─ Salesforce Status API から JP インスタンスを取得
       ├─ リリースノート変更ログ（英語版ヘルプページ）を Playwright で取得
       ├─ state.json（Actions Cache）と差分比較
       └─ 変化あり → Slack ワークフロー Webhook URL に POST → チャンネルへ投稿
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

### 3. GitHub Actions を有効にして動作確認する

リポジトリの **Actions** タブを開き、ワークフローを有効化します。  
**Run workflow** ボタンで手動実行して Slack への投稿を確認してください。

> 初回実行時は `state.json` がないため、現在アクティブな全 JP インスタンスが「新規」として通知されます。2 回目以降は差分のみ通知されます。

---

## 監視対象

- **製品**: Salesforce Services
- **対象インスタンス**: `countryCode == "JP"` かつ `isActive == true`（日本のみ）
- **通知条件**: ステータス変化（OK → 障害 / 障害 → OK）または新規インシデント発生

| ステータス | 意味 |
|---|---|
| `OK` | ✅ 正常稼働 |
| `MINOR_INCIDENT_CORE` | ⚠️ 軽微な障害 |
| `MAJOR_INCIDENT_CORE` | 🔴 重大な障害 |
| `MAINTENANCE` | 🔵 メンテナンス中 |
| `INFORMATIONAL` | ℹ️ 情報提供のみ |

---

## リリースノート変更ログの監視

リリースノートの変更ログ（`(Added the week of …)` / `(Updated the week of …)` が追記されるページ）を巡回し、**前回に無かった項目**を Slack に通知します。

- 対象は**英語版**ページ（`language=en_US`）。日本語版は反映が遅れるため使いません
- ページは JavaScript で描画されるため、`release_notes.py` が Playwright（Chromium）で本文を取得します
- 初回実行は**ベースライン保存のみ**で通知しません（既存の約 900 件を一括通知しないため）
- 取得失敗・件数異常（100 件未満、または前回の 80% 未満）のときは前回状態を維持し、通知しません。障害監視は継続します
- 通知は「🆕 追記」「🔄 更新」の別、追記週、件名（更新は更新内容の 1 行）、ページ URL です

### メジャーバージョンアップ時の URL 変更（年 3 回: Spring / Summer / Winter）

ページ URL の `release=` の値がリリースごとに変わります。Spring '27（2027 年 2 月頃）などへ切り替えるときは、次の手順で更新してください。

1. 新しい変更ログページを英語版で開き、URL をコピーする（末尾に `&language=en_US` を付ける）
2. リポジトリ → Settings → Secrets and variables → Actions → **Variables** → `RELEASE_NOTES_URL` を新規作成（または更新）
保存済みの URL と現在の URL が異なる場合は、その回を**ベースライン保存のみ**（通知なし）として扱うため、新しいページの項目が一括通知されることはありません。Cache の削除も不要です。

URL を設定しない場合は `release_notes.py` の既定値（`release=264`）を使います。

---

## ファイル構成

```
SlackBot/
├── .github/
│   └── workflows/
│       └── salesforce-status.yml   # Cron 定義（15分ごと）
├── check_status.py                  # メインスクリプト
├── release_notes.py                 # リリースノート変更ログの取得・差分・整形
├── requirements.txt                 # 依存ライブラリ（requests / playwright）
└── README.md
```

---

## ローカルでのテスト

```bash
pip install -r requirements.txt
playwright install chromium
export SLACK_WEBHOOK_URL="https://hooks.slack.com/triggers/..."
python check_status.py
```
