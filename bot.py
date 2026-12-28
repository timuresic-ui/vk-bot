import os
import vk_api
import vk_api.utils
import re
import time
from datetime import datetime, timedelta

TOKEN = os.getenv("VK_TOKEN", "")   # токен берём из переменных окружения
PEER_ID = 2000000690                # ID беседы
PHRASE = r"\bваш\s+клан\b"
TIMEOUT_MINUTES = 5
REPLY_TEXT = "Клан найден! Ответ через {min} мин."

trigger = re.compile(PHRASE, re.IGNORECASE)

vk_session = vk_api.VkApi(token=TOKEN)
vk = vk_session.get_api()

pending_replies = []
processed_ids = set()

def process_messages():
    data = vk.messages.getConversations(count=20)
    for item in data["items"]:
        msg = item["last_message"]
        if msg["id"] in processed_ids:
            continue
        processed_ids.add(msg["id"])
        if msg["peer_id"] != PEER_ID:
            continue
        if trigger.search(msg["text"]):
            send_time = datetime.now() + timedelta(minutes=TIMEOUT_MINUTES)
            pending_replies.append((msg["peer_id"], msg["from_id"], send_time))
            print(f"Триггер найден. Ответ отправлю в {send_time.strftime('%H:%M:%S')}")

def check_pending():
    now = datetime.now()
    for reply in list(pending_replies):
        peer_id, from_id, send_time = reply
        if now >= send_time:
            vk.messages.send(
                peer_id=peer_id,
                message=f"[id{from_id}|Привет!] {REPLY_TEXT.format(min=TIMEOUT_MINUTES)}",
                random_id=vk_api.utils.get_random_id(),
            )
            pending_replies.remove(reply)
            print("Ответ отправлен.")

def listen():
    while True:
        try:
            process_messages()
            check_pending()
            time.sleep(2)
        except vk_api.exceptions.VkApiError as e:
            print(f"Ошибка VK API: {e}")
            time.sleep(5)
        except Exception as e:
            print(f"Ошибка: {e}")
            time.sleep(5)

if __name__ == "__main__":
    print("Бот запущен, жду точную фразу 'ваш клан'...")
    listen()
