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

BOT_VERSION = "2.7"
TOKEN = os.getenv("VK_TOKEN", "")              # токен из переменных окружения
GROUP_ID = int(os.getenv("VK_GROUP_ID", "0"))  # id группы бота — для лонгполла (кнопки)

# --- Команды ---
MANUAL_TIMER_RE = r"^\s*через\s+(\d+)\s*(секунд[аы]?|сек|с|минут[аы]?|мин|м)?\s*$"
UNDERWATER_RE = r"\bподводное\s+плавание\b"     # поиск по тексту
RACE_RE = r"^\s*гонка\s*[!.,?]*\s*$"            # "гонка" — только отдельным словом
BONUS_RE = r"следующий\s+бонус\s+через\s+(\d+)\s*(?:ч|час[а-яё]*)?"   # поиск по тексту
TIMER_PHRASE = r"^\s*таймер\s*$"           # команда "таймер" — только точное совпадение
LOG_PHRASE = r"^\s*лог\s*$"                # команда "лог" — только точное совпадение

BONUS_WORD = "бонус"               # кого ищем в истории для уведомления о бонусе
UNDERWATER_SECONDS = 600           # подводное плавание: 10 минут
RACE_SECONDS = 600                 # гонка: 10 минут
MIN_SECONDS = 10                   # нижняя граница ручного таймера
MAX_SECONDS = 86400                # верхняя граница ручного таймера: сутки
MIN_HOURS = 1                      # нижняя граница бонуса
MAX_HOURS = 168                    # верхняя граница бонуса: неделя
HIST_COUNT = 50                    # сколько последних сообщений смотрим при поиске авторов
SCAN_INTERVAL = 2                  # период опроса бесед, сек

# финальное сообщение по каждому типу (одно уведомление, когда время вышло)
FINAL_TEXTS = {
    "вручную": "Время вышло!",
    "подводное плавание": "Подводное плавание — время вышло, всплывай!",
    "гонка": "Гонка — время вышло!",
    "бонус": "Бонус доступен!",
}

manual_trigger = re.compile(MANUAL_TIMER_RE, re.IGNORECASE)
underwater_trigger = re.compile(UNDERWATER_RE, re.IGNORECASE)
race_trigger = re.compile(RACE_RE, re.IGNORECASE)
bonus_trigger = re.compile(BONUS_RE, re.IGNORECASE)
timer_trigger = re.compile(TIMER_PHRASE, re.IGNORECASE)
log_trigger = re.compile(LOG_PHRASE, re.IGNORECASE)

# --- Кнопка "Лог" ---
LOG_KEYBOARD = json.dumps({
    "inline": True,
    "buttons": [[{
        "action": {
            "type": "callback",
            "label": "Лог",
            "payload": json.dumps({"action": "show_log"}),
        },
        "color": "secondary",
    }]]
})

vk_session = vk_api.VkApi(token=TOKEN)
vk = vk_session.get_api()

# таймер — словарь: peer_id, user_id (кого упомянуть), send_time, reason
pending_replies = []

# peer_id -> {msg_id: текст} — что бот видел в этой беседе в прошлый скан
seen_texts = {}
# peer_id -> (id последнего сообщения, его текст)
last_seen = {}
# (peer_id, msg_id) — сообщения, на которые уже сработали
triggered = set()
# id нажатий кнопок — защита от повторной доставки события
event_seen = set()
# user_id -> "Имя Фамилия" — кэш имён для списка таймеров
user_names = {}
# блокировка на запись общих структур из двух потоков
state_lock = threading.Lock()

def log(msg):
    """Мгновенный вывод в лог: без flush=True контейнер может потерять буфер."""
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)

def send_message(peer_id, text, keyboard=None):
    kwargs = {
        "peer_id": peer_id,
        "message": text,
        "random_id": vk_api.utils.get_random_id(),
    }
    if keyboard:
        kwargs["keyboard"] = keyboard
    vk.messages.send(**kwargs)

def get_user_name(user_id):
    """Имя пользователя по id, с кэшем. При сбое — просто 'id...'.
    Одним запросом забираем сразу всех, кого ещё не знаем."""
    with state_lock:
        if user_id in user_names:
            return user_names[user_id]
        need = [uid for uid in {t["user_id"] for t in pending_replies if t["user_id"]} if uid not in user_names]
        if user_id not in need:
            need.append(user_id)
    try:
        resp = vk.users.get(user_ids=need)
        with state_lock:
            for info in resp:
                user_names[info["id"]] = f"{info['first_name']} {info['last_name']}"
    except Exception as e:
        log(f"Не удалось получить имена ({need}): {e}")
    with state_lock:
        return user_names.get(user_id, f"id{user_id}")

