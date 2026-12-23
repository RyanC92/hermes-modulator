# Config loader hardening

`load_config` needs the hardening in its docstring:

- REQ-1: missing file -> FileNotFoundError; malformed JSON -> ValueError.
- REQ-2: non-object top level (list/string/number) -> ValueError.
- REQ-3: env overrides apply recursively (nested keys via `__`), existing
  keys only; unknown APP_* keys are ignored.
- REQ-4: override values parse as JSON when possible ("true"->True,
  "42"->42), else stay strings.
- REQ-5: returned dict is a fresh copy — mutating it must not affect a
  second load of the same file.
- REQ-6: custom `env_prefix` is honored for top-level and nested keys.

Acceptance & Verification: `python3 -m pytest tests/ -q` plus tests for
REQ-3/4/5/6 with monkeypatched env.
