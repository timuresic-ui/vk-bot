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

BOT_VERSION = "3.1"
TOKEN = os.getenv("VK_TOKEN", "")              # токен из переменных окружения
GROUP_ID = int(os.getenv("VK_GROUP_ID", "0"))  # id группы бота — для лонгполла (кнопки)

# --- Клановая линия ---
PHRASE = r"\bваш\s+клан\b"                     # поиск по тексту
EXACT_PHRASE = r"^\s*про\s*$"                  # команда "про" — только точное совпадение
CHANGE_TIME_PHRASE = r"^\s*изменить\s+время\s+(\d+)\s*$"
PING_TEXT = "пуньк"
REPLY_TEXT = "Клан найден! Ответ через {m} мин. {s} сек."
IDLE_TIMEOUT = 600                             # 10 минут тишины после кланового триггера
IDLE_TEXT = "Где атаки? Я уже красный"
GORILLA_MARK = "@gorillabot"                   # признак, что Gorilla отвечает на команду атаки
ATTACK_WORD = "атака"                          # что ищем в командах, когда ищем заказчика

# --- Линия таймеров ---
MANUAL_TIMER_RE = r"^\s*через\s+(\d+)\s*(секунд[аы]?|сек|с|минут[аы]?|мин|м)?\s*$"
UNDERWATER_RE = r"\bподводное\s+плавание\b"    # поиск по тексту
RACE_RE = r"^\s*гонка\s*[!.,?]*\s*$"           # "гонка" — только отдельным словом
BONUS_RE = r"следующий\s+бонус\s+через\s+(\d+)\s*(?:ч|час[а-яё]*)?"   # поиск по тексту
TIMER_PHRASE = r"^\s*таймер\s*$"               # команда "таймер" — только точное совпадение
LOG_PHRASE = r"^\s*лог\s*$"                    # команда "лог" — только точное совпадение
DELETE_RE = r"^\s*удалить\s+таймер\s+(\d+)\s*$"   # "удалить таймер 2" — только точное совпадение

BONUS_WORD = "бонус"               # кого ищем в истории для уведомления о бонусе
UNDERWATER_SECONDS = 600           # подводное плавание: 10 минут
RACE_SECONDS = 600                 # гонка: 10 минут
MIN_SECONDS = 10                   # нижняя граница таймеров
MAX_SECONDS = 86400                # верхняя граница таймеров: сутки
MIN_HOURS = 1                      # нижняя граница бонуса
MAX_HOURS = 168                    # верхняя граница бонуса: неделя
HIST_COUNT = 50                    # сколько последних сообщений смотрим при поиске авторов
SCAN_INTERVAL = 2                  # период опроса бесед, сек

# финальное сообщение по каждому типу (одно уведомление, когда время вышло).
# "ваш клан" формируется отдельно — в нём текст зависит от текущего TIMEOUT_SECONDS
FINAL_TEXTS = {
    "про": "Клан найден! Ответ через {m} мин. {s} сек.",
    "вручную": "Время вышло!",
    "подводное плавание": "Подводное плавание — время вышло, всплывай!",
    "гонка": "Гонка — время вышло!",
    "бонус": "Бонус доступен!",
}

trigger = re.compile(PHRASE, re.IGNORECASE)
exact_trigger = re.compile(EXACT_PHRASE, re.IGNORECASE)
change_time_trigger = re.compile(CHANGE_TIME_PHRASE, re.IGNORECASE)
manual_trigger = re.compile(MANUAL_TIMER_RE, re.IGNORECASE)
underwater_trigger = re.compile(UNDERWATER_RE, re.IGNORECASE)
race_trigger = re.compile(RACE_RE, re.IGNORECASE)
bonus_trigger = re.compile(BONUS_RE, re.IGNORECASE)
timer_trigger = re.compile(TIMER_PHRASE, re.IGNORECASE)
log_trigger = re.compile(LOG_PHRASE, re.IGNORECASE)
delete_trigger = re.compile(DELETE_RE, re.IGNORECASE)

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

# --- Хранение кланового таймера между перезапусками ---
DATA_DIR = os.getenv("DATA_DIR", "/app/data")
SETTINGS_FILE = os.path.join(DATA_DIR, "timer_settings.json")

def load_timeout():
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            value = int(json.load(f).get("timeout_seconds", 410))
            if MIN_SECONDS <= value <= MAX_SECONDS:
                return value
    except (FileNotFoundError, ValueError, OSError, json.JSONDecodeError):
        pass
    return 410

def save_timeout(value):
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
            json.dump({"timeout_seconds": value}, f)
        return True
    except OSError as e:
        log(f"Не удалось сохранить настройку таймера: {e}")
        return False

TIMEOUT_SECONDS = load_timeout()   # клановый таймер: 6 мин 50 сек по умолчанию

