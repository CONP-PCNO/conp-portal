"""
Tests for ACCOUNTS_ENABLED, which turns the user account pages on or off
"""
import uuid

import pytest
from flask import g

from app.auth import ACCOUNT_BLUEPRINTS
from app.models import User
from config import Config, ProductionConfig

ACCOUNT_PAGES = [
    "/login", "/register", "/reset", "/reset/token", "/confirm", "/confirm/token",
    "/logout", "/change", "/verify",
    "/login/orcid", "/login/orcid/authorized",
    "/login/orcid/authorized?error=x&error_description=y",
    "/user/confirmation_sent", "/profile/edit_current_user_profile",
    "/profile/admin_edit_user_profile", "/admin",
]


@pytest.fixture
def accounts_off(app, db, monkeypatch):
    monkeypatch.setitem(app.config, "ACCOUNTS_ENABLED", False)
    # otherwise a POST without a token is refused (400) before the switch is reached
    monkeypatch.setitem(app.config, "WTF_CSRF_CHECK_DEFAULT", False)


def test_accounts_are_off_by_default():
    assert Config.ACCOUNTS_ENABLED is False
    assert ProductionConfig.ACCOUNTS_ENABLED is False


@pytest.mark.parametrize("page", ACCOUNT_PAGES)
@pytest.mark.parametrize("method", ["get", "post"])
def test_account_pages_are_not_found(accounts_off, test_client, page, method):
    # 405: the page exists for the other method only (e.g. POST /logout)
    assert getattr(test_client, method)(page).status_code in (404, 405)


def test_every_account_route_is_covered(app):
    """A new account route must not escape the switch."""
    for rule in app.url_map.iter_rules():
        if rule.rule.startswith(("/login", "/register", "/reset", "/confirm", "/profile", "/admin", "/verify", "/change", "/logout")):
            assert rule.endpoint.split(".")[0] in ACCOUNT_BLUEPRINTS, rule


def test_public_pages_still_work(accounts_off, test_client):
    for page in ("/", "/team", "/contact_us"):
        response = test_client.get(page)
        assert response.status_code == 200, page
        assert b'href="/login' not in response.data
        assert b'href="/register' not in response.data


def test_earlier_sessions_end_and_the_account_is_kept(app, db, test_client, monkeypatch):
    user = User(email="earlier@example.com", full_name="Earlier", active=True,
                fs_uniquifier=uuid.uuid4().hex)
    db.session.add(user)
    db.session.commit()
    with test_client.session_transaction() as session:
        session["_user_id"] = user.fs_uniquifier
        session["_fresh"] = True

    g.pop("_login_user", None)
    assert b"Logout" in test_client.get("/team").data

    monkeypatch.setitem(app.config, "ACCOUNTS_ENABLED", False)
    g.pop("_login_user", None)
    assert b"Logout" not in test_client.get("/team").data
    with test_client.session_transaction() as session:
        assert "_user_id" not in session
    assert User.query.filter_by(email="earlier@example.com").one()

    g.pop("_login_user", None)
    db.session.delete(user)
    db.session.commit()
