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
from ippcli import _gs, _pdf_pages, merge_pages_pdf, split_page_pdf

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
