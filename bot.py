import os
import json
import vk_api
import vk_api.utils
import re
import time
from datetime import datetime, timedelta

TOKEN = os.getenv("VK_TOKEN", "")   # токен берём из переменных окружения
PHRASE = r"\bваш\s+клан\b"
EXACT_PHRASE = r"^\s*про\s*$"               # команда "про" — только точное совпадение
TIMER_PHRASE = r"^\s*таймер\s*$"            # команда "таймер" — только точное совпадение
CHANGE_TIME_PHRASE = r"^\s*изменить\s+время\s+(\d+)\s*$"   # "изменить время 300"
PING_TEXT = "пуньк"
REPLY_TEXT = "Клан найден! Ответ через {m} мин. {s} сек."
WARNING_SECONDS = 10                # за сколько секунд до конца таймера предупреждаем
WARNING_TEXT = "Клан атака"
NO_TIMER_TEXT = "Таймер не запущен"
IDLE_TIMEOUT = 600                  # 10 минут тишины = 600 секунд
IDLE_TEXT = "Где атаки? Я уже красный"
HIST_COUNT = 20                     # сколько последних сообщений смотрим в каждой беседе
MIN_SECONDS = 10                    # нижняя граница таймера
MAX_SECONDS = 86400                 # верхняя граница: сутки
DEFAULT_TIMEOUT = 410               # значение по умолчанию: 6 минут 50 секунд

trigger = re.compile(PHRASE, re.IGNORECASE)
exact_trigger = re.compile(EXACT_PHRASE, re.IGNORECASE)
timer_trigger = re.compile(TIMER_PHRASE, re.IGNORECASE)
change_time_trigger = re.compile(CHANGE_TIME_PHRASE, re.IGNORECASE)

# --- Хранение таймера между перезапусками ---
DATA_DIR = os.getenv("DATA_DIR", "/app/data")
SETTINGS_FILE = os.path.join(DATA_DIR, "timer_settings.json")

def load_timeout():
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            value = int(json.load(f).get("timeout_seconds", DEFAULT_TIMEOUT))
            if MIN_SECONDS <= value <= MAX_SECONDS:
                return value
    except (FileNotFoundError, ValueError, OSError, json.JSONDecodeError):
        pass
    return DEFAULT_TIMEOUT

def save_timeout(value):
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump({"timeout_seconds": value}, f)
        return True
    except OSError as e:
        print(f"Не удалось сохранить настройку таймера: {e}")
        return False

TIMEOUT_SECONDS = load_timeout()    # 6 минут 50 секунд, пока не изменят командой

vk_session = vk_api.VkApi(token=TOKEN)
vk = vk_session.get_api()

# каждый таймер: [peer_id, from_id, send_time, предупреждение отправлено?]
pending_replies = []
last_trigger = None                 # (время последней команды, чат команды)

# peer_id -> {msg_id: текст} — что бот видел в этой беседе в прошлый скан
seen_texts = {}
# peer_id -> (id последнего сообщения, его текст) — для быстрой проверки «а менялось ли вообще»
last_seen = {}
# (peer_id, msg_id) — сообщения, на которые уже сработали, чтобы не пунькать повторно
triggered = set()

def send_message(peer_id, text):
    vk.messages.send(
        peer_id=peer_id,
        message=text,
        random_id=vk_api.utils.get_random_id(),
    )

def fire(peer_id, from_id):
    """Отправляем 'пуньк' и ставим таймер."""
    global last_trigger
    try:
        send_message(peer_id, PING_TEXT)
        print(f"Отправил '{PING_TEXT}' в чат {peer_id}")
    except vk_api.exceptions.VkApiError as e:
        print(f"Не удалось отправить '{PING_TEXT}' в {peer_id}: {e}")
    send_time = datetime.now() + timedelta(seconds=TIMEOUT_SECONDS)
    pending_replies.append([peer_id, from_id, send_time, False])
    last_trigger = (datetime.now(), peer_id)
    print(f"Триггер найден в чате {peer_id}. Ответ отправлю в {send_time.strftime('%H:%M:%S')} ({TIMEOUT_SECONDS} сек.)")

def format_remaining(seconds_left):
    m, s = divmod(max(0, int(seconds_left)), 60)
    return f"{m} мин. {s} сек."