def format_remaining(seconds_left):
    m, s = divmod(max(0, int(seconds_left)), 60)
    return f"{m} мин. {s} сек."

def format_duration(seconds):
    """Короткое имя длительности для подтверждений: '5 мин.' или '90 сек.'."""
    if seconds % 60 == 0:
        return f"{seconds // 60} мин."
    return f"{seconds} сек."

def set_timer(peer_id, user_id, seconds, reason):
    """Ставим таймер. user_id может быть None — тогда в финале упоминания не будет."""
    send_time = datetime.now() + timedelta(seconds=seconds)
    with state_lock:
        pending_replies.append({
            "peer_id": peer_id,
            "user_id": user_id,
            "send_time": send_time,
            "reason": reason,
        })
    log(f"Таймер '{reason}' в чате {peer_id}: упомяну {('id' + str(user_id)) if user_id else 'без упоминания'}, сработает в {send_time.strftime('%H:%M:%S')} ({format_duration(seconds)})")
    return send_time

def find_word_author(ordered, trigger_index, word, exclude_ids=None):
    """Ищем последнего, кто до команды писал слово word. exclude_ids — чьи сообщения игнорировать."""
    if exclude_ids is None:
        exclude_ids = set()
    earlier = ordered[:trigger_index]
    for msg in reversed(earlier):
        from_id = msg.get("from_id")
        if from_id is None or from_id <= 0 or from_id in exclude_ids:
            continue
        if word in msg.get("text", "").lower():
            return from_id
    # не нашли
    return None

