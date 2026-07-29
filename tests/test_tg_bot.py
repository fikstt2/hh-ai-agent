import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import SendRichMessage
from aiogram.types import (
    InputRichBlockDetails,
    InputRichBlockParagraph,
    InputRichBlockSectionHeading,
    InputRichMessage,
    RichTextBold,
)

from approval import ApprovalService
from config import load_settings
from database import Database, VacancyStatus
from tests.test_config import VALID_ENV, write_profile
from tg_bot import AgentControl, TelegramService


NOW = datetime(2026, 7, 26, 9, 0, tzinfo=UTC)


class FakeBot:
    def __init__(self, rich_error: Exception | None = None):
        self.messages: list[dict] = []
        self.rich_messages: list[dict] = []
        self.rich_error = rich_error

    async def send_rich_message(self, **kwargs):
        if self.rich_error:
            raise self.rich_error
        self.rich_messages.append(kwargs)

    async def send_message(self, **kwargs):
        self.messages.append(kwargs)


class FakeApprovalService:
    async def approve_and_apply(self, job_id: str, user_id: int):
        raise AssertionError("approval must not be called by command tests")

    def skip(self, job_id: str, user_id: int):
        raise AssertionError("skip must not be called by command tests")


class FakeSender:
    async def submit_application(self, permission):
        raise AssertionError("physical application must not run in skip tests")


class FakeCallbackMessage:
    def __init__(self, edit_error: Exception | None = None):
        self.edits: list[dict] = []
        self.edit_error = edit_error

    async def edit_text(self, **kwargs):
        if self.edit_error:
            raise self.edit_error
        self.edits.append(kwargs)

    async def edit_reply_markup(self, **kwargs):
        if self.edit_error:
            raise self.edit_error
        self.edits.append(kwargs)


class FakeCallback:
    def __init__(
        self,
        data: str | None,
        user_id: int = 42,
        message: FakeCallbackMessage | None = None,
        answer_error: Exception | None = None,
    ):
        self.data = data
        self.from_user = type("User", (), {"id": user_id})()
        self.message = message or FakeCallbackMessage()
        self.answers: list[dict] = []
        self.answer_error = answer_error

    async def answer(self, text: str, *, show_alert: bool = False):
        if self.answer_error:
            raise self.answer_error
        self.answers.append({"text": text, "show_alert": show_alert})


def service(
    tmp_path: Path,
    app_mode: str = "dry_run",
    rich_error: Exception | None = None,
):
    settings = load_settings(
        profile_path=write_profile(tmp_path),
        environ={**VALID_ENV, "TG_USER_ID": "42", "APP_MODE": app_mode},
    )
    settings = replace(settings, database_path=tmp_path / "agent.db")
    database = Database(settings.database_path)
    database.init()
    control = AgentControl()
    bot = FakeBot(rich_error)
    telegram = TelegramService(
        settings,
        database,
        FakeApprovalService(),
        control,
        bot=bot,
        now_factory=lambda: NOW,
    )
    return telegram, database, control, bot


def add_preview_vacancy(
    database: Database,
    fit_summary: str = (
        "Опыт: backend-сервисы.\nФормат: частичная удалённая занятость."
    ),
) -> None:
    assert database.discover(
        job_id="job-1",
        title="Python <Developer>",
        company="Example & Co",
        company_url="https://hh.ru/employer/123",
        url="https://example.com/vacancy/job-1",
        description_hash="hash",
        search_query="Python",
        employment_form="PART",
        work_format="REMOTE",
        discovered_at=NOW,
    )
    assert database.store_company_details("job-1", rating=4.7, reviews_count=128)
    assert database.request_approval(
        job_id="job-1",
        cover_letter="Hello <team>",
        llm_decision=True,
        llm_reason="Relevant & local",
        confidence=0.87,
        fit_summary=fit_summary,
        now=NOW,
        ttl_minutes=30,
    )


def test_foreign_user_cannot_pause_or_read_configuration(tmp_path: Path) -> None:
    telegram, _, control, _ = service(tmp_path)

    reply = telegram.command("pause", user_id=99)

    assert reply == "This bot is private."
    assert not control.paused
    assert "42" not in reply
    assert "TG_USER_ID" not in reply


def test_pause_resume_and_status_use_live_state(tmp_path: Path) -> None:
    telegram, _, control, _ = service(tmp_path)

    assert telegram.command("pause", user_id=42) == "Agent paused."
    assert control.paused
    status = telegram.command("status", user_id=42)
    assert "mode: dry_run" in status
    assert "state: paused" in status
    assert telegram.command("resume", user_id=42) == "Agent resumed."
    assert not control.paused
    assert control.wake_event.is_set()


def rich_error(error_type: type[Exception], message: str) -> Exception:
    method = SendRichMessage(
        chat_id=42,
        rich_message=InputRichMessage(html="test"),
    )
    return error_type(method=method, message=message)


