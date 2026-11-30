"""P3b page-merge tests: the gs pdfwrite invocation shape that bundles
selected pages into ONE job (offline, _gs monkeypatched) plus one real
ghostscript smoke test (skipped when gs is absent) proving the split ->
merge round trip preserves page count.

No network. Only the smoke test shells out to ghostscript.
"""
import os
import shutil

import pytest

import ippcli
from ippcli import _gs, _pdf_pages, merge_pages_pdf, split_page_pdf, to_pwg

GS_HEADER = ["gs", "-q", "-dBATCH", "-dNOPAUSE", "-dSAFER", "-sDEVICE=pdfwrite"]


# ---------- merge command shape (offline) ----------

def test_merge_pages_pdf_command_shape(monkeypatch):
    calls = []
    monkeypatch.setattr(ippcli, "_gs", lambda cmd: calls.append(list(cmd)))
    out = merge_pages_pdf("doc.pdf", [2, 3, 4])
    try:
        assert len(calls) == 4                      # 3 splits + 1 merge
        splits, merge = calls[:3], calls[3]
        singles = []
        for i, c in enumerate(splits, start=2):     # split: flags, then input
            assert c[:6] == GS_HEADER
            assert c[6] == "-dFirstPage=%d" % i and c[7] == "-dLastPage=%d" % i
            assert c[8].startswith("-sOutputFile=") and c[9] == "doc.pdf"
            assert len(c) == 10
            singles.append(c[8][len("-sOutputFile="):])
        # the merge is ONE plain pdfwrite concat: header + output + inputs
        assert merge == GS_HEADER + ["-sOutputFile=" + out] + singles
        assert not any(a.startswith(("-dFirstPage", "-dLastPage")) for a in merge)
        # intermediate single-page files are cleaned up:
        assert all(not os.path.exists(s) for s in singles)
    finally:
        os.unlink(out)


# ---------- real ghostscript round trip ----------

@pytest.mark.skipif(not shutil.which("gs"), reason="ghostscript not installed")
def test_split_merge_roundtrip_keeps_page_count(tmp_path):
    # 2-page doc generated at test time from PostScript via gs pdfwrite
    ps = tmp_path / "two.ps"
    ps.write_text("%!PS\n/Times-Roman findfont 24 scalefont setfont\n"
                  "72 700 moveto (ONE) show showpage\n"
                  "72 700 moveto (TWO) show showpage\n")
    doc = tmp_path / "two.pdf"
    _gs(GS_HEADER + ["-sOutputFile=" + str(doc), str(ps)])
    assert _pdf_pages(str(doc)) == 2
    p1 = split_page_pdf(str(doc), 1)
    p2 = split_page_pdf(str(doc), 2)
    try:
        assert _pdf_pages(p1) == 1 and _pdf_pages(p2) == 1
        merged = merge_pages_pdf(str(doc), [1, 2])  # split helper + one merge
        try:
            assert _pdf_pages(merged) == 2
        finally:
            os.unlink(merged)
    finally:
        for p in (p1, p2):
            os.unlink(p)


# ---------- to_pwg srgb_8 pin (firmware trap #8) ----------

def test_to_pwg_forces_srgb8_cups_colorspace(monkeypatch):
    # Epson ET-2850 (and other sgray_8/srgb_8-only firmwares) print gs's
    # default 1-bit Black pwg-raster entirely in black ink; to_pwg must
    # pass -dcupsColorSpace=19 (sRGB) -dcupsBitsPerColor=8.
    calls = []

    def fake_gs(cmd):
        calls.append(list(cmd))
        out = next(a for a in cmd if a.startswith("-sOutputFile="))[len("-sOutputFile="):]
        with open(out, "wb") as f:
            f.write(b"RaS2PwgRaster")

    monkeypatch.setattr(ippcli, "_gs", fake_gs)
    pwg = to_pwg("doc.pdf", 300)
    try:
        assert len(calls) == 1
        cmd = calls[0]
        assert cmd[:6] == ["gs", "-q", "-dBATCH", "-dNOPAUSE", "-dSAFER",
                           "-sDEVICE=pwgraster"]
        assert "-dcupsColorSpace=19" in cmd and "-dcupsBitsPerColor=8" in cmd
        assert "-r300" in cmd and cmd[-1] == "doc.pdf"
    finally:
        os.unlink(pwg)


# ---------- duplex raster-header patch (firmware trap #11) ----------

