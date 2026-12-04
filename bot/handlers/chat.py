import asyncio
import base64
import logging
import os
import re
import tempfile

from aiogram import Bot, F, Router
from aiogram.enums import ChatType, ContentType
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardMarkup, Message
from aiogram.utils.chat_action import ChatActionSender

from bot.handlers.account import report
from bot.handlers import social
from aiogram.filters import Command

from bot.keyboards import (
    contextual_reply_keyboard,
    agenda_keyboard,
    created_keyboard,
    delete_keyboard,
    done_keyboard,
    settings_keyboard,
    expand_ids,
    proposal_item_keyboard,
    proposal_keyboard,
    rated,
    reminder_set_keyboard,
    targets_keyboard,
    updated_keyboard,
    with_rating,
)
from bot.services import site
from bot.services.backend import BackendError, backend
from bot.services.speech import recognize_audio
from bot.services.text_extractors import extract_document
from bot.templates import messages

router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE)
logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 20 * 1024 * 1024
DOCUMENT_TYPES = (".pdf", ".docx")
IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp")
MAX_IMAGE_BYTES = 10 * 1024 * 1024


async def deliver(message: Message, reply: dict) -> None:
    app_url = await site.app_url()
    kind = reply.get("kind")
    rating = reply.get("message_id")
    if kind in social.KINDS:
        await social.deliver(message, reply, app_url)
        return
    if kind == "proposal":
        await message.answer(messages.proposal(reply), reply_markup=proposal_markup(reply))
    elif kind == "delete_proposal":
        await message.answer(messages.delete_proposal(reply), reply_markup=delete_keyboard(reply["draft_id"], reply["count"], bool(reply.get("series"))))
    elif kind in ("created", "updated"):
        await message.answer(messages.created(reply), reply_markup=result_keyboard(reply, app_url))
    elif kind == "completed":
        await message.answer(messages.completed(reply), reply_markup=with_rating(None, rating))
    elif kind == "agenda" and reply.get("mark"):
        await message.answer(messages.done_list(reply), reply_markup=done_keyboard(reply, reply.get("scope") or "today"))
    elif kind == "agenda":
        await message.answer(messages.agenda(reply), reply_markup=with_rating(agenda_keyboard(reply.get("scope"), app_url, reply), rating))
    elif kind == "stats":
        await message.answer(messages.stats(reply), reply_markup=with_rating(None, rating))
    elif kind == "help":
        await message.answer(messages.help_sections(reply))
    elif kind == "advice":
        await message.answer(messages.advice(reply), reply_markup=with_rating(None, rating))
    elif kind == "reminders":
        await message.answer(messages.reminder_settings(None, reply["settings"]), reply_markup=settings_keyboard(reply["settings"], app_url))
    elif kind == "reminder":
        await message.answer(messages.reminder_set(reply), reply_markup=with_rating(reminder_set_keyboard(reply.get("reminders") or []), rating))
    elif kind == "topic":
        await message.answer(messages.topic(reply), reply_markup=with_rating(None, rating))
    elif kind == "answer":
        actions = contextual_reply_keyboard(reply)
        markup = actions if reply.get("planning_input") else actions or with_rating(None, rating)
        support = reply.get("step_support")
        if support:
            details = messages.step_support(support)
            if details:
                await message.answer(details, reply_markup=markup)
                return
        await message.answer(messages.answer(reply["text"]), reply_markup=markup)
    elif kind == "not_found":
        await message.answer(messages.not_found(reply["text"]), reply_markup=with_rating(None, rating))
    elif kind in ("edit_error", "cancelled"):
        await message.answer(messages.answer(reply["text"]))
    else:
        await message.answer(messages.nothing(), reply_markup=with_rating(None, rating))


def proposal_markup(reply: dict):
    return proposal_keyboard(reply["draft_id"], len(reply["events"]), is_change(reply), messages.target_title(reply))


def is_change(reply: dict) -> bool:
    return any(event.get("event_id") for event in reply["events"])


def result_keyboard(reply: dict, app_url: str | None):
    """"Отменить" removes new tasks only; a confirmed change of an existing task is not undone this way."""
    if reply.get("kind") == "updated":
        return updated_keyboard(reply["events"], app_url)
    return created_keyboard(reply.get("event_ids") or [], reply["events"], app_url)


async def ask(message: Message, text: str) -> None:
    try:
        async with ChatActionSender.typing(bot=message.bot, chat_id=message.chat.id):
            reply = await backend.chat(message.chat.id, text)
    except BackendError as error:
        if error.status == 503 and "Assistant" in error.detail:
            await message.answer(messages.assistant_unavailable())
        elif error.status == 429:
            # The backend says which limit was reached and when the assistant answers again
            await message.answer(error.detail)
        else:
            await report(message, error)
        return
    await deliver(message, reply)