def test_dry_run_preview_uses_rich_message_with_collapsed_letter(tmp_path: Path) -> None:
    telegram, database, _, bot = service(tmp_path, "dry_run")
    add_preview_vacancy(database)

    asyncio.run(telegram.send_preview(database.get("job-1"), include_actions=False))

    assert bot.messages == []
    message = bot.rich_messages[0]
    assert message["reply_markup"] is None
    details = next(
        block
        for block in message["rich_message"].blocks
        if isinstance(block, InputRichBlockDetails)
        and block.summary == "Сопроводительное письмо"
    )
    assert details.summary == "Сопроводительное письмо"
    assert details.is_open is False
    assert details.blocks[0].text == "Hello <team>"


def test_rich_preview_has_open_company_and_conditions_block(tmp_path: Path) -> None:
    telegram, database, _, bot = service(tmp_path, "dry_run")
    add_preview_vacancy(database)

    asyncio.run(telegram.send_preview(database.get("job-1"), include_actions=False))

    details = next(
        block
        for block in bot.rich_messages[0]["rich_message"].blocks
        if isinstance(block, InputRichBlockDetails)
        and block.summary == "Компания и условия"
    )
    rendered = repr(details.blocks)
    assert details.is_open is True
    assert "Example & Co" in rendered
    assert "★ 4,7/5 · 128 отзывов" in rendered
    assert "удалённо" in rendered
    assert "частичная" in rendered
    assert "Источник: данные HH" in rendered


def test_rich_preview_explains_why_it_fits_me(tmp_path: Path) -> None:
    telegram, database, _, bot = service(tmp_path, "dry_run")
    add_preview_vacancy(database)

    asyncio.run(telegram.send_preview(database.get("job-1"), include_actions=False))

    blocks = bot.rich_messages[0]["rich_message"].blocks
    heading = next(
        index
        for index, block in enumerate(blocks)
        if isinstance(block, InputRichBlockSectionHeading)
        and block.text == "Почему мне подходит"
    )
    paragraphs = blocks[heading + 1 : heading + 3]
    assert all(isinstance(block, InputRichBlockParagraph) for block in paragraphs)
    assert [
        (block.text[0].text, block.text[1]) for block in paragraphs
    ] == [
        ("Опыт: ", "backend-сервисы."),
        ("Формат: ", "частичная удалённая занятость."),
    ]
    assert all(isinstance(block.text[0], RichTextBold) for block in paragraphs)
    assert "Relevant & local" not in repr(blocks)


def test_empty_fit_summary_uses_neutral_fallback(tmp_path: Path) -> None:
    telegram, database, _, bot = service(tmp_path, "dry_run")
    add_preview_vacancy(database, fit_summary="")

    asyncio.run(telegram.send_preview(database.get("job-1"), include_actions=False))

    blocks = bot.rich_messages[0]["rich_message"].blocks
    heading = next(
        index
        for index, block in enumerate(blocks)
        if isinstance(block, InputRichBlockSectionHeading)
        and block.text == "Почему мне подходит"
    )
    paragraph = blocks[heading + 1]
    assert isinstance(paragraph, InputRichBlockParagraph)
    assert paragraph.text == [
        RichTextBold(text="Цель: "),
        "вакансия соответствует моему направлению развития.",
    ]


def test_rating_line_is_hidden_when_reviews_count_is_missing(tmp_path: Path) -> None:
    telegram, database, _, bot = service(tmp_path, "dry_run")
    add_preview_vacancy(database)
    assert database.store_company_details("job-1", rating=4.7, reviews_count=None)

    asyncio.run(telegram.send_preview(database.get("job-1"), include_actions=False))

    details = next(
        block
        for block in bot.rich_messages[0]["rich_message"].blocks
        if isinstance(block, InputRichBlockDetails)
        and block.summary == "Компания и условия"
    )
    assert "Рейтинг HH" not in repr(details.blocks)


def test_rich_rejection_falls_back_to_escaped_html(tmp_path: Path) -> None:
    telegram, database, _, bot = service(
        tmp_path,
        rich_error=rich_error(TelegramBadRequest, "method is not supported"),
    )
    add_preview_vacancy(database)

    asyncio.run(telegram.send_preview(database.get("job-1"), include_actions=False))

    assert bot.rich_messages == []
    assert len(bot.messages) == 1
    assert "Python &lt;Developer&gt;" in bot.messages[0]["text"]
    assert "Example &amp; Co" in bot.messages[0]["text"]
    assert "★ 4,7/5 · 128 отзывов" in bot.messages[0]["text"]
    assert "Формат: удалённо" in bot.messages[0]["text"]
    assert "Занятость: частичная" in bot.messages[0]["text"]
    assert "<b>Почему мне подходит</b>" in bot.messages[0]["text"]
    assert "<b>Опыт:</b> backend-сервисы." in bot.messages[0]["text"]
    assert "<b>Формат:</b> частичная удалённая занятость." in bot.messages[0]["text"]
    assert "Relevant &amp; local" not in bot.messages[0]["text"]


