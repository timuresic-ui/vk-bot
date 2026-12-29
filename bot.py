import os
import vk_api
import vk_api.utils
import re
import time
from datetime import datetime, timedelta

TOKEN = os.getenv("VK_TOKEN", "")   # токен берём из переменных окружения
PHRASE = r"\bваш\s+клан\b"
TIMEOUT_SECONDS = 295               # 4 минуты 55 секунд = 295 секунд
REPLY_TEXT = "Клан найден! Ответ через {min} мин."

trigger = re.compile(PHRASE, re.IGNORECASE)

vk_session = vk_api.VkApi(token=TOKEN)
vk = vk_session.get_api()

pending_replies = []
processed_ids = set()

def process_messages():
    data = vk.messages.getConversations(count=200)
    for item in data["items"]:
        conv = item.get("conversation", {})
        msg = item.get("last_message") or {}
        # peer_id берём из обоих мест — где он есть
        peer_id = conv.get("peer_id") or msg.get("peer_id")
        if peer_id is None:
            continue
        if msg.get("id") is None or msg["id"] in processed_ids:
            continue
        processed_ids.add(msg["id"])
        # УБРАЛИ проверку msg["peer_id"] != PEER_ID —
        # теперь реагируем в любом чате и в любой личке
        if trigger.search(msg.get("text", "")):
            send_time = datetime.now() + timedelta(seconds=TIMEOUT_SECONDS)
            pending_replies.append((peer_id, msg["from_id"], send_time))
            print(f"Триггер найден в чате {peer_id}. Ответ отправлю в {send_time.strftime('%H:%M:%S')}")

def check_pending():
    now = datetime.now()
    for reply in list(pending_replies):
        peer_id, from_id, send_time = reply
        if now >= send_time:
            try:
                vk.messages.send(
                    peer_id=peer_id,
                    message=f"[id{from_id}|Привет!] {REPLY_TEXT.format(min=TIMEOUT_SECONDS / 60)}",
                    random_id=vk_api.utils.get_random_id(),
                )
            except vk_api.exceptions.VkApiError as e:
                # бота могли выгнать из чата — не даём ошибке уронить остальные ответы
                print(f"Не удалось отправить в {peer_id}: {e}")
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
    print("Бот запущен, жду фразу 'ваш клан' во всех чатах...")
    listen()
