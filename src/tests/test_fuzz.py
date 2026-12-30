"""Seeded, bounded random-input fuzzing (no extra dependencies).

    FUZZ_ITERATIONS  iterations per target (default 200)
    FUZZ_SEED        PRNG seed (default 20261230); every failure message carries
                     the seed and iteration so it reproduces exactly:
                     FUZZ_SEED=<seed> pytest src/tests/test_fuzz.py -k <target>

Every target mixes deliberate out-of-range inputs into the random ones (see
``nasty_strings`` / ``nasty_values``) and asserts a property, not just "no crash".
"""
import io
import json
import os
import random
import string

import pytest
from fastapi.testclient import TestClient

from difference_service import mime as M
from difference_service.manifest import (Manifest, child_name, manifest_name,
                                         pair_key)
from difference_service.plugins.base import DiffStatus
from difference_service.renditions import DiffRenditionStore
from difference_service.versions import NoPredecessor, VersionError, resolve_pair

ITER = int(os.environ.get("FUZZ_ITERATIONS", "200"))
SEED = int(os.environ.get("FUZZ_SEED", "20261230"))

SIGS = [b"%PDF-", b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF89a", b"RIFF", b"glTF",
        b"PK\x03\x04", b"ISO-10303-21;", b"solid ", b"{", b"ply\n", b"#VRML", b"LASF",
        b"\x00\x00\x01\x00", b"<html", b"DBRep_DrawableShape"]


def rng_for(name):
    return random.Random(f"{SEED}:{name}")


def ctx(name, i, *extra):
    return f"[fuzz {name} FUZZ_SEED={SEED} iteration={i}] " + " ".join(repr(e)[:300] for e in extra)


def nasty_strings(r):
    """Out-of-range / hostile strings, one class per entry."""
    return [
        "", " ", "\x00", "a\x00b", "x" * 100_000, "\ud800", "a\udfffb",
        "../../etc/passwd", "/etc/passwd", "%2e%2e%2f%2e%2e", "..\\..\\win.ini",
        "аdmin", "ＡＤＭＩＮ", "‮moc.exe", "😀" * 50, "-1", "0",
        str(2 ** 63), str(2 ** 64), "NaN", "Infinity", "-Infinity", "null",
        "|", "a|b", "\n\r\t", "'; DROP TABLE x;--", "*", "(uid=*)",
    ]


def rand_text(r, n=None):
    n = r.randint(0, 40) if n is None else n
    pool = string.printable + "äöüßπ漢字а‮"
    return "".join(r.choice(pool) for _ in range(n))


def any_string(r):
    return r.choice(nasty_strings(r)) if r.random() < 0.4 else rand_text(r)


def rand_bytes(r):
    roll = r.random()
    if roll < 0.15:
        return b""
    if roll < 0.25:
        return b"\x00" * r.randint(1, 5000)
    if roll < 0.30:
        return b"\xff\xfe\xed\xa0\x80" * r.randint(1, 100)          # invalid UTF-8
    if roll < 0.35:
        return r.randbytes(r.randint(100_000, 200_000))              # very long
    body = r.randbytes(r.randint(0, 600))
    if roll < 0.75:
        return r.choice(SIGS) + body                                 # signature + junk
    return body


# ============================================================= MIME detection
def test_fuzz_detect_always_answers_a_type_and_content_wins():
    r = rng_for("detect")
    for i in range(ITER):
        data, name = rand_bytes(r), any_string(r)
        try:
            got = M.detect(data, name)
        except UnicodeError:
            # Only a lone surrogate in the NAME may not encode; content never raises.
            assert any(0xD800 <= ord(ch) <= 0xDFFF for ch in name), ctx("detect", i, data[:40], name)
            continue
        except Exception as e:  # noqa: BLE001
            pytest.fail(ctx("detect", i, data[:40], name, e))
        assert isinstance(got, str) and "/" in got and got.strip() == got, ctx("detect", i, got)
        if data.startswith(b"%PDF-"):
            assert got == "application/pdf", ctx("detect", i, data[:40], name, got)
        if not data and not name:
            assert got == M.DEFAULT, ctx("detect", i)


