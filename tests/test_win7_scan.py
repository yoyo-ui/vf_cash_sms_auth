import glob
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
import win7_scan as w  # noqa: E402


def test_flags_post_win7_functions_and_dlls_only():
    imports = [
        ("kernel32.dll", "CreateFileW", "static"),                       # fine on Windows 7
        ("kernel32.dll", "GetSystemTimePreciseAsFileTime", "static"),    # Windows 8+
        ("bcryptprimitives.dll", "ProcessPrng", "static"),               # Windows 10+
        ("api-ms-win-core-synch-l1-2-0.dll", "#12", "static"),           # contract missing on Windows 7
        ("api-ms-win-crt-runtime-l1-1-0.dll", "_exit", "static"),        # UCRT: fine
    ]
    hits = w.flag_imports(imports)
    assert "kernel32.dll!GetSystemTimePreciseAsFileTime" in hits
    assert "bcryptprimitives.dll (whole DLL missing on Windows 7)" in hits
    assert "api-ms-win-core-synch-l1-2-0.dll (whole DLL missing on Windows 7)" in hits
    assert len(hits) == 3


def test_reads_a_real_pe_file_when_one_is_available():
    candidates = glob.glob(os.path.join(sys.prefix, "**", "*.exe"), recursive=True) + glob.glob(
        os.path.expanduser("~/.local/share/uv/tools/*/lib/python*/site-packages/distlib/w64.exe"))
    if not candidates:
        pytest.skip("no Windows .exe on this machine")
    imports = w.read_imports(candidates[0])
    assert any(dll == "kernel32.dll" for dll, _, _ in imports)              # every Windows program imports kernel32


def test_non_pe_files_are_ignored(tmp_path):
    f = tmp_path / "x.dll"
    f.write_bytes(b"not a pe file at all" * 10)
    assert w.read_imports(str(f)) == []


def test_delay_load_imports_are_reported_but_marked():
    hits = w.flag_imports([("kernel32.dll", "WaitOnAddress", "delay")])
    assert hits == ["delay-load: kernel32.dll!WaitOnAddress"]


def test_main_fails_on_static_hits_unless_the_file_is_allowed(tmp_path, monkeypatch, capsys):
    bad = tmp_path / "evil.pyd"
    bad.write_bytes(b"x")
    monkeypatch.setattr(w, "read_imports", lambda f: [("bcryptprimitives.dll", "ProcessPrng", "static")])
    assert w.main([str(tmp_path)]) == 1
    assert w.main(["--allow", "EVIL.pyd", str(tmp_path)]) == 0           # allow-list matches the file name, any case
    monkeypatch.setattr(w, "read_imports", lambda f: [("kernel32.dll", "WaitOnAddress", "delay")])
    assert w.main([str(tmp_path)]) == 0                                  # delay-load alone does not fail the gate
