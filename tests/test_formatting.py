"""Offline rendering and transport regressions; no Telegram or backend requests."""

import inspect
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.formatting import FormattingMiddleware, split_html, text_length
from bot.handlers import chat, notifications
from bot.i18n import using
from bot.services.backend import BackendError
from bot.templates import messages
from tests.test_ui import event, fake_callback, fake_message, proposal_reply


class TelegramHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags = []
        self.text = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        assert tag in {"b", "i", "s", "u", "a", "code", "pre"}
        if tag in {"code", "pre"}:
            assert not self.tags, "Code cannot overlap with emphasis or links"
        else:
            assert not {"code", "pre"}.intersection(self.tags)
        if tag == "a":
            assert "a" not in self.tags
            self.links.append(dict(attrs)["href"])
        self.tags.append(tag)

    def handle_endtag(self, tag):
        assert self.tags and self.tags.pop() == tag

    def handle_data(self, data):
        self.text.append(data)


def parsed(text):
    parser = TelegramHTML()
    parser.feed(text)
    parser.close()
    assert not parser.tags
    return parser


@pytest.mark.parametrize("source, expected", [
    ("[**Ссылка**](https://example.test/a__b__?q=1&x=2)", '<a href="https://example.test/a__b__?q=1&amp;x=2"><b>Ссылка</b></a>'),
    ("[Wiki](https://example.test/Article_(topic))", '<a href="https://example.test/Article_(topic)">Wiki</a>'),
    ("https://example.test/__file__/_part_", "https://example.test/__file__/_part_"),
    ("**https://example.test/page**", "<b>https://example.test/page</b>"),
    ("`[link](https://example.test) **literal**`", "<code>[link](https://example.test) **literal**</code>"),
    ("***Важно***", "<b><i>Важно</i></b>"),
    ("**Первая\nвторая**", "<b>Первая\nвторая</b>"),
    ("### file_name ###", "<b>file_name</b>"),
    ("```python\na < b\n\n  **literal**\n```", "<pre>a &lt; b\n\n  **literal**</pre>"),
    ("~~~\na & b\n~~~", "<pre>a &amp; b</pre>"),
    ("```\nunclosed <code>", "<pre>unclosed &lt;code&gt;</pre>"),
    ("<b>user HTML</b> & text", "&lt;b&gt;user HTML&lt;/b&gt; &amp; text"),
    ("\x000\x00 **ok**", "0 <b>ok</b>"),
])
def test_markdown_preserves_content_and_links(source, expected):
    rendered = messages.rich(source)
    parsed(rendered)
    assert rendered == expected


@pytest.mark.parametrize("source", [
    "**before `a < b` after**", "# `config_name`", "[see `code`](https://example.test)",
    "**жирный *и** курсив*", "_italic **bold**_", "[x](javascript:alert(1))",
    "[x](https://example.test/\"onclick=\"x)",
])
def test_nested_and_malformed_markdown_is_valid_telegram_html(source):
    parsed(messages.rich(source))


