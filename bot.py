import os
import json
import random
import logging
import asyncio
import sqlite3
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI
from telegram import (
    Update, ReplyKeyboardMarkup, InlineKeyboardMarkup, InlineKeyboardButton,
    LabeledPrice
)
from telegram.constants import ChatAction
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    PreCheckoutQueryHandler, ContextTypes, filters
)

load_dotenv()
logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO
)
log = logging.getLogger("argumentator")

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-5.5")
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID")
client = OpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None

DATA_FILE = Path(__file__).with_name("library.json")
DB_FILE = Path(__file__).with_name("users.sqlite3")
PRICE_STARS = 25
PAYLOAD = "argumentator_full_access_v1"

with DATA_FILE.open("r", encoding="utf-8") as f:
    LIBRARY = json.load(f)

MENU = ReplyKeyboardMarkup(
    [
        ["📚 Подобрать аргументы", "🔎 Найти произведение"],
        ["📖 Библиотека", "🎲 Случайная тема"],
        ["ℹ️ Помощь"],
    ],
    resize_keyboard=True
)

INSTRUCTIONS = """
Ты — аккуратный помощник по подготовке к итоговому сочинению на русском языке.
Отвечай по-русски, подробно и понятно ученику старших классов.
Подбери 2-3 литературных аргумента, наиболее подходящих к теме.
Для каждого укажи:
1) Автор и название произведения.
2) Краткий контекст сюжета.
3) Конкретного героя и эпизод (не выдумывай эпизоды и цитаты).
4) Как эпизод раскрывает именно предложенную тему.
5) Готовую формулировку аргумента в 3-5 предложениях.
6) Микровывод.
В конце добавь общий совет по раскрытию темы.
Если не уверен в детали произведения, прямо предупреди и не выдумывай.
Не выдавай сочинение целиком, если просят только аргументы.
Форматируй ответ заголовками и списками. Не используй длинные цитаты.
"""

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

def has_access(user_id: int) -> bool:
    conn = db()
    try:
        row = conn.execute("SELECT 1 FROM access WHERE user_id = ?", (user_id,)).fetchone()
        return row is not None
    finally:
        conn.close()

def save_consent(user_id: int):
    from datetime import datetime, timezone
    conn = db()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO consents(user_id, accepted_at) VALUES (?, ?)",
            (user_id, datetime.now(timezone.utc).isoformat())
        )
        conn.commit()
    finally:
        conn.close()

def consented(user_id: int) -> bool:
    conn = db()
    try:
        return conn.execute("SELECT 1 FROM consents WHERE user_id = ?", (user_id,)).fetchone() is not None
    finally:
        conn.close()

def save_payment(user_id: int, charge_id: str):
    from datetime import datetime, timezone
    conn = db()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO access(user_id, paid_at, charge_id) VALUES (?, ?, ?)",
            (user_id, datetime.now(timezone.utc).isoformat(), charge_id)
        )
        conn.commit()
    finally:
        conn.close()

def find_in_library(query: str, limit: int = 4):
    words = {w.lower().strip(".,!?;:()") for w in query.split() if len(w) > 3}
    scored = []
    for item in LIBRARY:
        haystack = " ".join([
            item["title"], item["author"], item["themes"],
            item["summary"], item["character"]
        ]).lower()
        score = sum(1 for w in words if w in haystack)
        if score:
            scored.append((score, item))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [x[1] for x in scored[:limit]]

def format_library(items):
    if not items:
        return ("Точного совпадения в базе пока нет. Пришли тему обычным сообщением — "
                "попробую подобрать аргументы с помощью ИИ.")
    chunks = ["📚 Подходящие произведения из моей базы:"]
    for i, item in enumerate(items, 1):
        chunks.append(
            f"\n{i}. {item['author']} — «{item['title']}»\n"
            f"Герой/эпизод: {item['character']}\n"
            f"Сюжет: {item['summary']}\n"
            f"Темы: {item['themes']}\n"
            f"Связь с темой: {item['link']}"
        )
    chunks.append("\nПроверь детали по тексту произведения перед использованием.")
    return "\n".join(chunks)

def ai_answer(topic: str, library_items):
    library_context = ""
    if library_items:
        library_context = "\n\nПРОИЗВЕДЕНИЯ ИЗ ЛОКАЛЬНОЙ БАЗЫ:\n"
        for x in library_items:
            library_context += (
                f"- {x['author']} — «{x['title']}». Герой/эпизод: {x['character']}. "
                f"Сюжет: {x['summary']}. Связь: {x['link']}\n"
            )
    response = client.responses.create(
        model=OPENAI_MODEL,
        instructions=INSTRUCTIONS + library_context,
        input=f"Тема итогового сочинения: {topic}\nПодбери подробные аргументы.",
        max_output_tokens=1800
    )
    return response.output_text.strip()

