import threading
import time

import pytest

from avd_feed_connect.gui.session import AccountSession
from avd_feed_connect.accounts import ProfileRegistry
from avd_feed_connect.auth.tokens import TokenStore


def session(tmp_path, monkeypatch):
    monkeypatch.setattr(TokenStore, '_keyring_store', lambda *a: False)
    monkeypatch.setattr(TokenStore, '_keyring_load', lambda *a: None)
    monkeypatch.setattr(TokenStore, '_keyring_clear', lambda *a: None)
    registry = ProfileRegistry(str(tmp_path))
    p = registry.upsert({'tid': 't', 'oid': 'o', 'upn': 'user@example.com'})
    return AccountSession(p, registry.client(), str(tmp_path / 'account'))


def test_late_refresh_cannot_restore_removed_credentials(tmp_path, monkeypatch):
    owner = session(tmp_path, monkeypatch)
    owner.client.save_refresh_token('old')
    started, finish = threading.Event(), threading.Event()
    def refresh(rt):
        started.set()
        assert finish.wait(3)
        return {'access_token': 'access', 'refresh_token': 'rotated', 'expires_in': 3600}
    monkeypatch.setattr(owner.client.oauth, '_refresh', refresh)
    worker = threading.Thread(target=owner.refresh)
    worker.start()
    assert started.wait(3)
    owner.close()
    finish.set()
    worker.join(3)
    assert not worker.is_alive()
    assert owner.client.load_token_record() is None
    assert owner.token is None


def test_feed_write_after_removal_is_discarded(tmp_path, monkeypatch):
    owner = session(tmp_path, monkeypatch)
    owner.close()
    assert not owner.save_resources([{'id': 'late'}])
    assert owner.resources == []


def test_refresh_keeps_account_identity(tmp_path, monkeypatch):
    import base64
    import json
    owner = session(tmp_path, monkeypatch)
    claims = base64.urlsafe_b64encode(json.dumps({'tid': 'other', 'oid': 'other'}).encode()).decode()
    assert not owner.apply_token({'access_token': 'wrong', 'id_token': 'x.' + claims + '.x'})
    assert owner.token is None


def test_network_failure_is_reported_without_losing_saved_account(tmp_path, monkeypatch):
    owner = session(tmp_path, monkeypatch)
    owner.client.save_refresh_token('keep')
    def offline(rt):
        raise OSError('Network unavailable')
    monkeypatch.setattr(owner.client.oauth, '_refresh', offline)
    assert owner.refresh() is False
    assert 'Network unavailable' in owner.client.last_refresh_error
    assert owner.client.load_token_record()['refresh_token'] == 'keep'


def test_display_name_prefers_alias_then_email_domain_not_workspace(tmp_path, monkeypatch):
    owner = session(tmp_path, monkeypatch)
    assert owner.display_name == 'example.com'
    owner.resources = [{'tenant_id': 't', 'tenant': 'Tessitura Network'},
                       {'tenant_id': 'other', 'tenant': 'Other company'}]
    assert owner.display_name == 'example.com'
    owner.profile['alias'] = 'My work'
    assert owner.display_name == 'My work'
    owner.profile.pop('alias')
    owner.resources = [{'tenant': 'First'}, {'tenant': 'Second'}]
    assert owner.display_name == 'example.com'


def test_session_host_refresh_rotates_credentials_without_replacing_feed_token(tmp_path, monkeypatch):
    owner = session(tmp_path, monkeypatch)
    owner.token, owner.deadline = "feed-token", 123
    owner.client.save_refresh_token("old")
    seen = []
    def refresh(rt, scope, key):
        seen.append((rt, scope, key))
        return {"access_token": "host-token", "refresh_token": "new"}
    monkeypatch.setattr(owner.client.oauth, "refresh_session_token", refresh)
    assert owner.acquire_session_token("scope", "key", lambda: True) == "host-token"
    assert seen == [("old", "scope", "key")]
    assert owner.client.load_token_record()["refresh_token"] == "new"
    assert (owner.token, owner.deadline) == ("feed-token", 123)


def test_session_host_refresh_cannot_resurrect_signed_out_account(tmp_path, monkeypatch):
    owner = session(tmp_path, monkeypatch)
    owner.client.save_refresh_token("old")
    started, finish = threading.Event(), threading.Event()
    def refresh(*args):
        started.set()
        assert finish.wait(3)
        return {"access_token": "host", "refresh_token": "late"}
    monkeypatch.setattr(owner.client.oauth, "refresh_session_token", refresh)
    result = []
    worker = threading.Thread(target=lambda: result.append(
        owner.acquire_session_token("scope", "key", lambda: True)))
    worker.start()
    assert started.wait(3)
    owner.close()
    finish.set()
    worker.join(3)
    assert not worker.is_alive()
    assert result == [None]
    assert owner.client.load_token_record() is None