def test_html_fallback_bolds_only_escaped_fit_category(tmp_path: Path) -> None:
    telegram, database, _, bot = service(
        tmp_path,
        rich_error=rich_error(TelegramBadRequest, "method is not supported"),
    )
    add_preview_vacancy(database, fit_summary="Опыт & стаж: <backend & APIs>")

    asyncio.run(telegram.send_preview(database.get("job-1"), include_actions=False))

    assert (
        "<b>Опыт &amp; стаж:</b> &lt;backend &amp; APIs&gt;"
        in bot.messages[0]["text"]
    )
    assert "<b>Опыт &amp; стаж: &lt;backend" not in bot.messages[0]["text"]


def test_rich_transport_error_does_not_send_duplicate_html(tmp_path: Path) -> None:
    telegram, database, _, bot = service(
        tmp_path,
        rich_error=rich_error(TelegramNetworkError, "network disconnected"),
    )
    add_preview_vacancy(database)

    with pytest.raises(TelegramNetworkError):
        asyncio.run(
            telegram.send_preview(database.get("job-1"), include_actions=False)
        )

    assert bot.messages == []


def test_approval_preview_has_apply_and_skip_buttons(tmp_path: Path) -> None:
    telegram, database, _, bot = service(tmp_path, "approval")
    add_preview_vacancy(database)

    asyncio.run(telegram.send_preview(database.get("job-1"), include_actions=True))

    buttons = bot.rich_messages[0]["reply_markup"].inline_keyboard[0]
    assert [button.text for button in buttons] == [
        "✅ Откликнуться",
        "⏭ Пропустить",
    ]
    assert [button.style for button in buttons] == ["success", "danger"]
    assert [button.callback_data for button in buttons] == ["apply:job-1", "skip:job-1"]


def test_pending_and_stats_read_sqlite(tmp_path: Path) -> None:
    telegram, database, _, _ = service(tmp_path, "approval")
    add_preview_vacancy(database)

    assert "job-1" in telegram.command("pending", user_id=42)
    assert "pending_approval: 1" in telegram.command("stats", user_id=42)


def test_skip_callback_updates_sqlite_and_marks_same_card(tmp_path: Path) -> None:
    telegram, database, _, _ = service(tmp_path, "approval")
    telegram.approval_service = ApprovalService(
        telegram.settings,
        database,
        FakeSender(),
        now_factory=lambda: NOW,
    )
    add_preview_vacancy(database)
    callback = FakeCallback("skip:job-1")

    asyncio.run(telegram._callback_handler(callback))

    assert database.get("job-1").status is VacancyStatus.SKIPPED
    assert callback.answers == [{"text": "Vacancy skipped", "show_alert": False}]
    assert callback.message.edits[0]["reply_markup"] is None
    assert "Пропущено" in repr(callback.message.edits[0]["rich_message"])


def test_malformed_callback_is_rejected_without_service_call(tmp_path: Path) -> None:
    telegram, _, _, _ = service(tmp_path, "approval")
    callback = FakeCallback("broken")

    asyncio.run(telegram._callback_handler(callback))

    assert callback.answers[0]["show_alert"] is True
    assert callback.message.edits == []


def test_foreign_callback_cannot_change_vacancy(tmp_path: Path) -> None:
    telegram, database, _, _ = service(tmp_path, "approval")
    add_preview_vacancy(database)
    callback = FakeCallback("skip:job-1", user_id=99)

    asyncio.run(telegram._callback_handler(callback))

    assert database.get("job-1").status is VacancyStatus.PENDING_APPROVAL
    assert callback.answers == [{"text": "This bot is private.", "show_alert": True}]
    assert callback.message.edits == []


def test_card_edit_failure_does_not_undo_skip(tmp_path: Path, caplog) -> None:
    telegram, database, _, _ = service(tmp_path, "approval")
    telegram.approval_service = ApprovalService(
        telegram.settings,
        database,
        FakeSender(),
        now_factory=lambda: NOW,
    )
    add_preview_vacancy(database)
    callback = FakeCallback(
        "skip:job-1",
        message=FakeCallbackMessage(
            rich_error(TelegramNetworkError, "network disconnected")
        ),
    )

    asyncio.run(telegram._callback_handler(callback))

    assert database.get("job-1").status is VacancyStatus.SKIPPED
    assert "telegram_card_update_failed job_id=job-1" in caplog.text


def test_callback_answer_failure_does_not_hide_committed_skip(
    tmp_path: Path, caplog
) -> None:
    telegram, database, _, _ = service(tmp_path, "approval")
    telegram.approval_service = ApprovalService(
        telegram.settings,
        database,
        FakeSender(),
        now_factory=lambda: NOW,
    )
    add_preview_vacancy(database)
    callback = FakeCallback(
        "skip:job-1",
        answer_error=rich_error(TelegramNetworkError, "network disconnected"),
    )

    asyncio.run(telegram._callback_handler(callback))

    assert database.get("job-1").status is VacancyStatus.SKIPPED
    assert "Пропущено" in repr(callback.message.edits[0]["rich_message"])
    assert "telegram_callback_answer_failed" in caplog.text
