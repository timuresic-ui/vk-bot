import os
import vk_api
import vk_api.utils
from vk_api.bot_longpoll import VkBotLongPoll
import re
import time
from datetime import datetime, timedelta

TOKEN = os.getenv("VK_TOKEN", "")
GROUP_ID = int(os.getenv("VK_GROUP_ID", "0"))   # ID твоей группы (только число)
PHRASE = r"\bваш\s+клан\b"
TIMEOUT_SECONDS = 290               # 4 минуты 50 секунд = 290 секунд
PING_TEXT = "Пинг"
REPLY_TEXT = "Клан найден! Ответ через {m} мин. {s} сек."
IDLE_TIMEOUT = 600                  # 10 минут тишины = 600 секунд
IDLE_TEXT = "Где атаки? Я уже красный"

trigger = re.compile(PHRASE, re.IGNORECASE)

vk_session = vk_api.VkApi(token=TOKEN)
vk = vk_session.get_api()

if GROUP_ID == 0:
    raise SystemExit("Не задан VK_GROUP_ID — добавь переменную окружения с ID группы")

longpoll = VkBotLongPoll(vk_session, GROUP_ID, wait=2)

pending_replies = []
processed_ids = set()
last_trigger = None                 # (время последней команды, чат команды)

def send_message(peer_id, text):
    vk.messages.send(
        peer_id=peer_id,
        message=text,
        random_id=vk_api.utils.get_random_id(),
    )

def handle_event(event):
    global last_trigger
    if event.type != "message_new":
        return
    # объект события бывает в двух форматах — обрабатываем оба
    msg = event.object["message"] if isinstance(event.object, dict) else event.object.message
    peer_id = msg["peer_id"]
    msg_id = msg["id"]
    if msg_id in processed_ids:
        return
    processed_ids.add(msg_id)
    if len(processed_ids) > 5000:   # чтобы память не росла бесконечно
        processed_ids.clear()
    text = msg.get("text", "")
    if trigger.search(text):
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
        # 3. Сбрасываем «таймер тишины»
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
                print(f"Не удалось отправить в {peer_id}: {e}")
            pending_replies.remove(reply)
            print("Ответ отправлен.")

def check_idle():
    global last_trigger
    if last_trigger is None:
        return
    last_time, peer_id = last_trigger
    if datetime.now() - last_time >= timedelta(seconds=IDLE_TIMEOUT):
        try:
            send_message(peer_id, IDLE_TEXT)
            print(f"Отправил напоминание в чат {peer_id}")
        except vk_api.exceptions.VkApiError as e:
            print(f"Не удалось отправить напоминание в {peer_id}: {e}")
        last_trigger = None

def listen():
    while True:
        try:
            for event in longpoll.check():
                handle_event(event)
            check_pending()
            check_idle()
        except vk_api.exceptions.VkApiError as e:
            print(f"Ошибка VK API: {e}")
            time.sleep(5)
        except Exception as e:
            print(f"Ошибка: {e}")
            time.sleep(5)

if __name__ == "__main__":
    print("Бот запущен (Long Poll), жду фразу 'ваш клан' во всех чатах...")
    listen()
