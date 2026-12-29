import os
import re
import time
import logging
import traceback
from datetime import datetime, timedelta

import vk_api
import vk_api.utils
import vk_api.exceptions
from vk_api.bot_longpoll import VkBotLongPoll

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("bot")

TOKEN = os.getenv("VK_TOKEN", "")
raw_group_id = (os.getenv("VK_GROUP_ID", "") or os.getenv("GROUP_ID", "")).strip()
