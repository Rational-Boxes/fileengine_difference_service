#!/usr/bin/env python3
"""Curated mutation harness for difference_service.

    python3 src/tests/mutation/run_mutations.py            # every mutant
    python3 src/tests/mutation/run_mutations.py M-VER1 ... # selected ids
    python3 src/tests/mutation/run_mutations.py --list

Each case replaces an exact snippet (which must occur exactly once) in one source
file, runs only the selected tests, and expects them to FAIL (mutant killed). One
mutant at a time; the original bytes are ALWAYS restored (try/finally), and the
harness refuses to start if any target file has uncommitted changes, so it can
never overwrite real work or leave a mutant behind. Exit status 1 if any mutant
survives (or a selector errors without collecting tests).
"""
import os
import subprocess
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
PKG = "src/difference_service/"
T = "src/tests/"
# plan_features.py is copied verbatim into bcf_services and a test compares the two
# files' TEXT, so any mutant of it "dies" there whatever the behavioural tests do.
# Deselect that test so a plan-gate kill means a behaviour test caught it.
PF = [T + "test_plan_features.py", "--deselect",
      T + "test_plan_features.py::test_the_copy_in_bcf_services_is_identical"]

# (id, file, original, mutant, pytest selectors, what it breaks)
CASES = [
    ("M-VER1", PKG + "versions.py", "if base_idx <= target_idx:", "if base_idx < target_idx:",
     [T + "test_versions.py", T + "test_fuzz.py::test_fuzz_resolve_pair_matches_the_newest_first_oracle"],
     "explicit base equal to target accepted (identity diff)"),
    ("M-VER2", PKG + "versions.py", "if base_idx >= len(versions):", "if base_idx > len(versions):",
     [T + "test_versions.py"], "off-by-one: first version indexes past the list"),
    ("M-VER3", PKG + "versions.py", "target_idx = 0                      # newest",
     "target_idx = len(versions) - 1", [T + "test_versions.py"],
     "default target is the OLDEST (newest-first order inverted)"),
    ("M-MAN1", PKG + "manifest.py",
     'plugin_name or "",\n' + " " * 47 + "str(plugin_version)))",
     'plugin_name or ""))', [T + "test_manifest.py"],
     "plugin version dropped from the cache key (no regeneration on upgrade)"),
    ("M-MAN2", PKG + "manifest.py", "return all(name in have for name in self.expected)",
     "return any(name in have for name in self.expected)",
     [T + "test_manifest.py", T + "test_fuzz.py::test_fuzz_is_complete_is_set_inclusion"],
     "a half-written result reads as complete"),
    ("M-MAN3", PKG + "manifest.py", "return json.dumps(self.as_dict(), sort_keys=True,",
     "return json.dumps(self.as_dict(), sort_keys=False,",
     [T + "test_manifest.py", T + "test_hardening_gaps.py"],
     "manifest bytes no longer canonical (idempotency only 'equivalent')"),
    ("M-MAN4", PKG + "manifest.py",
     "return self.plugin != plugin or int(self.plugin_version) != int(plugin_version)",
     "return self.plugin != plugin and int(self.plugin_version) != int(plugin_version)",
     [T + "test_manifest.py"], "stale manifest of another generation served"),
    ("M-MIME1", PKG + "mime.py", "if sniffed and sniffed != DEFAULT:", "if sniffed:",
     [T + "test_hardening_mime.py", T + "test_fuzz.py::test_fuzz_resolvers_never_raise_and_cache"],
     "strict resolver answers octet-stream instead of failing closed (None)"),
    ("M-MIME2", PKG + "mime.py", 'sniffed = detect(data or b"", name=name)',
     'sniffed = detect(data or b"", name="")', [T + "test_hardening_mime.py"],
     "dispatch resolver loses the file-name fallback (text files 'unsupported')"),
    ("M-MIME3", PKG + "mime.py", 'if b"FILE_SCHEMA" in window and b"IFC" in window:',
     'if b"FILE_SCHEMA" in window or b"IFC" in window:', [T + "test_hardening_mime.py"],
     "generic STEP misrouted to the IFC (3D/AEC-gated) path"),
    ("M-MIME4", PKG + "mime.py", "        return True  # empty whitelist = fire on all",
     "        return False  # empty whitelist = fire on all",
     [T + "test_hardening_mime.py", T + "test_fuzz.py::test_fuzz_mime_matches_agrees_with_an_independent_oracle"],
     "empty whitelist matches nothing"),
    ("M-PERM1", PKG + "permissions.py", "return False                    # error -> deny, and cache nothing",
     "return True                    # error -> deny, and cache nothing",
     [T + "test_permissions.py", T + "test_diff_api.py"], "READ gate fails OPEN on a core error"),
    ("M-PERM2", PKG + "permissions.py", "key = (tenant, user, file_uid)", 'key = (tenant, "", file_uid)',
     [T + "test_permissions.py"], "permission cache shared across users"),
    ("M-TEN1", PKG + "http_auth.py", "if tenant and identity.tenant and tenant != identity.tenant:",
     "if False:", [T + "test_app.py"], "X-Tenant re-scopes a bearer token to another tenant"),
    ("M-API1", PKG + "api.py", "    _require_read(request, core, file_uid)\n", "\n",
     [T + "test_diff_api.py"], "diff served without the caller's READ"),
    ("M-API2", PKG + "api.py", "    if plugin.name in AEC_PLUGINS:\n        _require_plan(request, ident)",
     "    if plugin.name not in AEC_PLUGINS:\n        _require_plan(request, ident)",
     [T + "test_plan_features.py"], "AEC plan fence applied to the wrong plugins"),
    ("M-API3", PKG + "api.py", "if not ident.is_admin:", "if not ident.roles:",
     [T + "test_diff_api.py", T + "test_fuzz.py::test_fuzz_reconcile_body_never_500s_and_never_lets_a_reader_sweep"],
     "any authenticated user can start a reconcile sweep"),
    ("M-PF1", PKG + "plan_features.py", "return have is None or feature in have",
     "return have is None or feature not in have", PF,
     "plan gate inverted"),
    ("M-PF2", PKG + "plan_features.py", "if hit is not None and now - hit[1] < self._ttl:",
     "if hit is not None:", PF + [T + "test_hardening_gaps.py"],
     "plan answers cached forever (console change never takes effect)"),
    ("M-PF3", PKG + "plan_features.py",
     "                self._column_missing_logged = True\n            return None",
     "                self._column_missing_logged = True\n            raise GateUnavailable('x')",
     PF + [T + "test_hardening_gaps.py"],
     "pre-console deployment (no features column) refuses every tenant"),
    ("M-PIPE1", PKG + "pipeline.py", "for v in range(plugin_version)", "for v in range(plugin_version + 1)",
     [T + "test_pipeline.py", T + "test_hardening_gaps.py"], "prune deletes the result it just wrote"),
    ("M-PIPE2", PKG + "pipeline.py", "if cap and len(target_data) > cap:",
     "if cap and len(target_data) >= cap:", [T + "test_pipeline.py", T + "test_hardening_gaps.py"],
     "off-by-one on the source-size cap"),
    ("M-CON1", PKG + "consumer.py", "        if event_id in self._seen:", "        if False:",
     [T + "test_consumer.py"], "event dedupe dropped (each redelivery reruns)"),
    # fix/hardening-findings regressions
    ("M-API4", PKG + "api.py", "if requested is not None and (type(requested) is not int",
     "if requested is None and (type(requested) is not int",
     [T + "test_hardening_gaps.py"], "reconcile max_files accepted unvalidated (NaN, str, bool)"),
    ("M-API5", PKG + "api.py", "or not 0 <= requested <= MAX_RECONCILE_FILES):",
     "or not 0 <= requested):", [T + "test_hardening_gaps.py"],
     "reconcile max_files has no upper bound"),
    ("M-APP1", PKG + "app.py", "    @app.exception_handler(RequestValidationError)\n",
     "", [T + "test_hardening_gaps.py"],
     "validation 422 echoes unserialisable input -> 500 (unauthenticated /auth/token)"),
    ("M-APP2", PKG + "app.py", '"msg": _safe_text(err.get("msg", ""))})',
     '"msg": _safe_text(err.get("msg", "")), "input": err.get("input")})',
     [T + "test_hardening_gaps.py"], "sanitised 422 still echoes the caller's input"),
    ("M-MAN5", PKG + "manifest.py", 'raw = "|".join(_escape_field(f) for f in',
     'raw = "|".join(str(f) for f in', [T + "test_fuzz.py::test_pair_key_fields_cannot_bleed_into_each_other"],
     "pair_key fields bleed into each other (shared cache key)"),
    ("M-MAN6", PKG + "manifest.py", '.replace("\\\\", "\\\\\\\\")', "",
     [T + "test_fuzz.py::test_pair_key_fields_cannot_bleed_into_each_other"],
     "escape character itself not escaped"),
    # decision 1 (2026-12-30): the tenant name rule
    ("M-TN1", PKG + "tenant_access.py", 'return name if TENANT_NAME.fullmatch(name) else ""',
     'return name if TENANT_NAME.match(name) else ""',
     [T + "test_tenant_name_rule.py", T + "test_fuzz.py::test_fuzz_valid_tenant_name_matches_the_oracle"],
     "tenant name rule accepts a valid prefix (match, not fullmatch)"),
    ("M-TN2", PKG + "tenant_access.py", "if not isinstance(value, str) or not value.isascii():",
     "if not isinstance(value, str):",
     [T + "test_tenant_name_rule.py", T + "test_fuzz.py::test_fuzz_valid_tenant_name_matches_the_oracle"],
     "non-ASCII lower-cased into a tenant (KELVIN SIGN -> k)"),
    ("M-TN3", PKG + "http_auth.py", "        return valid_tenant_name(explicit)",
     "        return valid_tenant_name(explicit) or explicit",
     [T + "test_tenant_name_rule.py", T + "test_fuzz.py::test_fuzz_extract_tenant_never_passes_an_unusable_name_through"],
     "unusable X-Tenant passed through verbatim again"),
    ("M-TN4", PKG + "http_auth.py", "            return valid_tenant_name(raw) or default",
     "            return first",
     [T + "test_tenant_name_rule.py", T + "test_fuzz.py::test_fuzz_extract_tenant_never_passes_an_unusable_name_through"],
     "unusable Host label passed through"),
    ("M-TN4b", PKG + "http_auth.py", "            return valid_tenant_name(raw) or default",
     "            return valid_tenant_name(first) or default",
     [T + "test_tenant_name_rule.py"],
     "Host label validated after lower-casing (KELVIN SIGN -> 'k')"),
    ("M-TN5", PKG + "deps.py",
     '    if not tenant:\n        raise HTTPException(status_code=400, detail="invalid X-Tenant")\n', "",
     [T + "test_tenant_name_rule.py", T + "test_fuzz.py::test_fuzz_diff_endpoint_answers_a_defined_status"],
     "unusable X-Tenant reaches credential resolution"),
]


