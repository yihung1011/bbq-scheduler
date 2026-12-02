# 外燴智慧排班系統 (`bbq-scheduler`)

解決外燴團隊「兼職人員可出班統計分散」、「工作室整裝開車 vs 直達現場集合時間差異」、「主烤／擺盤／開車戰力漏排」以及「人工建單與配班耗時」的全端排班調度系統。

本專案整合並對齊以下 AWS 實作標準：
- **Web／DB 分層隔離（`P0-2`）**：Public Subnet 部署 EC2（Caddy + Flask），跨雙 AZ Private Subnets 部署 Amazon RDS for MySQL 8.0，僅開放 Web SG 連入 3306 埠。
- **SSM 免 SSH 管理主機（`P1-2`）**：EC2 掛載 IAM Role，透過 Systems Manager Session Manager / Run Command 維運（不開 22 埠），機密金鑰存於 Parameter Store。
- **LINE Bot on Lambda 含挑戰項（`P1-4`）**：API Gateway + VPC 外部 Lambda 承接 LINE Webhook，整合 Amazon Bedrock 問答與 Amazon DynamoDB 對話紀錄，並透過 `X-Internal-Api-Key` HTTPS 內部 API 讀寫資料庫。

---

## 1. 系統架構圖

### 1.1 AWS 雲端架構（無 NAT Gateway 低成本隔離架構）

```mermaid
flowchart LR
    subgraph Users["使用者端"]
        Staff["兼職人員 (手機網頁 / LINE)"]
        Manager["排班人員 (管理後台登入)"]
    end

    subgraph LINE_Platform["LINE 平台"]
        LineAPI["LINE Messaging API"]
    end

    subgraph AWS_Cloud["AWS Cloud (無 NAT Gateway 低成本架構)"]
        subgraph VPC["自建 VPC (10.0.0.0/16)"]
            subgraph Public_Subnet["Public Subnets (AZ-a / AZ-b)"]
                Caddy["Caddy HTTPS 反向代理 (80/443)"]
                EC2["Flask Web EC2 (127.0.0.1:5000)<br/>管理員 Session 驗證 + 內部 API"]
                Caddy --> EC2
            end
            subgraph Private_Subnet["Private Subnets (跨 AZ-a & AZ-b)"]
                RDS[("Amazon RDS for MySQL 8.0<br/>DB Subnet Group (雙 AZ)<br/>DB SG: 僅允許 Web SG 3306")]
            end
        end

        SSM["SSM Session Manager & Parameter Store"]
        Bedrock["Amazon Bedrock<br/>(Converse API + Tool Use / Nova Micro)"]
        CW["CloudWatch Logs"]

        subgraph Serverless_Challenge["挑戰項 Serverless 區 (部署於 VPC 外部)"]
            APIGW["API Gateway (HTTP API HTTPS 端點)"]
            Lambda["AWS Lambda (LINE Webhook 處理)<br/>HMAC 簽章驗證"]
            DDB[("Amazon DynamoDB (對話紀錄)")]
        end
    end

    Staff -->|"1. 填報可出班日 (HTTPS)"| Caddy
    Manager -->|"2. 登入後台 / AI 輔助 / 指派排班 (HTTPS)"| Caddy
    EC2 -->|"PyMySQL (3306)"| RDS
    EC2 -->|"IAM Role 讀取金鑰與 Internal Key"| SSM
    EC2 -->|"boto3 Converse + toolConfig"| Bedrock
    EC2 -->|"Push Flex Message 班表卡片"| LineAPI
    LineAPI -->|"通知推播"| Staff

    Staff -->|"3. 點擊確認按鈕 / 自然語言查班表"| LineAPI
    LineAPI -->|"Webhook POST (X-Line-Signature)"| APIGW
    APIGW --> Lambda
    Lambda -->|"HTTPS + X-Internal-Api-Key<br/>查詢班表 / 更新 confirm_status"| Caddy
    Lambda -->|"紀錄對話歷史"| DDB
    Lambda -->|"自然語言班表解析"| Bedrock
    Lambda -->|"Reply Message (無需 NAT Gateway)"| LineAPI
    EC2 -.-> CW
    Lambda -.-> CW
```

