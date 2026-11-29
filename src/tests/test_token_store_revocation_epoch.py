# Copyright (C) 2026 James Hickman
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""S5 auto_disable for this service's OWN bearer tokens.

``/auth/token`` binds once and the in-memory token then works for its TTL with
the roles resolved at login, never asking the directory again. Suspension
removes the roles, but that does not reach a token already issued; the per-user
revocation epoch for its tenant does, with the token's issue time as its iat.
"""
import time
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

import difference_service.token_revocation as tr
from difference_service.deps import identity as identity_dep
from difference_service.http_auth import resolve_identity
from difference_service.ldap_auth import Identity
from difference_service.token_store import TokenStore


@pytest.fixture
def epochs(monkeypatch):
    store = {}
    checker = tr.RevocationChecker(
        cache_ttl=0,
        lookup=lambda jti: False,
        epoch_lookup=lambda key: store.get(key, tr.NO_EPOCH),
    )
    monkeypatch.setattr(tr, "_default", checker)
    yield store
    tr.reset_default()


def issue(store, tenant="alpha", user="Alice"):
    return store.issue(Identity(user=user, tenant=tenant, authenticated=True, roles=["users"]))


def test_the_store_records_when_a_token_was_issued():
    store = TokenStore()
    before = time.time()
    tok = issue(store)
    assert before <= store.issued_at(tok) <= time.time()
    assert store.issued_at("nope") is None
    store.revoke(tok)
    assert store.issued_at(tok) is None


def test_a_token_issued_before_the_epoch_is_refused(epochs):
    store = TokenStore()
    tok = issue(store)
    epochs["auth:revoked_user:alpha:alice"] = int(time.time()) + 1  # suspended after issue
    assert resolve_identity(f"Bearer {tok}", "alpha", None, store) is None


def test_a_token_issued_after_the_epoch_is_allowed(epochs):
    store = TokenStore()
    epochs["auth:revoked_user:alpha:alice"] = int(time.time()) - 10
    tok = issue(store)
    ident = resolve_identity(f"Bearer {tok}", "alpha", None, store)
    assert ident is not None and ident.user == "Alice"


def test_another_tenant_is_unaffected(epochs):
    store = TokenStore()
    tok = issue(store, tenant="beta")
    epochs["auth:revoked_user:alpha:alice"] = int(time.time()) + 1
    assert resolve_identity(f"Bearer {tok}", "beta", None, store) is not None


def test_an_unreachable_epoch_fails_closed(monkeypatch):
    checker = tr.RevocationChecker(cache_ttl=0, lookup=lambda jti: False,
                                   epoch_lookup=lambda key: None)
    monkeypatch.setattr(tr, "_default", checker)
    try:
        store = TokenStore()
        tok = issue(store)
        assert resolve_identity(f"Bearer {tok}", "alpha", None, store) is None
    finally:
        tr.reset_default()


def test_the_http_door_answers_401(epochs):
    store = TokenStore()
    tok = issue(store)
    app = FastAPI()
    app.state.config = SimpleNamespace(tenant="alpha")
    app.state.token_store = store

    @app.get("/probe")
    def probe(ident=Depends(identity_dep)):
        return {"user": ident.user}

    c = TestClient(app)
    h = {"Authorization": f"Bearer {tok}", "X-Tenant": "alpha"}
    assert c.get("/probe", headers=h).json() == {"user": "Alice"}
    epochs["auth:revoked_user:alpha:alice"] = int(time.time()) + 1
    assert c.get("/probe", headers=h).status_code == 401
