import html
import logging
import secrets
import sqlite3
import threading
import time
from urllib.parse import quote, urlencode

import telebot
from telebot.apihelper import ApiException
from telebot.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice

from config import ADMIN_IDS, BOT_TOKEN, COOLDOWN, DB_PATH, EMOJI, SUB_PERIOD, SUB_PRICE, SUPPORT

bot = telebot.TeleBot(BOT_TOKEN, threaded=False)

db = sqlite3.connect(DB_PATH)
db.executescript("""
CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, token TEXT UNIQUE, target INTEGER);
CREATE TABLE IF NOT EXISTS links (chat INTEGER, msg INTEGER, peer INTEGER, peer_msg INTEGER,
                                  PRIMARY KEY (chat, msg));
CREATE TABLE IF NOT EXISTS blocks (owner INTEGER, sender INTEGER, PRIMARY KEY (owner, sender));
""")

db.execute("CREATE TABLE IF NOT EXISTS subs (user_id INTEGER PRIMARY KEY, until INTEGER)")

if "revealable" not in [c[1] for c in db.execute("PRAGMA table_info(links)")]:
    with db:
        db.execute("ALTER TABLE links ADD COLUMN revealable INTEGER DEFAULT 0")
        db.execute("ALTER TABLE blocks ADD COLUMN msg INTEGER")
        db.execute("UPDATE users SET target = NULL")

NOTICE = "⚠️ Получатель с платной подпиской сможет увидеть ваше имя, username и ID."
last_sent = {}
CONTENT = ["text", "photo", "video", "voice", "video_note", "audio",
           "document", "sticker", "animation", "location", "contact"]


def render(text):
    text = html.escape(text, quote=False)
    for emoji, emoji_id in EMOJI.items():
        if emoji_id:
            text = text.replace(emoji, f'<tg-emoji emoji-id="{emoji_id}">{emoji}</tg-emoji>')
    return text


def send(chat_id, text, **kwargs):
    return bot.send_message(chat_id, render(text), parse_mode="HTML", **kwargs)


def deliver(target, message, header, **kwargs):
    size = lambda t: len(t.encode("utf-16-le")) // 2
    if message.content_type == "text" and size(header + message.text) + 2 <= 4096:
        return bot.send_message(target, f"{render(header)}\n\n{message.html_text}",
                                parse_mode="HTML", **kwargs)
    if message.content_type in ("photo", "video", "voice", "audio", "document", "animation"):
        caption = message.caption or ""
        if size(header + caption) + 2 <= 1024:
            body = f"\n\n{message.html_caption}" if caption else ""
            return bot.copy_message(target, message.chat.id, message.message_id,
                                    caption=render(header) + body, parse_mode="HTML", **kwargs)
    send(target, header)
    return bot.copy_message(target, message.chat.id, message.message_id, **kwargs)


def button(text, **kwargs):
    for emoji, emoji_id in EMOJI.items():
        if emoji_id and emoji in text:
            text = text.replace(emoji, "").strip()
            kwargs["icon_custom_emoji_id"] = emoji_id
            break
    return InlineKeyboardButton(text, **kwargs)


def keyboard(text, data):
    markup = InlineKeyboardMarkup()
    markup.add(button(text, callback_data=data))
    return markup


def message_keyboard(blocked, revealable):
    markup = keyboard("✅ Разблокировать", "unblock") if blocked else keyboard("🚫 Заблокировать", "block")
    if revealable:
        markup.add(button("👁 Кто это?", callback_data="who"))
    return markup


def is_subscribed(user_id):
    row = db.execute("SELECT until FROM subs WHERE user_id = ?", (user_id,)).fetchone()
    return bool(row) and row[0] > time.time()


def offer_subscription(user_id):
    link = bot.create_invoice_link(
        title="Кто мне пишет",
        description="Видеть отправителей сообщений, 30 дней с автопродлением",
        payload="sub",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice("Подписка", SUB_PRICE)],
        subscription_period=SUB_PERIOD,
    )
    markup = InlineKeyboardMarkup()
    markup.add(button(f"Подписаться за {SUB_PRICE} ⭐", url=link))
    send(user_id, "Подписка открывает имя отправителя. Списывается каждые 30 дней, "
                              "отменить можно в настройках Telegram.", reply_markup=markup)


def get_token(user_id: int) -> str:
    with db:
        db.execute("INSERT OR IGNORE INTO users (id, token) VALUES (?, ?)",
                   (user_id, secrets.token_urlsafe(8)))
    return db.execute("SELECT token FROM users WHERE id = ?", (user_id,)).fetchone()[0]