### 1.2 資料庫 ER 架構（Amazon RDS for MySQL 8.0）

完整建表腳本與種子資料見 [`db/init.sql`](db/init.sql)：

```mermaid
erDiagram
    employees ||--o{ availabilities : "填報可出班日"
    employees ||--o{ order_assignments : "被指派場次"
    orders ||--o{ order_assignments : "包含排班人員"
    orders ||--o{ ai_usage_logs : "關聯 AI 呼叫紀錄"

    employees {
        int id PK
        varchar name "姓名"
        varchar phone "電話"
        varchar line_user_id UK "LINE User ID (UNIQUE)"
        tinyint can_grill "主烤技能 (0/1)"
        tinyint can_plate "擺盤技能 (0/1)"
        tinyint can_drive "開車技能 (0/1)"
        tinyint is_active "是否在職 (0/1)"
    }

    availabilities {
        int id PK
        int employee_id FK "UNIQUE (employee_id, available_date)"
        date available_date "可出班日期"
        varchar note "時段或配合備註"
    }

    orders {
        int id PK
        varchar order_code UK "訂單編號"
        varchar client_name "客戶稱呼"
        date event_date "活動日期"
        varchar event_time "活動餐期時段"
        varchar location "活動地點"
        int guest_count "預計人數"
        tinyint is_special_event "特殊場次二階段確認 (0/1)"
        time studio_gather_time "工作室整裝集合時間"
        time onsite_gather_time "直達現場集合時間"
        enum status "draft / scheduled / notified / completed"
    }

    order_assignments {
        int id PK
        int order_id FK "UNIQUE (order_id, employee_id)"
        int employee_id FK
        tinyint role_grill "本場主烤 (0/1)"
        tinyint role_plate "本場擺盤 (0/1)"
        tinyint role_drive "本場開車 (0/1)"
        enum gather_mode "studio / onsite"
        time gather_time "個人集合時間"
        enum confirm_status "pending / confirmed / declined"
    }

    ai_usage_logs {
        int id PK
        varchar feature_type "parse_order / recommend_schedule / line_qa"
        varchar model_id "Bedrock 模型 ID"
        int input_tokens "輸入 Token"
        int output_tokens "輸出 Token"
        int total_tokens "總 Token"
        int latency_ms "耗時 (ms)"
    }
```

---

## 2. 功能總覽

- **【MVP】員工手機端可出班填報 (`/availability`)**：勾選未來 3 週可出班日期與備註，寫入 MySQL `availabilities`。
- **【MVP】排班建單、技能比對與雙軌集合指派 (`/`, `/orders/<id>/schedule`)**：
  - 區分「🏢 工作室整裝開車」與「📍 直達現場」集合時間。
  - 支援 **1 人兼任多職**（主烤／擺盤／開車），提供**缺項軟性提醒**與**同日撞期檢查**。
- **【MVP】LINE Flex Message 推播**：推播個人化班表卡片；特殊場次自動附帶「確認可出班／無法配合」Postback 按鈕。
- **【AI 整合】Amazon Bedrock (`boto3` Converse API + `toolConfig`)**：
  - 智慧建單 (`parse_order`)：抽取客人詢價文字為結構化訂單欄位。
  - 智慧配班 (`recommend_schedule`)：SQL 先過濾當日可出班名單與撞期場次，再呼叫 Bedrock 推薦排班並紀錄 Token 至 `ai_usage_logs`。
- **【挑戰項】Serverless LINE Bot (`lambda/line_webhook.py`)**：驗證 `X-Line-Signature`，更新二階段確認狀態並提供自然語言個人班表查詢（串接 Bedrock + DynamoDB）。

---

## 3. 本機 Docker 開發與測試

