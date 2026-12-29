import os
import vk_api
import vk_api.utils
import re
import time
from datetime import datetime, timedelta

TOKEN = os.getenv("VK_TOKEN", "")   # токен берём из переменных окружения
PHRASE = r"\bваш\s+клан\b"
TIMEOUT_SECONDS = 290               # 4 минуты 50 секунд = 290 секунд
PING_TEXT = "Пинг"
REPLY_TEXT = "Клан найден! Ответ через {m} мин. {s} сек."
IDLE_TIMEOUT = 600                  # 10 минут тишины = 600 секунд
IDLE_TEXT = "Где атаки? Я уже красный"

trigger = re.compile(PHRASE, re.IGNORECASE)

vk_session = vk_api.VkApi(token=TOKEN)
vk = vk_session.get_api()

pending_replies = []
processed_ids = set()
last_trigger = None                 # (время последней команды, чат команды)

def send_message(peer_id, text):
    vk.messages.send(
        peer_id=peer_id,
        message=text,
        random_id=vk_api.utils.get_random_id(),
    )

def process_messages():
    global last_trigger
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
        # Реагируем в любом чате и в любой личке
        if trigger.search(msg.get("text", "")):
            from_id = msg["from_id"]
            # 1. Сразу отправляем "Пинг"
            try:
                send_message(peer_id, PING_TEXT)
                print(f"Отправил 'Пинг' в чат {peer_id}")
            except vk_api.exceptions.VkApiError as e:
                print(f"Не удалось отправить 'Пинг' в {peer_id}: {e}")
            # 2. Запускаем таймер на отложенный ответ
            send_time = datetime.now() + timedelta(seconds=TIMEOUT_SECONDS)
            pending_replies.append((peer_id, from_id, send_time))
            # 3. Обнуляем «таймер тишины» — команда была, счётчик 10 минут начинается заново
            last_trigger = (datetime.now(), peer_id)
            print(f"Триггер найден в чате {peer_id}. Ответ отправлю в {send_time.strftime('%H:%M:%S')}")

def check_pending():
    now = datetime.now()
    for reply in list(pending_replies):
        peer_id, from_id, send_time = reply
        if now >= send_time:
            try:
                send_message(
                    peer_id,
                    f"[id{from_id}|Привет!] {REPLY_TEXT.format(m=TIMEOUT_SECONDS // 60, s=TIMEOUT_SECONDS % 60)}",
                )
            except vk_api.exceptions.VkApiError as e:
                # бота могли выгнать из чата — не даём ошибке уронить остальные ответы
                print(f"Не удалось отправить в {peer_id}: {e}")
            pending_replies.remove(reply)
            print("Ответ отправлен.")

def check_idle():
    """Если 10 минут после последней команды нет новой — напоминаем."""
    global last_trigger
    if last_trigger is None:
        return
    last_time, peer_id = last_trigger
    if datetime.now() - last_time >= timedelta(seconds=IDLE_TIMEOUT):
        try:
            send_message(peer_id, IDLE_TEXT)
            print(f"Отправил напоминание в чат {peer_id} после {IDLE_TIMEOUT // 60} минут тишины")
        except vk_api.exceptions.VkApiError as e:
            print(f"Не удалось отправить напоминание в {peer_id}: {e}")
        # Пока не придёт новая команда — больше не напоминаем
        last_trigger = None

def listen():
    while True:
        try:
            process_messages()
            check_pending()
            check_idle()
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
