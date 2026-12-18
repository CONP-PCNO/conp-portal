from urllib.parse import urlparse

from flask import url_for
from flask_dance.consumer.storage import MemoryStorage
from markupsafe import Markup

from config import ProductionConfig


def test_orcid_unauthorized(app, test_client, monkeypatch):
    """
    GIVEN a user tries to use ORCID
    WHEN they have not logged in
    THEN should be redirected to orcid authorization
    """
    storage = MemoryStorage()
    monkeypatch.setattr(app.blueprints['orcid'],"storage",storage)

    print(app.blueprints['orcid'].storage)

    with app.test_request_context():
        login_url = url_for("orcid.login")
    res = test_client.get(login_url)
    assert res.status_code == 302
    urlp = urlparse(res.headers['Location'])
    assert f"{urlp.scheme}://{urlp.netloc}{urlp.path}" == app.blueprints['orcid'].authorization_url


def test_orcid_error_details_are_not_shown(db, test_client):
    """
    GIVEN an ORCID sign-in that comes back with an error
    WHEN the visitor then opens the sign-in page
    THEN a fixed message is shown, without the text from the address
    """
    res = test_client.get("/login/orcid/authorized", query_string={
        "error": "marker-error",
        "error_description": "<i>marker-description</i>",
        "error_uri": "marker-uri",
    })
    assert res.status_code == 302

    page = test_client.get("/login").get_data(as_text=True)
    assert "Signing in with ORCID didn&#39;t work." in page
    assert "marker" not in page


def test_account_page_messages_are_escaped(db, test_client):
    """
    GIVEN a message that contains markup
    WHEN an account page shows it
    THEN it is shown as text, and only a message built as Markup keeps its link
    """
    with test_client.session_transaction() as session:
        session["_flashes"] = [
            ("error", "<i>plain</i>"),
            ("error", Markup("<a href='https://orcid.org'>trusted</a>")),
        ]

    page = test_client.get("/login").get_data(as_text=True)
    assert "&lt;i&gt;plain&lt;/i&gt;" in page
    assert "<i>plain</i>" not in page
    assert "<a href='https://orcid.org'>trusted</a>" in page


def test_production_cookies():
    """
    GIVEN the production configuration
    WHEN the session and "remember me" cookies are set
    THEN they are limited to HTTPS, hidden from scripts, and same-site
    """
    for cookie in ("SESSION", "REMEMBER"):
        assert getattr(ProductionConfig, f"{cookie}_COOKIE_SECURE") is True
        assert getattr(ProductionConfig, f"{cookie}_COOKIE_HTTPONLY") is True
        assert getattr(ProductionConfig, f"{cookie}_COOKIE_SAMESITE") == "Lax"
