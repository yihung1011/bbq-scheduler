from collections import deque
from datetime import date, timedelta
from functools import wraps
import hmac
import logging
import threading
import time
from flask import Flask, jsonify, redirect, render_template, request, session, url_for
import pymysql
from werkzeug.middleware.proxy_fix import ProxyFix

from app import bedrock_service, db, line_service
from app.config import settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

app = Flask(__name__)
app.secret_key = settings.FLASK_SECRET_KEY
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
if settings.FLASK_ENV == "production":
    app.config["SESSION_COOKIE_SECURE"] = True

# ==========================================================
# 安全裝飾器：管理員 Session 驗證、Bedrock 頻率限制、內部 API Key 驗證
# ==========================================================

_rate_limit_lock = threading.Lock()
_bedrock_call_buckets = {}


def admin_required(is_api: bool = False):
    """保護管理後台頁面與 API，未登入導向 /login 或回傳 401 JSON"""
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not session.get("admin_logged_in"):
                if is_api:
                    return jsonify({"ok": False, "error": "未授權：請先登入管理後台"}), 401
                return redirect(url_for("login_page", next=request.path))
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def bedrock_rate_limit(fn):
    """滑動視窗速率限制，防止公網/後台濫刷 Amazon Bedrock API 造成額外費用"""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        limit = max(1, settings.BEDROCK_RATE_LIMIT_PER_MIN)
        client_key = f"{session.get('admin_user', 'anon')}:{request.remote_addr or 'local'}"
        now = time.monotonic()
        window_start = now - 60.0

        with _rate_limit_lock:
            bucket = _bedrock_call_buckets.setdefault(client_key, deque())
            while bucket and bucket[0] < window_start:
                bucket.popleft()
            if len(bucket) >= limit:
                return jsonify(
                    {
                        "ok": False,
                        "error": f"AI 呼叫頻率過高（每分鐘上限 {limit} 次），請稍候再試。",
                    }
                ), 429
            bucket.append(now)
        return fn(*args, **kwargs)
    return wrapper


def internal_api_required(fn):
    """保護供 VPC 外部 AWS Lambda 呼叫的內部 API 端點，驗證 X-Internal-Api-Key"""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        expected_key = settings.INTERNAL_API_KEY
        provided_key = request.headers.get("X-Internal-Api-Key", "")
        if not expected_key or not provided_key or not hmac.compare_digest(provided_key, expected_key):
            logger.warning("內部 API 驗證失敗 (path=%s, ip=%s)", request.path, request.remote_addr)
            return jsonify({"ok": False, "error": "Forbidden: Invalid X-Internal-Api-Key"}), 403
        return fn(*args, **kwargs)
    return wrapper


def _build_upcoming_days(days_count: int = 21):
    weekday_names = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]
    today = date.today()
    result = []
    for i in range(days_count):
        d = today + timedelta(days=i)
        wd = d.weekday()
        result.append(
            {
                "date": d.strftime("%Y-%m-%d"),
                "display": d.strftime("%m/%d"),
                "weekday": weekday_names[wd],
                "is_weekend": wd in (5, 6),
            }
        )
    return result


# ==========================================================
# 管理員登入 / 登出路由
# ==========================================================

@app.route("/login", methods=["GET", "POST"])
def login_page():
    if session.get("admin_logged_in"):
        return redirect(url_for("dashboard_page"))

    error_msg = None
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""

        if not settings.ADMIN_PASSWORD:
            error_msg = "系統尚未設定 ADMIN_PASSWORD（請於 .env 或 SSM Parameter Store 設定）。"
        elif hmac.compare_digest(username, settings.ADMIN_USERNAME) and hmac.compare_digest(password, settings.ADMIN_PASSWORD):
            session["admin_logged_in"] = True
            session["admin_user"] = username
            next_url = request.args.get("next") or url_for("dashboard_page")
            if not next_url.startswith("/"):
                next_url = url_for("dashboard_page")
            return redirect(next_url)
        else:
            error_msg = "帳號或密碼錯誤，請重新確認。"

    return render_template("login.html", error_msg=error_msg)


@app.route("/logout", methods=["POST", "GET"])
def logout():
    session.clear()
    return redirect(url_for("login_page"))


# ==========================================================
# 頁面路由 (HTML Views)
# ==========================================================

