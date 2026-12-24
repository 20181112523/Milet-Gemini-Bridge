#!/usr/bin/env bash
set -euo pipefail
umask 077

DEFAULT_CHROME_ID="emacdnjklablpggjeffmmnmjpfdjieal"
REPO="${GEMINI_BRIDGE_REPO:-20181112523/Milet-Gemini-Bridge}"
VERSION="${GEMINI_BRIDGE_VERSION:-}"
SOURCE_DIR="${GEMINI_BRIDGE_SOURCE_DIR:-}"
INSTALL_WEB=false
INSTALL_GODOT=false
SKIP_CLOUDFLARED=false
EXTRA_CHROME_IDS=()

is_truthy() {
    case "${1:-}" in
        1|true|TRUE|yes|YES|on|ON) return 0 ;;
        *) return 1 ;;
    esac
}

is_truthy "${GEMINI_BRIDGE_WEB:-}" && INSTALL_WEB=true
is_truthy "${GEMINI_BRIDGE_GODOT:-}" && INSTALL_GODOT=true
is_truthy "${GEMINI_BRIDGE_SKIP_CLOUDFLARED:-}" && SKIP_CLOUDFLARED=true

if [[ -n "${GEMINI_BRIDGE_CHROME_ID:-}" ]]; then
    IFS=',' read -r -a _env_ids <<< "${GEMINI_BRIDGE_CHROME_ID}"
    for _id in "${_env_ids[@]}"; do
        [[ -n "$_id" ]] && EXTRA_CHROME_IDS+=("$_id")
    done
fi

usage() {
    cat <<'EOF'
Usage: bootstrap.sh [options]

Options:
  --version <tag>       Install a specific tag (e.g. v0.2.8) or "main" (default: latest release)
  --source-dir <path>   Install from an existing local repository directory
  --chrome-id <id>      Register an additional Chromium extension ID (repeatable)
  --web                 Install optional headless web preview & screenshot plugin
  --godot               Install optional Godot plugin
  --skip-cloudflared    Skip automatic cloudflared binary download
  --help                Show this help message
EOF
}

while (($# > 0)); do
    case "$1" in
        --version)
            (($# >= 2)) || { echo "--version requires a value." >&2; exit 1; }
            VERSION="$2"; shift 2 ;;
        --source-dir)
            (($# >= 2)) || { echo "--source-dir requires a path." >&2; exit 1; }
            SOURCE_DIR="$2"; shift 2 ;;
        --chrome-id)
            (($# >= 2)) || { echo "--chrome-id requires an ID." >&2; exit 1; }
            EXTRA_CHROME_IDS+=("$2"); shift 2 ;;
        --web) INSTALL_WEB=true; shift ;;
        --godot) INSTALL_GODOT=true; shift ;;
        --skip-cloudflared) SKIP_CLOUDFLARED=true; shift ;;
        --help|-h) usage; exit 0 ;;
        *) echo "Unknown argument: $1" >&2; usage >&2; exit 1 ;;
    esac
done

log() { printf '[gemini-bridge] %s\n' "$*" >&2; }
warn() { printf '[gemini-bridge] WARN: %s\n' "$*" >&2; }

OS_NAME="$(uname -s)"
ARCH_RAW="$(uname -m)"
case "$OS_NAME" in
    Linux)
        DEFAULT_INSTALL="${XDG_DATA_HOME:-$HOME/.local/share}/gemini-bridge"
        ;;
    Darwin)
        DEFAULT_INSTALL="$HOME/Library/Application Support/Gemini Bridge/install"
        ;;
    *)
        echo "Gemini Bridge bootstrap supports Linux and macOS." >&2
        exit 1
        ;;
esac

case "$ARCH_RAW" in
    x86_64|amd64) ARCH="amd64" ;;
    aarch64|arm64) ARCH="arm64" ;;
    *)
        echo "Unsupported CPU architecture: $ARCH_RAW" >&2
        exit 1
        ;;
esac

