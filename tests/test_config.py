"""P2 config/alias tests: resolve_target, pull_printer, add/printers.

No network, no ghostscript, and never the real ~/.config — every config
path is an explicit tmp_path file.
"""
import argparse

import pytest

from ippcli import (cmd_add, cmd_printers, config_printers, load_config,
                    pull_printer, resolve_target)


def make_args(**over):
    """Namespace shaped like parsed `status` args (no dpi/format attrs);
    print-style callers pass them explicitly."""
    ns = dict(uri=None, host=None, port=631, path="/ipp/print", plain=False,
              via=None, printer=None, config=None, pages=None, files=[],
              no_wait=False, job_timeout=180)
    ns.update(over)
    return argparse.Namespace(**ns)


CFG = {
    "default": "epson",
    "dpi": 200,
    "format": "image/jpeg",
    "printers": {
        "epson": {"uri": "ipps://192.168.68.64:631/ipp/print",
                  "via": "kalc-opicina", "dpi": 300,
                  "format": "image/pwg-raster"},
        "nordic": {"uri": "ipp://nordic.local/ipp/print"},
    },
}


# ---------- resolve_target precedence ----------

def test_precedence_flag_beats_alias_beats_top_level():
    t = resolve_target(make_args(dpi=600, format="application/pdf"), CFG)
    assert (t.dpi, t.format) == (600, "application/pdf")   # explicit flags
    t = resolve_target(make_args(), CFG)                   # default printer
    assert (t.dpi, t.format) == (300, "image/pwg-raster")  # alias entry
    t = resolve_target(make_args(printer="nordic"), CFG)
    assert (t.dpi, t.format) == (200, "image/jpeg")        # top-level cfg


def test_uri_and_via_from_alias_with_flag_override():
    t = resolve_target(make_args(), CFG)
    assert t.uri == "ipps://192.168.68.64:631/ipp/print"
    assert t.via == "kalc-opicina"
    assert resolve_target(make_args(via="other"), CFG).via == "other"


def test_v1_flags_still_win():
    # v1 flag-first usage must resolve exactly as before (no alias leak-in)
    t = resolve_target(make_args(host="10.0.0.5"), CFG)
    assert t.uri == "ipps://10.0.0.5:631/ipp/print"
    assert t.via is None                                   # alias via unused
    assert resolve_target(make_args(uri="ipp://x/p"), CFG).uri == "ipp://x/p"


def test_no_config_behaves_like_v1():
    t = resolve_target(make_args(host="h", plain=True), {})
    assert t.uri == "ipp://h:631/ipp/print"
    assert (t.dpi, t.format, t.via) == (300, None, None)
    with pytest.raises(SystemExit):
        resolve_target(make_args(), {})                    # give --host or --uri


def test_dpi_and_format_defaults_without_config():
    t = resolve_target(make_args(host="h"), {})
    assert t.dpi == 300 and t.format is None


def test_default_printer_selection():
    t = resolve_target(make_args(), CFG)
    assert t.uri == CFG["printers"]["epson"]["uri"]
    # --printer overrides the default
    assert resolve_target(make_args(printer="nordic"), CFG).uri == \
        CFG["printers"]["nordic"]["uri"]


def test_unknown_printer_error_lists_names():
    with pytest.raises(SystemExit) as e:
        resolve_target(make_args(printer="nope"), CFG)
    msg = str(e.value)
    assert "nope" in msg and "epson" in msg and "nordic" in msg


def test_alias_port_path_patch_uri():
    cfg = {"printers": {"p": {"uri": "ipps://p.local/ipp/print",
                              "port": 6543, "path": "/x"}}}
    assert resolve_target(make_args(printer="p"), cfg).uri == "ipps://p.local:6543/x"


def test_alias_without_uri_is_clean_error():
    with pytest.raises(SystemExit) as e:
        resolve_target(make_args(printer="p"), {"printers": {"p": {"dpi": 150}}})
    assert "p" in str(e.value) and "uri" in str(e.value)


def test_toplevel_unknown_default_is_clean_error():
    cfg = {"default": "ghost", "printers": {"epson": {"uri": "ipp://e/p"}}}
    with pytest.raises(SystemExit) as e:
        resolve_target(make_args(), cfg)
    assert "ghost" in str(e.value) and "epson" in str(e.value)


# ---------- pull_printer (bare positional disambiguation) ----------

def test_bare_alias_is_eaten_and_command_remains():
    assert pull_printer(["epson", "status"], {"epson"}) == ("epson", ["status"])


@pytest.mark.parametrize("word", ["status", "print", "printers", "add", "discover"])
def test_command_words_are_never_eaten(word):
    argv = [word, "f.pdf"]
    assert pull_printer(argv, {"epson"}) == (None, argv)


def test_print_is_never_eaten_even_as_only_token():
    # `print` first, no config, no --host/--uri: still the command
    assert pull_printer(["print", "f.pdf"], set()) == (None, ["print", "f.pdf"])


def test_unknown_token_without_host_is_eaten():
    # eaten too — resolve_target then errors listing the known names
    assert pull_printer(["foo", "status"], {"epson"}) == ("foo", ["status"])


