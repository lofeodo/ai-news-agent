"""Personal mode: the newsletter goes to one address through Gmail, never to the subscriber list."""
import pathlib
from datetime import datetime, timedelta, timezone

import pytest

import agent4_send as a4
import agent_healthcheck as hc
import gmail_send
from fakes_firestore import FakeDb

ME = "me@example.com"
GOLDEN = (pathlib.Path(__file__).parent / "fixtures/render/ai_0_0.html").read_text(encoding="utf-8")


def _run(hours_ago, kind="release", html=GOLDEN):
    return {"started_at": (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat(), "run_kind": kind,
            "newsletter_composed": True, "newsletter_subject": kind,
            "newsletter_variants": {"0_0": html, "1_0": html + "FRENCH"}}


@pytest.fixture
def env(monkeypatch):
    db = FakeDb({"pipeline_runs": {"rel": _run(19), "dbg": _run(2, "debug")},
                 "subscribers": {"1": {"email": "other@example.com", "token": "t", "active": True}}})
    mails = []
    import google.cloud.firestore as fs
    monkeypatch.setattr(fs, "Client", lambda project=None: db)
    monkeypatch.setattr(a4, "USE_FIRESTORE", True)
    monkeypatch.setattr(a4, "TEST_SEND_TO", "")
    monkeypatch.setattr(a4, "PERSONAL_SEND_TO", ME)
    monkeypatch.setattr(a4, "MAIL_BACKEND", "gmail")
    monkeypatch.setattr(a4, "GMAIL_USER", "sender@example.com")
    monkeypatch.setattr(a4, "CLICK_TRACKING", True)
    monkeypatch.setattr(a4, "_get_gmail_app_password", lambda: "pw")
    monkeypatch.setattr(a4, "_get_sendgrid_api_key", lambda: pytest.fail("SendGrid must not be used"))
    monkeypatch.setattr(gmail_send, "send", lambda user, pw, to, html, subject, name:
                        mails.append({"user": user, "to": to, "html": html, "subject": subject}))
    return db, mails


def test_only_the_owner_is_mailed_and_never_a_debug_run(env):
    db, mails = env
    a4.run("x")
    assert [(m["to"], m["subject"], m["user"]) for m in mails] == [(ME, "release", "sender@example.com")]
    s = db.store["pipeline_runs"]["rel"]["agent4_send_summary"]
    assert (s["total"], s["sent"], s["failed"]) == (1, 1, 0)
    assert "click_links" not in db.store   # click tracking is SendGrid only


def test_a_rerun_does_not_mail_the_same_issue_twice(env):
    _, mails = env
    a4.run("x")
    a4.run("x")
    assert len(mails) == 1


def test_saved_preferences_still_pick_the_variant(env):
    db, mails = env
    db.store["subscribers"]["2"] = {"email": ME, "token": "t", "active": False, "prefs": {"include_french": True}}
    a4.run("x")
    assert mails[0]["html"].endswith("FRENCH")


def test_the_email_has_no_links_to_the_website(env):
    _, mails = env
    assert "{{UNSUBSCRIBE_URL}}" in GOLDEN and "share.html" in GOLDEN
    a4.run("x")
    html = mails[0]["html"]
    for gone in ("{{", "share.html", "unsubscribe", "preferences.html", "Manage preferences"):
        assert gone not in html
    assert html.count("<table") == html.count("</table") and html.count("<p ") + html.count("<p>") == html.count("</p>")
    msg = gmail_send.build_message("s@example.com", ME, html, "S", "N")
    assert "newsletter.lofeodo.com" not in msg.get_body(("html",)).get_content()


def test_gmail_refuses_the_subscriber_list_when_the_personal_address_is_missing(env, monkeypatch):
    _, mails = env
    monkeypatch.setattr(a4, "PERSONAL_SEND_TO", "")
    with pytest.raises(RuntimeError, match="refusing to mail subscribers"):
        a4.run("x")
    assert mails == []


def test_the_health_check_goes_through_the_same_backend(env, monkeypatch):
    _, mails = env
    monkeypatch.setattr(hc, "ALERT_EMAIL", ME)
    hc._notify("all good", healthy=True)
    assert mails[0]["to"] == ME and "all clear" in mails[0]["subject"]


def test_the_logo_travels_inside_the_message():
    msg = gmail_send.build_message("s@example.com", ME, f'<img src="{gmail_send.LOGO_URL}">', "S", "Latent SpaceMail")
    assert f"cid:{gmail_send.LOGO_CID}" in msg.get_body(("html",)).get_content()
    image = [p for p in msg.walk() if p.get_content_type() == "image/png"]
    assert len(image) == 1 and image[0]["Content-ID"] == f"<{gmail_send.LOGO_CID}>"
    assert msg["From"] == "Latent SpaceMail <s@example.com>"


def test_the_app_password_is_used_without_its_display_spaces(monkeypatch):
    monkeypatch.setattr(a4, "USE_SECRET_MANAGER", False)
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "abcd efgh ijkl mnop\n")
    assert a4._get_gmail_app_password() == "abcdefghijklmnop"


def test_an_unknown_backend_is_an_error(monkeypatch):
    monkeypatch.setattr(a4, "MAIL_BACKEND", "pigeon")
    with pytest.raises(RuntimeError, match="unknown MAIL_BACKEND"):
        a4.get_mail_credential()