@pytest.mark.parametrize("language", ["ru", "en"])
def test_message_catalogue(language):
    value = 'Имя <tag> & "name" 🗓'
    item = event(value, location=value, recurrence="по пятницам")
    plan = {"title": value, "days": [{"label": value, "events": [item]}]}
    with using(language):
        # All zero-argument message/error templates, plus templates with optional arguments.
        texts = [function() for _, function in inspect.getmembers(messages, inspect.isfunction)
                 if function.__module__ == messages.__name__
                 and not any(p.default is inspect.Parameter.empty
                             for p in inspect.signature(function).parameters.values())]
        texts += [
            messages.event_card(item), messages.proposal(proposal_reply(answer=value)),
            messages.created({"events": [item], "note": value, "answer": value}),
            messages.agenda(plan), messages.done_list(plan), messages.move_list(plan),
            messages.move_ask(item), messages.move_days(item),
            messages.moved({"text": value, "events": [item]}),
            messages.delete_proposal({"count": 1, "title": value, "events": [item]}),
            messages.completed({"text": value, "events": [item]}),
            messages.help_sections({"sections": [{"title": value, "examples": [value]}]}),
            messages.advice({"items": [{"title": value, "text": value}]}),
            messages.topic({"title": value, "text": value}),
            messages.linked({"email": value, "name": value}),
            messages.welcome_back({"name": value}), messages.edit_prompt({"prompt": value, "title": value}),
            messages.research_question({"text": value}), messages.research_answered(value),
            messages.answer(value), messages.friend_card({"text": value}), messages.not_found(value),
            messages.heard(value), messages.reading_file(value), messages.voice_failed(value),
            messages.reminder_set({"text": value}), messages.reminder_cancelled(value),
            messages.group_help(value), messages.group_not_linked(value), messages.group_no_context(value),
            messages.welcome_unlinked(True), messages.welcome_unlinked(False), messages.proposal_closed(value),
        ]
        for text in texts:
            if isinstance(text, str):
                parsed(text)
        assert messages.esc(0) == "0"


@pytest.mark.parametrize("text", [
    "<b>" + "Текст &amp; 🗓 " * 1000 + "</b>",
    '<a href="https://example.test?q=1&amp;x=2"><i>' + "word " * 2000 + "</i></a>",
    "<pre>" + "  code &lt;tag&gt;\n" * 1000 + "</pre>",
    "a" * 4095 + "🗓" + "b" * 5000,
], ids=["unicode", "nested-link", "pre", "emoji-boundary"])
def test_long_html_splits_losslessly(text):
    chunks = split_html(text)
    assert len(chunks) > 1
    assert all(0 < text_length("".join(parsed(chunk).text)) <= 4096 for chunk in chunks)
    assert "".join("".join(parsed(chunk).text) for chunk in chunks) == "".join(parsed(text).text)


async def test_transport_splits_sends_and_edits_and_preserves_buttons():
    bot = Bot("123456:test-token", default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN_V2))
    request = AsyncMock(return_value="result")
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="OK", callback_data="ok")]])
    middleware = FormattingMiddleware()
    try:
        method = SendMessage(chat_id=7, message_thread_id=9, text="<b>" + "x" * 9000 + "</b>", reply_markup=keyboard)
        assert await middleware(request, bot, method) == "result"
        parts = [call.args[1] for call in request.await_args_list]
        assert len(parts) == 3
        assert all(part.chat_id == 7 and part.message_thread_id == 9 for part in parts)
        assert all(part.reply_markup is None for part in parts[:-1])
        assert parts[-1].reply_markup == keyboard
        assert all(part.parse_mode == ParseMode.MARKDOWN_V2 for part in parts)
        assert parts[0].text == "*" + "x" * 4096 + "*"
        assert method.text == "<b>" + "x" * 9000 + "</b>"
        request.reset_mock()
        method = EditMessageText(chat_id=7, message_id=3, text="<i>" + "x" * 5000 + "</i>", reply_markup=keyboard)
        await middleware(request, bot, method)
        first, second = [call.args[1] for call in request.await_args_list]
        assert isinstance(first, EditMessageText) and first.reply_markup == keyboard
        assert isinstance(second, SendMessage) and second.reply_markup is None
        assert first.text == "_\r" + "x" * 4096 + "_\r"
        assert second.text == "_\r" + "x" * 904 + "_\r"
        assert first.parse_mode == second.parse_mode == ParseMode.MARKDOWN_V2
    finally:
        await bot.session.close()


async def test_callback_alerts_have_no_html_and_fit_the_limit():
    bot = Bot("123456:test-token")
    request = AsyncMock()
    try:
        await FormattingMiddleware()(request, bot, AnswerCallbackQuery(callback_query_id="id", text="🗓" * 200))
        assert text_length(request.call_args.args[1].text) <= 200
        plain = SendMessage(chat_id=7, text="<literal>", parse_mode=None)
        await FormattingMiddleware()(request, bot, plain)
        assert request.call_args.args[1] is plain
    finally:
        await bot.session.close()