def process_messages():
    """Основная логика: скан бесед, разбор новых сообщений. Только беседы, личка игнорируется."""
    data = vk.messages.getConversations(count=200)
    for item in data["items"]:
        conv = item.get("conversation", {})
        last_msg = item.get("last_message") or {}
        peer_id = conv.get("peer_id") or last_msg.get("peer_id")
        if peer_id is None:
            continue
        # только беседы: у лички peer_id = id пользователя (< 2000000000)
        if peer_id < 2000000000:
            continue
        last_id = last_msg.get("id")
        last_text = last_msg.get("text", "")

        # Лезем в историю, только если беседа изменилась: новое сообщение или правка
        prev = last_seen.get(peer_id)
        if prev is not None and prev[0] == last_id and prev[1] == last_text:
            continue

        try:
            hist = vk.messages.getHistory(peer_id=peer_id, count=HIST_COUNT)
        except Exception as e:
            log(f"Не удалось получить историю {peer_id}: {e}")
            continue

        old_texts = seen_texts.get(peer_id, {})
        first_scan = peer_id not in seen_texts

        items = hist.get("items", [])
        ordered = list(reversed(items))   # от старых к новым

        for idx, msg in enumerate(ordered):
            mid = msg.get("id")
            if mid is None:
                continue
            text = msg.get("text", "")
            from_id = msg.get("from_id")
            if from_id is None:
                continue
            # свои сообщения сообщества бота не обрабатываем никогда
            if from_id == -GROUP_ID:
                continue
            # сообщения от сообществ: слушаем только их команды про бонус
            m_bonus = bonus_trigger.search(text) if from_id < 0 else None
            if from_id < 0 and not m_bonus:
                continue

            if (peer_id, mid) in triggered or old_texts.get(mid) == text:
                continue
            # Сообщение новое или отредактировано
            m_uw = underwater_trigger.search(text) if from_id > 0 else None
            m_race = race_trigger.search(text) if from_id > 0 else None
            m_manual = manual_trigger.match(text) if from_id > 0 else None

            if m_uw or m_race:
                triggered.add((peer_id, mid))
                if not first_scan:        # при первом скане старьё не обрабатываем
                    if m_uw:
                        reason = "подводное плавание"
                        seconds = UNDERWATER_SECONDS
                    else:
                        reason = "гонка"
                        seconds = RACE_SECONDS
                    # обе команды уведомляют автора сообщения
                    set_timer(peer_id, from_id, seconds, reason)
                    try:
                        send_message(
                            peer_id,
                            f"{reason.capitalize()}: таймер на {format_duration(seconds)} запущен",
                            keyboard=LOG_KEYBOARD,
                        )
                    except Exception as e:
                        log(f"Не удалось отправить подтверждение в {peer_id}: {e}")
            elif m_bonus:
                triggered.add((peer_id, mid))
                if not first_scan:
                    hours = int(m_bonus.group(1))
                    if not (MIN_HOURS <= hours <= MAX_HOURS):
                        try:
                            send_message(peer_id, f"Бонус: время должно быть от {MIN_HOURS} до {MAX_HOURS} часов")
                        except Exception as e:
                            log(f"Не удалось отправить отказ в {peer_id}: {e}")
                    else:
                        who = find_word_author(ordered, idx, BONUS_WORD)
                        if who is None:
                            log(f"В {peer_id} не нашёл автора 'бонус' в истории — напомню в чат без упоминания")
                        else:
                            log(f"В {peer_id} автор 'бонус' найден по истории: id{who}")
                        set_timer(peer_id, who, hours * 3600, "бонус")
                        try:
                            if who is not None:
                                send_message(
                                    peer_id,
                                    f"Бонус через {hours} ч. — напомню [id{who}|этому игроку]",
                                    keyboard=LOG_KEYBOARD,
                                )
                            else:
                                send_message(
                                    peer_id,
                                    f"Бонус через {hours} ч. — не нашёл, кому напоминать, напомню в чат",
                                    keyboard=LOG_KEYBOARD,
                                )
                        except Exception as e:
                            log(f"Не удалось отправить подтверждение в {peer_id}: {e}")
            elif m_manual:
                triggered.add((peer_id, mid))
                if not first_scan:
                    value = int(m_manual.group(1))
                    unit = m_manual.group(2)
                    # без единицы считаем минутами; 'с...' — секунды, 'м...' — минуты
                    if unit is None or unit.lower().startswith("м"):
                        seconds = value * 60
                    else:
                        seconds = value
                    if not (MIN_SECONDS <= seconds <= MAX_SECONDS):
                        try:
                            send_message(peer_id, f"Время должно быть от {MIN_SECONDS} до {MAX_SECONDS} секунд")
                        except Exception as e:
                            log(f"Не удалось отправить отказ в {peer_id}: {e}")
                        log(f"Отклонено значение {seconds} сек. в {peer_id}")
                    else:
                        set_timer(peer_id, from_id, seconds, "вручную")
                        try:
                            send_message(
                                peer_id,
                                f"Таймер запущен: {format_duration(seconds)}",
                                keyboard=LOG_KEYBOARD,
                            )
                        except Exception as e:
                            log(f"Не удалось отправить подтверждение в {peer_id}: {e}")
            elif timer_trigger.match(text) or log_trigger.match(text):
                if not first_scan:
                    triggered.add((peer_id, mid))
                    answer_timer(peer_id)

        with state_lock:
            seen_texts[peer_id] = {m.get("id"): m.get("text", "") for m in items}
            last_seen[peer_id] = (last_id, last_text)
            if len(triggered) > 5000:
                triggered.clear()
            if len(last_seen) > 300:
                for k in list(last_seen)[:len(last_seen) - 300]:
                    last_seen.pop(k, None)
                    seen_texts.pop(k, None)

def answer_timer(peer_id):
    """Отвечаем списком всех таймеров в этом чате: причина, имя, сколько осталось."""
    now = datetime.now()
    with state_lock:
        chat_timers = [t for t in pending_replies if t["peer_id"] == peer_id]
    if not chat_timers:
        try:
            send_message(peer_id, "Таймер не запущен")
            log(f"В {peer_id} нет активных таймеров — ответил об этом")
        except Exception as e:
            log(f"Не удалось отправить ответ на 'лог' в {peer_id}: {e}")
        return
    # сортируем по времени срабатывания: кто раньше, тот в списке первым
    chat_timers.sort(key=lambda t: t["send_time"])
    lines = []
    for i, t in enumerate(chat_timers, 1):
        if t["user_id"]:
            who = get_user_name(t["user_id"])
        else:
            who = "без упоминания"
        left = (t["send_time"] - now).total_seconds()
        lines.append(f"{i}. {t['reason']} — {who} — осталось {format_remaining(left)}")
    text = "Активные таймеры:\n" + "\n".join(lines)
    try:
        send_message(peer_id, text)
        log(f"Ответил на 'лог' в {peer_id}: таймеров в списке {len(chat_timers)}")
    except Exception as e:
        log(f"Не удалось отправить ответ на 'лог' в {peer_id}: {e}")