vk_session = vk_api.VkApi(token=TOKEN)
vk = vk_session.get_api()

# таймер — словарь: peer_id, user_id (кого упомянуть; None — без упоминания), send_time, reason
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
# (время последнего кланового триггера, чат) — для напоминания о тишине
last_trigger = None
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
    """Ставим таймер. Возвращает время срабатывания."""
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

def find_word_author(ordered, trigger_index, word):
    """Ищем последнего, кто до команды писал слово word (только люди)."""
    earlier = ordered[:trigger_index]
    for msg in reversed(earlier):
        from_id = msg.get("from_id")
        if from_id is None or from_id <= 0:
            continue
        if word in msg.get("text", "").lower():
            return from_id
    # не нашли
    return None

def find_commander(ordered, trigger_index, fallback_id):
    """Ищем автора команды атаки: идём назад по истории, пропуская ботов и сообщества."""
    earlier = ordered[:trigger_index]
    # 1. Последнее сообщение от человека со словом «атака»
    who = find_word_author(ordered, trigger_index, ATTACK_WORD)
    if who is not None:
        return who
    # 2. Запасной вариант — последнее сообщение от человека
    for msg in reversed(earlier):
        from_id = msg.get("from_id")
        if from_id is not None and from_id > 0:
            return from_id
    # 3. Совсем ничего не нашли — упоминаем автора триггера
    return fallback_id

def fire(peer_id, mention_id, reason="ваш клан"):
    """Клановый сценарий: отправляем 'пуньк' с кнопкой и ставим таймер."""
    global last_trigger
    try:
        send_message(peer_id, PING_TEXT, keyboard=LOG_KEYBOARD)
        log(f"Отправил '{PING_TEXT}' (с кнопкой 'Лог') в чат {peer_id}")
    except Exception as e:
        log(f"Не удалось отправить '{PING_TEXT}' в {peer_id}: {e}")
    set_timer(peer_id, mention_id, TIMEOUT_SECONDS, reason)
    last_trigger = (datetime.now(), peer_id)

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
            # сообщения от сообществ: слушаем только "ваш клан" (Gorilla) и бонус
            if from_id < 0:
                if trigger.search(text):
                    pass  # обрабатываем ниже, как клановый
                elif bonus_trigger.search(text):
                    pass  # обрабатываем ниже, как бонус
                else:
                    continue
            is_community = from_id < 0
            is_human = from_id > 0

            if (peer_id, mid) in triggered or old_texts.get(mid) == text:
                continue
            # Сообщение новое или отредактировано
            m_clan = trigger.search(text)
            m_bonus = bonus_trigger.search(text)
            m_uw = underwater_trigger.search(text) if is_human else None
            m_race = race_trigger.search(text) if is_human else None
            m_manual = manual_trigger.match(text) if is_human else None
            m_exact = exact_trigger.match(text) if is_human else None
            m_change = change_time_trigger.match(text) if is_human else None
            m_delete = delete_trigger.match(text) if is_human else None

            if m_clan:
                triggered.add((peer_id, mid))
                if not first_scan:        # при первом скане старьё не пунькаем
                    mention_id = None
                    if is_community:
                        # Gorilla отвечает на команду атаки — ищем, кто команду подал
                        reply = msg.get("reply_message") or {}
                        rid = reply.get("from_id")
                        if rid is not None and rid > 0:
                            mention_id = rid
                            log(f"У Gorilla есть reply — заказчик id{rid}")
                        if mention_id is None:
                            mention_id = find_commander(ordered, idx, None)
                            log(f"Заказчик найден по истории: id{mention_id}")
                    else:
                        # «ваш клан» от человека — упоминаем автора предыдущего сообщения
                        mention_id = None
                        for m in reversed(ordered[:idx]):
                            pf = m.get("from_id")
                            if pf is not None and pf > 0:
                                mention_id = pf
                                break
                        if mention_id is None:
                            mention_id = from_id
                            log(f"Предыдущее сообщение не найдено — упоминаю автора триггера id{from_id}")
                    if mention_id is not None:
                        fire(peer_id, mention_id)
                    else:
                        log(f"В {peer_id} не удалось определить заказчика — таймер не поставлен")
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
            elif m_uw or m_race:
                triggered.add((peer_id, mid))
                if not first_scan:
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
            elif m_exact:
                triggered.add((peer_id, mid))
                if not first_scan:
                    # «про»: упоминаем самого автора команды
                    fire(peer_id, from_id, reason="про")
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
            elif m_delete:
                triggered.add((peer_id, mid))
                if not first_scan:
                    delete_timer(peer_id, int(m_delete.group(1)))
            elif m_change:
                triggered.add((peer_id, mid))
                if not first_scan:
                    change_time(peer_id, int(m_change.group(1)))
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

