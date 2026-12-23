#!/usr/bin/env python3
"""Hidden grader for config-fix. Prints score to $AB_SCORE_FILE, exits 0 iff 6/6."""
import json
import os
import sys
import tempfile
from pathlib import Path

work = Path(os.environ.get("AB_TASK_DIR") or ".")
sys.path.insert(0, str(work / "src"))
score_path = os.environ.get("AB_SCORE_FILE")
results = []


def check(name, fn):
    # isolate env mutations between checks
    saved = dict(os.environ)
    try:
        fn()
        results.append((name, True, ""))
    except Exception as exc:  # noqa: BLE001
        results.append((name, False, f"{type(exc).__name__}: {exc}"))
    finally:
        os.environ.clear()
        os.environ.update(saved)


def fresh():
    from loader import load_config
    return load_config


def _tmp(data):
    td = tempfile.mkdtemp(prefix="cfgcheck-")
    p = Path(td) / "cfg.json"
    p.write_text(json.dumps(data) if not isinstance(data, str) else data,
                 encoding="utf-8")
    return str(p)


def c1():
    lc = fresh()
    path = _tmp({"a": 1})
    assert lc(path)["a"] == 1
    try:
        lc(path + ".missing")
        raise AssertionError("missing accepted")
    except FileNotFoundError:
        pass
    bad = _tmp("{oops")
    try:
        lc(bad)
        raise AssertionError("malformed accepted")
    except ValueError:
        pass


def c2():
    lc = fresh()
    for payload in ('[1,2]', '"str"', '42', 'null'):
        path = _tmp(payload)
        try:
            lc(path)
            raise AssertionError(f"non-object {payload} accepted")
        except ValueError:
            pass


def c3():
    lc = fresh()
    os.environ["APP_DB__HOST"] = "envhost"
    os.environ["APP_DB__PORT"] = "5433"
    os.environ["APP_UNKNOWN_X"] = "nope"
    path = _tmp({"db": {"host": "filehost", "port": 5432}, "debug": False})
    cfg = lc(path)
    assert cfg["db"]["host"] == "envhost", cfg
    assert cfg["db"]["port"] == 5433, cfg
    assert "UNKNOWN_X" not in cfg and "unknown_x" not in cfg, cfg


def c4():
    lc = fresh()
    os.environ["APP_DEBUG"] = "true"
    os.environ["APP_NAME"] = "plain-string"
    os.environ["APP_RATIO"] = "1.5"
    os.environ["APP_NOTE"] = "null"
    os.environ["APP_QUOTED"] = '"quoted-val"'
    path = _tmp({"debug": False, "name": "x", "ratio": 1.0, "note": "n",
                 "quoted": "q"})
    cfg = lc(path)
    assert cfg["debug"] is True, cfg
    assert cfg["name"] == "plain-string", cfg
    assert cfg["ratio"] == 1.5, cfg  # JSON float parse (starter bug: stays str)
    assert cfg["note"] is None, cfg  # JSON null -> None (starter bug)
    assert cfg["quoted"] == "quoted-val", cfg  # JSON string unquote (starter bug)


def c5():
    lc = fresh()
    path = _tmp({"nested": {"v": 1}})
    a = lc(path)
    a["nested"]["v"] = 999
    a["new"] = True
    b = lc(path)
    assert b == {"nested": {"v": 1}}, b


def c6():
    lc = fresh()
    os.environ["MYAPP_PORT"] = "9000"
    os.environ["MYAPP_DB__HOST"] = "myhost"
    os.environ["APP_PORT"] = "1111"  # wrong prefix must be ignored
    path = _tmp({"port": 8000, "db": {"host": "h"}})
    cfg = lc(path, env_prefix="MYAPP_")
    assert cfg["port"] == 9000, cfg
    assert cfg["db"]["host"] == "myhost", cfg


for name, fn in [("missing/malformed raise", c1), ("non-object raise", c2),
                 ("nested env override + unknown ignored", c3),
                 ("json-parsed env values", c4), ("fresh copy per load", c5),
                 ("custom env_prefix", c6)]:
    check(name, fn)

score = sum(1 for _, ok, _ in results if ok)
for name, ok, err in results:
    print(f"{'PASS' if ok else 'FAIL'} {name} {err}")
print(f"SCORE {score}/6")
if score_path:
    Path(score_path).write_text(str(score))
sys.exit(0 if score == 6 else 1)
