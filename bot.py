import asyncio
import email
import imaplib
import os
import re
import time
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.utils import parsedate_to_datetime

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatMemberStatus
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

# Данные подтягиваются из "Переменных окружения" Bothost
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
EMAIL_LOGIN = os.getenv("EMAIL_LOGIN", "").strip()
EMAIL_PASSWORD = os.getenv("EMAIL_PASSWORD", "").strip()
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "").strip()
ADMIN_ID = int(ADMIN_ID_RAW) if ADMIN_ID_RAW.isdigit() else None

if not BOT_TOKEN or not EMAIL_LOGIN or not EMAIL_PASSWORD:
    raise RuntimeError(
        "ОШИБКА: Не заполнены переменные окружения BOT_TOKEN, EMAIL_LOGIN или EMAIL_PASSWORD!"
    )

CHANNEL_ID = "@XBOX_GAMES_CODE"
CHANNEL_URL = "https://t.me/XBOX_GAMES_CODE"
IMAP_SERVER = "imap.gmail.com"

MAX_EMAIL_AGE_MINUTES = 15
COOLDOWN_SECONDS = 5
MS_SENDER = "accountprotection.microsoft.com"

FORBIDDEN_WORDS = (
    "парол",
    "сброс",
    "смен",
    "измен",
    "восстанов",
    "псевдоним",
    "отключ",
    "password",
    "reset",
    "change",
    "recover",
    "security info",
    "alias",
    "turn off",
)

ALLOWED_TEMPLATES = (
    "используйте для личной учетной записи майкрософт",
    "please use the following security code for your personal microsoft account",
    "мы получили запрос на отправку разового кода для вашей учетной записи майкрософт",
    "we received your request for a single-use code to use with your microsoft account",
)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

user_last_request: dict[int, float] = {}

# Счётчики статистики в памяти (за текущую сессию работы бота)
known_users: set[int] = set()
stats = {
    "codes_issued": 0,
    "blocked_attempts": 0,
    "empty_checks": 0,
}


async def notify_admin(text: str):
    if not ADMIN_ID:
        return
    try:
        await bot.send_message(chat_id=ADMIN_ID, text=text, parse_mode="HTML")
    except Exception as e:
        print(f"Не удалось отправить лог админу: {e}")


def format_user(user) -> str:
    username = f"@{user.username}" if user.username else "без юзернейма"
    return f"<b>{user.full_name}</b> ({username} | <code>{user.id}</code>)"


def get_main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="🔑 Запросить код")]],
        resize_keyboard=True,
    )


def get_sub_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📢 Подписаться на канал", url=CHANNEL_URL)],
            [InlineKeyboardButton(text="✅ Я подписался", callback_data="check_sub")],
        ]
    )


async def is_subscribed(user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id=CHANNEL_ID, user_id=user_id)
        return member.status in {
            ChatMemberStatus.MEMBER,
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.CREATOR,
        }
    except Exception as e:
        print(f"Ошибка проверки подписки: {e}")
        return False


def decode_email_subject(raw_subject: str) -> str:
    if not raw_subject:
        return ""
    decoded_parts = decode_header(raw_subject)
    subject = ""
    for part, encoding in decoded_parts:
        if isinstance(part, bytes):
            subject += part.decode(encoding or "utf-8", errors="ignore")
        else:
            subject += part
    return subject


def extract_text_from_email(msg) -> str:
    body = ""
    if msg.is_multipart():
        for part in msg.walk():
            content_type = part.get_content_type()
            content_disposition = str(part.get("Content-Disposition"))
            if content_type in ["text/plain", "text/html"] and "attachment" not in content_disposition:
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    body += payload.decode(charset, errors="ignore")
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            body = payload.decode(charset, errors="ignore")
    return body


def fetch_latest_microsoft_code() -> tuple[str | None, str]:
    mail = imaplib.IMAP4_SSL(IMAP_SERVER)
    blocked_detected = False

    try:
        mail.login(EMAIL_LOGIN, EMAIL_PASSWORD)
        mail.select("INBOX")

        status, messages = mail.search(None, f'(UNSEEN FROM "{MS_SENDER}")')
        if status != "OK" or not messages[0]:
            return None, "not_found"

        email_ids = messages[0].split()
        latest_ids = email_ids[-5:]
        now = datetime.now(timezone.utc)

        for e_id in reversed(latest_ids):
            res, msg_data = mail.fetch(e_id, "(BODY.PEEK[])")
            if res != "OK":
                continue

            msg = email.message_from_bytes(msg_data[0][1])

            date_header = msg.get("Date")
            if date_header:
                email_dt = parsedate_to_datetime(date_header)
                if email_dt.tzinfo is None:
                    email_dt = email_dt.replace(tzinfo=timezone.utc)

                if now - email_dt > timedelta(minutes=MAX_EMAIL_AGE_MINUTES):
                    continue

            subject = decode_email_subject(msg.get("Subject", ""))
            body = extract_text_from_email(msg)
            clean_text = re.sub(r"<[^>]+>", " ", body)
            normalized_text = re.sub(r"\s+", " ", f"{subject} {clean_text}").lower()

            if any(word in normalized_text for word in FORBIDDEN_WORDS):
                blocked_detected = True
                mail.store(e_id, "+FLAGS", "\\Seen")
                continue

            if not any(tmpl in normalized_text for tmpl in ALLOWED_TEMPLATES):
                continue

            match = re.search(
                r"(?:код безопасности|security code|ваш разовый код|your single-use code is)\s*:\s*(\d{6,7})\b",
                normalized_text,
                re.IGNORECASE,
            )
            if match:
                mail.store(e_id, "+FLAGS", "\\Seen")
                return match.group(1), "ok"

        if blocked_detected:
            return None, "blocked"
        return None, "not_found"

    finally:
        try:
            mail.logout()
        except Exception:
            pass