1. 複製 [`.env.example`](.env.example) 為 `.env`，依需求填入憑證（本機預設後台帳密為 `admin` / `bbq_admin_dev`）。
2. 啟動容器：
   ```bash
   docker compose up --build -d
   ```
3. 瀏覽器開啟：
   - 管理後台登入：`http://localhost:5000/login`
   - 員工手機端可出班填報：`http://localhost:5000/availability`
   - 健康檢查端點：`http://localhost:5000/health`

---

## 4. AWS 雲端部署步驟（區域建議：`us-east-1`）

### 步驟 1：建立預算告警（AWS Budgets）
- 於 **Billing and Cost Management → Budgets** 建立每月 `$5 USD` 與 `$10 USD` 預算告警，避免意外計費。

### 步驟 2：建立 VPC 與 Security Groups（無 NAT Gateway）
1. **VPC (`bbq-vpc`, `10.0.0.0/16`)**：使用 VPC and more 建立 **2 個 AZ**、**2 Public Subnets**、**2 Private Subnets**、**NAT gateways: None**、**VPC endpoints: None**，並開啟 Public Subnet 自動指派 Public IPv4。
2. **Security Groups**：
   - `bbq-web-sg`（EC2 用）：Inbound 僅開 `HTTP (80)` 與 `HTTPS (443)` 來源 `0.0.0.0/0`；**不開 SSH 22 埠**。
   - `bbq-db-sg`（RDS 用）：Inbound 僅開 `MYSQL/Aurora (3306)`，來源設為 **`bbq-web-sg`**。

### 步驟 3：建立 IAM Role 與 SSM Parameter Store
1. 建立 EC2 IAM Role `bbq-ec2-role`，附加 `AmazonSSMManagedInstanceCore`、`CloudWatchAgentServerPolicy`，以及允許 `bedrock:InvokeModel`、`bedrock:Converse` 與 `ssm:GetParametersByPath`（限 `arn:aws:ssm:us-east-1:*:parameter/bbq-scheduler/prod/*`）的 Inline Policy。
2. 於 **Systems Manager → Parameter Store** 建立參數（Standard Tier 免費）：
   - `/bbq-scheduler/prod/DB_HOST`（RDS Endpoint）
   - `/bbq-scheduler/prod/DB_USER`、`DB_PASSWORD` (`SecureString`)、`DB_NAME`
   - `/bbq-scheduler/prod/FLASK_SECRET_KEY` (`SecureString`)
   - `/bbq-scheduler/prod/ADMIN_USERNAME`、`ADMIN_PASSWORD` (`SecureString`)
   - `/bbq-scheduler/prod/INTERNAL_API_KEY` (`SecureString`)
   - `/bbq-scheduler/prod/LINE_CHANNEL_ACCESS_TOKEN` (`SecureString`)、`LINE_CHANNEL_SECRET` (`SecureString`)

### 步驟 4：建立 Private Subnet Amazon RDS for MySQL 8.0
1. 建立 **DB Subnet Group** `bbq-db-subnet-group`，僅勾選 **2 個 Private Subnets**。
2. 建立 **RDS MySQL 8.0**（Free Tier `db.t3.micro` / `db.t4g.micro`），`Public access: No`，Security Group 選 `bbq-db-sg`，Initial database name 填 `bbq_scheduler`。
3. 建立完成後將 Endpoint 寫回 Parameter Store `/bbq-scheduler/prod/DB_HOST`。

