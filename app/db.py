from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional
import pymysql
from pymysql.cursors import DictCursor

from app.config import settings


def _serialize_row(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """將資料庫回傳的 date / datetime / time / timedelta 轉為易於前端與 JSON 處理的字串格式"""
    if row is None:
        return None
    result: Dict[str, Any] = {}
    for k, v in row.items():
        if isinstance(v, datetime):
            result[k] = v.strftime("%Y-%m-%d %H:%M:%S")
        elif isinstance(v, date):
            result[k] = v.strftime("%Y-%m-%d")
        elif isinstance(v, time):
            result[k] = v.strftime("%H:%M")
        elif isinstance(v, timedelta):
            total_seconds = int(v.total_seconds())
            hours = (total_seconds // 3600) % 24
            minutes = (total_seconds % 3600) // 60
            result[k] = f"{hours:02d}:{minutes:02d}"
        else:
            result[k] = v
    return result


def _serialize_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [_serialize_row(r) for r in rows if r is not None]


@contextmanager
def get_db_connection():
    """建立 PyMySQL 資料庫連線 Context Manager"""
    conn = pymysql.connect(
        host=settings.DB_HOST,
        port=settings.DB_PORT,
        user=settings.DB_USER,
        password=settings.DB_PASSWORD,
        database=settings.DB_NAME,
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=False,
    )
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ==========================================================
# 員工與可出班填報 (MVP 1)
# ==========================================================

def list_employees(active_only: bool = True) -> List[Dict[str, Any]]:
    sql = """
        SELECT id, name, phone, line_user_id, can_grill, can_plate, can_drive, is_active, created_at
        FROM employees
    """
    if active_only:
        sql += " WHERE is_active = 1"
    sql += " ORDER BY id ASC"
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            return _serialize_rows(cur.fetchall())


def create_or_update_employee(
    emp_id: Optional[int],
    name: str,
    phone: str,
    line_user_id: Optional[str],
    can_grill: bool,
    can_plate: bool,
    can_drive: bool,
) -> int:
    line_uid = line_user_id.strip() if line_user_id and line_user_id.strip() else None
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            if emp_id:
                cur.execute(
                    """
                    UPDATE employees
                    SET name=%s, phone=%s, line_user_id=%s,
                        can_grill=%s, can_plate=%s, can_drive=%s
                    WHERE id=%s
                    """,
                    (name, phone, line_uid, int(can_grill), int(can_plate), int(can_drive), emp_id),
                )
                return emp_id
            else:
                cur.execute(
                    """
                    INSERT INTO employees (name, phone, line_user_id, can_grill, can_plate, can_drive)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (name, phone, line_uid, int(can_grill), int(can_plate), int(can_drive)),
                )
                return int(cur.lastrowid)


def get_employee_availabilities(employee_id: int, start_date: str, end_date: str) -> List[Dict[str, Any]]:
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, employee_id, available_date, note, created_at
                FROM availabilities
                WHERE employee_id = %s
                  AND available_date BETWEEN %s AND %s
                ORDER BY available_date ASC
                """,
                (employee_id, start_date, end_date),
            )
            return _serialize_rows(cur.fetchall())


def save_employee_availabilities(
    employee_id: int,
    date_list: List[str],
    note: str,
    window_start: str,
    window_end: str,
) -> int:
    """
    儲存員工在指定日期區間內勾選的可出班日期：
    先清除該員工在 window_start ~ window_end 內舊有填報，再批次寫入最新勾選的日期。
    """
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM availabilities
                WHERE employee_id = %s
                  AND available_date BETWEEN %s AND %s
                """,
                (employee_id, window_start, window_end),
            )
            inserted = 0
            for d in sorted(set(date_list)):
                if not d:
                    continue
                cur.execute(
                    """
                    INSERT INTO availabilities (employee_id, available_date, note)
                    VALUES (%s, %s, %s)
                    ON DUPLICATE KEY UPDATE note = VALUES(note)
                    """,
                    (employee_id, d, note),
                )
                inserted += 1
            return inserted


def list_upcoming_availabilities(days: int = 30) -> List[Dict[str, Any]]:
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT a.id, a.available_date, a.note,
                       e.id AS employee_id, e.name AS employee_name,
                       e.can_grill, e.can_plate, e.can_drive
                FROM availabilities a
                JOIN employees e ON e.id = a.employee_id
                WHERE a.available_date >= CURDATE()
                  AND a.available_date <= DATE_ADD(CURDATE(), INTERVAL %s DAY)
                  AND e.is_active = 1
                ORDER BY a.available_date ASC, e.id ASC
                """,
                (days,),
            )
            return _serialize_rows(cur.fetchall())


# ==========================================================
# 外燴訂單與排班指派 (MVP 2 & SQL 先過濾候選名單)
# ==========================================================

def list_orders() -> List[Dict[str, Any]]:
    sql = """
        SELECT o.*,
               COUNT(oa.id) AS assigned_count,
               COALESCE(SUM(oa.role_grill), 0) AS grill_count,
               COALESCE(SUM(oa.role_plate), 0) AS plate_count,
               COALESCE(SUM(oa.role_drive), 0) AS drive_count
        FROM orders o
        LEFT JOIN order_assignments oa ON oa.order_id = o.id
        GROUP BY o.id
        ORDER BY o.event_date ASC, o.id DESC
    """
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)
            orders = _serialize_rows(cur.fetchall())
            for order in orders:
                order["warnings"] = compute_order_warnings(
                    assigned_count=int(order.get("assigned_count") or 0),
                    grill_count=int(order.get("grill_count") or 0),
                    plate_count=int(order.get("plate_count") or 0),
                    drive_count=int(order.get("drive_count") or 0),
                )
            return orders