def set_target(user_id: int, target) -> None:
    with db:
        db.execute("UPDATE users SET target = ? WHERE id = ?", (target, user_id))


def private(message):
    return message.chat.type == "private"


db.executescript("""
CREATE TABLE IF NOT EXISTS bans (user_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS names (user_id INTEGER PRIMARY KEY, username TEXT);
CREATE TABLE IF NOT EXISTS charges (user_id INTEGER PRIMARY KEY, charge_id TEXT);
""")
admin_state = {}
PROMPTS = {
    "promo": "Отправьте: КОД ДНИ АКТИВАЦИИ. Пример: ANONIK2027 7 100\n"
             "Вместо кода можно поставить - (бот придумает сам).",
    "delpromo": "Отправьте промокод, который удалить.",
    "broadcast": "Отправьте сообщение для рассылки (текст, фото, видео и т. д.).",
    "ban": "Отправьте ID или @username, кого забанить.",
    "unban": "Отправьте ID или @username, кого разбанить.",
    "give": "Отправьте ID или @username и число дней. Пример: @ivan 30",
    "revoke": "Отправьте ID или @username, у кого забрать подписку.",
}


def is_banned(user_id):
    return bool(db.execute("SELECT 1 FROM bans WHERE user_id = ?", (user_id,)).fetchone())


def remember(user):
    with db:
        db.execute("INSERT OR REPLACE INTO names VALUES (?, ?)", (user.id, (user.username or "").lower()))


def find_user(value):
    if value.isdecimal():
        return int(value)
    row = db.execute("SELECT user_id FROM names WHERE username = ?",
                     (value.lstrip("@").lower(),)).fetchone()
    return row[0] if row else None


def cancel_renewal(user_id):
    row = db.execute("SELECT charge_id FROM charges WHERE user_id = ?", (user_id,)).fetchone()
    if row:
        try:
            bot.edit_user_star_subscription(user_id, row[0], is_canceled=True)
        except ApiException:
            logging.warning("Не удалось отменить автопродление для %s", user_id)


@bot.message_handler(content_types=CONTENT, func=lambda m: private(m) and is_banned(m.from_user.id))
def banned_message(message):
    send(message.chat.id, f"Вы заблокированы администратором. Вопросы по оплате: {SUPPORT}")


@bot.callback_query_handler(func=lambda call: is_banned(call.from_user.id))
def banned_callback(call):
    bot.answer_callback_query(call.id, "Вы заблокированы администратором.")


@bot.message_handler(commands=["id"], func=private)
def show_id(message):
    send(message.chat.id, f"Ваш ID: {message.from_user.id}")


@bot.message_handler(commands=["admin"], func=lambda m: private(m) and m.from_user.id in ADMIN_IDS)
def admin_panel(message):
    admin_state.pop(message.from_user.id, None)
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(*[button(text, callback_data=f"adm:{action}") for text, action in [
        ("🔨 Забанить", "ban"), ("♻️ Разбанить", "unban"),
        ("⭐ Выдать подписку", "give"), ("❌ Забрать подписку", "revoke"),
        ("📊 Статистика", "stats"), ("📢 Рассылка", "broadcast"),
        ("🎟 Создать промокод", "promo"), ("📋 Промокоды", "promos"), ("❌ Удалить промокод", "delpromo")]])
    send(message.chat.id, "Админ-панель", reply_markup=markup)


@bot.callback_query_handler(func=lambda call: call.data.startswith("adm:"))
def admin_button(call):
    admin = call.from_user.id
    if admin not in ADMIN_IDS:
        bot.answer_callback_query(call.id, "Нет доступа")
        return
    bot.answer_callback_query(call.id)
    action = call.data[4:]
    if action == "stats":
        count = lambda sql, *args: db.execute(sql, args).fetchone()[0]
        send(admin, f"Пользователей: {count('SELECT COUNT(*) FROM users')}\n"
                                f"Подписок: {count('SELECT COUNT(*) FROM subs WHERE until > ?', time.time())}\n"
                                f"Забанено: {count('SELECT COUNT(*) FROM bans')}")
    elif action == "promos":
        rows = db.execute("SELECT p.code, p.days, p.uses, COUNT(u.user_id) FROM promos p "
                          "LEFT JOIN promo_uses u ON u.code = p.code GROUP BY p.code "
                          "ORDER BY p.rowid DESC LIMIT 30").fetchall()
        lines = [f"{code}: {days} дн., использовано {used} из {uses}" for code, days, uses, used in rows]
        send(admin, "\n".join(lines) or "Промокодов нет.")
    else:
        admin_state[admin] = action
        send(admin, PROMPTS[action] + "\nОтмена: /cancel")