async def ensure_linked(message: Message) -> bool:
    try:
        await backend.profile(message.chat.id)
    except BackendError as error:
        await report(message, error)
        return False
    return True


@router.message(F.text & ~F.text.startswith("/"))
async def text_message(message: Message) -> None:
    text = message.text
    #original = message.reply_to_message
    ## Match the bilingual invitation sent by the inactivity notification.
    #if original and original.from_user and original.from_user.id == message.bot.id:
    #    quoted = original.text or ""
    #    if any(prompt in quoted for prompt in (
    #        "начни новое с «План: …».",
    #        "start a message with “Plan: …”.",
    #    )) and not re.match(r"^(?:план|цель|plan|goal)\s*:", text.strip(), re.I):
    #        text = f"План: {text}"
    await ask(message, text)


@router.message(Command("advice", "analysis"))
async def shared_command(message: Message) -> None:
    """Commands the backend understands the same way as the web chat."""
    await ask(message, "/advice" if message.text.startswith("/advice") else "проанализируй мою неделю")


@router.callback_query(F.data.startswith("adv:") | F.data.startswith("qr:"))
async def expired_topic_reply(callback: CallbackQuery) -> None:
    # Old advice buttons selected a live index and could open a different recommendation.
    await callback.answer("Укажите в сообщении, какой совет хотите разобрать.", show_alert=True)


@router.callback_query(F.data.startswith("ar:"))
async def contextual_reply(callback: CallbackQuery) -> None:
    message = callback.message
    if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE or message.chat.id != callback.from_user.id:
        await callback.answer("Откройте последнее сообщение в личном чате с Дейлой.", show_alert=True)
        return
    try:
        _, message_id, index = callback.data.split(":")
        reply = await backend.quick_reply(message.chat.id, int(message_id), int(index))
    except ValueError:
        await callback.answer()
        return
    except BackendError as error:
        if error.status in (404, 409, 410, 422):
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except TelegramBadRequest:
                pass
            await callback.answer("Этот выбор устарел. Откройте последнее сообщение Дейлы.", show_alert=True)
        else:
            await callback.answer(error.detail if error.status == 429 else messages.backend_unavailable(), show_alert=True)
        return
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await deliver(callback.message, reply)


@router.message(F.content_type.in_({ContentType.VOICE, ContentType.AUDIO, ContentType.VIDEO_NOTE}))
async def voice_message(message: Message, bot: Bot) -> None:
    if not await ensure_linked(message):
        return
    media = message.voice or message.audio or message.video_note
    if media.file_size and media.file_size > MAX_FILE_BYTES:
        await message.answer(messages.file_too_big())
        return
    path = ""
    try:
        async with ChatActionSender.typing(bot=bot, chat_id=message.chat.id):
            with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as temp:
                path = temp.name
            await bot.download(media, destination=path)
            text = await asyncio.to_thread(recognize_audio, path)
    except (ValueError, RuntimeError) as error:
        await message.answer(messages.voice_failed(str(error)))
        return
    except Exception:
        logger.exception("Voice message from %s failed", message.chat.id)
        await message.answer(messages.processing_error())
        return
    finally:
        for leftover in (path, f"{path}.wav"):
            if leftover and os.path.exists(leftover):
                os.unlink(leftover)
    await message.answer(messages.heard(text))
    await ask(message, text)


@router.message(F.photo)
async def photo_message(message: Message, bot: Bot) -> None:
    """A ticket, an invitation or a screenshot of a chat: its text goes on as a message, with the caption."""
    await read_image(message, bot, message.photo[-1], "image/jpeg")


async def read_image(message: Message, bot: Bot, file, mime: str) -> None:
    if getattr(file, "file_size", None) and file.file_size > MAX_IMAGE_BYTES:
        await message.answer(messages.file_too_big())
        return
    if not await ensure_linked(message):
        return
    await message.answer(messages.reading_image())
    try:
        async with ChatActionSender.typing(bot=bot, chat_id=message.chat.id):
            buffer = await bot.download(file)
            text = await backend.image_text(message.chat.id, base64.b64encode(buffer.read()).decode(), mime)
    except BackendError as error:
        await (message.answer(error.detail) if error.status in (422, 429) else report(message, error))
        return
    except Exception:
        logger.exception("Photo from %s failed", message.chat.id)
        await message.answer(messages.processing_error())
        return
    if not text.strip():
        await message.answer(messages.image_empty())
        return
    caption = (message.caption or "").strip()
    await ask(message, f"{caption}\n\nС картинки:\n{text}" if caption else f"С картинки:\n{text}")