def _oracle_matches(m, patterns):
    if not patterns:
        return True
    if not m:
        return False
    t = m.split(";")[0].strip().lower()
    for p in patterns:
        p = (p or "").strip().lower()
        if p and (t == p or (p.endswith("/*") and t.startswith(p[:-1]))):
            return True
    return False


def test_fuzz_mime_matches_agrees_with_an_independent_oracle():
    r = rng_for("mime_matches")
    types = ["application/pdf", "image/png", "image/svg+xml", "model/ifc", "text/plain"]
    for i in range(ITER):
        m = r.choice(types + [any_string(r), r.choice(types).upper() + "; q=1"])
        pats = [r.choice(types + ["image/*", "model/*", "*/*", "", None, any_string(r)])
                for _ in range(r.randint(0, 4))]
        got = M.mime_matches(m, pats)
        assert got is _oracle_matches(m, pats), ctx("mime_matches", i, m, pats, got)


class _Core:
    def __init__(self, r):
        roll = r.random()
        self.raise_read = RuntimeError("down") if roll < 0.15 else None
        kinds = [rand_bytes(r), None, b"", "a str not bytes", 12345, [1, 2, 3],
                 bytearray(b"%PDF-1.4"), memoryview(b"glTF....")]
        self.data = r.choice(kinds) if roll < 0.5 else rand_bytes(r)
        self.name = r.choice([None, 5, any_string(r), "a.pdf", "m.ifc", "x.stp"])
        self.raise_stat = r.random() < 0.2
        self.reads = self.stats = 0

    def read_prefix(self, uid, n=8192):
        self.reads += 1
        if self.raise_read:
            raise self.raise_read
        return self.data

    def stat(self, uid):
        self.stats += 1
        if self.raise_stat:
            raise LookupError("gone")
        return type("I", (), {"name": self.name})()


@pytest.mark.parametrize("cls", [M.MimeResolver, M.DispatchMimeResolver])
def test_fuzz_resolvers_never_raise_and_cache(cls):
    r = rng_for(f"resolver-{cls.__name__}")
    for i in range(ITER):
        core = _Core(r)
        res = cls(core)
        uid = any_string(r)
        try:
            a = res.resolve(uid)
            b = res.resolve(uid)
        except Exception as e:  # noqa: BLE001
            pytest.fail(ctx(cls.__name__, i, core.data, core.name, e))
        assert a == b and core.reads == 1, ctx(cls.__name__, i, "not cached")
        assert a is None or (isinstance(a, str) and "/" in a), ctx(cls.__name__, i, a)
        if cls is M.MimeResolver:
            assert core.stats == 0, ctx(cls.__name__, i, "strict resolver read the name")
            assert a != M.DEFAULT, ctx(cls.__name__, i, "strict resolver answered octet-stream")
        if core.raise_read:
            assert a is None, ctx(cls.__name__, i, a)


# ========================================================= revision ordering
def _oracle_pair(versions, target, base):
    """Independent restatement of §3: newest first, back=N is versions[N]."""
    if not versions:
        return "error"
    t = 0 if not target else (versions.index(target) if target in versions else None)
    if t is None:
        return "error"
    if base:
        if base not in versions:
            return "error"
        b = versions.index(base)
        return (t, b) if b > t else "error"
    return (t, t + 1) if t + 1 < len(versions) else "none"


class _Revs:
    def __init__(self, versions):
        self.versions = versions

    def revisions(self, uid):
        return [type("R", (), {"version": v})() for v in self.versions]


def _rand_versions(r):
    n = r.choice([0, 1, 1, 2, 3, 5, 20, 200])
    out, seen = [], set()
    while len(out) < n:
        v = r.choice([f"2026{r.randint(1, 12):02d}{r.randint(1, 28):02d}_"
                      f"{r.randint(0, 235959):06d}.{r.randint(0, 999):03d}", any_string(r)])
        if v and v not in seen:            # the core never repeats a version id
            seen.add(v)
            out.append(v)
    return out