### 步驟 5：啟動 EC2、初始化資料庫與設定 Caddy HTTPS
1. 啟動 **Amazon Linux 2023** (`t3.micro`) 於 Public Subnet，**Key pair 選 Proceed without a key pair**，SG 選 `bbq-web-sg`，IAM instance profile 選 `bbq-ec2-role`。
2. 透過 **EC2 → Connect → Session Manager** 登入終端機：
   ```bash
   sudo su - ec2-user
   sudo dnf update -y
   sudo dnf install -y git python3 python3-pip mariadb105
   git clone <您的-GitHub-Repo-URL> /home/ec2-user/bbq-scheduler
   cd /home/ec2-user/bbq-scheduler

   # 初始化 Private RDS 資料表與種子資料
   mysql -h <您的RDS-Endpoint> -u bbq_user -p < db/init.sql

   # 建立虛擬環境與精簡 .env (機密全由 SSM Parameter Store 讀取)
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt

   cat << 'EOF' > .env
   FLASK_ENV=production
   USE_AWS_SSM=true
   AWS_SSM_PREFIX=/bbq-scheduler/prod
   AWS_REGION=us-east-1
   BEDROCK_MODEL_ID=amazon.nova-micro-v1:0
   EOF
   chmod 600 .env
   ```
3. 設定 `systemd` 常駐服務（`/etc/systemd/system/bbq-web.service`）啟動 Gunicorn（`127.0.0.1:5000`），並安裝 **Caddy** 套用 [`Caddyfile`](Caddyfile) 取得免費 Let's Encrypt HTTPS 憑證。
4. 於 **Amazon Bedrock → Model access** 確認 `amazon.nova-micro-v1:0` 已授權啟用。
5. **SSM Run Command 驗證（`P1-2`）**：於 **Systems Manager → Run Command** 選擇 `AWS-RunShellScript` 對 `bbq-web-ec2` 遠端執行 `systemctl status bbq-web` 驗證無 SSH 批次維運。

### 步驟 6：部署挑戰項 LINE Webhook（VPC 外部 Lambda + API Gateway + DynamoDB）
1. 建立 **DynamoDB** 資料表 `bbq_line_chat_sessions`（Partition key: `line_user_id` String、Sort key: `created_at` String、On-demand）。
2. 建立 **Lambda** 函數 `bbq-line-webhook`（Python 3.11、**不掛進 VPC**），上傳 [`lambda/line_webhook.py`](lambda/line_webhook.py)，設定環境變數 `FLASK_API_BASE_URL`、`INTERNAL_API_KEY`、`LINE_CHANNEL_ACCESS_TOKEN`、`LINE_CHANNEL_SECRET`、`BEDROCK_MODEL_ID`、`DYNAMODB_CHAT_TABLE`。
3. 建立 **API Gateway (HTTP API)** 路由 `POST /webhook` 指向 Lambda，將產生的 HTTPS Invoke URL 貼入 LINE Developers Console Webhook URL 並 Verify。

---

## 5. 期末資源清理步驟（避免持續計費）

Demo 與專題發表完成後，請依序刪除以下資源，並於 Billing Dashboard 確認帳單與各服務清單皆已清空：

1. **刪除 Serverless 與 Webhook 資源**：
   - 刪除 **API Gateway** HTTP API (`bbq-line-webhook`)。
   - 刪除 **AWS Lambda** 函數 `bbq-line-webhook` 及其對應的 IAM Execution Role。
   - 刪除 **Amazon DynamoDB** 資料表 `bbq_line_chat_sessions`。
2. **終止運算與網路公有 IP**：
   - 至 **EC2 → Instances** 選取 `bbq-web-ec2` → **Terminate instance**（確認無殘留 Elastic IP 或 EBS Volume）。
3. **刪除 Private Subnet 資料庫**：
   - 至 **Amazon RDS → Databases** 刪除 `bbq-scheduler-db`（取消勾選 Create final snapshot，避免產生快照儲存費）。
   - 待 RDS 刪除完成後，刪除 **DB Subnet Group** `bbq-db-subnet-group`。
4. **清理設定與網路邊界**：
   - 至 **Systems Manager → Parameter Store** 刪除 `/bbq-scheduler/prod/*` 所有參數。
   - 至 **VPC → Your VPCs** 刪除 `bbq-vpc`（連同 Subnets、IGW、Route Tables、Security Groups 一併移除）。
   - 至 **CloudWatch → Log groups** 刪除 EC2 與 Lambda 產生的日誌群組。
   - 至 **IAM → Roles** 刪除 `bbq-ec2-role`。