@app.route("/")
@admin_required(is_api=False)
def dashboard_page():
    """排班人員管理後台：訂單總覽、Bedrock 智慧建單、員工技能管理、AI Token 用量統計"""
    orders = db.list_orders()
    employees = db.list_employees(active_only=False)
    availabilities = db.list_upcoming_availabilities(days=30)
    ai_summary = db.get_ai_usage_summary()
    default_date = (date.today() + timedelta(days=3)).strftime("%Y-%m-%d")
    return render_template(
        "dashboard.html",
        orders=orders,
        employees=employees,
        availabilities=availabilities,
        ai_summary=ai_summary,
        bedrock_model_id=settings.BEDROCK_MODEL_ID,
        line_configured=bool(settings.LINE_CHANNEL_ACCESS_TOKEN),
        default_date=default_date,
    )


@app.route("/availability")
def availability_page():
    """【MVP】兼職人員手機端簡約可出班日期勾選頁面 (員工免登入即可填報)"""
    employees = db.list_employees(active_only=True)
    upcoming_days = _build_upcoming_days(21)
    selected_emp_id = request.args.get("employee_id", type=int)
    if not selected_emp_id and employees:
        selected_emp_id = int(employees[0]["id"])

    window_start = upcoming_days[0]["date"]
    window_end = upcoming_days[-1]["date"]
    existing_dates = set()
    existing_note = ""
    if selected_emp_id:
        rows = db.get_employee_availabilities(selected_emp_id, window_start, window_end)
        for r in rows:
            existing_dates.add(r["available_date"])
            if r.get("note") and not existing_note:
                existing_note = r["note"]

    return render_template(
        "availability.html",
        employees=employees,
        selected_emp_id=selected_emp_id,
        upcoming_days=upcoming_days,
        existing_dates=existing_dates,
        existing_note=existing_note,
        window_start=window_start,
        window_end=window_end,
    )


@app.route("/orders/<int:order_id>/schedule")
@admin_required(is_api=False)
def schedule_order_page(order_id: int):
    """【MVP + AI + LINE】單筆外燴訂單排班指派、技能比對、缺項軟性提醒、AI 配班推薦與 LINE 推播頁面"""
    order = db.get_order_by_id(order_id)
    if not order:
        return redirect(url_for("dashboard_page"))

    assignments = db.get_order_assignments(order_id)
    candidates = db.get_available_candidates_for_order(order_id)
    all_employees = db.list_employees(active_only=True)

    assigned_map = {int(a["employee_id"]): a for a in assignments}
    grill_count = sum(1 for a in assignments if a.get("role_grill"))
    plate_count = sum(1 for a in assignments if a.get("role_plate"))
    drive_count = sum(1 for a in assignments if a.get("role_drive"))

    warnings = db.compute_order_warnings(
        assigned_count=len(assignments),
        grill_count=grill_count,
        plate_count=plate_count,
        drive_count=drive_count,
        assignments=assignments,
    )

    return render_template(
        "schedule.html",
        order=order,
        assignments=assignments,
        assigned_map=assigned_map,
        candidates=candidates,
        all_employees=all_employees,
        warnings=warnings,
        grill_count=grill_count,
        plate_count=plate_count,
        drive_count=drive_count,
        bedrock_model_id=settings.BEDROCK_MODEL_ID,
        line_configured=bool(settings.LINE_CHANNEL_ACCESS_TOKEN),
    )


# ==========================================================
# REST API 端點
# ==========================================================

@app.route("/health")
def health_check():
    try:
        with db.get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 AS ok")
                cur.fetchone()
        return jsonify({"status": "ok", "db": "connected"}), 200
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 500


@app.route("/api/availabilities", methods=["POST"])
def api_save_availabilities():
    """儲存員工勾選的可出班日期 (員工手機填報，免登入)"""
    payload = request.get_json(silent=True) or {}
    employee_id = payload.get("employee_id")
    dates = payload.get("dates") or []
    note = (payload.get("note") or "").strip()
    window_start = payload.get("window_start")
    window_end = payload.get("window_end")

    if not employee_id or not window_start or not window_end:
        return jsonify({"ok": False, "error": "缺少必要參數 (employee_id / window_start / window_end)"}), 400

    saved_count = db.save_employee_availabilities(
        employee_id=int(employee_id),
        date_list=dates,
        note=note,
        window_start=window_start,
        window_end=window_end,
    )
    return jsonify({"ok": True, "saved_count": saved_count})