def test_fuzz_resolve_pair_matches_the_newest_first_oracle():
    r = rng_for("resolve_pair")
    for i in range(ITER):
        versions = _rand_versions(r)
        pick = lambda: r.choice(versions) if versions and r.random() < 0.6 else \
            r.choice(["", None, any_string(r), 0, -1, 2 ** 64])
        target, base = pick(), pick()
        if not isinstance(target, (str, type(None))):
            target = str(target)
        expected = _oracle_pair(versions, target or "", base if isinstance(base, str) else
                                (None if base in (None, 0) else str(base)))
        b_arg = base if isinstance(base, str) or base is None else \
            (None if base == 0 else str(base))
        try:
            p = resolve_pair(_Revs(versions), "F", target or "", b_arg)
        except NoPredecessor:
            assert expected == "none", ctx("resolve_pair", i, versions[:5], target, base, expected)
            continue
        except VersionError:
            assert expected == "error", ctx("resolve_pair", i, versions[:5], target, base, expected)
            continue
        assert expected not in ("none", "error"), ctx("resolve_pair", i, target, base, expected)
        assert (p.target_back, p.base_back) == expected, ctx("resolve_pair", i, p, expected)
        assert versions[p.target_back] == p.target and versions[p.base_back] == p.base
        assert p.base_back > p.target_back, ctx("resolve_pair", i, "base not older", p)
        assert not p.is_identity


# ============================================================ manifest / keys
def test_fuzz_pair_key_is_fixed_width_hex_and_deterministic():
    r = rng_for("pair_key")
    for i in range(ITER):
        parts = [any_string(r) for _ in range(4)]
        ver = r.choice([0, 1, -1, 2 ** 63, 2 ** 64, r.randint(-10, 10 ** 6)])
        if any(0xD800 <= ord(ch) <= 0xDFFF for s in parts for ch in s):
            with pytest.raises(UnicodeEncodeError):
                pair_key(*parts, ver)
            continue
        k = pair_key(*parts, ver)
        assert len(k) == 32 and all(c in "0123456789abcdef" for c in k), ctx("pair_key", i, k)
        assert k == pair_key(*parts, ver)
        assert manifest_name(k) != child_name(k, "manifest", 0, "json")
        idx = r.choice([0, 1, 999, 1000, 10 ** 6])
        name = child_name(k, "page", idx, "svg")
        assert name.startswith(f"diff.{k}.page.") and name.endswith(".svg"), ctx("child_name", i, name)


def test_pair_key_fields_cannot_bleed_into_each_other():
    assert pair_key("a|b", "c", "d", "pdf", 1) != pair_key("a", "b|c", "d", "pdf", 1)
    # Escaping only '|' is not enough: ('x\\', '|y') and ('x|\\', 'y') would
    # still collide unless the escape character is itself escaped.
    assert pair_key("x\\", "|y", "d", "pdf", 1) != pair_key("x|\\", "y", "d", "pdf", 1)


def test_pair_key_is_unchanged_for_ids_without_separators():
    # Escaping must not re-key diffs already stored under core-generated ids.
    import hashlib
    raw = "uid-1|1700000000000|1700000000001|pdf|3"
    assert pair_key("uid-1", "1700000000000", "1700000000001", "pdf", 3) == \
        hashlib.sha256(raw.encode()).hexdigest()[:32]


def _rand_manifest(r):
    status = r.choice([DiffStatus.READY, DiffStatus.FAILED])
    return Manifest(
        file_uid=rand_text(r, 12), base_version=rand_text(r, 10), target_version=rand_text(r, 10),
        plugin=r.choice(["pdf", "3d", rand_text(r, 5)]), plugin_version=r.randint(0, 2 ** 40),
        status=status, mode=r.choice(["vector", "raster", "mixed", ""]),
        units=[{"index": j, "mode": "vector", "kind": "page"} for j in range(r.randint(0, 5))],
        expected=[rand_text(r, 20) for _ in range(r.randint(0, 5))],
        failure={"stage": rand_text(r, 6)} if status == DiffStatus.FAILED else None)


