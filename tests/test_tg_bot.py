import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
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
    def __init__(
        self,
        rich_error: Exception | None = None,
        photo_error: Exception | None = None,
        message_error: Exception | None = None,
    ):
        self.message_sent = asyncio.Event()
        self.messages: list[dict] = []
        self.rich_messages: list[dict] = []
        self.photos: list[dict] = []
        self.rich_error = rich_error
        self.photo_error = photo_error
        self.message_error = message_error

    async def send_rich_message(self, **kwargs):
        if self.rich_error:
            raise self.rich_error
        self.rich_messages.append(kwargs)

    async def send_message(self, **kwargs):
        if self.message_error:
            raise self.message_error
        self.messages.append(kwargs)
        self.message_sent.set()

    async def send_photo(self, **kwargs):
        if self.photo_error:
            raise self.photo_error
        self.photos.append(kwargs)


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


class FakeTextMessage:
    def __init__(self, text: str, user_id: int = 42):
        self.text = text
        self.from_user = type("User", (), {"id": user_id})()
        self.answers: list[str] = []

    async def answer(self, text: str):
        self.answers.append(text)


class RecordingRewriter:
    def __init__(self, *results: str | Exception):
        self.results = list(results)
        self.calls: list[tuple[str, str, str, str]] = []

    async def __call__(
        self, current_letter: str, vacancy_title: str, company: str, preset: str
    ) -> str:
        self.calls.append((current_letter, vacancy_title, company, preset))
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def keyboard_callbacks(message: FakeCallbackMessage) -> list[str]:
    return [
        button.callback_data
        for row in message.edits[-1]["reply_markup"].inline_keyboard
        for button in row
    ]


def keyboard_texts(markup) -> list[str]:
    return [button.text for row in markup.inline_keyboard for button in row]


def service(
    tmp_path: Path,
    app_mode: str = "dry_run",
    rich_error: Exception | None = None,
    *,
    validate_cover_letter=lambda text: text.strip(),
    rewrite_cover_letter=None,
    now_factory=lambda: NOW,
    photo_error: Exception | None = None,
    message_error: Exception | None = None,
):
    settings = load_settings(
        profile_path=write_profile(tmp_path),
        environ={**VALID_ENV, "TG_USER_ID": "42", "APP_MODE": app_mode},
    )
    settings = replace(settings, database_path=tmp_path / "agent.db")
    database = Database(settings.database_path)
    database.init()
    control = AgentControl()
    bot = FakeBot(rich_error, photo_error, message_error)

    async def no_rewrite(*_args):
        return ""

    telegram = TelegramService(
        settings,
        database,
        FakeApprovalService(),
        control,
        bot=bot,
        now_factory=now_factory,
        validate_cover_letter=validate_cover_letter,
        rewrite_cover_letter=rewrite_cover_letter or no_rewrite,
    )
    return telegram, database, control, bot


def add_search_run(database: Database) -> None:
    database.save_search_run(
        started_at=NOW,
        finished_at=NOW + timedelta(seconds=12),
        state="completed",
        query_count=2,
        found_results=9,
        new_vacancies=4,
        duplicates=5,
        rejected_by_filter=2,
        rejected_by_llm=2,
        telegram_cards=0,
        error_count=1,
        rejection_reasons={"metadata_unknown": 2},
        error_reasons={"network_error": 1},
        last_safe_error="network_error",
        circuit_reason="page_structure_changed",
    )


