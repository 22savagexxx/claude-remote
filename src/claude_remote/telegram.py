"""Telegram adapter: maps aiogram updates onto `Service` and back."""

from __future__ import annotations

import contextlib
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from claude_remote.config import Config
from claude_remote.service import Buttons, Service

log = logging.getLogger(__name__)

COMMANDS = [
    BotCommand(command="projects", description="List or search projects"),
    BotCommand(command="project", description="Switch project"),
    BotCommand(command="mode", description="read · ask · edit"),
    BotCommand(command="new", description="Fresh conversation"),
    BotCommand(command="stop", description="Stop the running task"),
    BotCommand(command="status", description="Project, mode, spend"),
    BotCommand(command="help", description="How this works"),
]


def _markup(buttons: Buttons | None) -> InlineKeyboardMarkup | None:
    if not buttons:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            # Callback data is capped at 64 bytes by Telegram.
            [InlineKeyboardButton(text=label, callback_data=data[:64]) for label, data in row]
            for row in buttons
        ]
    )


class TelegramChat:
    """The `Chat` port for one Telegram chat."""

    def __init__(self, bot: Bot, chat_id: int) -> None:
        self._bot = bot
        self._chat_id = chat_id

    async def send(self, text: str, buttons: Buttons | None = None) -> int:
        try:
            message = await self._bot.send_message(self._chat_id, text, reply_markup=_markup(buttons))
        except TelegramBadRequest:
            # Markup Telegram cannot parse: the content matters more than its formatting.
            message = await self._bot.send_message(
                self._chat_id, text, reply_markup=_markup(buttons), parse_mode=None
            )
        return message.message_id

    async def edit(self, message_id: int, text: str, buttons: Buttons | None = None) -> None:
        # Raised when the text is unchanged or the message is gone; neither matters here.
        with contextlib.suppress(TelegramBadRequest):
            await self._bot.edit_message_text(
                text, chat_id=self._chat_id, message_id=message_id, reply_markup=_markup(buttons)
            )


def build_dispatcher(config: Config, service: Service) -> Dispatcher:
    router = Router()

    async def allowlist(handler, event: TelegramObject, data: dict):
        user = data.get("event_from_user")
        if user is None or user.id not in config.allowed_user_ids:
            # No reply: a stranger should not learn that anything is listening.
            log.warning("ignored update from user %s", getattr(user, "id", None))
            return None
        return await handler(event, data)

    def chat_of(message: Message) -> TelegramChat:
        return TelegramChat(message.bot, message.chat.id)

    @router.message(CommandStart())
    @router.message(Command("help"))
    async def on_help(message: Message) -> None:
        await service.help(chat_of(message))

    @router.message(Command("projects"))
    async def on_projects(message: Message, command: CommandObject) -> None:
        await service.projects(chat_of(message), command.args or "")

    @router.message(Command("project"))
    async def on_project(message: Message, command: CommandObject) -> None:
        await service.select_project(chat_of(message), message.chat.id, command.args or "")

    @router.message(Command("mode"))
    async def on_mode(message: Message, command: CommandObject) -> None:
        if command.args:
            await service.set_mode(chat_of(message), message.chat.id, command.args)
        else:
            await service.show_modes(chat_of(message), message.chat.id)

    @router.message(Command("new"))
    async def on_new(message: Message) -> None:
        await service.new_conversation(chat_of(message), message.chat.id)

    @router.message(Command("stop"))
    async def on_stop(message: Message) -> None:
        await service.stop(chat_of(message), message.chat.id)

    @router.message(Command("status"))
    async def on_status(message: Message) -> None:
        await service.status(chat_of(message), message.chat.id)

    @router.message(F.document | F.photo)
    async def on_upload(message: Message) -> None:
        chat = chat_of(message)
        attachment = message.document or message.photo[-1]
        name = getattr(attachment, "file_name", None) or "photo.jpg"
        path = service.upload_path(message.chat.id, name)
        if path is None:
            await chat.send("Pick a project first: /projects")
            return
        await message.bot.download(attachment, destination=path)
        relative = f"{path.parent.name}/{path.name}"
        note = f"I sent you a file, saved at {relative}."
        text = f"{note}\n\n{message.caption}" if message.caption else f"{note} Look at it and wait for my instructions."
        await service.prompt(chat, message.chat.id, message.from_user.id, text)

    @router.message(F.text)
    async def on_text(message: Message) -> None:
        await service.prompt(chat_of(message), message.chat.id, message.from_user.id, message.text)

    @router.callback_query()
    async def on_callback(query: CallbackQuery) -> None:
        if query.message is None:
            await query.answer("This message is too old.")
            return
        chat = TelegramChat(query.bot, query.message.chat.id)
        notice = await service.callback(chat, query.message.chat.id, query.data or "")
        await query.answer(notice or None)

    dispatcher = Dispatcher()
    dispatcher.update.outer_middleware(allowlist)
    dispatcher.include_router(router)
    return dispatcher


async def run(config: Config, service: Service) -> None:
    bot = Bot(config.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    await bot.set_my_commands(COMMANDS)
    log.info("polling; %d allowed user(s), projects in %s", len(config.allowed_user_ids), config.projects_root)
    await build_dispatcher(config, service).start_polling(bot)
