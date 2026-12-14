"""Pure tests: a refused 2FA email (sendEmailTicket) is reported, not swallowed.

Before this, the connector ignored the sendEmailTicket reply, so when Xiaomi
rate-limited the account (code 70022) the flow still showed "enter the code"
and the user waited for an email that never came.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from cloud.connector import XiaomiCloud


def _reply(text: str, status: int = 200) -> SimpleNamespace:
    return SimpleNamespace(text=text, status_code=status)


def test_success_reply_counts_as_sent() -> None:
    cloud = XiaomiCloud("user@example.com")
    assert cloud._check_ticket_reply(_reply('&&&START&&&{"code":0,"desc":"ok"}')) is True
    assert cloud.login_code is None


def test_rate_limit_is_reported_in_plain_words() -> None:
    cloud = XiaomiCloud("user@example.com")
    assert cloud._check_ticket_reply(_reply('{"code":70022,"desc":"超出限制"}')) is False
    assert cloud.login_code == 70022
    assert "too many" in cloud.login_error


def test_unknown_refusal_keeps_xiaomis_own_text() -> None:
    cloud = XiaomiCloud("user@example.com")
    assert cloud._check_ticket_reply(_reply('{"code":12345,"desc":"something odd"}')) is False
    assert cloud.login_error == "something odd"


def test_unreadable_reply_keeps_old_behaviour() -> None:
    cloud = XiaomiCloud("user@example.com")
    assert cloud._check_ticket_reply(_reply("<html>tips</html>")) is True


def test_resolve_returns_code_not_sent_when_ticket_refused() -> None:
    cloud = XiaomiCloud("user@example.com")
    with patch.object(cloud, "_start_email_2fa", return_value=False):
        assert cloud._resolve({"notificationUrl": "https://x?context=c"}) == "code_not_sent"
    with patch.object(cloud, "_start_email_2fa", return_value=True):
        assert cloud._resolve({"notificationUrl": "https://x?context=c"}) == "2fa"


def test_blocking_login_stops_on_code_not_sent() -> None:
    cloud = XiaomiCloud("user@example.com")
    with patch.object(cloud, "begin_login", return_value="code_not_sent"):
        assert cloud.login(twofa_cb=lambda: "123456") is False
