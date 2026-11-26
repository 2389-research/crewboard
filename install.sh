#!/bin/sh
# Install crew: one python3 file, standard library only, nothing runs as root.
#
#   curl -fsSL https://raw.githubusercontent.com/2389-research/crewboard/main/install.sh | sh
#
# $CREW_INSTALL_DIR  where the command lands (default: ~/.local/bin)
# $CREW_INSTALL_REF  git ref to download from (default: main; set v0.1.0 to pin)
set -eu

REF="${CREW_INSTALL_REF:-main}"
URL="https://raw.githubusercontent.com/2389-research/crewboard/${REF}/crew.py"
DEST_DIR="${CREW_INSTALL_DIR:-$HOME/.local/bin}"
DEST="$DEST_DIR/crew"

command -v python3 >/dev/null 2>&1 || { echo "install: python3 is required" >&2; exit 1; }

mkdir -p "$DEST_DIR"
TMP="$(mktemp "${TMPDIR:-/tmp}/crew.XXXXXX")"
trap 'rm -f "$TMP"' EXIT HUP INT TERM

curl -fsSL "$URL" -o "$TMP" || { echo "install: could not download $URL" >&2; exit 1; }
chmod 755 "$TMP"
mv "$TMP" "$DEST"

echo "installed $DEST ($("$DEST" --version))"
case ":$PATH:" in
    *":$DEST_DIR:"*) ;;
    *) echo "note: $DEST_DIR is not on PATH — add it, e.g. export PATH=\"$DEST_DIR:\$PATH\"" ;;
esac