def test_cancelled_session_auth_does_not_deliver_token_or_lose_rotation(tmp_path, monkeypatch):
    owner = session(tmp_path, monkeypatch)
    owner.client.save_refresh_token("old")
    active = [True]
    def refresh(*args):
        active[0] = False
        return {"access_token": "host", "refresh_token": "new"}
    monkeypatch.setattr(owner.client.oauth, "refresh_session_token", refresh)
    assert owner.acquire_session_token("scope", "key", lambda: active[0]) is None
    assert owner.client.load_token_record()["refresh_token"] == "new"


def test_session_host_refresh_rejects_a_different_account(tmp_path, monkeypatch):
    import base64
    import json
    owner = session(tmp_path, monkeypatch)
    owner.client.save_refresh_token("old")
    payload = base64.urlsafe_b64encode(
        json.dumps({"tid": "other", "oid": "other"}).encode()).decode()
    monkeypatch.setattr(owner.client.oauth, "refresh_session_token", lambda *args: {
        "access_token": "wrong", "refresh_token": "wrong",
        "id_token": "x." + payload + ".x",
    })
    assert owner.acquire_session_token("scope", "key", lambda: True) is None
    assert owner.client.load_token_record()["refresh_token"] == "old"


@pytest.mark.parametrize("first_error", [False, True])
@pytest.mark.parametrize("rotate", [False, True])
def test_session_token_retries_after_forced_app_refresh(
        tmp_path, monkeypatch, first_error, rotate):
    owner = session(tmp_path, monkeypatch)
    owner.token, owner.deadline = "cached-feed", time.monotonic() + 3600
    owner.client.save_refresh_token("old")
    calls = []

    def host(rt, scope, key):
        calls.append(("host", rt, scope, key))
        if len(calls) == 1:
            if first_error:
                raise OSError("Temporary failure")
            return None
        return {"access_token": "host-token", "refresh_token": "final"}

    def feed(rt):
        calls.append(("feed", rt))
        tok = {"access_token": "fresh-feed", "expires_in": 3600}
        if rotate:
            tok["refresh_token"] = "rotated"
        return tok

    monkeypatch.setattr(owner.client.oauth, "refresh_session_token", host)
    monkeypatch.setattr(owner.client.oauth, "_refresh", feed)
    assert owner.acquire_session_token("scope", "key", lambda: True) == "host-token"
    assert calls == [
        ("host", "old", "scope", "key"), ("feed", "old"),
        ("host", "rotated" if rotate else "old", "scope", "key")]
    assert owner.token == "fresh-feed"
    assert owner.deadline > time.monotonic() + 3500
    assert owner.client.load_token_record()["refresh_token"] == "final"


@pytest.mark.parametrize("feed_ok", [False, True])
def test_session_token_refresh_chain_is_bounded_before_direct_fallback(
        tmp_path, monkeypatch, feed_ok):
    owner = session(tmp_path, monkeypatch)
    owner.client.save_refresh_token("old")
    calls = []

    def host(*args):
        calls.append("host")
        return None

    def feed(rt):
        calls.append("feed")
        return {"access_token": "feed"} if feed_ok else None

    monkeypatch.setattr(owner.client.oauth, "refresh_session_token", host)
    monkeypatch.setattr(owner.client.oauth, "_refresh", feed)
    assert owner.acquire_session_token("scope", "key", lambda: True) is None
    assert calls == (["host", "feed", "host"] if feed_ok else ["host", "feed"])


@pytest.mark.parametrize("signout", [False, True])
def test_session_token_does_not_retry_after_cancelled_app_refresh(
        tmp_path, monkeypatch, signout):
    owner = session(tmp_path, monkeypatch)
    owner.client.save_refresh_token("old")
    active = [True]
    calls = []

    def host(*args):
        calls.append(args)
        return None

    monkeypatch.setattr(owner.client.oauth, "refresh_session_token", host)

    def feed(rt):
        if signout:
            owner.close()
        else:
            active[0] = False
        return {"access_token": "feed", "refresh_token": "rotated"}

    monkeypatch.setattr(owner.client.oauth, "_refresh", feed)
    assert owner.acquire_session_token("scope", "key", lambda: active[0]) is None
    assert len(calls) == 1
    record = owner.client.load_token_record()
    if signout:
        assert record is None
    else:
        assert record["refresh_token"] == "rotated"


def test_session_token_app_refresh_rejects_a_different_account(tmp_path, monkeypatch):
    import base64
    import json
    owner = session(tmp_path, monkeypatch)
    owner.client.save_refresh_token("old")
    calls = []

    def host(*args):
        calls.append(args)
        return None

    payload = base64.urlsafe_b64encode(
        json.dumps({"tid": "other", "oid": "other"}).encode()).decode()
    monkeypatch.setattr(owner.client.oauth, "refresh_session_token", host)
    monkeypatch.setattr(owner.client.oauth, "_refresh", lambda rt: {
        "access_token": "wrong", "refresh_token": "wrong",
        "id_token": "x." + payload + ".x",
    })
    assert owner.acquire_session_token("scope", "key", lambda: True) is None
    assert len(calls) == 1
    assert owner.client.load_token_record()["refresh_token"] == "old"
    assert owner.token is None
