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
"""Decision 1 (2026-12-30): a tenant name taken from a request is only a tenant
if it FULLY matches ``[a-z0-9_]+`` (the console's tenant-id rule, as
webdav_bridge's ``extractTenantFromHostname`` applies it). A case variant is
lower-cased first; anything else fails closed and is never passed through.

This service's fail-closed answers: a Host label that is not a tenant name is
"no tenant" (the configured default); an explicit ``X-Tenant`` that is not one
is a 400 before any credential is looked at. (This service keeps no per-tenant
schema: diffs live in the core as renditions.)
"""
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from difference_service import deps, http_auth
from difference_service.tenant_access import valid_tenant_name

BAD = ["", " ", "acme\n", "acme,ou=x", "ac me", "a-b", "a.b", "a=b", "a+b", "a\\b",
       "a\x00b", "*", "é", "日本", "Kcme",   # KELVIN SIGN lower()s to ASCII 'k'
       "İ", "аcme", "acme ", None, 1, b"acme", ["acme"]]


@pytest.mark.parametrize("value", BAD)
def test_a_value_that_is_not_a_tenant_name_is_refused(value):
    assert valid_tenant_name(value) == ""


@pytest.mark.parametrize("value,expected", [
    ("acme", "acme"), ("ACME", "acme"), ("AcMe_2", "acme_2"), ("t_1", "t_1"),
    ("default", "default"), ("0", "0"), ("_", "_")])
def test_a_tenant_name_is_accepted_lower_cased(value, expected):
    assert valid_tenant_name(value) == expected


@pytest.fixture(autouse=True)
def _no_login_override(monkeypatch):
    monkeypatch.delenv("LOGIN_SUBDOMAIN", raising=False)


@pytest.mark.parametrize("explicit", ["acme,ou=evil", "a-b", "acme\n", "a b", "Kcme", "é"])
def test_an_unusable_x_tenant_is_refused_not_passed_through(explicit):
    # Not the raw value, and not the Host's tenant either.
    assert http_auth.extract_tenant({"x-tenant": explicit}, "beta.example.com", "d") == ""


def test_a_case_variant_x_tenant_is_lower_cased():
    assert http_auth.extract_tenant({"x-tenant": "ACME"}, "beta.example.com", "d") == "acme"
    assert http_auth.extract_tenant({"x-tenant": " acme\t"}, "beta.example.com", "d") == "acme"


def test_a_reserved_x_tenant_keeps_its_handling():
    assert http_auth.extract_tenant({"x-tenant": "LOGIN"}, "beta.example.com", "d") == "beta"


@pytest.mark.parametrize("host", ["a=b.example.com", "a+b-drive.example.com",
                                  "ac%2cme.example.com", "é.example.com", "a\\b.example.com"])
def test_an_unusable_host_label_is_no_tenant(host):
    assert http_auth.extract_tenant({}, host, "default") == "default"


def test_a_host_label_keeps_the_interface_split_and_lower_casing():
    assert http_auth.extract_tenant({}, "ACME_1-drive.example.com:443", "d") == "acme_1"


def _app():
    app = FastAPI()

    @app.get("/who")
    def who(ident=Depends(deps.identity)):
        return {"tenant": ident.tenant}

    app.state.config = SimpleNamespace(tenant="default")
    app.state.token_store = object()
    return TestClient(app)


def test_an_unusable_x_tenant_is_a_400_before_credentials(monkeypatch):
    seen = []
    monkeypatch.setattr(deps, "resolve_identity", lambda *a, **k: seen.append(a))
    r = _app().get("/who", headers={"X-Tenant": "acme,ou=evil", "Authorization": "Bearer x"})
    assert r.status_code == 400 and r.json() == {"detail": "invalid X-Tenant"}
    assert seen == []


def test_a_usable_x_tenant_reaches_credentials_lower_cased(monkeypatch):
    seen = []
    monkeypatch.setattr(deps, "resolve_identity",
                        lambda auth, tenant, *a, **k: seen.append(tenant) or
                        SimpleNamespace(tenant=tenant))
    r = _app().get("/who", headers={"X-Tenant": "ACME", "Authorization": "Bearer x"})
    assert r.status_code == 200 and seen == ["acme"]


# ── follow-up (2026-12-30): the Host label is validated BEFORE lower-casing ──
# str.lower folds some non-ASCII letters onto ASCII (KELVIN SIGN U+212A -> 'k'),
# so validating the lower-cased label turned "Kcme" into tenant "kcme". Every
# door now validates the raw label, as discussion does.

@pytest.mark.parametrize("label", ["Kcme", "K", "ａｃｍｅ", "acmİ",
                                   "ſhare", "ß", "acmé"])
def test_a_non_ascii_host_label_is_no_tenant_even_if_it_lowercases_to_ascii(label):
    assert http_auth.extract_tenant({}, f"{label}.example.com", "default") == "default"
    assert http_auth.extract_tenant({}, f"{label}-drive.example.com:443", "default") == "default"
    assert http_auth.extract_tenant({}, "ACME-drive.example.com", "default") == "acme"


def test_fuzz_host_label_is_validated_before_lower_casing(monkeypatch):
    import os
    import random
    import re as _re
    monkeypatch.delenv("LOGIN_SUBDOMAIN", raising=False)
    seed = os.environ.get("FUZZ_SEED", "20261230")
    r = random.Random(f"{seed}:host-label-raw")
    n = int(os.environ.get("FUZZ_ITERATIONS", "200"))
    pool = "aZ09_Kİſｋéß-"
    for i in range(n):
        label = "".join(r.choice(pool) for _ in range(r.randint(1, 8)))
        got = http_auth.extract_tenant({}, f"{label}.example.com", "default")
        seg = label.strip().split("-", 1)[0]
        ok = seg.isascii() and _re.fullmatch(r"[a-z0-9_]+", seg.lower())
        want = seg.lower() if ok else "default"
        assert got == want, f"FUZZ_SEED={seed} i={i} label={label!r} got={got!r}"
