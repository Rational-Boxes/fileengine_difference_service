# difference_service: testing report (branch `test/hardening-mutation-fuzz`)

Written 2026-12-30. The branch changes tests only. No product source under `src/difference_service/` was modified.

## Scope and how to run

```bash
python3 -m pytest -q                                 # hermetic default (-m 'not live and not slow')
python3 -m pytest -q -m slow                         # real-document end-to-end runs (~20 s)
DIFF_LIVE_PASSWORD='…' python3 -m pytest -m live     # needs the dev stack (core :50051 + LDAP :1389)
python3 src/tests/mutation/run_mutations.py          # mutation harness (all 23 mutants, ~40 s)
python3 src/tests/mutation/run_mutations.py --list   # list them; pass ids to run a subset
FUZZ_ITERATIONS=1500 FUZZ_SEED=7 python3 -m pytest -q src/tests/test_fuzz.py
```

- **Fuzz settings.** `FUZZ_ITERATIONS` defaults to 200 per target (the harness uses 100). `FUZZ_SEED` defaults to 20261230. Every failure message prints the seed and the iteration number.
- **Harness guards.** The harness refuses to start if any target file has uncommitted changes. It also refuses if a snippet does not occur exactly once, or if the unmutated suite is not green.
- **One mutant at a time.** Original bytes are restored in `finally`. The harness runs pytest with `PYTHONDONTWRITEBYTECODE=1`, because two same-size mutants written in the same second would otherwise reuse each other's `.pyc` files. That happened during this work: M-MAN4 briefly "survived" while actually running M-MAN3's code.

## Baseline vs after

| run | before | after |
|---|---|---|
| default `pytest` | 512 passed, 41 deselected | **569 passed, 11 xfailed (strict)**, 41 deselected |
| `-m slow` | 2 passed | 2 passed |
| `-m live` | 39 skipped | 39 skipped (not run) |

**Not run: the 39 live tests** in `test_live*.py`. They need `DIFF_LIVE_PASSWORD` plus a running core and LDAP. The dev stack is stopped, and the :5434, :1389 and :6379 infra ports were not listening during this work. Their skip reason ("set DIFF_LIVE_PASSWORD…") is accurate, because the password is the first gate. With a password but LDAP down, though, `test_live_m1..m4` report "live LDAP bind failed", which cannot tell a down directory from a wrong password (see the recommendations).

## Short-circuit findings

| file:line | problem | fix |
|---|---|---|
| `src/tests/test_fixtures.py:97` (`test_pdf_xref_offsets_point_at_their_objects`) | The assertion sits inside a loop that `break`s on the first blank line. An xref table the split misreads would check zero objects and pass. | Count the objects checked and assert that the count equals the xref's declared size minus 1 (and is at least 3). Verified that it fails when the loop sees no entries. |
| `src/tests/test_fixtures.py:81` | Loops over `pdf.REAL_DOCUMENTS`. Vacuous if the tuple were empty. | Assert that it is non-empty. |
| `src/tests/test_pdf_plugin.py:93` (`test_no_outlines_degrades…`) | `all(...)` over `result.children` is true when there are no pages. | Assert `result.children` first. Verified that it fails with an empty result. |
| `src/tests/test_pdf_plugin.py:241` (`test_children_are_svg_renditions`) | The loop body never runs if there are no children. | Assert that children exist. |
| `src/tests/test_consumer.py:140` (`test_the_seen_window_is_bounded`) | `len(_seen) <= 4096` passes when dedupe records nothing at all. | Assert `0 < len <= 4096`, that all 5000 events ran, and that the newest id is still deduplicated. Verified: killed by a mutant that stops recording ids. |
| `src/tests/test_plan_features.py:82` (`test_the_copy_in_bcf_services_is_identical`) | Not a short circuit, but it compares the file TEXT with the bcf copy, so it "kills" every plan-gate mutant regardless of behaviour. Without it, the TTL and missing-column mutants survived. | The harness deselects it for plan-gate mutants. Behavioural tests were added (below). |