@dp.message(Command("stats"))
async def cmd_stats(message: Message):
    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        return
    await message.answer(
        f"📊 <b>Статистика бота (с последнего запуска):</b>\n\n"
        f"👤 Уникальных пользователей: <b>{len(known_users)}</b>\n"
        f"✅ Выдано кодов для входа: <b>{stats['codes_issued']}</b>\n"
        f"⛔️ Заблокировано попыток смены пароля: <b>{stats['blocked_attempts']}</b>\n"
        f"📭 Пустых проверок почты: <b>{stats['empty_checks']}</b>",
        parse_mode="HTML",
    )


@dp.message(Command("start"))
async def cmd_start(message: Message):
    user = message.from_user
    if user.id not in known_users:
        known_users.add(user.id)
        if user.id != ADMIN_ID:
            await notify_admin(f"🆕 Новый пользователь запустил бота:\n{format_user(user)}")

    if not await is_subscribed(user.id):
        await message.answer(
            "👋 Привет! Для доступа к боту необходимо подписаться на наш канал.\n\n"
            "Подпишитесь по кнопке ниже и нажмите «Я подписался»:",
            reply_markup=get_sub_keyboard(),
        )
        return

    await message.answer(
        "👋 Привет! Бот выдает коды безопасности для **входа** в аккаунт Microsoft.\n\n"
        "1. Запросите отправку кода на почту при входе в аккаунт.\n"
        "2. Подождите 5–10 секунд.\n"
        "3. Нажмите кнопку **«🔑 Запросить код»** ниже.",
        reply_markup=get_main_keyboard(),
        parse_mode="Markdown",
    )


@dp.callback_query(F.data == "check_sub")
async def callback_check_sub(callback: CallbackQuery):
    if await is_subscribed(callback.from_user.id):
        try:
            await callback.message.delete()
        except Exception:
            pass
        await bot.send_message(
            chat_id=callback.from_user.id,
            text="✅ Подписка подтверждена! Теперь вы можете получить код.\n\n"
                 "Запросите код при входе в аккаунт, подождите 5–10 секунд и нажмите кнопку ниже:",
            reply_markup=get_main_keyboard(),
        )
    else:
        await callback.answer("❌ Вы еще не подписались на канал!", show_alert=True)


@dp.message(F.text)
async def handle_code_request(message: Message):
    user = message.from_user
    user_id = user.id
    known_users.add(user_id)

    if not await is_subscribed(user_id):
        await message.answer(
            "🔒 Доступ закрыт. Чтобы запросить код, подпишитесь на наш канал:",
            reply_markup=get_sub_keyboard(),
        )
        return

    text = message.text.lower()
    if "код" not in text:
        if user_id != ADMIN_ID:
            await notify_admin(f"💬 Сообщение от {format_user(user)}:\n<code>{message.text}</code>")
        await message.answer(
            "Нажмите кнопку **«🔑 Запросить код»** ниже, чтобы получить код для входа.",
            reply_markup=get_main_keyboard(),
            parse_mode="Markdown",
        )
        return

    now_ts = time.monotonic()
    last_ts = user_last_request.get(user_id, 0.0)
    if now_ts - last_ts < COOLDOWN_SECONDS:
        wait_sec = int(COOLDOWN_SECONDS - (now_ts - last_ts)) + 1
        await message.answer(f"⏳ Подождите ещё {wait_sec} сек. перед повторным запросом.")
        return
    user_last_request[user_id] = now_ts

    wait_msg = await message.answer("⏳ Проверяю почту, подождите пару секунд...")

    try:
        code, status = await asyncio.to_thread(fetch_latest_microsoft_code)

        if status == "ok" and code:
            stats["codes_issued"] += 1
            await wait_msg.edit_text(
                f"✅ Ваш код безопасности: `{code}`\n\n"
                f"_(Нажмите на код, чтобы скопировать. Действует 15 минут)_",
                parse_mode="Markdown",
            )
            if user_id != ADMIN_ID:
                await notify_admin(
                    f"✅ <b>Выдан код:</b> <code>{code}</code>\n"
                    f"Покупатель: {format_user(user)}"
                )
        elif status == "blocked":
            stats["blocked_attempts"] += 1
            await wait_msg.edit_text(
                "⛔️ **Запрос отклонён системой безопасности.**\n\n"
                "Бот выдаёт коды **только для входа** в аккаунт. Коды для смены пароля или настроек безопасности не выдаются.",
                parse_mode="Markdown",
            )
            await notify_admin(
                f"🚨 <b>АЛЕРТ БЕЗОПАСНОСТИ!</b>\n"
                f"Заблокирована попытка получить код не для входа (смена пароля/данных).\n"
                f"Кто запросил: {format_user(user)}"
            )
        else:
            stats["empty_checks"] += 1
            await wait_msg.edit_text(
                "📭 Свежих писем с кодом (за последние 15 минут) не найдено.\n\n"
                "Убедитесь, что вы нажали «Отправить код» при входе в аккаунт, подождите 10 секунд и нажмите кнопку еще раз."
            )
    except imaplib.IMAP4.error as e:
        await wait_msg.edit_text("⚠️ Ошибка подключения к почте. Напишите продавцу.")
        await notify_admin(f"⚠️ <b>Ошибка авторизации IMAP!</b> Проверьте пароль приложения Gmail.\n<code>{e}</code>")
    except Exception as e:
        await wait_msg.edit_text("⚠️ Техническая ошибка при получении письма. Напишите продавцу.")
        print(f"Ошибка IMAP: {e}")


async def main():
    print(f"Бот запущен и отслеживает почту {EMAIL_LOGIN}...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
