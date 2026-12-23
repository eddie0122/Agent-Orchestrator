#!/usr/bin/env bash
# aaagent one-shot installer. Safe to re-run.
#   ./install.sh                    ask which assistants to install, then install what is missing
#   ./install.sh --assistants LIST  choose assistants (claude,google,opencode, all, none)
#   ./install.sh --no-login         skip the login prompts
#   ./install.sh --no-tmux          skip installing tmux
#   ./install.sh --no-vscode        skip installing the VSCode extension
#   ./install.sh -h                 show this help
set -euo pipefail

IS_MACOS=0
if [ "$(uname -s)" = "Darwin" ]; then IS_MACOS=1; fi

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$HOME/.local/bin"
OC_AGENTS="$HOME/.config/opencode/agents"
AAAGENT_CONFIG_DIR="$HOME/.config/aaagent"
WANT_TMUX=1
WANT_VSCODE=1
WANT_LOGIN=1
ASSISTANTS_FLAG=""
bad_assistants_value() {
  echo "--assistants requires a value (claude,google,opencode, all, none)" >&2
  exit 2
}
while [ $# -gt 0 ]; do
  case "$1" in
    --no-tmux) WANT_TMUX=0 ;;
    --no-vscode) WANT_VSCODE=0 ;;
    --no-login) WANT_LOGIN=0 ;;
    --assistants=*)
      ASSISTANTS_FLAG="${1#--assistants=}"
      case "$ASSISTANTS_FLAG" in ""|--*) bad_assistants_value ;; esac
      ;;
    --assistants)
      [ $# -ge 2 ] || bad_assistants_value
      ASSISTANTS_FLAG="$2"
      case "$ASSISTANTS_FLAG" in ""|--*) bad_assistants_value ;; esac
      shift
      ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
ok()   { printf '  \033[32mok\033[0m   %s\n' "$*"; }
warn() { printf '  \033[33mwarn\033[0m %s\n' "$*"; }
die()  { printf '  \033[31mFAIL\033[0m %s\n' "$*" >&2; exit 1; }
interactive() { [ -t 0 ] && [ -t 1 ]; }
realpath_portable() {
  python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1"
}
STEP=0; STEPS=10
step() { STEP=$((STEP + 1)); bold "$STEP/$STEPS $*"; }
assistant_info() {
  case "$1" in
    claude)   BIN="claude";   LABEL="Claude";   URL="https://claude.ai/install.sh"; LOGIN_CMD="claude auth login" ;;
    google)   BIN="agy";      LABEL="Google";   URL="https://antigravity.google/cli/install.sh"; LOGIN_CMD="agy login" ;;
    opencode) BIN="opencode"; LABEL="Opencode"; URL="https://opencode.ai/install"; LOGIN_CMD="opencode auth login" ;;
  esac
}
installed_list() {
  INSTALLED=""
  for _pair in claude:claude agy:google opencode:opencode; do
    _name="${_pair%%:*}"
    _assistant="${_pair#*:}"
    if command -v "$_name" >/dev/null; then
      case "$INSTALLED" in
        "") INSTALLED="$_assistant" ;;
        *) INSTALLED="$INSTALLED,$_assistant" ;;
      esac
    fi
  done
}
logged_in() {
  case "$1" in
    claude)   "$BIN" auth status 2>/dev/null </dev/null | grep -q '"loggedIn": true' ;;
    google)   "$BIN" login --status </dev/null >/dev/null 2>&1 ;;
    opencode) "$BIN" auth list 2>/dev/null </dev/null | grep -q "OpenCode Go" ;;
    *) return 1 ;;
  esac
}
export PATH="$BIN_DIR:$HOME/.opencode/bin:$PATH"
if [ "$IS_MACOS" = 1 ]; then
  # AAAGENT_INSTALL_BREW_DIRS lets tests hide the machine's real tools.
  for _dir in ${AAAGENT_INSTALL_BREW_DIRS-/opt/homebrew/bin /usr/local/bin}; do
    case ":$PATH:" in
      *":$_dir:"*) ;;
      *) if [ -d "$_dir" ]; then PATH="$PATH:$_dir"; fi ;;
    esac
  done
  export PATH
fi

step "prerequisites"
command -v python3 >/dev/null || die "python3 is required"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || die "python 3.11+ is required (found $(python3 --version))"
ok "$(python3 --version)"
command -v git >/dev/null || die "git is required"
ok "$(git --version)"
command -v curl >/dev/null || die "curl is required"

step "choose coding assistants"
installed_list
set -- select "--installed=$INSTALLED"
if [ -n "$ASSISTANTS_FLAG" ]; then
  set -- "$@" "--assistants=$ASSISTANTS_FLAG"
