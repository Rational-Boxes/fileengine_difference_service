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

"""The AEC (Project plan) fence on 3D comparison.

3D model comparison is a Project-plan feature in the hosted service; PDF and text
comparison are in every plan. Enforced in the PIPELINE (so a Team tenant's model
uploads cost no compute, from events, on-demand jobs and reconcile alike) and in
the API (so a result computed while the tenant was on Project is not served after
it leaves). Only where FILEENGINE_FEATURE_GATING is on.
"""
from __future__ import annotations

import pathlib

import pytest
from fastapi.testclient import TestClient

from difference_service import plan_features as pf
from difference_service.app import build_app
from difference_service.config import Config as RealConfig
from difference_service.ldap_auth import Identity
from difference_service.permissions import PermissionGate
from difference_service.pipeline import AEC_PLUGINS, DiffPipeline, Outcome, plan_gate
from difference_service.plan_features import AEC, NOT_IN_PLAN, FeatureGate
from difference_service.plugins import DiffPlugin, DiffResult, PluginRegistry
from difference_service.plugins.base import DiffChild, DiffMode
from difference_service.token_store import TokenStore

from . import test_diff_api as api_t
from . import test_pipeline as pipe_t


def _gate(table):
    def read(tenant):
        v = table.get(tenant, ())
        if isinstance(v, Exception):
            raise v
        return v
    return FeatureGate(enforce=True, reader=read)


class Plugin(DiffPlugin):
    """Claims every type, under the name it is given."""

    def __init__(self, name):
        self.name = name
        self.version = 1
        self.calls = 0

    def supports(self, mime):
        return True

    def diff(self, base, target):
        self.calls += 1
        return DiffResult(children=[DiffChild(kind="page", index=0, data=b"<svg/>",
                                              mime="image/svg+xml", ext="svg",
                                              mode=DiffMode.VECTOR)])


def test_the_3d_plugin_is_the_fenced_one():
    from difference_service.plugins.three_d import ThreeDDiffPlugin  # noqa: F401
    import difference_service.plugins.three_d as td

    names = {getattr(c, "name", None) for c in vars(td).values() if isinstance(c, type)}
    assert AEC_PLUGINS & names == {"3d"}
    assert "pdf" not in AEC_PLUGINS and "passthrough-text" not in AEC_PLUGINS


def test_the_copy_in_bcf_services_is_identical():
    mine = pathlib.Path(pf.__file__)
    other = mine.resolve().parents[3] / "bcf_services/src/bcf_service/plan_features.py"
    if not other.exists():
        pytest.skip("bcf_services is not checked out beside this repo")
    assert other.read_text() == mine.read_text(), "plan_features.py is copied verbatim"


def test_gating_is_off_unless_the_deployment_turns_it_on(monkeypatch):
    monkeypatch.delenv(pf.GATING_ENV, raising=False)
    assert plan_gate(RealConfig()).enforce is False
    monkeypatch.setenv(pf.GATING_ENV, "on")
    assert plan_gate(RealConfig()).enforce is True


def test_one_gate_is_shared_by_every_pipeline_of_a_config():
    cfg = pipe_t.Config()
    assert plan_gate(cfg) is plan_gate(cfg)


# ── the pipeline ───────────────────────────────────────────────────────────

def _run(plugin_name, gate, tenant="default"):
    core, plugin = pipe_t.FakeCore(), Plugin(plugin_name)
    core.tenant = tenant
    p = DiffPipeline(pipe_t.Config(), PluginRegistry([plugin]), core, gate=gate)
    p.mime.resolve = lambda uid: "model/ifc"
    return p.run("F"), plugin, core


def test_a_team_tenants_model_is_not_compared_and_costs_nothing():
    report, plugin, core = _run("3d", _gate({"default": ()}))
    assert report.outcome == Outcome.NOT_IN_PLAN
    assert plugin.calls == 0 and core.mf.write_order == [], "no content read, nothing written"


def test_a_project_tenants_model_is_compared():
    report, plugin, _ = _run("3d", _gate({"default": (AEC,)}))
    assert report.outcome == Outcome.COMPUTED and plugin.calls == 1