pending_broadcast = {}


def waiting_broadcast(message):
    admin = message.from_user.id
    if not private(message) or admin not in ADMIN_IDS or admin_state.get(admin) != "broadcast":
        return False
    if message.text and message.text.startswith("/"):
        admin_state.pop(admin)
        return False
    return True


@bot.message_handler(content_types=CONTENT, func=waiting_broadcast)
def broadcast_preview(message):
    admin = message.from_user.id
    admin_state.pop(admin)
    pending_broadcast[admin] = message.message_id
    total = db.execute("SELECT COUNT(*) FROM users WHERE id NOT IN (SELECT user_id FROM bans)").fetchone()[0]
    markup = InlineKeyboardMarkup()
    markup.add(button("✅ Отправить", callback_data=f"bc:{message.message_id}"),
               button("❌ Отмена", callback_data="bc:no"))
    bot.copy_message(admin, admin, message.message_id)
    send(admin, f"Отправить это сообщение? Получателей: {total}", reply_markup=markup)


def run_broadcast(admin, message_id, user_ids):
    ok = failed = 0
    for user_id in user_ids:
        for attempt in range(3):
            try:
                bot.copy_message(user_id, admin, message_id)
                ok += 1
                break
            except ApiException as error:
                if getattr(error, "error_code", None) == 429 and attempt < 2:
                    time.sleep(error.result_json.get("parameters", {}).get("retry_after", 5))
                else:
                    failed += 1
                    break
            except Exception:
                logging.exception("Ошибка рассылки")
                failed += 1
                break
        time.sleep(0.05)
    send(admin, f"📢 Рассылка завершена. Доставлено: {ok}, не доставлено: {failed}")


@bot.callback_query_handler(func=lambda call: call.data.startswith("bc:"))
def broadcast_confirm(call):
    admin = call.from_user.id
    if admin not in ADMIN_IDS:
        bot.answer_callback_query(call.id, "Нет доступа")
        return
    value = call.data[3:]
    if value == "no":
        pending_broadcast.pop(admin, None)
        bot.answer_callback_query(call.id, "Рассылка отменена")
    elif str(pending_broadcast.get(admin)) != value:
        bot.answer_callback_query(call.id, "Уже отправлено или устарело")
    else:
        message_id = pending_broadcast.pop(admin)
        user_ids = [r[0] for r in db.execute(
            "SELECT id FROM users WHERE id NOT IN (SELECT user_id FROM bans)")]
        bot.answer_callback_query(call.id, "Рассылка запущена")
        threading.Thread(target=run_broadcast, args=(admin, message_id, user_ids), daemon=True).start()
    bot.edit_message_reply_markup(admin, call.message.message_id, reply_markup=None)


db.executescript("""
CREATE TABLE IF NOT EXISTS promos (code TEXT PRIMARY KEY, days INTEGER, uses INTEGER);
CREATE TABLE IF NOT EXISTS promo_uses (code TEXT, user_id INTEGER, PRIMARY KEY (code, user_id));
""")


def create_promo(admin, parts):
    valid = (len(parts) == 3 and parts[1].isdecimal() and parts[2].isdecimal()
             and 0 < int(parts[1]) <= 3650 and 0 < int(parts[2]) <= 1000000
             and (parts[0] == "-" or 4 <= len(parts[0]) <= 32))
    if not valid:
        send(admin, "Неверный формат (код от 4 до 32 символов). " + PROMPTS["promo"])
        return
    code = secrets.token_hex(4).upper() if parts[0] == "-" else parts[0].upper()
    try:
        with db:
            db.execute("INSERT INTO promos VALUES (?, ?, ?)", (code, int(parts[1]), int(parts[2])))
    except sqlite3.IntegrityError:
        send(admin, "Такой код уже есть, введите другой.")
        return
    admin_state.pop(admin)
    send(admin, f"✅ Промокод: {code}\nДней: {parts[1]}, активаций: {parts[2]}")


def waiting_admin_input(message):
    admin = message.from_user.id
    if not private(message) or admin not in ADMIN_IDS or admin not in admin_state:
        return False
    if message.text.startswith("/"):
        admin_state.pop(admin)
        return False
    return True


