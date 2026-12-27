import ctypes
import json
import os
from pathlib import Path

import pytest

from src.agent import editorial_agent as agent
from src.storage.files import _read_json, _write_json_atomic


@pytest.mark.parametrize("code", [5, 32, 33, pytest.param(None, marks=pytest.mark.skipif(
    os.name != "nt", reason="Windows CRT maps sharing violations to EACCES"))])
def test_atomic_post_reader_sharing_violation(tmp_path, monkeypatch, code):
    path = tmp_path / "post.json"
    _write_json_atomic(path, {"version": "current"})
    read = Path.read_text
    delays = []

    def busy(self, **kwargs):
        if not delays:
            error = PermissionError(13, "sharing violation")
            if code is not None:
                error.winerror = code
            raise error
        return read(self, **kwargs)

    monkeypatch.setattr(Path, "read_text", busy)
    monkeypatch.setattr(agent.time, "sleep", delays.append)
    assert _read_json(path)["version"] == "current"
    assert delays == [0.01]


def test_atomic_post_write_with_overlapping_writers(tmp_path, monkeypatch):
    target = tmp_path / "post.json"
    real_replace = Path.replace
    temporary = []

    def interleave(source, destination):
        temporary.append(source)
        if len(temporary) == 1:
            _write_json_atomic(target, {"version": "second"})
            assert json.loads(target.read_bytes())["version"] == "second"
        return real_replace(source, destination)

    monkeypatch.setattr(Path, "replace", interleave)
    _write_json_atomic(target, {"version": "first"})
    assert len(set(temporary)) == 2
    assert json.loads(target.read_bytes())["version"] == "first"
    assert not list(tmp_path.glob("*.tmp"))


def test_atomic_post_keeps_previous_content(tmp_path, monkeypatch):
    target = tmp_path / "post.json"
    _write_json_atomic(target, {"version": "original"})

    def fail(source, destination):
        raise OSError("drive disconnected")

    monkeypatch.setattr(Path, "replace", fail)
    with pytest.raises(OSError, match="disconnected"):
        _write_json_atomic(target, {"version": "new"})
    assert json.loads(target.read_bytes())["version"] == "original"
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("winerror", [5, 32, 33])
def test_checkpoint_retries_transient_windows_replace(monkeypatch, tmp_path, winerror):
    real_replace = Path.replace
    calls, delays = [], []

    def replace(source, target):
        calls.append(target)
        if len(calls) < 3:
            error = PermissionError("reader still holds the checkpoint")
            error.winerror = winerror
            raise error
        return real_replace(source, target)

    monkeypatch.setattr(Path, "replace", replace)
    monkeypatch.setattr(agent.time, "sleep", delays.append)
    checkpoint = agent._save_checkpoint({"run_id": "atomic-test", "status": "paused"}, tmp_path)
    assert json.loads(checkpoint.read_text(encoding="utf-8"))["status"] == "paused"
    assert len(calls) == 3
    assert delays and sum(delays) < 1


def test_checkpoint_permanent_replace_error_preserves_old_file(monkeypatch, tmp_path):
    target = tmp_path / "checkpoint.json"
    target.write_text('{"status":"old"}', encoding="utf-8")
    calls, delays = [], []

    def denied(source, destination):
        calls.append(destination)
        error = PermissionError("permanent permission failure")
        error.winerror = 5
        raise error

    monkeypatch.setattr(Path, "replace", denied)
    monkeypatch.setattr(agent.time, "sleep", delays.append)
    with pytest.raises(PermissionError, match="permanent"):
        agent._save_checkpoint({"run_id": "atomic-test", "status": "new"}, tmp_path)
    assert 1 < len(calls) <= 8
    assert sum(delays) < 1
    assert json.loads(target.read_text(encoding="utf-8"))["status"] == "old"


def test_checkpoint_other_filesystem_errors_are_not_retried(monkeypatch, tmp_path):
    delays = []

    def denied(source, destination):
        raise PermissionError("non-sharing failure")

    monkeypatch.setattr(Path, "replace", denied)
    monkeypatch.setattr(agent.time, "sleep", delays.append)
    with pytest.raises(PermissionError, match="non-sharing"):
        agent._save_checkpoint({"run_id": "atomic-test"}, tmp_path)
    assert delays == []


@pytest.mark.skipif(os.name != "nt", reason="requires a real Windows file handle")
def test_checkpoint_survives_real_windows_reader_handle(monkeypatch, tmp_path):
    from ctypes import wintypes

    target = tmp_path / "checkpoint.json"
    target.write_text('{"status":"old"}', encoding="utf-8")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateFileW(str(target), 0x80000000, 0x1 | 0x2, None, 3, 0x80, None)
    assert handle != wintypes.HANDLE(-1).value, ctypes.get_last_error()
    real_replace, calls = Path.replace, []

    def replace(source, destination):
        nonlocal handle
        calls.append(destination)
        try:
            return real_replace(source, destination)
        except PermissionError:
            assert kernel.CloseHandle(handle)
            handle = None
            raise

    monkeypatch.setattr(Path, "replace", replace)
    try:
        checkpoint = agent._save_checkpoint({"run_id": "atomic-test", "status": "new"}, tmp_path)
        assert len(calls) == 2
        assert json.loads(checkpoint.read_text(encoding="utf-8"))["status"] == "new"
    finally:
        if handle is not None:
            kernel.CloseHandle(handle)
