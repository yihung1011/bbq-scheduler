"""
【挑戰項 Serverless 解耦架構】LINE Bot on AWS Lambda (部署於 VPC 外部)
架構說明：
- Lambda 部署於 VPC 外部，無須 NAT Gateway 即可直連公網 (LINE Reply API) 與 AWS 服務 (Bedrock / DynamoDB)。
- 取消直連 Private Subnet MySQL，改透過 HTTPS + X-Internal-Api-Key 呼叫 EC2 (Caddy -> Flask) 的內部 API 讀寫 RDS。

功能：
1. 驗證 LINE Webhook HMAC-SHA256 簽章 (X-Line-Signature)
2. 處理特殊場次 Flex Message 二階段出班意願確認 (Postback: confirmed / declined) -> 呼叫 POST /api/internal/assignments/confirm
3. 處理員工以自然語言詢問個人班表 -> 呼叫 GET /api/internal/line-schedules 取得班表，再由 Bedrock 回答並透過 POST /api/internal/ai-usage-logs 紀錄 Token
4. 串接 Amazon DynamoDB 記錄雙向對話上下文與互動紀錄
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
import boto3

logger = logging.getLogger()
logger.setLevel(logging.INFO)

AWS_REGION = os.getenv("AWS_REGION", "us-east-1")
BEDROCK_MODEL_ID = os.getenv("BEDROCK_MODEL_ID", "amazon.nova-micro-v1:0")
DYNAMODB_CHAT_TABLE = os.getenv("DYNAMODB_CHAT_TABLE", "bbq_line_chat_sessions")

# EC2 公網 HTTPS 端點與內部 API 金鑰 (支援由 SSM Parameter Store 或 Lambda 環境變數注入)
FLASK_API_BASE_URL = os.getenv("FLASK_API_BASE_URL", "").rstrip("/")
INTERNAL_API_KEY = os.getenv("INTERNAL_API_KEY", "")

LINE_REPLY_API_URL = "https://api.line.me/v2/bot/message/reply"


def _call_flask_internal_api(
    method: str,
    path: str,
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """透過 HTTPS + X-Internal-Api-Key 呼叫 Flask 內部 API 端點存取 RDS"""
    if not FLASK_API_BASE_URL or not INTERNAL_API_KEY:
        raise RuntimeError("尚未設定 FLASK_API_BASE_URL 或 INTERNAL_API_KEY")

    url = f"{FLASK_API_BASE_URL}{path}"
    data_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data_bytes,
        headers={
            "Content-Type": "application/json",
            "X-Internal-Api-Key": INTERNAL_API_KEY,
        },
        method=method.upper(),
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="ignore")
        logger.error("內部 API 呼叫失敗 (%s %s -> %s): %s", method, path, exc.code, err_body)
        return {"ok": False, "status_code": exc.code, "error": err_body}


def _verify_line_signature(body_text: str, signature: str, channel_secret: str) -> bool:
    if not signature or not channel_secret:
        return False
    hash_bytes = hmac.new(
        channel_secret.encode("utf-8"),
        body_text.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    expected_sig = base64.b64encode(hash_bytes).decode("utf-8")
    return hmac.compare_digest(expected_sig, signature)


def _reply_line_text(reply_token: str, text: str) -> None:
    access_token = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
    payload = json.dumps(
        {
            "replyToken": reply_token,
            "messages": [{"type": "text", "text": text}],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        LINE_REPLY_API_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {access_token}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        logger.info("LINE Reply status: %s", resp.status)


def _log_chat_to_dynamodb(line_user_id: str, event_type: str, user_input: str, bot_reply: str) -> None:
    """將雙向互動記錄寫入 Amazon DynamoDB"""
    try:
        dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
        table = dynamodb.Table(DYNAMODB_CHAT_TABLE)
        now_iso = datetime.now(timezone.utc).isoformat()
        table.put_item(
            Item={
                "line_user_id": line_user_id,
                "created_at": now_iso,
                "event_type": event_type,
                "user_input": user_input,
                "bot_reply": bot_reply,
            }
        )
    except Exception as exc:
        logger.warning("寫入 DynamoDB (%s) 失敗: %s", DYNAMODB_CHAT_TABLE, exc)


def _handle_postback_confirmation(line_user_id: str, data_str: str) -> str:
    """處理特殊場次『確認可出班／無法配合』二階段確認 Postback"""
    params = dict(urllib.parse.parse_qsl(data_str))
    assignment_id = int(params.get("assignment_id", "0"))
    new_status = params.get("status", "confirmed")
    if not assignment_id or new_status not in ("confirmed", "declined"):
        return "無效的確認狀態參數。"

    res = _call_flask_internal_api(
        "POST",
        "/api/internal/assignments/confirm",
        {
            "assignment_id": assignment_id,
            "status": new_status,
            "line_user_id": line_user_id,
        },
    )
    if not res.get("ok"):
        return "找不到對應的排班指派紀錄或無權限更新，請洽排班人員確認。"

    row = res["assignment"]
    status_label = "✅ 已確認可出班" if new_status == "confirmed" else "❌ 無法配合出班"
    return (
        f"收到！已為您更新特殊場次出班狀態：\n"
        f"・人員：{row['employee_name']}\n"
        f"・單號：{row['order_code']}\n"
        f"・日期：{row['event_date']} ({row['location']})\n"
        f"・目前狀態：{status_label}"
    )


def _handle_natural_language_schedule_query(line_user_id: str, user_message: str) -> str:
    """
    處理員工於 LINE 聊天室直接以自然語言詢問個人班表：
    1. 透過 HTTPS 內部 API 查詢該 line_user_id 對應員工未來已指派的所有外燴場次
    2. 再由 Amazon Bedrock Converse API 生成親切回覆，並將 Token 用量回傳 Flask 寫入 ai_usage_logs
    """
    encoded_uid = urllib.parse.quote(line_user_id, safe="")
    res = _call_flask_internal_api("GET", f"/api/internal/line-schedules?line_user_id={encoded_uid}")
    if not res.get("ok"):
        return "目前查詢班表服務暫時忙碌中，請稍後再試。"

    if not res.get("bound"):
        return (
            f"您好！系統尚未綁定您的 LINE User ID ({line_user_id})。\n"
            f"請將此 ID 提供給排班人員填入後台員工資料表即可查詢個人班表。"
        )

    emp = res["employee"]
    schedules: List[Dict[str, Any]] = res.get("schedules") or []

    bedrock = boto3.client("bedrock-runtime", region_name=AWS_REGION)
    system_prompt = (
        "你是外燴團隊的 LINE 班表小幫手。請根據系統查詢出的該員工個人班表 JSON，"
        "用親切、條列清楚的繁體中文回答員工的問題（務必清楚提醒他是『工作室整裝開車』還是『直達現場』，以及他的個人集合時間與擔任職務）。"
    )
    user_prompt = (
        f"員工姓名：{emp['name']}\n"
        f"員工目前在資料庫中的未來班表：{json.dumps(schedules, ensure_ascii=False)}\n"
        f"員工在 LINE 的提問：{user_message}"
    )

    start_ts = time.perf_counter()
    response = bedrock.converse(
        modelId=BEDROCK_MODEL_ID,
        system=[{"text": system_prompt}],
        messages=[{"role": "user", "content": [{"text": user_prompt}]}],
        inferenceConfig={"maxTokens": 500, "temperature": 0.2},
    )
    latency_ms = int((time.perf_counter() - start_ts) * 1000)

    usage = response.get("usage", {})
    in_tok = int(usage.get("inputTokens", 0))
    out_tok = int(usage.get("outputTokens", 0))
    tot_tok = int(usage.get("totalTokens", in_tok + out_tok))

    try:
        _call_flask_internal_api(
            "POST",
            "/api/internal/ai-usage-logs",
            {
                "feature_type": "line_qa",
                "model_id": BEDROCK_MODEL_ID,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "total_tokens": tot_tok,
                "latency_ms": latency_ms,
            },
        )
    except Exception as exc:
        logger.warning("紀錄 line_qa Token 用量失敗: %s", exc)

    blocks = response.get("output", {}).get("message", {}).get("content", [])
    return "".join(b.get("text", "") for b in blocks if "text" in b).strip()


def lambda_handler(event: Dict[str, Any], context: Any) -> Dict[str, Any]:
    """AWS Lambda 入口函數 (接收 API Gateway HTTP API Proxy 事件)"""
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    signature = headers.get("x-line-signature", "")
    body_text = event.get("body") or ""
    if event.get("isBase64Encoded"):
        body_text = base64.b64decode(body_text).decode("utf-8")

    channel_secret = os.environ.get("LINE_CHANNEL_SECRET", "")
    if not _verify_line_signature(body_text, signature, channel_secret):
        logger.warning("LINE 簽章驗證失敗")
        return {"statusCode": 401, "body": json.dumps({"error": "Invalid X-Line-Signature"})}

    payload = json.loads(body_text)
    for line_event in payload.get("events", []):
        event_type = line_event.get("type")
        reply_token = line_event.get("replyToken")
        user_id = line_event.get("source", {}).get("userId", "unknown")

        if event_type == "postback" and reply_token:
            data_str = line_event.get("postback", {}).get("data", "")
            if "action=confirm_assignment" in data_str:
                reply_text = _handle_postback_confirmation(user_id, data_str)
                _reply_line_text(reply_token, reply_text)
                _log_chat_to_dynamodb(user_id, "postback_confirm", data_str, reply_text)

        elif event_type == "message" and reply_token:
            msg_obj = line_event.get("message", {})
            if msg_obj.get("type") == "text":
                user_text = msg_obj.get("text", "").strip()
                reply_text = _handle_natural_language_schedule_query(user_id, user_text)
                _reply_line_text(reply_token, reply_text)
                _log_chat_to_dynamodb(user_id, "schedule_qa", user_text, reply_text)

    return {"statusCode": 200, "body": json.dumps({"ok": True})}
