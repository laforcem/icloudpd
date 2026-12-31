"""Proactive warning before an iCloud session's auth cookies actually expire.

Apple's login cookie (X-APPLE-WEBAUTH-USER) carries its own Expires
timestamp. This module reads it off the live session's cookie jar and, once remaining time drops under a
configurable threshold, fires a session_expiring_soon notification event
at most once per a configurable interval.

All operations here are best-effort: failures are logged and swallowed
rather than raised, matching notifications.py and manifest.py - this
check running (or failing to run) must never block or fail a download.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
from collections.abc import Iterable
from typing import Protocol

from icloudpd import notifications
from pyicloud_ipd.base import PyiCloudService, sanitize_apple_id

_EVENT_TYPE = "session_expiring_soon"
# Only X-APPLE-WEBAUTH-USER governs session validity: Apple rejects /validate (421)
# without it, and it expires 30 days after login. X_APPLE_WEB_KB-<hash> carries an
# unrelated lifetime that varies by login (minutes to ~2 months), so counting it
# produces bogus "0.0 day(s)" warnings.
_EXACT_COOKIE_NAMES = ("X-APPLE-WEBAUTH-USER",)


class _CookieLike(Protocol):
    name: str
    expires: float | None


def _is_relevant_cookie(name: str) -> bool:
    return name in _EXACT_COOKIE_NAMES


def earliest_relevant_expiry(cookies: Iterable[_CookieLike]) -> datetime.datetime | None:
    """Earliest Expires timestamp across the cookies that govern session validity.

    Returns None if no relevant cookie is present, or none carries
    expiry data - callers should skip the check silently in that case.
    """
    expiries = [
        cookie.expires
        for cookie in cookies
        if _is_relevant_cookie(cookie.name) and cookie.expires is not None
    ]
    if not expiries:
        return None
    return datetime.datetime.fromtimestamp(min(expiries), tz=datetime.UTC)


def state_file_path(cookie_directory: str, username: str) -> str:
    normalized_dir = os.path.expanduser(os.path.normpath(cookie_directory))
    return os.path.join(normalized_dir, sanitize_apple_id(username) + ".notify_state.json")


def _load_last_warned(logger: logging.Logger, path: str) -> datetime.datetime | None:
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as ex:
        logger.warning("Could not read notification state %s: %s", path, ex)
        return None

    raw = state.get(_EVENT_TYPE, {}).get("last_warned_utc")
    if not raw:
        return None
    try:
        return datetime.datetime.fromisoformat(raw)
    except ValueError as ex:
        logger.warning("Could not parse notification state %s: %s", path, ex)
        return None


def _save_last_warned(logger: logging.Logger, path: str, when: datetime.datetime) -> None:
    state: dict[str, dict[str, str]] = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, json.JSONDecodeError):
            state = {}

    state[_EVENT_TYPE] = {"last_warned_utc": when.isoformat()}
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except OSError as ex:
        logger.warning("Could not write notification state %s: %s", path, ex)


def check_and_notify(
    logger: logging.Logger,
    icloud: PyiCloudService,
    username: str,
    cookie_directory: str,
    notification_script: str | None,
    warning_days: int,
    notification_interval_hours: int,
) -> None:
    """Warn once per notification_interval_hours if the session expires within warning_days.

    No-op if notification_script is unset, warning_days is 0 or negative, or
    neither relevant cookie carries expiry data. Never raises.
    """
    if notification_script is None or warning_days <= 0:
        return

    try:
        expires_at = earliest_relevant_expiry(icloud.session.cookies)
    except TypeError as ex:
        logger.debug("Could not read session cookies for %s: %s", username, ex)
        return
    if expires_at is None:
        logger.debug("No expiring session cookie found for %s, skipping expiry check", username)
        return

    now = datetime.datetime.now(datetime.UTC)
    days_remaining = (expires_at - now).total_seconds() / 86400
    if days_remaining > warning_days:
        return

    path = state_file_path(cookie_directory, username)
    last_warned = _load_last_warned(logger, path)
    if last_warned is not None:
        hours_since = (now - last_warned).total_seconds() / 3600
        if hours_since < notification_interval_hours:
            return

    event = notifications.build_event(
        event_type=_EVENT_TYPE,
        username=username,
        message=f"{username}'s iCloud session expires in {max(days_remaining, 0):.1f} day(s).",
        data={
            "days_remaining": round(days_remaining, 1),
            "expires_at_utc": expires_at.isoformat(),
        },
    )
    notifications.notify(logger, notification_script, event)
    _save_last_warned(logger, path, now)
