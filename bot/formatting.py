"""Send Telegram MarkdownV2, adapting existing templates and backend notification text."""

import html
import re
from html.parser import HTMLParser

from aiogram.client.default import Default
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.enums import ParseMode
from aiogram.methods import AnswerCallbackQuery, EditMessageCaption, EditMessageText, SendDocument, SendMessage


def markdown_escape(text: str) -> str:
    return re.sub(r"([\\_*\[\]()~`>#+\-=|{}.!])", r"\\\1", text)


class _Markdown(HTMLParser):
    """Compatibility reader for existing trusted templates; its output is MarkdownV2."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.frames: list[tuple[str, dict, list[str]]] = [("", {}, [])]

    def handle_starttag(self, tag, attrs):
        self.frames.append((tag, dict(attrs), []))

    def handle_endtag(self, tag):
        if len(self.frames) == 1 or self.frames[-1][0] != tag:
            raise ValueError("Unbalanced template markup")
        _, attrs, parts = self.frames.pop()
        value = "".join(parts)
        in_pre = any(parent == "pre" for parent, _, _ in self.frames)
        if tag in {"b", "strong"}:
            value = f"*{value}*"
        elif tag in {"i", "em"}:
            value = f"_\r{value}_\r"
        elif tag in {"u", "ins"}:
            value = f"__\r{value}__\r"
        elif tag in {"s", "strike", "del"}:
            value = f"~{value}~"
        elif tag == "tg-spoiler" or (tag == "span" and attrs.get("class") == "tg-spoiler"):
            value = f"||{value}||"
        elif tag == "code":
            if in_pre:
                language = attrs.get("class", "").removeprefix("language-")
                self.frames[-1][1]["language"] = language
            else:
                value = f"`{value}`"
        elif tag == "pre":
            language = attrs.get("language", "")
            language = language if re.fullmatch(r"[\w+-]*", language) else ""
            value = f"```{language}\n{value}\n```"
        elif tag == "a":
            url = str(attrs.get("href") or "").replace("\\", "\\\\").replace(")", "\\)")
            value = f"[{value}]({url})"
        elif tag == "tg-emoji":
            emoji_id = str(attrs.get("emoji-id") or "")
            if emoji_id.isdecimal():
                value = f"![{value}](tg://emoji?id={emoji_id})"
        elif tag == "blockquote":
            value = "\n".join(">" + line for line in value.split("\n"))
            if "expandable" in attrs:
                value += "||"
        self.frames[-1][2].append(value)

    def handle_data(self, data):
        if any(tag in {"code", "pre"} for tag, _, _ in self.frames):
            value = data.replace("\\", "\\\\").replace("`", "\\`")
        else:
            value = markdown_escape(data)
        self.frames[-1][2].append(value)


def to_markdown(text: str) -> str:
    """Produce Telegram MarkdownV2 from the existing template/notification format."""
    parser = _Markdown()
    parser.feed(text)
    parser.close()
    if len(parser.frames) != 1:
        raise ValueError("Unbalanced template markup")
    return "".join(parser.frames[0][2])


def text_length(text: str) -> int:
    # Telegram entity offsets use UTF-16; counting this way also leaves room for emoji.
    return len(text.encode("utf-16-le")) // 2


class _Chunks(HTMLParser):
    def __init__(self, limit: int):
        super().__init__(convert_charrefs=True)
        self.limit = limit
        self.parts: list[str] = []
        self.tags: list[tuple[str, str]] = []
        self.size = 0
        self.chunks: list[str] = []

    def flush(self) -> None:
        if self.size:
            self.chunks.append("".join(self.parts) + "".join(f"</{tag}>" for tag, _ in reversed(self.tags)))
            self.parts = [opening for _, opening in self.tags]
            self.size = 0

    def handle_starttag(self, tag, attrs) -> None:
        opening = self.get_starttag_text()
        self.tags.append((tag, opening))
        self.parts.append(opening)

    def handle_endtag(self, tag) -> None:
        if not self.tags or self.tags[-1][0] != tag:
            raise ValueError("Unbalanced Telegram HTML")
        self.tags.pop()
        self.parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        while data:
            room = self.limit - self.size
            cut, used = 0, 0
            for char in data:
                width = 2 if ord(char) > 0xFFFF else 1
                if used + width > room:
                    break
                used += width
                cut += 1
            if cut < len(data):
                # Prefer a complete line or word while keeping all whitespace.
                boundary = data.rfind("\n", 0, cut) + 1
                if boundary < cut // 2:
                    boundary = data.rfind(" ", 0, cut) + 1
                if boundary >= max(1, cut // 2):
                    cut = boundary
            if cut:
                part, data = data[:cut], data[cut:]
                self.parts.append(html.escape(part, quote=False))
                self.size += text_length(part)
            if data:
                self.flush()


def split_html(text: str, limit: int = 4096) -> list[str]:
    """Split trusted Telegram HTML, closing and reopening formatting between messages."""
    if limit < 2:
        raise ValueError("The limit must fit a UTF-16 surrogate pair")
    parser = _Chunks(limit)
    parser.feed(text)
    parser.close()
    if parser.tags:
        raise ValueError("Unbalanced Telegram HTML")
    parser.flush()
    return parser.chunks or [text]


class FormattingMiddleware(BaseRequestMiddleware):
    async def __call__(self, make_request, bot, method):
        if isinstance(method, AnswerCallbackQuery) and method.text:
            text = method.text
            if text_length(text) > 200:
                while text_length(text) > 199:
                    text = text[:-1]
                method = method.model_copy(update={"text": text + "…"})
        if not isinstance(method, (SendMessage, EditMessageText, SendDocument, EditMessageCaption)):
            return await make_request(bot, method)
        mode = bot.default.parse_mode if isinstance(method.parse_mode, Default) else method.parse_mode
        # Explicit MarkdownV2 is already rendered. Default calls use the app's existing
        # templates, including notification text received from older backend versions.
        legacy = mode == ParseMode.HTML or (isinstance(method.parse_mode, Default) and mode == ParseMode.MARKDOWN_V2)
        if not legacy:
            return await make_request(bot, method)
        if isinstance(method, (SendDocument, EditMessageCaption)):
            if method.caption_entities:
                return await make_request(bot, method.model_copy(update={"parse_mode": None}))
            if method.caption is not None:
                method = method.model_copy(update={"caption": to_markdown(method.caption), "parse_mode": ParseMode.MARKDOWN_V2})
            return await make_request(bot, method)
        if method.entities:
            return await make_request(bot, method.model_copy(update={"parse_mode": None}))
        chunks = split_html(method.text)
        chunks = [to_markdown(chunk) for chunk in chunks]
        if isinstance(method, SendMessage):
            # Buttons belong to the end of the response; preserve routing/reply options on every part.
            for index, chunk in enumerate(chunks):
                part = method.model_copy(update={
                    "text": chunk,
                    "parse_mode": ParseMode.MARKDOWN_V2,
                    "reply_markup": method.reply_markup if index == len(chunks) - 1 else None,
                })
                result = await make_request(bot, part)
            return result
        # Keep callbacks attached to the original message when redrawing a long card.
        result = await make_request(bot, method.model_copy(update={"text": chunks[0], "parse_mode": ParseMode.MARKDOWN_V2}))
        for chunk in chunks[1:]:
            await make_request(bot, SendMessage(
                chat_id=method.chat_id,
                business_connection_id=method.business_connection_id,
                text=chunk,
                parse_mode=ParseMode.MARKDOWN_V2,
                link_preview_options=method.link_preview_options,
            ))
        return result
