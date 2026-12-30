"""MIME resolution (mime.py) — had no direct tests before the hardening pass.

Two resolvers with deliberately different contracts (see DispatchMimeResolver's
docstring): the strict one sniffs content only and answers None when content is
inconclusive; the dispatch one adds the file-name fallback. Both must never raise.
Expectations use only the built-in signature table and the name table, so they do
not depend on whether libmagic happens to be importable on the machine.
"""
import pytest

from difference_service import mime as M

IFC = b"ISO-10303-21;\nHEADER;\nFILE_SCHEMA(('IFC4'));\nENDSEC;\n"
STEP = b"ISO-10303-21;\nHEADER;\nFILE_SCHEMA(('AP214'));\nENDSEC;\n"


class Info:
    def __init__(self, name):
        self.name = name


class Core:
    def __init__(self, data=b"", name="", raise_read=None, raise_stat=None):
        self.data, self.name = data, name
        self.raise_read, self.raise_stat = raise_read, raise_stat
        self.reads = 0
        self.stats = 0

    def read_prefix(self, uid, n=8192):
        self.reads += 1
        if self.raise_read:
            raise self.raise_read
        return self.data

    def stat(self, uid):
        self.stats += 1
        if self.raise_stat:
            raise self.raise_stat
        return Info(self.name)


# ------------------------------------------------------------------ detect
@pytest.mark.parametrize("data,expected", [
    (b"%PDF-1.7\n", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n....", "image/png"),
    (b"glTF\x02\x00\x00\x00", "model/gltf-binary"),
    (IFC, "application/x-ifc"),
    (STEP, "model/step"),
    (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp"),
    (b"\x00\x00\x00\x18ftypmp42", "video/mp4"),
    (b'{"asset": {"version": "2.0"}}', "model/gltf+json"),
    (b'{"type": "CityJSON", "version": "1.1"}', "application/city+json"),
    (b"solid cube\n facet normal 0 0 1\n", "model/stl"),
])
def test_content_signatures(data, expected):
    assert M.detect(data, "") == expected


def test_the_content_signature_beats_the_name():
    # "A PDF is a PDF whatever it is called" — a spoofed extension loses.
    assert M.detect(b"%PDF-1.4", "drawing.ifc") == "application/pdf"


def test_the_ifc_marker_needs_both_file_schema_and_ifc():
    # FILE_SCHEMA alone is generic STEP; "IFC" alone (e.g. in a comment) is not a schema.
    assert M.detect(b"ISO-10303-21;\n/* IFC export */\n", "") == "model/step"


@pytest.mark.parametrize("name,expected", [
    ("model.IFC", "application/x-ifc"),
    ("site.city.json", "application/city+json"),
    ("part.stp", "model/step"),
    ("notes.txt", "text/plain"),
])
def test_the_name_is_the_fallback_when_content_is_unrecognised(name, expected):
    assert M.detect(b"", name) == expected


def test_nothing_known_is_octet_stream_never_empty():
    assert M.detect(b"", "") == M.DEFAULT
    assert M.detect(b"", "no_extension") == M.DEFAULT


def test_a_broken_zip_is_still_zip():
    assert M.detect(b"PK\x03\x04garbage", "") == "application/zip"


# ------------------------------------------------------------ mime_matches
def test_mime_matches():
    assert M.mime_matches("application/pdf", ["application/pdf"])
    assert M.mime_matches("Image/PNG; charset=binary", ["image/*"])
    assert not M.mime_matches("imagex/png", ["image/*"])
    assert not M.mime_matches("application/pdf", ["image/*", "text/plain"])
    assert M.mime_matches("anything/at-all", [])          # empty whitelist = all
    assert not M.mime_matches("", ["image/*"])
    assert not M.mime_matches("application/pdf", ["", None])


# ------------------------------------------------------ strict resolver
def test_strict_resolver_ignores_the_name():
    core = Core(data=b"", name="model.ifc")
    assert M.MimeResolver(core).resolve("F") is None
    assert core.stats == 0, "the strict resolver must not even look at the name"


def test_strict_resolver_inconclusive_content_is_none_not_octet_stream():
    assert M.MimeResolver(Core(data=b"\x01\x02\x03 not a known format")).resolve("F") is None


def test_strict_resolver_sniffs_real_content():
    assert M.MimeResolver(Core(data=b"%PDF-1.4")).resolve("F") == "application/pdf"


def test_strict_resolver_fails_closed_and_caches():
    core = Core(raise_read=RuntimeError("core down"))
    r = M.MimeResolver(core)
    assert r.resolve("F") is None
    assert r.resolve("F") is None
    assert core.reads == 1


# ---------------------------------------------------- dispatch resolver
def test_dispatch_resolver_falls_back_to_the_name():
    assert M.DispatchMimeResolver(Core(data=b"plain words", name="a.txt")).resolve("F") \
        in ("text/plain",)


def test_dispatch_resolver_prefers_content_over_the_name():
    assert M.DispatchMimeResolver(Core(data=b"%PDF-1.4", name="a.txt")).resolve("F") \
        == "application/pdf"


def test_dispatch_resolver_survives_a_failing_stat():
    r = M.DispatchMimeResolver(Core(data=IFC, raise_stat=RuntimeError("x")))
    assert r.resolve("F") == "application/x-ifc"


def test_dispatch_resolver_unknown_is_octet_stream():
    assert M.DispatchMimeResolver(Core(data=b"", name="")).resolve("F") == M.DEFAULT


def test_dispatch_resolver_read_failure_is_none_and_cached():
    core = Core(raise_read=RuntimeError("down"), name="a.pdf")
    r = M.DispatchMimeResolver(core)
    assert r.resolve("F") is None and r.resolve("F") is None
    assert core.reads == 1
