#!/bin/sh
# Install a verified Lore release from GitHub Releases using uv.
# Usage: sh scripts/install.sh [--version X.Y.Z]

set -eu

REPO="meteciftci/lore"
PACKAGE_NAME="lore_memory"
UV_DOCS="https://docs.astral.sh/uv/getting-started/installation/"
VERSION=""

die() {
    printf 'install.sh: %s\n' "$1" >&2
    exit 1
}

usage() {
    cat <<'EOF'
Usage: sh scripts/install.sh [--version X.Y.Z]

Download a Lore release wheel and SHA256SUMS from GitHub Releases over HTTPS,
verify the SHA-256 checksum, and install Lore with `uv tool install`.
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --version)
            [ "$#" -ge 2 ] || die "--version requires an X.Y.Z argument."
            VERSION="$2"
            shift 2
            ;;
        --version=*)
            VERSION="${1#--version=}"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "Unknown argument: $1"
            ;;
    esac
done

OS_NAME="$(uname -s 2>/dev/null || printf 'unknown')"
case "$OS_NAME" in
    Linux|Darwin) ;;
    *)
        die "Unsupported platform ($OS_NAME). Lore supports Linux and macOS (on Windows, use WSL2)."
        ;;
esac

if ! command -v uv >/dev/null 2>&1; then
    printf 'install.sh: uv is required but was not found on PATH.\n' >&2
    printf 'Install uv from %s and re-run this script.\n' "$UV_DOCS" >&2
    exit 1
fi

command -v curl >/dev/null 2>&1 || die "curl is required but was not found on PATH."

if command -v sha256sum >/dev/null 2>&1; then
    HASH_TOOL="sha256sum"
elif command -v shasum >/dev/null 2>&1; then
    HASH_TOOL="shasum"
else
    die "Neither sha256sum nor shasum was found on PATH."
fi

is_valid_version() {
    printf '%s\n' "$1" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$'
}

if [ -n "$VERSION" ]; then
    VERSION="${VERSION#v}"
    is_valid_version "$VERSION" || die "Invalid version '$VERSION'; expected X.Y.Z."
fi

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/lore-install.XXXXXX")"
cleanup() {
    rm -rf "$WORK_DIR"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [ -z "$VERSION" ]; then
    API_URL="https://api.github.com/repos/${REPO}/releases/latest"
    META_FILE="${WORK_DIR}/release.json"
    curl --fail --silent --show-error --location \
        --proto '=https' --tlsv1.2 --max-redirs 5 \
        -H "Accept: application/vnd.github+json" \
        -H "User-Agent: lore-installer" \
        "$API_URL" -o "$META_FILE" || die "Could not fetch latest release metadata."
    TAG="$(sed -n 's/.*"tag_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$META_FILE" | head -n 1)"
    case "$TAG" in
        v*) VERSION="${TAG#v}" ;;
        *) die "Unexpected release tag '${TAG}'." ;;
    esac
    is_valid_version "$VERSION" || die "Unexpected release version '${VERSION}'."
fi

TAG="v${VERSION}"
WHEEL="${PACKAGE_NAME}-${VERSION}-py3-none-any.whl"
BASE_URL="https://github.com/${REPO}/releases/download/${TAG}"
SUMS_FILE="${WORK_DIR}/SHA256SUMS"
WHEEL_FILE="${WORK_DIR}/${WHEEL}"

printf 'Downloading Lore %s...\n' "$VERSION"
curl --fail --silent --show-error --location \
    --proto '=https' --tlsv1.2 --max-redirs 5 \
    -H "User-Agent: lore-installer" \
    "${BASE_URL}/SHA256SUMS" -o "$SUMS_FILE" || die "Could not download SHA256SUMS for ${TAG}."

curl --fail --silent --show-error --location \
    --proto '=https' --tlsv1.2 --max-redirs 5 \
    -H "User-Agent: lore-installer" \
    "${BASE_URL}/${WHEEL}" -o "$WHEEL_FILE" || die "Could not download ${WHEEL} for ${TAG}."

EXPECTED="$(
    awk -v target="$WHEEL" '
        /^[[:space:]]*$/ { next }
        {
            hash = $1
            line = $0
            sub(/^[0-9a-fA-F]{64}[[:space:]]+\*?/, "", line)
            if (line == target) {
                count++
                found = hash
            }
        }
        END {
            if (count == 1) print found
        }
    ' "$SUMS_FILE" | tr 'A-F' 'a-f'
)"

printf '%s\n' "$EXPECTED" | grep -Eq '^[0-9a-f]{64}$' || \
    die "SHA256SUMS does not contain a unique valid digest for ${WHEEL}."

if [ "$HASH_TOOL" = "sha256sum" ]; then
    ACTUAL="$(sha256sum "$WHEEL_FILE" | awk '{print $1}' | tr 'A-F' 'a-f')"
else
    ACTUAL="$(shasum -a 256 "$WHEEL_FILE" | awk '{print $1}' | tr 'A-F' 'a-f')"
fi

if [ "$ACTUAL" != "$EXPECTED" ]; then
    die "SHA-256 checksum mismatch for ${WHEEL} (expected ${EXPECTED}, got ${ACTUAL})."
fi

printf 'Checksum verified (%s).\n' "$WHEEL"

if [ -n "${LORE_STATE_DIR:-}" ]; then
    STATE_DIR="$LORE_STATE_DIR"
elif [ "$OS_NAME" = "Darwin" ]; then
    STATE_DIR="${HOME}/Library/Application Support/lore"
else
    STATE_DIR="${XDG_DATA_HOME:-${HOME}/.local/share}/lore"
fi
WHEELS_DIR="${STATE_DIR}/wheels"
[ ! -L "$WHEELS_DIR" ] || die "Refusing to use symlinked wheel directory: $WHEELS_DIR"
mkdir -p "$STATE_DIR" "$WHEELS_DIR"
chmod 700 "$STATE_DIR" "$WHEELS_DIR"

DEST_WHEEL="${WHEELS_DIR}/${WHEEL}"
[ ! -L "$DEST_WHEEL" ] || die "Refusing to overwrite symlinked wheel: $DEST_WHEEL"
STAGED_WHEEL="${WHEELS_DIR}/.${WHEEL}.tmp.$$"
cp "$WHEEL_FILE" "$STAGED_WHEEL"
chmod 600 "$STAGED_WHEEL"
mv -f "$STAGED_WHEEL" "$DEST_WHEEL"

uv tool install --force --python-preference only-managed --python 3.13 "$DEST_WHEEL"

printf '\nLore %s is installed.\n\nNext steps:\n' "$VERSION"
if ! command -v lore >/dev/null 2>&1; then
    printf '  uv tool update-shell   # then reopen your shell so `lore` is on PATH\n'
fi
printf '  lore --version\n'
printf '  lore init\n'
printf '  lore totp setup\n'
if [ "$OS_NAME" = "Linux" ]; then
    printf '  lore service install   # or run `lore serve` in the foreground\n'
else
    printf '  lore serve             # runs Lore in the foreground on macOS\n'
fi
printf '  lore agents install\n'
