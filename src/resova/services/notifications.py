"""Centralized Telegram notification recipient resolution and proposal delivery."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.orm import Session

from resova.config.settings import Settings
from resova.db.base import utcnow
from resova.db.models import (
    NotificationStatus,
    Project,
    ProposalDraft,
    ProposalNotification,
    TelegramUser,
    TelegramUserStatus,
)
from resova.db.repositories import TelegramUserRepository
from resova.services.proposal_access import create_proposal_access_token
from resova.telegram.bot import TelegramNotifier
from resova.utils.errors import TelegramError

logger = logging.getLogger(__name__)


def _redact_secret(text: str, settings: Settings) -> str:
    """Ensure the Telegram bot token never appears in persisted errors or logs."""
    token = settings.telegram_bot_token
    if token is None:
        return text
    secret_val = token.get_secret_value()
    return text.replace(secret_val, "***") if secret_val else text


def resolve_active_telegram_recipients(
    session: Session,
    settings: Settings,
) -> list[TelegramUser]:
    """Return all active Telegram users authorized to receive notifications.

    Mirrors and centralizes the recipient list used by opportunity notifications:
    every ``TelegramUser`` with ``status == active`` and a valid positive
    ``telegram_chat_id``, plus the configured system owner (auto-provisioned if
    absent). Deduplicated by ``telegram_chat_id`` while preserving order.
    """
    users: list[TelegramUser] = []
    seen_chat_ids: set[int] = set()

    owner_chat_id = settings.owner_chat_id
    if owner_chat_id is not None and owner_chat_id > 0:
        try:
            TelegramUserRepository(session).ensure_owner(owner_chat_id)
        except Exception as exc:
            logger.warning("Could not auto-provision owner user: %s", exc)

    try:
        rows = (
            session.query(TelegramUser)
            .filter(
                TelegramUser.status == TelegramUserStatus.active,
                TelegramUser.telegram_chat_id > 0,
            )
            .order_by(TelegramUser.id.asc())
            .all()
        )
        for user in rows:
            if user.telegram_chat_id not in seen_chat_ids:
                seen_chat_ids.add(user.telegram_chat_id)
                users.append(user)
    except Exception as exc:
        logger.warning("Could not query active telegram users: %s", exc)

    return users


def notify_proposal_created(
    session: Session,
    settings: Settings,
    *,
    draft: ProposalDraft,
    project: Project | None = None,
    notifier: TelegramNotifier | None = None,
) -> dict[str, Any]:
    """Notify all active authorized recipients that a technical proposal was created.

    - Uses ``resolve_active_telegram_recipients`` so clients and the owner both
      receive the notification without relying on a single/hardcoded chat_id.
    - Generates an individual ``ProposalAccessToken`` per recipient.
    - Tracks delivery per ``(draft_id, recipient_user_id)`` in
      ``proposal_notifications`` so retries never duplicate already-sent
      notifications and partial failures do not block other recipients.
    - Never deletes or rolls back the saved ``ProposalDraft`` on Telegram errors.
    """
    if not settings.enable_telegram or settings.telegram_bot_token is None:
        return {
            "sent_count": 0,
            "skipped_count": 0,
            "failed_count": 0,
            "recipient_count": 0,
            "telegram_notified": False,
            "all_sent": False,
            "reason": "telegram_disabled",
        }

    recipients = resolve_active_telegram_recipients(session, settings)
    if not recipients:
        return {
            "sent_count": 0,
            "skipped_count": 0,
            "failed_count": 0,
            "recipient_count": 0,
            "telegram_notified": False,
            "all_sent": False,
            "reason": "no_active_recipients",
        }

    if project is None:
        project = session.query(Project).filter_by(id=draft.project_id).first()

    base_url = settings.public_base_url.rstrip("/")
    project_title = project.title if project else f"مشروع #{draft.project_id}"
    proposal_title = draft.title or f"عرض فني v{draft.version}"
    tg = notifier or TelegramNotifier(settings)

    sent_count = 0
    skipped_count = 0
    failed_count = 0

    for recipient in recipients:
        notif = (
            session.query(ProposalNotification)
            .filter_by(draft_id=draft.id, recipient_user_id=recipient.id)
            .first()
        )
        if notif is not None and notif.status == NotificationStatus.sent:
            skipped_count += 1
            continue

        if notif is None:
            notif = ProposalNotification(
                draft_id=draft.id,
                recipient_user_id=recipient.id,
                chat_id=recipient.telegram_chat_id,
                status=NotificationStatus.pending,
            )
            session.add(notif)
            session.flush()
        else:
            notif.chat_id = recipient.telegram_chat_id
            notif.status = NotificationStatus.pending
            notif.error = None

        try:
            raw_token, _ = create_proposal_access_token(
                session,
                proposal_id=draft.id,
                owner_user_id=recipient.id,
                settings=settings,
            )
            session.flush()
            proposal_url = f"{base_url}/proposal-access/{raw_token}"
            res = tg.send_proposal_created_notification(
                chat_id=recipient.telegram_chat_id,
                draft_id=draft.id,
                project_title=project_title,
                proposal_title=proposal_title,
                proposal_url=proposal_url,
            )
            notif.status = NotificationStatus.sent
            notif.telegram_message_id = res.get("message_id") if isinstance(res, dict) else None
            notif.sent_at = utcnow()
            notif.error = None
            session.flush()
            sent_count += 1
            logger.info(
                "Proposal %d notification sent to user %d (chat_id=%d)",
                draft.id,
                recipient.id,
                recipient.telegram_chat_id,
            )
        except (TelegramError, Exception) as exc:
            safe_err = _redact_secret(str(exc), settings)[:1000]
            notif.status = NotificationStatus.failed
            notif.error = safe_err
            session.flush()
            failed_count += 1
            logger.warning(
                "Failed sending proposal %d notification to user %d (chat_id=%d): %s",
                draft.id,
                recipient.id,
                recipient.telegram_chat_id,
                safe_err,
            )

    session.commit()

    return {
        "sent_count": sent_count,
        "skipped_count": skipped_count,
        "failed_count": failed_count,
        "recipient_count": len(recipients),
        "telegram_notified": sent_count > 0 or skipped_count > 0,
        "all_sent": failed_count == 0 and (sent_count + skipped_count) > 0,
    }
