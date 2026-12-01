"""main() entry-point tests: --version in both argument shapes.

Offline: IPPCLI_CONFIG points at a missing tmp file (never the real
~/.config) and the version path returns before any printer is opened.
"""
import sys

import pytest

import ippcli


def _main(monkeypatch, tmp_path, *argv):
    monkeypatch.setenv("IPPCLI_CONFIG", str(tmp_path / "nope.toml"))
    monkeypatch.setattr(sys, "argv", ["ippcli"] + list(argv))
    return ippcli.main()          # returns None on success (exit 0 via shim)


def test_version_constant():
    assert ippcli.__version__ == "2.0.0"


def test_version_flag_root(monkeypatch, tmp_path, capsys):
    assert _main(monkeypatch, tmp_path, "--version") is None
    assert capsys.readouterr().out == "ippcli %s\n" % ippcli.__version__


def test_version_flag_after_bare_alias(monkeypatch, tmp_path, capsys):
    # `ippcli epson --version`: the alias is pulled first, then --version
    # still wins — before any config target resolution or network use.
    assert _main(monkeypatch, tmp_path, "epson", "--version") is None
    assert capsys.readouterr().out == "ippcli %s\n" % ippcli.__version__


def test_version_as_flag_value_is_not_a_flag(monkeypatch, tmp_path, capsys):
    # `--via=--version` means --via's value is "--version"; the CLI must
    # continue and fail on the (config-less) target, not print the version.
    with pytest.raises(SystemExit) as e:
        _main(monkeypatch, tmp_path, "--via=--version", "status")
    assert "host" in str(e.value) and "uri" in str(e.value)
    assert "ippcli " not in capsys.readouterr().out