async def test_backend_errors_are_escaped(monkeypatch):
    message = fake_message()
    monkeypatch.setattr(chat.backend, "chat", AsyncMock(side_effect=BackendError(429, "Limit <10> & wait")))
    # Avoid ChatActionSender contacting Telegram.
    context = AsyncMock()
    monkeypatch.setattr(chat.ChatActionSender, "typing", lambda **kwargs: context)
    await chat.ask(message, "hello")
    assert message.answer.call_args.args[0] == "Limit &lt;10&gt; &amp; wait"


async def test_research_answer_keeps_paragraphs(monkeypatch):
    callback = fake_callback("rq:7:skip:42", text="<b>Question</b>\nFirst paragraph\n\nSecond &amp; third")
    monkeypatch.setattr(chat.backend, "answer_question", AsyncMock())
    await chat.research_answer(callback)
    text = callback.message.edit_text.call_args.args[0]
    assert "Second &amp; third" in text
    parsed(text)


async def test_notification_caption_updates_and_long_caption_fallback():
    message = fake_message()
    message.caption = "Reminder"
    message.html_caption = "<b>Reminder</b>"
    message.edit_caption = AsyncMock()
    await notifications.append_result(message, "<i>Done</i>")
    message.edit_caption.assert_awaited_once_with(caption="<b>Reminder</b>\n\n<i>Done</i>", reply_markup=None)
    message.edit_text.assert_not_awaited()
    message.html_caption = "x" * 1024
    await notifications.append_result(message, "<i>Done</i>")
    message.answer.assert_awaited_once_with("<i>Done</i>")
    message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
    message.caption = None
    message.document = SimpleNamespace(file_id="test")
    await notifications.append_result(message, "<i>Done</i>")
    assert message.edit_caption.call_args.kwargs["caption"] == "<i>Done</i>"


async def test_friend_notifications_use_the_card_renderer(monkeypatch):
    bot = SimpleNamespace(send_message=AsyncMock())
    monkeypatch.setattr(notifications.backend, "ack_notification", AsyncMock())
    await notifications.deliver(bot, {
        "id": 7, "chat_id": 5, "kind": "friend", "text": "old backend HTML",
        "payload": {"card": {"text": "**Task** <test> & details"}},
    })
    text = bot.send_message.call_args.args[1]
    assert text == "<b>Task</b> &lt;test&gt; &amp; details"
    parsed(text)


@pytest.mark.parametrize("text, caption", [
    ("<b>" + "&amp;" * 1024 + "</b>", True),
    ("🗓" * 513, False),
], ids=["escaped-caption", "emoji-overflow"])
async def test_file_caption_limits_use_visible_text(monkeypatch, text, caption):
    bot = SimpleNamespace(send_message=AsyncMock(), send_document=AsyncMock())
    monkeypatch.setattr(notifications.backend, "notification_file", AsyncMock(return_value=b"test"))
    await notifications.send_with_file(bot, {"id": 7, "chat_id": 5, "text": text, "kind": "custom"}, {"name": "test.txt"})
    assert ("caption" in bot.send_document.call_args.kwargs) == caption
    assert bot.send_message.await_count == (0 if caption else 1)


async def test_registered_middleware_handles_bot_calls_without_network(monkeypatch):
    from bot.main import create_bot

    bot = create_bot()
    request = AsyncMock(return_value="sent")
    monkeypatch.setattr(bot.session, "make_request", request)
    try:
        assert await bot.send_message(7, "<b>" + "x" * 5000 + "</b>") == "sent"
        assert request.await_count == 2
        for call in request.await_args_list:
            assert call.args[1].parse_mode == ParseMode.MARKDOWN_V2
            assert "<b>" not in call.args[1].text
    finally:
        await bot.session.close()
