#!/bin/sh
# Install AgentCo from a GitHub Release, without cloning the repository.
#
#   curl -fsSL https://github.com/agentic-co/agentic-co-hub/releases/latest/download/install.sh | sh
#   curl -fsSL .../install.sh | sh -s -- --version v1.2.3 --with-postgres
#
# What it does: downloads the release wheel and SHA256SUMS, verifies the checksum, installs the wheel
# into its own virtualenv ($AGENTCO_HOME/venv), and links `agentco` and `hubctl` into a bin directory.
# What it never does: touch an existing hub instance, its keys, its data or any service definition.
# Re-running it is safe; it upgrades the install in place. To upgrade later: `hubctl upgrade`.
#
# Options:
#   --version vX.Y.Z   install this release instead of the latest
#   --with-postgres    also install the Postgres storage backend
#   --bin-dir DIR      where to link the commands (default ~/.local/bin)
#   --help
# Environment:
#   AGENTCO_HOME       install root (default ~/.agentco); the virtualenv is $AGENTCO_HOME/venv
#   AGENTCO_REPO       GitHub owner/name to fetch from (default agentic-co/agentic-co-hub)
#
# Needs: curl, sha256sum or shasum, and either uv or Python >= 3.12 with the venv module.

set -eu

REPO="${AGENTCO_REPO:-agentic-co/agentic-co-hub}"
HOME_DIR="${AGENTCO_HOME:-$HOME/.agentco}"
BIN_DIR="$HOME/.local/bin"
VERSION=""
EXTRAS="server,mcp"

say() { printf '%s\n' "$*"; }
die() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }

usage() { sed -n '2,/^# Needs:/p' "$0" 2>/dev/null | sed 's/^# \{0,1\}//' || true; }

while [ $# -gt 0 ]; do
    case "$1" in
        --version) [ $# -ge 2 ] || die "--version needs a value"; VERSION="$2"; shift 2 ;;
        --with-postgres) EXTRAS="$EXTRAS,postgres"; shift ;;
        --bin-dir) [ $# -ge 2 ] || die "--bin-dir needs a value"; BIN_DIR="$2"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown option: $1 (try --help)" ;;
    esac
done

command -v curl >/dev/null 2>&1 || die "curl is required"

# --- which release -----------------------------------------------------------------------------
if [ -z "$VERSION" ]; then
    # /releases/latest redirects to /releases/tag/<tag>: no API call, no rate limit.
    final="$(curl -fsSLI -o /dev/null -w '%{url_effective}' "https://github.com/$REPO/releases/latest")" ||
        die "could not look up the latest release of $REPO"
    VERSION="${final##*/}"
fi
case "$VERSION" in v[0-9]*.[0-9]*.[0-9]*) ;; *) die "'$VERSION' is not a release version (expected vX.Y.Z)" ;; esac
WHEEL="agentco-${VERSION#v}-py3-none-any.whl"
BASE="https://github.com/$REPO/releases/download/$VERSION"

# --- download and verify -----------------------------------------------------------------------
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT INT TERM

say "fetching $VERSION"
curl -fsSL -o "$TMP/SHA256SUMS" "$BASE/SHA256SUMS" || die "could not download $BASE/SHA256SUMS"
curl -fsSL -o "$TMP/$WHEEL" "$BASE/$WHEEL" || die "could not download $BASE/$WHEEL"

expected="$(awk -v f="$WHEEL" '{ n = $2; sub(/^\*/, "", n); if (n == f) { print $1; exit } }' "$TMP/SHA256SUMS")"
[ -n "$expected" ] || die "SHA256SUMS does not list $WHEEL"
if command -v sha256sum >/dev/null 2>&1; then
    actual="$(sha256sum "$TMP/$WHEEL" | awk '{print $1}')"
elif command -v shasum >/dev/null 2>&1; then
    actual="$(shasum -a 256 "$TMP/$WHEEL" | awk '{print $1}')"
else
    die "need sha256sum or shasum to verify the download"
fi
[ "$actual" = "$expected" ] || die "checksum mismatch for $WHEEL (expected $expected, got $actual); nothing installed"
say "checksum ok"

# --- install into a dedicated venv ---------------------------------------------------------------
VENV="$HOME_DIR/venv"
mkdir -p "$HOME_DIR"

if command -v uv >/dev/null 2>&1; then
    [ -x "$VENV/bin/python" ] || uv venv --seed --python 3.12 "$VENV"
    uv pip install --python "$VENV/bin/python" "$TMP/$WHEEL[$EXTRAS]"
else
    if [ ! -x "$VENV/bin/python" ]; then
        PY=""
        for cand in python3.14 python3.13 python3.12 python3; do
            if command -v "$cand" >/dev/null 2>&1 &&
                "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
                PY="$cand"
                break
            fi
        done
        [ -n "$PY" ] || die "Python >= 3.12 is required (or install uv, which can fetch one)"
        "$PY" -m venv "$VENV" || die "could not create a virtualenv (on Debian/Ubuntu: apt install python3-venv)"
    fi
    "$VENV/bin/python" -m pip install --quiet --upgrade "$TMP/$WHEEL[$EXTRAS]"
fi

# --- link the commands ---------------------------------------------------------------------------
mkdir -p "$BIN_DIR"
for cmd in agentco hubctl; do
    target="$BIN_DIR/$cmd"
    if [ -e "$target" ] && [ ! -L "$target" ]; then
        say "warning: $target exists and is not a link; left alone (use $VENV/bin/$cmd)"
        continue
    fi
    ln -sf "$VENV/bin/$cmd" "$target"
done

say "installed agentco ${VERSION#v} into $VENV"
case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) say "note: $BIN_DIR is not on your PATH; add it, or call $VENV/bin/hubctl directly" ;;
esac
say "next: hubctl init <name> --port <port>   (see docs/runbooks/install-and-upgrade.md)"
say "upgrade later with: hubctl upgrade"
