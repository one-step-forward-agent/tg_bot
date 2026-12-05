import asyncio
import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from bot.config import settings
from bot.handlers import social
from bot.services import site
from bot.keyboards import checkin_keyboard, deadline_keyboard, digest_keyboard, evening_keyboard, reminder_keyboard
from bot.services.backend import BackendError, backend
from bot.templates import messages

router = Router()
logger = logging.getLogger(__name__)


def keyboard_for(item: dict, app_url: str | None = None):
    card = (item.get("payload") or {}).get("card")
    if item.get("kind") in ("friend", "friend_start") and isinstance(card, dict):
        return social.keyboard(card, app_url)
    if item.get("kind") == "reminder":
        return reminder_keyboard(item["id"], item.get("url"), item.get("event_id"))
    if item.get("kind") == "custom":
        # A reminder the user asked for ("напомни через 10 минут …"): it can be put off
        return reminder_keyboard(item["id"], None)
    if item.get("kind") == "digest":
        return digest_keyboard()
    if item.get("kind") == "checkin":
        return checkin_keyboard(item["id"], item.get("payload"))
    if item.get("kind") == "evening":
        return evening_keyboard(item["id"], item.get("payload"))
    if item.get("kind") == "deadline":
        return deadline_keyboard(item.get("event_id"), item.get("url"))
    return None


async def deliver(bot: Bot, item: dict) -> None:
    try:
        social_notification = item.get("kind") in ("friend", "friend_start")
        app_url = await site.app_url() if social_notification else None
        markup = keyboard_for(item, app_url)
        card = (item.get("payload") or {}).get("card") if social_notification else None
        text = social.card_text(card, markup) if isinstance(card, dict) and card.get("kind") in social.KINDS else item["text"]
        await bot.send_message(item["chat_id"], text, reply_markup=markup, parse_mode="HTML")
    except TelegramRetryAfter as error:
        await backend.ack_notification(item["id"], ok=False, error=f"retry after {error.retry_after}s")
        await asyncio.sleep(error.retry_after)
    except TelegramForbiddenError as error:
        await backend.ack_notification(item["id"], ok=False, error=str(error), chat_unreachable=True)
    except TelegramBadRequest as error:
        await backend.ack_notification(item["id"], ok=False, error=str(error), chat_unreachable="chat not found" in str(error).lower())
    except Exception as error:
        logger.exception("Failed to deliver notification %s", item["id"])
        await backend.ack_notification(item["id"], ok=False, error=str(error))
    else:
        await backend.ack_notification(item["id"], ok=True)
        logger.info("Notification %s (%s) delivered", item["id"], item["kind"])


async def worker(bot: Bot) -> None:
    while True:
        try:
            for item in await backend.claim_notifications():
                await deliver(bot, item)
        except BackendError as error:
            logger.warning("Notification claim failed: %s", error.detail)
        except Exception:
            logger.exception("Notification worker failed")
        await asyncio.sleep(settings.NOTIFICATION_POLL_SECONDS)


def remaining_actions(message: Message, removed: tuple[str, ...]) -> InlineKeyboardMarkup | None:
    markup = message.reply_markup
    if not markup:
        return None
    rows = []
    for row in markup.inline_keyboard:
        remaining = [button for button in row if not (button.callback_data or "").startswith(removed)]
        if remaining:
            rows.append(remaining)
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


@router.callback_query(F.data.startswith("sn:"))
async def snooze(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message):
        await callback.answer("Это сообщение устарело — отправьте команду ещё раз", show_alert=True)
        return
    try:
        _, notification_id, minutes = callback.data.split(":")
        await backend.snooze(int(notification_id), callback.message.chat.id, int(minutes))
    except (ValueError, BackendError):
        await callback.answer("Не получилось отложить напоминание", show_alert=True)
        return
    markup = remaining_actions(callback.message, ("sn:",))
    try:
        await callback.message.edit_text(f"{callback.message.html_text}\n\n<i>{messages.snoozed(int(minutes))}</i>", reply_markup=markup)
    except TelegramBadRequest:
        await callback.message.edit_reply_markup(reply_markup=markup)
    await callback.answer(messages.snoozed(int(minutes)))


@router.callback_query(F.data.startswith("rd:"))
async def reminder_done(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message):
        await callback.answer("Это сообщение устарело", show_alert=True)
        return
    try:
        await backend.complete(callback.message.chat.id, int(callback.data.split(":")[1]))
    except (ValueError, BackendError):
        await callback.answer("Не получилось отметить задачу", show_alert=True)
        return
    markup = remaining_actions(callback.message, ("rd:", "sn:"))
    try:
        await callback.message.edit_text(f"{callback.message.html_text}\n\n✅ <i>Выполнено</i>", reply_markup=markup)
    except TelegramBadRequest:
        await callback.message.edit_reply_markup(reply_markup=markup)
    await callback.answer("Выполнено ✓")


@router.callback_query(F.data.startswith("ci:"))
async def checkin_answer(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message):
        await callback.answer("Это сообщение устарело", show_alert=True)
        return
    try:
        _, notification_id, action = callback.data.split(":")
        result = await backend.checkin(int(notification_id), callback.message.chat.id, action)
    except (ValueError, BackendError):
        await callback.answer("Не получилось — попробуйте ещё раз", show_alert=True)
        return
    markup = remaining_actions(callback.message, ("ci:",))
    try:
        await callback.message.edit_text(f"{callback.message.html_text}\n\n<i>{messages.checkin_result(result, action)}</i>", reply_markup=markup)
    except TelegramBadRequest:
        await callback.message.edit_reply_markup(reply_markup=markup)
    await callback.answer()
