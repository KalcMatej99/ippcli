"""Pure-function unit tests for ippcli (no network, no ghostscript).

Covers the IPP codec (_attr/_request/_parse/_decode/_dechunk) and the
argument-planning helpers (pages_from_spec/pick_format) — the functions the
README lists as CI targets. Includes regressions for the firmware traps:
status code at bytes 2:4 of responses, multi-value attribute folding,
mimeMediaType tag 0x49.
"""
import argparse
import struct

import pytest

import ippcli
from ippcli import (
    T_BOOL, T_CHARSET, T_ENUM, T_INT, T_KEYWORD, T_MIME, T_NAME,
    _attr, _decode, _dechunk, _parse, _request,
    cmd_print, job_outcome, pages_from_spec, pick_format,
)


# ---------- _attr ----------

def test_attr_string_layout():
    out = _attr(T_MIME, "document-format", "application/pdf")
    assert out[0] == 0x49  # trap: mimeMediaType must be 0x49, not 0x44
    nlen = struct.unpack(">H", out[1:3])[0]
    assert nlen == len("document-format")
    rest = out[3 + nlen:]
    vlen = struct.unpack(">H", rest[:2])[0]
    assert vlen == len("application/pdf")
    assert rest[2:] == b"application/pdf"


def test_attr_int_and_bool():
    out = _attr(T_INT, "job-id", -2)
    assert out == (struct.pack(">BH", T_INT, 6) + b"job-id"
                   + struct.pack(">H", 4) + struct.pack(">i", -2))
    b = _attr(T_BOOL, "printer-is-accepting-jobs", True)
    assert b[-3:] == struct.pack(">H", 1) + b"\x01"


def test_attr_multivalue_names_fold_to_empty():
    out = _attr(T_KEYWORD, "requested-attributes", "one", "two")
    first = struct.pack(">BH", T_KEYWORD, len("requested-attributes")) + b"requested-attributes"
    first += struct.pack(">H", 3) + b"one"
    second = struct.pack(">BH", T_KEYWORD, 0) + struct.pack(">H", 3) + b"two"
    assert out == first + second


# ---------- _request ----------

def test_request_header_group_tags_and_data():
    attrs = [_attr(T_CHARSET, "attributes-charset", "utf-8")]
    req = _request(0x000B, attrs, data=b"PAYLOAD")
    assert req[0:2] == b"\x02\x00"                      # IPP version 2.0
    assert req[2:4] == b"\x00\x0b"                      # op, big-endian
    assert req[8:9] == b"\x01"                          # trap: begin-attribute-group
    assert req[len(req) - len(b"PAYLOAD") - 1:-len(b"PAYLOAD")] == b"\x03"
    assert req.endswith(b"PAYLOAD")


def test_request_id_increments():
    a = _request(0x000B, [])
    b = _request(0x000B, [])
    ia = struct.unpack(">i", a[4:8])[0]
    ib = struct.unpack(">i", b[4:8])[0]
    assert ib == ia + 1


# ---------- _decode ----------

def test_decode_int_enum_bool():
    assert _decode(T_INT, struct.pack(">i", -42)) == -42
    assert _decode(T_ENUM, struct.pack(">i", 4)) == 4
    assert _decode(T_BOOL, b"\x01") is True
    assert _decode(T_BOOL, b"\x00") is False


def test_decode_falls_back_to_text():
    assert _decode(T_NAME, b"printer") == "printer"
    assert _decode(T_INT, b"\xff") == "\ufffd"          # wrong length -> lossy text


# ---------- _parse ----------

def _resp(status, reqid=7, groups=b""):
    return bytes([2, 0]) + struct.pack(">H", status) + struct.pack(">i", reqid) + groups


def test_parse_status_at_bytes_2_4_regression():
    # trap: responses carry the status code at bytes 2:4 (requests differ;
    # a wrong 8:10 offset read the request-id instead).
    resp = _resp(0x0001, reqid=0x04001234)  # 8:10 = 0x0400, 2:4 = 0x0001
    code, attrs = _parse(resp + b"\x03")
    assert code == 0x0001


def test_parse_roundtrip_and_multivalue_folding():
    attrs_bytes = (b"\x01"
                   + _attr(T_NAME, "printer-info", "ET-2850")
                   + _attr(T_ENUM, "printer-state", 4)
                   + _attr(T_BOOL, "printer-is-accepting-jobs", True)
                   + _attr(T_MIME, "document-format-supported",
                           "application/pdf", "image/pwg-raster")
                   + b"\x03")
    code, out = _parse(_resp(0x0001, groups=attrs_bytes))
    assert code == 0x0001
    assert out["printer-info"] == ["ET-2850"]
    assert out["printer-state"] == [4]
    assert out["printer-is-accepting-jobs"] == [True]
    # multi-value records carry an empty name and must fold under the
    # first value's name as a list:
    assert out["document-format-supported"] == ["application/pdf", "image/pwg-raster"]