fi
rc=0
SELECTED="$(PYTHONPATH="$ROOT/lib" python3 -m aaagent.installer "$@")" || rc=$?
if [ "$rc" = 130 ]; then
  echo "cancelled; nothing was installed" >&2
  exit 130
elif [ "$rc" != 0 ]; then
  exit "$rc"
fi
if [ -n "$SELECTED" ]; then
  ok "selected: $SELECTED"
else
  ok "none selected"
fi

step "install the selected assistants"
for name in claude google opencode; do
  case ",$SELECTED," in *,"$name",*) ;; *) continue ;; esac
  assistant_info "$name"
  if command -v "$BIN" >/dev/null; then
    ok "$BIN $("$BIN" --version 2>/dev/null | head -1)"
    continue
  fi
  echo "  installing $LABEL ($BIN)…"
  installed_ok=0
  if curl -fsSL "$URL" | bash; then
    hash -r
    if command -v "$BIN" >/dev/null; then installed_ok=1; fi
  fi
  if [ "$installed_ok" = 1 ]; then
    ok "$BIN $("$BIN" --version 2>/dev/null | head -1)"
  else
    warn "could not install $BIN; install it by hand: curl -fsSL $URL | bash"
    if [ "$name" = claude ]; then
      warn "aaagent will fall back to the VSCode extension's bundled claude if present"
    fi
  fi
done

step "log in to the selected assistants"
for name in claude google opencode; do
  case ",$SELECTED," in *,"$name",*) ;; *) continue ;; esac
  assistant_info "$name"
  if ! command -v "$BIN" >/dev/null; then
    warn "$BIN not found; run '$LOGIN_CMD' after installing it"
    continue
  fi
  if logged_in "$name"; then
    ok "logged in to $LABEL"
    continue
  fi
  do_login=0
  if [ "$WANT_LOGIN" = 1 ] && interactive; then
    printf '  Log in to %s now? [Y/n] ' "$LABEL"
    answer=""
    if IFS= read -r answer; then
      case "$answer" in
        ""|[yY]|[yY][eE][sS]) do_login=1 ;;
      esac
    fi
  fi
  if [ "$do_login" = 1 ]; then
    case "$name" in
      claude)   "$BIN" auth login ;;
      google)   "$BIN" login ;;
      opencode) "$BIN" auth login ;;
    esac && ok "logged in to $LABEL" || warn "login not completed; run '$LOGIN_CMD' later"
  else
    warn "not logged in to $LABEL; run '$LOGIN_CMD' later"
  fi
done

step "tmux (shows workers next to the chat)"
if command -v tmux >/dev/null; then
  ok "$(tmux -V)"
elif [ "$WANT_TMUX" = 0 ]; then
  warn "skipped (--no-tmux); workers will run in the background"
elif [ "$IS_MACOS" = 1 ] && command -v brew >/dev/null; then
  echo "  installing tmux with Homebrew…"
  if brew install tmux >/dev/null; then ok "$(tmux -V)"; else warn "tmux install failed; workers will run in the background"; fi
elif [ "$IS_MACOS" = 0 ] && command -v apt-get >/dev/null && { sudo -n true 2>/dev/null || interactive; }; then
  echo "  installing tmux with apt (sudo may ask for your password)…"
  if sudo apt-get install -y tmux >/dev/null; then ok "$(tmux -V)"; else warn "tmux install failed; workers will run in the background"; fi
elif [ "$IS_MACOS" = 1 ]; then
  warn "tmux not installed. Later: brew install tmux (Homebrew: https://brew.sh). Workers will run in the background meanwhile."
else
  warn "tmux not installed (needs sudo). Later: sudo apt-get install tmux. Workers will run in the background meanwhile."
fi