def get_order_by_id(order_id: int) -> Optional[Dict[str, Any]]:
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM orders WHERE id = %s", (order_id,))
            return _serialize_row(cur.fetchone())


def create_order(data: Dict[str, Any]) -> int:
    event_date = data["event_date"]
    date_compact = event_date.replace("-", "")
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS cnt FROM orders WHERE event_date = %s",
                (event_date,),
            )
            seq = int(cur.fetchone()["cnt"]) + 1
            order_code = f"BBQ-{date_compact}-{seq:02d}"

            cur.execute(
                """
                INSERT INTO orders (
                    order_code, client_name, client_phone, event_date, event_time,
                    location, guest_count, total_budget, is_special_event,
                    studio_gather_time, onsite_gather_time, raw_inquiry_text, status, note
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'draft', %s)
                """,
                (
                    order_code,
                    data.get("client_name") or "未命名客戶",
                    data.get("client_phone") or "",
                    event_date,
                    data.get("event_time") or "18:00-21:00",
                    data.get("location") or "待確認地點",
                    int(data.get("guest_count") or 20),
                    int(data.get("total_budget") or 0),
                    1 if data.get("is_special_event") else 0,
                    data.get("studio_gather_time") or "15:00",
                    data.get("onsite_gather_time") or "16:30",
                    data.get("raw_inquiry_text") or None,
                    data.get("note") or "",
                ),
            )
            return int(cur.lastrowid)