def test_parse_short_response():
    assert _parse(b"\x02\x00\x00\x01") == (0xFFFF, {})


# ---------- _dechunk ----------

def test_dechunk_plain_and_hex_sizes():
    body = b"5\r\nhello\r\na\r\n0123456789\r\n0\r\n\r\n"
    assert _dechunk(body) == b"hello0123456789"


def test_dechunk_chunk_extensions():
    assert _dechunk(b"5;foo=bar\r\nhello\r\n0\r\n\r\n") == b"hello"


def test_dechunk_truncation_tolerated():
    assert _dechunk(b"6\r\nhel") == b"hel"      # body cut mid-chunk
    assert _dechunk(b"5\r\nhello") == b"hello"  # missing trailing CRLF
    assert _dechunk(b"not-hex\r\nxx") == b""    # garbage header


# ---------- pages_from_spec ----------

def test_pages_empty_spec_is_all():
    assert pages_from_spec("", 3) == [1, 2, 3]
    assert pages_from_spec(None, 3) == [1, 2, 3]


def test_pages_lists_ranges_open_ended():
    assert pages_from_spec("1,3-5", 6) == [1, 3, 4, 5]
    assert pages_from_spec("3-", 5) == [3, 4, 5]
    assert pages_from_spec("-2", 5) == [1, 2]


def test_pages_sorted_and_deduped():
    assert pages_from_spec("5,1,3,3", 9) == [1, 3, 5]


def test_pages_clamped_to_document():
    assert pages_from_spec("0-3,4-10", 6) == [1, 2, 3, 4, 5, 6]
    assert pages_from_spec("7-9", 5) == []


# ---------- pick_format ----------

def test_pick_format_prefers_pdf():
    assert pick_format(["image/pwg-raster", "application/pdf"]) == "application/pdf"


def test_pick_format_octet_stream_coerced_to_pwg():
    # trap: firmware lists only octet-stream; we must raster instead.
    assert pick_format(["application/octet-stream"]) == "image/pwg-raster"


def test_pick_format_want_override():
    supported = ["application/pdf", "image/jpeg"]
    assert pick_format(supported) == "application/pdf"
    assert pick_format(supported, want="image/jpeg") == "image/jpeg"
    assert pick_format(supported, want="image/urf") == "application/pdf"


def test_pick_format_none_when_unsupported():
    assert pick_format(["image/urf", "image/escpr"]) is None


def test_pick_format_default_when_empty():
    assert pick_format([]) == "application/pdf"
    assert pick_format(None) == "application/pdf"


# ---------- wait() / job_outcome  (regression: slow jobs read as state=None) ----------

class _FakeTime:
    """Virtual clock so wait() polls instantly and ends on a fake timeout."""

    def __init__(self):
        self.now = 0.0

    def time(self):
        return self.now

    def sleep(self, s):
        self.now += s


def _job(code=0, state=None, reasons=None):
    a = {"job-state-reasons": reasons or []}
    if state is not None:
        a["job-state"] = [state]
    return code, a


def _printer_replaying(monkeypatch, responses):
    """A Printer whose job_attrs replays canned responses (repeats the last)."""
    prn = ippcli.Printer("ipp://printer:631/ipp/print")
    seq = list(responses)
    n = {"i": 0}

    def job_attrs(jid):
        r = seq[min(n["i"], len(seq) - 1)]
        n["i"] += 1
        return r

    monkeypatch.setattr(prn, "job_attrs", job_attrs)
    monkeypatch.setattr(ippcli, "time", _FakeTime())
    return prn


def test_wait_returns_completed_ok(monkeypatch):
    prn = _printer_replaying(monkeypatch, [
        _job(state=3, reasons=["job-queued"]),
        _job(state=3, reasons=["job-queued"]),
        _job(state=9, reasons=["successful"]),
    ])
    st, reasons, outcome = prn.wait(6, 600)
    assert (st, outcome) == (9, "ok")
    assert reasons == ["successful"]


