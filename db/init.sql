-- ==========================================================
-- 外燴排班系統 (bbq-scheduler) Amazon RDS for MySQL 8.0 初始化腳本
-- ==========================================================

SET NAMES utf8mb4;
SET TIME_ZONE = '+08:00';

CREATE DATABASE IF NOT EXISTS bbq_scheduler
  CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

USE bbq_scheduler;

-- 1. 員工資料表 (employees)
CREATE TABLE IF NOT EXISTS employees (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(64) NOT NULL COMMENT '員工姓名',
    phone VARCHAR(32) NOT NULL COMMENT '聯絡電話',
    line_user_id VARCHAR(64) DEFAULT NULL COMMENT 'LINE User ID (U開頭33碼，供推播與雙向查詢使用)',
    can_grill TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否具備主烤手技能 (0/1)',
    can_plate TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否具備擺盤手技能 (0/1)',
    can_drive TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否具備開車技能 (0/1)',
    is_active TINYINT(1) NOT NULL DEFAULT 1 COMMENT '是否在職啟用 (0/1)',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uk_employees_line_uid (line_user_id),
    INDEX idx_employees_active (is_active)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 2. 員工可出班填報表 (availabilities)
CREATE TABLE IF NOT EXISTS availabilities (
    id INT AUTO_INCREMENT PRIMARY KEY,
    employee_id INT NOT NULL COMMENT '員工 ID',
    available_date DATE NOT NULL COMMENT '可出班日期',
    note VARCHAR(255) DEFAULT '' COMMENT '時段或特殊備註 (如：僅17:00後可、可配合外縣市)',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uk_emp_date (employee_id, available_date),
    INDEX idx_avail_date (available_date),
    CONSTRAINT fk_avail_employee FOREIGN KEY (employee_id)
        REFERENCES employees(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 3. 外燴訂單資料表 (orders)
CREATE TABLE IF NOT EXISTS orders (
    id INT AUTO_INCREMENT PRIMARY KEY,
    order_code VARCHAR(32) NOT NULL COMMENT '訂單編號 (如 BBQ-20261205-01)',
    client_name VARCHAR(64) NOT NULL COMMENT '客戶稱呼',
    client_phone VARCHAR(32) DEFAULT '' COMMENT '客戶聯絡電話',
    event_date DATE NOT NULL COMMENT '活動日期',
    event_time VARCHAR(64) NOT NULL DEFAULT '18:00-21:00' COMMENT '活動餐期時段',
    location VARCHAR(255) NOT NULL COMMENT '活動地點',
    guest_count INT NOT NULL DEFAULT 20 COMMENT '預計人數',
    total_budget INT NOT NULL DEFAULT 0 COMMENT '預算或訂單總金額 (TWD)',
    is_special_event TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否為特殊場次 (外縣市/提早集合，需LINE二階段確認)',
    studio_gather_time TIME NOT NULL DEFAULT '15:00:00' COMMENT '工作室整裝開車預設集合時間',
    onsite_gather_time TIME NOT NULL DEFAULT '16:30:00' COMMENT '直達現場預設集合時間',
    raw_inquiry_text TEXT DEFAULT NULL COMMENT '客人原始詢價文字 (AI 智慧建單來源)',
    status ENUM('draft', 'scheduled', 'notified', 'completed') NOT NULL DEFAULT 'draft' COMMENT '訂單排班狀態',
    note TEXT DEFAULT NULL COMMENT '訂單與食材/器材備註',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uk_order_code (order_code),
    INDEX idx_orders_date (event_date),
    INDEX idx_orders_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 4. 訂單排班指派明細表 (order_assignments)
CREATE TABLE IF NOT EXISTS order_assignments (
    id INT AUTO_INCREMENT PRIMARY KEY,
    order_id INT NOT NULL COMMENT '訂單 ID',
    employee_id INT NOT NULL COMMENT '員工 ID',
    role_grill TINYINT(1) NOT NULL DEFAULT 0 COMMENT '本場擔任主烤手 (0/1)',
    role_plate TINYINT(1) NOT NULL DEFAULT 0 COMMENT '本場擔任擺盤手 (0/1)',
    role_drive TINYINT(1) NOT NULL DEFAULT 0 COMMENT '本場負責開車 (0/1)',
    gather_mode ENUM('studio', 'onsite') NOT NULL DEFAULT 'studio' COMMENT '集合方式：studio(工作室整裝開車) / onsite(直達現場)',
    gather_time TIME NOT NULL DEFAULT '15:00:00' COMMENT '個人實際集合時間',
    confirm_status ENUM('pending', 'confirmed', 'declined') NOT NULL DEFAULT 'pending' COMMENT '出班確認狀態 (特殊場次二階段確認用)',
    notified_at DATETIME DEFAULT NULL COMMENT '最後一次發送 LINE 推播時間',
    responded_at DATETIME DEFAULT NULL COMMENT '員工於 LINE 回覆確認時間',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uk_order_emp (order_id, employee_id),
    INDEX idx_assign_emp (employee_id),
    CONSTRAINT fk_assign_order FOREIGN KEY (order_id)
        REFERENCES orders(id) ON DELETE CASCADE,
    CONSTRAINT fk_assign_employee FOREIGN KEY (employee_id)
        REFERENCES employees(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 5. AI Token 用量與呼叫紀錄表 (ai_usage_logs)
CREATE TABLE IF NOT EXISTS ai_usage_logs (
    id INT AUTO_INCREMENT PRIMARY KEY,
    feature_type VARCHAR(32) NOT NULL COMMENT '功能類型：parse_order / recommend_schedule / line_qa',
    model_id VARCHAR(128) NOT NULL COMMENT '呼叫之 Bedrock 模型 ID',
    input_tokens INT NOT NULL DEFAULT 0 COMMENT '輸入 Token 數',
    output_tokens INT NOT NULL DEFAULT 0 COMMENT '輸出 Token 數',
    total_tokens INT NOT NULL DEFAULT 0 COMMENT '總 Token 數',
    latency_ms INT NOT NULL DEFAULT 0 COMMENT 'API 耗時 (毫秒)',
    order_id INT DEFAULT NULL COMMENT '關聯訂單 ID (若適用)',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_ai_feature (feature_type),
    INDEX idx_ai_created (created_at),
    CONSTRAINT fk_ai_order FOREIGN KEY (order_id)
        REFERENCES orders(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ==========================================================
-- 預設種子資料 (方便啟動後立即測試排班、技能比對與 AI 推薦)
-- ==========================================================

INSERT INTO employees (id, name, phone, line_user_id, can_grill, can_plate, can_drive, is_active) VALUES
(1, '阿傑 (資深主烤/開車)', '0912-345-678', NULL, 1, 0, 1, 1),
(2, '小美 (精緻擺盤/主烤)', '0922-111-222', NULL, 1, 1, 0, 1),
(3, '大衛 (開車/主烤全能)', '0933-888-999', NULL, 1, 1, 1, 1),
(4, '琪琪 (專職擺盤手)',   '0955-666-777', NULL, 0, 1, 0, 1),
(5, '阿豪 (主烤手)',       '0966-444-555', NULL, 1, 0, 0, 1)
ON DUPLICATE KEY UPDATE
    name = VALUES(name),
    can_grill = VALUES(can_grill),
    can_plate = VALUES(can_plate),
    can_drive = VALUES(can_drive);

-- 預設建立未來幾天與示範日期的可出班填報
INSERT IGNORE INTO availabilities (employee_id, available_date, note) VALUES
(1, CURDATE() + INTERVAL 3 DAY, '全天可配合，可回工作室開貨車'),
(2, CURDATE() + INTERVAL 3 DAY, '可直達現場'),
(3, CURDATE() + INTERVAL 3 DAY, '全天可出班'),
(4, CURDATE() + INTERVAL 3 DAY, '下午 15:00 後可'),
(1, CURDATE() + INTERVAL 7 DAY, '外縣市可配合'),
(2, CURDATE() + INTERVAL 7 DAY, '全天可'),
(4, CURDATE() + INTERVAL 7 DAY, '全天可'),
(5, CURDATE() + INTERVAL 7 DAY, '可直達現場');

-- 預設建立兩筆示範外燴訂單 (一筆一般場次、一筆外縣市特殊場次)
INSERT IGNORE INTO orders (
    id, order_code, client_name, client_phone, event_date, event_time,
    location, guest_count, total_budget, is_special_event,
    studio_gather_time, onsite_gather_time, raw_inquiry_text, status, note
) VALUES
(
    1,
    DATE_FORMAT(CURDATE() + INTERVAL 3 DAY, 'BBQ-%Y%m%d-01'),
    '陳先生 (科技公司部門聚餐)',
    '0911-000-111',
    CURDATE() + INTERVAL 3 DAY,
    '18:00-21:00',
    '台北市內湖區瑞光路露台花園',
    35,
    45000,
    0,
    '15:00:00',
    '16:30:00',
    '您好，我們是內湖科技公司，預計3天後晚上18:00-21:00在瑞光路公司露台辦35人烤肉派對，預算大概4萬5，需要有精緻擺盤。',
    'draft',
    '需準備長桌擺盤與雙爐具，至少需 1 開車、2 主烤、1 擺盤'
),
(
    2,
    DATE_FORMAT(CURDATE() + INTERVAL 7 DAY, 'BBQ-%Y%m%d-01'),
    '林小姐 (宜蘭包棟民宿慶生外燴)',
    '0988-777-666',
    CURDATE() + INTERVAL 7 DAY,
    '17:30-20:30',
    '宜蘭縣五結鄉親河路包棟民宿',
    25,
    38000,
    1,
    '13:30:00',
    '15:30:00',
    '哈囉～下週我們在宜蘭五結包棟民宿有25人慶生烤肉，時間17:30開烤，預算38000元，請問可以接外縣市嗎？',
    'draft',
    '外縣市特殊場次（宜蘭），工作室需提早 13:30 集合上裝備出發，指派後需經 LINE 二階段確認'
);
