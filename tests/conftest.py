import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

# Isolate state files before the app module is imported.
DATA_DIR = Path(tempfile.mkdtemp(prefix="rr-test-"))
os.environ["RR_DATA_DIR"] = str(DATA_DIR)
os.environ["RADIO_IP"] = "192.0.2.10"          # TEST-NET-1, never routable
os.environ.pop("ANTHROPIC_API_KEY", None)
os.environ["RR_TTS"] = "espeak"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as rr  # noqa: E402


@pytest.fixture
def app_module():
    return rr


@pytest.fixture
def data_dir():
    return DATA_DIR


@pytest.fixture(autouse=True)
def clean_state():
    for name in ("config.json", "settings.json"):
        (DATA_DIR / name).unlink(missing_ok=True)
    yield


def write_json(path: Path, obj):
    path.write_text(json.dumps(obj))