The rest of the suite (no-assert tests, try/except swallowing, skip gates, self-comparisons, stubs returning the asserted value) was reviewed with an AST pass plus a manual read of the API, pipeline, permission, plan, version and manifest tests. Nothing else was found.

## Mutation results (final run: 23/23 killed)

| id | file | mutation | killing test(s) | result |
|---|---|---|---|---|
| M-VER1 | versions.py | `base_idx <= target_idx` → `<` | test_versions, fuzz resolve_pair | killed |
| M-VER2 | versions.py | `>= len(versions)` → `>` | test_versions | killed |
| M-VER3 | versions.py | default target = oldest | test_versions | killed |
| M-MAN1 | manifest.py | plugin_version dropped from the key | test_manifest | killed |
| M-MAN2 | manifest.py | `is_complete` `all` → `any` | test_manifest, fuzz is_complete | killed |
| M-MAN3 | manifest.py | `sort_keys=False` | **test_hardening_gaps (new)** | killed (survived before) |
| M-MAN4 | manifest.py | `is_stale` `or` → `and` | test_manifest | killed |
| M-MIME1 | mime.py | strict resolver returns octet-stream | test_hardening_mime, fuzz resolvers | killed |
| M-MIME2 | mime.py | dispatch loses the name fallback | **test_hardening_mime (new)** | killed (survived before) |
| M-MIME3 | mime.py | IFC marker `and` → `or` | **test_hardening_mime (new)** | killed (survived before) |
| M-MIME4 | mime.py | empty whitelist matches nothing | **test_hardening_mime, fuzz mime_matches (new)** | killed (survived before) |
| M-PERM1 | permissions.py | READ gate fails open on error | test_permissions, test_diff_api | killed |
| M-PERM2 | permissions.py | cache key drops the user | test_permissions | killed |
| M-TEN1 | http_auth.py | X-Tenant may re-scope a token | test_app | killed |
| M-API1 | api.py | `_require_read` removed | test_diff_api | killed |
| M-API2 | api.py | AEC fence on the wrong plugins | test_plan_features | killed |
| M-API3 | api.py | reconcile admin check → any role | test_diff_api, fuzz reconcile | killed |
| M-PF1 | plan_features.py | gate inverted | test_plan_features (copy test deselected) | killed |
| M-PF2 | plan_features.py | TTL ignored (cached forever) | **test_hardening_gaps (new)** | killed (survived before) |
| M-PF3 | plan_features.py | missing column → unavailable | **test_hardening_gaps (new)** | killed (survived before) |
| M-PIPE1 | pipeline.py | prune `range(v+1)` deletes the current result | test_pipeline, test_hardening_gaps | killed |
| M-PIPE2 | pipeline.py | size cap `>` → `>=` | **test_hardening_gaps (new)** | killed (survived before) |
| M-CON1 | consumer.py | event dedupe removed | test_consumer | killed |

Seven mutants survived against the pre-existing tests. Each is now killed by one of these additions:

- **`test_hardening_mime.py`** gives `mime.py` direct tests for the first time. The module previously had none: the API and pipeline tests stub the resolver out.
- **`test_hardening_gaps.py`** adds:
  - plan-gate TTL, missing column, outage fallback, env values and refusal body;
  - canonical manifest bytes;
  - the cap boundary at exactly the cap, plus a base that alone is oversized;
  - pruning keeps the result it just wrote;
  - `tenant_admin` can start a sweep.

## Fuzz targets (`src/tests/test_fuzz.py`)

All targets ran at 200 iterations, and at 1500 iterations with seeds 1, 2 and 3. All passed.

