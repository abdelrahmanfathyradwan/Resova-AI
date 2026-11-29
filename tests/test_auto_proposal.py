"""Tests for automatic technical proposal generation on matching Mostaql projects."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from sqlalchemy.orm import Session, sessionmaker

from resova.config.settings import Settings
from resova.db.base import Base
from resova.db.models import (
    AutoProposalJob,
    AutoProposalJobStatus,
    Platform,
    Project,
    ProposalAccessToken,
    ProposalDraft,
    ProposalEditorStatus,
    SourceKind,
    TelegramUser,
    TelegramUserRole,
    TelegramUserStatus,
)
from resova.db.session import create_db_engine, create_session_factory
from resova.services.auto_proposal import (
    _get_proposal_recipients,
    enqueue_if_eligible,
    process_next_pending_job,
    process_pending_jobs,
)
from resova.services.technical_proposal import ProposalSections, TechnicalProposalService
from resova.telegram.bot import TelegramNotifier
from resova.utils.errors import AIError, TelegramError


@pytest.fixture()
def auto_env(tmp_path: Path) -> tuple[sessionmaker[Session], Settings, str]:
    db_url = f"sqlite:///{(tmp_path / 'auto-prop.db').as_posix()}"
    settings = Settings(
        _env_file=None,
        database_url=db_url,
        enable_email_ingestion=False,
        enable_ai_analysis=True,
        openai_api_key="sk-test-dummy-key",
        enable_telegram=True,
        telegram_bot_token="123456:TEST-BOT-TOKEN",
        telegram_allowed_user_id=888001,
        telegram_owner_id=888001,
    )
    eng = create_db_engine(db_url)
    Base.metadata.create_all(eng)
    factory = create_session_factory(eng)
    with factory() as sess:
        owner = TelegramUser(
            telegram_chat_id=888001,
            username="auto_owner",
            first_name="مهندس",
            role=TelegramUserRole.owner,
            status=TelegramUserStatus.active,
        )
        other = TelegramUser(
            telegram_chat_id=888002,
            username="other_user",
            first_name="آخر",
            role=TelegramUserRole.user,
            status=TelegramUserStatus.active,
        )
        sess.add_all([owner, other])
        sess.commit()
    eng.dispose()
    return factory, settings, db_url


def _add_project(
    sess: Session,
    *,
    platform: Platform = Platform.mostaql,
    title: str = "تصميم مخططات تكييف HVAC",
) -> Project:
    proj = Project(
        platform=platform,
        source_kind=SourceKind.website_page,
        title=title,
        description="مطلوب تصميم مخططات التكييف وحساب الأحمال الحرارية.",
    )
    sess.add(proj)
    sess.commit()
    return proj


def _fake_sections(*_args: object, **_kwargs: object) -> ProposalSections:
    return ProposalSections(
        intro="مقدمة احترافية",
        understanding="فهم واضح لمتطلبات التكييف",
        proposed_solution="تصميم مخططات HVAC وفق المعايير",
        scope_of_work="حساب الأحمال ورسم الدكت",
        methodology="مراجعة -> تصميم -> تسليم",
        deliverables="ملفات AutoCAD وPDF",
        timeline="مدة تقديرية مبدئية 7 أيام",
        cost="",
        closing="يسعدني تواصلكم",
    )


def test_auto_proposal_threshold_80_65_and_below_65(
    auto_env: tuple[sessionmaker[Session], Settings, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, settings, _ = auto_env
    monkeypatch.setattr(TechnicalProposalService, "_call_openai_full", _fake_sections)
    sent_msgs: list[int] = []
    monkeypatch.setattr(
        TelegramNotifier,
        "_send_message",
        lambda self, text, chat_id=None, reply_markup=None, parse_mode=None: (
            sent_msgs.append(chat_id or 0) or {"message_id": 10, "ok": True}
        ),
    )

    with factory() as sess:
        p80 = _add_project(sess, title="مشروع 80%")
        p65 = _add_project(sess, title="مشروع 65%")
        p64 = _add_project(sess, title="مشروع 64%")
        p_kh = _add_project(sess, platform=Platform.khamsat, title="مشروع خمسات")

        assert enqueue_if_eligible(sess, settings, p80.id, 80) is not None
        assert enqueue_if_eligible(sess, settings, p65.id, 65) is not None
        assert enqueue_if_eligible(sess, settings, p64.id, 64) is None
        assert enqueue_if_eligible(sess, settings, p_kh.id, 90) is None
        sess.commit()

    results = process_pending_jobs(factory, settings)
    assert len(results) == 2
    assert all(r["status"] == "generated" for r in results)
    # Both owner (888001) and the other active user (888002) must receive a notification
    # for each of the two drafts — 2 drafts × 2 recipients = 4 sends total.
    assert len(sent_msgs) == 4
    assert set(sent_msgs) == {888001, 888002}

    with factory() as sess:
        drafts = sess.query(ProposalDraft).all()
        assert len(drafts) == 2
        assert all(d.is_ai_generated is True for d in drafts)
        assert all(d.editor_status == ProposalEditorStatus.draft for d in drafts)


def test_idempotency_across_rediscovery_and_restart(
    auto_env: tuple[sessionmaker[Session], Settings, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, settings, db_url = auto_env
    monkeypatch.setattr(TechnicalProposalService, "_call_openai_full", _fake_sections)
    monkeypatch.setattr(
        TelegramNotifier,
        "_send_message",
        lambda *a, **kw: {"message_id": 11, "ok": True},
    )

    with factory() as sess:
        proj = _add_project(sess)
        j1 = enqueue_if_eligible(sess, settings, proj.id, 85)
        j2 = enqueue_if_eligible(sess, settings, proj.id, 85)
        sess.commit()
        assert j1 is not None and j2 is not None and j1.id == j2.id

    process_pending_jobs(factory, settings)

    # Simulate app restart with a brand new engine/session_factory
    new_eng = create_db_engine(db_url)
    new_factory = create_session_factory(new_eng)
    try:
        with new_factory() as sess:
            j3 = enqueue_if_eligible(sess, settings, proj.id, 85)
            sess.commit()
            assert j3 is not None
            assert j3.status == AutoProposalJobStatus.generated
        res = process_pending_jobs(new_factory, settings)
        assert res == []
        with new_factory() as sess:
            assert sess.query(ProposalDraft).count() == 1
    finally:
        new_eng.dispose()


def test_parallel_workers_do_not_duplicate_drafts(
    auto_env: tuple[sessionmaker[Session], Settings, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, settings, _ = auto_env
    monkeypatch.setattr(TechnicalProposalService, "_call_openai_full", _fake_sections)
    monkeypatch.setattr(
        TelegramNotifier,
        "_send_message",
        lambda *a, **kw: {"message_id": 12, "ok": True},
    )

    with factory() as sess:
        proj = _add_project(sess)
        enqueue_if_eligible(sess, settings, proj.id, 85)
        sess.commit()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(process_next_pending_job, factory, settings)
        f2 = pool.submit(process_next_pending_job, factory, settings)
        r1, r2 = f1.result(), f2.result()

    non_none = [r for r in (r1, r2) if r is not None]
    assert len(non_none) == 1
    with factory() as sess:
        assert sess.query(ProposalDraft).count() == 1


def test_telegram_failure_keeps_draft_and_does_not_recreate(
    auto_env: tuple[sessionmaker[Session], Settings, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, settings, _ = auto_env
    monkeypatch.setattr(TechnicalProposalService, "_call_openai_full", _fake_sections)
    monkeypatch.setattr(
        TelegramNotifier,
        "_send_message",
        MagicMock(side_effect=TelegramError("Telegram down")),
    )

    with factory() as sess:
        proj = _add_project(sess)
        enqueue_if_eligible(sess, settings, proj.id, 75)
        sess.commit()

    results = process_pending_jobs(factory, settings)
    assert len(results) == 1
    assert results[0]["status"] == "generated"
    assert results[0]["telegram_notified"] is False

    # Re-running drain must NOT recreate the draft
    assert process_pending_jobs(factory, settings) == []
    with factory() as sess:
        assert sess.query(ProposalDraft).count() == 1


def test_ai_failure_retries_and_does_not_block_other_projects(
    auto_env: tuple[sessionmaker[Session], Settings, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, settings, _ = auto_env
    monkeypatch.setattr(
        TelegramNotifier,
        "_send_message",
        lambda *a, **kw: {"message_id": 13, "ok": True},
    )

    call_count = 0

    def flaky_ai(
        self: TechnicalProposalService, project: Project, *_args: object
    ) -> ProposalSections:
        nonlocal call_count
        call_count += 1
        if "فاشل" in project.title:
            raise AIError("OpenAI rate limit")
        return _fake_sections()

    monkeypatch.setattr(TechnicalProposalService, "_call_openai_full", flaky_ai)

    with factory() as sess:
        p_bad = _add_project(sess, title="مشروع فاشل مؤقتًا")
        p_good = _add_project(sess, title="مشروع ناجح")
        enqueue_if_eligible(sess, settings, p_bad.id, 80)
        enqueue_if_eligible(sess, settings, p_good.id, 80)
        sess.commit()

    results = process_pending_jobs(factory, settings, limit=2)
    assert results[0]["status"] == "failed"
    assert results[1]["status"] == "generated"

    with factory() as sess:
        bad_job = sess.query(AutoProposalJob).filter_by(project_id=p_bad.id).first()
        assert bad_job is not None
        assert bad_job.status == AutoProposalJobStatus.failed
        assert bad_job.attempts == 1
        assert "OpenAI rate limit" in (bad_job.last_error or "")


def test_unlinked_telegram_user_and_ownership_isolation(
    auto_env: tuple[sessionmaker[Session], Settings, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory, settings, _ = auto_env
    settings_no_tg = settings.model_copy(update={"enable_telegram": False})
    monkeypatch.setattr(TechnicalProposalService, "_call_openai_full", _fake_sections)

    with factory() as sess:
        proj = _add_project(sess)
        enqueue_if_eligible(sess, settings_no_tg, proj.id, 85)
        sess.commit()

    results = process_pending_jobs(factory, settings_no_tg)
    assert len(results) == 1
    assert results[0]["status"] == "generated"
    assert results[0]["telegram_notified"] is False

    with factory() as sess:
        other = sess.query(TelegramUser).filter_by(telegram_chat_id=888002).first()
        assert other is not None
        svc = TechnicalProposalService(sess, settings_no_tg)
        with pytest.raises(PermissionError):
            svc.get_proposal(results[0]["draft_id"], other.id)


# ---------------------------------------------------------------------------
# New tests: multi-recipient proposal notification (fix for single-owner bug)
# ---------------------------------------------------------------------------


@pytest.fixture()
def multi_recipient_env(tmp_path: Path) -> tuple[sessionmaker[Session], Settings]:
    """Environment with one owner and two additional active users, plus one disabled user."""
    db_url = f"sqlite:///{(tmp_path / 'multi-rec.db').as_posix()}"
    settings = Settings(
        _env_file=None,
        database_url=db_url,
        enable_email_ingestion=False,
        enable_ai_analysis=True,
        openai_api_key="sk-test-dummy-key",
        enable_telegram=True,
        telegram_bot_token="123456:TEST-BOT-TOKEN",
        telegram_allowed_user_id=901001,
        telegram_owner_id=901001,
    )
    eng = create_db_engine(db_url)
    Base.metadata.create_all(eng)
    factory = create_session_factory(eng)
    with factory() as sess:
        owner = TelegramUser(
            telegram_chat_id=901001,
            username="owner",
            first_name="المالك",
            role=TelegramUserRole.owner,
            status=TelegramUserStatus.active,
        )
        client = TelegramUser(
            telegram_chat_id=901002,
            username="client_user",
            first_name="العميل",
            role=TelegramUserRole.user,
            status=TelegramUserStatus.active,
        )
        inactive = TelegramUser(
            telegram_chat_id=901003,
            username="disabled_user",
            first_name="معطّل",
            role=TelegramUserRole.user,
            status=TelegramUserStatus.disabled,
        )
        sess.add_all([owner, client, inactive])
        sess.commit()
    eng.dispose()
    return factory, settings


def test_proposal_notification_reaches_all_active_recipients(
    multi_recipient_env: tuple[sessionmaker[Session], Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proposal notification must go to every active TelegramUser, not just the owner."""
    factory, settings = multi_recipient_env
    monkeypatch.setattr(TechnicalProposalService, "_call_openai_full", _fake_sections)

    sent_to: list[int] = []

    def fake_send(self: TelegramNotifier, text, chat_id=None, reply_markup=None, parse_mode=None):
        sent_to.append(chat_id or 0)
        return {"message_id": 99, "ok": True}

    monkeypatch.setattr(TelegramNotifier, "_send_message", fake_send)

    with factory() as sess:
        proj = _add_project(sess, title="تصميم فيلا سكنية")
        enqueue_if_eligible(sess, settings, proj.id, 85)
        sess.commit()

    results = process_pending_jobs(factory, settings)
    assert len(results) == 1
    assert results[0]["status"] == "generated"
    assert results[0]["telegram_notified"] is True

    # Owner (901001) + active client (901002) must receive; inactive (901003) must NOT.
    assert set(sent_to) == {901001, 901002}
    assert 901003 not in sent_to


