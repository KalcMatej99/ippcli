"""P3 print-options tests: flag -> IPP attribute mapping, capability
gating, alias-default precedence, argparse rules, the trap-4 pin
(Print-Job codes < 0x0100 are success; success may carry no job-id), and
the P3b multi-page bundling decision.

All offline: no network, no ghostscript, no real config files.
"""
import argparse
import struct

import pytest

from ippcli import (OP_PRINT, Printer, build_job_options, build_parser,
                    needs_multi_page_job, resolve_target)


def opt(**over):
    ns = dict(sides=None, color=None, quality=None, number_up=None, copies=None)
    ns.update(over)
    return ns


def attr_name(b):
    nlen = struct.unpack(">H", b[1:3])[0]
    return b[3:3 + nlen].decode()


def expect(tag, name, value_bytes):
    return (struct.pack(">BH", tag, len(name)) + name.encode()
            + struct.pack(">H", len(value_bytes)) + value_bytes)


# ---------- exact encoding ----------

def test_sides_keyword_bytes():
    # sides goes out as keyword 0x44 (per P3 spec; many firmwares reject enum)
    out, errs = build_job_options({"sides": "two-sided-short-edge"}, {})
    assert errs == [] and len(out) == 1
    assert out[0][0] == 0x44
    assert out[0] == expect(0x44, "sides", b"two-sided-short-edge")


def test_two_sided_echoes_media_default():
    # Duplex re-feed needs media matched to the loaded paper; echo the
    # printer's own media-default (ET-2850 stall: Letter raster vs A4 tray).
    caps = {"sides-supported": ["one-sided", "two-sided-long-edge"],
            "media-default": ["iso_a4_210x297mm"]}
    out, errs = build_job_options({"sides": "two-sided-long-edge"}, caps)
    assert errs == [] and [attr_name(b) for b in out] == ["sides", "media"]
    assert out[1] == expect(0x44, "media", b"iso_a4_210x297mm")
    # simplex never carries media echo; absent media-default stays silent
    out, _ = build_job_options({"sides": "simplex"}, caps)
    assert [attr_name(b) for b in out] == ["sides"]
    out, _ = build_job_options({"sides": "two-sided-long-edge"},
                               {"sides-supported": ["two-sided-long-edge"]})
    assert [attr_name(b) for b in out] == ["sides"]


def test_sides_simplex_maps_to_one_sided_wire():
    # CLI/CUPS word 'simplex' must go out as IPP 'one-sided': firmwares
    # advertise one-sided and would gate the raw word out (ET-2850 caps).
    caps = {"sides-supported": ["one-sided", "two-sided-short-edge",
                                "two-sided-long-edge"]}
    out, errs = build_job_options({"sides": "simplex"}, caps)
    assert errs == [] and len(out) == 1
    assert out[0] == expect(0x44, "sides", b"one-sided")


@pytest.mark.parametrize("name,val", [("draft", 3), ("normal", 4), ("high", 5)])
def test_quality_enum_bytes(name, val):
    out, errs = build_job_options({"quality": name}, {})
    assert errs == [] and len(out) == 1
    assert out[0][0] == 0x23                       # print-quality is enum 0x23
    assert out[0] == expect(0x23, "print-quality", struct.pack(">i", val))


def test_color_and_gray_keyword_bytes():
    # P3b: 'gray' is not an IPP print-color-mode value (ET-2850 probe) —
    # --gray must go out as process-monochrome, config 'mono' as monochrome
    out, _ = build_job_options({"color": "gray"}, {})
    assert out == [expect(0x44, "print-color-mode", b"process-monochrome")]
    out, _ = build_job_options({"color": "color"}, {})
    assert out == [expect(0x44, "print-color-mode", b"color")]
    out, _ = build_job_options({"color": "mono"}, {})
    assert out == [expect(0x44, "print-color-mode", b"monochrome")]


def test_number_up_and_copies_int_bytes():
    out, errs = build_job_options({"number_up": 2, "copies": 3}, {})
    assert errs == []
    assert out == [expect(0x21, "number-up", struct.pack(">i", 2)),
                   expect(0x21, "copies", struct.pack(">i", 3))]


def test_all_options_names_and_order():
    out, errs = build_job_options(opt(sides="simplex", color="color",
                                      quality="high", number_up=4, copies=2), {})
    assert errs == []
    assert [attr_name(b) for b in out] == \
        ["sides", "print-color-mode", "print-quality", "number-up", "copies"]


def test_no_options_no_attrs():
    assert build_job_options({}, {}) == ([], [])
    assert build_job_options(opt(), {"sides-supported": ["simplex"]}) == ([], [])


# ---------- capability gating ----------

def test_sides_rejected_lists_supported_values():
    caps = {"sides-supported": ["one-sided", "two-sided-long-edge"]}
    out, errs = build_job_options({"sides": "two-sided-short-edge"}, caps)
    assert out == [] and len(errs) == 1
    m = errs[0]
    assert "two-sided-short-edge" in m                      # the request
    assert "one-sided" in m and "two-sided-long-edge" in m  # what works