| target | property | out-of-range classes |
|---|---|---|
| `detect()` | Always a `type/sub` string. A `%PDF-` prefix wins over any name. Empty data and name give octet-stream. Only a lone-surrogate name may raise `UnicodeError`. | empty, 5000 NULs, invalid UTF-8, 100–200 KB blobs, signature plus junk, broken ZIP, 100k-char, traversal, `%2e%2e`, homoglyph and RTL names, `2**63`, `2**64`, NaN strings |
| `mime_matches()` | Agrees with an independent oracle. | None and `""` patterns, `*/*`, upper-case and params, hostile strings |
| `MimeResolver` / `DispatchMimeResolver` | Never raise. Cache the answer (one read). The strict resolver never reads the name and never answers octet-stream. A read error gives `None`. | `read_prefix` returns None, str, int, list, bytearray, memoryview or raises; `stat` raises; name is None or int |
| `resolve_pair()` | Matches a newest-first oracle. `back` indices address the named versions. The base is strictly older. | 0, 1, 2…200 versions; target and base `""`, None, 0, -1, `2**64`, junk, NUL, 100k, surrogates |
| `pair_key` / `child_name` | 32 lowercase hex, deterministic, fixed prefix. Surrogates raise `UnicodeEncodeError` (the documented boundary). | version -1, 0, `2**63`, `2**64`; index 1000 and 10**6 |
| Manifest round trip | `from_bytes(to_bytes(m))` equals `m`, byte-identical. | plugin_version up to `2**40`, unicode fields |
| `read_manifest` on corrupt bytes | Returns `None` or a `Manifest`, never raises (corrupt means pending). | empty, truncated, invalid UTF-8, 50k-deep lists, 5000-deep objects, null, `1e999`, NaN, wrong field types, `2**64`, 100k fields, NUL |
| `is_complete` | Equals set inclusion. | None present, "", NUL, 10k names |
| `GET /files/{uid}/diff` | Only statuses 200, 202, 401, 403, 404 or 422. A denied caller gets 403 (or a routing 404). A served pair is old → new. | traversal and encoded `/`, invalid UTF-8 via `%ED%A0%80`, 2000-char uid and version, garbage Bearer and Basic headers, 10k token, hostile X-Tenant |
| `POST /diff/reconcile` | Never a 5xx except the pinned classes, which are counted rather than hidden. A reader never starts a sweep. | max_files -1, 0, `2**63`, `2**64`, None, "abc", list, dict, bool, 1.5, NaN, Infinity; non-dict bodies; 10, 500, 1000, 5000 and 100000-deep nesting; 100k string; `\ud800`; latin-1 bytes |

## Product bugs found (pinned as strict xfail, none fixed)

1. **`POST /diff/reconcile` does not validate `max_files`** (`api.py:304`). A string, negative, bool or list is accepted with 202 "started". The background sweep then crashes (`int >= str`) or truncates after one file. Pinned in `test_hardening_gaps.py::test_reconcile_rejects_a_malformed_max_files` (4 cases).
2. **Validation-error echo returns 500 on unserialisable input.** A JSON body that parses to NaN or ±Infinity, or a list nested about 1000 deep, makes the 422 response echo the input. Encoding that fails with `ValueError` or `RecursionError`, so the caller gets a 500. This is reachable **unauthenticated** on `POST /auth/token`. Pinned in `::test_a_non_finite_json_body_is_a_clean_4xx` (4 cases).
3. **An admin's `{"max_files": NaN}` or a lone-surrogate string returns 500**, because it is echoed in the 202 body. This happens after the sweep was already queued. Pinned in `::test_reconcile_unserialisable_max_files_is_rejected` (2 cases).
4. **Latent, low severity: `pair_key` joins fields with `|` without escaping.** As a result, `("a|b","c")` and `("a","b|c")` share one cache key. It is not reachable with core-generated uids and version ids. Pinned in `test_fuzz.py::test_pair_key_fields_cannot_bleed_into_each_other`.

## Remaining gaps and recommendations

