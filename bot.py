import os
import json
import time
import threading
import traceback
import requests
import vk_api
import vk_api.utils
import re
from datetime import datetime, timedelta

BOT_VERSION = "2.5"
TOKEN = os.getenv("VK_TOKEN", "")              # токен из переменных окружения
GROUP_ID = int(os.getenv("VK_GROUP_ID", "0"))  # id группы бота — для лонгполла (кнопки)

# --- Команды ---
MANUAL_TIMER_RE = r"^\s*через\s+(\d+)\s*(секунд[аы]?|сек|с|минут[аы]?|мин|м)?\s*$"
UNDERWATER_RE = r"\bподводное\s+плавание\b"     # поиск по
