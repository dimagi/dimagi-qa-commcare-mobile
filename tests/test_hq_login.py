"""Unit tests for HQClient.login(): saved cookie first, web-user password when HQ rejects it.

Run: python -m pytest tests/
No network: the client's requests session is replaced with a fake HQ.
"""
import pathlib
import sys

import pytest
import requests

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))

import hq_client  # noqa: E402

BASE = "https://hq.example.invalid"
LOGIN_PAGE = '<input type="hidden" name="csrfmiddlewaretoken" value="tok">'


class Resp:
    def __init__(self, status=200, url="", text="", location=None):
        self.status_code = status
        self.url = url
        self.text = text
        self.headers = {"Location": location} if location else {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


class FakeHQ:
    """Answers the dashboard check with `dashboard` while the saved cookie is set."""

    def __init__(self, dashboard):
        self.dashboard = dashboard
        self.cookies = requests.cookies.RequestsCookieJar()
        self.headers = {}
        self.posted = []

    def get(self, url, allow_redirects=True):
        if url.endswith("/dashboard/"):
            return self.dashboard
        if url.endswith("/accounts/login/"):
            self.cookies.set("csrftoken", "tok")
            return Resp(url=url, text=LOGIN_PAGE)
        return Resp(url=url)

    def post(self, url, data=None, headers=None, allow_redirects=True):
        self.posted.append(data)
        self.cookies.set("sessionid", "fresh")
        return Resp(url=f"{BASE}/a/qateam/dashboard/")


@pytest.fixture
def env(monkeypatch):
    for name in ("HQ_SESSION_COOKIE", "HQ_WEB_USER_EMAIL", "HQ_WEB_USER_PASSWORD",
                 "HQ_API_USERNAME", "HQ_API_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HQ_WEB_USER_EMAIL", "web@example.invalid")
    monkeypatch.setenv("HQ_WEB_USER_PASSWORD", "pw")
    return monkeypatch


def client_with(dashboard):
    client = hq_client.HQClient(base_url=BASE, domain="qateam")
    client.session = FakeHQ(dashboard)
    return client


def test_a_live_cookie_is_used_without_a_password_login(env, capsys):
    env.setenv("HQ_SESSION_COOKIE", "saved")
    client = client_with(Resp(200)).login()
    assert client.session.cookies.get("sessionid") == "saved"
    assert client.session.posted == []
    assert "::warning" not in capsys.readouterr().out


@pytest.mark.parametrize("dashboard", [
    Resp(302, location="/a/qateam/login/?next=/a/qateam/dashboard/"),  # expired
    Resp(302, location="https://sso.example.invalid/authorize"),  # SSO / two-factor page
    Resp(403),
    Resp(500),
])
def test_a_rejected_cookie_falls_back_to_the_web_user_with_a_warning(env, capsys, dashboard):
    env.setenv("HQ_SESSION_COOKIE", "stale")
    client = client_with(dashboard).login()
    assert client.session.posted[0]["auth-username"] == "web@example.invalid"
    assert client.session.cookies.get("sessionid") == "fresh"
    out = capsys.readouterr().out
    assert "::warning title=HQ_SESSION_COOKIE not accepted::" in out
    assert f"HQ answered {dashboard.status_code}" in out


def test_no_cookie_logs_in_with_the_web_user(env):
    client = client_with(Resp(200)).login()
    assert client.session.posted[0]["auth-password"] == "pw"


def test_the_api_key_pair_is_not_used_as_a_password(env):
    env.delenv("HQ_WEB_USER_EMAIL")
    env.delenv("HQ_WEB_USER_PASSWORD")
    env.setenv("HQ_API_USERNAME", "api@example.invalid")
    env.setenv("HQ_API_PASSWORD", "an-api-key")
    client = client_with(Resp(200))
    with pytest.raises(RuntimeError, match="No live HQ_SESSION_COOKIE and no HQ_WEB_USER_EMAIL"):
        client.login()
    assert client.session.posted == []
