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
GROUP_ID = int(raw_group_id) if raw_group_id.isdigit() else 0
PHRASE = r"\bваш\s+клан\b"
TIMEOUT_SECONDS = 290                 # 4 мин 50 сек
PING_TEXT = "Пинг"
REPLY_TEXT = "Клан найден! Ответ через {m} мин. {s} сек."
IDLE_TIMEOUT = 600                    # 10 минут тишины
IDLE_TEXT = "Где атаки? Я уже красный"

trigger = re.compile(PHRASE, re.IGNORECASE)

vk_session = vk_api.VkApi(token=TOKEN)
vk = vk_session.get_api()

if GROUP_ID == 0:
    raise SystemExit("Не задан VK_GROUP_ID — добавь переменную окружения с ID группы")

longpoll = VkBotLongPoll(vk_session, GROUP_ID, wait=2)

pending_replies = []
processed_ids = set()
last_trigger = None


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
    from_id = msg["from_id"]
    if from_id < 0:          # сообщения от сообществ и ботов игнорируем
        return
    peer_id = msg["peer_id"]
    msg_id = msg["id"]
    if msg_id in processed_ids:
        return
    processed_ids.add(msg_id)
    if len(processed_ids) > 5000:
        processed_ids.clear()

    text = msg.get("text", "")
    log.info("Входящее от %s в чате %s: %r", from_id, peer_id, text)

    if trigger.search(text):
        try:
            send_message(peer_id, PING_TEXT)
            log.info("Отправил 'Пинг' в чат %s", peer_id)
        except vk_api.exceptions.VkApiError as e:
            log.error("Не удалось отправить 'Пинг' в %s: %s", peer_id, e)
        send_time = datetime.now() + timedelta(seconds=TIMEOUT_SECONDS)
        pending_replies.append((peer_id, from_id, send_time))
        last_trigger = (datetime.now(), peer_id)
        log.info("Триггер найден. Ответ отправлю в %s", send_time.strftime("%H:%M:%S"))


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
                log.info("Отложенный ответ отправлен в чат %s", peer_id)
            except vk_api.exceptions.VkApiError as e:
                log.error("Не удалось отправить в %s: %s", peer_id, e)
            pending_replies.remove(reply)


def check_idle():
    global last_trigger
    if last_trigger is None:
        return
    last_time, peer_id = last_trigger
    if datetime.now() - last_time >= timedelta(seconds=IDLE_TIMEOUT):
        try:
            send_message(peer_id, IDLE_TEXT)
            log.info("Отправил напоминание в чат %s", peer_id)
        except vk_api.exceptions.VkApiError as e:
            log.error("Не удалось отправить напоминание в %s: %s", peer_id, e)
        last_trigger = None


def listen():
    while True:
        try:
            for event in longpoll.check():
                # защита каждого события отдельно: если одно упадёт — остальные дойдут
                try:
                    handle_event(event)
                except Exception:
                    log.error("Ошибка обработки события:")
                    traceback.print_exc()
            try:
                check_pending()
                check_idle()
            except Exception:
                traceback.print_exc()
        except vk_api.exceptions.VkApiError as e:
            log.error("Ошибка VK API: %s — переподключаюсь через 5 сек", e)
            time.sleep(5)
        except Exception:
            log.error("Неизвестная ошибка:")
            traceback.print_exc()
            time.sleep(5)


if __name__ == "__main__":
    log.info("Бот запущен (Long Poll), жду фразу 'ваш клан'")
    listen()
