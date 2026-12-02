# 外燴智慧排班系統 (`bbq-scheduler`)

解決外燴團隊「兼職人員可出班統計分散」、「工作室整裝開車 vs 直達現場集合時間差異」、「主烤／擺盤／開車戰力漏排」以及「人工建單與配班耗時」的全端排班調度系統。

## 1. 功能架構總覽

- **【MVP】員工手機端可出班填報 (`/availability`)**：兼職人員透過手機網頁快速勾選未來可出班日期與時段備註，直接寫入 MySQL `availabilities` 表。
- **【MVP】排班建單、技能比對與雙軌集合指派 (`/`, `/orders/<id>/schedule`)**：
  - 支援設定每筆訂單的「🏢 工作室整裝開車集合時間」與「📍 直達現場集合時間」。
  - 指派人員職務支援 **1 人兼任多職**（主烤手／擺盤手／會開車），並提供即時**缺項軟性提醒**與**同日撞期風險警示**。
- **【MVP】LINE Flex Message 個人化班表推播**：排班完成後透過 LINE Messaging API 推播專屬班表卡片；若為「特殊場次（外縣市／提早集合）」自動附帶二階段確認按鈕。
- **【AI 整合】Amazon Bedrock (`boto3` Converse API) 智慧建單與配班輔助**：
  - **智慧建單 (`parse_order`)**：貼上客人原始詢價訊息，自動抽取結構化訂單欄位。
  - **智慧配班 (`recommend_schedule`)**：遵循「**SQL 先過濾、LLM 後推論**」低成本原則，先由 SQL 篩出當日可出班人員與同日撞期場次，再交由 Bedrock 推薦排班組合，並將每次呼叫的 Input/Output Token 寫入 `ai_usage_logs`。
- **【挑戰項】Serverless LINE Bot 雙向互動 (`lambda/line_webhook.py`)**：由 API Gateway + AWS Lambda 驗證 `X-Line-Signature`、更新特殊場次二階段確認狀態 (`confirm_status`)，並串接 Bedrock 與 DynamoDB 讓員工以自然語言查詢個人班表。

---

## 2. 本機 Docker 啟動方式

1. 開啟 [.env](file:///d:/外燴排班專案/bbq-scheduler/.env)（或複製 [.env.example](file:///d:/外燴排班專案/bbq-scheduler/.env.example)），填入您的真實憑證：
   - **Amazon Bedrock**：設定 `AWS_REGION`、`BEDROCK_MODEL_ID`（如 `amazon.nova-micro-v1:0`）以及 `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`（部署於 AWS EC2 時則直接透過 IAM Role 授權，無須填寫金鑰）。
   - **LINE Messaging API**：填入 `LINE_CHANNEL_ACCESS_TOKEN`。
   - **AWS SSM Parameter Store（選用）**：於 EC2 環境將 `USE_AWS_SSM=true` 開啟，系統將自動透過 `boto3.client('ssm')` 讀取 `/bbq-scheduler/prod/*` 下的機密參數。
2. 啟動容器：
   ```bash
   docker compose up --build -d
   ```
3. 開啟瀏覽器訪問：
   - 排班管理與 AI 建單後台：`http://localhost:5000/`
   - 員工手機端可出班填報頁：`http://localhost:5000/availability`
   - 健康檢查端點：`http://localhost:5000/health`
