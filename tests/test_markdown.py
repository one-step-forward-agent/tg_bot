"""Assert MarkdownV2 strings and actual serialized Telegram requests, offline."""

from unittest.mock import AsyncMock

import pytest
from aiogram.enums import ParseMode
from aiogram.types import BufferedInputFile, MessageEntity

from bot.formatting import to_markdown
from bot.handlers import notifications
from bot.main import create_bot
from bot.templates import messages
from tests.test_ui import event


@pytest.mark.parametrize("source, expected", [
    ("<b>Задачи за день</b>\n<b>Выполнено 3 из 5 · 60%</b>\n<code>▓▓▓▓▓▓░░░░</code>",
     "*Задачи за день*\n*Выполнено 3 из 5 · 60%*\n`▓▓▓▓▓▓░░░░`"),
    ("<i>Курсив</i> и <s>отмена</s>", "_\rКурсив_\r и ~отмена~"),
    ("<u><i>both</i></u>", "__\r_\rboth_\r__\r"),
    ("&lt;literal&gt; &amp; &#x27;quotes&#x27;", "<literal\\> & 'quotes'"),
    ("_*[]()~`>#+-=|{}.!\\", "\\_\\*\\[\\]\\(\\)\\~\\`\\>\\#\\+\\-\\=\\|\\{\\}\\.\\!\\\\"),
    ("<code>a_b * 2 = `x` \\path</code>", "`a_b * 2 = \\`x\\` \\\\path`"),
    ("<pre>line_1\n\n  a * b &lt; c</pre>", "```\nline_1\n\n  a * b < c\n```"),
    ('<pre><code class="language-python">print("x")</code></pre>', '```python\nprint("x")\n```'),
    ('<a href="https://example.test/a_(b)?q=1&amp;x=2">file_name</a>',
     '[file\\_name](https://example.test/a_(b\\)?q=1&x=2)'),
    ('<a href="tg://user?id=42">User</a>', '[User](tg://user?id=42)'),
    ('<tg-emoji emoji-id="123">🙂</tg-emoji>', '![🙂](tg://emoji?id=123)'),
    ('<span class="tg-spoiler">hidden!</span>', '||hidden\\!||'),
    ('<blockquote>first\nsecond</blockquote>', '>first\n>second'),
])
def test_exact_markdown_v2_output(source, expected):
    assert to_markdown(source) == expected


async def test_real_bot_serializes_sends_edits_and_captions_as_markdown(monkeypatch):
    bot = create_bot()
    request = AsyncMock(return_value="sent")
    monkeypatch.setattr(bot.session, "make_request", request)
    source = '<b>Report [v1]</b>\n<code>file_name.py</code> — Done!'
    expected = '*Report \\[v1\\]*\n`file_name.py` — Done\\!'
    try:
        assert bot.default.parse_mode == ParseMode.MARKDOWN_V2
        await bot.send_message(7, source)
        await bot.edit_message_text(source, chat_id=7, message_id=1)
        await bot.send_document(7, BufferedInputFile(b"test", filename="test.txt"), caption=source)
        await bot.edit_message_caption(chat_id=7, message_id=2, caption=source)
        for call in request.await_args_list:
            payload = call.args[1].model_dump(exclude_none=True)
            assert payload["parse_mode"] == "MarkdownV2"
            assert payload.get("text", payload.get("caption")) == expected
            assert "<b>" not in str(payload) and "<code>" not in str(payload)
        request.reset_mock()
        # Native Markdown and explicit plain text bypass the legacy template reader.
        await bot.send_message(7, "*Native* \\!", parse_mode=ParseMode.MARKDOWN_V2)
        assert request.call_args.args[1].text == "*Native* \\!"
        await bot.send_message(7, "<literal> *raw*", parse_mode=None)
        assert request.call_args.args[1].text == "<literal> *raw*"
        assert request.call_args.args[1].parse_mode is None
        # Entities explicitly supplied by a caller must not be reinterpreted as markup.
        await bot.send_message(7, "raw_text", entities=[MessageEntity(type="bold", offset=0, length=3)])
        assert request.call_args.args[1].parse_mode is None
        assert request.call_args.args[1].text == "raw_text"
    finally:
        await bot.session.close()


async def test_model_markdown_and_dynamic_titles_reach_telegram_as_markdown(monkeypatch):
    bot = create_bot()
    request = AsyncMock(return_value="sent")
    monkeypatch.setattr(bot.session, "make_request", request)
    try:
        await bot.send_message(7, messages.answer("**Важно**\n- файл `report_v1.py`\n[ссылка](https://example.test/a_(b))"))
        payload = request.call_args.args[1]
        assert payload.parse_mode == ParseMode.MARKDOWN_V2
        assert '*Важно*' in payload.text and '`report_v1.py`' in payload.text
        assert '[ссылка](https://example.test/a_(b\\))' in payload.text
        await bot.send_message(7, messages.event_card(event(title="A_[x] *name* <tag> & test!")))
        payload = request.call_args.args[1]
        assert '*A\\_\\[x\\] \\*name\\* <tag\\> & test\\!*' in payload.text
        assert '<b>' not in payload.text
    finally:
        await bot.session.close()


async def test_backend_notifications_and_attached_reminders_send_markdown(monkeypatch):
    bot = create_bot()
    request = AsyncMock(return_value="sent")
    monkeypatch.setattr(bot.session, "make_request", request)
    ack = AsyncMock()
    monkeypatch.setattr(notifications.backend, "ack_notification", ack)
    monkeypatch.setattr(notifications.backend, "notification_file", AsyncMock(return_value=b"test"))
    text = "🌙 <b>Итоги дня</b>\n<b>Выполнено 3 из 5 · 60%</b>\n<code>▓▓▓▓▓▓░░░░</code>"
    expected = "🌙 *Итоги дня*\n*Выполнено 3 из 5 · 60%*\n`▓▓▓▓▓▓░░░░`"
    try:
        await notifications.deliver(bot, {"id": 7, "chat_id": 5, "kind": "evening", "text": text, "payload": {"event_ids": []}})
        method = request.call_args.args[1]
        assert method.text == expected and method.parse_mode == ParseMode.MARKDOWN_V2
        ack.assert_awaited_once_with(7, ok=True)
        await notifications.deliver(bot, {"id": 8, "chat_id": 5, "kind": "custom", "text": text, "payload": {"file": {"name": "test.txt"}}})
        method = request.call_args.args[1]
        assert method.caption == expected and method.parse_mode == ParseMode.MARKDOWN_V2
        ack.assert_awaited_with(8, ok=True)
    finally:
        await bot.session.close()