def add_preview_vacancy(
    database: Database,
    fit_summary: str = (
        "Опыт: backend-сервисы.\nФормат: частичная удалённая занятость."
    ),
    job_id: str = "job-1",
) -> None:
    assert database.discover(
        job_id=job_id,
        title="Python <Developer>",
        company="Example & Co",
        company_url="https://hh.ru/employer/123",
        url=f"https://example.com/vacancy/{job_id}",
        description_hash="hash",
        search_query="Python",
        employment_form="PART",
        work_format="REMOTE",
        discovered_at=NOW,
    )
    assert database.store_company_details(job_id, rating=4.7, reviews_count=128)
    assert database.request_approval(
        job_id=job_id,
        cover_letter="Hello <team>",
        llm_decision=True,
        llm_reason="Relevant & local",
        confidence=0.87,
        fit_summary=fit_summary,
        now=NOW,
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


def test_resume_cannot_bypass_failed_llm_startup(tmp_path: Path) -> None:
    telegram, _, control, _ = service(tmp_path)
    control.llm_ready = False
    control.paused = True

    reply = telegram.command("resume", user_id=42)

    assert reply == "LLM unavailable. Restart the process or confirm a provider switch before resuming."
    assert control.paused is True
    assert control.wake_event.is_set() is False


def test_pause_for_llm_marks_not_ready_and_notifies(tmp_path: Path) -> None:
    telegram, _, control, bot = service(tmp_path)
    control.next_run_at = NOW

    asyncio.run(telegram.pause_for_llm("daily_limit"))

    assert control.llm_ready is False
    assert control.paused is True
    assert control.next_run_at is None
    assert "LLM unavailable" in bot.messages[-1]["text"]


def test_diagnostics_shows_last_search_run(tmp_path: Path) -> None:
    telegram, database, control, _ = service(tmp_path)
    add_search_run(database)
    control.circuit_reason = "metadata_unknown_ratio"
    control.next_run_at = NOW + timedelta(minutes=30)

    reply = telegram.command("diagnostics", user_id=42)

    assert "длительность: 12 с" in reply
    assert "запросы: 2" in reply
    assert "найдено: 9" in reply
    assert "новые: 4" in reply
    assert "дубли: 5" in reply
    assert "фильтр: 2" in reply
    assert "LLM: 2" in reply
    assert "metadata_unknown=2" in reply
    assert "карточки: 0" in reply
    assert "ошибки: 1" in reply
    assert "network_error" in reply
    assert "breaker: open (metadata_unknown_ratio)" in reply
    assert "следующий запуск:" in reply


def test_foreign_user_cannot_read_diagnostics(tmp_path: Path) -> None:
    telegram, database, _, _ = service(tmp_path)
    add_search_run(database)

    assert telegram.command("diagnostics", user_id=99) == "This bot is private."


def test_resume_clears_runtime_breaker_but_keeps_saved_diagnostics(
    tmp_path: Path,
) -> None:
    telegram, database, control, _ = service(tmp_path)
    add_search_run(database)
    control.paused = True
    control.circuit_reason = "page_structure_changed"
    control.consecutive_search_errors = 3
    control.next_run_at = NOW + timedelta(minutes=30)

    assert telegram.command("resume", 42) == "Agent resumed."
    assert not control.paused
    assert control.circuit_reason == ""
    assert control.consecutive_search_errors == 0
    assert control.next_run_at is None
    assert control.wake_event.is_set()
    assert database.latest_search_run().circuit_reason == "page_structure_changed"
    diagnostics = telegram.command("diagnostics", 42)
    assert "breaker: closed" in diagnostics
    assert "last breaker: page_structure_changed" in diagnostics


def test_provider_switch_confirmation_is_single_and_owner_only(tmp_path: Path) -> None:
    telegram, _, _, bot = service(tmp_path)

    async def scenario() -> bool:
        pending = asyncio.create_task(
            telegram.request_provider_switch("mistral", "groq", "rate_limit")
        )
        await bot.message_sent.wait()
        callback_data = bot.messages[-1]["reply_markup"].inline_keyboard[0][0].callback_data
        assert len(callback_data.encode()) <= 64
        assert await telegram.request_provider_switch(
            "mistral", "openrouter", "timeout"
        ) is False
        await telegram._callback_handler(FakeCallback(callback_data, user_id=7))
        assert not pending.done()
        await telegram._callback_handler(FakeCallback(callback_data, user_id=42))
        return await pending

    assert asyncio.run(scenario()) is True


def test_stale_provider_switch_button_does_not_change_state(tmp_path: Path) -> None:
    telegram, _, _, _ = service(tmp_path)
    callback = FakeCallback("llm:stale:groq:yes", user_id=42)

    asyncio.run(telegram._callback_handler(callback))

    assert callback.answers[-1]["show_alert"] is True
    assert "устарело" in callback.answers[-1]["text"].lower()


def test_declined_provider_switch_keeps_agent_paused(tmp_path: Path) -> None:
    telegram, _, _, bot = service(tmp_path)

    async def scenario() -> bool:
        pending = asyncio.create_task(
            telegram.request_provider_switch("mistral", "groq", "timeout")
        )
        await bot.message_sent.wait()
        callback_data = bot.messages[-1]["reply_markup"].inline_keyboard[0][1].callback_data
        await telegram._callback_handler(FakeCallback(callback_data, user_id=42))
        return await pending

    assert asyncio.run(scenario()) is False
    assert telegram.control.paused is True
    assert telegram.control.llm_ready is False


def test_accepted_provider_switch_unpauses_and_wakes_agent(tmp_path: Path) -> None:
    telegram, _, _, bot = service(tmp_path)

    async def scenario() -> bool:
        pending = asyncio.create_task(
            telegram.request_provider_switch("mistral", "groq", "timeout")
        )
        await bot.message_sent.wait()
        callback_data = bot.messages[-1]["reply_markup"].inline_keyboard[0][0].callback_data
        await telegram._callback_handler(FakeCallback(callback_data, user_id=42))
        return await pending

    assert asyncio.run(scenario()) is True
    assert telegram.control.paused is False
    assert telegram.control.llm_ready is True
    assert telegram.control.wake_event.is_set()


def test_wrong_provider_switch_button_is_stale(tmp_path: Path) -> None:
    telegram, _, _, bot = service(tmp_path)

    async def scenario() -> None:
        pending = asyncio.create_task(
            telegram.request_provider_switch("mistral", "groq", "timeout")
        )
        await bot.message_sent.wait()
        callback_data = bot.messages[-1]["reply_markup"].inline_keyboard[0][0].callback_data
        wrong_provider = callback_data.replace(":groq:", ":openrouter:")
        callback = FakeCallback(wrong_provider, user_id=42)
        await telegram._callback_handler(callback)
        assert not pending.done()
        assert callback.answers[-1]["show_alert"] is True
        assert "устарело" in callback.answers[-1]["text"].lower()
        await telegram._callback_handler(
            FakeCallback(
                bot.messages[-1]["reply_markup"].inline_keyboard[0][1].callback_data,
                user_id=42,
            )
        )
        assert await pending is False

    asyncio.run(scenario())


def test_provider_switch_notification_error_keeps_agent_paused(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    telegram, _, _, _ = service(
        tmp_path,
        message_error=rich_error(TelegramNetworkError, "offline secret"),
    )

    with caplog.at_level(logging.WARNING):
        result = asyncio.run(
            telegram.request_provider_switch("mistral", "groq", "timeout")
        )

    assert result is False
    assert telegram.control.paused is True
    assert telegram.control.llm_ready is False
    assert telegram._provider_switch is None
    assert "TelegramNetworkError" in caplog.text
    assert "offline secret" not in caplog.text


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
    assert [button.callback_data for button in buttons] == ["apply:job-1:1", "skip:job-1"]


def test_repeated_preview_is_marked_as_already_sent(tmp_path: Path) -> None:
    telegram, database, _, bot = service(tmp_path, "approval")
    add_preview_vacancy(database)

    asyncio.run(
        telegram.send_preview(
            database.get("job-1"), include_actions=True, previously_sent=True
        )
    )

    assert "Уже присылалась" in repr(bot.rich_messages[0]["rich_message"].blocks)


def test_approval_preview_adds_edit_button_and_dry_run_has_no_actions(
    tmp_path: Path,
) -> None:
    approval, database, _, approval_bot = service(tmp_path, "approval")
    add_preview_vacancy(database)

    asyncio.run(approval.send_preview(database.get("job-1"), include_actions=True))

    keyboard = approval_bot.rich_messages[0]["reply_markup"].inline_keyboard
    assert [button.callback_data for button in keyboard[0]] == [
        "apply:job-1:1",
        "skip:job-1",
    ]
    assert [button.callback_data for button in keyboard[1]] == ["edit:job-1"]
    assert all(len(button.callback_data.encode()) <= 64 for row in keyboard for button in row)

    dry_path = tmp_path / "dry"
    dry_path.mkdir()
    dry_run, _, _, dry_bot = service(dry_path, "dry_run")
    asyncio.run(dry_run.send_preview(database.get("job-1"), include_actions=False))
    assert dry_bot.rich_messages[0]["reply_markup"] is None


def test_edit_menu_back_and_invalid_callback_shape(tmp_path: Path) -> None:
    telegram, database, _, _ = service(tmp_path, "approval")
    add_preview_vacancy(database)
    edit = FakeCallback("edit:job-1")

    asyncio.run(telegram._callback_handler(edit))

    keyboard = edit.message.edits[0]["reply_markup"].inline_keyboard
    callbacks = [button.callback_data for row in keyboard for button in row]
    assert keyboard_texts(edit.message.edits[0]["reply_markup"]) == [
        "✍️ Изменить вручную",
        "✂️ Короче",
        "💼 Профессиональнее",
        "🗣 Проще",
        "🎯 Конкретнее",
        "↩️ Назад",
    ]
    assert "manual:job-1" in callbacks
    assert {f"rewrite:{preset}:job-1" for preset in ("shorter", "professional", "simpler", "concrete")} <= set(callbacks)
    assert "back:job-1" in callbacks
    assert all(len(data.encode()) <= 64 for data in callbacks)

    telegram._edit_session = None
    back = FakeCallback("back:job-1", message=edit.message)
    asyncio.run(telegram._callback_handler(back))
    assert keyboard_callbacks(edit.message) == [
        "apply:job-1:1",
        "skip:job-1",
        "edit:job-1",
    ]

    for malformed in ("unknown:job-1", "edit:missing", "save:unknown:job-1"):
        callback = FakeCallback(malformed)
        asyncio.run(telegram._callback_handler(callback))
        assert callback.answers[-1]["show_alert"] is True


def test_foreign_user_cannot_open_edit_menu(tmp_path: Path) -> None:
    telegram, database, _, _ = service(tmp_path, "approval")
    add_preview_vacancy(database)
    callback = FakeCallback("edit:job-1", user_id=99)

    asyncio.run(telegram._callback_handler(callback))

    assert callback.answers == [{"text": "This bot is private.", "show_alert": True}]
    assert callback.message.edits == []


def test_manual_message_replaces_pending_cover_letter(tmp_path: Path) -> None:
    telegram, database, _, _ = service(tmp_path, "approval")
    add_preview_vacancy(database)
    source = FakeCallback("edit:job-1")
    asyncio.run(telegram._callback_handler(source))
    asyncio.run(telegram._callback_handler(FakeCallback("manual:job-1")))
    message = FakeTextMessage("Новое письмо.")

    asyncio.run(telegram._text_handler(message))

    assert database.get("job-1").cover_letter == "Новое письмо."
    assert telegram._edit_session is None
    assert "Новое письмо." in repr(source.message.edits[-1]["rich_message"])


@pytest.mark.parametrize(
    "raw",
    ["", "# Markdown", "https://extra.example", "x" * 2_001],
)
def test_invalid_manual_text_never_replaces_cover_letter(tmp_path: Path, raw: str) -> None:
    telegram, database, _, _ = service(
        tmp_path, "approval", validate_cover_letter=lambda _text: ""
    )
    add_preview_vacancy(database)
    asyncio.run(telegram._callback_handler(FakeCallback("edit:job-1")))
    asyncio.run(telegram._callback_handler(FakeCallback("manual:job-1")))

    asyncio.run(telegram._text_handler(FakeTextMessage(raw)))

    assert database.get("job-1").cover_letter == "Hello <team>"
    assert telegram._edit_session.mode == "manual"


def test_command_and_foreign_text_do_not_save_manual_letter(tmp_path: Path) -> None:
    telegram, database, _, _ = service(
        tmp_path,
        "approval",
        validate_cover_letter=lambda _text: (_ for _ in ()).throw(
            AssertionError("commands and foreign messages are not letters")
        ),
    )
    add_preview_vacancy(database)
    asyncio.run(telegram._callback_handler(FakeCallback("edit:job-1")))
    asyncio.run(telegram._callback_handler(FakeCallback("manual:job-1")))
    assert telegram._edit_session.mode == "manual"

    asyncio.run(telegram._text_handler(FakeTextMessage("/cancel")))
    foreign = FakeTextMessage("Чужая версия.", user_id=99)
    asyncio.run(telegram._text_handler(foreign))

    assert database.get("job-1").cover_letter == "Hello <team>"
    assert foreign.answers == ["This bot is private."]


def test_manual_session_expires_and_new_edit_replaces_it(tmp_path: Path) -> None:
    now = [NOW]
    telegram, database, _, _ = service(
        tmp_path, "approval", now_factory=lambda: now[0]
    )
    add_preview_vacancy(database)
    add_preview_vacancy(database, job_id="job-2")
    source = FakeCallback("edit:job-1")
    asyncio.run(telegram._callback_handler(source))
    asyncio.run(telegram._callback_handler(FakeCallback("manual:job-1")))
    assert telegram._edit_session.mode == "manual"
    now[0] += timedelta(minutes=15, seconds=1)

    late = FakeTextMessage("Поздняя версия.")
    asyncio.run(telegram._text_handler(late))
    assert database.get("job-1").cover_letter == "Hello <team>"
    assert late.answers == ["Время редактирования истекло."]
    assert keyboard_callbacks(source.message) == [
        "apply:job-1:1",
        "skip:job-1",
        "edit:job-1",
    ]

    asyncio.run(telegram._callback_handler(FakeCallback("edit:job-1")))
    asyncio.run(telegram._callback_handler(FakeCallback("manual:job-1")))
    asyncio.run(telegram._callback_handler(FakeCallback("edit:job-2")))
    asyncio.run(telegram._text_handler(FakeTextMessage("Не для первой вакансии.")))

    assert database.get("job-1").cover_letter == "Hello <team>"
    assert database.get("job-2").cover_letter == "Hello <team>"


def test_manual_save_requires_pending_status(tmp_path: Path) -> None:
    telegram, database, _, _ = service(tmp_path, "approval")
    add_preview_vacancy(database)
    asyncio.run(telegram._callback_handler(FakeCallback("edit:job-1")))
    asyncio.run(telegram._callback_handler(FakeCallback("manual:job-1")))
    assert telegram._edit_session.mode == "manual"
    assert database.skip("job-1", 42, 42)

    message = FakeTextMessage("Слишком поздно.")
    asyncio.run(telegram._text_handler(message))

    assert database.get("job-1").cover_letter == "Hello <team>"
    assert message.answers == ["Вакансия уже недоступна."]


def test_manual_start_rechecks_pending_status_before_prompt(tmp_path: Path) -> None:
    telegram, database, _, _ = service(tmp_path, "approval")
    add_preview_vacancy(database)
    asyncio.run(telegram._callback_handler(FakeCallback("edit:job-1")))
    assert database.skip("job-1", 42, 42)
    manual = FakeCallback("manual:job-1")

    asyncio.run(telegram._callback_handler(manual))

    assert telegram._edit_session.mode == "menu"
    assert manual.answers[-1]["show_alert"] is True
    assert "Отправьте новое письмо" not in manual.answers[-1]["text"]


def test_cancel_command_restores_pending_source_card(tmp_path: Path) -> None:
    telegram, database, _, _ = service(tmp_path, "approval")
    add_preview_vacancy(database)
    source = FakeCallback("edit:job-1")
    asyncio.run(telegram._callback_handler(source))
    asyncio.run(telegram._callback_handler(FakeCallback("manual:job-1")))

    command = FakeTextMessage("/cancel")
    asyncio.run(telegram._command_handler(command))

    assert telegram._edit_session is None
    assert keyboard_callbacks(source.message) == [
        "apply:job-1:1",
        "skip:job-1",
        "edit:job-1",
    ]


def test_captcha_blocks_manual_start_and_cancels_manual_session(tmp_path: Path) -> None:
    async def exercise() -> None:
        telegram, database, _, bot = service(tmp_path, "approval")
        add_preview_vacancy(database)
        source = FakeCallback("edit:job-1")
        await telegram._callback_handler(source)
        await telegram._callback_handler(FakeCallback("manual:job-1"))
        assert telegram._edit_session.mode == "manual"
        task = asyncio.create_task(
            telegram.request_captcha(Path("captcha.png"), "Python", 60)
        )
        await asyncio.sleep(0)
        assert telegram._edit_session is None
        assert len(bot.photos) == 1
        assert keyboard_callbacks(source.message) == [
            "apply:job-1:1",
            "skip:job-1",
            "edit:job-1",
        ]

        blocked = FakeCallback("edit:job-1")
        await telegram._callback_handler(blocked)
        blocked_manual = FakeCallback("manual:job-1")
        await telegram._callback_handler(blocked_manual)
        assert blocked.message.edits
        assert blocked_manual.answers[-1]["show_alert"] is True
        assert telegram._edit_session.mode == "menu"

        assert telegram.command("cancel", 42) == "Current CAPTCHA request cancelled."
        assert await task is None
        assert telegram._edit_session is not None
        assert telegram._edit_session.mode == "menu"
        assert keyboard_callbacks(blocked.message) == [
            "manual:job-1",
            "rewrite:shorter:job-1",
            "rewrite:professional:job-1",
            "rewrite:simpler:job-1",
            "rewrite:concrete:job-1",
            "back:job-1",
        ]
        await telegram._callback_handler(FakeCallback("manual:job-1"))
        assert telegram._edit_session.mode == "manual"

    asyncio.run(exercise())


def test_captcha_photo_error_clears_future_and_allows_manual_editor(
    tmp_path: Path,
) -> None:
    telegram, database, _, _ = service(
        tmp_path,
        "approval",
        photo_error=rich_error(TelegramNetworkError, "offline"),
    )
    add_preview_vacancy(database)
    source = FakeCallback("edit:job-1")
    asyncio.run(telegram._callback_handler(source))
    asyncio.run(telegram._callback_handler(FakeCallback("manual:job-1")))

    with pytest.raises(TelegramNetworkError, match="offline"):
        asyncio.run(telegram.request_captcha(Path("captcha.png"), "Python", 60))

    assert telegram._captcha_future is None
    assert keyboard_callbacks(source.message) == [
        "apply:job-1:1",
        "skip:job-1",
        "edit:job-1",
    ]
    asyncio.run(telegram._callback_handler(FakeCallback("edit:job-1")))
    asyncio.run(telegram._callback_handler(FakeCallback("manual:job-1")))
    assert telegram._edit_session.mode == "manual"


def test_rewrite_uses_latest_letter_and_saves_only_after_confirmation(
    tmp_path: Path,
) -> None:
    rewriter = RecordingRewriter("Переписанное письмо.")
    telegram, database, _, bot = service(
        tmp_path, "approval", rewrite_cover_letter=rewriter
    )
    add_preview_vacancy(database)
    assert database.update_pending_cover_letter("job-1", "Актуальная версия.")
    source = FakeCallback("edit:job-1")
    asyncio.run(telegram._callback_handler(source))

    asyncio.run(telegram._callback_handler(FakeCallback("rewrite:shorter:job-1")))

    assert rewriter.calls == [
        ("Актуальная версия.", "Python <Developer>", "Example & Co", "shorter")
    ]
    assert database.get("job-1").cover_letter == "Актуальная версия."
    draft_id = telegram._edit_session.draft_id
    assert len(source.message.edits) == 1
    assert len(bot.messages) == 1
    assert "Переписанное письмо." in bot.messages[0]["text"]
    assert keyboard_texts(bot.messages[0]["reply_markup"]) == [
        "✅ Сохранить",
        "↩️ Отменить",
    ]
    callbacks = [
        button.callback_data
        for row in bot.messages[0]["reply_markup"].inline_keyboard
        for button in row
    ]
    assert callbacks == [f"save:{draft_id}:job-1", f"cancel:{draft_id}:job-1"]

    asyncio.run(telegram._callback_handler(FakeCallback(f"save:{draft_id}:job-1")))

    assert database.get("job-1").cover_letter == "Переписанное письмо."
    assert telegram._edit_session is None
    assert "Переписанное письмо." in repr(source.message.edits[-1]["rich_message"])
    assert keyboard_callbacks(source.message) == [
        "apply:job-1:3",
        "skip:job-1",
        "edit:job-1",
    ]


def test_draft_save_rechecks_owner_vacancy_and_timeout(tmp_path: Path) -> None:
    now = [NOW]
    rewriter = RecordingRewriter("Черновик.")
    telegram, database, _, _ = service(
        tmp_path,
        "approval",
        rewrite_cover_letter=rewriter,
        now_factory=lambda: now[0],
    )
    add_preview_vacancy(database)
    source = FakeCallback("edit:job-1")
    asyncio.run(telegram._callback_handler(source))
    asyncio.run(telegram._callback_handler(FakeCallback("rewrite:shorter:job-1")))
    draft_id = telegram._edit_session.draft_id
    assert draft_id

    foreign = FakeCallback(f"save:{draft_id}:job-1", user_id=99)
    asyncio.run(telegram._callback_handler(foreign))
    wrong_vacancy = FakeCallback(f"save:{draft_id}:job-2")
    asyncio.run(telegram._callback_handler(wrong_vacancy))
    now[0] += timedelta(minutes=15, seconds=1)
    expired = FakeCallback(f"save:{draft_id}:job-1")
    asyncio.run(telegram._callback_handler(expired))

    assert database.get("job-1").cover_letter == "Hello <team>"
    assert foreign.answers[-1]["show_alert"] is True
    assert wrong_vacancy.answers[-1]["show_alert"] is True
    assert expired.answers[-1]["show_alert"] is True
    assert keyboard_callbacks(source.message) == [
        "apply:job-1:1",
        "skip:job-1",
        "edit:job-1",
    ]


def test_stale_draft_cannot_save_newer_rewrite_and_restores_source(
    tmp_path: Path,
) -> None:
    rewriter = RecordingRewriter("Первый черновик.", "Второй черновик.")
    telegram, database, _, _ = service(
        tmp_path, "approval", rewrite_cover_letter=rewriter
    )
    add_preview_vacancy(database)
    asyncio.run(telegram._callback_handler(FakeCallback("edit:job-1")))
    asyncio.run(telegram._callback_handler(FakeCallback("rewrite:shorter:job-1")))
    stale_id = telegram._edit_session.draft_id
    fresh_source = FakeCallback("edit:job-1")
    asyncio.run(telegram._callback_handler(fresh_source))
    asyncio.run(telegram._callback_handler(FakeCallback("rewrite:simpler:job-1")))
    fresh_id = telegram._edit_session.draft_id

    asyncio.run(telegram._callback_handler(FakeCallback(f"save:{stale_id}:job-1")))
    assert database.get("job-1").cover_letter == "Hello <team>"
    assert telegram._edit_session is not None
    assert telegram._edit_session.draft_id == fresh_id
    asyncio.run(telegram._callback_handler(FakeCallback(f"save:{fresh_id}:job-1")))

    assert database.get("job-1").cover_letter == "Второй черновик."
    assert telegram._edit_session is None
    assert keyboard_callbacks(fresh_source.message) == [
        "apply:job-1:2",
        "skip:job-1",
        "edit:job-1",
    ]


def test_cancel_or_rewrite_error_leaves_source_letter_unchanged(tmp_path: Path) -> None:
    rewriter = RecordingRewriter("Черновик.", RuntimeError("LLM unavailable"))
    telegram, database, _, _ = service(
        tmp_path, "approval", rewrite_cover_letter=rewriter
    )
    add_preview_vacancy(database)
    source = FakeCallback("edit:job-1")
    asyncio.run(telegram._callback_handler(source))
    asyncio.run(telegram._callback_handler(FakeCallback("rewrite:shorter:job-1")))
    draft_id = telegram._edit_session.draft_id
    assert draft_id

    asyncio.run(telegram._callback_handler(FakeCallback(f"cancel:{draft_id}:job-1")))
    assert database.get("job-1").cover_letter == "Hello <team>"
    assert keyboard_callbacks(source.message) == [
        "apply:job-1:1",
        "skip:job-1",
        "edit:job-1",
    ]

    retry = FakeCallback("edit:job-1")
    asyncio.run(telegram._callback_handler(retry))
    error = FakeCallback("rewrite:simpler:job-1")
    asyncio.run(telegram._callback_handler(error))

    assert database.get("job-1").cover_letter == "Hello <team>"
    assert error.answers[-1]["show_alert"] is True


def test_saved_draft_is_not_rolled_back_when_card_update_fails(tmp_path: Path) -> None:
    rewriter = RecordingRewriter("Сохранённый черновик.")
    telegram, database, _, _ = service(
        tmp_path, "approval", rewrite_cover_letter=rewriter
    )
    add_preview_vacancy(database)
    source = FakeCallback("edit:job-1")
    asyncio.run(telegram._callback_handler(source))
    asyncio.run(telegram._callback_handler(FakeCallback("rewrite:shorter:job-1")))
    draft_id = telegram._edit_session.draft_id
    source.message.edit_error = rich_error(TelegramNetworkError, "offline")

    asyncio.run(telegram._callback_handler(FakeCallback(f"save:{draft_id}:job-1")))

    assert database.get("job-1").cover_letter == "Сохранённый черновик."


def test_cancel_during_delayed_rewrite_discards_late_result(tmp_path: Path) -> None:
    async def exercise() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def delayed_rewrite(*_args) -> str:
            started.set()
            await release.wait()
            return "Опоздавший черновик."

        telegram, database, _, bot = service(
            tmp_path, "approval", rewrite_cover_letter=delayed_rewrite
        )
        add_preview_vacancy(database)
        source = FakeCallback("edit:job-1")
        await telegram._callback_handler(source)
        rewrite = FakeCallback("rewrite:shorter:job-1")
        task = asyncio.create_task(telegram._callback_handler(rewrite))
        await started.wait()

        await telegram._command_handler(FakeTextMessage("/cancel"))
        release.set()
        await task

        assert telegram._edit_session is None
        assert database.get("job-1").cover_letter == "Hello <team>"
        assert bot.messages == []
        assert keyboard_callbacks(source.message) == [
            "apply:job-1:1",
            "skip:job-1",
            "edit:job-1",
        ]

    asyncio.run(exercise())


def test_new_edit_during_delayed_rewrite_preserves_new_session(tmp_path: Path) -> None:
    async def exercise() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def delayed_rewrite(*_args) -> str:
            started.set()
            await release.wait()
            return "Опоздавший черновик."

        telegram, database, _, bot = service(
            tmp_path, "approval", rewrite_cover_letter=delayed_rewrite
        )
        add_preview_vacancy(database)
        add_preview_vacancy(database, job_id="job-2")
        await telegram._callback_handler(FakeCallback("edit:job-1"))
        task = asyncio.create_task(
            telegram._callback_handler(FakeCallback("rewrite:shorter:job-1"))
        )
        await started.wait()

        fresh_source = FakeCallback("edit:job-2")
        await telegram._callback_handler(fresh_source)
        release.set()
        await task

        assert telegram._edit_session is not None
        assert telegram._edit_session.job_id == "job-2"
        assert telegram._edit_session.mode == "menu"
        assert bot.messages == []

    asyncio.run(exercise())


def test_stale_back_for_other_vacancy_preserves_active_session(tmp_path: Path) -> None:
    telegram, database, _, _ = service(tmp_path, "approval")
    add_preview_vacancy(database)
    add_preview_vacancy(database, job_id="job-2")
    active_source = FakeCallback("edit:job-2")
    asyncio.run(telegram._callback_handler(active_source))
    stale_back = FakeCallback("back:job-1")

    asyncio.run(telegram._callback_handler(stale_back))

    assert telegram._edit_session is not None
    assert telegram._edit_session.job_id == "job-2"
    assert keyboard_callbacks(stale_back.message) == [
        "apply:job-1:1",
        "skip:job-1",
        "edit:job-1",
    ]


def test_captcha_preserves_automatic_draft_session(tmp_path: Path) -> None:
    async def exercise() -> None:
        telegram, database, _, _ = service(
            tmp_path,
            "approval",
            rewrite_cover_letter=RecordingRewriter("Черновик."),
        )
        add_preview_vacancy(database)
        await telegram._callback_handler(FakeCallback("edit:job-1"))
        await telegram._callback_handler(FakeCallback("rewrite:shorter:job-1"))
        draft_id = telegram._edit_session.draft_id

        captcha = asyncio.create_task(
            telegram.request_captcha(Path("captcha.png"), "Python", 60)
        )
        await asyncio.sleep(0)

        assert telegram._edit_session is not None
        assert telegram._edit_session.draft_id == draft_id
        assert telegram.command("cancel", 42) == "Current CAPTCHA request cancelled."
        assert await captcha is None
        assert telegram._edit_session is not None
        assert telegram._edit_session.draft_id == draft_id

    asyncio.run(exercise())


def test_draft_preview_send_error_restores_source_card(tmp_path: Path) -> None:
    telegram, database, _, _ = service(
        tmp_path,
        "approval",
        rewrite_cover_letter=RecordingRewriter("Черновик."),
        message_error=rich_error(TelegramNetworkError, "offline"),
    )
    add_preview_vacancy(database)
    source = FakeCallback("edit:job-1")
    asyncio.run(telegram._callback_handler(source))
    rewrite = FakeCallback("rewrite:shorter:job-1")

    asyncio.run(telegram._callback_handler(rewrite))

    assert telegram._edit_session is None
    assert rewrite.answers[-1]["show_alert"] is True
    assert keyboard_callbacks(source.message) == [
        "apply:job-1:1",
        "skip:job-1",
        "edit:job-1",
    ]


def test_documentation_uses_approved_labels_and_permit_expiry_wording() -> None:
    root = Path(__file__).parents[1]
    readme = (root / "README.md").read_text()
    checklist = (root / "SETUP_CHECKLIST.md").read_text()

    for document in (readme, checklist):
        for label in (
            "✍️ Изменить вручную",
            "🗣 Проще",
            "✅ Сохранить",
            "↩️ Отменить",
        ):
            assert label in document
    assert "Просроченная карточка становится `expired`" not in readme
    assert (
        "Истёкшее одноразовое разрешение после `Откликнуться`"
        in " ".join(readme.split())
    )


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


@pytest.mark.parametrize("callback_data", ["apply:job-1", "apply:job-1:1"])
def test_old_apply_button_refreshes_card_without_submitting(
    tmp_path: Path, callback_data: str
) -> None:
    telegram, database, _, _ = service(tmp_path, "approval")
    telegram.approval_service = ApprovalService(
        replace(telegram.settings, enable_real_apply=True), database, FakeSender()
    )
    add_preview_vacancy(database)
    assert database.update_pending_cover_letter("job-1", "Актуальное письмо.")
    callback = FakeCallback(callback_data)

    asyncio.run(telegram._callback_handler(callback))

    assert database.get("job-1").status is VacancyStatus.PENDING_APPROVAL
    assert keyboard_callbacks(callback.message)[0] == "apply:job-1:2"
    assert "Актуальное письмо." in repr(callback.message.edits[-1]["rich_message"])