def _dirty(path):
    out = subprocess.run(["git", "status", "--porcelain", "--", path], cwd=ROOT,
                         capture_output=True, text=True, check=True).stdout
    return bool(out.strip())


def _run_tests(selectors):
    # PYTHONDONTWRITEBYTECODE: a mutant's .pyc must never be written. Two mutants of
    # one file applied within the same second with the same size change would
    # otherwise reuse the previous mutant's bytecode (pyc validity is mtime-seconds
    # + size) and report a result for the wrong code.
    env = dict(os.environ, FUZZ_ITERATIONS=os.environ.get("FUZZ_ITERATIONS", "100"),
               PYTHONDONTWRITEBYTECODE="1")
    p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider",
                        "-m", "not live and not slow", *selectors], cwd=ROOT, env=env,
                       capture_output=True, text=True)
    return p.returncode, p.stdout[-2000:]


def main(argv):
    if "--list" in argv:
        for c in CASES:
            print(f"{c[0]:8} {c[1]:40} {c[5]}")
        return 0
    wanted = [a for a in argv if not a.startswith("-")]
    cases = [c for c in CASES if not wanted or c[0] in wanted]
    targets = sorted({c[1] for c in cases})
    dirty = [t for t in targets if _dirty(t)]
    if dirty:
        print("refusing to start: uncommitted changes in " + ", ".join(dirty), file=sys.stderr)
        return 2
    for c in cases:                         # validate every snippet before mutating anything
        src = open(os.path.join(ROOT, c[1]), encoding="utf-8").read()
        n = src.count(c[2])
        if n != 1:
            print(f"{c[0]}: snippet occurs {n} times in {c[1]} (must be exactly once)", file=sys.stderr)
            return 2

    rc, _ = _run_tests([T])                 # the unmutated suite must be green first
    if rc != 0:
        print("baseline suite is not green; mutation results would be meaningless", file=sys.stderr)
        return 2

    results = []
    for cid, rel, old, new, selectors, what in cases:
        path = os.path.join(ROOT, rel)
        with open(path, "rb") as fh:
            original = fh.read()
        try:
            with open(path, "wb") as fh:
                fh.write(original.replace(old.encode(), new.encode(), 1))
            rc, out = _run_tests(selectors)
        finally:
            with open(path, "wb") as fh:
                fh.write(original)
        if rc == 1:
            status = "KILLED"
        elif rc == 0:
            status = "SURVIVED"
        else:
            status = f"ERROR(rc={rc})"
        results.append((cid, rel, what, status))
        print(f"{cid:8} {status:9} {rel}  — {what}", flush=True)
        if status != "KILLED":
            print(out)

    survived = [r for r in results if r[3] != "KILLED"]
    print(f"\n{len(results) - len(survived)}/{len(results)} killed, {len(survived)} not killed")
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
