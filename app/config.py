import logging
import os
import boto3
from botocore.exceptions import BotoCoreError, ClientError
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)


def _load_ssm_parameters(prefix: str, region: str) -> dict:
    """
    從 AWS Systems Manager Parameter Store 讀取加密設定參數。
    於 EC2 環境搭配 IAM Role (ssm:GetParametersByPath / kms:Decrypt) 使用，無須硬編碼金鑰。
    """
    params = {}
    try:
        ssm = boto3.client("ssm", region_name=region)
        paginator = ssm.get_paginator("get_parameters_by_path")
        for page in paginator.paginate(
            Path=prefix,
            Recursive=True,
            WithDecryption=True,
        ):
            for item in page.get("Parameters", []):
                key = item["Name"].split("/")[-1]
                params[key] = item["Value"]
        logger.info("成功從 AWS SSM Parameter Store (%s) 載入 %d 項設定", prefix, len(params))
    except (BotoCoreError, ClientError) as exc:
        logger.error("讀取 AWS SSM Parameter Store 失敗 (%s): %s", prefix, exc)
        raise RuntimeError(f"無法從 AWS SSM Parameter Store 讀取設定: {exc}") from exc
    return params


class Config:
    """統一管理環境變數與 AWS SSM Parameter Store 參數"""

    def __init__(self) -> None:
        self.AWS_REGION = os.getenv("AWS_REGION", "us-east-1").strip()
        self.USE_AWS_SSM = os.getenv("USE_AWS_SSM", "false").lower() in ("true", "1", "yes")
        self.AWS_SSM_PREFIX = os.getenv("AWS_SSM_PREFIX", "/bbq-scheduler/prod").rstrip("/")

        ssm_values = {}
        if self.USE_AWS_SSM:
            ssm_values = _load_ssm_parameters(self.AWS_SSM_PREFIX, self.AWS_REGION)

        def get_setting(key: str, default: str = "") -> str:
            if key in ssm_values and ssm_values[key] != "":
                return str(ssm_values[key]).strip()
            return os.getenv(key, default).strip()

        # Flask 與管理後台安全設定
        self.FLASK_ENV = get_setting("FLASK_ENV", "development")
        self.FLASK_SECRET_KEY = get_setting("FLASK_SECRET_KEY", "bbq-scheduler-secret-key")
        self.APP_PORT = int(get_setting("APP_PORT", "5000"))
        self.ADMIN_USERNAME = get_setting("ADMIN_USERNAME", "admin")
        self.ADMIN_PASSWORD = get_setting("ADMIN_PASSWORD", "")
        self.INTERNAL_API_KEY = get_setting("INTERNAL_API_KEY", "")
        self.BEDROCK_RATE_LIMIT_PER_MIN = int(get_setting("BEDROCK_RATE_LIMIT_PER_MIN", "10"))

        # MySQL 8.0 設定 (Private Subnet MySQL / RDS 或本機 Docker 容器)
        self.DB_HOST = get_setting("DB_HOST", "db")
        self.DB_PORT = int(get_setting("DB_PORT", "3306"))
        self.DB_USER = get_setting("DB_USER", "bbq_user")
        self.DB_PASSWORD = get_setting("DB_PASSWORD", "")
        self.DB_NAME = get_setting("DB_NAME", "bbq_scheduler")

        # Amazon Bedrock 設定
        self.BEDROCK_MODEL_ID = get_setting("BEDROCK_MODEL_ID", "amazon.nova-micro-v1:0")

        # LINE Messaging API 設定
        self.LINE_CHANNEL_ACCESS_TOKEN = get_setting("LINE_CHANNEL_ACCESS_TOKEN", "")
        self.LINE_CHANNEL_SECRET = get_setting("LINE_CHANNEL_SECRET", "")

        # 挑戰項 DynamoDB 表名稱
        self.DYNAMODB_CHAT_TABLE = get_setting("DYNAMODB_CHAT_TABLE", "bbq_line_chat_sessions")


settings = Config()