def test_color_mode_rejected_lists_supported():
    # gating (and its message) speak the mapped IPP value being sent
    caps = {"print-color-mode-supported": ["color"]}
    out, errs = build_job_options({"color": "gray"}, caps)
    assert out == [] and "process-monochrome" in errs[0] and "color" in errs[0]


def test_gray_passes_real_et2850_caps():
    # regression (P3b): the ET-2850 advertises [color, monochrome,
    # auto-monochrome, process-monochrome, auto] — raw 'gray' gated itself
    # out there; process-monochrome must pass and be what is sent
    caps = {"print-color-mode-supported": ["color", "monochrome",
                                           "auto-monochrome",
                                           "process-monochrome", "auto"]}
    out, errs = build_job_options({"color": "gray"}, caps)
    assert errs == []
    assert out == [expect(0x44, "print-color-mode", b"process-monochrome")]


def test_quality_rejected_lists_supported():
    caps = {"print-quality-supported": [3, 4]}
    out, errs = build_job_options({"quality": "high"}, caps)
    assert out == [] and "high" in errs[0] and "3, 4" in errs[0]
    out, errs = build_job_options({"quality": "draft"}, caps)   # listed: passes
    assert errs == [] and len(out) == 1


def test_number_up_exact_membership():
    caps = {"number-up-supported": [1, 2, 4]}
    out, errs = build_job_options({"number_up": 4}, caps)
    assert errs == [] and len(out) == 1
    out, errs = build_job_options({"number_up": 3}, caps)
    assert out == [] and "3" in errs[0] and "1, 2, 4" in errs[0]


def test_number_up_range_like_capability():
    # rangeOfInteger arrives through _parse as 8 raw bytes decoded as text
    rng = struct.pack(">ii", 1, 16).decode("utf-8")
    out, errs = build_job_options({"number_up": 9}, {"number-up-supported": [rng]})
    assert errs == [] and len(out) == 1
    out, errs = build_job_options({"number_up": 17}, {"number-up-supported": [rng]})
    assert out == [] and "1-16" in errs[0]
    # 'lo-hi' text form too (firmwares vary)
    out, errs = build_job_options({"number_up": 2}, {"number-up-supported": ["1-4"]})
    assert errs == [] and len(out) == 1


def test_absent_capability_allows_option():
    # unknown != unsupported: firmwares omit optional *-supported attrs
    caps = {"document-format-supported": ["image/pwg-raster"]}
    out, errs = build_job_options(opt(sides="two-sided-short-edge", color="gray",
                                      quality="draft", number_up=6, copies=2), caps)
    assert errs == [] and len(out) == 5


def test_partial_caps_gate_only_listed_attrs():
    caps = {"print-quality-supported": [3, 4]}
    out, errs = build_job_options(opt(sides="simplex", color="gray",
                                      quality="draft", copies=2), caps)
    assert errs == []
    assert [attr_name(b) for b in out] == \
        ["sides", "print-color-mode", "print-quality", "copies"]
    out, errs = build_job_options(opt(sides="two-sided-long-edge", quality="high"),
                                  caps)   # listed attr still enforced
    assert out and errs and "high" in errs[0]


# ---------- multi-page job bundling decision (P3b) ----------

@pytest.mark.parametrize("opts,want", [
    ({"sides": "two-sided-long-edge"}, True),
    ({"sides": "two-sided-short-edge"}, True),
    ({"number_up": 2}, True),
    ({"number_up": "4"}, True),        # config values may arrive as strings
    ({"sides": "two-sided-long-edge", "number_up": 2}, True),
    ({"sides": "simplex"}, False),
    ({"number_up": 1}, False),
    ({"number_up": None}, False),
    ({"quality": "high"}, False),
    ({"sides": "simplex", "number_up": 1, "color": "gray", "copies": 2}, False),
    ({}, False),
])
def test_needs_multi_page_job_table(opts, want):
    assert needs_multi_page_job(opts) is want


def test_needs_multi_page_job_accepts_namespace():
    assert needs_multi_page_job(
        argparse.Namespace(sides="two-sided-long-edge", number_up=None)) is True


def test_unknown_quality_value_is_clean_error():
    out, errs = build_job_options({"quality": "photo"}, {})
    assert out == [] and "photo" in errs[0]
    out, errs = build_job_options({"color": "sepia"}, {})
    assert out == [] and "sepia" in errs[0]


# ---------- argparse rules ----------

def test_color_gray_mutually_exclusive(capsys):
    ap = build_parser()
    with pytest.raises(SystemExit):
        ap.parse_args(["print", "x.pdf", "--color", "--gray"])
    assert "not allowed with" in capsys.readouterr().err