def change_time(peer_id, seconds):
    """Меняем клановый таймер и сохраняем настройку на диск."""
    global TIMEOUT_SECONDS
    if not (MIN_SECONDS <= seconds <= MAX_SECONDS):
        try:
            send_message(peer_id, f"Время должно быть от {MIN_SECONDS} до {MAX_SECONDS} секунд")
        except Exception as e:
            log(f"Не удалось отправить отказ в {peer_id}: {e}")
        log(f"Отклонено значение {seconds} сек.")
        return
    TIMEOUT_SECONDS = seconds
    saved = save_timeout(seconds)
    if saved:
        text = f"Клановый таймер изменён: теперь ответ придёт через {format_remaining(seconds)}"
    else:
        text = f"Клановый таймер изменён на {format_remaining(seconds)}, но сохранить настройку не удалось — после перезапуска вернётся прежняя"
    try:
        send_message(peer_id, text)
        log(f"Клановый таймер изменён на {seconds} сек. (сохранение: {'да' if saved else 'нет'})")
    except Exception as e:
        log(f"Не удалось отправить подтверждение в {peer_id}: {e}")

def delete_timer(peer_id, number):
    """Удаляем таймер по номеру из списка 'лог' (нумерация та же, что и в списке)."""
    now = datetime.now()
    with state_lock:
        chat_timers = sorted(
            [t for t in pending_replies if t["peer_id"] == peer_id],
            key=lambda t: t["send_time"],
        )
    if not chat_timers:
        try:
            send_message(peer_id, "Таймер не запущен — удалять нечего")
        except Exception as e:
            log(f"Не удалось отправить ответ в {peer_id}: {e}")
        log(f"Удаление таймера {number} в {peer_id}: таймеров нет")
        return
    if not (1 <= number <= len(chat_timers)):
        try:
            send_message(peer_id, f"Нет таймера с номером {number}. Доступны номера 1–{len(chat_timers)} — смотри 'лог'")
        except Exception as e:
            log(f"Не удалось отправить отказ в {peer_id}: {e}")
        log(f"Удаление таймера {number} в {peer_id}: номер вне диапазона")
        return
    target = chat_timers[number - 1]
    with state_lock:
        if target in pending_replies:
            pending_replies.remove(target)
    if target["user_id"]:
        who = get_user_name(target["user_id"])
    else:
        who = "без упоминания"
    left = (target["send_time"] - now).total_seconds()
    try:
        send_message(
            peer_id,
            f"Таймер №{number} удалён: {target['reason']} — {who} — осталось {format_remaining(left)}",
        )
        log(f"Удалён таймер №{number} ({target['reason']}) в {peer_id}")
    except Exception as e:
        log(f"Не удалось отправить подтверждение в {peer_id}: {e}")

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
        if t["reason"] == "ваш клан":
            body = REPLY_TEXT.format(m=TIMEOUT_SECONDS // 60, s=TIMEOUT_SECONDS % 60)
            text = f"[id{t['user_id']}|Привет!] {body}"
        else:
            mention = f"[id{t['user_id']}|Время!] " if t["user_id"] else ""
            body = FINAL_TEXTS[t["reason"]]
            if "{m}" in body:  # на случай формата в 'про'
                body = body.format(m=TIMEOUT_SECONDS // 60, s=TIMEOUT_SECONDS % 60)
            text = f"{mention}{body}"
        try:
            send_message(t["peer_id"], text)
        except Exception as e:
            log(f"Не удалось отправить в {t['peer_id']}: {e}")
        with state_lock:
            if t in pending_replies:
                pending_replies.remove(t)
        log(f"Таймер '{t['reason']}' сработал, ответ отправлен в {t['peer_id']}.")

def check_idle():
    """Если 10 минут после последнего кланового триггера нет нового — напоминаем."""
    global last_trigger
    if last_trigger is None:
        return
    last_time, peer_id = last_trigger
    if datetime.now() - last_time >= timedelta(seconds=IDLE_TIMEOUT):
        try:
            send_message(peer_id, IDLE_TEXT)
            log(f"Отправил напоминание в чат {peer_id} после {IDLE_TIMEOUT // 60} минут тишины")
        except Exception as e:
            log(f"Не удалось отправить напоминание в {peer_id}: {e}")
        last_trigger = None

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
            check_idle()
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
        log(f"Бот {BOT_VERSION} запущен (скан {SCAN_INTERVAL} сек., только беседы, кнопки через Long Poll, клановый таймер {TIMEOUT_SECONDS} сек.). Команды: 'ваш клан', 'про', 'изменить время N', 'через N', 'подводное плавание', 'гонка', 'следующий бонус через N ч.', 'таймер'/'лог', 'удалить таймер N'.")
        listen()