@app.route("/api/employees", methods=["POST"])
@admin_required(is_api=True)
def api_save_employee():
    """新增或更新員工技能標籤與 LINE User ID"""
    payload = request.get_json(silent=True) or {}
    name = (payload.get("name") or "").strip()
    phone = (payload.get("phone") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "請輸入員工姓名"}), 400

    emp_id = payload.get("id")
    try:
        saved_id = db.create_or_update_employee(
            emp_id=int(emp_id) if emp_id else None,
            name=name,
            phone=phone,
            line_user_id=payload.get("line_user_id"),
            can_grill=bool(payload.get("can_grill")),
            can_plate=bool(payload.get("can_plate")),
            can_drive=bool(payload.get("can_drive")),
        )
        return jsonify({"ok": True, "employee_id": saved_id})
    except pymysql.err.IntegrityError:
        return jsonify({"ok": False, "error": "此 LINE User ID 已被其他員工綁定，請確認是否重複輸入。"}), 409


@app.route("/api/orders", methods=["POST"])
@admin_required(is_api=True)
def api_create_order():
    """建立外燴訂單"""
    payload = request.get_json(silent=True) or {}
    if not payload.get("event_date") or not payload.get("location"):
        return jsonify({"ok": False, "error": "活動日期與活動地點為必填欄位"}), 400

    order_id = db.create_order(payload)
    return jsonify({"ok": True, "order_id": order_id})


@app.route("/api/ai/parse-order", methods=["POST"])
@admin_required(is_api=True)
@bedrock_rate_limit
def api_ai_parse_order():
    """【AI 整合】呼叫 Amazon Bedrock Converse API (Tool Use) 將客人原始詢價文字轉為結構化訂單欄位"""
    payload = request.get_json(silent=True) or {}
    raw_text = (payload.get("raw_inquiry_text") or "").strip()
    if not raw_text:
        return jsonify({"ok": False, "error": "請先貼上客人原始詢價訊息"}), 400

    try:
        result = bedrock_service.parse_inquiry_to_order(raw_text)
        return jsonify({"ok": True, **result})
    except Exception as exc:
        logger.exception("Bedrock 智慧建單解析失敗")
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/orders/<int:order_id>/schedule", methods=["POST"])
@admin_required(is_api=True)
def api_save_order_schedule(order_id: int):
    """儲存訂單集合時間設定與排班人員職務/集合方式指派"""
    order = db.get_order_by_id(order_id)
    if not order:
        return jsonify({"ok": False, "error": "找不到該筆訂單"}), 404

    payload = request.get_json(silent=True) or {}
    studio_gather_time = payload.get("studio_gather_time") or order["studio_gather_time"]
    onsite_gather_time = payload.get("onsite_gather_time") or order["onsite_gather_time"]
    is_special_event = bool(payload.get("is_special_event", order["is_special_event"]))
    note = payload.get("note", order.get("note") or "")
    assignments = payload.get("assignments") or []

    db.update_order_gather_times_and_note(
        order_id=order_id,
        studio_gather_time=studio_gather_time,
        onsite_gather_time=onsite_gather_time,
        is_special_event=is_special_event,
        note=note,
    )
    db.save_order_assignments(order_id, assignments)

    updated_assignments = db.get_order_assignments(order_id)
    grill_count = sum(1 for a in updated_assignments if a.get("role_grill"))
    plate_count = sum(1 for a in updated_assignments if a.get("role_plate"))
    drive_count = sum(1 for a in updated_assignments if a.get("role_drive"))
    warnings = db.compute_order_warnings(
        assigned_count=len(updated_assignments),
        grill_count=grill_count,
        plate_count=plate_count,
        drive_count=drive_count,
        assignments=updated_assignments,
    )

    return jsonify(
        {
            "ok": True,
            "assigned_count": len(updated_assignments),
            "warnings": warnings,
        }
    )


