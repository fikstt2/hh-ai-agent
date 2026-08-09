from __future__ import annotations

import asyncio
import html
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InputRichBlockDetails,
    InputRichBlockDivider,
    InputRichBlockParagraph,
    InputRichBlockSectionHeading,
    InputRichMessage,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    RichTextBold,
    RichTextUrl,
)

from approval import ApprovalService
from config import Settings
from database import Database, Vacancy
from fit_summary import FIT_SUMMARY_FALLBACK
from llm.mistral_keys import MistralKeyManager


logger = logging.getLogger(__name__)
PRIVATE_REPLY = "This bot is private."
FORMAT_LABELS = {
    "REMOTE": "удалённо",
    "HYBRID": "гибрид",
    "OFFICE": "в офисе",
    "unknown": "не указан",
}
EMPLOYMENT_LABELS = {
    "PART": "частичная",
    "FULL": "полная",
    "unknown": "не указана",
}


@dataclass
class AgentControl:
    paused: bool = False
    wake_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    stop_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)


class TelegramService:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        approval_service: ApprovalService,
        control: AgentControl,
        *,
        mistral_keys: MistralKeyManager | None = None,
        bot: Any | None = None,
        dispatcher: Dispatcher | None = None,
        now_factory: Callable[[], datetime] | None = None,
    ):
        self.settings = settings
        self.database = database
        self.approval_service = approval_service
        self.control = control
        self.mistral_keys = mistral_keys
        self.bot = bot or Bot(token=settings.tg_bot_token)
        self.dispatcher = dispatcher or Dispatcher()
        self.now_factory = now_factory or (lambda: datetime.now().astimezone())
        self._captcha_future: asyncio.Future[str | None] | None = None
        self._register_handlers()

    def authorized(self, user_id: int) -> bool:
        return user_id == self.settings.tg_user_id

    def command(self, name: str, user_id: int) -> str:
        if not self.authorized(user_id):
            return PRIVATE_REPLY
        if name == "start":
            return "Personal HH assistant is ready. Use /status to inspect it."
        if name == "pause":
            self.control.paused = True
            logger.info("agent_paused")
            return "Agent paused."
        if name == "resume":
            self.control.paused = False
            self.control.wake_event.set()
            logger.info("agent_resumed")
            return "Agent resumed."
        if name == "status":
            stats = self.database.stats()
            processed = sum(stats.values())
            return (
                f"mode: {self.settings.app_mode}\n"
                f"state: {'paused' if self.control.paused else 'running'}\n"
                f"processed: {processed}\n"
                f"applied today: {self.database.applied_today(self.now_factory())}"
            )
        if name == "pending":
            pending = self.database.pending()
            return (
                "No pending vacancies."
                if not pending
                else "\n".join(f"{item.id}: {item.title}" for item in pending)
            )
        if name == "stats":
            return "\n".join(
                f"{status}: {count}"
                for status, count in self.database.stats().items()
                if count
            ) or "No vacancies recorded."
        if name == "cancel":
            if self._captcha_future and not self._captcha_future.done():
                self._captcha_future.set_result(None)
            return "Current CAPTCHA request cancelled."
        return "Unknown command."

    def _register_handlers(self) -> None:
        for name in ("start", "status", "pause", "resume", "pending", "stats", "cancel"):
            self.dispatcher.message.register(self._command_handler, Command(name))
        self.dispatcher.callback_query.register(
            self._callback_handler, F.data.startswith("apply:") | F.data.startswith("skip:")
        )
        self.dispatcher.message.register(self._text_handler)

    async def _command_handler(self, message: Message) -> None:
        name = (message.text or "").split()[0].lstrip("/").split("@")[0]
        await message.answer(self.command(name, message.from_user.id))

    async def _callback_handler(self, callback: CallbackQuery) -> None:
        if not self.authorized(callback.from_user.id):
            await self._answer_callback(callback, PRIVATE_REPLY, show_alert=True)
            return
        action, separator, job_id = (callback.data or "").partition(":")
        if not separator or action not in {"apply", "skip"} or not job_id:
            await self._answer_callback(
                callback, "Некорректное действие.", show_alert=True
            )
            return
        if action == "apply":
            await self._answer_callback(callback, "Отклик обрабатывается.")
            result = await self.approval_service.approve_and_apply(
                job_id, callback.from_user.id
            )
        else:
            result = self.approval_service.skip(job_id, callback.from_user.id)
            await self._answer_callback(
                callback, result.message, show_alert=not result.ok
            )
        if not result.ok:
            if action == "apply":
                try:
                    await self.notify(result.message)
                except TelegramAPIError:
                    logger.warning(
                        "telegram_status_notification_failed job_id=%s", job_id
                    )
            return
        if action == "skip":
            logger.info("vacancy_skipped job_id=%s", job_id)
        vacancy = self.database.get(job_id)
        if vacancy and callback.message:
            await self._edit_card(
                callback.message,
                vacancy,
                "⏭ Пропущено" if action == "skip" else "✅ Отклик отправлен",
            )

    @staticmethod
    async def _answer_callback(
        callback: CallbackQuery, text: str, *, show_alert: bool = False
    ) -> None:
        try:
            await callback.answer(text, show_alert=show_alert)
        except TelegramAPIError:
            logger.warning("telegram_callback_answer_failed")

    async def _text_handler(self, message: Message) -> None:
        if not self.authorized(message.from_user.id):
            await message.answer(PRIVATE_REPLY)
            return
        if self._captcha_future and not self._captcha_future.done() and message.text:
            self._captcha_future.set_result(message.text.strip())
            await message.answer("CAPTCHA input received.")

    async def send_preview(self, vacancy: Vacancy, include_actions: bool) -> None:
        keyboard = None
        if include_actions:
            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="✅ Откликнуться",
                            style="success",
                            callback_data=f"apply:{vacancy.id}",
                        ),
                        InlineKeyboardButton(
                            text="⏭ Пропустить",
                            style="danger",
                            callback_data=f"skip:{vacancy.id}",
                        ),
                    ]
                ]
            )
        try:
            await self.bot.send_rich_message(
                chat_id=self.settings.tg_user_id,
                rich_message=self._rich_card(vacancy),
                reply_markup=keyboard,
            )
        except TelegramBadRequest:
            logger.warning("telegram_rich_message_fallback job_id=%s", vacancy.id)
            await self.bot.send_message(
                chat_id=self.settings.tg_user_id,
                text=self._html_card(vacancy),
                parse_mode="HTML",
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
        logger.info(
            "%s job_id=%s",
            "approval_requested" if include_actions else "preview_sent",
            vacancy.id,
        )

    @staticmethod
    def _confidence(vacancy: Vacancy) -> str:
        return "нет данных" if vacancy.confidence is None else f"{vacancy.confidence:.0%}"

    @staticmethod
    def _rating(vacancy: Vacancy) -> str | None:
        if vacancy.company_rating is None or vacancy.company_reviews_count is None:
            return None
        rating = f"{vacancy.company_rating:.1f}".replace(".", ",")
        return f"★ {rating}/5 · {vacancy.company_reviews_count} отзывов"

    @staticmethod
    def _fit_lines(vacancy: Vacancy) -> list[str]:
        return (vacancy.fit_summary or FIT_SUMMARY_FALLBACK).splitlines()

    @classmethod
    def _rich_card(
        cls, vacancy: Vacancy, status: str | None = None
    ) -> InputRichMessage:
        company_blocks = [
            InputRichBlockParagraph(
                text=[
                    RichTextBold(text="Компания: "),
                    vacancy.company or "не указана",
                ]
            ),
            InputRichBlockParagraph(
                text=[
                    RichTextBold(text="Формат: "),
                    FORMAT_LABELS.get(vacancy.work_format, vacancy.work_format),
                ]
            ),
            InputRichBlockParagraph(
                text=[
                    RichTextBold(text="Занятость: "),
                    EMPLOYMENT_LABELS.get(
                        vacancy.employment_form, vacancy.employment_form
                    ),
                ]
            ),
            InputRichBlockParagraph(text="Источник: данные HH"),
        ]
        if rating := cls._rating(vacancy):
            company_blocks.insert(
                1,
                InputRichBlockParagraph(
                    text=[RichTextBold(text="Рейтинг HH: "), rating]
                ),
            )
        blocks = [
            InputRichBlockSectionHeading(text=vacancy.title, size=2),
            InputRichBlockParagraph(
                text=RichTextUrl(text="Открыть вакансию", url=vacancy.url)
            ),
            InputRichBlockDivider(),
            InputRichBlockDetails(
                summary="Компания и условия",
                blocks=company_blocks,
                is_open=True,
            ),
            InputRichBlockSectionHeading(text="Почему мне подходит", size=3),
            *[
                InputRichBlockParagraph(
                    text=[RichTextBold(text=f"{category}: "), value]
                )
                for line in cls._fit_lines(vacancy)
                for category, separator, value in [line.partition(": ")]
                if separator
            ],
            InputRichBlockParagraph(
                text=[RichTextBold(text="Уверенность: "), cls._confidence(vacancy)]
            ),
            InputRichBlockDetails(
                summary="Сопроводительное письмо",
                blocks=[InputRichBlockParagraph(text=vacancy.cover_letter)],
                is_open=False,
            ),
        ]
        if status:
            blocks.extend(
                [
                    InputRichBlockDivider(),
                    InputRichBlockParagraph(text=RichTextBold(text=status)),
                ]
            )
        return InputRichMessage(
            skip_entity_detection=True,
            blocks=blocks,
        )

    @classmethod
    def _html_card(cls, vacancy: Vacancy, status: str | None = None) -> str:
        rating = cls._rating(vacancy)
        company_lines = [
            "<b>Компания и условия</b>",
            f"Компания: {html.escape(vacancy.company or 'не указана')}",
        ]
        if rating:
            company_lines.append(f"Рейтинг HH: {rating}")
        company_lines.extend(
            [
                "Формат: "
                + html.escape(
                    FORMAT_LABELS.get(vacancy.work_format, vacancy.work_format)
                ),
                "Занятость: "
                + html.escape(
                    EMPLOYMENT_LABELS.get(
                        vacancy.employment_form, vacancy.employment_form
                    )
                ),
                "Источник: данные HH",
            ]
        )
        company_text = "\n".join(company_lines)
        fit_text = "\n".join(
            f"<b>{html.escape(category)}:</b> {html.escape(value)}"
            for line in cls._fit_lines(vacancy)
            for category, separator, value in [line.partition(": ")]
            if separator
        )
        text = (
            f"<b>{html.escape(vacancy.title)}</b>\n"
            f"<a href=\"{html.escape(vacancy.url, quote=True)}\">Открыть вакансию</a>\n\n"
            f"{company_text}\n\n"
            f"<b>Почему мне подходит</b>\n{fit_text}\n"
            f"Уверенность: {cls._confidence(vacancy)}\n\n"
            f"<b>Сопроводительное письмо</b>\n{html.escape(vacancy.cover_letter)}"
        )
        return text if not status else f"{text}\n\n<b>{html.escape(status)}</b>"

    async def _edit_card(self, message: Any, vacancy: Vacancy, status: str) -> None:
        try:
            await message.edit_text(
                rich_message=self._rich_card(vacancy, status),
                reply_markup=None,
            )
            return
        except TelegramBadRequest:
            try:
                await message.edit_text(
                    text=self._html_card(vacancy, status),
                    parse_mode="HTML",
                    reply_markup=None,
                    disable_web_page_preview=True,
                )
                return
            except TelegramAPIError:
                pass
        except TelegramAPIError:
            pass
        logger.warning("telegram_card_update_failed job_id=%s", vacancy.id)
        try:
            await self.notify(status)
        except TelegramAPIError:
            logger.warning(
                "telegram_status_notification_failed job_id=%s", vacancy.id
            )

    async def notify(self, text: str) -> None:
        await self.bot.send_message(chat_id=self.settings.tg_user_id, text=text)

    async def request_captcha(
        self, screenshot: Path, title: str, timeout_seconds: int
    ) -> str | None:
        loop = asyncio.get_running_loop()
        self._captcha_future = loop.create_future()
        await self.bot.send_photo(
            chat_id=self.settings.tg_user_id,
            photo=FSInputFile(screenshot),
            caption=f"CAPTCHA detected for: {title}\nReply with the text or use /cancel.",
        )
        try:
            return await asyncio.wait_for(self._captcha_future, timeout_seconds)
        except TimeoutError:
            return None
        finally:
            self._captcha_future = None

    async def start_polling(self) -> None:
        await self.dispatcher.start_polling(self.bot)

    async def stop(self) -> None:
        session = getattr(self.bot, "session", None)
        if session is not None:
            await session.close()
