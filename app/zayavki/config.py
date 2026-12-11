import os
from pathlib import Path

PUBLIC_URL = os.environ.get("PUBLIC_URL", "http://localhost:8000").rstrip("/")
DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql://zayavki:zayavki@db:5432/zayavki")
FILES_DIR = Path(os.environ.get("FILES_DIR", "/data/files"))
ACCESS_TOKEN_TTL = int(os.environ.get("ACCESS_TOKEN_TTL", 3600 * 8))        # 8 часов
REFRESH_TOKEN_TTL = int(os.environ.get("REFRESH_TOKEN_TTL", 3600 * 24 * 60))  # 60 дней
WEB_SESSION_TTL = int(os.environ.get("WEB_SESSION_TTL", 3600 * 24 * 14))
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", 200))
COOKIE_SECURE = PUBLIC_URL.startswith("https://")