def update_order_gather_times_and_note(
    order_id: int,
    studio_gather_time: str,
    onsite_gather_time: str,
    is_special_event: bool,
    note: str,
) -> None:
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE orders
                SET studio_gather_time = %s,
                    onsite_gather_time = %s,
                    is_special_event = %s,
                    note = %s
                WHERE id = %s
                """,
                (studio_gather_time, onsite_gather_time, int(is_special_event), note, order_id),
            )


def get_order_assignments(order_id: int) -> List[Dict[str, Any]]:
    sql = """
        SELECT oa.*,
               e.name AS employee_name,
               e.phone AS employee_phone,
               e.line_user_id,
               e.can_grill,
               e.can_plate,
               e.can_drive
        FROM order_assignments oa
        JOIN employees e ON e.id = oa.employee_id
        WHERE oa.order_id = %s
        ORDER BY oa.id ASC
    """
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (order_id,))
            return _serialize_rows(cur.fetchall())


def get_available_candidates_for_order(order_id: int) -> List[Dict[str, Any]]:
    """
    【低成本 AI 架構關鍵：SQL 先過濾】
    針對指定訂單日期 (event_date)：
    1. 撈出當日已在 availabilities 填報可出班的在職員工與其技能標籤。
    2. 檢查該員工在「同一天」是否已被指派到其他訂單 (conflicting_orders)，提供同日撞期風險警示。
    """
    order = get_order_by_id(order_id)
    if not order:
        return []

    event_date = order["event_date"]
    sql = """
        SELECT
            e.id AS employee_id,
            e.name,
            e.phone,
            e.line_user_id,
            e.can_grill,
            e.can_plate,
            e.can_drive,
            a.note AS availability_note,
            (
                SELECT GROUP_CONCAT(
                    CONCAT(o2.order_code, ' (', o2.event_time, ' @ ', o2.location, ')')
                    SEPARATOR '；'
                )
                FROM order_assignments oa2
                JOIN orders o2 ON o2.id = oa2.order_id
                WHERE oa2.employee_id = e.id
                  AND o2.event_date = %s
                  AND o2.id != %s
            ) AS conflicting_orders
        FROM availabilities a
        JOIN employees e ON e.id = a.employee_id
        WHERE a.available_date = %s
          AND e.is_active = 1
        ORDER BY e.id ASC
    """
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (event_date, order_id, event_date))
            return _serialize_rows(cur.fetchall())


def save_order_assignments(order_id: int, assignments: List[Dict[str, Any]]) -> None:
    """
    儲存排班人員對訂單的指派結果（支援 1 人兼任主烤/擺盤/開車與個人集合方式/時間）：
    同時保留已推播或已回覆的 confirm_status / notified_at 狀態。
    """
    existing_map: Dict[int, Dict[str, Any]] = {}
    for row in get_order_assignments(order_id):
        existing_map[int(row["employee_id"])] = row

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM order_assignments WHERE order_id = %s", (order_id,))
            for item in assignments:
                emp_id = int(item["employee_id"])
                prev = existing_map.get(emp_id, {})
                confirm_status = prev.get("confirm_status") or "pending"
                notified_at = prev.get("notified_at")
                responded_at = prev.get("responded_at")

                cur.execute(
                    """
                    INSERT INTO order_assignments (
                        order_id, employee_id,
                        role_grill, role_plate, role_drive,
                        gather_mode, gather_time,
                        confirm_status, notified_at, responded_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        order_id,
                        emp_id,
                        1 if item.get("role_grill") else 0,
                        1 if item.get("role_plate") else 0,
                        1 if item.get("role_drive") else 0,
                        item.get("gather_mode") or "studio",
                        item.get("gather_time") or "15:00",
                        confirm_status,
                        notified_at,
                        responded_at,
                    ),
                )

            new_status = "scheduled" if assignments else "draft"
            cur.execute(
                """
                UPDATE orders
                SET status = CASE
                    WHEN status = 'notified' AND %s > 0 THEN 'notified'
                    ELSE %s
                END
                WHERE id = %s
                """,
                (len(assignments), new_status, order_id),
            )


def compute_order_warnings(
    assigned_count: int,
    grill_count: int,
    plate_count: int,
    drive_count: int,
    assignments: Optional[List[Dict[str, Any]]] = None,
) -> List[str]:
    """計算該筆外燴訂單的戰力缺漏軟性提醒"""
    warnings: List[str] = []
    if assigned_count == 0:
        warnings.append("尚未指派任何出班人員")
        return warnings

    if grill_count == 0:
        warnings.append("缺項提醒：尚未指派「主烤手」")
    if plate_count == 0:
        warnings.append("缺項提醒：尚未指派「擺盤手」")
    if drive_count == 0:
        warnings.append("缺項提醒：尚未指派「會開車人員」")

    if assignments:
        has_studio_gather = any(a.get("gather_mode") == "studio" for a in assignments)
        if not has_studio_gather:
            warnings.append("集合提醒：全員皆為「直達現場」，請確認誰負責從工作室載運烤爐與食材出發")
        for a in assignments:
            if not (a.get("role_grill") or a.get("role_plate") or a.get("role_drive")):
                emp_name = a.get("employee_name") or f"員工#{a.get('employee_id')}"
                warnings.append(f"職務提醒：{emp_name} 尚未勾選任何擔任職務")

    return warnings


def mark_assignments_notified(order_id: int, notified_employee_ids: List[int]) -> None:
    if not notified_employee_ids:
        return
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            placeholders = ",".join(["%s"] * len(notified_employee_ids))
            params = [order_id] + notified_employee_ids
            cur.execute(
                f"""
                UPDATE order_assignments
                SET notified_at = NOW()
                WHERE order_id = %s AND employee_id IN ({placeholders})
                """,
                params,
            )
            cur.execute(
                "UPDATE orders SET status = 'notified' WHERE id = %s",
                (order_id,),
            )


