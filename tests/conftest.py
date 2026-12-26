"""No test may touch the settings, login entries or logs of whoever runs it."""
import os

import pytest

from tandem.audio.stt import ParakeetLocalTranscription as Parakeet

_PYTHON, _MODEL = Parakeet.find_python(), Parakeet.find_model()  # looked up in the real home, once


@pytest.fixture(autouse=True)
def _own_home(monkeypatch, tmp_path_factory):
    if os.environ.get("TANDEM_E2E_RIG"):
        return
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    if _PYTHON and _MODEL:
        monkeypatch.setenv("TANDEM_PARAKEET_PYTHON", str(_PYTHON))
        monkeypatch.setenv("TANDEM_PARAKEET_MODEL", str(_MODEL))