def test_host_or_uri_suppress_eating_unknown_token():
    argv = ["--host", "X", "status"]
    assert pull_printer(argv, set()) == (None, argv)
    assert pull_printer(["--host=X", "status"], set()) == (None, ["--host=X", "status"])
    assert pull_printer(["--uri", "ipp://x/p", "print", "f.pdf"], set()) == \
        (None, ["--uri", "ipp://x/p", "print", "f.pdf"])


def test_known_alias_eaten_even_with_host():
    assert pull_printer(["--host", "X", "epson", "status"], {"epson"}) == \
        ("epson", ["--host", "X", "status"])


def test_flag_values_are_not_positionals():
    # --via's value must not be mistaken for a printer name
    argv = ["--via", "kalc-opicina", "status"]
    assert pull_printer(argv, {"kalc-opicina"}) == (None, argv)


def test_no_tokens_no_printer():
    assert pull_printer([], set()) == (None, [])
    assert pull_printer(["--host", "X"], set()) == (None, ["--host", "X"])


# ---------- load_config ----------

def test_load_config_missing_is_empty(tmp_path):
    assert load_config(str(tmp_path / "nope.toml")) == {}


def test_load_config_parses_and_ignores_unknown_keys(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('default = "e"\nextra = 1\n[printers.e]\nuri = "ipp://h/p"\n'
                 'whatever = "x"\n')
    cfg = load_config(str(f))
    assert cfg["default"] == "e" and cfg["printers"]["e"]["whatever"] == "x"
    assert config_printers(cfg).keys() == {"e"}


def test_load_config_malformed_errors_with_path(tmp_path):
    f = tmp_path / "bad.toml"
    f.write_text("[printers.oops\nuri ===\n")
    with pytest.raises(SystemExit) as e:
        load_config(str(f))
    assert str(f) in str(e.value)


# ---------- add ----------

def make_add_args(name, **over):
    ns = dict(name=name, uri="ipps://10.0.0.1:631/ipp/print", via=None,
              port=None, path=None, dpi=None, format=None)
    ns.update(over)
    return argparse.Namespace(**ns)


def test_add_creates_file_with_dirs(tmp_path):
    path = tmp_path / "sub" / "dir" / "ippcli.toml"
    cmd_add(make_add_args("office"), {}, str(path))
    text = path.read_text()
    assert text == '[printers.office]\nuri = "ipps://10.0.0.1:631/ipp/print"\n'
    assert load_config(str(path))["printers"]["office"]["uri"] == \
        "ipps://10.0.0.1:631/ipp/print"          # canonical, re-parses


def test_add_appends_full_section_and_keeps_content(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text('default = "keepme"\n# a comment\n')
    cmd_add(make_add_args("nordic", uri="ipp://n/ipp", via="h", port=631,
                          path="/ipp/print", dpi=300, format="image/pwg-raster"),
            load_config(str(path)), str(path))
    text = path.read_text()
    assert text.startswith('default = "keepme"\n# a comment\n')  # untouched
    assert '[printers.nordic]' in text
    cfg = load_config(str(path))
    assert cfg["default"] == "keepme"
    assert cfg["printers"]["nordic"] == {"uri": "ipp://n/ipp", "via": "h",
                                        "port": 631, "path": "/ipp/print",
                                        "dpi": 300, "format": "image/pwg-raster"}


def test_add_second_printer_appends_after_newline_terminated_file(tmp_path):
    path = tmp_path / "c.toml"
    cmd_add(make_add_args("a", uri="ipp://a/p"), {}, str(path))
    cmd_add(make_add_args("b", uri="ipp://b/p"), load_config(str(path)), str(path))
    assert set(load_config(str(path))["printers"]) == {"a", "b"}


def test_add_duplicate_name_is_clean_error(tmp_path):
    path = tmp_path / "c.toml"
    cmd_add(make_add_args("dup"), {}, str(path))
    before = path.read_text()
    with pytest.raises(SystemExit) as e:
        cmd_add(make_add_args("dup"), load_config(str(path)), str(path))
    assert "already configured" in str(e.value) and str(path) in str(e.value)
    assert path.read_text() == before            # file untouched


def test_add_quotes_odd_names(tmp_path):
    path = tmp_path / "c.toml"
    cmd_add(make_add_args("my office"), {}, str(path))
    assert "my office" in load_config(str(path))["printers"]


# ---------- printers listing ----------

def test_printers_listing_renders_names_via_default(tmp_path, capsys):
    path = tmp_path / "c.toml"
    path.write_text('default = "epson"\n[printers.epson]\n'
                    'uri = "ipps://192.168.68.64:631/ipp/print"\n'
                    'via = "kalc-opicina"\n[printers.nordic]\n'
                    'uri = "ipp://nordic.local/ipp/print"\n')
    cmd_printers(load_config(str(path)), str(path))
    out = capsys.readouterr().out
    assert str(path) in out
    assert "epson" in out and "ipps://192.168.68.64:631/ipp/print" in out
    assert "via kalc-opicina" in out and "(default)" in out
    assert "nordic" in out
    assert out.index("epson") < out.index("nordic")     # sorted
    assert out.count("(default)") == 1                  # marker once, on epson


def test_printers_missing_file_is_clean(tmp_path, capsys):
    path = tmp_path / "gone.toml"
    cmd_printers(load_config(str(path)), str(path))
    out = capsys.readouterr().out
    assert "missing" in out and "ippcli add" in out
