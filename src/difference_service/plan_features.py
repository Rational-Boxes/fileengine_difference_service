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

"""Plan features per tenant — the AEC (Project plan) fence.

COPIED VERBATIM into bcf_services and difference_service; keep them identical.

The management console writes ``public.tenants.features`` (a ``text[]`` in the
core database): ``{aec}`` for a tenant on the Project plan. The services that
provide AEC coordination features read it and refuse a tenant that does not have
it — the BCF issue hub and BCF REST API, and 3D model comparison. Viewing, markup
and PDF comparison are never fenced: a firm on the Team plan that receives a
drawing must not meet a paywall.

ENFORCEMENT IS A DEPLOYMENT SETTING, off by default
(``FILEENGINE_FEATURE_GATING``). These features are part of the AGPL product; the
fence is a pricing line of the hosted service, which turns it on. A self-hosted
deployment that never sets it gets every feature, and never queries the column.

How each answer is reached, under enforcement:

  * the tenant's row has ``aec``           -> allowed
  * the row exists without it, or no row   -> refused (a tenant the core
                                              auto-registered starts on Team)
  * the column does not exist              -> allowed, logged once: the console
                                              that introduces it has not run, and
                                              before it every tenant had everything
  * the database cannot be read            -> the last answer for that tenant if
                                              there is one, else ``GateUnavailable``
                                              (a 503 — never a "not in your plan",
                                              which would tell a paying customer
                                              something false)

Answers are cached per tenant for ``ttl`` seconds (default 60), refusals included,
so the console's change takes effect within about a minute without a restart.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Callable, Dict, Optional, Tuple

log = logging.getLogger(__name__)

#: The AEC coordination features. Must equal the console's
#: ``admin_master_control.registry.AEC``.
AEC = "aec"

#: Turns enforcement on. Anything but a clear "on" leaves it off.
GATING_ENV = "FILEENGINE_FEATURE_GATING"

#: The error code a refused request carries, so a client can tell "not in your
#: plan" from "not allowed to you" — the SPA hides the feature on the first and
#: shows a permission error on the second.
NOT_IN_PLAN = "feature_not_in_plan"


def gating_enabled(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return str(env.get(GATING_ENV, "")).strip().lower() in ("1", "true", "yes", "on")


class GateUnavailable(RuntimeError):
    """The registry could not be read and there is no earlier answer to fall back on."""


class ColumnMissing(Exception):
    """``public.tenants.features`` does not exist yet."""


#: A reader returns the tenant's features (empty when it has no row) or raises
#: ColumnMissing / any other exception for "could not read".
Reader = Callable[[str], Tuple[str, ...]]


def postgres_reader(dsn: str, connect_timeout: int = 3) -> Reader:
    """Read ``public.tenants.features`` with a short-lived connection.

    A connection per lookup is fine: lookups are cached per tenant, so this runs
    about once a minute per active tenant.
    """

    def read(tenant: str) -> Tuple[str, ...]:
        import psycopg

        try:
            with psycopg.connect(dsn, connect_timeout=connect_timeout,
                                 autocommit=True) as conn, conn.cursor() as cur:
                cur.execute("SELECT features FROM public.tenants WHERE tenant_id = %s",
                            (tenant,))
                row = cur.fetchone()
        except psycopg.errors.UndefinedColumn as e:
            raise ColumnMissing(str(e)) from e
        return tuple(row[0] or ()) if row else ()

    return read


def dsn_from_parts(host: str, port, database: str, user: str, password: str) -> str:
    parts = [f"host={host}", f"port={port}", f"dbname={database}"]
    if user:
        parts.append(f"user={user}")
    if password:
        parts.append(f"password={password}")
    return " ".join(parts)


class FeatureGate:
    """Does tenant T have feature F? See the module docstring for every answer."""

    def __init__(self, *, enforce: bool, reader: Optional[Reader] = None,
                 ttl: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        if enforce and reader is None:
            raise ValueError("an enforcing gate needs a reader")
        self.enforce = enforce
        self._reader = reader
        self._ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()
        # tenant -> (features, fetched_at)
        self._cache: Dict[str, Tuple[Tuple[str, ...], float]] = {}
        self._column_missing_logged = False

    def features(self, tenant: str) -> Optional[Tuple[str, ...]]:
        """The tenant's features, or None when the gate does not apply (enforcement
        off, or the column not introduced yet) — None means "everything"."""
        if not self.enforce:
            return None
        now = self._clock()
        with self._lock:
            hit = self._cache.get(tenant)
        if hit is not None and now - hit[1] < self._ttl:
            return hit[0]
        try:
            got = tuple(self._reader(tenant))  # type: ignore[misc]
        except ColumnMissing:
            if not self._column_missing_logged:
                log.warning("plan gating is on but public.tenants.features does not exist "
                            "— the management console has not introduced it yet; every "
                            "tenant keeps every feature until it does")
                self._column_missing_logged = True
            return None
        except Exception as e:  # noqa: BLE001
            if hit is not None:
                log.warning("plan features for %s unreadable (%s); using the answer "
                            "from %.0fs ago", tenant, e, now - hit[1])
                return hit[0]
            raise GateUnavailable(f"could not read the plan for tenant {tenant}: {e}") from e
        with self._lock:
            self._cache[tenant] = (got, now)
        return got

    def allows(self, tenant: str, feature: str) -> bool:
        have = self.features(tenant)
        return have is None or feature in have

    def refusal(self, feature: str = AEC) -> dict:
        """The body of a refusal, the same from every service."""
        return {
            "error": NOT_IN_PLAN,
            "feature": feature,
            "message": ("BCF and 3D model comparison are part of the Project (AEC) plan, "
                        "which this workspace is not on."
                        if feature == AEC else
                        f"{feature} is not part of this workspace's plan."),
        }


def from_env(dsn: str, environ=None) -> FeatureGate:
    """The gate this deployment runs: enforcing only when FILEENGINE_FEATURE_GATING
    is on, and then reading the core database at ``dsn``."""
    if gating_enabled(environ):
        log.info("plan gating ON: AEC features follow public.tenants.features")
        return FeatureGate(enforce=True, reader=postgres_reader(dsn))
    return FeatureGate(enforce=False)
