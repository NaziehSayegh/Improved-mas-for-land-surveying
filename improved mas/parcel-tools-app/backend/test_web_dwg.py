"""DWG conversion with a converter given by PARCEL_TOOLS_DWG_CONVERTER (used by the web server)."""
import os
import stat

import pytest

import app as app_module


def _fake_converter(tmp_path, body):
    exe = tmp_path / 'converter'
    exe.write_text('#!/bin/sh\n' + body)
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return str(exe)


def _drawing(tmp_path):
    dwg = tmp_path / 'plan.dwg'
    dwg.write_bytes(b'AC1032')
    return str(dwg)


def test_converter_env_is_used(tmp_path, monkeypatch):
    # ODA style arguments: input dir, output dir, version, type, recurse, audit
    body = '[ "$4" = DXF ] && [ "$5" = 0 ] && [ "$6" = 1 ] && cp "$1/input.dwg" "$2/input.dxf"\n'
    monkeypatch.setenv('PARCEL_TOOLS_DWG_CONVERTER', _fake_converter(tmp_path, body))
    out = app_module._convert_dwg_to_dxf(_drawing(tmp_path))
    assert os.path.isfile(out) and out.endswith('.dxf')


def test_converter_failure_raises_and_names_it(tmp_path, monkeypatch):
    exe = _fake_converter(tmp_path, 'echo boom >&2; exit 1\n')
    monkeypatch.setenv('PARCEL_TOOLS_DWG_CONVERTER', exe)
    with pytest.raises(RuntimeError, match='converter'):
        app_module._convert_dwg_to_dxf(_drawing(tmp_path))


def test_converter_that_writes_nothing_raises(tmp_path, monkeypatch):
    monkeypatch.setenv('PARCEL_TOOLS_DWG_CONVERTER', _fake_converter(tmp_path, 'exit 0\n'))
    with pytest.raises(RuntimeError, match='converter'):
        app_module._convert_dwg_to_dxf(_drawing(tmp_path))
