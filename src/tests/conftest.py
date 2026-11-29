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

"""Shared unit-test fixtures."""
import pytest


@pytest.fixture(autouse=True)
def _no_revocation_epoch(monkeypatch):
    """Unit tests must not read the S5 revocation epoch from a real Redis.

    Every bearer (this service's own tokens and bridge JWTs) now asks for
    ``auth:revoked_user:*``; against an unreachable (or password-protected) dev
    Redis that is "unknown", which fails closed. Only the epoch lookup is
    replaced (no suspension recorded); the jti path keeps its real behaviour,
    and tests that exercise the epoch install their own checker.
    """
    from difference_service import token_revocation as tr
    monkeypatch.setattr(tr, "_default",
                        tr.RevocationChecker.from_env(epoch_lookup=lambda key: tr.NO_EPOCH))
    yield