def test_fuzz_manifest_round_trips_byte_identically():
    r = rng_for("manifest_roundtrip")
    for i in range(ITER):
        m = _rand_manifest(r)
        raw = m.to_bytes()
        back = Manifest.from_bytes(raw)
        assert back.as_dict() == m.as_dict(), ctx("manifest_roundtrip", i, m)
        assert back.to_bytes() == raw, ctx("manifest_roundtrip", i, "not byte-stable")
        assert back.key == m.key


def _garbage_manifest(r, good):
    choices = [
        lambda: b"",
        lambda: good[:r.randint(0, max(0, len(good) - 1))],             # truncated
        lambda: b"\xff\xfe\x00garbage",                                    # invalid UTF-8
        lambda: b"[" * 50_000 + b"]" * 50_000,                             # deep nesting
        lambda: b'{"a":' * 5000 + b"1" + b"}" * 5000,
        lambda: b"null", lambda: b"[]", lambda: b'"str"', lambda: b"1e999", lambda: b"NaN",
        lambda: json.dumps({"plugin_version": r.choice(["abc", None, [], {}, 1.5e308]),
                            "units": r.choice([None, 5, "s"]),
                            "expected": r.choice([None, 7, {"k": 1}]),
                            "schema": r.choice(["x", None])}).encode(),
        lambda: json.dumps({"file_uid": "x" * 100_000, "plugin_version": 2 ** 64}).encode(),
        lambda: good.replace(b"{", b"{\x00", 1),
        lambda: rand_bytes(r),
    ]
    return r.choice(choices)()


class _ManifestMF:
    def __init__(self, name, raw):
        self.name, self.raw = name, raw

    def dir(self, uid, tenant=None):
        return [type("E", (), {"uid": "m1", "name": self.name})()]

    def get(self, uid, back=0, tenant=None):
        return io.BytesIO(self.raw)


class _ManifestCore:
    tenant = "fuzz"

    def __init__(self, mf):
        self.mf = mf

    def _client(self):
        return self.mf


def test_fuzz_a_corrupt_manifest_reads_as_absent_never_raises():
    """§7.1.1: a manifest that fails to parse is pending (regenerate), not an error."""
    r = rng_for("manifest_corrupt")
    key = pair_key("F", "v1", "v2", "pdf", 1)
    good = Manifest(file_uid="F", base_version="v1", target_version="v2",
                    plugin="pdf", plugin_version=1, expected=["a"]).to_bytes()
    for i in range(ITER):
        raw = _garbage_manifest(r, good)
        store = DiffRenditionStore(_ManifestCore(_ManifestMF(manifest_name(key), raw)))
        try:
            got = store.read_manifest("F", key)
        except Exception as e:  # noqa: BLE001
            pytest.fail(ctx("manifest_corrupt", i, raw[:80], e))
        assert got is None or isinstance(got, Manifest), ctx("manifest_corrupt", i, raw[:80])
        if got is not None:
            # Whatever parsed must still be usable on the read path without raising.
            assert isinstance(got.is_complete(set()), bool)


def test_fuzz_is_complete_is_set_inclusion():
    r = rng_for("is_complete")
    universe = [rand_text(r, 6) for _ in range(12)] + ["", "\x00", "x" * 10_000]
    for i in range(ITER):
        expected = r.sample(universe, r.randint(0, 6))
        present = r.sample(universe, r.randint(0, len(universe)))
        m = Manifest(file_uid="F", base_version="a", target_version="b", plugin="p",
                     plugin_version=1, expected=expected)
        arg = r.choice([present, set(present), tuple(present), None if not expected else present])
        assert m.is_complete(arg) is set(expected).issubset(set(arg or ())), \
            ctx("is_complete", i, expected, present)


