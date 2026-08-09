from __future__ import annotations

import asyncio
import html
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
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
from llm.errors import LLMError
from llm.mistral_keys import MistralKeyCheckResult, MistralKeyManager, MistralKeyView


logger = logging.getLogger(__name__)
PRIVATE_REPLY = "This bot is private."
MISTRAL_KEY_INPUT_TTL = timedelta(minutes=15)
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




@dataclass
class MistralKeyInputSession:
    expires_at: datetime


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
        self._edit_session: Any | None = None
        self._mistral_key_input: MistralKeyInputSession | None = None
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
        for name in ("start", "status", "pause", "resume", "pending", "stats", "mistral_keys", "cancel"):
            self.dispatcher.message.register(self._command_handler, Command(name))
        self.dispatcher.callback_query.register(
            self._callback_handler, F.data.startswith("apply:") | F.data.startswith("skip:") | F.data.startswith("mk:")
        )
        self.dispatcher.message.register(self._text_handler)

    async def _command_handler(self, message: Message) -> None:
        name = (message.text or "").split()[0].lstrip("/").split("@")[0]
        if not self.authorized(message.from_user.id):
            await message.answer(PRIVATE_REPLY)
            return
        if name == "mistral_keys":
            await self._send_mistral_key_menu(message)
            return
        if name == "cancel" and self._mistral_key_input is not None:
            self._mistral_key_input = None
            await message.answer("Current Mistral key input cancelled.")
            return
        await message.answer(self.command(name, message.from_user.id))

    async def _callback_handler(self, callback: CallbackQuery) -> None:
        if not self.authorized(callback.from_user.id):
            await self._answer_callback(callback, PRIVATE_REPLY, show_alert=True)
            return
        action, separator, job_id = (callback.data or "").partition(":")
        if len((callback.data or "").encode()) > 64:
            await self._answer_callback(
                callback, "Некорректное действие.", show_alert=True
            )
            return
        if action == "mk":
            await self._mistral_key_callback(callback, (callback.data or "").split(":"))
            return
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

    async def _send_mistral_key_menu(self, message: Any) -> None:
        if self.mistral_keys is None:
            await message.answer("Управление ключами Mistral недоступно.")
            return
        try:
            keys = self.mistral_keys.list_keys()
        except LLMError as exc:
            await message.answer(f"Ключи Mistral недоступны: {exc.category}.")
            return
        text, keyboard = self._mistral_key_menu(keys)
        await message.answer(text, reply_markup=keyboard)

    @classmethod
    def _mistral_key_menu(
        cls, keys: tuple[MistralKeyView, ...]
    ) -> tuple[str, InlineKeyboardMarkup | None]:
        lines = ["Ключи Mistral:"]
        rows: list[list[InlineKeyboardButton]] = []
        for key in keys:
            marker = (
                "✅ текущий"
                if key.is_current
                else {
                    "ready": "✅ рабочий",
                    "cooldown": f"⏸ до {key.cooldown_until.astimezone():%H:%M}",
                    "disabled": "❌ отключён",
                }[key.status]
            )
            lines.append(f"{key.id}. {marker} ····{key.suffix}")
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"Проверить {key.id}",
                        callback_data=f"mk:check:{key.id}",
                    ),
                    InlineKeyboardButton(
                        text=f"Удалить {key.id}",
                        callback_data=f"mk:delete:{key.id}",
                    ),
                ]
            )
        if not keys:
            lines.append("Ключей нет.")
        rows.append(
            [
                InlineKeyboardButton(text="➕ Добавить", callback_data="mk:add"),
                InlineKeyboardButton(text="Проверить все", callback_data="mk:check"),
            ]
        )
        rows.append(
            [InlineKeyboardButton(text="Обновить", callback_data="mk:list")]
        )
        return "\n".join(lines), cls._mistral_keyboard(rows)

    async def _mistral_key_callback(
        self, callback: CallbackQuery, parts: list[str]
    ) -> None:
        if self.mistral_keys is None:
            await self._answer_callback(
                callback, "Управление ключами Mistral недоступно.", show_alert=True
            )
            return
        if parts == ["mk", "add"]:
            if self._captcha_future and not self._captcha_future.done():
                await self._answer_callback(
                    callback, "Сначала завершите CAPTCHA.", show_alert=True
                )
                return
            if self._edit_session is not None:
                await self._answer_callback(
                    callback,
                    "Сначала завершите редактирование письма.",
                    show_alert=True,
                )
                return
            self._mistral_key_input = MistralKeyInputSession(
                self.now_factory() + MISTRAL_KEY_INPUT_TTL
            )
            await self._answer_callback(
                callback, "Отправьте ключ одним сообщением."
            )
            return
        if parts == ["mk", "list"]:
            try:
                text, keyboard = self._mistral_key_menu(self.mistral_keys.list_keys())
            except LLMError as exc:
                await self._answer_callback(
                    callback, f"Ключи Mistral недоступны: {exc.category}.", show_alert=True
                )
                return
            await self._edit_mistral_message(callback, text, reply_markup=keyboard)
            return
        if parts == ["mk", "check"]:
            try:
                results = await self.mistral_keys.check_all()
            except LLMError as exc:
                await self._answer_callback(
                    callback, f"Проверка не выполнена: {exc.category}.", show_alert=True
                )
                return
            text = "\n".join(self._mistral_check_text(result) for result in results)
            await self._edit_mistral_message(
                callback, text or "Ключей для проверки нет."
            )
            return
        if len(parts) != 3 or not parts[2].isdecimal():
            await self._answer_callback(
                callback, "Некорректное действие.", show_alert=True
            )
            return
        action, key_id = parts[1], int(parts[2])
        if action == "delete":
            keyboard = self._mistral_keyboard(
                [
                    [
                        InlineKeyboardButton(
                            text="Удалить", callback_data=f"mk:confirm:{key_id}"
                        ),
                        InlineKeyboardButton(text="Отмена", callback_data="mk:list"),
                    ]
                ]
            )
            await self._edit_mistral_message(
                callback, f"Удалить ключ {key_id}?", reply_markup=keyboard
            )
            return
        if action == "check":
            try:
                result = await self.mistral_keys.check_key(key_id)
            except LLMError as exc:
                await self._answer_callback(
                    callback, f"Проверка не выполнена: {exc.category}.", show_alert=True
                )
                return
            if result is None:
                await self._answer_callback(
                    callback, "Ключ не найден.", show_alert=True
                )
                return
            await self._edit_mistral_message(callback, self._mistral_check_text(result))
            return
        if action == "confirm":
            try:
                deleted = await self.mistral_keys.delete_key(key_id)
            except LLMError as exc:
                await self._answer_callback(
                    callback, f"Ключ не удалён: {exc.category}.", show_alert=True
                )
                return
            if not deleted:
                await self._answer_callback(
                    callback, "Ключ не найден.", show_alert=True
                )
                return
            await self._edit_mistral_message(callback, f"Ключ {key_id} удалён.")
            return
        await self._answer_callback(
            callback, "Некорректное действие.", show_alert=True
        )

    @staticmethod
    def _mistral_check_text(result: MistralKeyCheckResult) -> str:
        outcome = "работает" if result.success else result.error_type
        return f"Ключ {result.key.id} ····{result.key.suffix}: {outcome}."

    @staticmethod
    def _mistral_keyboard(
        rows: list[list[InlineKeyboardButton]],
    ) -> InlineKeyboardMarkup | None:
        if any(
            len(button.callback_data.encode()) > 64
            for row in rows
            for button in row
        ):
            return None
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def _edit_mistral_message(
        self,
        callback: CallbackQuery,
        text: str,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        if callback.message is None:
            await self._answer_callback(
                callback, "Меню недоступно.", show_alert=True
            )
            return
        try:
            await callback.message.edit_text(text=text, reply_markup=reply_markup)
        except TelegramAPIError:
            await self._answer_callback(
                callback, "Действие выполнено, но меню не обновлено.", show_alert=True
            )
            return
        await self._answer_callback(callback, "Готово.")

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
        text = message.text
        if text is None or (
            text.startswith("/") and self._mistral_key_input is None
        ):
            return
        if self._captcha_future and not self._captcha_future.done():
            self._captcha_future.set_result(text.strip())
            await message.answer("CAPTCHA input received.")
            return
        key_session = self._mistral_key_input
        if key_session is None:
            return
        if self.now_factory() >= key_session.expires_at:
            self._mistral_key_input = None
            await message.answer("Время ввода ключа истекло.")
            return
        raw_key = text.strip()
        try:
            await message.delete()
        except TelegramAPIError:
            self._mistral_key_input = None
            await message.answer(
                "Не удалось удалить сообщение. Удалите его вручную и повторите добавление."
            )
            return
        self._mistral_key_input = None
        try:
            result = await self.mistral_keys.add_key(raw_key)
        except LLMError as exc:
            await message.answer(f"Ключ не добавлен: {exc.category}.")
            return
        await message.answer(f"Ключ {result.id} ····{result.suffix} добавлен.")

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
        self._mistral_key_input = None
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
