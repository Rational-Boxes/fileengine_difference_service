"""Tests added by the hardening pass to kill surviving mutants and pin a defect.

Each block names the mutation (src/tests/mutation/run_mutations.py) or the gap it
closes; see TESTING_REPORT.md.
"""
import json

import pytest

from difference_service.manifest import Manifest
from difference_service.pipeline import DiffPipeline, Outcome
from difference_service.plan_features import (AEC, ColumnMissing, FeatureGate,
                                              GateUnavailable, gating_enabled)
from difference_service.plugins import PluginRegistry

from . import test_diff_api as api_t
from . import test_pipeline as pipe_t


# ------------------------------------------------------ plan gate (M-PF*)
class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _reader(answers):
    calls = []

    def read(tenant):
        calls.append(tenant)
        v = answers[tenant]
        if isinstance(v, BaseException):
            raise v
        return v
    return read, calls


def test_plan_answers_are_cached_for_the_ttl_then_reread():
    clock = Clock()
    answers = {"t": (AEC,)}
    read, calls = _reader(answers)
    gate = FeatureGate(enforce=True, reader=read, ttl=60, clock=clock)
    assert gate.allows("t", AEC)
    answers["t"] = ()                      # the console moves t to Team
    clock.t += 59
    assert gate.allows("t", AEC), "still inside the TTL: the cached answer"
    assert len(calls) == 1
    clock.t += 2
    assert not gate.allows("t", AEC), "past the TTL the change takes effect"
    assert len(calls) == 2


def test_a_missing_column_allows_everything():
    read, _ = _reader({"t": ColumnMissing("no column")})
    gate = FeatureGate(enforce=True, reader=read)
    assert gate.features("t") is None
    assert gate.allows("t", AEC)


def test_an_outage_falls_back_to_the_last_answer_then_to_unavailable():
    clock = Clock()
    answers = {"t": (), "u": RuntimeError("db down")}
    read, _ = _reader(answers)
    gate = FeatureGate(enforce=True, reader=read, ttl=1, clock=clock)
    assert not gate.allows("t", AEC)
    answers["t"] = RuntimeError("db down")
    clock.t += 5
    assert not gate.allows("t", AEC), "the last real answer, not a guess either way"
    with pytest.raises(GateUnavailable):
        gate.allows("u", AEC)              # no earlier answer: unavailable, not "no"


def test_an_enforcing_gate_needs_a_reader():
    with pytest.raises(ValueError):
        FeatureGate(enforce=True)


@pytest.mark.parametrize("value,on", [("1", True), ("TRUE", True), (" on ", True),
                                      ("yes", True), ("0", False), ("off", False),
                                      ("", False), ("enabled", False)])
def test_gating_env_values(value, on):
    assert gating_enabled({"FILEENGINE_FEATURE_GATING": value}) is on


def test_the_refusal_names_the_feature():
    body = FeatureGate(enforce=False).refusal(AEC)
    assert body["error"] == "feature_not_in_plan" and body["feature"] == AEC


# --------------------------------------------- manifest canonical bytes (M-MAN3)
def test_manifest_bytes_are_canonical_whatever_the_unit_key_order():
    a = Manifest(file_uid="F", base_version="v1", target_version="v2", plugin="pdf",
                 plugin_version=1, units=[{"index": 0, "mode": "vector", "kind": "page"}])
    b = Manifest(file_uid="F", base_version="v1", target_version="v2", plugin="pdf",
                 plugin_version=1, units=[{"kind": "page", "mode": "vector", "index": 0}])
    assert a.to_bytes() == b.to_bytes()
    assert a.to_bytes() == json.dumps(json.loads(a.to_bytes()), sort_keys=True,
                                      separators=(",", ":")).encode()


# ------------------------------------------------- source-size cap (M-PIPE2)
def _capped(cap, payloads):
    class Cap(pipe_t.Config):
        max_source_bytes = cap

    core, plugin = pipe_t.FakeCore(payloads=payloads), pipe_t.Recorder()
    pipe = DiffPipeline(Cap(), PluginRegistry([plugin]), core)
    pipe.mime.resolve = lambda uid: "text/plain"
    return pipe, plugin