# ===================================================== the request surface
@pytest.fixture
def api_client(monkeypatch):
    from difference_service.app import build_app
    from difference_service.config import Config
    from difference_service.permissions import PermissionGate
    from difference_service.plugins import PluginRegistry
    from difference_service.token_store import TokenStore
    import difference_service.api as api
    from . import test_diff_api as api_t

    api_t.FakeCore.versions = ["v3", "v2", "v1"]
    api_t.FakeCore.allow = True
    api_t.FakeCore.children = {}
    api_t.FakeCore.content = {}
    api_t.FakeCore.mime = "application/pdf"
    monkeypatch.setattr(api, "CoreClient", api_t.FakeCore)
    store, jobs = TokenStore(ttl_seconds=60), api_t.FakeJobs()
    app = build_app(Config(), token_store=store, registry=PluginRegistry([api_t.Stub()]),
                    permissions=PermissionGate(0), jobs=jobs)
    app.state.mime_resolver = lambda core: type("R", (), {
        "resolve": staticmethod(lambda uid: api_t.FakeCore.mime)})()
    c = TestClient(app, raise_server_exceptions=False)
    c.store, c.jobs, c.api_t = store, jobs, api_t
    yield c
    api_t.FakeCore.versions = ["v2", "v1"]


def _token(c, roles=("users",), tenant="default"):
    from difference_service.ldap_auth import Identity
    return c.store.issue(Identity(user="alice", roles=list(roles), tenant=tenant,
                                  authenticated=True))


def test_fuzz_diff_endpoint_answers_a_defined_status(api_client):
    from urllib.parse import quote
    c = api_client
    r = rng_for("diff_api")
    good = {"Authorization": f"Bearer {_token(c)}"}
    versions = c.api_t.FakeCore.versions
    for i in range(ITER):
        uid = r.choice(["F", any_string(r)[:2000] or "F", "%2e%2e", "..%2f..%2fetc"])
        q = {}
        for k in ("version", "base"):
            if r.random() < 0.7:
                q[k] = r.choice(versions + [any_string(r)[:2000], ""])
        allow = r.random() < 0.85
        c.api_t.FakeCore.allow = allow
        hdr = dict(good)
        roll = r.random()
        if roll < 0.1:
            hdr = {"Authorization": r.choice(["", "Bearer", "Bearer " + any_string(r)[:500],
                                              "Basic \x00", "Bearer " + "A" * 10_000])}
        elif roll < 0.15:
            hdr["X-Tenant"] = any_string(r)[:200] or "x"
        # Encoded by hand so lone surrogates reach the server as invalid UTF-8
        # (%ED%A0%80) instead of failing inside the client.
        enc = lambda v: quote(v.encode("utf-8", "surrogatepass"), safe="")
        path = "/files/" + enc(uid) + "/diff"
        if q:
            path += "?" + "&".join(f"{k}={enc(v)}" for k, v in q.items())
        resp = c.get(path, headers={k: v.encode("utf-8", "surrogatepass")
                                              for k, v in hdr.items()})
        where = ctx("diff_api", i, path[:120], q, hdr.keys(), resp.status_code, resp.text[:200])
        # The tenant name rule (decision 1): an X-Tenant that is not a tenant name
        # is a 400 before anything else, and only then. The server sees the
        # header's bytes as latin-1.
        sent = hdr.get("X-Tenant", "").encode("utf-8", "surrogatepass").decode("latin-1")
        sent = sent.strip(" \t")
        bad_tenant = bool(sent) and sent.lower() not in {"www", "api", "localhost", "login"} \
            and not _tenant_oracle(sent)
        if bad_tenant:
            # (or the routing 404 for a path no handler matched: routing runs first)
            assert resp.json() == ({"detail": "invalid X-Tenant"} if resp.status_code == 400
                                   else {"detail": "Not Found"}), where
            continue
        assert resp.status_code in (200, 202, 401, 403, 404, 422), where
        if resp.status_code in (200, 202) and resp.json().get("status") in ("pending", "ready"):
            # Whatever was asked, a served pair is old -> new in core order.
            body = resp.json()
            assert allow, where
            assert versions.index(body["base_version"]) > \
                versions.index(body["target_version"]), where
        if not allow and resp.status_code != 401:
            # A denied caller learns nothing more than 403 — except a path the
            # router never matched (an encoded '/' in the uid), which is a 404
            # from routing before any handler runs.
            assert resp.status_code == 403 or (
                resp.status_code == 404 and resp.json() == {"detail": "Not Found"}), where


def _deep(n):
    return "[" * n + "]" * n