# ==========================================================
# AI Token 用量紀錄 (ai_usage_logs)
# ==========================================================

def log_ai_usage(
    feature_type: str,
    model_id: str,
    input_tokens: int,
    output_tokens: int,
    total_tokens: int,
    latency_ms: int,
    order_id: Optional[int] = None,
) -> int:
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO ai_usage_logs (
                    feature_type, model_id, input_tokens, output_tokens,
                    total_tokens, latency_ms, order_id
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    feature_type,
                    model_id,
                    input_tokens,
                    output_tokens,
                    total_tokens,
                    latency_ms,
                    order_id,
                ),
            )
            return int(cur.lastrowid)


def get_ai_usage_summary() -> Dict[str, Any]:
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    COUNT(*) AS call_count,
                    COALESCE(SUM(input_tokens), 0) AS total_input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS total_output_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens
                FROM ai_usage_logs
                """
            )
            totals = _serialize_row(cur.fetchone()) or {}

            cur.execute(
                """
                SELECT id, feature_type, model_id, input_tokens, output_tokens,
                       total_tokens, latency_ms, order_id, created_at
                FROM ai_usage_logs
                ORDER BY id DESC
                LIMIT 10
                """
            )
            recent_logs = _serialize_rows(cur.fetchall())

            return {
                "totals": totals,
                "recent_logs": recent_logs,
            }


# ==========================================================
# Lambda 內部 HTTPS API 專用資料存取函式
# ==========================================================

def get_employee_future_schedules_by_line_uid(line_user_id: str) -> Dict[str, Any]:
    """依 LINE User ID 查詢單一員工基本資料與未來已指派班表 (供 VPC 外部 Lambda 呼叫)"""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, name FROM employees WHERE line_user_id = %s AND is_active = 1 LIMIT 1",
                (line_user_id,),
            )
            emp = _serialize_row(cur.fetchone())
            if not emp:
                return {"bound": False, "employee": None, "schedules": []}

            cur.execute(
                """
                SELECT o.order_code,
                       DATE_FORMAT(o.event_date, '%%Y-%%m-%%d') AS event_date,
                       o.event_time,
                       o.location,
                       o.client_name,
                       o.guest_count,
                       oa.role_grill,
                       oa.role_plate,
                       oa.role_drive,
                       oa.gather_mode,
                       TIME_FORMAT(oa.gather_time, '%%H:%%i') AS gather_time,
                       oa.confirm_status
                FROM order_assignments oa
                JOIN orders o ON o.id = oa.order_id
                WHERE oa.employee_id = %s
                  AND o.event_date >= CURDATE()
                ORDER BY o.event_date ASC
                """,
                (emp["id"],),
            )
            schedules = _serialize_rows(cur.fetchall())
            return {"bound": True, "employee": emp, "schedules": schedules}


def confirm_assignment_status(
    assignment_id: int,
    new_status: str,
    line_user_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """更新特殊場次二階段確認狀態 (confirmed / declined)，並回傳訂單與員工摘要"""
    if new_status not in ("confirmed", "declined"):
        raise ValueError("無效的確認狀態，僅允許 confirmed 或 declined")

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT oa.id, oa.confirm_status,
                       e.name AS employee_name, e.line_user_id AS emp_line_user_id,
                       o.order_code,
                       DATE_FORMAT(o.event_date, '%%Y-%%m-%%d') AS event_date,
                       o.location
                FROM order_assignments oa
                JOIN employees e ON e.id = oa.employee_id
                JOIN orders o ON o.id = oa.order_id
                WHERE oa.id = %s
                """,
                (assignment_id,),
            )
            row = _serialize_row(cur.fetchone())
            if not row:
                return None

            # 若該員工已綁定 line_user_id，驗證操作者身分一致
            if line_user_id and row.get("emp_line_user_id") and row["emp_line_user_id"] != line_user_id:
                raise PermissionError("此排班卡片不屬於目前操作之 LINE 帳號")

            cur.execute(
                """
                UPDATE order_assignments
                SET confirm_status = %s,
                    responded_at = NOW()
                WHERE id = %s
                """,
                (new_status, assignment_id),
            )
            row["confirm_status"] = new_status
            return row