step "clean up the old 'aa' install"
# Links this repo created under earlier names (aa, aa-worker.md, ...) now point at nothing.
cleaned=0
for link in "$BIN_DIR"/* "$OC_AGENTS"/*; do
  [ -L "$link" ] || continue
  target="$(readlink "$link")"
  case "$target" in
    "$ROOT"/*) if [ ! -e "$target" ]; then rm "$link"; ok "removed stale link $link"; cleaned=1; fi ;;
  esac
done
OLD_CONFIG_DIR="$HOME/.config/auto-agent"
if [ -f "$OLD_CONFIG_DIR/config.toml" ] && [ ! -f "$AAAGENT_CONFIG_DIR/config.toml" ]; then
  mkdir -p "$AAAGENT_CONFIG_DIR"
  mv "$OLD_CONFIG_DIR/config.toml" "$AAAGENT_CONFIG_DIR/config.toml"
  rmdir "$OLD_CONFIG_DIR" 2>/dev/null || true
  ok "moved $OLD_CONFIG_DIR/config.toml → $AAAGENT_CONFIG_DIR/"
  cleaned=1
fi
[ "$cleaned" = 1 ] || ok "nothing to clean up"

WANT_OPENCODE=0
case ",$SELECTED," in *,opencode,*) WANT_OPENCODE=1 ;; esac
if [ "$WANT_OPENCODE" = 0 ] && command -v opencode >/dev/null; then WANT_OPENCODE=1; fi

step "worker agents for opencode"
if [ "$WANT_OPENCODE" = 1 ]; then
  mkdir -p "$OC_AGENTS"
  for f in "$ROOT"/opencode/agents/*.md; do
    ln -sfn "$f" "$OC_AGENTS/$(basename "$f")"
    ok "$(basename "$f" .md) → $OC_AGENTS"
  done
  opencode reload >/dev/null 2>&1 || true
else
  ok "skipped (opencode is not selected)"
fi

step "aaagent command"
mkdir -p "$BIN_DIR"
chmod +x "$ROOT/bin/aaagent" "$ROOT/claude/hooks/guard_edit.py" "$ROOT/claude/hooks/record_session.py"
existing="$(command -v aaagent || true)"
if [ -n "$existing" ] && [ "$(realpath_portable "$existing")" != "$(realpath_portable "$ROOT/bin/aaagent")" ]; then
  warn "another 'aaagent' exists at $existing; $BIN_DIR/aaagent will be used only if $BIN_DIR comes first in PATH"
fi
ln -sfn "$ROOT/bin/aaagent" "$BIN_DIR/aaagent"
ok "$BIN_DIR/aaagent → $ROOT/bin/aaagent"
if [ "$IS_MACOS" = 1 ]; then
  case "$(basename "${SHELL:-/bin/zsh}")" in
    bash) RC_FILE="$HOME/.bash_profile" ;;
    *) RC_FILE="$HOME/.zshrc" ;;
  esac
else
  RC_FILE="$HOME/.bashrc"
fi
MARK="# auto-agent: ~/.local/bin on PATH"
if ! grep -qF "$MARK" "$RC_FILE" 2>/dev/null; then
  printf '\n%s\ncase ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) export PATH="$HOME/.local/bin:$PATH" ;; esac\n' "$MARK" >> "$RC_FILE"
  ok "added ~/.local/bin to PATH in $RC_FILE"
fi

step "configuration"
installed_list
rc=0
CONFIG_OUT="$(PYTHONPATH="$ROOT/lib" python3 -m aaagent.installer init-config \
  --config="$AAAGENT_CONFIG_DIR/config.toml" --selected="$SELECTED" \
  --installed="$INSTALLED")" || rc=$?
if [ "$rc" = 0 ]; then
  ok "$CONFIG_OUT"
else
  warn "could not create $AAAGENT_CONFIG_DIR/config.toml; run 'PYTHONPATH=$ROOT/lib python3 -m aaagent.installer init-config --config=$AAAGENT_CONFIG_DIR/config.toml' later"
fi

step "VSCode extension"
# The VSCode CLI that installs into this machine's VSCode: a local `code`, the macOS
# app bundle's CLI, or the newest VSCode server (Remote-SSH) install.
find_vscode_cli() {
  if command -v code >/dev/null; then command -v code; return; fi
  local cli
  for cli in "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code" \
             "$HOME/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"; do
    if [ -x "$cli" ]; then echo "$cli"; return; fi
  done
  local lru="$HOME/.vscode-server/cli/servers/lru.json" srv
  if [ -f "$lru" ]; then
    srv="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[0])' "$lru" 2>/dev/null || true)"
    if [ -n "$srv" ] && [ -x "$HOME/.vscode-server/cli/servers/$srv/server/bin/code-server" ]; then
      echo "$HOME/.vscode-server/cli/servers/$srv/server/bin/code-server"; return
    fi
  fi
  ls -t "$HOME"/.vscode-server/cli/servers/*/server/bin/code-server "$HOME"/.vscode-server/bin/*/bin/code-server 2>/dev/null | head -1
}
if [ "$WANT_VSCODE" = 0 ]; then
  warn "skipped (--no-vscode)"
else
  VSCODE_CLI="$(find_vscode_cli || true)"
  if [ -z "$VSCODE_CLI" ]; then
    warn "VSCode not found on this machine; skipped. Connect with VSCode Remote-SSH once, then re-run install.sh."
  else
    VSIX="$(python3 "$ROOT/vscode/build_vsix.py")"
    if "$VSCODE_CLI" --install-extension "$VSIX" --force >/dev/null 2>&1; then
      ok "installed $(basename "$VSIX"). In VSCode run 'Developer: Reload Window' to load it."
    else
      warn "could not install $VSIX with $VSCODE_CLI; install it by hand: Extensions view → … → Install from VSIX"
    fi
  fi
fi

echo
bold "checking the installation"
"$ROOT/bin/aaagent" doctor || true
echo
bold "done. Open a new terminal (or run: source $RC_FILE), cd into a project, and run: aaagent"
