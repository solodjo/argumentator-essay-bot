
import os
import json
import random
import logging
import asyncio
import sqlite3
from pathlib import Path
from datetime import datetime, timezone

from dotenv import load_dotenv
from openai import OpenAI

from telegram import (
    Update,
    ReplyKeyboardMarkup,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    LabeledPrice,
)
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    PreCheckoutQueryHandler,
    ContextTypes,
    filters,
)

# ---------------- НАСТРОЙКИ ----------------

load_dotenv()

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("argumentator")

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID")

client = None
if GROQ_API_KEY:
    client = OpenAI(
        api_key=GROQ_API_KEY,
        base_url="https://api.groq.com/openai/v1",
    )

DATA_FILE = Path(__file__).with_name("library.json")
DB_FILE = Path(__file__).with_name("users.sqlite3")

PRICE_STARS = 25
PAYLOAD = "argumentator_full_access_v1"

# ---------------- БИБЛИОТЕКА ----------------

try:
    with DATA_FILE.open("r", encoding="utf-8") as f:
        LIBRARY = json.load(f)
except FileNotFoundError:
    log.error("Файл library.json не найден")
    LIBRARY = []
except Exception:
    log.exception("Не удалось загрузить библиотеку")
    LIBRARY = []

MENU = ReplyKeyboardMarkup(
    [
        ["📚 Подобрать аргументы", "🔎 Найти произведение"],
        ["📖 Библиотека", "🎲 Случайная тема"],
        ["ℹ️ Помощь"],
    ],
    resize_keyboard=True,
)

INSTRUCTIONS = """
Ты — помощник по подготовке к итоговому сочинению на русском языке.

Отвечай понятно и подробно, как хороший преподаватель литературы.
Подбирай 2-3 литературных аргумента, подходящих к теме.

Для каждого аргумента укажи:
1. Автора и название произведения.
2. Краткий контекст сюжета.
3. Конкретного героя и эпизод.
4. Как эпизод раскрывает предложенную тему.
5. Готовую формулировку аргумента в 3-5 предложениях.
6. Микровывод.

Не выдумывай цитаты, события и героев.
Если не уверен в деталях, предупреди об этом.
Не пиши сочинение целиком, если просят только аргументы.
Отвечай на русском языке.
"""

# ---------------- БАЗА ДАННЫХ ----------------

