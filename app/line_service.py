import logging
from typing import Any, Dict, List
import requests

from app.config import settings

logger = logging.getLogger(__name__)

LINE_PUSH_API_URL = "https://api.line.me/v2/bot/message/push"


def build_schedule_flex_message(order: Dict[str, Any], assignment: Dict[str, Any]) -> Dict[str, Any]:
    """
    組裝個人化極簡 LINE Flex Message 班表卡片：
    - 清楚標示該員工專屬集合方式（工作室整裝開車 vs 直達現場）與個人集合時間
    - 顯示該員工本場指派職務（支援兼任）
    - 若為特殊場次 (is_special_event=1)，底部自動加入「確認可出班／無法配合」二階段確認 Postback 按鈕
    """
    roles: List[str] = []
    if assignment.get("role_grill"):
        roles.append("🔥 主烤手")
    if assignment.get("role_plate"):
        roles.append("🍽️ 擺盤手")
    if assignment.get("role_drive"):
        roles.append("🚐 負責開車")
    roles_text = " ＋ ".join(roles) if roles else "支援人員"

    is_studio = assignment.get("gather_mode") == "studio"
    gather_badge_text = "🏢 工作室整裝出發" if is_studio else "📍 直達外燴現場"
    gather_badge_color = "#1D4ED8" if is_studio else "#047857"
    gather_time_str = assignment.get("gather_time") or (
        order.get("studio_gather_time") if is_studio else order.get("onsite_gather_time")
    )

    is_special = bool(order.get("is_special_event"))
    header_bg = "#9A3412" if is_special else "#1E293B"
    header_title = "⚠️ 特殊場次出班確認單" if is_special else "🍖 外燴排班出勤通知"

    bubble: Dict[str, Any] = {
        "type": "bubble",
        "size": "mega",
        "header": {
            "type": "box",
            "layout": "vertical",
            "backgroundColor": header_bg,
            "paddingAll": "16px",
            "contents": [
                {
                    "type": "text",
                    "text": header_title,
                    "color": "#FFFFFF",
                    "weight": "bold",
                    "size": "md",
                },
                {
                    "type": "text",
                    "text": f"單號：{order['order_code']}｜{order['event_date']}",
                    "color": "#E2E8F0",
                    "size": "xs",
                    "margin": "xs",
                },
            ],
        },
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "md",
            "paddingAll": "16px",
            "contents": [
                {
                    "type": "text",
                    "text": f"Hi {assignment['employee_name']}，以下為您的專屬班表：",
                    "size": "sm",
                    "color": "#334155",
                    "weight": "bold",
                },
                {
                    "type": "box",
                    "layout": "vertical",
                    "backgroundColor": "#F8FAFC",
                    "cornerRadius": "8px",
                    "paddingAll": "12px",
                    "spacing": "sm",
                    "contents": [
                        {
                            "type": "text",
                            "text": gather_badge_text,
                            "color": gather_badge_color,
                            "weight": "bold",
                            "size": "md",
                        },
                        {
                            "type": "text",
                            "text": f"⏰ 個人集合時間：{gather_time_str}",
                            "color": "#DC2626",
                            "weight": "bold",
                            "size": "md",
                        },
                        {
                            "type": "text",
                            "text": f"🧑‍🍳 擔任職務：{roles_text}",
                            "color": "#0F172A",
                            "size": "sm",
                            "weight": "bold",
                        },
                    ],
                },
                {"type": "separator"},
                {
                    "type": "box",
                    "layout": "vertical",
                    "spacing": "xs",
                    "contents": [
                        {
                            "type": "text",
                            "text": f"📅 活動日期：{order['event_date']} ({order['event_time']})",
                            "size": "xs",
                            "color": "#475569",
                            "wrap": True,
                        },
                        {
                            "type": "text",
                            "text": f"📍 活動地點：{order['location']}",
                            "size": "xs",
                            "color": "#475569",
                            "wrap": True,
                        },
                        {
                            "type": "text",
                            "text": f"👥 客戶／人數：{order['client_name']}（{order['guest_count']} 人）",
                            "size": "xs",
                            "color": "#475569",
                            "wrap": True,
                        },
                    ],
                },
            ],
        },
    }

    if is_special:
        assignment_id = assignment["id"]
        order_id = order["id"]
        bubble["footer"] = {
            "type": "box",
            "layout": "horizontal",
            "spacing": "sm",
            "paddingAll": "12px",
            "contents": [
                {
                    "type": "button",
                    "style": "primary",
                    "color": "#16A34A",
                    "height": "sm",
                    "action": {
                        "type": "postback",
                        "label": "確認可出班",
                        "data": f"action=confirm_assignment&assignment_id={assignment_id}&order_id={order_id}&status=confirmed",
                        "displayText": f"我確認可配合出班（{order['order_code']}）",
                    },
                },
                {
                    "type": "button",
                    "style": "secondary",
                    "height": "sm",
                    "action": {
                        "type": "postback",
                        "label": "無法配合",
                        "data": f"action=confirm_assignment&assignment_id={assignment_id}&order_id={order_id}&status=declined",
                        "displayText": f"抱歉，此特殊場次我無法配合（{order['order_code']}）",
                    },
                },
            ],
        }

    alt_text = (
        f"【外燴班表通知】{order['event_date']} {order['location']}｜"
        f"集合：{gather_badge_text} {gather_time_str}｜職務：{roles_text}"
    )
    return {
        "type": "flex",
        "altText": alt_text,
        "contents": bubble,
    }


def push_schedule_notifications(
    order: Dict[str, Any],
    assignments: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    透過真實 LINE Messaging API (POST /v2/bot/message/push) 將個人化 Flex Message 班表卡片推播至員工 LINE。
    """
    token = settings.LINE_CHANNEL_ACCESS_TOKEN
    if not token:
        raise RuntimeError("尚未設定 LINE_CHANNEL_ACCESS_TOKEN 環境變數或 SSM 參數，無法呼叫 LINE Messaging API。")

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }

    sent_employee_ids: List[int] = []
    skipped_employees: List[str] = []
    errors: List[str] = []

    for assignment in assignments:
        emp_name = assignment.get("employee_name") or f"員工#{assignment.get('employee_id')}"
        line_uid = (assignment.get("line_user_id") or "").strip()
        if not line_uid:
            skipped_employees.append(f"{emp_name}（未填寫 LINE User ID）")
            continue

        flex_message = build_schedule_flex_message(order, assignment)
        payload = {
            "to": line_uid,
            "messages": [flex_message],
        }

        try:
            resp = requests.post(LINE_PUSH_API_URL, headers=headers, json=payload, timeout=10)
            if resp.status_code == 200:
                sent_employee_ids.append(int(assignment["employee_id"]))
            else:
                err_detail = f"{emp_name} ({resp.status_code}): {resp.text}"
                logger.error("LINE Push API 失敗: %s", err_detail)
                errors.append(err_detail)
        except requests.RequestException as exc:
            err_detail = f"{emp_name}: 網路請求失敗 ({exc})"
            logger.error("LINE Push API 例外: %s", err_detail)
            errors.append(err_detail)

    return {
        "sent_employee_ids": sent_employee_ids,
        "skipped_employees": skipped_employees,
        "errors": errors,
    }
