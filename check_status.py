"""
Salesforce Services ステータス監視 → Slack ワークフロー Webhook 通知スクリプト

監視対象:
  - TARGET_INSTANCES に列挙したインスタンスのサービスごとのインシデント
  - Salesforce グローバル一般通知（GeneralMessages / Security Advisory など）
通知条件: 新規インシデント発生・既存インシデント復旧、新規一般通知公開・クローズ
通知方法: Slack ワークフロービルダーの Webhook URL に POST
"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

JST = timezone(timedelta(hours=9))

SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL", "")
STATE_FILE = Path("state.json")

# 監視対象インスタンス: キー → 表示名
TARGET_INSTANCES = {
    "JPN156": "本番環境",
    "JPN6S": "Systest環境",
}

# サービスキー → 日本語表示名
SERVICE_LABEL = {
    "coreService": "コアサービス",
    "Agentforce": "Agentforce",
    "AgentforceContactCenter": "Agentforce Contact Center",
    "AgentforceVoice": "Agentforce Voice",
    "analytics": "Analytics",
    "B2BCommerce": "B2B Commerce",
    "B2B2CCommerce": "B2B2C Commerce",
    "Communities": "Experience Cloud (Communities)",
    "CPQandBilling": "CPQ & Billing",
    "Customer360Audiences": "Marketing Cloud CDP",
    "EinsteinBots": "Einstein Bots",
    "FieldServiceCorePlatform": "Field Service Core Platform",
    "FieldServiceMobile": "Field Service Mobile",
    "FieldServiceScheduling": "Field Service Scheduling",
    "FieldServiceVRA": "Field Service VRA",
    "liveAgent": "Live Agent",
    "MCGrowth": "Marketing Cloud Growth",
    "PromptStudio": "Prompt Studio",
    "SalesforceCMS": "Salesforce CMS",
    "SALESFORCEORDERMANAGEMENT": "Order Management",
    "SalesforceUnifiedMessaging": "Unified Messaging",
    "ServiceCloudMessagingChannels": "Service Cloud Messaging",
    "ServiceCloudVoice": "Service Cloud Voice",
    "search": "検索 (Search)",
}

# インシデントステータス → 日本語ラベル
INCIDENT_STATUS_LABEL = {
    "Active": "🔴 発生中",
    "Degradation": "⚠️ 障害発生",
    "Resolved": "✅ 復旧",
    "Maintenance": "🔵 メンテナンス",
}

# インシデントタイプ → 日本語ラベル
INCIDENT_TYPE_LABEL = {
    "Degradation": "障害",
    "Maintenance": "メンテナンス",
    "Informational": "情報",
}

# 影響の種類（IncidentImpacts[].type）→ 日本語ラベル
IMPACT_TYPE_LABEL = {
    "performanceDegradation": "性能低下（遅延・処理の滞り）",
    "featureServiceDisruption": "機能・サービスの停止",
    "serviceDisruption": "サービス停止",
    "availability": "利用不可",
}

# 影響の重大度（IncidentImpacts[].severity）→ 日本語ラベル
SEVERITY_LABEL = {
    "minor": "軽微",
    "major": "重大",
    "critical": "致命的",
}

LATEST_UPDATE_MAX_CHARS = 280  # 最新の経過として載せる原文の最大文字数


def to_jst_text(iso: str | None) -> str:
    """ISO 8601（UTC）を「12/17 18:10（JST）」形式に変換する。変換できなければ空文字。"""
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(JST)
    except ValueError:
        return ""
    return dt.strftime("%m/%d %H:%M") + "（JST）"


def trim_text(text: str, limit: int = LATEST_UPDATE_MAX_CHARS) -> str:
    """改行を詰めて、長すぎる原文を切り詰める。"""
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def fetch_instance_status(instance_key: str) -> dict:
    url = f"https://api.status.salesforce.com/v1/instances/{instance_key}/status"
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    return resp.json()


def summarize_incident(inc: dict) -> dict:
    """インシデント 1 件から、通知に使う情報を取り出す（保存される状態にも使う）。"""
    impacts = inc.get("IncidentImpacts") or []
    events = sorted(inc.get("IncidentEvents") or [], key=lambda e: e.get("createdAt") or "")
    latest = events[-1] if events else {}
    return {
        "status": inc.get("status", ""),
        "type": inc.get("type", ""),
        "service_keys": inc.get("serviceKeys", []),
        "is_core": inc.get("isCore", False),
        "started_at": (impacts[0].get("startTime") if impacts else None) or inc.get("createdAt"),
        "impact_types": sorted({i.get("type", "") for i in impacts if i.get("type")}),
        "severities": sorted({i.get("severity", "") for i in impacts if i.get("severity")}),
        "latest_update": latest.get("message", "") or "",
        "latest_update_at": latest.get("createdAt"),
    }


def extract_active_incidents(data: dict) -> dict[int, dict]:
    """アクティブ（未解決）なインシデントを id をキーとして返す。"""
    return {
        inc["id"]: summarize_incident(inc)
        for inc in data.get("Incidents", [])
        if inc.get("status") != "Resolved"
    }


def extract_resolved_incidents(data: dict) -> dict[int, dict]:
    """解決済みインシデントを id をキーとして返す（復旧通知で最終の経過を載せるため）。"""
    return {
        inc["id"]: summarize_incident(inc)
        for inc in data.get("Incidents", [])
        if inc.get("status") == "Resolved"
    }


def extract_active_general_messages(data: dict) -> dict[int, dict]:
    """アクティブな GeneralMessages を id をキーとして返す。"""
    result = {}
    for msg in data.get("GeneralMessages", []):
        if msg.get("status") != "Resolved" and msg.get("isVisible", True):
            updates = sorted(
                msg.get("InformationalMessageUpdates") or [],
                key=lambda u: u.get("createdAt") or "",
            )
            result[msg["id"]] = {
                "subject": msg.get("subject", ""),
                "status": msg.get("status", ""),
                "body": msg.get("body", "") or "",
                "started_at": msg.get("startDate") or msg.get("createdAt"),
                "latest_update": (updates[-1].get("message", "") if updates else "") or "",
            }
    return result


def load_previous_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def save_current_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def build_changes(prev_state: dict, curr_state: dict, resolved: dict | None = None) -> list[dict]:
    """
    curr_state / prev_state の構造:
      {
        "JPN156": { incident_id(int): {...}, ... },
        "JPN6S": {...},
        "general_messages": { msg_id(int): {...}, ... }
      }
    resolved: {instance_key: {incident_id(int): {...}}}  復旧通知に最終の経過を載せるための情報。
    各 change は、状態の項目（info）をそのまま "info" として持つ。
    旧形式の状態（started_at などが無いもの）でも動くよう、整形側で欠けた項目を許容する。
    """
    resolved = resolved or {}
    changes = []

    # インシデント差分
    for instance_key, env_label in TARGET_INSTANCES.items():
        prev_incidents = {int(k): v for k, v in prev_state.get(instance_key, {}).items()}
        curr_incidents = curr_state.get(instance_key, {})

        for inc_id, inc_info in curr_incidents.items():
            if inc_id not in prev_incidents:
                changes.append({
                    "change_type": "new",
                    "kind": "incident",
                    "instance_key": instance_key,
                    "env_label": env_label,
                    "info": inc_info,
                })

        for inc_id, inc_info in prev_incidents.items():
            if inc_id not in curr_incidents:
                # 復旧時は、解決済みの最新情報（最終の経過）があればそれを使う
                final_info = resolved.get(instance_key, {}).get(inc_id, inc_info)
                changes.append({
                    "change_type": "resolved",
                    "kind": "incident",
                    "instance_key": instance_key,
                    "env_label": env_label,
                    "info": final_info,
                })

    # GeneralMessages 差分
    prev_gm = {int(k): v for k, v in prev_state.get("general_messages", {}).items()}
    curr_gm = curr_state.get("general_messages", {})

    for msg_id, msg_info in curr_gm.items():
        if msg_id not in prev_gm:
            changes.append({
                "change_type": "new",
                "kind": "general_message",
                "msg_id": msg_id,
                "info": msg_info,
            })

    for msg_id, msg_info in prev_gm.items():
        if msg_id not in curr_gm:
            changes.append({
                "change_type": "resolved",
                "kind": "general_message",
                "msg_id": msg_id,
                "info": msg_info,
            })

    return changes


def format_service_names(service_keys: list[str]) -> str:
    labels = [SERVICE_LABEL.get(k, k) for k in service_keys]
    return "、".join(labels) if labels else "不明"


def format_incident(ch: dict) -> str:
    info = ch["info"]
    is_new = ch["change_type"] == "new"
    inc_type = INCIDENT_TYPE_LABEL.get(info.get("type", ""), info.get("type", "") or "障害")
    core_mark = "（コア機能）" if info.get("is_core") else ""
    url = f"https://status.salesforce.com/instances/{ch['instance_key']}"

    title = (
        f"🔴 【{ch['env_label']}】{inc_type}が発生しました"
        if is_new
        else f"✅ 【{ch['env_label']}】{inc_type}が復旧しました"
    )
    lines = [title + core_mark]
    lines.append(f"　対象: {format_service_names(info.get('service_keys', []))}")

    impacts = [IMPACT_TYPE_LABEL.get(t, t) for t in info.get("impact_types", [])]
    severities = [SEVERITY_LABEL.get(s, s) for s in info.get("severities", [])]
    if impacts or severities:
        parts = [p for p in ("、".join(impacts), f"重大度: {'、'.join(severities)}" if severities else "") if p]
        lines.append(f"　影響: {' / '.join(parts)}")

    started = to_jst_text(info.get("started_at"))
    if started:
        lines.append(f"　発生: {started}")
    if not is_new:
        ended = to_jst_text(info.get("latest_update_at"))
        if ended:
            lines.append(f"　最終更新: {ended}")

    latest = trim_text(info.get("latest_update", ""))
    if latest:
        label = "最新の経過（原文）" if is_new else "最終の経過（原文）"
        lines.append(f"　{label}: {latest}")

    lines.append(f"　詳細: {url}")
    return "\n".join(lines)


def format_general_message(ch: dict) -> str:
    info = ch["info"]
    is_new = ch["change_type"] == "new"
    subject = info.get("subject", "")
    url = f"https://status.salesforce.com/generalmessages/{ch['msg_id']}"

    is_security = subject.lower().startswith("security advisory")
    if is_new:
        title = "🔒 【セキュリティ通知】" if is_security else "ℹ️ 【お知らせ】"
        title += "新しい通知が公開されました"
    else:
        title = "✅ 【セキュリティ通知】" if is_security else "✅ 【お知らせ】"
        title += "通知がクローズされました"

    lines = [title, f"　件名: {subject}"]
    started = to_jst_text(info.get("started_at"))
    if started:
        lines.append(f"　公開: {started}")
    if is_new:
        body = trim_text(info.get("body", ""))
        if body:
            lines.append(f"　内容（原文）: {body}")
    latest = trim_text(info.get("latest_update", ""))
    if latest and not is_new:
        lines.append(f"　最終の経過（原文）: {latest}")
    lines.append(f"　詳細: {url}")
    return "\n".join(lines)


def format_message(changes: list[dict]) -> str:
    """Slack ワークフローは太字記法（*…*）を解釈しないため、記号による装飾は使わない。"""
    n_new = sum(1 for c in changes if c["change_type"] == "new")
    n_resolved = len(changes) - n_new
    counts = "、".join(
        p for p in (f"発生・新規 {n_new} 件" if n_new else "", f"復旧・クローズ {n_resolved} 件" if n_resolved else "") if p
    )
    blocks = [f"【Salesforce ステータス変化】{counts}"]
    for ch in changes:
        blocks.append(format_incident(ch) if ch["kind"] == "incident" else format_general_message(ch))
    return "\n\n".join(blocks)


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


def main() -> None:
    print("Salesforce インスタンスステータスを取得中…")

    curr_state = {}
    resolved = {}
    first_data = None
    for instance_key, env_label in TARGET_INSTANCES.items():
        data = fetch_instance_status(instance_key)
        active = extract_active_incidents(data)
        curr_state[instance_key] = active
        resolved[instance_key] = extract_resolved_incidents(data)
        print(f"  {instance_key} ({env_label}): アクティブインシデント {len(active)} 件")
        if first_data is None:
            first_data = data

    # GeneralMessages は JPN156 から1回だけ取得（全インスタンス共通）
    active_gm = extract_active_general_messages(first_data)
    curr_state["general_messages"] = active_gm
    print(f"  一般通知（GeneralMessages）: アクティブ {len(active_gm)} 件")

    prev_state = load_previous_state()
    changes = build_changes(prev_state, curr_state, resolved)

    save_current_state(curr_state)

    if not changes:
        print("変化なし。Slack への通知はスキップします。")
        return

    print(f"{len(changes)} 件の変化を検知しました。Slack に通知します。")
    message = format_message(changes)
    post_to_slack(message)
    print("Slack への投稿が完了しました。")


if __name__ == "__main__":
    main()