def paywall_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📄 Условия доступа", callback_data="show_terms")],
        [InlineKeyboardButton(f"⭐ Оплатить {PRICE_STARS} Stars", callback_data="buy_access")]
    ])

async def show_paywall(message):
    await message.reply_text(
        "Привет! Это «Аргументатор» — помощник для подготовки к итоговому сочинению.\n\n"
        f"Полный доступ открывается после единоразовой оплаты {PRICE_STARS} Telegram Stars. "
        "После подтверждения платежа доступ будет закреплён за этим Telegram-аккаунтом.\n\n"
        "Нажми «Условия доступа», ознакомься с ними и подтверди согласие перед оплатой.",
        reply_markup=paywall_keyboard()
    )

async def send_long(message, text):
    # Telegram limits a single message to 4096 characters.
    while text:
        cut = min(len(text), 3900)
        if cut < len(text):
            split_at = text.rfind("\n", 0, cut)
            if split_at > 1000:
                cut = split_at
        await message.reply_text(text[:cut], reply_markup=MENU)
        text = text[cut:].lstrip()

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if has_access(user_id):
        await update.message.reply_text(
            "С возвращением! Полный доступ уже активирован. Отправь тему сочинения.",
            reply_markup=MENU
        )
    else:
        await show_paywall(update.message)

async def terms_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_terms(update.message)

async def send_terms(message):
    terms = (
        "УСЛОВИЯ ДОСТУПА\n\n"
        f"1. Полный доступ к функциям «Аргументатора» предоставляется за единоразовую оплату {PRICE_STARS} Telegram Stars.\n"
        "2. После получения подтверждения успешного платежа доступ закрепляется за Telegram-аккаунтом, с которого совершена оплата.\n"
        "3. Покупка открывает доступ к функциям подбора аргументов и локальной библиотеке. Ответы ИИ могут содержать неточности — проверяй факты по произведениям.\n"
        "4. Stars — виртуальная валюта Telegram. Покупки Stars регулируются условиями Telegram; возвраты и поддержка по заказу рассматриваются отдельно.\n"
        "5. Для вопросов по оплате используй /paysupport.\n\n"
        "Нажимая «Принимаю условия», ты подтверждаешь, что ознакомился(ась) с ними."
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Принимаю условия", callback_data="accept_terms")],
        [InlineKeyboardButton("⭐ Перейти к оплате", callback_data="buy_access")]
    ])
    await message.reply_text(terms, reply_markup=keyboard)

async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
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
                [InlineKeyboardButton(f"⭐ Оплатить {PRICE_STARS} Stars", callback_data="buy_access")]
            ])
        )
        return

    if query.data == "buy_access":
        if has_access(user_id):
            await query.message.reply_text("У тебя уже есть полный доступ.", reply_markup=MENU)
            return
        if not consented(user_id):
            await query.message.reply_text(
                "Сначала ознакомься с условиями и нажми «Принимаю условия».",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("📄 Условия доступа", callback_data="show_terms")]
                ])
            )
            return
        await context.bot.send_invoice(
            chat_id=query.message.chat_id,
            title="Полный доступ к Аргументатору",
            description="Единоразовый доступ к подбору литературных аргументов и библиотеке произведений.",
            payload=PAYLOAD,
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice("Полный доступ", PRICE_STARS)]
        )

async def precheckout_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.pre_checkout_query
    if q.invoice_payload != PAYLOAD or q.currency != "XTR" or q.total_amount != PRICE_STARS:
        await q.answer(ok=False, error_message="Не удалось проверить заказ. Попробуй создать новый счёт.")
        return
    if not consented(q.from_user.id):
        await q.answer(ok=False, error_message="Сначала нужно принять условия доступа.")
        return
    await q.answer(ok=True)

async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    payment = update.message.successful_payment
    user_id = update.effective_user.id

    # Only unlock access for the exact Stars payment described by this bot.
    if payment.invoice_payload != PAYLOAD or payment.currency != "XTR" or payment.total_amount != PRICE_STARS:
        await update.message.reply_text("Платёж получен, но его параметры не совпали с заказом. Напиши /paysupport.")
        return

    save_payment(user_id, payment.telegram_payment_charge_id)
    await update.message.reply_text(
        "⭐ Оплата успешно подтверждена!\n\nПолный доступ активирован. Теперь можешь отправлять любую тему итогового сочинения.",
        reply_markup=MENU
    )

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not has_access(update.effective_user.id):
        return await show_paywall(update.message)
    await update.message.reply_text(
        "Как пользоваться:\n"
        "• Отправь тему — получишь подробные аргументы.\n"
        "• /library — база произведений.\n"
        "• /random — случайная тема для тренировки.\n"
        "• /terms — условия доступа.\n"
        "• /paysupport — помощь по оплате.",
        reply_markup=MENU
    )