@bot.message_handler(content_types=["text"], func=waiting_admin_input)
def admin_input(message):
    admin = message.from_user.id
    action = admin_state[admin]
    parts = message.text.split()
    if action == "promo":
        create_promo(admin, parts)
        return
    if action == "delpromo":
        admin_state.pop(admin)
        code = message.text.strip().upper()
        with db:
            found = db.execute("DELETE FROM promos WHERE code = ?", (code,)).rowcount
        send(admin, "✅ Удалён." if found else "Такого промокода нет.")
        return
    user_id = find_user(parts[0]) if parts else None
    days = None
    if action == "give" and len(parts) == 2 and parts[1].isdecimal():
        days = int(parts[1])
    if user_id is None or (action == "give" and not (days and days <= 3650)):
        send(admin, "Не понял или пользователь не найден. " + PROMPTS[action])
        return
    if action == "ban" and user_id in ADMIN_IDS:
        send(admin, "Админа забанить нельзя.")
        return

    admin_state.pop(admin)
    if action in ("ban", "revoke"):
        cancel_renewal(user_id)
    with db:
        if action == "ban":
            db.execute("INSERT OR IGNORE INTO bans VALUES (?)", (user_id,))
        elif action == "unban":
            db.execute("DELETE FROM bans WHERE user_id = ?", (user_id,))
        elif action == "revoke":
            db.execute("DELETE FROM subs WHERE user_id = ?", (user_id,))
        else:
            row = db.execute("SELECT until FROM subs WHERE user_id = ?", (user_id,)).fetchone()
            until = int(max(time.time(), row[0] if row else 0)) + days * 86400
            db.execute("INSERT OR REPLACE INTO subs VALUES (?, ?)", (user_id, until))
    send(admin, "✅ Готово.")


@bot.message_handler(commands=["emoji"], func=lambda m: private(m) and m.from_user.id in ADMIN_IDS)
def emoji_ids(message):
    raw = message.text.encode("utf-16-le")
    lines = []
    for e in message.entities or []:
        if e.type == "custom_emoji":
            char = raw[e.offset * 2:(e.offset + e.length) * 2].decode("utf-16-le")
            lines.append(f'"{char}": "{e.custom_emoji_id}",')
    bot.send_message(message.chat.id, "\n".join(lines) or "Напишите /emoji и добавьте премиум-эмодзи.")


@bot.message_handler(commands=["start"], func=private)
def start(message):
    user_id = message.from_user.id
    token = get_token(user_id)
    remember(message.from_user)
    set_target(user_id, None)
    args = telebot.util.extract_arguments(message.text)

    if args:
        row = db.execute("SELECT id FROM users WHERE token = ?", (args,)).fetchone()
        if not row or is_banned(row[0]):
            send(user_id, "Ссылка недействительна.")
        elif row[0] == user_id:
            send(user_id, "Это ваша ссылка. Отправьте её друзьям.")
        else:
            set_target(user_id, row[0])
            send(user_id, "✍️ Напишите анонимное сообщение (текст, фото, голосовое и т. д.).\n"
                                      f"{NOTICE}\nОтмена: /cancel")
        return

    link = f"https://t.me/{bot.user.username}?start={token}"
    markup = InlineKeyboardMarkup()
    markup.add(button("📋 Скопировать ссылку", copy_text=CopyTextButton(text=link)))
    share = urlencode({"url": link, "text": "Напиши мне анонимное сообщение"}, quote_via=quote)
    markup.add(button("📤 Отправить друзьям", url=f"https://t.me/share/url?{share}"))
    markup.add(button("➕ Добавить бота в чат", url=f"https://t.me/{bot.user.username}?startgroup=true"))
    send(user_id, f"Ваша ссылка для анонимных сообщений:\n{link}\n\n"
                  "Чтобы ответить, используйте «Ответить» на полученном сообщении.",
         reply_markup=markup)


def group_greeting(chat_id):
    markup = InlineKeyboardMarkup()
    markup.add(button("📩 Получить свою ссылку", url=f"https://t.me/{bot.user.username}?start"))
    send(chat_id, "Привет! Здесь можно получить личную ссылку для анонимных сообщений.",
         reply_markup=markup)


@bot.message_handler(content_types=["new_chat_members"])
def added_to_chat(message):
    if any(user.id == bot.user.id for user in message.new_chat_members):
        group_greeting(message.chat.id)