def test_notification_does_not_depend_on_owner_chat_id_alone(
    multi_recipient_env: tuple[sessionmaker[Session], Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sending must not rely on current_user.telegram_chat_id exclusively."""
    factory, settings = multi_recipient_env
    monkeypatch.setattr(TechnicalProposalService, "_call_openai_full", _fake_sections)

    sent_to: list[int] = []

    monkeypatch.setattr(
        TelegramNotifier,
        "_send_message",
        lambda self, text, chat_id=None, reply_markup=None, parse_mode=None: (
            sent_to.append(chat_id or 0) or {"message_id": 7, "ok": True}
        ),
    )

    with factory() as sess:
        proj = _add_project(sess, title="تصميم مساحات داخلية")
        enqueue_if_eligible(sess, settings, proj.id, 80)
        sess.commit()

    process_pending_jobs(factory, settings)

    # At least two distinct recipients — proves we didn't use owner ID alone
    assert len(set(sent_to)) >= 2


def test_each_recipient_gets_own_access_token(
    multi_recipient_env: tuple[sessionmaker[Session], Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each notified recipient must have their own access token in the DB."""
    factory, settings = multi_recipient_env
    monkeypatch.setattr(TechnicalProposalService, "_call_openai_full", _fake_sections)
    monkeypatch.setattr(
        TelegramNotifier,
        "_send_message",
        lambda *a, **kw: {"message_id": 55, "ok": True},
    )

    with factory() as sess:
        proj = _add_project(sess, title="نمذجة ثلاثية الأبعاد")
        enqueue_if_eligible(sess, settings, proj.id, 85)
        sess.commit()

    results = process_pending_jobs(factory, settings)
    draft_id = results[0]["draft_id"]

    with factory() as sess:
        tokens = sess.query(ProposalAccessToken).filter_by(proposal_id=draft_id).all()
        # One token per active recipient (owner + client = 2 active users)
        assert len(tokens) == 2
        owner_ids = {t.owner_user_id for t in tokens}
        assert len(owner_ids) == 2  # Different user IDs


def test_inactive_user_not_notified(
    multi_recipient_env: tuple[sessionmaker[Session], Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disabled/pending users must never receive proposal notifications."""
    factory, settings = multi_recipient_env
    monkeypatch.setattr(TechnicalProposalService, "_call_openai_full", _fake_sections)
    sent_to: list[int] = []
    monkeypatch.setattr(
        TelegramNotifier,
        "_send_message",
        lambda self, text, chat_id=None, reply_markup=None, parse_mode=None: (
            sent_to.append(chat_id or 0) or {"message_id": 8, "ok": True}
        ),
    )

    with factory() as sess:
        proj = _add_project(sess, title="مخططات هندسية للمشروع")
        enqueue_if_eligible(sess, settings, proj.id, 80)
        sess.commit()

    process_pending_jobs(factory, settings)

    # Inactive user 901003 must NOT be in the sent list
    assert 901003 not in sent_to


def test_failed_send_to_one_recipient_does_not_block_others(
    multi_recipient_env: tuple[sessionmaker[Session], Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If sending fails for one recipient, the others must still be notified."""
    factory, settings = multi_recipient_env
    monkeypatch.setattr(TechnicalProposalService, "_call_openai_full", _fake_sections)

    sent_ok: list[int] = []
    fail_chat_id = 901001  # Owner fails; client should still be notified

    def selective_fail(self, text, chat_id=None, reply_markup=None, parse_mode=None):
        if chat_id == fail_chat_id:
            raise TelegramError(f"Simulated failure for {chat_id}")
        sent_ok.append(chat_id or 0)
        return {"message_id": 60, "ok": True}

    monkeypatch.setattr(TelegramNotifier, "_send_message", selective_fail)

    with factory() as sess:
        proj = _add_project(sess, title="تقسيم ارض سكنية")
        enqueue_if_eligible(sess, settings, proj.id, 85)
        sess.commit()

    results = process_pending_jobs(factory, settings)
    assert results[0]["status"] == "generated"
    # Draft must be saved regardless of partial failure
    with factory() as sess:
        assert sess.query(ProposalDraft).count() == 1
    # At least one recipient (the client) was successfully notified
    assert 901002 in sent_ok


def test_telegram_failure_for_all_recipients_does_not_delete_draft(
    multi_recipient_env: tuple[sessionmaker[Session], Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Total Telegram failure must not affect draft persistence."""
    factory, settings = multi_recipient_env
    monkeypatch.setattr(TechnicalProposalService, "_call_openai_full", _fake_sections)
    monkeypatch.setattr(
        TelegramNotifier,
        "_send_message",
        MagicMock(side_effect=TelegramError("All Telegram down")),
    )

    with factory() as sess:
        proj = _add_project(sess, title="اوتوكاد مخططات")
        enqueue_if_eligible(sess, settings, proj.id, 80)
        sess.commit()

    results = process_pending_jobs(factory, settings)
    assert results[0]["status"] == "generated"
    assert results[0]["telegram_notified"] is False
    with factory() as sess:
        assert sess.query(ProposalDraft).count() == 1


def test_no_duplicate_notification_per_recipient(
    multi_recipient_env: tuple[sessionmaker[Session], Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same (draft_id, chat_id) pair must never be notified twice within a session."""
    factory, settings = multi_recipient_env
    monkeypatch.setattr(TechnicalProposalService, "_call_openai_full", _fake_sections)
    sent_to: list[int] = []
    monkeypatch.setattr(
        TelegramNotifier,
        "_send_message",
        lambda self, text, chat_id=None, reply_markup=None, parse_mode=None: (
            sent_to.append(chat_id or 0) or {"message_id": 20, "ok": True}
        ),
    )

    with factory() as sess:
        proj = _add_project(sess, title="تصميم 3D داخلي")
        enqueue_if_eligible(sess, settings, proj.id, 85)
        sess.commit()

    # Run the drain twice
    process_pending_jobs(factory, settings)
    process_pending_jobs(factory, settings)

    # Each recipient (2 active) should only receive once
    assert len(sent_to) == 2
    assert set(sent_to) == {901001, 901002}


def test_get_proposal_recipients_excludes_inactive(
    multi_recipient_env: tuple[sessionmaker[Session], Settings],
) -> None:
    """_get_proposal_recipients must only return active users' chat IDs."""
    factory, settings = multi_recipient_env
    with factory() as sess:
        recipients = _get_proposal_recipients(sess, settings)
    assert 901001 in recipients  # owner
    assert 901002 in recipients  # active client
    assert 901003 not in recipients  # disabled user


def test_adding_new_client_no_code_change_required(
    multi_recipient_env: tuple[sessionmaker[Session], Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new active user added to the DB must receive notifications without code changes."""
    factory, settings = multi_recipient_env
    monkeypatch.setattr(TechnicalProposalService, "_call_openai_full", _fake_sections)
    sent_to: list[int] = []
    monkeypatch.setattr(
        TelegramNotifier,
        "_send_message",
        lambda self, text, chat_id=None, reply_markup=None, parse_mode=None: (
            sent_to.append(chat_id or 0) or {"message_id": 30, "ok": True}
        ),
    )

    # Add a new active client dynamically — simulates real client onboarding
    new_chat_id = 901099
    with factory() as sess:
        new_client = TelegramUser(
            telegram_chat_id=new_chat_id,
            username="new_client",
            first_name="عميل جديد",
            role=TelegramUserRole.user,
            status=TelegramUserStatus.active,
        )
        sess.add(new_client)
        proj = _add_project(sess, title="ثري دي تصميم فيلا")
        sess.commit()
        enqueue_if_eligible(sess, settings, proj.id, 80)
        sess.commit()

    process_pending_jobs(factory, settings)

    # New client must be in the recipients without any code change
    assert new_chat_id in sent_to


def test_persistent_db_dedup_and_partial_retry_across_notifier_instances(
    multi_recipient_env: tuple[sessionmaker[Session], Settings],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retry after partial failure only retries failed recipients, never duplicating sent ones."""
    from resova.db.models import NotificationStatus, ProposalNotification
    from resova.services.notifications import notify_proposal_created

    factory, settings = multi_recipient_env
    monkeypatch.setattr(TechnicalProposalService, "_call_openai_full", _fake_sections)

    # Generate draft without telegram first
    settings_no_tg = settings.model_copy(update={"enable_telegram": False})
    with factory() as sess:
        proj = _add_project(sess, title="مشروع إعادة محاولة الإشعار")
        owner = sess.query(TelegramUser).filter_by(telegram_chat_id=901001).first()
        assert owner is not None
        draft = TechnicalProposalService(sess, settings_no_tg).generate_technical_proposal(
            proj.id, owner.id, require_ai=False
        )
        sess.commit()
        draft_id = draft.id

    # Attempt 1: owner (901001) succeeds, client (901002) fails
    sent_attempt_1: list[int] = []

    def fail_client_once(self, text, chat_id=None, reply_markup=None, parse_mode=None):
        if chat_id == 901002:
            raise TelegramError("Temporary timeout for client")
        sent_attempt_1.append(chat_id or 0)
        return {"message_id": 101, "ok": True}

    monkeypatch.setattr(TelegramNotifier, "_send_message", fail_client_once)
    with factory() as sess:
        d = sess.query(ProposalDraft).filter_by(id=draft_id).first()
        assert d is not None
        res1 = notify_proposal_created(sess, settings, draft=d, notifier=TelegramNotifier(settings))

    assert res1["sent_count"] == 1
    assert res1["failed_count"] == 1
    assert sent_attempt_1 == [901001]

    # Verify per-recipient DB tracking
    with factory() as sess:
        rows = sess.query(ProposalNotification).filter_by(draft_id=draft_id).all()
        by_chat = {r.chat_id: r for r in rows}
        assert by_chat[901001].status == NotificationStatus.sent
        assert by_chat[901002].status == NotificationStatus.failed
        assert "Temporary timeout" in (by_chat[901002].error or "")

    # Attempt 2 with a brand-new TelegramNotifier (simulating restart):
    # Only client (901002) should be retried; owner (901001) MUST NOT be duplicated.
    sent_attempt_2: list[int] = []

    def succeed_all(self, text, chat_id=None, reply_markup=None, parse_mode=None):
        sent_attempt_2.append(chat_id or 0)
        return {"message_id": 102, "ok": True}

    monkeypatch.setattr(TelegramNotifier, "_send_message", succeed_all)
    with factory() as sess:
        d = sess.query(ProposalDraft).filter_by(id=draft_id).first()
        assert d is not None
        res2 = notify_proposal_created(sess, settings, draft=d, notifier=TelegramNotifier(settings))

    assert res2["sent_count"] == 1
    assert res2["skipped_count"] == 1
    assert res2["failed_count"] == 0
    assert res2["all_sent"] is True
    assert sent_attempt_2 == [901002]


def test_opportunity_and_proposal_notifications_share_same_recipients(
    multi_recipient_env: tuple[sessionmaker[Session], Settings],
) -> None:
    """Opportunity notifications and proposal notifications must resolve identical recipients."""
    from resova.services.ingestion import IngestionService
    from resova.services.notifications import resolve_active_telegram_recipients

    factory, settings = multi_recipient_env
    with factory() as sess:
        ingestion = IngestionService(sess, settings)
        opp_recipients = ingestion._get_active_recipients()
        prop_recipients = [
            u.telegram_chat_id for u in resolve_active_telegram_recipients(sess, settings)
        ]

    assert set(opp_recipients) == set(prop_recipients) == {901001, 901002}