async def library_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not has_access(update.effective_user.id):
        return await show_paywall(update.message)
    text = "Библиотека произведений:\n\n" + "\n".join(
        f"• {x['author']} — «{x['title']}»" for x in LIBRARY
    )
    await send_long(update.message, text)

async def random_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not has_access(update.effective_user.id):
        return await show_paywall(update.message)
    topics = [
        "Почему важно уметь прощать?",
        "Что помогает человеку не потерять себя?",
        "Какую роль в жизни человека играет память?",
        "Может ли доброта изменить мир?",
        "Почему человек должен отвечать за свои поступки?",
        "В чём проявляется сила настоящей дружбы?"
    ]
    await update.message.reply_text("🎲 Тема для тренировки:\n\n" + random.choice(topics), reply_markup=MENU)

async def paysupport(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["awaiting_support"] = True
    await update.message.reply_text(
        "Опиши проблему с оплатой или доступом одним сообщением. "
        "Бот передаст обращение службе поддержки. Не отправляй пароли, коды входа или платёжные данные."
    )


async def reply_support(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not ADMIN_CHAT_ID or str(update.effective_chat.id) != str(ADMIN_CHAT_ID):
        return
    if len(context.args) < 2:
        await update.message.reply_text("Формат: /reply TELEGRAM_ID текст ответа")
        return
    try:
        target_id = int(context.args[0])
        answer = " ".join(context.args[1:])
        await context.bot.send_message(
            chat_id=target_id,
            text="Ответ поддержки Аргументатора:\n\n" + answer
        )
        await update.message.reply_text("Ответ отправлен через бота.")
    except Exception:
        log.exception("Could not send support reply")
        await update.message.reply_text("Не удалось отправить ответ. Проверь Telegram ID пользователя.")

async def myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Твой Telegram ID: {update.effective_user.id}")

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    topic = (update.message.text or "").strip()
    if not topic:
        return

    if context.user_data.get("awaiting_support"):
        context.user_data["awaiting_support"] = False
        if ADMIN_CHAT_ID:
            try:
                await context.bot.send_message(
                    chat_id=int(ADMIN_CHAT_ID),
                    text=f"Обращение в поддержку Argumentator\nUser ID: {update.effective_user.id}\n"
                         f"Username: @{update.effective_user.username or 'не указан'}\n\n{topic}"
                )
                await update.message.reply_text("Обращение передано. Ответ придёт сюда, в этот бот.", reply_markup=MENU)
            except Exception:
                log.exception("Could not forward support request")
                await update.message.reply_text("Не удалось передать обращение. Попробуй позже.", reply_markup=MENU)
        else:
            await update.message.reply_text(
                "Поддержка ещё не настроена владельцем бота. Попробуй позже.",
                reply_markup=MENU
            )
        return

    if not has_access(update.effective_user.id):
        return await show_paywall(update.message)

    if topic == "ℹ️ Помощь":
        return await help_cmd(update, context)
    if topic == "📖 Библиотека":
        return await library_cmd(update, context)
    if topic == "🎲 Случайная тема":
        return await random_cmd(update, context)
    if topic == "📚 Подобрать аргументы":
        await update.message.reply_text("Напиши тему итогового сочинения одним сообщением.", reply_markup=MENU)
        return
    if topic == "🔎 Найти произведение":
        await update.message.reply_text("Напиши тему или ключевые слова — найду произведения в своей базе.", reply_markup=MENU)
        return

    if len(topic) < 5:
        await update.message.reply_text("Напиши тему чуть подробнее, пожалуйста.", reply_markup=MENU)
        return

    await update.message.chat.send_action(ChatAction.TYPING)
    matches = find_in_library(topic, limit=4)

    if client:
        try:
            answer = await asyncio.to_thread(ai_answer, topic, matches)
            if matches:
                answer += "\n\nЕщё из локальной базы:\n" + "\n".join(
                    f"• {x['author']} — «{x['title']}»" for x in matches
                )
            await send_long(update.message, answer)
        except Exception:
            log.exception("OpenAI request failed")
            await send_long(
                update.message,
                format_library(matches) +
                "\n\nИИ сейчас недоступен. Проверь настройки API; локальная база продолжает работать."
            )
    else:
        await send_long(
            update.message,
            format_library(matches) +
            "\n\nИИ пока не подключён. Владелец может добавить OPENAI_API_KEY в .env."
        )

def main():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("Не задан TELEGRAM_BOT_TOKEN в файле .env")
    db().close()
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("library", library_cmd))
    app.add_handler(CommandHandler("random", random_cmd))
    app.add_handler(CommandHandler("terms", terms_cmd))
    app.add_handler(CommandHandler("paysupport", paysupport))
    app.add_handler(CommandHandler("myid", myid))
    app.add_handler(CommandHandler("reply", reply_support))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(PreCheckoutQueryHandler(precheckout_handler))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    log.info("Argumentator bot is running")
    app.run_polling()

if __name__ == "__main__":
    main()
