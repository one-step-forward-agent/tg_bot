"""Render and handle the assistant's private task, invitation and send-draft cards."""

import re
from urllib.parse import urlsplit

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.keyboards import public_url
from bot.services import site
from bot.services.backend import BackendError, backend
from bot.templates import messages

router = Router(name="social")
KINDS = {"friend_task", "friend_invite", "team_task", "team_invite", "team_setup", "send_draft", "send_drafts"}
_IDENTITY = {
    "friend_task": ("friend-tasks", "task_id"),
    "friend_invite": ("friends", "friend_id"),
    "team_task": ("team-tasks", "task_id"),
    "send_draft": ("send-drafts", "draft_id"),
}
_LABELS = {
    "friend-tasks": {
        "accept": "Принять", "reject": "Отклонить", "start": "Начал(а)",
        "cancel": "Отменить поручение", "check_on": "Включить контроль", "check_off": "Выключить контроль",
    },
    "friends": {"accept": "Добавить в друзья", "decline": "Отклонить"},
    "team-tasks": {
        "accept": "Принять", "reject": "Отклонить", "start": "Начать выполнение",
        "done": "Отметить выполненной", "check_on": "Включить контроль", "check_off": "Выключить контроль",
    },
    "send-drafts": {"send": "Отправить поручение", "cancel": "Отменить черновик"},
}


def _id(value) -> bool:
    return type(value) is int and 0 < value <= 2_147_483_647


def _link(app_url: str | None, path: str) -> str | None:
    base = public_url(app_url)
    return f"{base.rstrip('/')}{path}" if base else None


def _open_button(label: str, url: str | None) -> InlineKeyboardButton | None:
    return InlineKeyboardButton(text=label, url=url) if url else None


def _action(section: str, item_id: int, action: str, label: str, offset: int | None = None) -> InlineKeyboardButton:
    suffix = f":{offset}" if offset is not None else ""
    return InlineKeyboardButton(text=label, callback_data=f"social:{section}:{item_id}:{action}{suffix}")


def _draft_label(card: dict) -> str:
    if card.get("type") == "team_setup":
        return "Создать команду и проект, пригласить друга"
    match card.get("operation"):
        case "share":
            return "Открыть доступ"
        case "edit":
            return "Подтвердить изменение"
        case "cancel":
            return "Подтвердить отмену поручения"
    return "Поставить напоминание" if card.get("type") == "friend_reminder" else "Отправить поручение"


def keyboard(card: dict, app_url: str | None = None) -> InlineKeyboardMarkup | None:
    kind = card.get("kind")
    if kind not in KINDS:
        return None
    actions = card.get("actions") or []
    team_id = card.get("team_id")
    event_id = card.get("calendar_event_id")
    team_url = _link(app_url, f"/app/teams/{team_id}?tab=tasks") if _id(team_id) else None
    rows = []
    offered_days = False
    section, id_key = _IDENTITY.get(kind, ("", ""))
    item_id = card.get(id_key)
    if _id(item_id):
        buttons = []
        for action in dict.fromkeys(actions):
            label = _LABELS[section].get(action)
            if not label:
                continue
            if section == "team-tasks" and action == "accept":
                needs_schedule = card.get("needs_schedule")
                if needs_schedule is None:
                    needs_schedule = not any(card.get(field) for field in ("scheduled_day", "start_at", "deadline_at"))
                if needs_schedule:
                    offered_days = True
                    rows.append([
                        _action(section, item_id, action, "Принять на сегодня", 0),
                        _action(section, item_id, action, "Принять на завтра", 1),
                    ])
                    continue
            if section == "send-drafts" and action == "send":
                label = _draft_label(card)
            elif section == "friend-tasks" and action == "cancel" and card.get("reminder"):
                label = "Отменить напоминание"
            buttons.append(_action(section, item_id, action, label))
        rows.extend(buttons[index:index + 2] for index in range(0, len(buttons), 2))
    link_button = None
    if kind == "team_invite":
        try:
            path = urlsplit(card.get("join_url") or "").path
        except ValueError:
            path = ""
        if re.fullmatch(r"/app/join/[A-Za-z0-9_-]+", path):
            link_button = _open_button("Открыть приглашение", _link(app_url, path))
    elif kind == "team_setup":
        link_button = _open_button("Открыть команду", team_url)
    elif kind in {"friend_task", "team_task"} and _id(event_id):
        link_button = _open_button("Открыть задачу в календаре", _link(app_url, f"/app/events/{event_id}"))
    elif offered_days:
        link_button = _open_button("Выбрать другой день на сайте", team_url)
    elif kind == "send_draft" and "edit" in actions:
        link_button = _open_button("Изменить черновик на сайте", _link(app_url, "/app/assistant"))
    if link_button:
        rows.append([link_button])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def card_text(card: dict, markup: InlineKeyboardMarkup | None = None) -> str:
    text = card.get("text") or ""
    if card.get("kind") == "team_invite" and markup:
        path = urlsplit(markup.inline_keyboard[0][0].url).path
        lines = text.splitlines()
        if lines and lines[-1].endswith(path):
            text = "\n".join(lines[:-1])
    encoded = text.encode("utf-16-le")
    limit = messages.MESSAGE_LIMIT * 2
    if len(encoded) > limit:
        text = encoded[:limit - 2].decode("utf-16-le", errors="ignore") + "…"
    return messages.answer(text).removeprefix("💬 ")


async def deliver(message, card: dict, app_url: str | None) -> None:
    cards = [card]
    if card["kind"] == "send_drafts":
        if card.get("text"):
            await message.answer(card_text(card))
        cards = card.get("drafts") or []
    for item in cards:
        markup = keyboard(item, app_url)
        await message.answer(card_text(item, markup), reply_markup=markup)


@router.callback_query(F.data.startswith("social:"))
async def act(callback: CallbackQuery) -> None:
    message = callback.message
    if not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE or message.chat.id != callback.from_user.id:
        await callback.answer("Откройте это поручение в личном чате с Дейлой.", show_alert=True)
        return
    try:
        _, section, raw_id, action, *rest = callback.data.split(":")
        item_id = int(raw_id)
        if not _id(item_id) or action not in _LABELS.get(section, {}) or (
            rest and not (section == "team-tasks" and action == "accept" and rest in (["0"], ["1"]))
        ):
            raise ValueError
        schedule = {"day_offset": int(rest[0])} if rest else None
    except (ValueError, AttributeError):
        await callback.answer("Кнопка устарела. Откройте актуальную карточку.", show_alert=True)
        return
    try:
        result = await backend.social_action(message.chat.id, section, item_id, action, schedule)
    except BackendError as error:
        detail = error.detail if error.status in (404, 409, 422) else "Действие не выполнено. Попробуйте ещё раз."
        await callback.answer(detail[:180], show_alert=True)
        return
    if result.get("kind") == "answer":
        await callback.answer((result.get("text") or "Действие не выполнено.")[:180], show_alert=True)
        return
    app_url = await site.app_url()
    try:
        await message.edit_text(card_text(result), reply_markup=keyboard(result, app_url))
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error).lower():
            await callback.answer("Действие выполнено. Откройте актуальную карточку.", show_alert=True)
            return
    await callback.answer()