def test_pdf_comparison_is_in_every_plan():
    report, plugin, _ = _run("pdf", _gate({"default": ()}))
    assert report.outcome == Outcome.COMPUTED and plugin.calls == 1


def test_the_plan_is_read_for_the_pipelines_own_tenant():
    gate = _gate({"proj": (AEC,), "team": ()})
    assert _run("3d", gate, tenant="proj")[0].outcome == Outcome.COMPUTED
    assert _run("3d", gate, tenant="team")[0].outcome == Outcome.NOT_IN_PLAN


def test_an_unreadable_plan_is_an_error_not_a_verdict():
    report, plugin, _ = _run("3d", _gate({"default": RuntimeError("db down")}))
    assert report.outcome == Outcome.ERROR and plugin.calls == 0


def test_without_gating_3d_is_compared_as_before():
    report, plugin, _ = _run("3d", FeatureGate(enforce=False))
    assert report.outcome == Outcome.COMPUTED and plugin.calls == 1


# ── the API ────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _reset_fake_core():
    # The API fakes keep state on the class; test_diff_api resets it with its own
    # autouse fixture, which does not reach this module.
    api_t.FakeCore.versions = ["v2", "v1"]
    api_t.FakeCore.allow = True
    api_t.FakeCore.children = {}
    api_t.FakeCore.content = {}
    yield


@pytest.fixture
def client_for(monkeypatch):
    import difference_service.api as api

    monkeypatch.setattr(api, "CoreClient", api_t.FakeCore)

    def make(plugin_name, gate):
        store = TokenStore(ttl_seconds=60)
        jobs = api_t.FakeJobs()
        app = build_app(RealConfig(), token_store=store,
                        registry=PluginRegistry([Plugin(plugin_name)]),
                        permissions=PermissionGate(0), jobs=jobs)
        app.state.feature_gate = gate
        app.state.mime_resolver = lambda core: type("R", (), {
            "resolve": staticmethod(lambda uid: "model/ifc")})()
        c = TestClient(app)
        c.token_store, c.jobs = store, jobs
        return c
    return make


def _diff(c):
    return c.get(f"/files/{api_t.ROOT}/diff", headers=api_t._auth(c))


def test_api_refuses_3d_for_a_team_tenant_without_queuing(client_for):
    c = client_for("3d", _gate({"default": ()}))
    r = _diff(c)
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["error"] == NOT_IN_PLAN and r.json()["detail"]["feature"] == AEC
    assert c.jobs.submitted == []


def test_api_refuses_a_3d_result_computed_before_the_tenant_left_project(client_for):
    api_t._store_manifest(plugin="3d")
    c = client_for("3d", _gate({"default": ()}))
    assert _diff(c).status_code == 403


def test_api_serves_3d_to_a_project_tenant(client_for):
    c = client_for("3d", _gate({"default": (AEC,)}))
    r = _diff(c)
    assert r.status_code == 202 and r.json()["status"] == "pending"


def test_api_serves_pdf_to_a_team_tenant(client_for):
    c = client_for("pdf", _gate({"default": ()}))
    assert _diff(c).status_code == 202


def test_api_an_unreadable_plan_is_503(client_for):
    c = client_for("3d", _gate({"default": RuntimeError("down")}))
    r = _diff(c)
    assert r.status_code == 503 and NOT_IN_PLAN not in r.text


def test_api_the_read_gate_still_comes_first(client_for):
    # A caller who cannot read the file learns nothing about the plan.
    api_t.FakeCore.allow = False
    c = client_for("3d", _gate({"default": ()}))
    r = _diff(c)
    assert r.status_code == 403 and NOT_IN_PLAN not in r.text


@pytest.mark.parametrize("table,expected", [
    ({"default": (AEC,)}, True),
    ({"default": ()}, False),
    ({"default": RuntimeError("down")}, None),
])
def test_whoami_reports_the_plan(client_for, table, expected):
    c = client_for("3d", _gate(table))
    body = c.get("/whoami", headers=api_t._auth(c)).json()
    assert body["plan"] == {"aec": expected}


def test_whoami_without_gating_reports_aec_on(client_for):
    c = client_for("3d", FeatureGate(enforce=False))
    assert c.get("/whoami", headers=api_t._auth(c)).json()["plan"] == {"aec": True}
