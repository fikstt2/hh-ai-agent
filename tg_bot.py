from __future__ import annotations

import asyncio
import html
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from aiogram import Bot, Dispatcher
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
from database import Database, Vacancy, VacancyStatus
from fit_summary import FIT_SUMMARY_FALLBACK
from llm.errors import LLMError
from llm.mistral_keys import MistralKeyCheckResult, MistralKeyManager, MistralKeyView


logger = logging.getLogger(__name__)
PRIVATE_REPLY = "This bot is private."
EDIT_SESSION_TTL = timedelta(minutes=15)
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
PROVIDER_LABELS = {
    "mistral": "Mistral",
    "groq": "Groq",
    "openrouter": "OpenRouter",
    "opencode": "OpenCode Zen",
}


@dataclass
class AgentControl:
    paused: bool = False
    llm_ready: bool = True
    circuit_reason: str = ""
    consecutive_search_errors: int = 0
    next_run_at: datetime | None = None
    wake_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    stop_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)


@dataclass
class EditSession:
    job_id: str
    mode: str
    expires_at: datetime
    message: Any
    draft_id: str = ""
    draft_text: str = ""


@dataclass
class MistralKeyInputSession:
    expires_at: datetime


@dataclass
class ProviderSwitchSession:
    token: str
    provider_name: str
    future: asyncio.Future[bool]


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
        validate_cover_letter: Callable[[str], str],
        rewrite_cover_letter: Callable[[str, str, str, str], Awaitable[str]],
    ):
        self.settings = settings
        self.database = database
        self.approval_service = approval_service
        self.control = control
        self.mistral_keys = mistral_keys
        self.bot = bot or Bot(token=settings.tg_bot_token)
        self.dispatcher = dispatcher or Dispatcher()
        self.now_factory = now_factory or (lambda: datetime.now().astimezone())
        self.validate_cover_letter = validate_cover_letter
        self.rewrite_cover_letter = rewrite_cover_letter
        self._captcha_future: asyncio.Future[str | None] | None = None
        self._edit_session: EditSession | None = None
        self._mistral_key_input: MistralKeyInputSession | None = None
        self._provider_switch: ProviderSwitchSession | None = None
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
            self.control.next_run_at = None
            logger.info("agent_paused")
            return "Agent paused."
        if name == "resume":
            if not self.control.llm_ready:
                return (
                    "LLM unavailable. Restart the process or confirm a provider "
                    "switch before resuming."
                )
            self.control.paused = False
            self.control.circuit_reason = ""
            self.control.consecutive_search_errors = 0
            self.control.next_run_at = None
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
        if name == "diagnostics":
            return self._diagnostics()
        if name == "cancel":
            if self._captcha_future and not self._captcha_future.done():
                self._captcha_future.set_result(None)
                return "Current CAPTCHA request cancelled."
            return "Nothing to cancel."
        return "Unknown command."

    def _diagnostics(self) -> str:
        run = self.database.latest_search_run()
        if run is None:
            return "No search diagnostics recorded."
        started = datetime.fromisoformat(run.started_at)
        finished = datetime.fromisoformat(run.finished_at)
        reasons = ", ".join(
            f"{reason}={count}"
            for reason, count in sorted(run.rejection_reasons.items())
        ) or "нет"
        errors = ", ".join(
            f"{reason}={count}"
            for reason, count in sorted(run.error_reasons.items())
        ) or "нет"
        breaker = (
            f"open ({self.control.circuit_reason})"
            if self.control.circuit_reason
            else "closed"
        )
        if self.control.paused:
            next_run = "paused"
        elif self.control.next_run_at is None:
            next_run = "после текущего цикла"
        else:
            next_run = self.control.next_run_at.astimezone().strftime(
                "%Y-%m-%d %H:%M:%S"
            )
        return (
            f"последний цикл: {started.astimezone():%Y-%m-%d %H:%M:%S}\n"
            f"состояние: {run.state}\n"
            f"длительность: {int((finished - started).total_seconds())} с\n"
            f"запросы: {run.query_count}\n"
            f"найдено: {run.found_results}\n"
            f"новые: {run.new_vacancies}\n"
            f"дубли: {run.duplicates}\n"
            f"отклонено — фильтр: {run.rejected_by_filter}, LLM: {run.rejected_by_llm}\n"
            f"причины: {reasons}\n"
            f"карточки: {run.telegram_cards}\n"
            f"ошибки: {run.error_count} ({errors})\n"
            f"последняя ошибка: {run.last_safe_error or 'нет'}\n"
            f"breaker: {breaker}\n"
            f"last breaker: {run.circuit_reason or 'none'}\n"
            f"следующий запуск: {next_run}"
        )

    def _register_handlers(self) -> None:
        for name in (
            "start",
            "status",
            "pause",
            "resume",
            "pending",
            "stats",
            "diagnostics",
            "mistral_keys",
            "cancel",
        ):
            self.dispatcher.message.register(self._command_handler, Command(name))
        self.dispatcher.callback_query.register(
            self._callback_handler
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
        if (
            name == "cancel"
            and not (self._captcha_future and not self._captcha_future.done())
            and self._edit_session is not None
        ):
            await self._cancel_edit_session()
            await message.answer("Current edit session cancelled.")
            return
        await message.answer(self.command(name, message.from_user.id))

    async def request_provider_switch(
        self,
        current_provider: str,
        next_provider: str,
        error_type: str,
    ) -> bool:
        if self._provider_switch is not None:
            return False
        token = secrets.token_urlsafe(6)
        self.control.llm_ready = False
        self.control.paused = True
        self.control.next_run_at = None
        session = ProviderSwitchSession(
            token=token,
            provider_name=next_provider,
            future=asyncio.get_running_loop().create_future(),
        )
        self._provider_switch = session
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Да", callback_data=f"llm:{token}:{next_provider}:yes"
                    ),
                    InlineKeyboardButton(
                        text="Нет", callback_data=f"llm:{token}:{next_provider}:no"
                    ),
                ]
            ]
        )
        try:
            await self.bot.send_message(
                chat_id=self.settings.tg_user_id,
                text=(
                    f"⚠️ {PROVIDER_LABELS[current_provider]} недоступен: "
                    f"{error_type}. Перейти на {PROVIDER_LABELS[next_provider]}?"
                ),
                reply_markup=keyboard,
            )
            return await session.future
        except TelegramAPIError as exc:
            logger.warning(
                "provider_switch_notification_failed error=%s",
                type(exc).__name__,
            )
            return False
        finally:
            if self._provider_switch is session:
                self._provider_switch = None

    async def _callback_handler(self, callback: CallbackQuery) -> None:
        if not self.authorized(callback.from_user.id):
            await self._answer_callback(callback, PRIVATE_REPLY, show_alert=True)
            return
        parts = (callback.data or "").split(":")
        action = parts[0]
        if len((callback.data or "").encode()) > 64:
            await self._answer_callback(
                callback, "Некорректное действие.", show_alert=True
            )
            return
        if parts[0] == "mk":
            await self._mistral_key_callback(callback, parts)
            return
        if parts[0] == "llm":
            await self._provider_switch_callback(callback, parts)
            return
        token = ""
        approval_revision = None
        if (
            action == "apply" and len(parts) == 3
            and parts[2].isascii() and parts[2].isdecimal()
        ):
            job_id = parts[1]
            approval_revision = int(parts[2])
        elif action in {"apply", "skip", "edit", "manual", "back"} and len(parts) == 2:
            job_id = parts[1]
        elif action in {"rewrite", "save", "cancel"} and len(parts) == 3:
            token, job_id = parts[1:]
        else:
            job_id = ""
        if not job_id or action not in {
            "apply",
            "skip",
            "edit",
            "manual",
            "back",
            "rewrite",
            "save",
            "cancel",
        }:
            await self._answer_callback(
                callback, "Некорректное действие.", show_alert=True
            )
            return
        if action == "edit":
            self._mistral_key_input = None
            vacancy = self._pending_vacancy(job_id)
            if vacancy is None or callback.message is None:
                await self._answer_callback(
                    callback, "Вакансия недоступна.", show_alert=True
                )
                return
            self._edit_session = EditSession(
                job_id=job_id,
                mode="menu",
                expires_at=self.now_factory() + EDIT_SESSION_TTL,
                message=callback.message,
            )
            await callback.message.edit_reply_markup(
                reply_markup=self._edit_menu_keyboard(job_id)
            )
            await self._answer_callback(callback, "Выберите способ изменения.")
            return
        if action == "manual":
            session = self._active_session(job_id)
            if (
                session is None
                or session.mode != "menu"
                or self._pending_vacancy(job_id) is None
            ):
                await self._answer_callback(
                    callback, "Сессия редактирования недоступна.", show_alert=True
                )
                return
            if self._captcha_future and not self._captcha_future.done():
                await self._answer_callback(
                    callback, "Сначала завершите CAPTCHA.", show_alert=True
                )
                return
            session.mode = "manual"
            session.expires_at = self.now_factory() + EDIT_SESSION_TTL
            await self._answer_callback(callback, "Отправьте новое письмо одним сообщением.")
            return
        if action == "rewrite":
            if token not in {"shorter", "professional", "simpler", "concrete"}:
                await self._answer_callback(
                    callback, "Некорректное действие.", show_alert=True
                )
                return
            session = self._active_session(job_id)
            vacancy = self._pending_vacancy(job_id)
            if session is None or session.mode not in {"menu", "draft"} or vacancy is None:
                await self._answer_callback(
                    callback, "Сессия редактирования недоступна.", show_alert=True
                )
                return
            session.mode = "rewriting"
            try:
                draft = await self.rewrite_cover_letter(
                    vacancy.cover_letter, vacancy.title, vacancy.company, token
                )
            except Exception:
                if self._edit_session is session:
                    session.mode = "menu"
                logger.warning("cover_letter_rewrite_failed job_id=%s", job_id)
                await self._answer_callback(
                    callback, "Не удалось подготовить черновик.", show_alert=True
                )
                return
            latest_vacancy = self._pending_vacancy(job_id)
            if self._active_session(job_id) is not session or latest_vacancy is None:
                await self._answer_callback(
                    callback, "Сессия редактирования недоступна.", show_alert=True
                )
                return
            if not draft:
                session.mode = "menu"
                await self._answer_callback(
                    callback, "Не удалось подготовить черновик.", show_alert=True
                )
                return
            session.mode = "draft"
            session.draft_id = secrets.token_urlsafe(6)
            session.draft_text = draft
            try:
                await self.bot.send_message(
                    chat_id=self.settings.tg_user_id,
                    text=f"Черновик сопроводительного письма:\n\n{draft}",
                    reply_markup=self._draft_keyboard(session.draft_id, job_id),
                )
            except TelegramAPIError:
                await self._cancel_edit_session(session)
                logger.warning(
                    "cover_letter_draft_notification_failed job_id=%s", job_id
                )
                await self._answer_callback(
                    callback, "Не удалось показать черновик.", show_alert=True
                )
                return
            await self._answer_callback(callback, "Черновик готов.")
            return
        if action in {"save", "cancel"}:
            stored_session = self._edit_session
            session = self._active_session(job_id)
            if (
                session is None
                or session.mode != "draft"
                or session.draft_id != token
            ):
                if (
                    stored_session is not None
                    and stored_session.job_id == job_id
                    and self.now_factory() >= stored_session.expires_at
                ):
                    await self._cancel_edit_session(stored_session)
                await self._answer_callback(
                    callback, "Сессия редактирования недоступна.", show_alert=True
                )
                return
            if action == "cancel":
                await self._cancel_edit_session(session)
                await self._answer_callback(callback, "Черновик отменён.")
                return
            if not self.database.update_pending_cover_letter(job_id, session.draft_text):
                self._edit_session = None
                await self._answer_callback(
                    callback, "Вакансия уже недоступна.", show_alert=True
                )
                return
            self._edit_session = None
            vacancy = self.database.get(job_id)
            if vacancy is not None:
                await self._edit_card(
                    session.message,
                    vacancy,
                    reply_markup=self._main_keyboard(vacancy),
                )
            await self._answer_callback(callback, "Письмо сохранено.")
            return
        if action == "back":
            vacancy = self._pending_vacancy(job_id)
            session = self._edit_session
            message = (
                session.message
                if session is not None and session.job_id == job_id
                else callback.message
            )
            if vacancy is None or message is None:
                await self._answer_callback(
                    callback, "Сессия редактирования недоступна.", show_alert=True
                )
                return
            if session is not None and session.job_id == job_id:
                self._edit_session = None
            await self._edit_card(
                message, vacancy, reply_markup=self._main_keyboard(vacancy)
            )
            await self._answer_callback(callback, "Возвращаю карточку.")
            return
        if action == "apply":
            if approval_revision is None:
                await self._answer_callback(
                    callback, "Карточка устарела. Проверьте письмо перед откликом.", show_alert=True
                )
                if callback.message:
                    await self._restore_pending_card(callback.message, job_id)
                return
            await self._answer_callback(callback, "Отклик обрабатывается.")
            result = await self.approval_service.approve_and_apply(
                job_id, callback.from_user.id, approval_revision=approval_revision
            )
        else:
            result = self.approval_service.skip(job_id, callback.from_user.id)
            await self._answer_callback(
                callback, result.message, show_alert=not result.ok
            )
        if not result.ok:
            if action == "apply":
                if callback.message:
                    vacancy = self.database.get(job_id)
                    if vacancy and vacancy.status is VacancyStatus.PENDING_APPROVAL:
                        await self._edit_card(
                            callback.message, vacancy, reply_markup=self._main_keyboard(vacancy)
                        )
                    elif vacancy and vacancy.status is VacancyStatus.SUBMISSION_UNKNOWN:
                        await self._edit_card(callback.message, vacancy, "⚠️ Проверьте отклик вручную")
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

    async def _provider_switch_callback(
        self, callback: CallbackQuery, parts: list[str]
    ) -> None:
        session = self._provider_switch
        if (
            session is None
            or len(parts) != 4
            or parts[1] != session.token
            or parts[2] != session.provider_name
            or parts[3] not in {"yes", "no"}
            or session.future.done()
        ):
            await self._answer_callback(
                callback, "Действие устарело.", show_alert=True
            )
            return
        accepted = parts[3] == "yes"
        if accepted:
            self.control.llm_ready = True
            self.control.paused = False
            self.control.wake_event.set()
        session.future.set_result(accepted)
        await self._answer_callback(
            callback,
            "Переключение подтверждено." if accepted else "Переключение отклонено.",
        )

    def _pending_vacancy(self, job_id: str) -> Vacancy | None:
        vacancy = self.database.get(job_id)
        return (
            vacancy
            if vacancy is not None and vacancy.status.value == "pending_approval"
            else None
        )

    def _active_session(self, job_id: str) -> EditSession | None:
        session = self._edit_session
        if session is None or session.job_id != job_id:
            return None
        if self.now_factory() >= session.expires_at:
            self._edit_session = None
            return None
        return session

    async def _restore_pending_card(self, message: Any, job_id: str) -> None:
        vacancy = self._pending_vacancy(job_id)
        if vacancy is not None:
            await self._edit_card(
                message, vacancy, reply_markup=self._main_keyboard(vacancy)
            )

    async def _cancel_edit_session(self, session: EditSession | None = None) -> None:
        session = session or self._edit_session
        if session is None:
            return
        if self._edit_session is session:
            self._edit_session = None
        await self._restore_pending_card(session.message, session.job_id)

    @staticmethod
    def _keyboard(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup | None:
        if any(len(button.callback_data.encode()) > 64 for row in rows for button in row):
            return None
        return InlineKeyboardMarkup(inline_keyboard=rows)

    @classmethod
    def _main_keyboard(cls, vacancy: Vacancy) -> InlineKeyboardMarkup | None:
        return cls._keyboard(
            [
                [
                    InlineKeyboardButton(
                        text="✅ Откликнуться",
                        style="success",
                        callback_data=f"apply:{vacancy.id}:{vacancy.approval_revision}",
                    ),
                    InlineKeyboardButton(
                        text="⏭ Пропустить",
                        style="danger",
                        callback_data=f"skip:{vacancy.id}",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="✏️ Изменить письмо", callback_data=f"edit:{vacancy.id}"
                    )
                ],
            ]
        )

    @classmethod
    def _edit_menu_keyboard(cls, job_id: str) -> InlineKeyboardMarkup | None:
        return cls._keyboard(
            [
                [
                    InlineKeyboardButton(
                        text="✍️ Изменить вручную", callback_data=f"manual:{job_id}"
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="✂️ Короче", callback_data=f"rewrite:shorter:{job_id}"
                    ),
                    InlineKeyboardButton(
                        text="💼 Профессиональнее",
                        callback_data=f"rewrite:professional:{job_id}",
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="🗣 Проще", callback_data=f"rewrite:simpler:{job_id}"
                    ),
                    InlineKeyboardButton(
                        text="🎯 Конкретнее", callback_data=f"rewrite:concrete:{job_id}"
                    ),
                ],
                [InlineKeyboardButton(text="↩️ Назад", callback_data=f"back:{job_id}")],
            ]
        )

    @classmethod
    def _draft_keyboard(cls, draft_id: str, job_id: str) -> InlineKeyboardMarkup | None:
        return cls._keyboard(
            [
                [
                    InlineKeyboardButton(
                        text="✅ Сохранить", callback_data=f"save:{draft_id}:{job_id}"
                    ),
                    InlineKeyboardButton(
                        text="↩️ Отменить", callback_data=f"cancel:{draft_id}:{job_id}"
                    ),
                ]
            ]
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
        if key_session is not None:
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
            return
        session = self._edit_session
        if session is None or session.mode != "manual":
            return
        if self._active_session(session.job_id) is None:
            await self._restore_pending_card(session.message, session.job_id)
            await message.answer("Время редактирования истекло.")
            return
        letter = self.validate_cover_letter(text)
        if not letter:
            await message.answer("Письмо не прошло проверку.")
            return
        if not self.database.update_pending_cover_letter(session.job_id, letter):
            self._edit_session = None
            await message.answer("Вакансия уже недоступна.")
            return
        self._edit_session = None
        vacancy = self.database.get(session.job_id)
        if vacancy is not None:
            await self._edit_card(
                session.message, vacancy, reply_markup=self._main_keyboard(vacancy)
            )
        await message.answer("Письмо сохранено.")

    async def send_preview(
        self,
        vacancy: Vacancy,
        include_actions: bool,
        previously_sent: bool = False,
    ) -> None:
        keyboard = self._main_keyboard(vacancy) if include_actions else None
        status = "🔁 Уже присылалась" if previously_sent else None
        try:
            await self.bot.send_rich_message(
                chat_id=self.settings.tg_user_id,
                rich_message=self._rich_card(vacancy, status),
                reply_markup=keyboard,
            )
        except TelegramBadRequest:
            logger.warning("telegram_rich_message_fallback job_id=%s", vacancy.id)
            await self.bot.send_message(
                chat_id=self.settings.tg_user_id,
                text=self._html_card(vacancy, status),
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

    async def _edit_card(
        self,
        message: Any,
        vacancy: Vacancy,
        status: str | None = None,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        try:
            await message.edit_text(
                rich_message=self._rich_card(vacancy, status),
                reply_markup=reply_markup,
            )
            return
        except TelegramBadRequest:
            try:
                await message.edit_text(
                    text=self._html_card(vacancy, status),
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                    disable_web_page_preview=True,
                )
                return
            except TelegramAPIError:
                pass
        except TelegramAPIError:
            pass
        logger.warning("telegram_card_update_failed job_id=%s", vacancy.id)
        if status:
            try:
                await self.notify(status)
            except TelegramAPIError:
                logger.warning(
                    "telegram_status_notification_failed job_id=%s", vacancy.id
                )

    async def notify(self, text: str) -> None:
        await self.bot.send_message(chat_id=self.settings.tg_user_id, text=text)

    async def pause_for_llm(self, error_type: str) -> None:
        self.control.llm_ready = False
        self.control.paused = True
        self.control.next_run_at = None
        try:
            await self.notify(
                f"LLM unavailable ({error_type}). Agent paused. Restart the process "
                "or confirm a provider switch before resuming."
            )
        except TelegramAPIError:
            logger.warning(
                "llm_pause_notification_failed error_type=%s", error_type
            )

    async def request_captcha(
        self, screenshot: Path, title: str, timeout_seconds: int
    ) -> str | None:
        self._mistral_key_input = None
        edit_session = self._edit_session
        if edit_session is not None and edit_session.mode == "manual":
            await self._cancel_edit_session(edit_session)
        loop = asyncio.get_running_loop()
        self._captcha_future = loop.create_future()
        try:
            await self.bot.send_photo(
                chat_id=self.settings.tg_user_id,
                photo=FSInputFile(screenshot),
                caption=f"CAPTCHA detected for: {title}\nReply with the text or use /cancel.",
            )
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