def test_wait_timeout_while_processing_is_pend(monkeypatch):
    # regression: the live bug — a duplex/raster job still 'processing' when
    # the timeout expires used to read as state=None and print FAIL exit 1.
    prn = _printer_replaying(monkeypatch, [_job(state=5, reasons=["job-printing"])])
    st, reasons, outcome = prn.wait(6, 30)   # 30 / 3s sleep -> loop exhausts
    assert (st, outcome) == (5, "pend")
    assert reasons == ["job-printing"]


def test_wait_aborted_and_canceled_still_fail(monkeypatch):
    prn = _printer_replaying(monkeypatch, [_job(state=8, reasons=["aborted-by-system"])])
    assert prn.wait(6, 600) == (8, ["aborted-by-system"], "fail")

    prn = _printer_replaying(monkeypatch, [_job(state=7, reasons=["canceled-at-requestor"])])
    assert prn.wait(6, 600) == (7, ["canceled-at-requestor"], "fail")


def test_wait_repeated_fetch_failures_fail(monkeypatch):
    # a firmware that never answers Get-Job-Attributes is a real failure,
    # distinct from a slow-but-healthy job.
    prn = _printer_replaying(monkeypatch, [(0x0503, {})])
    st, reasons, outcome = prn.wait(6, 600)
    assert outcome == "fail" and st is None
    assert reasons and reasons[0].startswith("job-attribute-fetch-failed")


def test_wait_tolerates_state_parse_gap(monkeypatch):
    # a poll without job-state must not end the wait; a later completed wins.
    prn = _printer_replaying(monkeypatch, [
        _job(reasons=["job-printing"]),          # job-state omitted
        _job(state=9, reasons=["successful"]),
    ])
    assert prn.wait(6, 600) == (9, ["successful"], "ok")


def test_job_outcome_pure_mapping():
    assert job_outcome(9, False) == "ok"
    assert job_outcome(9, True) == "ok"
    assert job_outcome(7, False) == "fail"      # canceled
    assert job_outcome(8, False) == "fail"      # aborted
    assert job_outcome(8, True) == "fail"
    assert job_outcome(3, True) == "pend"       # still queued
    assert job_outcome(5, True) == "pend"       # still processing
    assert job_outcome(None, True) == "pend"    # parse gap while working
    assert job_outcome(None, True, fetch_failed=True) == "fail"


# ---------- cmd_print job reporting (fake Printer, offline) ----------

class _CmdPrinter:
    """Minimal fake Printer exercising only cmd_print's send/wait/report path."""

    def __init__(self, wait_result):
        self.wait_result = wait_result
        self.sent = []

    def printer_attrs(self, requested=None):
        return 0, {"document-format-supported": ["application/pdf"],
                   "printer-state-reasons": ["none"]}

    def send(self, data, dfmt, name, extra=None):
        self.sent.append((name, dfmt, len(data)))
        return 42, None

    def wait(self, jid, timeout):
        return self.wait_result


def _print_args(tmp_path, monkeypatch):
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    # keep the test offline and deterministic: skip the pdf/raster pipeline.
    monkeypatch.setattr(ippcli, "pick_format", lambda supported, want=None: "application/pdf")
    monkeypatch.setattr(ippcli, "_pdf_pages", lambda path: 1)
    monkeypatch.setattr(ippcli, "split_page_pdf", lambda path, page: path)
    return argparse.Namespace(
        files=[str(pdf)], pages=None, format=None, dpi=300, sides=None,
        color_mode=None, quality=None, number_up=None, copies=None,
        no_wait=False, job_timeout=300,
    )


def test_cmd_print_completed_ok_exit0(monkeypatch, tmp_path, capsys):
    args = _print_args(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as ex:
        cmd_print(_CmdPrinter((9, ["successful"], "ok")), args)
    assert ex.value.code == 0
    assert "OK   job=42" in capsys.readouterr().out


def test_cmd_print_timeout_pends_exit0(monkeypatch, tmp_path, capsys):
    # regression: timeout while still printing is success (PEND), not FAIL.
    args = _print_args(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as ex:
        cmd_print(_CmdPrinter((5, ["job-printing"], "pend")), args)
    assert ex.value.code == 0
    out = capsys.readouterr().out
    assert "PEND job=42" in out and "still processing after 300s" in out
    assert "FAIL" not in out


def test_cmd_print_aborted_fails_exit1(monkeypatch, tmp_path, capsys):
    args = _print_args(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as ex:
        cmd_print(_CmdPrinter((8, ["aborted-by-system"], "fail")), args)
    assert ex.value.code == 1
    assert "FAIL job=42" in capsys.readouterr().out