@router.message(F.document)
async def document_message(message: Message, bot: Bot) -> None:
    document = message.document
    name = document.file_name or "документ"
    if (document.mime_type or "") in IMAGE_TYPES:
        # A photo sent as a file keeps its quality
        await read_image(message, bot, document, document.mime_type)
        return
    if not name.lower().endswith(DOCUMENT_TYPES):
        await message.answer(messages.unsupported_file())
        return
    if document.file_size and document.file_size > MAX_FILE_BYTES:
        await message.answer(messages.file_too_big())
        return
    if not await ensure_linked(message):
        return
    await message.answer(messages.reading_document(name))
    path = ""
    try:
        async with ChatActionSender.typing(bot=bot, chat_id=message.chat.id):
            with tempfile.NamedTemporaryFile(suffix=os.path.splitext(name)[1].lower(), delete=False) as temp:
                path = temp.name
            await bot.download(document, destination=path)
            text = await asyncio.to_thread(extract_document, path)
    except Exception:
        logger.exception("Document from %s failed", message.chat.id)
        await message.answer(messages.processing_error())
        return
    finally:
        if path and os.path.exists(path):
            os.unlink(path)
    if not text.strip():
        await message.answer(messages.document_empty())
        return
    await ask(message, text)


@router.message(F.chat.type == ChatType.PRIVATE)
async def other_message(message: Message) -> None:
    if await ensure_linked(message):
        await message.answer(messages.unsupported_message())


@router.callback_query(F.data.startswith("rt:"))
async def rate(callback: CallbackQuery) -> None:
    """👍 / 👎 under an answer; pressing the chosen one again removes the rating."""
    if not isinstance(callback.message, Message):
        await callback.answer()
        return
    try:
        _, message_id, value = callback.data.split(":")
        await backend.rate(callback.message.chat.id, int(message_id), int(value))
    except (ValueError, BackendError):
        await callback.answer("Не получилось сохранить оценку", show_alert=True)
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=rated(callback.message.reply_markup, int(message_id), int(value)))
    except TelegramBadRequest:
        pass
    await callback.answer("Спасибо за оценку!" if int(value) else "Оценка снята")


@router.callback_query(F.data.startswith("undo:"))
async def undo(callback: CallbackQuery) -> None:
    if not isinstance(callback.message, Message):
        await callback.answer("Это сообщение устарело — отправьте команду ещё раз", show_alert=True)
        return
    try:
        ids = expand_ids(callback.data.split(":", 1)[1])
        deleted = await backend.undo(callback.message.chat.id, ids)
    except (ValueError, BackendError):
        await callback.answer(messages.backend_unavailable(), show_alert=True)
        return
    try:
        await callback.message.edit_text(f"<s>{callback.message.html_text}</s>\n\n{messages.undone(deleted)}", reply_markup=None)
    except TelegramBadRequest:
        await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Отменено" if deleted else "Уже удалено")


@router.callback_query(F.data.startswith("rc:"))
async def cancel_reminder(callback: CallbackQuery) -> None:
    """"Отменить" under a reminder the assistant set."""
    if not isinstance(callback.message, Message):
        await callback.answer("Это сообщение устарело", show_alert=True)
        return
    try:
        reply = await backend.cancel_reminder(callback.message.chat.id, int(callback.data.split(":")[1]))
    except ValueError:
        await callback.answer(messages.backend_unavailable(), show_alert=True)
        return
    except BackendError as error:
        await callback.answer("Напоминание уже пришло или отменено" if error.status == 404 else messages.backend_unavailable(), show_alert=True)
        return
    markup = callback.message.reply_markup
    rows = []
    for row in markup.inline_keyboard if markup else []:
        remaining = [button for button in row if button.callback_data != callback.data]
        if remaining:
            rows.append(remaining)
    remaining_markup = InlineKeyboardMarkup(inline_keyboard=rows) if rows else None
    try:
        await callback.message.edit_text(f"{callback.message.html_text}\n\n{messages.reminder_cancelled(reply['text'])}", reply_markup=remaining_markup)
    except TelegramBadRequest:
        await callback.message.edit_reply_markup(reply_markup=remaining_markup)
    await callback.answer("Отменено")


