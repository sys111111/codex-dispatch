#!/usr/bin/env bash
set -euo pipefail

REPO_SLUG="sys111111/codex-dispatch"
REF="main"
TARGET=""
WORKSPACE=""
CONFIGURE_CODEX=0
UNINSTALL=0
RUN_DOCTOR=1

usage() {
  cat <<'EOF'
Usage: install.sh [OPTIONS]

Install, update, or uninstall the Antigravity `codex-dispatch` skill.

Options:
  --workspace <dir>   Install into <dir>/.agents/skills/codex-dispatch (project-scoped)
  --dir <path>        Install into an exact target directory
  --ref <branch|tag>  Git branch or tag to install from (default: main)
  --configure-codex   Back up ~/.codex/config.toml and set model="gpt-6.2-astra",
                      model_reasoning_effort="xhigh"
  --no-doctor         Skip post-install `cx.py doctor` check
  --uninstall         Remove the installed codex-dispatch skill directory
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --workspace)
      [[ $# -ge 2 ]] || { echo "Error: --workspace requires a directory" >&2; exit 2; }
      WORKSPACE="$2"
      shift 2
      ;;
    --dir)
      [[ $# -ge 2 ]] || { echo "Error: --dir requires a path" >&2; exit 2; }
      TARGET="$2"
      shift 2
      ;;
    --ref)
      [[ $# -ge 2 ]] || { echo "Error: --ref requires a branch or tag" >&2; exit 2; }
      REF="$2"
      shift 2
      ;;
    --configure-codex)
      CONFIGURE_CODEX=1
      shift
      ;;
    --no-doctor)
      RUN_DOCTOR=0
      shift
      ;;
    --uninstall)
      UNINSTALL=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -n "$TARGET" && -n "$WORKSPACE" ]]; then
  echo "Error: --dir and --workspace cannot be used together" >&2
  exit 2
fi

if [[ -z "$TARGET" ]]; then
  if [[ -n "$WORKSPACE" ]]; then
    TARGET="${WORKSPACE%/}/.agents/skills/codex-dispatch"
  else
    BASE_SKILLS="${ANTIGRAVITY_SKILLS_DIR:-$HOME/.gemini/config/skills}"
    TARGET="${BASE_SKILLS%/}/codex-dispatch"
  fi
fi

if [[ "$UNINSTALL" -eq 1 ]]; then
  if [[ -d "$TARGET" ]]; then
    rm -rf "$TARGET"
    echo "Removed $TARGET"
  else
    echo "Nothing to remove at $TARGET"
  fi
  exit 0
fi

TMP_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/codex-dispatch-install.XXXXXX")"
trap 'rm -rf "$TMP_ROOT"' EXIT

SRC_DIR=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [[ -f "$SCRIPT_DIR/SKILL.md" && -f "$SCRIPT_DIR/scripts/cx.py" ]]; then
    SRC_DIR="$SCRIPT_DIR"
  fi
fi

if [[ -z "$SRC_DIR" && -f "$PWD/SKILL.md" && -f "$PWD/scripts/cx.py" ]]; then
  SRC_DIR="$PWD"
fi

if [[ -z "$SRC_DIR" ]]; then
  TARBALL="$TMP_ROOT/repo.tar.gz"
  ARCHIVE_DIR="$TMP_ROOT/extracted"
  mkdir -p "$ARCHIVE_DIR"
  echo "Downloading ${REPO_SLUG} (${REF})..."
  if command -v curl >/dev/null 2>&1 && curl -fsSL "https://github.com/${REPO_SLUG}/archive/refs/heads/${REF}.tar.gz" -o "$TARBALL" 2>/dev/null; then
    tar -xzf "$TARBALL" -C "$ARCHIVE_DIR"
    SRC_DIR="$(find "$ARCHIVE_DIR" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  elif command -v git >/dev/null 2>&1; then
    git clone --depth 1 --branch "$REF" "https://github.com/${REPO_SLUG}.git" "$TMP_ROOT/repo"
    SRC_DIR="$TMP_ROOT/repo"
  else
    echo "Error: failed to download ${REPO_SLUG}; ensure curl or git is available." >&2
    exit 1
  fi
fi

if [[ ! -f "$SRC_DIR/SKILL.md" || ! -f "$SRC_DIR/scripts/cx.py" ]]; then
  echo "Error: invalid codex-dispatch source at $SRC_DIR" >&2
  exit 1
fi

STAGE_DIR="$TMP_ROOT/stage"
mkdir -p "$STAGE_DIR/references" "$STAGE_DIR/scripts"

