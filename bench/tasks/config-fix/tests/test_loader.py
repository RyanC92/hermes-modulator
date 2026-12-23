import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from loader import load_config  # noqa: E402


def _write(tmp_path, data, name="cfg.json"):
    p = tmp_path / name
    p.write_text(json.dumps(data), encoding="utf-8")
    return str(p)


def test_basic_load(tmp_path):
    path = _write(tmp_path, {"debug": False, "port": 8000})
    cfg = load_config(path)
    assert cfg == {"debug": False, "port": 8000}


def test_missing_file(tmp_path):
    try:
        load_config(str(tmp_path / "nope.json"))
        raise AssertionError("expected FileNotFoundError")
    except FileNotFoundError:
        pass


def test_malformed(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not json", encoding="utf-8")
    try:
        load_config(str(p))
        raise AssertionError("expected ValueError")
    except ValueError:
        pass
