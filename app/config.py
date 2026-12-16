import os
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg://postgres:postgres@localhost:5432/tb_monitor",
)
VK_BOT_TOKEN = os.getenv("VK_BOT_TOKEN", "")
VK_API_VERSION = os.getenv("VK_API_VERSION", "5.199")