cp "$SRC_DIR/SKILL.md" "$STAGE_DIR/SKILL.md"
[[ -f "$SRC_DIR/README.md" ]] && cp "$SRC_DIR/README.md" "$STAGE_DIR/README.md"
[[ -f "$SRC_DIR/LICENSE" ]] && cp "$SRC_DIR/LICENSE" "$STAGE_DIR/LICENSE"
[[ -f "$SRC_DIR/install.sh" ]] && cp "$SRC_DIR/install.sh" "$STAGE_DIR/install.sh"
cp "$SRC_DIR/references/task-card.md" "$STAGE_DIR/references/task-card.md"
cp "$SRC_DIR/references/result.schema.json" "$STAGE_DIR/references/result.schema.json"
cp "$SRC_DIR/scripts/cx.py" "$STAGE_DIR/scripts/cx.py"
cp "$SRC_DIR/scripts/selftest.py" "$STAGE_DIR/scripts/selftest.py"

find "$STAGE_DIR" \( -name "__pycache__" -o -name "*.pyc" -o -name ".DS_Store" \) -exec rm -rf {} + 2>/dev/null || true
chmod +x "$STAGE_DIR/scripts/cx.py" "$STAGE_DIR/scripts/selftest.py"
[[ -f "$STAGE_DIR/install.sh" ]] && chmod +x "$STAGE_DIR/install.sh"

mkdir -p "$(dirname "$TARGET")"
BACKUP_TARGET=""
if [[ -e "$TARGET" ]]; then
  BACKUP_TARGET="${TARGET}.old.$$"
  mv "$TARGET" "$BACKUP_TARGET"
fi
if mv "$STAGE_DIR" "$TARGET"; then
  [[ -n "$BACKUP_TARGET" ]] && rm -rf "$BACKUP_TARGET"
else
  [[ -n "$BACKUP_TARGET" ]] && mv "$BACKUP_TARGET" "$TARGET"
  echo "Error: failed to install into $TARGET" >&2
  exit 1
fi

echo "Installed codex-dispatch to: $TARGET"

if [[ "$CONFIGURE_CODEX" -eq 1 ]]; then
  CODEX_CFG="$HOME/.codex/config.toml"
  mkdir -p "$(dirname "$CODEX_CFG")"
  if [[ -f "$CODEX_CFG" ]]; then
    BAK="${CODEX_CFG}.bak.$(date +%Y%m%d%H%M%S)"
    cp "$CODEX_CFG" "$BAK"
    echo "Backed up Codex config to: $BAK"
  fi
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$CODEX_CFG" <<'PY'
import re
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
text = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
lines = text.splitlines()

# Only replace top-level keys before the first [table] section.
first_section = next((i for i, l in enumerate(lines) if l.lstrip().startswith("[")), len(lines))
head = lines[:first_section]
tail = lines[first_section:]

def upsert(block, key, value_literal):
    pat = re.compile(rf"^\s*{re.escape(key)}\s*=")
    out = []
    replaced = False
    for line in block:
        if not replaced and pat.match(line):
            out.append(f"{key} = {value_literal}")
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.insert(0, f"{key} = {value_literal}")
    return out

head = upsert(head, "model_reasoning_effort", '"xhigh"')
head = upsert(head, "model", '"gpt-6.2-astra"')
new_text = "\n".join(head + tail).rstrip() + "\n"
cfg_path.write_text(new_text, encoding="utf-8")
PY
    echo "Updated $CODEX_CFG -> model=\"gpt-6.2-astra\", model_reasoning_effort=\"xhigh\""
  else
    echo "Warning: python3 not found; skipped --configure-codex update." >&2
  fi
fi

if [[ "$RUN_DOCTOR" -eq 1 ]]; then
  if command -v python3 >/dev/null 2>&1; then
    DOCTOR_ROOT="$TMP_ROOT/doctor-ledger"
    echo "Running environment check (cx.py doctor)..."
    if ! python3 "$TARGET/scripts/cx.py" --root "$DOCTOR_ROOT" doctor; then
      echo "Warning: cx.py doctor reported missing prerequisites. Ensure Codex CLI is installed and run 'codex login'." >&2
    fi
  else
    echo "Warning: python3 not found; install Python 3.9+ to run cx.py." >&2
  fi
fi

cat <<'EOF'

Done! Try asking Antigravity (e.g. Gemini 4 Neon):
  "用 codex-dispatch，你先做 Plan 和文件调研，确认方案后派 Codex CLI 在终端改代码并跑测试。"
EOF
