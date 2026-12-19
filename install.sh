#!/usr/bin/env bash
# Install the HepAI provider + companion portal plugin into Hermes.
# Usage: ./install.sh   (HERMES_HOME overrides ~/.hermes)
set -euo pipefail

HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROVIDER_DIR="$HERMES_HOME/plugins/model-providers/hepai"
PORTAL_DIR="$HERMES_HOME/plugins/hepai-portal"

mkdir -p "$PROVIDER_DIR/tests" "$PORTAL_DIR/tests"

cp "$SRC/__init__.py" "$SRC/catalog.py" "$SRC/probe_cli.py" "$SRC/plugin.yaml" \
   "$SRC/README.md" "$SRC/README.zh-CN.md" "$SRC/MAINTENANCE.md" "$SRC/LICENSE" "$PROVIDER_DIR/"
cp "$SRC/tests/"*.py "$PROVIDER_DIR/tests/"

cp "$SRC/hepai-portal/"*.py "$SRC/hepai-portal/plugin.yaml" "$PORTAL_DIR/"
cp "$SRC/hepai-portal/tests/"*.py "$PORTAL_DIR/tests/"

echo "installed:"
echo "  provider → $PROVIDER_DIR"
echo "  portal   → $PORTAL_DIR"
echo
echo "Next:"
echo "  1. put HEPAI_API_KEY in $HERMES_HOME/.env (or environment)"
echo "  2. hermes plugins enable hepai-portal   # standalone companion (if not already enabled)"
echo "  3. hermes hepai-login                   # optional website SSO for details + settlement"
echo "  4. hermes hepai-refresh"