@bot.message_handler(commands=["start"], func=lambda m: not private(m))
def start_in_group(message):
    if not telebot.util.extract_arguments(message.text):
        group_greeting(message.chat.id)


@bot.message_handler(commands=["cancel"], func=private)
def cancel(message):
    set_target(message.from_user.id, None)
    send(message.chat.id, "Отменено.")


@bot.message_handler(commands=["subscribe"], func=private)
def subscribe(message):
    if is_subscribed(message.from_user.id):
        send(message.chat.id, "Подписка уже активна.")
    else:
        offer_subscription(message.from_user.id)


@bot.message_handler(commands=["paysupport", "terms"], func=private)
def support(message):
    send(message.chat.id, f"Подписка стоит {SUB_PRICE} ⭐ за 30 дней и показывает отправителей "
                                      f"сообщений с кнопкой «Кто это?». Вопросы и возвраты: {SUPPORT}")


@bot.message_handler(commands=["blocked"], func=private)
def blocked_list(message):
    user_id = message.from_user.id
    rows = db.execute("SELECT rowid, msg FROM blocks WHERE owner = ? LIMIT 20", (user_id,)).fetchall()
    if not rows:
        send(user_id, "Заблокированных нет.")
    for number, (rowid, msg) in enumerate(rows, 1):
        send(user_id, f"Заблокированный отправитель {number}",
                         reply_to_message_id=msg, allow_sending_without_reply=True,
                         reply_markup=keyboard("✅ Разблокировать", f"unblockid:{rowid}"))


@bot.pre_checkout_query_handler(func=lambda query: True)
def pre_checkout(query):
    ok = (query.invoice_payload == "sub" and query.currency == "XTR"
          and not is_banned(query.from_user.id))
    bot.answer_pre_checkout_query(query.id, ok=ok, error_message=None if ok else "Оплата недоступна.")


@bot.message_handler(content_types=["successful_payment"])
def paid(message):
    payment = message.successful_payment
    until = getattr(payment, "subscription_expiration_date", None) or int(time.time()) + SUB_PERIOD
    row = db.execute("SELECT until FROM subs WHERE user_id = ?", (message.from_user.id,)).fetchone()
    until = max(until, row[0] if row else 0)
    with db:
        db.execute("INSERT OR REPLACE INTO subs VALUES (?, ?)", (message.from_user.id, until))
        db.execute("INSERT OR REPLACE INTO charges VALUES (?, ?)",
                   (message.from_user.id, payment.telegram_payment_charge_id))
    send(message.chat.id, "✅ Подписка активна. Нажмите «Кто это?» под сообщением.")


def find_promo(message):
    if not private(message) or message.reply_to_message:
        return None
    return db.execute("SELECT code, days, uses FROM promos WHERE code = ?",
                      (message.text.strip().upper(),)).fetchone()


@bot.message_handler(content_types=["text"], func=lambda m: find_promo(m) is not None)
def use_promo(message):
    user_id = message.from_user.id
    code, days, uses = find_promo(message)
    get_token(user_id)
    remember(message.from_user)
    if db.execute("SELECT 1 FROM promo_uses WHERE code = ? AND user_id = ?", (code, user_id)).fetchone():
        send(user_id, "Вы уже использовали этот промокод.")
        return
    if db.execute("SELECT COUNT(*) FROM promo_uses WHERE code = ?", (code,)).fetchone()[0] >= uses:
        send(user_id, "Промокод закончился.")
        return
    row = db.execute("SELECT until FROM subs WHERE user_id = ?", (user_id,)).fetchone()
    until = int(max(time.time(), row[0] if row else 0)) + days * 86400
    with db:
        db.execute("INSERT INTO promo_uses VALUES (?, ?)", (code, user_id))
        db.execute("INSERT OR REPLACE INTO subs VALUES (?, ?)", (user_id, until))
    send(user_id, f"✅ Промокод активирован: +{days} дн. подписки.")


