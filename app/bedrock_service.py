import json
import logging
import re
import time
from datetime import date
from typing import Any, Dict, List, Optional
import boto3
from botocore.exceptions import BotoCoreError, ClientError

from app import db
from app.config import settings

logger = logging.getLogger(__name__)


def _get_bedrock_runtime_client():
    """建立真實 Amazon Bedrock Runtime Client (支援 EC2 IAM Role 或環境變數憑證)"""
    return boto3.client("bedrock-runtime", region_name=settings.AWS_REGION)


def _extract_json_object(text: str) -> Dict[str, Any]:
    """備援解析：若模型未回傳 toolUse block 時，從純文字中安全解析 JSON"""
    cleaned = text.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1)
    else:
        brace_match = re.search(r"(\{.*\})", cleaned, flags=re.DOTALL)
        if brace_match:
            cleaned = brace_match.group(1)
    return json.loads(cleaned)


def call_bedrock_converse(
    feature_type: str,
    system_prompt: str,
    user_prompt: str,
    order_id: Optional[int] = None,
    max_tokens: int = 1024,
    temperature: float = 0.1,
    tool_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    透過 boto3 bedrock-runtime Converse API 呼叫模型 (如 amazon.nova-micro-v1:0)。
    支援傳入 toolConfig (Tool Use) 強制輸出嚴格符合 JSON Schema 的結構化資料，
    並自動將 inputTokens / outputTokens / totalTokens 寫入 MySQL ai_usage_logs 表。
    """
    client = _get_bedrock_runtime_client()
    model_id = settings.BEDROCK_MODEL_ID
    start_ts = time.perf_counter()

    converse_kwargs: Dict[str, Any] = {
        "modelId": model_id,
        "system": [{"text": system_prompt}],
        "messages": [
            {
                "role": "user",
                "content": [{"text": user_prompt}],
            }
        ],
        "inferenceConfig": {
            "maxTokens": max_tokens,
            "temperature": temperature,
        },
    }
    if tool_config is not None:
        converse_kwargs["toolConfig"] = tool_config

    try:
        response = client.converse(**converse_kwargs)
    except (BotoCoreError, ClientError) as exc:
        logger.error("呼叫 Amazon Bedrock Converse API 失敗 (model=%s): %s", model_id, exc)
        raise RuntimeError(f"Amazon Bedrock API 呼叫失敗 ({model_id}): {exc}") from exc

    latency_ms = int((time.perf_counter() - start_ts) * 1000)
    usage = response.get("usage", {})
    input_tokens = int(usage.get("inputTokens", 0))
    output_tokens = int(usage.get("outputTokens", 0))
    total_tokens = int(usage.get("totalTokens", input_tokens + output_tokens))

    output_message = response.get("output", {}).get("message", {})
    content_blocks = output_message.get("content", [])

    tool_input: Optional[Dict[str, Any]] = None
    text_parts: List[str] = []
    for block in content_blocks:
        if "toolUse" in block:
            tool_use = block["toolUse"]
            if isinstance(tool_use.get("input"), dict):
                tool_input = tool_use["input"]
        elif "text" in block:
            text_parts.append(block["text"])

    reply_text = "".join(text_parts)

    db.log_ai_usage(
        feature_type=feature_type,
        model_id=model_id,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        latency_ms=latency_ms,
        order_id=order_id,
    )

    return {
        "tool_input": tool_input,
        "text": reply_text,
        "model_id": model_id,
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "latency_ms": latency_ms,
        },
    }


def parse_inquiry_to_order(raw_inquiry_text: str) -> Dict[str, Any]:
    """
    【AI 整合 1：Bedrock 智慧建單 (Converse API Tool Use)】
    將客人透過 LINE/文字傳來的零散詢價資訊，透過 toolConfig 強制抽取為嚴格結構化訂單欄位。
    """
    today_str = date.today().strftime("%Y-%m-%d")
    system_prompt = (
        "你是一位專業的外燴烤肉排班助理。請從客人提供的詢價文字中抽取結構化訂單資訊，"
        "並務必呼叫 extract_order_fields 工具回傳結果。"
    )
    user_prompt = (
        f"今天日期為 {today_str}。若客人提及相對日期（如這週六、下週五、3天後），請以今天 {today_str} 推算為 YYYY-MM-DD。\n"
        f"若為外縣市（如宜蘭/桃園/新竹/苗栗以南）或早場/午場需早上提早集合，請將 is_special_event 設為 true。\n"
        f"工作室整裝時間一般為開烤前 3 小時（外縣市 4 小時）；直達現場時間一般為開烤前 1.5~2 小時。\n\n"
        f"【客人原始詢價訊息】：\n{raw_inquiry_text}"
    )

    tool_config = {
        "tools": [
            {
                "toolSpec": {
                    "name": "extract_order_fields",
                    "description": "將客人外燴詢價文字抽取為結構化訂單欄位",
                    "inputSchema": {
                        "json": {
                            "type": "object",
                            "properties": {
                                "client_name": {"type": "string", "description": "客戶稱呼（若未提及請填 '外燴詢問客戶'）"},
                                "client_phone": {"type": "string", "description": "客戶聯絡電話（若未提及請填 ''）"},
                                "event_date": {"type": "string", "description": "活動日期，格式 YYYY-MM-DD"},
                                "event_time": {"type": "string", "description": "活動餐期時段，格式 HH:MM-HH:MM，預設 '18:00-21:00'"},
                                "location": {"type": "string", "description": "活動完整地點"},
                                "guest_count": {"type": "integer", "description": "預計人數整數，預設 20"},
                                "total_budget": {"type": "integer", "description": "預算或總金額整數（若給每人單價請乘上人數；未提及填 0）"},
                                "is_special_event": {"type": "boolean", "description": "是否為外縣市或需提早集合之特殊場次"},
                                "studio_gather_time": {"type": "string", "description": "工作室整裝集合時間，格式 HH:MM"},
                                "onsite_gather_time": {"type": "string", "description": "直達現場集合時間，格式 HH:MM"},
                                "note": {"type": "string", "description": "特殊需求摘要（食材偏好、需要擺盤、雨備、場地限制等）"},
                            },
                            "required": [
                                "client_name",
                                "client_phone",
                                "event_date",
                                "event_time",
                                "location",
                                "guest_count",
                                "total_budget",
                                "is_special_event",
                                "studio_gather_time",
                                "onsite_gather_time",
                                "note",
                            ],
                        }
                    },
                }
            }
        ],
        "toolChoice": {"tool": {"name": "extract_order_fields"}},
    }

    res = call_bedrock_converse(
        feature_type="parse_order",
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        order_id=None,
        max_tokens=700,
        temperature=0.1,
        tool_config=tool_config,
    )
    parsed_fields = res["tool_input"] if res["tool_input"] is not None else _extract_json_object(res["text"])
    return {
        "fields": parsed_fields,
        "usage": res["usage"],
        "model_id": res["model_id"],
    }


def recommend_order_schedule(order: Dict[str, Any], candidates: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    【AI 整合 2：SQL 先過濾 + Bedrock Converse Tool Use 排班組合推薦】
    僅傳入已由 SQL 篩選出的當日可出班員工名單（含技能與同日撞期場次），
    並透過 toolConfig 強制輸出嚴格 JSON Schema。
    """
    compact_candidates = [
        {
            "employee_id": c["employee_id"],
            "name": c["name"],
            "skills": {
                "can_grill": bool(c["can_grill"]),
                "can_plate": bool(c["can_plate"]),
                "can_drive": bool(c["can_drive"]),
            },
            "availability_note": c.get("availability_note") or "",
            "same_day_conflicts": c.get("conflicting_orders") or None,
        }
        for c in candidates
    ]

    compact_order = {
        "order_code": order["order_code"],
        "event_date": order["event_date"],
        "event_time": order["event_time"],
        "location": order["location"],
        "guest_count": order["guest_count"],
        "is_special_event": bool(order["is_special_event"]),
        "studio_gather_time": order["studio_gather_time"],
        "onsite_gather_time": order["onsite_gather_time"],
        "note": order.get("note") or "",
    }

    system_prompt = (
        "你是一位專業的外燴排班調度 AI。請根據訂單人數、技能需求（每場至少需有主烤手、擺盤手、會開車人員，"
        "且支援 1 人兼任多職）與 SQL 過濾出的當日可出班員工清單，呼叫 recommend_schedule_plan 工具推薦最佳排班組合。"
        "規則：負責開車的人員（role_drive=true）集合方式必須設為 'studio'（工作室整裝開車），並使用 studio_gather_time；"
        "若員工備註僅能直達現場或較晚到，可設為 'onsite' 並使用 onsite_gather_time。"
        "若候選人有 same_day_conflicts（同日已排其他場次），請優先避開或在 conflict_warnings 中明確提醒。"
    )

    user_prompt = (
        f"【外燴訂單需求】：\n{json.dumps(compact_order, ensure_ascii=False)}\n\n"
        f"【SQL 已過濾之當日可出班員工名單】：\n{json.dumps(compact_candidates, ensure_ascii=False)}"
    )

    tool_config = {
        "tools": [
            {
                "toolSpec": {
                    "name": "recommend_schedule_plan",
                    "description": "輸出外燴訂單的推薦排班人員指派、集合方式與撞期警示",
                    "inputSchema": {
                        "json": {
                            "type": "object",
                            "properties": {
                                "recommended_assignments": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "employee_id": {"type": "integer"},
                                            "employee_name": {"type": "string"},
                                            "role_grill": {"type": "boolean"},
                                            "role_plate": {"type": "boolean"},
                                            "role_drive": {"type": "boolean"},
                                            "gather_mode": {"type": "string", "enum": ["studio", "onsite"]},
                                            "gather_time": {"type": "string", "description": "HH:MM 格式"},
                                            "reason": {"type": "string", "description": "推薦該員工與職務/集合方式的簡短原因"},
                                        },
                                        "required": [
                                            "employee_id",
                                            "employee_name",
                                            "role_grill",
                                            "role_plate",
                                            "role_drive",
                                            "gather_mode",
                                            "gather_time",
                                            "reason",
                                        ],
                                    },
                                },
                                "summary": {"type": "string", "description": "整體配班策略說明"},
                                "conflict_warnings": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "同日撞期風險或技能缺漏提醒，無則回傳空陣列",
                                },
                            },
                            "required": ["recommended_assignments", "summary", "conflict_warnings"],
                        }
                    },
                }
            }
        ],
        "toolChoice": {"tool": {"name": "recommend_schedule_plan"}},
    }

    res = call_bedrock_converse(
        feature_type="recommend_schedule",
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        order_id=int(order["id"]),
        max_tokens=900,
        temperature=0.1,
        tool_config=tool_config,
    )
    recommendation = res["tool_input"] if res["tool_input"] is not None else _extract_json_object(res["text"])
    return {
        "recommendation": recommendation,
        "usage": res["usage"],
        "model_id": res["model_id"],
    }