def test_a_side_exactly_at_the_cap_is_diffed():
    pipe, plugin = _capped(3, {"v2": b"new", "v1": b"old"})
    assert pipe.run("F").outcome == Outcome.COMPUTED and plugin.calls == 1


def test_an_oversized_base_alone_degrades():
    pipe, plugin = _capped(3, {"v2": b"new", "v1": b"older"})
    assert pipe.run("F").outcome == Outcome.TOO_LARGE and plugin.calls == 0


# -------------------------------------- pruning keeps the current result (M-PIPE1)
def test_pruning_never_removes_the_result_just_written():
    core, plugin = pipe_t.FakeCore(), pipe_t.Recorder()
    pipe_t._pipe(core, plugin).run("F")
    plugin.version = 2
    report = pipe_t._pipe(core, plugin).run("F")
    assert report.outcome == Outcome.COMPUTED
    again = pipe_t._pipe(core, plugin).run("F")
    assert again.outcome == Outcome.CACHED, "the v2 result must survive its own prune"


# ---------------------------------------------------- reconcile admin gate (M-API3)
@pytest.fixture
def client(monkeypatch):
    """The same app test_diff_api builds (its fixtures are module-local)."""
    import difference_service.api as api
    from fastapi.testclient import TestClient
    from difference_service.app import build_app
    from difference_service.config import Config
    from difference_service.permissions import PermissionGate
    from difference_service.token_store import TokenStore

    api_t.FakeCore.versions = ["v2", "v1"]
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
    c = TestClient(app)
    c.token_store, c.jobs = store, jobs
    return c


def test_tenant_admin_role_also_starts_a_sweep(client):
    r = client.post("/diff/reconcile", json={},
                    headers=api_t._auth(client, roles=("tenant_admin",)))
    assert r.status_code == 202 and client.jobs.sweeps


# ----------------------- formerly pinned product defects (fix/hardening-findings)
@pytest.mark.parametrize("bad", ["abc", -5, True, [1], 1.5, 10_000_001, 2 ** 64])
def test_reconcile_rejects_a_malformed_max_files(client, bad):
    r = client.post("/diff/reconcile", json={"max_files": bad},
                    headers=api_t._auth(client, roles=("administrators",)))
    assert r.status_code == 422
    assert client.jobs.sweeps == []


@pytest.mark.parametrize("path,body", [("/auth/token", "NaN"), ("/auth/token", "-Infinity"),
                                       ("/auth/token", "[" * 1000 + "]" * 1000),
                                       ("/diff/reconcile", "NaN")])
def test_a_non_finite_json_body_is_a_clean_4xx(client, path, body):
    from fastapi.testclient import TestClient
    c = TestClient(client.app, raise_server_exceptions=False)
    r = c.post(path, content=body, headers={
        "Content-Type": "application/json",
        **api_t._auth(client, roles=("administrators",))})
    assert 400 <= r.status_code < 500, (r.status_code, r.text[:200])


@pytest.mark.parametrize("body", ['{"max_files": NaN}', '{"max_files": "\\ud800"}'])
def test_reconcile_unserialisable_max_files_is_rejected(client, body):
    from fastapi.testclient import TestClient
    c = TestClient(client.app, raise_server_exceptions=False)
    r = c.post("/diff/reconcile", content=body, headers={
        "Content-Type": "application/json", **api_t._auth(client, roles=("administrators",))})
    assert r.status_code == 422 and client.jobs.sweeps == []


@pytest.mark.parametrize("value,expected", [(None, None), (0, None), (1, 1),
                                            (10_000_000, 10_000_000)])
def test_reconcile_accepts_max_files_within_the_bound(client, value, expected):
    r = client.post("/diff/reconcile", json={"max_files": value},
                    headers=api_t._auth(client, roles=("administrators",)))
    assert r.status_code == 202 and r.json()["max_files"] == expected
    assert len(client.jobs.sweeps) == 1


def test_validation_422_keeps_the_detail_shape_without_echoing_input(client):
    from fastapi.testclient import TestClient
    c = TestClient(client.app, raise_server_exceptions=False)
    r = c.post("/auth/token", content='"secret-\\ud800-value"',
               headers={"Content-Type": "application/json"})
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail and all(set(e) == {"type", "loc", "msg"} for e in detail)
    assert "secret" not in r.text
