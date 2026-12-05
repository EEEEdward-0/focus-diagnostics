import sys
from types import SimpleNamespace

import pytest

from desktop_pet import monitor


@pytest.mark.skipif(sys.platform != "win32", reason="Windows system directory lookup")
def test_gpu_tool_ignores_executables_from_path_and_current_directory(monkeypatch, tmp_path):
    system = tmp_path / "system"
    system.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "nvidia-smi.exe").touch()

    def get_system_directory(buffer, capacity):
        buffer.value = str(system)
        return len(buffer.value)

    monkeypatch.setattr(monitor.ctypes, "windll", SimpleNamespace(
        kernel32=SimpleNamespace(GetSystemDirectoryW=get_system_directory),
    ))
    monkeypatch.setenv("PATH", str(elsewhere))
    monkeypatch.chdir(elsewhere)
    assert monitor.nvidia_smi_path() is None
    trusted = system / "nvidia-smi.exe"
    trusted.touch()
    assert monitor.nvidia_smi_path() == trusted
