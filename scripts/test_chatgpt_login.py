"""Tests for scripts/chatgpt_login.py (Google login via OAuth device code).

Pure stdlib script with an injectable transport — tests verify request shapes,
Google login UX copy, the server-supplied PKCE verifier rule, file permissions,
and that unverified tokens are never written.
"""
from __future__ import annotations

import base64
import importlib.util
import json
import stat
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "chatgpt_login.py"


def load_module():
    spec = importlib.util.spec_from_file_location("chatgpt_login", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cg = load_module()

AUTH_BASE = "https://auth.openai.com"
USERCODE_URL = f"{AUTH_BASE}/api/accounts/deviceauth/usercode"
POLL_URL = f"{AUTH_BASE}/api/accounts/deviceauth/token"
TOKEN_URL = f"{AUTH_BASE}/oauth/token"
USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
SESSION_URL = "https://chatgpt.com/api/auth/session"


def make_jwt(payload: dict) -> str:
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{b64({'alg': 'none'})}.{b64(payload)}.sig"


ACCESS_JWT = make_jwt({
    "exp": time.time() + 3600,
    "https://api.openai.com/auth": {"chatgpt_account_id": "acct_google_1"},
})
ID_JWT = make_jwt({"https://api.openai.com/auth": {"chatgpt_account_id": "acct_google_1"}})


class FakeTransport:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.handler(method, url, kwargs)


def usage_ok_payload():
    return {
        "plan_type": "plus",
        "rate_limit": {
            "primary_window": {"limit_window_seconds": 18000, "used_percent": 5},
            "secondary_window": {"limit_window_seconds": 604800, "used_percent": 10},
        },
    }


def test_end_to_end_device_login_google_flow_writes_codex_auth(tmp_path, capsys):
    out = tmp_path / "nested" / "chatgpt_auth.json"
    polls = {"n": 0}
    sleeps: list[float] = []

    def handler(method, url, kw):
        if url == USERCODE_URL:
            assert method == "POST"
            assert kw["json_body"] == {"client_id": cg.DEFAULT_CLIENT_ID}
            return 200, {"device_auth_id": "dev_1", "user_code": "ABCD-1234", "interval": "2"}
        if url == POLL_URL:
            polls["n"] += 1
            assert kw["json_body"] == {"device_auth_id": "dev_1", "user_code": "ABCD-1234"}
            if polls["n"] < 3:
                return 403, {}
            return 200, {
                "authorization_code": "code_xyz",
                # PKCE verifier MUST come from the device-token poll response (Codex flow):
                "code_verifier": "server_supplied_verifier_123",
                "code_challenge": "server_challenge",
            }
        if url == TOKEN_URL:
            form = kw["form_body"]
            assert form["grant_type"] == "authorization_code"
            assert form["client_id"] == cg.DEFAULT_CLIENT_ID
            assert form["code"] == "code_xyz"
            assert form["redirect_uri"] == "https://auth.openai.com/deviceauth/callback"
            assert form["code_verifier"] == "server_supplied_verifier_123"
            assert kw.get("json_body") is None
            return 200, {"access_token": ACCESS_JWT, "refresh_token": "rt_google", "id_token": ID_JWT}
        if url == USAGE_URL:
            assert method == "GET"
            assert kw["headers"]["Authorization"] == f"Bearer {ACCESS_JWT}"
            assert kw["headers"]["ChatGPT-Account-Id"] == "acct_google_1"
            return 200, usage_ok_payload()
        raise AssertionError(f"unexpected request: {method} {url}")

    tr = FakeTransport(handler)
    rc = cg.main(["--out", str(out), "--proxy", ""], transport=tr, sleep=sleeps.append)
    assert rc == 0
    assert sleeps == [2.0, 2.0]  # respected server interval, injectable sleep

    captured = capsys.readouterr().out
    assert "https://auth.openai.com/codex/device" in captured
    assert "Continue with Google" in captured
    assert "ABCD-1234" in captured
    assert "Google" in captured

    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["OPENAI_API_KEY"] is None
    assert saved["tokens"]["access_token"] == ACCESS_JWT
    assert saved["tokens"]["refresh_token"] == "rt_google"
    assert saved["tokens"]["account_id"] == "acct_google_1"
    assert saved["last_refresh"]
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_usercode_accepts_legacy_usercode_field_and_clamps_interval():
    def handler(method, url, kw):
        return 200, {"device_auth_id": "d2", "usercode": "ZZZZ-9999", "interval": 0.1}

    dev = cg.request_device_code(FakeTransport(handler), AUTH_BASE, cg.DEFAULT_CLIENT_ID)
    assert dev["user_code"] == "ZZZZ-9999"
    assert dev["interval"] == 1.0


def test_usercode_404_gives_alternative_guidance():
    def handler(method, url, kw):
        return 404, {}

    with pytest.raises(RuntimeError, match="--from-codex"):
        cg.request_device_code(FakeTransport(handler), AUTH_BASE, cg.DEFAULT_CLIENT_ID)


def test_poll_timeout_uses_injected_clock():
    fake_now = [1000.0]

    def fake_clock():
        return fake_now[0]

    def fake_sleep(seconds):
        fake_now[0] += seconds

    def handler(method, url, kw):
        return 403, {}

    with pytest.raises(RuntimeError, match="expired"):
        cg.poll_device_authorization(
            FakeTransport(handler), AUTH_BASE,
            {"device_auth_id": "d", "user_code": "U", "interval": 5},
            deadline=1000.0 + 12, sleep=fake_sleep, clock=fake_clock,
        )
    assert fake_now[0] >= 1012.0


def test_poll_rate_limit_waits_longer():
    slept = []
    calls = {"n": 0}

    def handler(method, url, kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return 429, {}
        return 200, {"authorization_code": "c", "code_verifier": "v"}

    out = cg.poll_device_authorization(
        FakeTransport(handler), AUTH_BASE,
        {"device_auth_id": "d", "user_code": "U", "interval": 2},
        deadline=time.monotonic() + 60, sleep=slept.append,
    )
    assert out["authorization_code"] == "c"
    assert slept == [10.0]


def test_poll_400_fails_immediately():
    def handler(method, url, kw):
        return 400, {"error": "invalid_grant", "error_description": "bad user code"}

    with pytest.raises(RuntimeError, match="bad user code"):
        cg.poll_device_authorization(
            FakeTransport(handler), AUTH_BASE,
            {"device_auth_id": "d", "user_code": "U", "interval": 5},
            deadline=time.monotonic() + 60, sleep=lambda s: (_ for _ in ()).throw(AssertionError("should not sleep")),
        )


def test_unverified_token_never_written_on_usage_failure(tmp_path, capsys):
    out = tmp_path / "chatgpt_auth.json"

    def handler(method, url, kw):
        if url == USERCODE_URL:
            return 200, {"device_auth_id": "d", "user_code": "AAAA-BBBB", "interval": 1}
        if url == POLL_URL:
            return 200, {"authorization_code": "c", "code_verifier": "v"}
        if url == TOKEN_URL:
            return 200, {"access_token": ACCESS_JWT, "refresh_token": "rt_x"}
        if url == USAGE_URL:
            return 401, {"error": "unauthorized"}
        raise AssertionError(url)

    rc = cg.main(["--out", str(out), "--proxy", ""], transport=FakeTransport(handler), sleep=lambda s: None)
    assert rc == 1
    assert not out.exists()
    assert "未写入" in capsys.readouterr().err


def test_from_codex_refreshes_expired_token_and_imports(tmp_path):
    src = tmp_path / "codex_auth.json"
    expired = make_jwt({"exp": time.time() - 100})
    src.write_text(json.dumps({
        "tokens": {"access_token": expired, "refresh_token": "rt_from_codex", "id_token": ID_JWT, "account_id": "acct_cx"}
    }), encoding="utf-8")
    out = tmp_path / "imported.json"
    seen = {}

    def handler(method, url, kw):
        if url == TOKEN_URL:
            seen["refresh"] = kw["json_body"]
            return 200, {"access_token": ACCESS_JWT, "refresh_token": "rt_rotated"}
        if url == USAGE_URL:
            return 200, usage_ok_payload()
        raise AssertionError(url)

    rc = cg.main(
        ["--from-codex", str(src), "--out", str(out), "--proxy", ""],
        transport=FakeTransport(handler), sleep=lambda s: None,
    )
    assert rc == 0
    assert seen["refresh"] == {
        "grant_type": "refresh_token",
        "client_id": cg.DEFAULT_CLIENT_ID,
        "refresh_token": "rt_from_codex",
    }
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["tokens"]["access_token"] == ACCESS_JWT
    assert saved["tokens"]["refresh_token"] == "rt_rotated"
    assert saved["tokens"]["account_id"] == "acct_cx"
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_session_cookie_mode_saves_0600_and_verifies(tmp_path):
    out = tmp_path / "chatgpt_cookie"
    cookie_str = "__Secure-next-auth.session-token.0=aa; __Secure-next-auth.session-token.1=bb"

    def handler(method, url, kw):
        if url == SESSION_URL:
            assert "Cookie" in kw["headers"]
            return 200, {"accessToken": ACCESS_JWT}
        if url == USAGE_URL:
            return 200, usage_ok_payload()
        raise AssertionError(url)

    rc = cg.main(
        ["--session-cookie", cookie_str, "--cookie-out", str(out), "--proxy", ""],
        transport=FakeTransport(handler),
    )
    assert rc == 0
    assert out.read_text(encoding="utf-8").strip() == cookie_str
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_help_works_without_network(capsys):
    with pytest.raises(SystemExit) as exc:
        cg.main(["--help"])
    assert exc.value.code == 0
    assert "Google" in capsys.readouterr().out
