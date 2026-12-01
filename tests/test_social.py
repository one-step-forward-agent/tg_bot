from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from aiogram.types import Message

from bot.handlers import chat, notifications, social
from bot.services.backend import BackendError, DaylaBackend

APP_URL = "https://deyla.example"


def buttons(markup):
    return [button for row in markup.inline_keyboard for button in row]


def team_card(**values):
    return {
        "kind": "team_task", "task_id": 41, "team_id": 9, "role": "assignee",
        "actions": ["accept", "reject"], "text": "**Проверить <смету> & стоимость**",
        **values,
    }


def callback(data, chat_type="private", author=100):
    message = MagicMock(spec=Message)
    message.chat = SimpleNamespace(type=chat_type, id=100)
    message.edit_text = AsyncMock()
    return SimpleNamespace(data=data, message=message, from_user=SimpleNamespace(id=author), answer=AsyncMock())


def test_notification_with_deadline_has_direct_accept_and_decline():
    markup = notifications.keyboard_for({
        "kind": "friend",
        "payload": {"card": team_card(deadline_at="2030-12-03T17:00:00+00:00")},
    }, APP_URL)
    assert [(button.text, button.callback_data) for button in buttons(markup)] == [
        ("Принять", "social:team-tasks:41:accept"),
        ("Отклонить", "social:team-tasks:41:reject"),
    ]


def test_only_undated_task_offers_work_days_and_site_picker():
    markup = social.keyboard(team_card(needs_schedule=True), APP_URL)
    assert [button.callback_data for button in buttons(markup) if button.callback_data] == [
        "social:team-tasks:41:accept:0", "social:team-tasks:41:accept:1", "social:team-tasks:41:reject",
    ]
    assert buttons(markup)[-1].url == f"{APP_URL}/app/teams/9?tab=tasks"
    assert all(len((button.callback_data or "").encode()) <= 64 for button in buttons(markup))


def test_execution_check_has_a_real_start_action_and_quick_replies_keep_the_team_index():
    from bot.keyboards import contextual_reply_keyboard

    markup = notifications.keyboard_for({
        "kind": "friend_start",
        "payload": {"card": team_card(actions=["start"])},
    }, APP_URL)
    assert [button.callback_data for button in buttons(markup)] == ["social:team-tasks:41:start"]
    options = contextual_reply_keyboard({
        "message_id": 42,
        "trusted_quick_replies": True,
        "replies": ["Как другу", "В команде @qa", "Создать команду и проект"],
        "assignment_choices": [{}, {"team_name": "Проверка релиза", "team_tag": "qa"}, {}],
    })
    team = buttons(options)[1]
    assert team.text == "В команде @qa · Проверка релиза"
    assert team.callback_data == "ar:42:1"


def test_long_social_card_fits_telegram_with_its_confirmation():
    card = team_card(text="**Проверить смету**\n" + "📎" * 5000, deadline_at="2030-12-03T17:00:00+00:00")
    text = social.card_text(card)
    assert text.startswith("<b>Проверить смету</b>") and text.endswith("…")
    assert len(text.encode("utf-16-le")) // 2 < 4096
    assert buttons(social.keyboard(card))[0].text == "Принять"


async def test_social_choices_use_correct_backend_payload_and_update_card(monkeypatch):
    action = AsyncMock(return_value=team_card(actions=[], calendar_event_id=7))
    monkeypatch.setattr(social.backend, "social_action", action)
    monkeypatch.setattr(social.site, "app_url", AsyncMock(return_value=APP_URL))
    for suffix, payload in (("accept", None), ("accept:1", {"day_offset": 1}), ("reject", None)):
        query = callback(f"social:team-tasks:41:{suffix}")
        await social.act(query)
        action.assert_awaited_with(100, "team-tasks", 41, suffix.split(":")[0], payload)
        text, = query.message.edit_text.call_args.args
        assert "<b>Проверить &lt;смету&gt; &amp; стоимость</b>" == text
        assert buttons(query.message.edit_text.call_args.kwargs["reply_markup"])[0].url == f"{APP_URL}/app/events/7"


async def test_stale_and_non_private_actions_do_not_edit_the_card(monkeypatch):
    action = AsyncMock(side_effect=BackendError(409, "Поручение уже обработано"))
    monkeypatch.setattr(social.backend, "social_action", action)
    group = callback("social:team-tasks:41:accept", chat_type="group")
    await social.act(group)
    wrong_user = callback("social:team-tasks:41:accept", author=123)
    await social.act(wrong_user)
    action.assert_not_awaited()
    stale = callback("social:team-tasks:41:accept")
    await social.act(stale)
    stale.answer.assert_awaited_once_with("Поручение уже обработано", show_alert=True)
    stale.message.edit_text.assert_not_awaited()


async def test_send_draft_requires_confirmation_and_has_working_invitation_link(monkeypatch):
    monkeypatch.setattr(social.site, "app_url", AsyncMock(return_value=APP_URL))
    message = SimpleNamespace(answer=AsyncMock())
    await chat.deliver(message, {
        "kind": "send_draft", "draft_id": 4, "type": "team_setup", "text": "Подтвердить?",
        "actions": ["send", "cancel"],
    })
    markup = message.answer.call_args.kwargs["reply_markup"]
    assert [button.callback_data for button in buttons(markup)] == ["social:send-drafts:4:send", "social:send-drafts:4:cancel"]
    assert buttons(markup)[0].text == "Создать команду и проект, пригласить друга"
    invite = {"kind": "team_invite", "join_url": f"{APP_URL}/app/join/Signed-token_1"}
    assert buttons(social.keyboard(invite, APP_URL))[0].url == invite["join_url"]


async def test_social_client_uses_existing_private_chat_api(monkeypatch):
    client = DaylaBackend()
    request = AsyncMock(return_value={"kind": "friend_task"})
    monkeypatch.setattr(client, "_request", request)
    assert await client.social_action(100, "friend-tasks", 41, "accept") == {"kind": "friend_task"}
    request.assert_awaited_once_with("POST", "/internal/bot/chat/100/friend-tasks/41/accept", None)