- **Live suites were not run** (stack down). `test_live_m1..m4` should probe LDAP reachability separately, as `test_live.py` does, so that "bind failed" is not reported for a stopped directory.
- **`test_the_copy_in_bcf_services_is_identical`** keeps the two `plan_features.py` copies in step, but it is not a behavioural test. Mutation runs must keep deselecting it.
- **Not covered by the mutation set:** the PDF, 3D and XKT matching algorithms. Those have rich fixture tests but are large and heuristic, so a curated mutant set would mostly produce equivalent mutants.
- **`DispatchMimeResolver` returns `None`** (meaning "unsupported") when `read_prefix` raises, even though a name is available. This is defensible, since a transient error is retried, but it is untested intent. It is now pinned by `test_dispatch_resolver_read_failure_is_none_and_cached`.

## Resolved (fix/hardening-findings)

| bug | fix |
|---|---|
| 1. `max_files` unvalidated | `api.py` `diff_reconcile`: anything but `null` or a plain `int` in 0..`MAX_RECONCILE_FILES` (10,000,000) is a 422 before the sweep is queued. Bools, floats (NaN/±Infinity included), strings and lists are refused. 0 or `null` still means "use `DIFF_RECONCILE_MAX_FILES`". |
| 2. Validation echo 500 (incl. unauthenticated `/auth/token`) | `app.py`: an app-level `RequestValidationError` handler keeps FastAPI's `{"detail": [...]}` shape but returns only `type`/`loc`/`msg` (bounded, surrogate-escaped). It never returns `input`/`ctx`. Over-deep bodies that the parser refuses were already 4xx. |
| 3. NaN / lone-surrogate `max_files` 500 after queueing | Covered by fix 1: rejected with 422, nothing queued, nothing echoed. |
| 4. `pair_key` field bleed | `manifest.py`: each field is escaped (`\` → `\\`, `\|` → `\\|`) before the `\|` join. A field with neither character hashes exactly as before (pinned by `test_pair_key_is_unchanged_for_ids_without_separators`), so stored diffs keep their keys. |

All 11 strict xfails are now ordinary passing tests. The fuzz reconcile target no longer tolerates any 500. New tests cover the accepted `max_files` range and check that a 422 does not echo the input. New mutants (all killed): M-API4 (validation removed), M-API5 (upper bound removed), M-APP1 (handler removed), M-APP2 (handler echoes input), M-MAN5 (no escaping), M-MAN6 (escape character not escaped). M-MAN1 was re-anchored on the new join.

### After the fixes

| run | result |
|---|---|
| default `pytest` | **589 passed**, 0 xfailed, 41 deselected |
| `-m slow` | 2 passed |
| fuzz | 13 passed at default; 13 passed at `FUZZ_ITERATIONS=1000` with seeds 7 and 42 |
| mutation harness | **29/29 killed** |
| `-m live` with dev LDAP up, core :50051 stopped (`DIFF_LIVE_PASSWORD` = the dev test user) | **6 passed, 1 failed, 32 skipped**. The 32 skips are "core gRPC not reachable"; the FileEngine services were deliberately not started. |

**Live failure (pre-existing, now resolved):** `test_live.py::test_the_dev_admin_user_resolves_to_system_admin` asserted that `testuser@rationalboxes.com` holds `system_admin`, a stale expectation since H2. Resolved below.

### Decision 1: the tenant name rule, and the live role test (2026-12-30)

| change | fix |
|---|---|
| shared rule | `src/difference_service/tenant_access.py`: `TENANT_NAME` + `valid_tenant_name` (fullmatch `[a-z0-9_]+` after lower-casing; ASCII only, since `str.lower` folds KELVIN SIGN onto `k`). Byte-identical in every Python door's copy. |
| `X-Tenant` | `http_auth.py` `extract_tenant`: only HTTP whitespace (space/tab) is trimmed; an unusable non-reserved value gives `""`, never the raw value and never the Host's tenant. It used to be passed through verbatim. Reserved names keep their handling. |
| request fail-closed | `deps.py` `identity`: `""` is a 400 `invalid X-Tenant` before any credential is resolved. |
| Host label | `http_auth.py`: an unusable label (after the `-` split and lower-casing) is no tenant, i.e. the configured default. |
| live role test | `src/tests/test_live.py`: renamed to `test_the_dev_admin_user_resolves_to_tenant_admin_not_system_admin`; it asserts `administrators` and `tenant_admin` are held and `system_admin` is NOT (since H2 `administrators` maps only to `tenant_admin`). The stale `system_admin` remark in the fail-closed test's docstring was corrected too. |

This service keeps no per-tenant schema (diffs live in the core as renditions), so there is no schema-name conversion to change. Event tenants come from the core's stream, not a request, and are unchanged.

Tests: `src/tests/test_tenant_name_rule.py` (45 cases, incl. the 400 before credentials); two new fuzz targets against an independent oracle (`test_fuzz_valid_tenant_name_matches_the_oracle`, `test_fuzz_extract_tenant_never_passes_an_unusable_name_through`), and `test_fuzz_diff_endpoint_answers_a_defined_status` now expects 400 exactly when the fuzzed `X-Tenant` is unusable. New mutants M-TN1 to M-TN5: **34/34 killed**.

| run | result |
|---|---|
| default `pytest` | **636 passed**, 41 deselected |
| `-m slow` | 2 passed |
| fuzz | 15 passed at default; 15 passed at `FUZZ_ITERATIONS=1000` with seeds 7 and 42 |
| `-m live` (dev LDAP up, core :50051 stopped) | **7 passed, 0 failed, 32 skipped** ("core gRPC not reachable"). The renamed role test ran against dev LDAP and passed. |

## Decisions needed

None.

## Still open

- 32 live tests need a running core (:50051) and were not run.
- The rest of "Remaining gaps and recommendations" above is unchanged.

## Deploy notes

- `POST /diff/reconcile` now returns 422 for a `max_files` that is not an integer from 0 to 10,000,000. Before, such values were accepted. Callers that send a string or float (e.g. `"100"`) must send an integer. `DIFF_RECONCILE_MAX_FILES` (env) is not validated by this change.
- 422 bodies no longer contain `input`/`ctx`. The `detail` list shape is unchanged.
- The `pair_key` change does not re-key existing diffs, because core-generated ids contain no `|` or `\`.
- Tenant name rule (decision 1): a request whose `X-Tenant` is not `[a-z0-9_]+` (after lower-casing) now gets 400 `invalid X-Tenant`; it used to be used verbatim. A case variant (`ACME`) now acts as `acme`. A Host label that is not a tenant name now resolves to the default tenant (`FILEENGINE_DIFF_TENANT` / the configured `tenant`).

## Follow-up (2026-12-30): Host label validated before lower-casing

Aligned with discussion_threaded_communication so every door behaves identically.
`http_auth.extract_tenant` lower-cased the first Host label and THEN applied the
tenant-name rule; `str.lower` folds some non-ASCII letters onto ASCII (KELVIN
SIGN U+212A becomes `k`), so a label `\u212acme` resolved to tenant `kcme`. The
raw label segment is now validated (`valid_tenant_name(raw)`, which refuses
non-ASCII) and only the reserved-label check uses the lower-cased form. A real
HTTP Host header is latin-1 decoded, so U+212A cannot arrive as that character
over the wire; the fix makes the function correct for every caller anyway.

Tests (`test_tenant_name_rule.py`): KELVIN SIGN, fullwidth, dotted capital I, long
s, sharp s and accented labels (plain and `-iface`) are the default, not a
tenant; a seeded fuzz over labels mixing ASCII with those letters against an
oracle that validates the raw segment. Mutant M-TN4b (validate the lower-cased
label again); M-TN4 re-pointed at the changed source line.

Results: full suite 644 passed (hermetic default; live and slow deselected); tenant-rule and fuzz tests at FUZZ_ITERATIONS=1000,
seeds 1 and 99: green; mutation harness **35/35 killed**.

### Deploy note

- A Host label containing non-ASCII letters that lower-case to ASCII now resolves
  to the default tenant instead of the folded name. No env key changed.