def db():
    conn = sqlite3.connect(DB_FILE)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS access (
            user_id INTEGER PRIMARY KEY,
            paid_at TEXT NOT NULL,
            charge_id TEXT UNIQUE NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS consents (
            user_id INTEGER PRIMARY KEY,
            accepted_at TEXT NOT NULL
        )
    """)
    conn.commit()
    return conn


def has_access(user_id):
    conn = db()
    try:
        row = conn.execute(
            "SELECT 1 FROM access WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def consented(user_id):
    conn = db()
    try:
        row = conn.execute(
            "SELECT 1 FROM consents WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def save_consent(user_id):
    conn = db()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO consents(user_id, accepted_at) VALUES (?, ?)",
            (user_id, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
    finally:
        conn.close()


def save_payment(user_id, charge_id):
    conn = db()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO access(user_id, paid_at, charge_id) VALUES (?, ?, ?)",
            (
                user_id,
                datetime.now(timezone.utc).isoformat(),
                charge_id,
            ),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------- ПОИСК ПО БИБЛИОТЕКЕ ----------------

def find_in_library(query, limit=4):
    words = {
        w.lower().strip(".,!?;:()")
        for w in query.split()
        if len(w) > 3
    }

    scored = []

    for item in LIBRARY:
        haystack = " ".join([
            item.get("title", ""),
            item.get("author", ""),
            item.get("themes", ""),
            item.get("summary", ""),
            item.get("character", ""),
        ]).lower()

        score = sum(1 for word in words if word in haystack)

        if score:
            scored.append((score, item))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [x[1] for x in scored[:limit]]


def format_library(items):
    if not items:
        return "Точного совпадения в библиотеке пока нет."

    chunks = ["📚 Подходящие произведения:"]

    for i, item in enumerate(items, 1):
        chunks.append(
            f"\n{i}. {item.get('author', 'Автор неизвестен')} — "
            f"«{item.get('title', 'Название неизвестно')}»\n"
            f"Герой/эпизод: {item.get('character', 'Нет данных')}\n"
            f"Сюжет: {item.get('summary', 'Нет данных')}\n"
            f"Темы: {item.get('themes', 'Нет данных')}\n"
            f"Связь с темой: {item.get('link', 'Нет данных')}"
        )

    chunks.append("\nПроверяй детали по тексту произведения.")
    return "\n".join(chunks)


# ---------------- НЕЙРОСЕТЬ ----------------

def ai_answer(topic, library_items, search_mode=False):
    library_context = ""

    if library_items:
        library_context = "\n\nПРОИЗВЕДЕНИЯ ИЗ БИБЛИОТЕКИ:\n"

        for item in library_items:
            library_context += (
                f"- {item.get('author', '')} — "
                f"«{item.get('title', '')}». "
                f"Герой: {item.get('character', '')}. "
                f"Сюжет: {item.get('summary', '')}. "
                f"Связь: {item.get('link', '')}\n"
            )

    if search_mode:
        system_prompt = (
            "Ты помощник по литературе. Подбери 3-5 произведений "
            "для указанной темы итогового сочинения. Укажи автора, "
            "название, подходящего героя и объясни связь с темой. "
            "Не выдумывай произведения и сюжетные события. "
            "Отвечай на русском языке."
        )
    else:
        system_prompt = INSTRUCTIONS

    response = client.chat.completions.create(
        model=GROQ_MODEL,
        messages=[
            {
                "role": "system",
                "content": system_prompt + library_context,
            },
            {
                "role": "user",
                "content": f"Тема итогового сочинения: {topic}",
            },
        ],
        temperature=0.4,
        max_tokens=1800,
    )

    return response.choices[0].message.content.strip()


# ---------------- ОПЛАТА ----------------

def paywall_keyboard():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "📄 Условия доступа",
                callback_data="show_terms",
            )
        ],
        [
            InlineKeyboardButton(
                f"⭐ Оплатить {PRICE_STARS} Stars",
                callback_data="buy_access",
            )
        ],
    ])


async def show_paywall(message):
    await message.reply_text(
        "Привет! Это «Аргументатор» — помощник для подготовки "
        "к итоговому сочинению.\n\n"
        f"Полный доступ открывается после единоразовой оплаты "
        f"{PRICE_STARS} Telegram Stars.\n"
        "После подтверждения платежа доступ останется за твоим аккаунтом.\n\n"
        "Перед оплатой ознакомься с условиями доступа.",
        reply_markup=paywall_keyboard(),
    )


async def send_terms(message):
    terms = (
        "УСЛОВИЯ ДОСТУПА\n\n"
        f"1. Полный доступ предоставляется за единоразовую оплату "
        f"{PRICE_STARS} Telegram Stars.\n"
        "2. После подтверждения платежа доступ закрепляется "
        "за Telegram-аккаунтом покупателя.\n"
        "3. Покупка открывает доступ к подбору аргументов "
        "и библиотеке произведений.\n"
        "4. Ответы нейросети могут содержать неточности. "
        "Проверяй факты по текстам произведений.\n"
        "5. По вопросам оплаты используй /paysupport.\n\n"
        "Нажимая «Принимаю условия», ты подтверждаешь, "
        "что ознакомился(ась) с ними."
    )

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "✅ Принимаю условия",
                callback_data="accept_terms",
            )
        ],
        [
            InlineKeyboardButton(
                "⭐ Перейти к оплате",
                callback_data="buy_access",
            )
        ],
    ])

    await message.reply_text(terms, reply_markup=keyboard)


async def callback_handler(update, context):
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id

    if query.data == "show_terms":
        await send_terms(query.message)
        return

    if query.data == "accept_terms":
        save_consent(user_id)

        await query.message.reply_text(
            "Условия приняты. Теперь можно перейти к оплате.",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        f"⭐ Оплатить {PRICE_STARS} Stars",
                        callback_data="buy_access",
                    )
                ]
            ]),
        )
        return

    if query.data == "buy_access":
        if has_access(user_id):
            await query.message.reply_text(
                "У тебя уже есть полный доступ.",
                reply_markup=MENU,
            )
            return

        if not consented(user_id):
            await query.message.reply_text(
                "Сначала ознакомься с условиями и прими их.",
                reply_markup=InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton(
                            "📄 Условия доступа",
                            callback_data="show_terms",
                        )
                    ]
                ]),
            )
            return

        await context.bot.send_invoice(
            chat_id=query.message.chat_id,
            title="Полный доступ к Аргументатору",
            description=(
                "Постоянный доступ к подбору литературных "
                "аргументов и библиотеке произведений."
            ),
            payload=PAYLOAD,
            provider_token="",
            currency="XTR",
            prices=[
                LabeledPrice("Полный доступ", PRICE_STARS)
            ],
        )


async def precheckout_handler(update, context):
    query = update.pre_checkout_query

    if (
        query.invoice_payload != PAYLOAD
        or query.currency != "XTR"
        or query.total_amount != PRICE_STARS
    ):
        await query.answer(
            ok=False,
            error_message="Не удалось проверить заказ. Создай новый счёт.",
        )
        return

    if has_access(query.from_user.id):
        await query.answer(
            ok=False,
            error_message="У тебя уже есть полный доступ.",
        )
        return

    if not consented(query.from_user.id):
        await query.answer(
            ok=False,
            error_message="Сначала нужно принять условия доступа.",
        )
        return

    await query.answer(ok=True)


async def successful_payment(update, context):
    payment = update.message.successful_payment
    user_id = update.effective_user.id

    if (
        payment.invoice_payload != PAYLOAD
        or payment.currency != "XTR"
        or payment.total_amount != PRICE_STARS
    ):
        await update.message.reply_text(
            "Платёж получен, но его параметры не совпали с заказом. "
            "Напиши /paysupport."
        )
        return

    save_payment(
        user_id,
        payment.telegram_payment_charge_id,
    )

    await update.message.reply_text(
        "⭐ Оплата успешно подтверждена!\n\n"
        "Полный доступ активирован. Теперь можешь отправлять "
        "любую тему итогового сочинения.",
        reply_markup=MENU,
    )


# ---------------- КОМАНДЫ ----------------

async def start(update, context):
    user_id = update.effective_user.id

    if has_access(user_id):
        await update.message.reply_text(
            "С возвращением! Полный доступ уже активирован.\n"
            "Отправь тему итогового сочинения.",
            reply_markup=MENU,
        )
    else:
        await show_paywall(update.message)


async def help_cmd(update, context):
    if not has_access(update.effective_user.id):
        return await show_paywall(update.message)

    await update.message.reply_text(
        "Как пользоваться:\n"
        "• Отправь тему — получишь литературные аргументы.\n"
        "• Нажми «Найти произведение» — подберу литературу.\n"
        "• /library — библиотека произведений.\n"
        "• /random — случайная тема.\n"
        "• /terms — условия доступа.\n"
        "• /paysupport — помощь по оплате.",
        reply_markup=MENU,
    )


async def library_cmd(update, context):
    if not has_access(update.effective_user.id):
        return await show_paywall(update.message)

    text = "📚 Библиотека произведений:\n\n"

    text += "\n".join(
        f"• {x.get('author', '')} — «{x.get('title', '')}»"
        for x in LIBRARY
    )

    await send_long(update.message, text)


async def random_cmd(update, context):
    if not has_access(update.effective_user.id):
        return await show_paywall(update.message)

    topics = [
        "Почему важно уметь прощать?",
        "Что помогает человеку не потерять себя?",
        "Какую роль в жизни человека играет память?",
        "Может ли доброта изменить мир?",
        "Почему человек должен отвечать за свои поступки?",
        "В чём проявляется сила настоящей дружбы?",
        "Что значит быть ответственным человеком?",
        "Может ли книга изменить жизнь человека?",
    ]

    await update.message.reply_text(
        "🎲 Тема для тренировки:\n\n" + random.choice(topics),
        reply_markup=MENU,
    )


async def terms_cmd(update, context):
    await send_terms(update.message)


# ---------------- ПОДДЕРЖКА ----------------

async def paysupport(update, context):
    context.user_data["awaiting_support"] = True

    await update.message.reply_text(
        "Опиши проблему с оплатой или доступом одним сообщением.\n"
        "Не отправляй пароли, коды входа или платёжные данные."
    )


async def reply_support(update, context):
    if not ADMIN_CHAT_ID:
        return

    if str(update.effective_chat.id) != str(ADMIN_CHAT_ID):
        return

    if len(context.args) < 2:
        await update.message.reply_text(
            "Формат: /reply TELEGRAM_ID текст ответа"
        )
        return

    try:
        target_id = int(context.args[0])
        answer = " ".join(context.args[1:])

        await context.bot.send_message(
            chat_id=target_id,
            text="Ответ поддержки Аргументатора:\n\n" + answer,
        )

        await update.message.reply_text("Ответ отправлен.")

    except Exception:
        log.exception("Не удалось отправить ответ")
        await update.message.reply_text(
            "Не удалось отправить ответ. Проверь Telegram ID."
        )


# ---------------- ОБРАБОТКА СООБЩЕНИЙ ----------------

async def send_long(message, text):
    while text:
        cut = min(len(text), 3900)

        if cut < len(text):
            split_at = text.rfind("\n", 0, cut)
            if split_at > 1000:
                cut = split_at

        await message.reply_text(
            text[:cut],
            reply_markup=MENU,
        )

        text = text[cut:].lstrip()


async def handle_text(update, context):
    topic = (update.message.text or "").strip()

    if not topic:
        return

    # Обращение в поддержку
    if context.user_data.get("awaiting_support"):
        context.user_data["awaiting_support"] = False

        if not ADMIN_CHAT_ID:
            await update.message.reply_text(
                "Поддержка пока не настроена. Попробуй позже.",
                reply_markup=MENU,
            )
            return

        try:
            await context.bot.send_message(
                chat_id=int(ADMIN_CHAT_ID),
                text=(
                    "Обращение в поддержку Argumentator\n"
                    f"User ID: {update.effective_user.id}\n"
                    f"Username: @{update.effective_user.username or 'не указан'}\n\n"
                    f"{topic}"
                ),
            )

            await update.message.reply_text(
                "Обращение передано. Ответ придёт сюда.",
                reply_markup=MENU,
            )

        except Exception:
            log.exception("Не удалось передать обращение")
            await update.message.reply_text(
                "Не удалось передать обращение. Попробуй позже.",
                reply_markup=MENU,
            )

        return

    # Проверка доступа
    if not has_access(update.effective_user.id):
        return await show_paywall(update.message)

    # Кнопки меню
    if topic == "ℹ️ Помощь":
        return await help_cmd(update, context)

    if topic == "📖 Библиотека":
        return await library_cmd(update, context)

    if topic == "🎲 Случайная тема":
        return await random_cmd(update, context)

    if topic == "📚 Подобрать аргументы":
        context.user_data["mode"] = "arguments"
        await update.message.reply_text(
            "Напиши тему итогового сочинения одним сообщением.",
            reply_markup=MENU,
        )
        return

    if topic == "🔎 Найти произведение":
        context.user_data["mode"] = "search"
        await update.message.reply_text(
            "Напиши тему или ключевые слова — подберу произведения.",
            reply_markup=MENU,
        )
        return

    if len(topic) < 5:
        await update.message.reply_text(
            "Напиши тему чуть подробнее, пожалуйста.",
            reply_markup=MENU,
        )
        return

    await update.message.chat.send_action(ChatAction.TYPING)

    mode = context.user_data.pop("mode", "arguments")
    matches = find_in_library(topic, limit=4)

    if mode == "search" and matches:
        await send_long(update.message, format_library(matches))
        return

    if client:
        try:
            answer = await asyncio.to_thread(
                ai_answer,
                topic,
                matches,
                mode == "search",
            )

            if matches:
                answer += "\n\n📚 Ещё из локальной библиотеки:\n"
                answer += "\n".join(
                    f"• {x.get('author', '')} — «{x.get('title', '')}»"
                    for x in matches
                )

            await send_long(update.message, answer)

        except Exception:
            log.exception("Ошибка запроса к Groq")

            await send_long(
                update.message,
                format_library(matches)
                + "\n\nНейросеть сейчас недоступна. "
                "Попробуй немного позже.",
            )

    else:
        await send_long(
            update.message,
            format_library(matches)
            + "\n\nНейросеть пока не подключена. "
            "Владелец должен добавить GROQ_API_KEY в настройки проекта.",
        )


# ---------------- ЗАПУСК ----------------

def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError(
            "Не задан TELEGRAM_BOT_TOKEN в настройках проекта"
        )

    db().close()

    app = Application.builder().token(TELEGRAM_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("library", library_cmd))
    app.add_handler(CommandHandler("random", random_cmd))
    app.add_handler(CommandHandler("terms", terms_cmd))
    app.add_handler(CommandHandler("paysupport", paysupport))
    app.add_handler(CommandHandler("reply", reply_support))

    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(PreCheckoutQueryHandler(precheckout_handler))
    app.add_handler(
        MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment)
    )
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text)
    )

    log.info("Argumentator bot запущен")
    app.run_polling()


if __name__ == "__main__":
    main()