def process_messages():
    global TIMEOUT_SECONDS
    data = vk.messages.getConversations(count=200)
    for item in data["items"]:
        conv = item.get("conversation", {})
        last_msg = item.get("last_message") or {}
        peer_id = conv.get("peer_id") or last_msg.get("peer_id")
        if peer_id is None:
            continue
        last_id = last_msg.get("id")
        last_text = last_msg.get("text", "")

        # Лезем в историю, только если беседа изменилась: новое сообщение или правка последнего
        prev = last_seen.get(peer_id)
        if prev is not None and prev[0] == last_id and prev[1] == last_text:
            continue

        try:
            hist = vk.messages.getHistory(peer_id=peer_id, count=HIST_COUNT)
        except vk_api.exceptions.VkApiError as e:
            print(f"Не удалось получить историю {peer_id}: {e}")
            continue

        old_texts = seen_texts.get(peer_id, {})
        first_scan = peer_id not in seen_texts

        # Идём от старых к новым, чтобы «пуньк» уходил раньше
        for msg in reversed(hist.get("items", [])):
            mid = msg.get("id")
            if mid is None:
                continue
            text = msg.get("text", "")
            if (peer_id, mid) in triggered:
                continue                      # на это сообщение уже реагировали
            if old_texts.get(mid) == text:
                continue                      # сообщение не менялось — уже видели
            # Сообщение новое или отредактировано
            if trigger.search(text) or exact_trigger.match(text):
                triggered.add((peer_id, mid))
                if not first_scan:            # при первом скане старьё не пунькаем
                    fire(peer_id, msg.get("from_id"))
            elif timer_trigger.match(text) and not first_scan:
                triggered.add((peer_id, mid))
                answer_timer(peer_id)
            else:
                m = change_time_trigger.match(text)
                if m and not first_scan:
                    triggered.add((peer_id, mid))
                    change_time(peer_id, int(m.group(1)))

        # Запоминаем, что видели, и чистим память
        seen_texts[peer_id] = {m.get("id"): m.get("text", "") for m in hist.get("items", [])}
        last_seen[peer_id] = (last_id, last_text)
        if len(triggered) > 5000:
            triggered.clear()
        if len(last_seen) > 300:
            for k in list(last_seen)[:len(last_seen) - 300]:
                last_seen.pop(k, None)
                seen_texts.pop(k, None)

def change_time(peer_id, seconds):
    """Меняем основной таймер и сохраняем настройку на диск."""
    global TIMEOUT_SECONDS
    if not (MIN_SECONDS <= seconds <= MAX_SECONDS):
        try:
            send_message(peer_id, f"Время должно быть от {MIN_SECONDS} до {MAX_SECONDS} секунд")
        except vk_api.exceptions.VkApiError as e:
            print(f"Не удалось отправить отказ в {peer_id}: {e}")
        print(f"Отклонено значение {seconds} сек.")
        return
    TIMEOUT_SECONDS = seconds
    saved = save_timeout(seconds)
    if saved:
        text = f"Таймер изменён: теперь ответ придёт через {format_remaining(seconds)}"
    else:
        text = f"Таймер изменён на {format_remaining(seconds)}, но сохранить настройку не удалось — после перезапуска вернётся прежняя"
    try:
        send_message(peer_id, text)
        print(f"Таймер изменён на {seconds} сек. (сохранение: {'да' if saved else 'нет'})")
    except vk_api.exceptions.VkApiError as e:
        print(f"Не удалось отправить подтверждение в {peer_id}: {e}")

def answer_timer(peer_id):
    """Отвечаем, сколько осталось до ближайшего таймера в этом чате."""
    now = datetime.now()
    chat_timers = [t for t in pending_replies if t[0] == peer_id]
    if not chat_timers:
        try:
            send_message(peer_id, NO_TIMER_TEXT)
            print(f"В {peer_id} нет активных таймеров — ответил об этом")
        except vk_api.exceptions.VkApiError as e:
            print(f"Не удалось отправить ответ на 'таймер' в {peer_id}: {e}")
        return
    # ближайший по времени срабатывания таймер
    nearest = min(chat_timers, key=lambda t: t[2])
    left = (nearest[2] - now).total_seconds()
    text = f"До ответа осталось {format_remaining(left)}"
    try:
        send_message(peer_id, text)
        print(f"Ответил на 'таймер' в {peer_id}: осталось {format_remaining(left)}")
    except vk_api.exceptions.VkApiError as e:
        print(f"Не удалось отправить ответ на 'таймер' в {peer_id}: {e}")

def check_warning():
    """За 10 секунд до конца таймера отправляем предупреждение."""
    now = datetime.now()
    for t in pending_replies:
        peer_id, from_id, send_time, warned = t
        if not warned and now >= send_time - timedelta(seconds=WARNING_SECONDS):
            try:
                send_message(peer_id, WARNING_TEXT)
                print(f"Отправил предупреждение '{WARNING_TEXT}' в чат {peer_id}")
            except vk_api.exceptions.VkApiError as e:
                print(f"Не удалось отправить предупреждение в {peer_id}: {e}")
            t[3] = True   # предупреждение отправлено — больше не повторяем

def check_pending():
    now = datetime.now()
    for t in list(pending_replies):
        peer_id, from_id, send_time, warned = t
        if now >= send_time:
            try:
                send_message(
                    peer_id,
                    f"[id{from_id}|Привет!] {REPLY_TEXT.format(m=TIMEOUT_SECONDS // 60, s=TIMEOUT_SECONDS % 60)}",
                )
            except vk_api.exceptions.VkApiError as e:
                print(f"Не удалось отправить в {peer_id}: {e}")
            pending_replies.remove(t)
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
        last_trigger = None

def listen():
    while True:
        try:
            process_messages()
            check_warning()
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
    print(f"Бот запущен, жду команды 'ваш клан', 'про', 'таймер' или 'изменить время N' (сейчас {TIMEOUT_SECONDS} сек.)...")
    listen()