def test_print_flags_parse_to_dests():
    a = build_parser().parse_args(
        ["print", "x.pdf", "--sides", "simplex", "--gray", "--quality", "draft",
         "--number-up", "2", "--copies", "3"])
    assert (a.sides, a.gray, a.color, a.quality, a.number_up, a.copies) == \
        ("simplex", True, False, "draft", 2, 3)


@pytest.mark.parametrize("bad", ["0", "-2", "x"])
def test_number_up_and_copies_must_be_positive_ints(bad):
    for flag in ("--number-up", "--copies"):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["print", "x.pdf", flag, bad])


def test_sides_and_quality_choices_enforced():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["print", "x.pdf", "--sides", "duplex"])
    with pytest.raises(SystemExit):
        build_parser().parse_args(["print", "x.pdf", "--quality", "photo"])


# ---------- alias-default precedence (resolve_target) ----------

def pargs(**over):
    ns = dict(uri=None, host=None, port=631, path="/ipp/print", plain=False,
              via=None, printer=None, config=None,
              sides=None, color=False, gray=False, quality=None,
              number_up=None, copies=None)
    ns.update(over)
    return argparse.Namespace(**ns)


OPT_CFG = {"printers": {
    "epson": {"uri": "ipps://e/p", "sides": "two-sided-long-edge",
              "color": True, "quality": "draft", "number-up": 2, "copies": 2},
    "plain": {"uri": "ipp://p/p"},
}}


def test_alias_supplies_option_defaults():
    t = resolve_target(pargs(printer="epson"), OPT_CFG)
    assert (t.sides, t.color_mode, t.quality, t.number_up, t.copies) == \
        ("two-sided-long-edge", "color", "draft", 2, 2)


def test_flags_beat_alias_per_option():
    t = resolve_target(pargs(printer="epson", sides="simplex", gray=True,
                             copies=5), OPT_CFG)
    assert (t.sides, t.color_mode, t.copies) == ("simplex", "gray", 5)
    assert t.quality == "draft" and t.number_up == 2       # untouched alias


def test_none_when_neither_flag_nor_alias():
    t = resolve_target(pargs(printer="plain"), OPT_CFG)
    assert (t.sides, t.color_mode, t.quality, t.number_up, t.copies) == \
        (None, None, None, None, None)


def test_v1_host_usage_sees_no_alias_options():
    t = resolve_target(pargs(host="h"), OPT_CFG)
    assert t.sides is None and t.color_mode is None and t.copies is None


def test_alias_color_string_mode():
    cfg = {"printers": {"x": {"uri": "ipp://x/p", "color": "gray"}}}
    assert resolve_target(pargs(printer="x"), cfg).color_mode == "gray"


def test_status_style_args_do_not_crash():
    # resolve_target must tolerate namespaces without any option attrs
    ns = argparse.Namespace(uri=None, host="h", port=631, path="/ipp/print",
                            plain=False, via=None, printer=None, config=None)
    t = resolve_target(ns, OPT_CFG)
    assert t.sides is None and t.number_up is None


# ---------- trap 4: Print-Job success threshold + missing job-id ----------

@pytest.mark.parametrize("code,resp,want", [
    (0x0000, {"job-id": [77]}, (77, None)),   # canonical success-ok
    (0x0001, {"job-id": [77]}, (77, None)),   # the code the ET-2850 returns
    (0x00FF, {"job-id": [77]}, (77, None)),   # highest code still < 0x0100
    (0x0001, {}, ("-", None)),                # trap 4: accepted, job store
    (0x00FF, {}, ("-", None)),                # full -> no job-id, still ok
])
def test_send_success_below_0x0100_and_placeholder_without_jobid(monkeypatch,
                                                                 code, resp, want):
    calls = []

    def fake_call(self, op, attrs, data=b""):
        calls.append((op, attrs, data))
        return code, resp

    monkeypatch.setattr(Printer, "call", fake_call)
    p = Printer("ipps://192.168.68.64:631/ipp/print")
    assert p.send(b"DATA", "image/pwg-raster", "job") == want
    assert calls and calls[0][0] == OP_PRINT


def test_send_error_at_and_above_0x0100(monkeypatch):
    monkeypatch.setattr(Printer, "call",
                        lambda self, op, attrs, data=b"": (0x0100, {}))
    jid, err = Printer("ipps://e/p").send(b"D", "image/pwg-raster", "j")
    assert jid is None and err and "0x0100" in err


def test_send_forwards_extra_attrs_last(monkeypatch):
    seen = {}

    def fake_call(self, op, attrs, data=b""):
        seen["attrs"] = attrs
        return 0x0001, {"job-id": [1]}

    monkeypatch.setattr(Printer, "call", fake_call)
    extra = [b"\x44\x00\x05sides", b"\x44\x00\x00copy"]
    Printer("ipps://e/p").send(b"D", "image/pwg-raster", "j", extra=extra)
    assert seen["attrs"][-len(extra):] == extra