@app.route("/api/orders/<int:order_id>/ai-recommend", methods=["POST"])
@admin_required(is_api=True)
@bedrock_rate_limit
def api_ai_recommend_schedule(order_id: int):
    """
    【AI 整合】先以 SQL 篩出當日可出班人員與同日撞期場次，
    再呼叫 Amazon Bedrock Converse API (Tool Use) 依技能條件推薦排班組合並紀錄 Token 用量。
    """
    order = db.get_order_by_id(order_id)
    if not order:
        return jsonify({"ok": False, "error": "找不到該筆訂單"}), 404

    candidates = db.get_available_candidates_for_order(order_id)
    if not candidates:
        return jsonify(
            {
                "ok": False,
                "error": f"SQL 篩選結果：{order['event_date']} 當日尚無任何員工填報可出班，請先請員工填報後再執行 AI 配班推薦。",
            }
        ), 400

    try:
        result = bedrock_service.recommend_order_schedule(order, candidates)
        return jsonify({"ok": True, **result})
    except Exception as exc:
        logger.exception("Bedrock 智慧配班推薦失敗")
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/orders/<int:order_id>/notify-line", methods=["POST"])
@admin_required(is_api=True)
def api_notify_line(order_id: int):
    """【MVP】排班完成後，透過 LINE Messaging API 推播個人化 Flex Message 班表卡片至員工 LINE"""
    order = db.get_order_by_id(order_id)
    if not order:
        return jsonify({"ok": False, "error": "找不到該筆訂單"}), 404

    assignments = db.get_order_assignments(order_id)
    if not assignments:
        return jsonify({"ok": False, "error": "此訂單尚未指派任何出班人員，請先儲存排班指派。"}), 400

    try:
        push_result = line_service.push_schedule_notifications(order, assignments)
        if push_result["sent_employee_ids"]:
            db.mark_assignments_notified(order_id, push_result["sent_employee_ids"])
        return jsonify({"ok": True, **push_result})
    except Exception as exc:
        logger.exception("LINE Flex Message 推播失敗")
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/orders/<int:order_id>/preview-flex", methods=["GET"])
@admin_required(is_api=True)
def api_preview_flex(order_id: int):
    """預覽該筆訂單每位已指派員工的 LINE Flex Message JSON 結構"""
    order = db.get_order_by_id(order_id)
    if not order:
        return jsonify({"ok": False, "error": "找不到該筆訂單"}), 404
    assignments = db.get_order_assignments(order_id)
    cards = [
        {
            "employee_name": a["employee_name"],
            "line_user_id": a.get("line_user_id"),
            "flex": line_service.build_schedule_flex_message(order, a),
        }
        for a in assignments
    ]
    return jsonify({"ok": True, "cards": cards})


# ==========================================================
# 內部 API 端點 (供 VPC 外部 AWS Lambda 透過 HTTPS + X-Internal-Api-Key 呼叫)
# ==========================================================

@app.route("/api/internal/line-schedules", methods=["GET"])
@internal_api_required
def internal_get_line_schedules():
    """查詢單一員工的未來班表，供 Lambda 回答 LINE 自然語言查班表"""
    line_user_id = (request.args.get("line_user_id") or "").strip()
    if not line_user_id:
        return jsonify({"ok": False, "error": "缺少 line_user_id 參數"}), 400

    data = db.get_employee_future_schedules_by_line_uid(line_user_id)
    return jsonify({"ok": True, **data})


@app.route("/api/internal/assignments/confirm", methods=["POST"])
@internal_api_required
def internal_confirm_assignment():
    """更新特殊場次二階段確認狀態 (confirm_status)，供 Lambda 處理 LINE Postback"""
    payload = request.get_json(silent=True) or {}
    assignment_id = payload.get("assignment_id")
    status = (payload.get("status") or "").strip()
    line_user_id = (payload.get("line_user_id") or "").strip() or None

    if not assignment_id or status not in ("confirmed", "declined"):
        return jsonify({"ok": False, "error": "無效的 assignment_id 或 status 參數"}), 400

    try:
        updated = db.confirm_assignment_status(
            assignment_id=int(assignment_id),
            new_status=status,
            line_user_id=line_user_id,
        )
        if not updated:
            return jsonify({"ok": False, "error": "找不到對應的排班指派紀錄"}), 404
        return jsonify({"ok": True, "assignment": updated})
    except PermissionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 403


@app.route("/api/internal/ai-usage-logs", methods=["POST"])
@internal_api_required
def internal_log_ai_usage():
    """供 Lambda 記錄 LINE 自然語言查班表 (line_qa) 呼叫 Bedrock 的 Token 用量"""
    payload = request.get_json(silent=True) or {}
    log_id = db.log_ai_usage(
        feature_type=payload.get("feature_type") or "line_qa",
        model_id=payload.get("model_id") or settings.BEDROCK_MODEL_ID,
        input_tokens=int(payload.get("input_tokens") or 0),
        output_tokens=int(payload.get("output_tokens") or 0),
        total_tokens=int(payload.get("total_tokens") or 0),
        latency_ms=int(payload.get("latency_ms") or 0),
        order_id=payload.get("order_id"),
    )
    return jsonify({"ok": True, "log_id": log_id})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=settings.APP_PORT, debug=(settings.FLASK_ENV == "development"))