DESTINATION="${GEMINI_BRIDGE_INSTALL_DIR:-$DEFAULT_INSTALL}"
BIN_DIR="${GEMINI_BRIDGE_BIN_DIR:-$HOME/.local/bin}"
VENV="$DESTINATION/venv"
EXT_DIR="$DESTINATION/extension/chromium"
mkdir -p -- "$DESTINATION" "$BIN_DIR"

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/gemini-bridge-bootstrap.XXXXXX")"
trap 'rm -rf -- "$TMP_DIR"' EXIT

download_file() {
    local url="$1" out="$2"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --retry 2 --connect-timeout 15 -A "GeminiBridge-Bootstrap/1.0" -o "$out" "$url"
    elif command -v wget >/dev/null 2>&1; then
        wget -qO "$out" --user-agent="GeminiBridge-Bootstrap/1.0" "$url"
    else
        echo "Either curl or wget is required." >&2
        exit 1
    fi
}

resolve_latest_tag() {
    local url="https://github.com/$REPO/releases/latest"
    local effective=""
    if command -v curl >/dev/null 2>&1; then
        effective="$(curl -fsSLI -o /dev/null -w '%{url_effective}' -A "GeminiBridge-Bootstrap/1.0" "$url" 2>/dev/null || true)"
    elif command -v wget >/dev/null 2>&1; then
        effective="$(wget --spider --max-redirect=5 --user-agent="GeminiBridge-Bootstrap/1.0" "$url" 2>&1 | sed -n 's/^[[:space:]]*Location:[[:space:]]*\([^[:space:]]*\).*$/\1/p' | tr -d '\r' | tail -n 1 || true)"
    fi
    if [[ "$effective" == */releases/tag/* ]]; then
        local tag="${effective##*/releases/tag/}"
        printf '%s\n' "${tag%%[?#]*}"
        return 0
    fi
    warn "Could not resolve latest release tag; falling back to branch 'main'."
    printf 'main\n'
}

has_valid_python311() {
    local py="$1"
    command -v "$py" >/dev/null 2>&1 || return 1
    "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1
}

ensure_uv() {
    if command -v uv >/dev/null 2>&1; then
        command -v uv
        return 0
    fi
    if [[ -x "$BIN_DIR/uv" ]]; then
        printf '%s\n' "$BIN_DIR/uv"
        return 0
    fi
    local uv_asset=""
    if [[ "$OS_NAME" == "Linux" ]]; then
        if [[ "$ARCH" == "arm64" ]]; then
            uv_asset="uv-aarch64-unknown-linux-gnu.tar.gz"
        else
            uv_asset="uv-x86_64-unknown-linux-gnu.tar.gz"
        fi
    else
        if [[ "$ARCH" == "arm64" ]]; then
            uv_asset="uv-aarch64-apple-darwin.tar.gz"
        else
            uv_asset="uv-x86_64-apple-darwin.tar.gz"
        fi
    fi
    local uv_url="https://github.com/astral-sh/uv/releases/latest/download/$uv_asset"
    local uv_tgz="$TMP_DIR/$uv_asset"
    local uv_out="$TMP_DIR/uv-extract"
    mkdir -p -- "$uv_out"
    log "Downloading uv ($uv_asset) to manage Python automatically..."
    if download_file "$uv_url" "$uv_tgz" && tar -xzf "$uv_tgz" -C "$uv_out"; then
        local found_uv=""
        found_uv="$(find "$uv_out" -type f -name uv | head -n 1 || true)"
        if [[ -n "$found_uv" ]]; then
            cp -- "$found_uv" "$BIN_DIR/uv"
            chmod 755 "$BIN_DIR/uv"
            printf '%s\n' "$BIN_DIR/uv"
            return 0
        fi
    fi
    warn "Failed to download uv; falling back to local Python."
    return 1
}

ensure_cloudflared() {
    if command -v cloudflared >/dev/null 2>&1; then
        log "cloudflared already available: $(command -v cloudflared)"
        return 0
    fi
    if [[ -x "$BIN_DIR/cloudflared" ]]; then
        log "cloudflared already installed: $BIN_DIR/cloudflared"
        return 0
    fi
    local cf_url=""
    if [[ "$OS_NAME" == "Linux" ]]; then
        cf_url="https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-$ARCH"
        log "Downloading cloudflared for built-in HTTPS tunnels..."
        if download_file "$cf_url" "$TMP_DIR/cloudflared"; then
            mv -- "$TMP_DIR/cloudflared" "$BIN_DIR/cloudflared"
            chmod 755 "$BIN_DIR/cloudflared"
            log "Installed cloudflared: $BIN_DIR/cloudflared"
            return 0
        fi
    else
        cf_url="https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-darwin-$ARCH.tgz"
        log "Downloading cloudflared for built-in HTTPS tunnels..."
        mkdir -p -- "$TMP_DIR/cf-extract"
        if download_file "$cf_url" "$TMP_DIR/cloudflared.tgz" && tar -xzf "$TMP_DIR/cloudflared.tgz" -C "$TMP_DIR/cf-extract"; then
            local found_cf=""
            found_cf="$(find "$TMP_DIR/cf-extract" -type f -name cloudflared | head -n 1 || true)"
            if [[ -n "$found_cf" ]]; then
                mv -- "$found_cf" "$BIN_DIR/cloudflared"
                chmod 755 "$BIN_DIR/cloudflared"
                log "Installed cloudflared: $BIN_DIR/cloudflared"
                return 0
            fi
        fi
    fi
    warn "Could not download cloudflared automatically. You can install it separately later."
    return 0
}

assemble_chromium_extension_from_source() {
    local repo_dir="$1" dest_dir="$2"
    local src_dir="$repo_dir/extension/src"
    local manifest_src="$repo_dir/extension/manifest.chromium.json"
    [[ -d "$src_dir" && -f "$manifest_src" ]] || return 1
    rm -rf -- "$dest_dir"
    mkdir -p -- "$dest_dir/icons" "$dest_dir/locales"
    local files=(
        api.js background.js bridge_overlay.js turn_progress.js island_motion.js client.js consent_detector.js
        content_boot.js i18n.js locales/en.js locales/zh-CN.js index.html
        panel.js renderers.js style.css
        icons/icon.svg icons/icon-16.png icons/icon-32.png icons/icon-48.png icons/icon-128.png
    )
    local rel
    for rel in "${files[@]}"; do
        if [[ -f "$src_dir/$rel" ]]; then
            cp -- "$src_dir/$rel" "$dest_dir/$rel"
        fi
    done
    cp -- "$manifest_src" "$dest_dir/manifest.json"
    return 0
}

# 1. Locate or download source repository
REPO_DIR=""
RESOLVED_TAG=""
if [[ -n "$SOURCE_DIR" ]]; then
    REPO_DIR="$(cd -- "$SOURCE_DIR" && pwd)"
    [[ -f "$REPO_DIR/backend/pyproject.toml" ]] || { echo "Invalid --source-dir: $REPO_DIR" >&2; exit 1; }
    log "Using local source directory: $REPO_DIR"
elif [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
    _candidate="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
    if [[ -f "$_candidate/backend/pyproject.toml" ]]; then
        REPO_DIR="$_candidate"
        log "Detected local repository: $REPO_DIR"
    fi
fi

if [[ -z "$REPO_DIR" ]]; then
    if [[ -n "$VERSION" ]]; then
        RESOLVED_TAG="$VERSION"
    else
        RESOLVED_TAG="$(resolve_latest_tag)"
    fi
    if [[ "$RESOLVED_TAG" == "main" ]]; then
        ARCHIVE_URL="https://github.com/$REPO/archive/refs/heads/main.tar.gz"
    else
        ARCHIVE_URL="https://github.com/$REPO/archive/refs/tags/$RESOLVED_TAG.tar.gz"
    fi
    log "Downloading Gemini Bridge ($RESOLVED_TAG)..."
    download_file "$ARCHIVE_URL" "$TMP_DIR/source.tar.gz"
    mkdir -p -- "$TMP_DIR/source"
    tar -xzf "$TMP_DIR/source.tar.gz" -C "$TMP_DIR/source"
    REPO_DIR="$(find "$TMP_DIR/source" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
    [[ -n "$REPO_DIR" && -f "$REPO_DIR/backend/pyproject.toml" ]] || {
        echo "Downloaded archive does not contain backend/pyproject.toml." >&2
        exit 1
    }
fi

# 2. Create isolated Python 3.11+ environment (auto-managed via uv if needed)
UV_BIN=""
if [[ -z "${PYTHON:-}" ]]; then
    UV_BIN="$(ensure_uv || true)"
fi

if [[ -n "$UV_BIN" ]]; then
    if [[ ! -x "$VENV/bin/python" ]]; then
        log "Creating isolated Python environment (3.11-3.13) via uv..."
        if ! "$UV_BIN" venv --python ">=3.11,<3.14" "$VENV"; then
            warn "Python 3.11-3.13 unavailable via uv; retrying with >=3.11..."
            "$UV_BIN" venv --python ">=3.11" "$VENV"
        fi
    fi
else
    PY_BIN="${PYTHON:-python3}"
    if ! has_valid_python311 "$PY_BIN"; then
        echo "Python 3.11+ was not found and uv could not be downloaded." >&2
        exit 1
    fi
    if [[ ! -x "$VENV/bin/python" ]]; then
        log "Creating Python virtual environment using $PY_BIN..."
        "$PY_BIN" -m venv "$VENV"
    fi
fi

# 3. Install backend & optional plugins
PACKAGES=("$REPO_DIR/backend")
if $INSTALL_GODOT; then
    PACKAGES+=("$REPO_DIR/plugins/godot")
fi
if $INSTALL_WEB; then
    PACKAGES+=("$REPO_DIR/plugins/web")
fi

log "Installing Gemini Bridge local service..."
if [[ -n "$UV_BIN" ]]; then
    "$UV_BIN" pip install --python "$VENV/bin/python" "${PACKAGES[@]}"
else
    "$VENV/bin/python" -m pip install "${PACKAGES[@]}"
fi

if $INSTALL_WEB && [[ -z "${GEMINI_BRIDGE_WEB_BROWSER_BIN:-}" ]]; then
    log "Installing headless Chromium shell for web plugin..."
    "$VENV/bin/python" -m playwright install chromium --only-shell
fi

# 4. Prepare Chromium extension in a permanent directory
EXT_READY=false
if [[ -n "$RESOLVED_TAG" && "$RESOLVED_TAG" != "main" ]]; then
    EXT_ZIP_URL="https://github.com/$REPO/releases/download/$RESOLVED_TAG/gemini-bridge-chromium.zip"
    log "Downloading Chromium extension ($RESOLVED_TAG)..."
    if download_file "$EXT_ZIP_URL" "$TMP_DIR/gemini-bridge-chromium.zip"; then
        rm -rf -- "$EXT_DIR"
        mkdir -p -- "$EXT_DIR"
        "$VENV/bin/python" -c 'import sys, zipfile; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])' \
            "$TMP_DIR/gemini-bridge-chromium.zip" "$EXT_DIR"
        [[ -f "$EXT_DIR/manifest.json" ]] && EXT_READY=true
    else
        warn "Release chromium zip unavailable; assembling from source..."
    fi
fi
if ! $EXT_READY; then
    if [[ -f "$REPO_DIR/dist/chromium/manifest.json" ]]; then
        rm -rf -- "$EXT_DIR"
        mkdir -p -- "$EXT_DIR"
        cp -R "$REPO_DIR/dist/chromium/." "$EXT_DIR/"
        EXT_READY=true
    elif assemble_chromium_extension_from_source "$REPO_DIR" "$EXT_DIR"; then
        EXT_READY=true
    fi
fi

MANIFEST_CHROME_ID=""
HAS_FIXED_KEY=false
if $EXT_READY; then
    MANIFEST_CHROME_ID="$("$VENV/bin/python" - "$EXT_DIR/manifest.json" <<'PY'
import base64, hashlib, json, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
    key = (data.get("key") or "").strip()
    if key:
        digest = hashlib.sha256(base64.b64decode(key)).hexdigest()[:32]
        print("".join(chr(ord("a") + int(c, 16)) for c in digest))
except Exception:
    pass
PY
)"
    if [[ -n "$MANIFEST_CHROME_ID" ]]; then
        HAS_FIXED_KEY=true
    fi
fi

# 5. Link gemini-bridge CLI, init state, register Native Messaging hosts
COMMAND_PATH="$BIN_DIR/gemini-bridge"
if [[ -e "$COMMAND_PATH" || -L "$COMMAND_PATH" ]]; then
    if [[ "$(readlink "$COMMAND_PATH" || true)" != "$VENV/bin/gemini-bridge" ]]; then
        echo "Another command already exists at $COMMAND_PATH." >&2
        exit 1
    fi
else
    ln -s -- "$VENV/bin/gemini-bridge" "$COMMAND_PATH"
fi

"$COMMAND_PATH" init

HOST_ARGS=(install-host)
PRIMARY_ID="$DEFAULT_CHROME_ID"
if $HAS_FIXED_KEY; then
    PRIMARY_ID="$MANIFEST_CHROME_ID"
fi
HOST_ARGS+=(--chrome-id "$PRIMARY_ID")
if ((${#EXTRA_CHROME_IDS[@]} > 0)); then
    for _id in "${EXTRA_CHROME_IDS[@]}"; do
        if [[ -n "$_id" && "$_id" != "$PRIMARY_ID" ]]; then
            HOST_ARGS+=(--chrome-id "$_id")
        fi
    done
fi

log "Registering browser Native Messaging hosts..."
"$COMMAND_PATH" "${HOST_ARGS[@]}"

if ! $SKIP_CLOUDFLARED; then
    ensure_cloudflared
fi

printf '\n============================================================\n'
printf '  Gemini Bridge installation complete!\n'
printf '============================================================\n'
printf '  CLI:        %s\n' "$COMMAND_PATH"
if [[ -x "$BIN_DIR/cloudflared" ]]; then
    printf '  Tunnel:     %s\n' "$BIN_DIR/cloudflared"
fi
if $EXT_READY; then
    printf '  Extension:  %s\n' "$EXT_DIR"
    if $HAS_FIXED_KEY; then
        printf '  Chrome ID:  %s (fixed & pre-registered)\n' "$MANIFEST_CHROME_ID"
    fi
fi
printf '\nNext steps:\n'
if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
    printf '  0. Add %s to your PATH (or open a new shell where it is on PATH).\n' "$BIN_DIR"
fi
printf '  1. Register a project and start the HTTPS tunnel:\n'
printf '       gemini-bridge add /path/to/your-project\n'
printf '       gemini-bridge tunnel\n'
if $EXT_READY; then
    if $HAS_FIXED_KEY; then
        printf '  2. (Chrome/Edge/Brave) Open chrome://extensions -> enable Developer mode\n'
        printf '     -> Load unpacked -> select: %s\n' "$EXT_DIR"
        printf '     (No need to copy the Extension ID; it is already pre-registered!)\n'
    else
        printf '  2. (Chrome/Edge/Brave) Open chrome://extensions -> enable Developer mode\n'
        printf '     -> Load unpacked -> select: %s\n' "$EXT_DIR"
        printf '     Then register its Extension ID with: gemini-bridge install-host --chrome-id <ID>\n'
    fi
fi
printf '  3. (Firefox) Download the Mozilla-signed .xpi from GitHub Releases and drag it into Firefox.\n\n'
