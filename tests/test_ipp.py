"""Pure-function unit tests for ippcli (no network, no ghostscript).

Covers the IPP codec (_attr/_request/_parse/_decode/_dechunk) and the
argument-planning helpers (pages_from_spec/pick_format) — the functions the
README lists as CI targets. Includes regressions for the firmware traps:
status code at bytes 2:4 of responses, multi-value attribute folding,
mimeMediaType tag 0x49.
"""
import struct

from ippcli import (
    T_BOOL, T_CHARSET, T_ENUM, T_INT, T_KEYWORD, T_MIME, T_NAME,
    _attr, _decode, _dechunk, _parse, _request,
    pages_from_spec, pick_format,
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