def test_fuzz_reconcile_body_never_500s_and_never_lets_a_reader_sweep(api_client):
    c = api_client
    r = rng_for("reconcile_api")
    admin = {"Authorization": f"Bearer {_token(c, roles=('administrators',))}",
             "Content-Type": "application/json"}
    reader = {"Authorization": f"Bearer {_token(c)}", "Content-Type": "application/json"}
    bodies = [
        lambda: json.dumps({"max_files": r.choice([0, 1, 10, -1, 2 ** 63, 2 ** 64, None,
                                                   "abc", [], {}, True, 1.5])}),
        lambda: "NaN", lambda: '{"max_files": NaN}', lambda: '{"max_files": Infinity}',
        lambda: "", lambda: "null", lambda: "[1,2]", lambda: '"str"',
        lambda: _deep(r.choice([10, 500, 1000, 5000, 100_000])),
        lambda: json.dumps({"k": "x" * 100_000}),
        lambda: '{"max_files": "\\ud800"}', lambda: b"\xff\xfe".decode("latin-1"),
        lambda: json.dumps({any_string(r)[:100]: any_string(r)[:100]}),
    ]
    for i in range(ITER):
        body = r.choice(bodies)()
        who = r.choice(["admin", "reader"])
        before = len(c.jobs.sweeps)
        resp = c.post("/diff/reconcile", content=body.encode("utf-8", "surrogatepass"),
                      headers=admin if who == "admin" else reader)
        where = ctx("reconcile_api", i, who, body[:120], resp.status_code, resp.text[:200])
        assert resp.status_code < 500, where
        if who == "reader":
            assert resp.status_code in (400, 403, 422), where
            assert len(c.jobs.sweeps) == before, where
        else:
            assert resp.status_code in (202, 400, 422), where


# ── decision 1 (2026-12-30): the tenant name rule ────────────────────────────

_TN_ALLOWED = "abcdefghijklmnopqrstuvwxyz0123456789_"
_TN_ALPHABET = "abcXYZ019_-.,= +\\\x00\n\téKİаK*()"


def _tenant_oracle(value) -> bool:
    """Decision 1, written independently of tenant_access.valid_tenant_name."""
    return (isinstance(value, str) and value != "" and value.isascii()
            and all(c in _TN_ALLOWED for c in value.lower()))


def _tenant_value(r):
    if r.random() < 0.5:
        return "".join(r.choice(_TN_ALPHABET) for _ in range(r.randint(0, 12)))
    return r.choice([
        any_string(r), None, [], ["a"], {}, b"acme", 1.5, True, 0, -1, 2**63, 2**64,
        "acme\n", "a,ou=x", "Kcme", "A_B", "a" * 5000, "\ud800", "ѕуѕtеm"])


def test_fuzz_valid_tenant_name_matches_the_oracle():
    from difference_service.tenant_access import valid_tenant_name
    r = rng_for("valid_tenant_name")
    for i in range(ITER):
        v = _tenant_value(r)
        assert valid_tenant_name(v) == (v.lower() if _tenant_oracle(v) else ""), \
            ctx("valid_tenant_name", i, v)


def test_fuzz_extract_tenant_never_passes_an_unusable_name_through(monkeypatch):
    from difference_service import http_auth
    monkeypatch.delenv("LOGIN_SUBDOMAIN", raising=False)
    r = rng_for("extract_tenant_rule")
    for i in range(ITER):
        v = _tenant_value(r)
        s = v if isinstance(v, str) else repr(v)
        headers = {"x-tenant": s} if r.random() < 0.5 else {}
        host = r.choice([f"{s}.example.com", f"{s}-drive.example.com", "x.y.z", s])
        out = http_auth.extract_tenant(headers, host, "default")
        c = ctx("extract_tenant_rule", i, headers, host)
        assert out in ("", "default") or (_tenant_oracle(out) and out == out.lower()), c
        explicit = s.strip(" \t")
        if headers and explicit and explicit.lower() not in {"www", "api", "localhost", "login"}:
            assert out == (explicit.lower() if _tenant_oracle(explicit) else ""), c