async def _show_proposal(callback: CallbackQuery, reply: dict) -> None:
    if reply.get("kind") == "proposal":
        text, keyboard = messages.proposal(reply), proposal_markup(reply)
    else:
        text, keyboard = messages.proposal_closed(reply.get("text") or "Черновик закрыт"), None
    try:
        await callback.message.edit_text(text, reply_markup=keyboard)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("dr:"))
async def draft_action(callback: CallbackQuery) -> None:
    """Buttons under a proposal: add, cancel, choose a task, edit a field or remove a task."""
    if not isinstance(callback.message, Message):
        await callback.answer("Это сообщение устарело — отправьте задачу ещё раз", show_alert=True)
        return
    chat_id = callback.message.chat.id
    parts = callback.data.split(":")
    try:
        draft_id, action = int(parts[1]), parts[2]
        if action == "ok":
            scope = parts[3] if len(parts) > 3 and parts[3] in ("one", "following", "all") else "one"
            reply = await backend.draft_confirm(chat_id, draft_id, scope)
            if reply.get("kind") == "deleted":
                await callback.message.edit_text(f"🗑 <b>{messages.esc(reply['text'])}</b>", reply_markup=None)
                await callback.answer("Удалено ✓")
                return
            if reply.get("kind") not in ("created", "updated"):
                await deliver(callback.message, reply)
                await callback.answer()
                return
            keyboard = result_keyboard(reply, await site.app_url())
            try:
                await callback.message.edit_text(messages.created(reply), reply_markup=keyboard)
            except TelegramBadRequest:
                await callback.message.answer(messages.created(reply), reply_markup=keyboard)
            await callback.answer("Изменено ✓" if reply.get("kind") == "updated" else "Добавлено ✓")
        elif action == "no":
            await _show_proposal(callback, await backend.draft_cancel(chat_id, draft_id))
            await callback.answer("Отменено")
        elif action == "sel":
            index = int(parts[3])
            reply = await backend.draft(chat_id, draft_id)
            events = reply.get("events") or []
            if not 0 <= index < len(events):
                await _show_proposal(callback, reply)
                await callback.answer("Список задач в черновике изменился.", show_alert=True)
                return
            text = f"✏️ <b>Задача {index + 1} из {len(events)}</b>\n\n{messages.event_card(events[index])}"
            await callback.message.edit_text(text, reply_markup=proposal_item_keyboard(draft_id, index))
            await callback.answer()
        elif action == "back":
            await _show_proposal(callback, await backend.draft(chat_id, draft_id))
            await callback.answer()
        elif action == "e":
            data = await backend.draft_edit(chat_id, draft_id, int(parts[3]), parts[4])
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except TelegramBadRequest:
                pass
            await callback.message.answer(messages.edit_prompt(data), reply_markup=ForceReply(input_field_placeholder=data["prompt"][:64]))
            await callback.answer()
        elif action == "to":
            reply = await backend.draft(chat_id, draft_id)
            if reply.get("kind") != "proposal" or not messages.target_title(reply):
                await _show_proposal(callback, reply)
                await callback.answer("Дополнительные календари сейчас недоступны.", show_alert=True)
                return
            if len(parts) > 3:
                chosen = reply.get("calendars") or []
                slug = parts[3]
                if not any(option["slug"] == slug for option in reply["targets"]):
                    await _show_proposal(callback, reply)
                    await callback.answer("Этот календарь больше не подключён.", show_alert=True)
                    return
                reply = await backend.draft_calendars(chat_id, draft_id, [item for item in chosen if item != slug] if slug in chosen else [*chosen, slug])
            # The checkboxes stay open for more presses; "Готово" returns to the proposal buttons
            try:
                await callback.message.edit_text(messages.proposal(reply), reply_markup=targets_keyboard(draft_id, reply.get("targets") or [], reply.get("calendars") or []))
            except TelegramBadRequest:
                pass
            await callback.answer("Запомню этот выбор" if len(parts) > 3 else "Куда ещё добавить задачи?")
        elif action == "rm":
            await _show_proposal(callback, await backend.draft_remove(chat_id, draft_id, int(parts[3])))
            await callback.answer("Убрано")
        else:
            await callback.answer()
    except (IndexError, ValueError):
        await callback.answer()
    except BackendError as error:
        if error.status == 410:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except TelegramBadRequest:
                pass
            await callback.answer("Этот черновик уже обработан", show_alert=True)
        elif error.status == 422:
            text = "Этот календарь больше не подключён" if len(parts) > 2 and parts[2] == "to" else "Это действие сейчас недоступно"
            await callback.answer(text, show_alert=True)
        else:
            await callback.answer("Telegram не подключён к Dayla" if error.not_linked else messages.backend_unavailable(), show_alert=True)
