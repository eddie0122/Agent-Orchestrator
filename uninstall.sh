#!/usr/bin/env bash
# Remove what install.sh linked. Keeps opencode, Claude Code, tmux, your config
# (~/.config/aaagent) and every project's .aaagent/ folder.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

realpath_portable() {
  python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1"
}

remove_link() {
  if [ -L "$1" ] && [ "$(realpath_portable "$1")" = "$(realpath_portable "$2")" ]; then
    rm "$1" && echo "removed $1"
  fi
}

remove_link "$HOME/.local/bin/aaagent" "$ROOT/bin/aaagent"
for f in "$ROOT"/opencode/agents/*.md; do
  remove_link "$HOME/.config/opencode/agents/$(basename "$f")" "$f"
done
command -v opencode >/dev/null && opencode reload >/dev/null 2>&1 || true

# VSCode extension (local `code`, the macOS app bundle, or every VSCode server install that has it)
code_cli="$(command -v code || true)"
for cli in "$code_cli" \
  "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code" \
  "$HOME/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code" \
  "$HOME"/.vscode-server/cli/servers/*/server/bin/code-server "$HOME"/.vscode-server/bin/*/bin/code-server; do
  [ -x "$cli" ] || continue
  if "$cli" --list-extensions 2>/dev/null | grep -qx "local.aaagent"; then
    "$cli" --uninstall-extension local.aaagent >/dev/null 2>&1 && echo "removed VSCode extension local.aaagent"
    break
  fi
done
echo "aaagent unlinked. The PATH line added to your shell rc file (~/.bashrc, ~/.zshrc or ~/.bash_profile) and ~/.config/aaagent/ were left in place."