def _fake_pwg_page(width=100, height=200, bpp=24):
    import struct
    h = bytearray(1796)
    h[0:10] = b"PwgRaster\x00"
    for off, v in ((372, width), (376, height), (384, 8), (388, bpp),
                   (392, (bpp * width + 7) // 8), (400, 19), (420, 3)):
        struct.pack_into(">i", h, off, v)
    return bytes(h)   # ColorOrder@396, Duplex@272, LeadingEdge@308 stay 0


def _duplex_fields(data):
    """(duplex, leading_edge) per validated page header, in order.
    Duplex is int32 @+272; LeadingEdge is int32 @+308 (between them sit
    HWResolution @276-283, e.g. 300 dpi — do not read them as one pair)."""
    import struct
    found, pos = [], 0
    while True:
        h = data.find(b"PwgRaster\x00", pos)
        if h < 0 or h + 1796 > len(data):
            break
        w, = struct.unpack_from(">i", data, h + 372)
        if 0 < w < 100000:
            found.append((struct.unpack_from(">i", data, h + 272)[0],
                          struct.unpack_from(">i", data, h + 308)[0]))
            pos = h + 1796
        else:
            pos = h + 1
    return found


def test_pwg_mark_duplex_patches_all_pages():
    doc = b"RaS2" + _fake_pwg_page() + b"\x00\x01\x02" + _fake_pwg_page() + b"\x03"
    patched, n = to_pwg_duplex(doc, long_edge=True)
    assert n == 2
    assert _duplex_fields(patched) == [(1, 1), (1, 1)]
    assert _duplex_fields(doc) == [(0, 0), (0, 0)]      # input untouched


def test_raster_for_send_mapping():
    doc = b"RaS2" + _fake_pwg_page() + b"\x00" + _fake_pwg_page()
    d, n = ippcli.raster_for_send(doc, None)
    assert (d, n) == (doc, 0)
    d, n = ippcli.raster_for_send(doc, "simplex")
    assert (d, n) == (doc, 0)
    d, n = ippcli.raster_for_send(doc, "two-sided-long-edge")
    assert n == 2 and _duplex_fields(d) == [(1, 1), (1, 1)]
    d, n = ippcli.raster_for_send(doc, "two-sided-short-edge")
    assert n == 2 and _duplex_fields(d) == [(1, 0), (1, 0)]


def test_pwg_mark_duplex_ignores_false_hit_in_row_data():
    junk = b"PwgRaster\x00" + b"\xff" * (1796 - 10)     # Width=-1 -> reject
    doc = b"RaS2" + _fake_pwg_page() + junk
    patched, n = to_pwg_duplex(doc, long_edge=True)
    assert n == 1
    assert patched[4:4 + 1796].count(b"\x00") < 1796    # page 1 was patched
    assert junk in patched                              # junk left intact


def to_pwg_duplex(data, long_edge):
    return ippcli.pwg_mark_duplex(data, long_edge)


@pytest.mark.skipif(not shutil.which("gs"), reason="ghostscript not installed")
def test_real_2page_raster_gets_duplex_headers(tmp_path):
    ps = tmp_path / "two.ps"
    ps.write_text("%!PS\n/Times-Roman findfont 24 scalefont setfont\n"
                  "72 700 moveto (ONE) show showpage\n"
                  "72 700 moveto (TWO) show showpage\n")
    doc = tmp_path / "two.pdf"
    _gs(GS_HEADER + ["-sOutputFile=" + str(doc), str(ps)])
    pwg = to_pwg(str(doc), 300)
    try:
        raw = open(pwg, "rb").read()
        assert _duplex_fields(raw) == [(0, 0), (0, 0)]  # gs never sets duplex
        patched, n = ippcli.raster_for_send(raw, "two-sided-long-edge")
        assert n == 2 and _duplex_fields(patched) == [(1, 1), (1, 1)]
    finally:
        os.unlink(pwg)


@pytest.mark.skipif(not shutil.which("gs"), reason="ghostscript not installed")
def test_to_pwg_real_output_is_srgb8(tmp_path):
    # real gs: header must carry ColorSpace=19 (srgb), BitsPerPixel=24,
    # NumColors=3 — the exact fields the ET-2850 rejects as Black raster.
    ps = tmp_path / "c.ps"
    ps.write_text("%!PS\n1 0 0 setrgbcolor 72 72 300 300 rectfill showpage\n")
    doc = tmp_path / "c.pdf"
    _gs(GS_HEADER + ["-sOutputFile=" + str(doc), str(ps)])
    pwg = to_pwg(str(doc), 300)
    try:
        import struct
        d = open(pwg, "rb").read()
        assert d[:4] == b"RaS2"
        h = d[4:1800]
        assert struct.unpack_from(">i", h, 400)[0] == 19   # ColorSpace srgb
        assert struct.unpack_from(">i", h, 388)[0] == 24   # BitsPerPixel
        assert struct.unpack_from(">i", h, 420)[0] == 3    # NumColors
    finally:
        os.unlink(pwg)