@bot.message_handler(content_types=CONTENT, func=private)
def relay(message):
    user_id = message.from_user.id
    get_token(user_id)
    remember(message.from_user)
    reply_to = None

    if message.reply_to_message:
        reply_to = db.execute("SELECT peer, peer_msg, revealable FROM links WHERE chat = ? AND msg = ?",
                              (user_id, message.reply_to_message.message_id)).fetchone()

    if reply_to:
        target, target_msg, revealable = reply_to
        header = f"💬 Ответ на ваше сообщение:\n{NOTICE}"
    else:
        target = db.execute("SELECT target FROM users WHERE id = ?", (user_id,)).fetchone()[0]
        target_msg = None
        revealable = 1
        header = "📩 У тебя новое сообщение:"

    if not target:
        send(user_id, "Откройте чью-то ссылку или ответьте на сообщение. Ваша ссылка: /start")
        return

    if is_banned(target):
        send(user_id, "Этот получатель недоступен.")
        return

    if time.monotonic() - last_sent.get(user_id, 0) < COOLDOWN:
        send(user_id, "Слишком часто. Подождите пару секунд.")
        return
    last_sent[user_id] = time.monotonic()

    if not db.execute("SELECT 1 FROM blocks WHERE owner = ? AND sender = ?",
                      (target, user_id)).fetchone():
        try:
            sent = deliver(
                target, message, header,
                reply_to_message_id=target_msg,
                allow_sending_without_reply=True,
                reply_markup=message_keyboard(False, revealable),
            )
        except ApiException:
            logging.warning("Не удалось доставить сообщение")
            send(user_id, "Не удалось доставить это сообщение.")
            return
        with db:
            db.execute("INSERT OR REPLACE INTO links VALUES (?, ?, ?, ?, ?)",
                       (target, sent.message_id, user_id, message.message_id, revealable))

    if reply_to:
        send(user_id, "✅ Ответ отправлен.")
    else:
        set_target(user_id, None)
        send(user_id, "✅ Отправлено.",
                             reply_markup=keyboard("Написать ещё", f"more:{get_token(target)}"))


def find_link(call):
    return db.execute("SELECT peer, revealable FROM links WHERE chat = ? AND msg = ?",
                      (call.from_user.id, call.message.message_id)).fetchone()


@bot.callback_query_handler(func=lambda call: call.data in ("block", "unblock"))
def toggle_block(call):
    row = find_link(call)
    if not row:
        bot.answer_callback_query(call.id, "Сообщение не найдено")
        return
    peer, revealable = row
    owner, block = call.from_user.id, call.data == "block"
    with db:
        if block:
            db.execute("INSERT OR IGNORE INTO blocks (owner, sender, msg) VALUES (?, ?, ?)",
                       (owner, peer, call.message.message_id))
        else:
            db.execute("DELETE FROM blocks WHERE owner = ? AND sender = ?", (owner, peer))
    bot.answer_callback_query(call.id, "Заблокирован. Список: /blocked" if block else "Разблокирован")
    try:
        bot.edit_message_reply_markup(owner, call.message.message_id,
                                      reply_markup=message_keyboard(block, revealable))
    except ApiException:
        pass


@bot.callback_query_handler(func=lambda call: call.data.startswith("unblockid:"))
def unblock_from_list(call):
    with db:
        db.execute("DELETE FROM blocks WHERE rowid = ? AND owner = ?",
                   (int(call.data.split(":")[1]), call.from_user.id))
    bot.answer_callback_query(call.id, "Разблокирован")


@bot.callback_query_handler(func=lambda call: call.data == "who")
def who(call):
    row = find_link(call)
    bot.answer_callback_query(call.id)
    if not row or not row[1]:
        return
    if not is_subscribed(call.from_user.id):
        offer_subscription(call.from_user.id)
        return
    url = f"tg://user?id={row[0]}"
    try:
        chat = bot.get_chat(row[0])
        name = " ".join(filter(None, [chat.first_name, chat.last_name]))
        username = f"@{chat.username}" if chat.username else "нет username"
        text = f"👁 {name}\n{username}\nID: {row[0]}"
        if chat.username:
            url = f"https://t.me/{chat.username}"
    except ApiException:
        text = f"👁 ID отправителя: {row[0]}"

    markup = InlineKeyboardMarkup()
    markup.add(button("👤 Открыть профиль", url=url))
    reply = dict(reply_to_message_id=call.message.message_id, allow_sending_without_reply=True)
    try:
        send(call.from_user.id, text, reply_markup=markup, **reply)
    except ApiException:
        send(call.from_user.id, text + "\nСсылка на профиль закрыта настройками приватности.", **reply)


@bot.callback_query_handler(func=lambda call: call.data.startswith("more:"))
def more(call):
    row = db.execute("SELECT id FROM users WHERE token = ?", (call.data[5:],)).fetchone()
    if row:
        set_target(call.from_user.id, row[0])
        send(call.from_user.id, f"✍️ Напишите ещё одно сообщение.\n{NOTICE}\nОтмена: /cancel")
    bot.answer_callback_query(call.id)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    bot.infinity_polling()