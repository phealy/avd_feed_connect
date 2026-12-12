"""OAuthClient: PKCE helper, UPN extraction, silent refresh success/failure."""

import base64
import json
import urllib.parse

import pytest

from avd_feed_connect import http
from avd_feed_connect.auth.oauth import OAuthClient, _b64url


class _FakeStore:
    def __init__(self, record=None):
        self.record = record
        self.saved = None

    def load(self):
        return self.record

    def save(self, refresh_token):
        self.saved = refresh_token


def _id_token(claims):
    """Build a minimal unsigned JWT (header.payload.sig) carrying ``claims``."""
    def seg(obj):
        raw = json.dumps(obj).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    return f"{seg({'alg': 'none'})}.{seg(claims)}.sig"


def test_b64url_is_unpadded_urlsafe():
    out = _b64url(b"\xff\xff\xfe")
    assert "=" not in out and "+" not in out and "/" not in out


def test_set_upn_prefers_preferred_username():
    c = OAuthClient(_FakeStore())
    c.upn = ""
    tok = {"id_token": _id_token({"preferred_username": "sam@contoso.com",
                                  "email": "other@contoso.com"})}
    assert c.set_upn_from_token(tok) == "sam@contoso.com"
    assert c.upn == "sam@contoso.com"


def test_set_upn_does_not_override_a_pinned_upn():
    c = OAuthClient(_FakeStore())
    c.upn = "pinned@contoso.com"  # e.g. from AVD_UPN
    tok = {"id_token": _id_token({"preferred_username": "sam@contoso.com"})}
    assert c.set_upn_from_token(tok) == "pinned@contoso.com"


def test_set_upn_tolerates_a_missing_id_token():
    c = OAuthClient(_FakeStore())
    c.upn = ""
    assert c.set_upn_from_token({}) == ""


def test_get_token_silent_refresh(monkeypatch):
    store = _FakeStore({"refresh_token": "old-rt"})
    c = OAuthClient(store)
    monkeypatch.setattr(http, "post", lambda url, data: (200, {
        "access_token": "AT", "expires_in": 3600, "refresh_token": "new-rt",
        "id_token": _id_token({"preferred_username": "sam@contoso.com"}),
    }))
    assert c.get_token(verbose=False) == "AT"
    assert store.saved == "new-rt"          # rotated refresh token persisted
    assert c.upn == "sam@contoso.com"
    assert c.last_refresh_error == ""


def test_refresh_failure_records_reason(monkeypatch):
    c = OAuthClient(_FakeStore())
    monkeypatch.setattr(http, "post", lambda url, data: (400, {
        "error": "invalid_grant", "error_description": "AADSTS70043 expired"}))
    assert c._refresh("dead-rt") is None
    assert "invalid_grant" in c.last_refresh_error
    assert "AADSTS70043" in c.last_refresh_error


SESSION_SCOPE = "ms-device-service://termsrv.wvd.microsoft.com/name/test-host/user_impersonation"
SESSION_KEY = _b64url(json.dumps({"kid": "A" * 43}).encode())


def test_session_token_uses_current_scope_and_pop_key_without_interactive_auth(monkeypatch):
    calls = []
    def post(url, data):
        calls.append((url, data))
        return 200, {"access_token": "HOST", "refresh_token": "rotated"}
    monkeypatch.setattr(http, "post", post)
    client = OAuthClient(_FakeStore())
    result = client.refresh_session_token(
        "cached", urllib.parse.quote(SESSION_SCOPE, safe=""), SESSION_KEY)
    assert result == {"access_token": "HOST", "refresh_token": "rotated"}
    assert calls[0][1]["grant_type"] == "refresh_token"
    assert calls[0][1]["refresh_token"] == "cached"
    assert calls[0][1]["scope"] == SESSION_SCOPE + " offline_access openid profile"
    assert calls[0][1]["req_cnf"] == SESSION_KEY


@pytest.mark.parametrize("scope,key", [
    ("https://attacker.example/.default", SESSION_KEY),
    (SESSION_SCOPE + " https://graph.microsoft.com/.default", SESSION_KEY),
    (SESSION_SCOPE, "invalid"),
    (SESSION_SCOPE, _b64url(json.dumps({"kid": "A" * 43, "other": "key"}).encode())),
])
def test_session_token_rejects_non_rdp_scopes_and_invalid_keys(monkeypatch, scope, key):
    monkeypatch.setattr(http, "post", lambda *args: pytest.fail("Unexpected token request"))
    with pytest.raises(ValueError):
        OAuthClient(_FakeStore()).refresh_session_token("cached", scope, key)


@pytest.mark.parametrize("status,response", [
    (400, {"error": "interaction_required", "error_description": "MFA required"}),
    (400, {"error": "invalid_grant"}),
    (200, {"access_token": ""}),
    (200, {"access_token": 123}),
])
def test_session_token_unavailable_returns_control_for_browser_fallback(monkeypatch, status, response):
    monkeypatch.setattr(http, "post", lambda *args: (status, response))
    assert OAuthClient(_FakeStore()).refresh_session_token(
        "cached", SESSION_SCOPE, SESSION_KEY) is None
