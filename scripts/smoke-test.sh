#!/usr/bin/env bash
# End-to-end Pi CLI smoke test for @pathguided/pi-modulator in an isolated
# temporary PI_CODING_AGENT_DIR (never reads or modifies your real ~/.pi/agent).
#
#   npm run smoke
#   scripts/smoke-test.sh [--keep]

set -euo pipefail

KEEP=0
while [ $# -gt 0 ]; do
  case "$1" in
    --keep) KEEP=1; shift ;;
    -h|--help)
      echo "Usage: scripts/smoke-test.sh [--keep]"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/pi-modulator-smoke.XXXXXX")"
cleanup() {
  if [ "$KEEP" = 1 ]; then
    echo "Kept smoke-test workspace: $WORK"
  else
    rm -rf "$WORK"
  fi
}
trap cleanup EXIT

step() { printf '\n== %s\n' "$*"; }
pass() { printf '   ok: %s\n' "$*"; }
fail() { printf '   FAILED: %s\n' "$*" >&2; exit 1; }

step "Prerequisites"
for tool in git node pi; do
  command -v "$tool" >/dev/null || fail "$tool is not on PATH"
done
node -e 'const [a,b]=process.versions.node.split(".").map(Number); process.exit(a>22||(a===22&&b>=19)?0:1)' \
  || fail "Node $(node -v) is too old; Pi requires >= 22.19.0"
pass "node $(node -v), pi $(pi --version 2>/dev/null | tail -1), $(uname -sm)"

export PI_CODING_AGENT_DIR="$WORK/agent"
mkdir -p "$PI_CODING_AGENT_DIR"
PROJECT_DIR="$WORK/project"
mkdir -p "$PROJECT_DIR"

check_flags() {
  local help_out="$1"
  for flag in --modulator-profile --modulator-sha256 --modulator-role --modulator-spec; do
    printf '%s\n' "$help_out" | grep -q -- "$flag" || fail "missing expected CLI flag $flag"
  done
}

step "1. pi -e ./extensions/modulator.ts --help registers all modulator flags"
HELP_E="$(cd "$REPO_DIR" && pi --offline --no-extensions -e ./extensions/modulator.ts --help 2>&1)"
check_flags "$HELP_E"
pass "all 4 flags registered (--modulator-profile, --modulator-sha256, --modulator-role, --modulator-spec)"

step "2. pi install <abs-path-to-repo> installs cleanly and appears in pi list"
pi install "$REPO_DIR" > "$WORK/install.log" 2>&1 || { cat "$WORK/install.log"; fail "pi install $REPO_DIR"; }
LIST_OUT="$(pi list 2>&1)"
printf '%s\n' "$LIST_OUT" | grep -q "$REPO_DIR" || { printf '%s\n' "$LIST_OUT"; fail "pi list did not show $REPO_DIR"; }
HELP_INSTALLED="$(cd "$PROJECT_DIR" && pi --offline --help 2>&1)"
check_flags "$HELP_INSTALLED"
pass "installed cleanly, listed by pi list, and registered CLI flags globally in isolated agentDir"

step "3. Non-interactive load check: extension + all 3 skills load with 0 errors"
(cd "$REPO_DIR" && node --input-type=module -e '
import { loadHostPi } from "./demo/run-demo.mjs";

const cwd = process.argv[1];
const agentDir = process.argv[2];
const { piAgent } = await loadHostPi();

const loader = new piAgent.DefaultResourceLoader({ cwd, agentDir });
await loader.reload();

const extResult = loader.getExtensions();
if (extResult.errors.length > 0) {
  console.error("Extension load errors:", extResult.errors);
  process.exit(1);
}
const hasModulatorExt = extResult.extensions.some(e => e.path.endsWith("extensions/modulator.ts"));
if (!hasModulatorExt) {
  console.error("extensions/modulator.ts was not loaded from installed package. Loaded:", extResult.extensions.map(e => e.path));
  process.exit(1);
}

const skillResult = loader.getSkills();
const skillErrors = (skillResult.diagnostics ?? []).filter(d => d.severity === "error" || d.type === "error");
if (skillErrors.length > 0) {
  console.error("Skill load errors:", skillErrors);
  process.exit(1);
}
const loadedSkills = new Set(skillResult.skills.map(s => s.name));
const expectedSkills = ["modulator-spec", "modulator-build", "modulator-review"];
for (const name of expectedSkills) {
  if (!loadedSkills.has(name)) {
    console.error(`Missing expected skill ${name}. Loaded:`, [...loadedSkills]);
    process.exit(1);
  }
}

const ext = extResult.extensions.find(e => e.path.endsWith("extensions/modulator.ts"));
const expectedTools = ["modulator_artifact", "modulator_complete_build", "modulator_complete_review"];
for (const tool of expectedTools) {
  if (!ext.tools.has(tool)) {
    console.error(`Missing expected tool ${tool}. Registered:`, [...ext.tools.keys()]);
    process.exit(1);
  }
}
if (!ext.commands.has("modulator")) {
  console.error("Missing /modulator command");
  process.exit(1);
}
console.log(`Loaded extension (${ext.tools.size} tools, ${ext.flags.size} flags, /modulator) + skills: ${expectedSkills.join(", ")}`);
' "$PROJECT_DIR" "$PI_CODING_AGENT_DIR")
pass "extension, tools, flags, /modulator command, and all 3 skills loaded with 0 errors"

step "4. pi remove cleans up cleanly"
pi remove "$REPO_DIR" > "$WORK/remove.log" 2>&1 || { cat "$WORK/remove.log"; fail "pi remove $REPO_DIR"; }
if (cd "$PROJECT_DIR" && pi --offline --help 2>&1 | grep -q -- '--modulator-profile'); then
  fail "extension flags still present after pi remove"
fi
pass "removed cleanly"

step "Smoke test passed"
