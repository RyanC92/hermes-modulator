"""loader.py — JSON config loader with env overrides (starter)."""
import copy
import json
import os
from pathlib import Path


def load_config(path: str, env_prefix: str = "APP_") -> dict:
    """Load JSON config from path, then apply env overrides.

    Contract:
    - Missing file raises FileNotFoundError. Malformed JSON raises ValueError.
    - Top-level JSON must be an object, else ValueError.
    - Env override: for each key in config, APP_<KEY> (uppercased, nested
      keys joined with __) overrides if present. Values parse via JSON
      (json.loads): "true"->True, "42"->42, "1.5"->1.5, "null"->None,
      quoted strings "\"x\""->x; unparseable values stay raw strings.
    - New env keys not in config are ignored (no namespace pollution).
    - Returns a NEW dict; the parsed file dict is not mutated in place
      across calls.
    """
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("top-level config must be a JSON object")

    def _parse(raw: str):
        """BUG (starter): only 'true'/'false' (any case) and plain ints are
        parsed; floats, 'null', and malformed values mishandled (see spec)."""
        low = raw.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
        try:
            return int(raw)
        except ValueError:
            return raw

    def apply_overrides(cfg: dict, prefix: str, env) -> dict:
        # output dict, apply environment
        out = copy.deepcopy(cfg)
        for key, val in cfg.items():
            env_key = f"{prefix}{key.upper()}"
            if isinstance(val, dict):
                out[key] = apply_overrides(val, env_key + "__", env)
            elif env_key in env:
                out[key] = _parse(env[env_key])
        return out

    return apply_overrides(data, env_prefix, os.environ)