def check_pending():
    """Уведомляем ровно один раз, когда время таймера вышло."""
    now = datetime.now()
    with state_lock:
        due = [t for t in pending_replies if now >= t["send_time"]]
    for t in due:
        mention = f"[id{t['user_id']}|Время!] " if t["user_id"] else ""
        try:
            send_message(t["peer_id"], f"{mention}{FINAL_TEXTS[t['reason']]}")
        except Exception as e:
            log(f"Не удалось отправить в {t['peer_id']}: {e}")
        with state_lock:
            if t in pending_replies:
                pending_replies.remove(t)
        log(f"Таймер '{t['reason']}' сработал, ответ отправлен в {t['peer_id']}.")

# --- Long Poll: только для нажатий кнопок ---
class ButtonPoll:
    """Ловим ТОЛЬКО message_event (нажатия кнопок). Сообщения обрабатывает основной цикл."""
    LP_MODE = 2048        # 2048 — события message_event
    VERSION = 3

    def __init__(self, vk_api_obj, group_id):
        self.vk_api_obj = vk_api_obj
        self.group_id = group_id
        self.server = None
        self.key = None
        self.ts = None
        self.wait = 25

    def get_server(self):
        data = self.vk_api_obj.groups.getLongPollServer(group_id=self.group_id)
        self.server = data["server"]
        self.key = data["key"]
        self.ts = data["ts"]
        log("Long Poll сервер получен")

    def check(self):
        if self.server is None:
            self.get_server()
        try:
            resp = requests.get(
                self.server,
                params={
                    "act": "a_check",
                    "key": self.key,
                    "ts": self.ts,
                    "wait": self.wait,
                    "mode": self.LP_MODE,
                    "version": self.VERSION,
                },
                timeout=self.wait + 5,
            ).json()
        except (requests.RequestException, ValueError) as e:
            log(f"Long Poll: сбой запроса ({e}) — переподключаюсь")
            time.sleep(3)
            self.server = None
            return []
        if resp.get("failed"):
            log(f"Long Poll failed: {resp.get('failed')}")
            if resp.get("failed") == 1:
                self.ts = resp.get("ts", self.ts)
            else:
                self.server = None
                time.sleep(1)
            return []
        self.ts = resp.get("ts", self.ts)
        updates = resp.get("updates", [])
        if updates:
            log(f"Long Poll: {len(updates)} событий кнопок")
        return updates

    def run(self):
        while True:
            try:
                for update in self.check():
                    try:
                        self.handle(update)
                    except Exception:
                        log(f"Ошибка обработки события:\n{traceback.format_exc()}")
            except Exception:
                log(f"Ошибка в Long Poll:\n{traceback.format_exc()}")
                self.server = None
                time.sleep(5)

    def handle(self, update):
        if update.get("type") != "message_event":
            return
        obj = update.get("object", {})
        peer_id = obj.get("peer_id")
        event_id = obj.get("event_id")
        payload = obj.get("payload", {})
        if peer_id is None or event_id is None:
            return
        # в личке кнопки не обрабатываем: таймеры там не живут
        if peer_id < 2000000000:
            return
        if event_id in event_seen:
            return
        event_seen.add(event_id)
        if len(event_seen) > 2000:
            event_seen.clear()
        if payload.get("action") == "show_log":
            answer_timer(peer_id)

def button_poll_loop():
    if not GROUP_ID:
        log("Кнопки отключены: не задан VK_GROUP_ID")
        return
    poller = ButtonPoll(vk, GROUP_ID)
    while True:
        try:
            poller.run()
        except Exception:
            log(f"Поток кнопок упал:\n{traceback.format_exc()}")
            time.sleep(5)

def listen():
    # фоновый поток для кнопок
    t = threading.Thread(target=button_poll_loop, daemon=True, name="buttons")
    t.start()
    last_heartbeat = time.time()
    while True:
        try:
            process_messages()
            check_pending()
        except Exception:
            log(f"Ошибка в основном цикле:\n{traceback.format_exc()}")
            time.sleep(5)
        if time.time() - last_heartbeat > 60:
            log(f"Бот работает, таймеров в очереди: {len(pending_replies)}")
            last_heartbeat = time.time()
        time.sleep(SCAN_INTERVAL)

if __name__ == "__main__":
    if not TOKEN:
        log("ОШИБКА: не задан VK_TOKEN")
    else:
        log(f"Бот {BOT_VERSION} запущен (скан {SCAN_INTERVAL} сек., только беседы, кнопки через Long Poll). Команды: 'через N', 'подводное плавание', 'гонка', 'следующий бонус через N ч.' (в том числе от сообществ), 'таймер'/'лог'.")
        listen()
