import json
from unittest.mock import MagicMock, create_autospec

import pytest
from codegrade._api.user import UserService
from codegrade.errors import HttpRequestError

from codegrade_exporter import cli
from codegrade_exporter.browser import BrowserError, _watch_for_token, session_token
from codegrade_exporter.cli import clean_token
from codegrade_exporter.settings import Settings

HOSTS = {"app.codegra.de"}
API = "https://app.codegra.de/api/v1/courses/"
TOKEN = "eyJhbGciOi.eyJzdWIiOjF9.abc-_123"


def test_session_token():
    assert session_token(API, {"authorization": f"Bearer {TOKEN}"}, HOSTS) == TOKEN


@pytest.mark.parametrize(
    ("url", "headers"),
    [
        (API, {}),
        (API, {"Authorization": "Basic abc"}),
        ("http://app.codegra.de/api/v1/courses/", {"Authorization": f"Bearer {TOKEN}"}),
        ("https://canvas.example.com/api/v1/", {"Authorization": f"Bearer {TOKEN}"}),
        ("https://app.codegra.de.example.com/api/", {"Authorization": f"Bearer {TOKEN}"}),
        ("https://app.codegra.de/other", {"Authorization": f"Bearer {TOKEN}"}),
    ],
)
def test_other_requests_are_ignored(url, headers):
    assert session_token(url, headers, HOSTS) is None


class FakeSocket:
    def __init__(self, *messages):
        self.messages = messages
        self.sent = []

    def send(self, text):
        self.sent.append(json.loads(text))

    def __iter__(self):
        return map(json.dumps, self.messages)


def attached(session, kind):
    params = {"sessionId": session, "targetInfo": {"type": kind}}
    return {"method": "Target.attachedToTarget", "params": params}


def detached(session):
    return {"method": "Target.detachedFromTarget", "params": {"sessionId": session}}


def test_token_is_found_in_a_frame():
    request = {"url": API, "headers": {"Authorization": f"Bearer {TOKEN}"}}
    socket = FakeSocket(
        attached("page", "page"),
        attached("frame", "iframe"),
        {"method": "Network.requestWillBeSent", "params": {"request": request}},
    )
    result = _watch_for_token(socket, "https://app.codegra.de/login/", HOSTS)
    assert result == (TOKEN, "https://app.codegra.de")
    resumed = [m for m in socket.sent if m["method"] == "Runtime.runIfWaitingForDebugger"]
    assert [m["sessionId"] for m in resumed] == ["page", "frame"]


def test_closing_the_last_page_cancels():
    socket = FakeSocket(attached("a", "page"), attached("b", "page"), detached("a"), detached("b"))
    with pytest.raises(BrowserError):
        _watch_for_token(socket, "https://app.codegra.de/login/", HOSTS)


@pytest.mark.parametrize(
    "text", [TOKEN, f" {TOKEN}\n", f'"{TOKEN}"', f"'{TOKEN}'", f"Bearer {TOKEN}"]
)
def test_clean_token(text):
    assert clean_token(text) == TOKEN


@pytest.mark.parametrize("text", ["", "undefined", "copy(JSON.parse(localStorage))", "tökén" * 9])
def test_clean_token_rejects_other_text(text):
    assert clean_token(text) == ""


def test_settings_round_trip(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert Settings.load() == Settings()
    Settings("id", "me", "browser").save()
    assert Settings.load() == Settings("id", "me", "browser")


@pytest.fixture
def client():
    client = MagicMock(token=TOKEN)
    client.user = create_autospec(UserService, instance=True)
    return client


def use_session(monkeypatch, client, method, exc=None):
    monkeypatch.setattr(cli, "log_in", lambda args: (client, method))
    with cli.session(None):
        if exc:
            raise exc


@pytest.mark.parametrize("method", ["browser", "password"])
def test_logs_out_at_the_end(monkeypatch, client, method):
    use_session(monkeypatch, client, method)
    assert client.user.logout.call_args.args[0].token == TOKEN


def test_logs_out_when_interrupted(monkeypatch, client):
    with pytest.raises(KeyboardInterrupt):
        use_session(monkeypatch, client, "browser", KeyboardInterrupt())
    client.user.logout.assert_called_once()


def test_pasted_token_stays_logged_in(monkeypatch, client):
    use_session(monkeypatch, client, "token")
    client.user.logout.assert_not_called()


def test_failed_logout_is_only_a_warning(monkeypatch, client, capsys):
    client.user.logout.side_effect = HttpRequestError("offline")
    use_session(monkeypatch, client, "browser")
    assert "Could not log out" in capsys.readouterr().out
