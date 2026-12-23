#!/usr/bin/env bash
# NAVIG Installer - Linux / macOS / WSL
#
# Usage:
#   curl -fsSL https://navig.run/install.sh | bash
#   bash install.sh [OPTIONS]
#
# Options:
#   -v | --version <ver>   Pin version (e.g. 2.7.0)
#   -a | --action <mode>   install (default) | uninstall | reinstall | repair
#   -p | --profile <name>  Apply an installation profile after install
#                          (cli | minimal | server | full)
#   -y | --yes             Skip interactive prompts
#        --verbose         Verbose output
#        --dry-run         Preview only
#   -h | --help
#
# Environment:
#   NAVIG_VERSION    Pin version
#   NAVIG_ACTION     install | uninstall | reinstall | repair  (repair = reinstall)
#   NAVIG_PROFILE    Same as -p/--profile (for `curl | bash`, which takes no args)
#   NO_COLOR         Disable color
#   NAVIG_VERBOSE    Enable verbose (set to 1)

set -euo pipefail

# ── Terminal capabilities ─────────────────────────────────────
NAV_C=0  # color capable
NAV_U=0  # unicode capable

_init_term() {
    if [ -t 1 ] && [ "${NO_COLOR:-}" = "" ] && [ "${TERM:-}" != "dumb" ]; then
        NAV_C=1
        # Check UTF-8 locale
        if echo "${LANG:-}${LC_ALL:-}" | grep -qi "utf"; then
            NAV_U=1
        fi
    fi
}

# ── Terminal capabilities persistence ────────────────────────
_write_terminal_json() {
    # Write ~/.navig/terminal.json with unicode flag.
    # nerd_font is seeded to false; terminal-setup onboarding step updates it.
    local base="$HOME/.navig"
    local ts; ts=$(date -u +"%Y-%m-%dT%H:%M:%SZ" 2>/dev/null || echo "")
    local nf="false"
    printf '{"unicode":%s,"nerd_font":%s,"checked_at":"%s"}\n' \
        "$NAV_U" "$nf" "$ts" > "$base/terminal.json" 2>/dev/null || true
}


# ── Colors ────────────────────────────────────────────────────
_RST=""  _DIM=""  _WHT=""  _CYN=""  _GRN=""  _RED=""  _YLW=""  _GRY=""
_init_colors() {
    if [ "$NAV_C" = "1" ]; then
        _RST="\033[0m"
        _DIM="\033[2m"
        _WHT="\033[97m"
        _CYN="\033[96m"
        _GRN="\033[92m"
        _RED="\033[91m"
        _YLW="\033[93m"
        _GRY="\033[90m"
    fi
}

_clr() {
    local text="$1" color="${2:-}"
    printf "%b%s%b" "$color" "$text" "$_RST"
}

# ── Symbols ───────────────────────────────────────────────────
_sym() {
    local name="$1"
    if [ "$NAV_U" = "1" ]; then
        case "$name" in
            ok)     printf "\xE2\x9C\x93" ;;   # ✓
            step)   printf "\xE2\x80\xBA" ;;   # ›
            err)    printf "\xC3\x97"     ;;   # ×
            warn)   printf "!"            ;;
            bullet) printf "\xC2\xB7"    ;;   # ·
            tl)     printf "\xE2\x95\xAD" ;;  # ╭
            tr)     printf "\xE2\x95\xAE" ;;  # ╮
            bl)     printf "\xE2\x95\xB0" ;;  # ╰
            br)     printf "\xE2\x95\xB1" ;;  # ╯
            hz)     printf "\xE2\x94\x80" ;;  # ─
            vt)     printf "\xE2\x94\x82" ;;  # │
        esac
    else
        case "$name" in
            ok)     printf "OK" ;;
            step)   printf " >" ;;
            err)    printf "!!" ;;
            warn)   printf " !" ;;
            bullet) printf "."  ;;
            tl|tr|bl|br) printf "+" ;;
            hz)     printf "-"  ;;
            vt)     printf "|"  ;;
        esac
    fi
}

# ── Layout ────────────────────────────────────────────────────
_LW=52   # box inner width
_LB=12   # label column width

_hline() {
    local w="${1:-$_LW}"
    local line="" h
    h=$(_sym hz)
    local i=0
    while [ $i -lt $w ]; do
        line="${line}${h}"
        i=$((i + 1))
    done
    printf "%s" "$line"
}

_pad() {
    # pad a string to $_LB chars
    printf "%-${_LB}s" "$1"
}

# ── Taglines ──────────────────────────────────────────────────
_TAGLINES=(
    "Terminal-first. Chaos last."
    "Operate everything. Forget nothing."
    "Remote systems. Direct control."
    "One command closer to order."
    "Infrastructure without dashboard fatigue."
    "SSH, databases, containers. One operator surface."
    "Built for operators, not spectators."
    "Control returns to the terminal."
    "Run less guesswork."
    "From host to workflow, stay in NAVIG."
    "The operator system for real infrastructure."
    "Direct ops. No theater."
    "Your infrastructure, under command."
    "Less dashboard. More control."
    "Where remote operations become readable."
    "The terminal was never the problem."
    "No admin visible in graveyard."
    "Stay close to the metal."
)

# ── Header ────────────────────────────────────────────────────
print_header() {
    local lw=$((_LW + 2))
    local line; line=$(_hline $lw)
    local tl; tl=$(_sym tl)
    local tr; tr=$(_sym tr)
    local bl; bl=$(_sym bl)
    local br; br=$(_sym br)
    local vt; vt=$(_sym vt)
    printf "\n"
    printf "  %b%s%s%s%b\n" "$_GRY" "$tl" "$line" "$tr" "$_RST"
    printf "  %b%s%b\n"     "$_GRY" "$vt" "$_RST"
    printf "  %b%s%b   %bNAVIG%b\n" "$_GRY" "$vt" "$_RST" "$_CYN" "$_RST"
    local _tagline="${_TAGLINES[RANDOM % ${#_TAGLINES[@]}]}"
    printf "  %b%s%b   %b%s%b\n" "$_GRY" "$vt" "$_RST" "$_GRY" "$_tagline" "$_RST"
    printf "  %b%s%b\n"     "$_GRY" "$vt" "$_RST"
    printf "  %b%s%s%s%b\n" "$_GRY" "$bl" "$line" "$br" "$_RST"
    printf "\n"
}

# ── Section ───────────────────────────────────────────────────
print_section() {
    printf "\n  %b%s%b\n" "$_CYN" "$1" "$_RST"
}

# ── Rows ──────────────────────────────────────────────────────
_row() {
    local sym_char="$1" sym_color="$2" label="$3" value="${4:-}" val_color="${5:-$_WHT}"
    local lpad; lpad=$(_pad "$label")
    printf "  %b%s%b  %s" "$sym_color" "$sym_char" "$_RST" "$lpad"
    if [ -n "$value" ]; then
        printf "%b%s%b" "$val_color" "$value" "$_RST"
    fi
    printf "\n"
}

row_ok()   { _row "$(_sym ok)"   "$_GRN" "$1" "${2:-}" "$_WHT" ; }
row_step() { _row "$(_sym step)" "$_CYN" "$1" "${2:-}" "$_WHT" ; }
row_err()  { _row "$(_sym err)"  "$_RED" "$1" "${2:-}" "$_WHT" ; }
row_warn() { _row "$(_sym warn)" "$_YLW" "$1" "${2:-}" "$_WHT" ; }

log_verbose() {
    if [ "${NAVIG_VERBOSE:-0}" = "1" ] || [ "${NAV_VERBOSE:-0}" = "1" ]; then
        printf "       %b%s%b\n" "$_GRY" "$1" "$_RST"
    fi
}
log_hint() { printf "       %b%s%b\n" "$_GRY" "$1" "$_RST" ; }

# ── Done block ────────────────────────────────────────────────
print_done() {
    local version="${1:-}"
    local lw=$((_LW + 2))
    local line; line=$(_hline $lw)
    local tl; tl=$(_sym tl)
    local tr; tr=$(_sym tr)
    local bl; bl=$(_sym bl)
    local br; br=$(_sym br)
    local vt; vt=$(_sym vt)
    local label="NAVIG"
    [ -n "$version" ] && label="NAVIG $version"
    printf "\n"
    printf "  %b%s%s%s%b\n"  "$_GRN" "$tl" "$line" "$tr" "$_RST"
    printf "  %b%s%b %-$((_LW + 1))s%b%s%b\n" "$_GRN" "$vt" "$_RST" "$label" "$_GRN" "$vt" "$_RST"
    printf "  %b%s%s%s%b\n"  "$_GRN" "$bl" "$line" "$br" "$_RST"
    printf "\n"
    # On a fresh Ubuntu ~/.local/bin does not exist at login, so the shell never put it
    # on PATH and `navig --version` here answered "Command 'navig' not found".
    case ":${_CALLER_PATH:-}:" in
        *":$SHIM_DIR:"*) ;;
        *)
            printf "     %bThis terminal started before navig was installed.%b\n" "$_YLW" "$_RST"
            printf "     Open a new terminal, or run this here first:\n"
            # shellcheck disable=SC2016  # printed for the operator to paste, unexpanded
            printf '     %bexport PATH="$HOME/.local/bin:$PATH"%b\n\n' "$_YLW" "$_RST"
            ;;
    esac
    printf "     %bnavig --version%b   confirm install\n"  "$_YLW" "$_RST"
    printf "     %bnavig --help%b      all commands\n"     "$_YLW" "$_RST"
    printf "     %bnavig init%b        first-time setup\n" "$_YLW" "$_RST"
    if [ -n "${_PATH_ADDED:-}" ]; then
        # `curl | bash` runs in a child: its PATH change never reaches the shell you typed
        # in, so `navig` is "command not found" there until a new login reads the rc file.
        printf "\n     %bThis shell does not see navig yet.%b Open a new one, or run:\n" "$_GRY" "$_RST"
        printf "     %bexport PATH=\"%s:\$PATH\"%b\n" "$_YLW" "$_PATH_ADDED" "$_RST"
    fi
    printf "\n"
}

# ── Failure block ─────────────────────────────────────────────
print_failure() {
    local title="${1:-Error}" problem="${2:-}" fix="${3:-}" cmd="${4:-}"
    local lw=$((_LW + 2))
    local line; line=$(_hline $lw)
    local tl; tl=$(_sym tl)
    local tr; tr=$(_sym tr)
    local bl; bl=$(_sym bl)
    local br; br=$(_sym br)
    local vt; vt=$(_sym vt)
    local err; err=$(_sym err)
    printf "\n"
    printf "  %b%s%s%s%b\n" "$_RED" "$tl" "$line" "$tr" "$_RST"
    printf "  %b%s%b %b%s  %s%b\n" "$_RED" "$vt" "$_RST" "$_RED" "$err" "$title" "$_RST"
    printf "  %b%s%s%s%b\n" "$_RED" "$bl" "$line" "$br" "$_RST"
    printf "\n"
    [ -n "$problem" ] && printf "  %bProblem%b  %s\n" "$_GRY" "$_RST" "$problem"
    [ -n "$fix" ]     && printf "  %bFix%b      %s\n" "$_GRY" "$_RST" "$fix"
    [ -n "$cmd" ]     && printf "  %bRun%b      %b%s%b\n" "$_GRY" "$_RST" "$_YLW" "$cmd" "$_RST"
    printf "\n"
}

# ── OS detection ──────────────────────────────────────────────
detect_os() {
    unset OS_TYPE OS_VERSION OS_PKG
    if [ -f /etc/os-release ]; then
        OS_TYPE=$(. /etc/os-release && echo "${ID:-}")
        OS_VERSION=$(. /etc/os-release && echo "${VERSION_ID:-}")
    fi
    if [ "$(uname)" = "Darwin" ]; then OS_TYPE="macos"; OS_VERSION=$(sw_vers -productVersion 2>/dev/null || echo ""); fi
    OS_TYPE="${OS_TYPE:-linux}"
    case "$OS_TYPE" in
        ubuntu|debian|raspbian)    OS_PKG="apt"     ;;
        fedora|centos|rhel|rocky)  OS_PKG="dnf"     ;;
        arch|manjaro)              OS_PKG="pacman"   ;;
        alpine)                    OS_PKG="apk"      ;;
        macos)                     OS_PKG="brew"     ;;
        *)                         OS_PKG="unknown"  ;;
    esac
}

# ── Isolated runtime layout ───────────────────────────────────
# NAVIG ships its own pinned CPython + venv so the user needs NOTHING
# pre-installed. Nothing here touches the system Python.
NAVIG_HOME="$HOME/.navig"
RUNTIME_DIR="$NAVIG_HOME/runtime"            # uv + python/ + venv/
RUNTIME_VENV="$RUNTIME_DIR/venv"
RUNTIME_VENV_PY="$RUNTIME_VENV/bin/python"
RUNTIME_PY_DIR="$RUNTIME_DIR/python"         # uv-managed CPython installs
RUNTIME_CACHE="$RUNTIME_DIR/cache"           # uv cache (self-contained)
UV_EXE="$RUNTIME_DIR/uv"
SHIM_DIR="$HOME/.local/bin"
SHIM_PATH="$SHIM_DIR/navig"
# The PATH of the terminal that ran us. `curl | bash` is a child shell: fix_path can
# extend only our own PATH, never the caller's — so print_done needs this to know
# whether the operator's next command (`navig --version`) will be found.
_CALLER_PATH="$PATH"

# Pinned Python series for the managed runtime.
PYTHON_SERIES="3.12"

# uv release pin. Leave UV_VERSION empty to track the latest GitHub release.
UV_VERSION=""                                # e.g. "0.7.13" — empty = latest

# ── Managed runtime (uv) ──────────────────────────────────────
# Everything below installs an ISOLATED Python under ~/.navig/runtime.
# No system Python is detected, required, or modified.

_uv_asset() {
    local os arch
    os=$(uname -s); arch=$(uname -m)
    case "$os" in
        Darwin)
            case "$arch" in
                arm64|aarch64) echo "uv-aarch64-apple-darwin.tar.gz" ;;
                *)             echo "uv-x86_64-apple-darwin.tar.gz" ;;
            esac ;;
        *)
            case "$arch" in
                aarch64|arm64) echo "uv-aarch64-unknown-linux-gnu.tar.gz" ;;
                *)             echo "uv-x86_64-unknown-linux-gnu.tar.gz" ;;
            esac ;;
    esac
}

_uv_url() {
    local asset; asset=$(_uv_asset)
    if [ -z "${UV_VERSION:-}" ]; then
        echo "https://github.com/astral-sh/uv/releases/latest/download/$asset"
    else
        echo "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$asset"
    fi
}

install_navig_uv() {
    # Ensure $UV_EXE exists (self-contained under the runtime dir).
    [ -x "$UV_EXE" ] && { log_verbose "uv present: $UV_EXE"; return 0; }
    mkdir -p "$RUNTIME_DIR"
    local url tmp tmpd
    url=$(_uv_url)
    tmp=$(mktemp); tmpd=$(mktemp -d)
    log_verbose "Downloading uv: $url"
    if ! curl -fsSL "$url" -o "$tmp"; then
        log_hint "uv download failed: $url"; rm -rf "$tmp" "$tmpd"; return 1
    fi
    tar -xzf "$tmp" -C "$tmpd" 2>/dev/null || { log_hint "uv archive extract failed"; rm -rf "$tmp" "$tmpd"; return 1; }
    local found; found=$(find "$tmpd" -type f -name uv | head -1)
    if [ -z "$found" ]; then log_hint "uv binary not found in archive"; rm -rf "$tmp" "$tmpd"; return 1; fi
    cp "$found" "$UV_EXE" && chmod +x "$UV_EXE"
    rm -rf "$tmp" "$tmpd"
    [ -x "$UV_EXE" ]
}

run_uv() {
    # Run uv with a self-contained environment (managed python + cache under
    # the runtime dir).
    UV_PYTHON_INSTALL_DIR="$RUNTIME_PY_DIR" UV_CACHE_DIR="$RUNTIME_CACHE" "$UV_EXE" "$@"
}

install_navig_runtime() {
    # Build (or rebuild) the isolated runtime: uv -> pinned CPython -> venv.
    install_navig_uv || return 1
    log_verbose "uv python install $PYTHON_SERIES"
    # --no-bin: uv otherwise links `python3.X` into ~/.local/bin — first on PATH — so the
    # operator's own `python3.12` silently became navig's private interpreter (measured on a
    # clean Ubuntu 24.04 VM). The venv below needs no link; it resolves the install itself.
    run_uv python install --no-bin "$PYTHON_SERIES" > /dev/null 2>&1 || { log_hint "uv python install failed"; return 1; }
    if [ ! -x "$RUNTIME_VENV_PY" ]; then
        log_verbose "uv venv $RUNTIME_VENV"
        run_uv venv "$RUNTIME_VENV" --python "$PYTHON_SERIES" > /dev/null 2>&1 || { log_hint "uv venv failed"; return 1; }
    fi
    return 0
}

# ── Homebrew ──────────────────────────────────────────────────
install_homebrew() {
    if command -v brew > /dev/null 2>&1; then return 0; fi
    row_step "Homebrew" "installing..."
    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
    if command -v brew > /dev/null 2>&1; then
        eval "$(brew shellenv 2>/dev/null)" || true
        return 0
    fi
    return 1
}

# NOTE: system-Python install paths were removed — NAVIG now ships an isolated
# uv-managed CPython (see install_navig_runtime). No system Python is touched.

# ── Login shell → the file that shell actually reads ─────────
# Measured on a stock macOS 14 account: the login shell is zsh, a fresh home has no
# `.zshrc` and no `.bashrc`, and the old loop (`for rc in .bashrc .zshrc .profile`) hit
# `[ -f "$rc" ] || continue` on all three and persisted NOTHING — so the install
# succeeded, `navig` worked in the installer's own session, and the next terminal said
# "command not found". A zsh LOGIN shell reads `.zprofile`; an interactive one reads
# `.zshrc`. Bash reads `.bash_profile` (login) before `.profile`, and `.bashrc` for
# interactive shells. Fish reads its own `config.fish`.
# The uninstall step must strip the same files, or a removal leaves the tagged lines
# behind — one function, so the two cannot drift.
_navig_shell_name() {
    local sh="${SHELL:-}"
    if [ -z "$sh" ] && command -v getent >/dev/null 2>&1; then
        sh=$(getent passwd "$(id -un)" 2>/dev/null | cut -d: -f7)
    fi
    [ -z "$sh" ] && sh="/bin/sh"
    printf '%s' "${sh##*/}"
}

# The files THIS shell reads, most-specific first. Only these are written to.
_navig_rc_files() {
    case "$(_navig_shell_name)" in
        zsh)  printf '%s\n' "$HOME/.zprofile" "$HOME/.zshrc" ;;
        bash) printf '%s\n' "$HOME/.bash_profile" "$HOME/.profile" "$HOME/.bashrc" ;;
        fish) printf '%s\n' "${XDG_CONFIG_HOME:-$HOME/.config}/fish/config.fish" ;;
        *)    printf '%s\n' "$HOME/.profile" ;;
    esac
}

# Everything uninstall should strip: this shell's files plus the ones an older NAVIG wrote
# (`.bashrc`/`.zshrc`/`.profile` for everybody), so a removal cleans installs that predate
# the login-shell rule.
_navig_rc_cleanup_files() {
    _navig_rc_files
    printf '%s\n' "$HOME/.bashrc" "$HOME/.zshrc" "$HOME/.profile"
}

# The file `fix_path` writes: the first of this shell's files that already exists,
# otherwise the first one at all (created — a fresh macOS home has no `.zprofile`, and a
# fresh fish home has no `config.fish`, which is exactly the case the old loop skipped).
_navig_rc_target() {
    local rc first_candidate=""
    while IFS= read -r rc; do
        [ -z "$rc" ] && continue
        [ -z "$first_candidate" ] && first_candidate="$rc"
        if [ -f "$rc" ]; then
            printf '%s' "$rc"
            return 0
        fi
    done <<EOF
$(_navig_rc_files)
EOF
    [ -n "$first_candidate" ] && printf '%s' "$first_candidate"
}

# ── PATH management ───────────────────────────────────────────
# Append the PATH line to one profile file, once.
_navig_persist_path() {
    local rc="$1" bin_dir="$2"
    if grep -qF "$bin_dir" "$rc" 2>/dev/null; then
        return 0
    fi
    mkdir -p "$(dirname "$rc")" 2>/dev/null || true
    if [ "$(_navig_shell_name)" = "fish" ]; then
        printf '\nfish_add_path "%s" # navig\n' "$bin_dir" >> "$rc"
    else
        printf '\nexport PATH="%s:$PATH" # navig\n' "$bin_dir" >> "$rc"
    fi
    log_verbose "Appended to $rc"
}

fix_path() {
    local bin_dir="${1:-}"
    [ -z "$bin_dir" ] && return
    # Session
    case ":$PATH:" in
        *":$bin_dir:"*) ;;
        *) export PATH="$bin_dir:$PATH"; _PATH_ADDED="$bin_dir" ;;
    esac
    # Persist — tag lines with '# navig' so uninstall can remove them precisely. The
    # syntax follows the shell: fish does not read POSIX `export PATH=...`.
    local rc; rc="$(_navig_rc_target)"
    if [ -z "$rc" ]; then
        row_warn "PATH" "no shell profile found — add $bin_dir to PATH yourself"
        return 0
    fi
    _navig_persist_path "$rc" "$bin_dir"
    # A new terminal that is not a login shell reads only the interactive rc.
    local interactive=""
    case "$(_navig_shell_name)" in
        bash) interactive="$HOME/.bashrc" ;;
        zsh)  interactive="$HOME/.zshrc" ;;
    esac
    if [ -n "$interactive" ] && [ "$interactive" != "$rc" ] && [ -f "$interactive" ]; then
        _navig_persist_path "$interactive" "$bin_dir"
    fi
}

# ── Install navig into the managed runtime ────────────────────
install_navig_uv_pip() {
    local spec="${1:-navig}"
    local tmp; tmp=$(mktemp)
    if run_uv pip install --python "$RUNTIME_VENV_PY" --upgrade "$spec" 2>"$tmp"; then
        rm -f "$tmp"; return 0
    fi
    tail -8 "$tmp" | while IFS= read -r l; do log_hint "$l"; done
    rm -f "$tmp"; return 1
}

# ── Launcher shim ─────────────────────────────────────────────
make_shim() {
    # ~/.local/bin/navig -> the venv's navig. A single stable PATH entry that
    # survives runtime rebuilds, so updates never churn PATH.
    mkdir -p "$SHIM_DIR"
    ln -sf "$RUNTIME_VENV/bin/navig" "$SHIM_PATH"
    [ -e "$SHIM_PATH" ]
}

# ── Daemon supervision ────────────────────────────────────────
register_navig_daemon() {
    # Register the NAVIG daemon for auto-start via the runtime's own
    # `navig service install` (systemd on Linux, launchd on macOS). The service
    # manager launches the venv's own python, so it inherits the isolated
    # runtime. Best-effort; set NAVIG_NO_DAEMON to skip (e.g. CI / headless).
    [ -n "${NAVIG_NO_DAEMON:-}" ] && return 1
    [ -x "$RUNTIME_VENV/bin/navig" ] || return 1
    "$RUNTIME_VENV/bin/navig" service install > /dev/null 2>&1
}

# ── Verify ────────────────────────────────────────────────────
verify_navig() {
    # Prefer the venv exe directly (deterministic), fall back to PATH.
    local venv_navig="$RUNTIME_VENV/bin/navig"
    case ":$PATH:" in
        *":$SHIM_DIR:"*) ;;
        *) export PATH="$SHIM_DIR:$PATH" ;;
    esac
    if [ -x "$venv_navig" ]; then
        local v; v=$("$venv_navig" --version 2>&1 | head -1) || true
        printf "%s" "$v"; return 0
    fi
    if command -v navig > /dev/null 2>&1; then
        local v; v=$(navig --version 2>&1 | head -1) || true
        printf "%s" "$v"; return 0
    fi
    return 1
}

# ── Setup config dirs ─────────────────────────────────────────
setup_config() {
    local base="$HOME/.navig"
    for sub in "" workspace logs cache; do
        local d
        if [ -z "$sub" ]; then d="$base"; else d="$base/$sub"; fi
        [ -d "$d" ] || mkdir -p "$d"
    done
    log_verbose "Config: $base/"
}

# ── Stop background processes / services ─────────────────────
# This shell and its ancestors, newline-separated. `pkill -f` matches the FULL command
# line, so an installer invoked by absolute path — `bash /home/me/navig-core/install.sh
# --action uninstall` — matches its own pattern and SIGTERMs itself partway through the
# uninstall, leaving the runtime removed and the profile lines still in place, with no
# error. Verified on Linux: a script at /tmp/navig-probe/run.sh is listed by
# `pgrep -f navig` as its own pid. The two DOCUMENTED invocations are safe
# (`curl … | bash` has cmdline "bash"; `bash install.sh` is relative), which is why this
# never showed up — but running it from a clone is exactly what a developer does.
# `ps -o ppid=` rather than /proc so this still works on macOS.
# Kept as defence in depth now that the pattern itself is narrow (_navig_proc_pattern):
# an installer copied under the runtime directory would still self-match.
_navig_self_chain() {
    local pid=$$ guard=0
    while [ -n "$pid" ] && [ "$pid" -gt 1 ] 2>/dev/null && [ "$guard" -lt 32 ]; do
        printf '%s\n' "$pid"
        # Best-effort: under inherit_errexit a failing `ps` (BusyBox without -p) would
        # otherwise abort the whole uninstall; a shorter skip list is the safe outcome.
        pid=$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ') || pid=""
        guard=$((guard + 1))
    done
}

# ERE-escape a literal so it can be embedded in a pgrep pattern. $HOME is
# user-controlled: a home directory holding `+`, `(` or `.` would otherwise change the
# pattern's meaning, or make pgrep reject it outright — which fails SILENTLY, stopping
# nothing on the one path whose whole job is to stop things.
_re_escape() {
    printf '%s' "${1:-}" | sed 's/[][\\.^$*+?(){}|]/\\&/g'
}

# The command-line shapes that identify a NAVIG process, as one extended regex.
#
# ⚠ Deliberately NOT the bare word "navig". `pgrep -f` matches the FULL command line, so
# that pattern also matched an editor holding a file under a navig checkout, a terminal
# running a navig script, and the agent session driving the install — none of them NAVIG,
# all of them SIGTERMed by an uninstall. Narrowing here removes only bystanders: every
# real NAVIG background process is either invoked as `navig …`, launched as a `-m navig…`
# module, or run by the managed runtime, and all three are still matched.
#
# The CLI itself is matched separately, by process NAME (`pgrep -x navig`), because a
# cmdline pattern cannot tell the binary from `code ~/projects/navig` — which ends in
# "/navig" and is exactly the process an operator would most hate to lose.
_navig_proc_pattern() {
    printf '%s|%s|%s' \
        '(-m navig($|[. ])|navig gateway|navig[._]daemon)' \
        "$(_re_escape "$RUNTIME_DIR")" \
        "$(_re_escape "$SHIM_PATH")"
}

_stop_navig_background() {
    # Every NAVIG process MINUS this uninstaller's own tree, so the set of navig daemons
    # stopped is unchanged — an ancestor is never a daemon, and when a reinstall is driven
    # BY navig it is the process we least want to kill.
    local skip pid pattern
    skip=" $(_navig_self_chain | tr '\n' ' ') "
    pattern="$(_navig_proc_pattern)"
    for pid in $(
        pgrep -x 'navig' 2>/dev/null || true
        pgrep -f "$pattern" 2>/dev/null || true
    ); do
        case "$skip" in *" $pid "*) continue ;; esac
        kill "$pid" 2>/dev/null || true
    done
    if command -v systemctl > /dev/null 2>&1; then
        # `navig service install` registers `navig-agent` in the USER scope (system scope
        # when run as root). The names below were the only ones stopped before, and none
        # of them is ever created — so the real unit kept running, and with
        # Restart=on-failure systemd brought the daemon straight back after the kill above.
        systemctl --user stop navig-agent.service 2>/dev/null || true
        systemctl stop navig-agent.service 2>/dev/null || true
        for unit in navig-daemon navig-tunnel navig; do  # legacy names, harmless if absent
            systemctl stop    "${unit}.service" 2>/dev/null || true
            systemctl disable "${unit}.service" 2>/dev/null || true
        done
    fi
}

# Installers before --no-bin left `python3.X` links in ~/.local/bin pointing into the
# runtime; removing the runtime turned them into dangling links on the PATH. Remove ONLY
# links that resolve into $RUNTIME_DIR — never a python the operator put there.
_remove_runtime_python_links() {
    local link target
    for link in "$SHIM_DIR"/python*; do
        [ -L "$link" ] || continue
        target=$(readlink "$link" 2>/dev/null) || continue
        case "$target" in
            "$RUNTIME_DIR"/*) rm -f "$link" 2>/dev/null || true ;;
        esac
    done
}

# ── Uninstall ─────────────────────────────────────────────────
uninstall_navig() {
    local preserve_data="${1:-0}"
    local version="${2:-}"
    local _nav_str="NAVIG"
    [ -n "$version" ] && _nav_str="NAVIG $version"

    # Confirmation prompt (skip when -y/--yes or called for reinstall)
    if [ "${_YES:-0}" != "1" ] && [ "${preserve_data}" != "1" ]; then
        # Name what goes: step 3 deletes ~/.navig, the encrypted vault included. The prompt
        # used to ask only "Really uninstall NAVIG?" (measured on a clean Ubuntu VM).
        printf "\n  %b%s%b  Uninstall %s and delete %s — your vault, hosts and settings? [y/N] " \
            "$_YLW" "$(_sym warn)" "$_RST" "$_nav_str" "$HOME/.navig"
        read -r _uninst_reply < /dev/tty || _uninst_reply="n"
        case "$_uninst_reply" in
            [Yy]*) ;;
            *) printf "  Cancelled.\n"; return 0 ;;
        esac
    fi

    # In reinstall mode this is a phase of an install, not an uninstall — announcing
    # "Removing NAVIG" and later "fully uninstalled" would tell the operator their install
    # is gone right before it is rebuilt. Mirrors install.ps1's -ForReinstall.
    if [ "$preserve_data" = "1" ]; then
        row_step "Clearing" "existing installation"
    else
        row_step "Removing" "$_nav_str"
    fi
    _uninstall_ok=1

    # 1. A full uninstall unregisters the daemon service while navig still exists to do
    #    it — otherwise an enabled unit is left pointing at the venv deleted in step 2.
    #    (install.ps1 does the same; a reinstall keeps the service, its venv path is stable.)
    if [ "${preserve_data}" != "1" ] && [ -x "$RUNTIME_VENV/bin/navig" ]; then
        "$RUNTIME_VENV/bin/navig" service uninstall > /dev/null 2>&1 || true
    fi
    # Stop background processes and services
    _stop_navig_background
    log_verbose "Stopped background processes / services"

    # 2. Remove managed runtime + launcher shim (always, so reinstall is clean)
    rm -f "$SHIM_PATH" 2>/dev/null || true
    _remove_runtime_python_links
    if [ -d "$RUNTIME_DIR" ]; then
        if rm -rf "$RUNTIME_DIR" 2>/dev/null; then
            row_ok  "runtime" "removed: $RUNTIME_DIR"
        else
            row_warn "runtime" "could not remove $RUNTIME_DIR"
            _uninstall_ok=0
        fi
    else
        row_warn "runtime" "not found — skipping"
    fi

    # 3. Remove config / data directory
    if [ "$preserve_data" != "1" ]; then
        if [ -d "$HOME/.navig" ]; then
            if rm -rf "$HOME/.navig" 2>/dev/null; then
                row_ok "Config dir" "removed: $HOME/.navig"
            else
                row_warn "Config dir" "could not remove $HOME/.navig"
                _uninstall_ok=0
            fi
        else
            row_warn "Config dir" "not found — skipping"
        fi
    else
        row_warn "Config dir" "preserved (reinstall mode)"
    fi

    # 4. Remove install marker
    rm -f "$HOME/.navig/install.marker" 2>/dev/null || true

    # 5. Clean PATH entries from shell profiles (only lines tagged '# navig')
    local _rc_cleaned=0 rc
    while IFS= read -r rc; do
        [ -f "$rc" ] || continue
        if grep -q '# navig' "$rc" 2>/dev/null; then
            sed -i.bak '/# navig$/d' "$rc" 2>/dev/null || true
            _rc_cleaned=1
            log_verbose "Cleaned PATH entries from $rc"
        fi
    done <<EOF
$(_navig_rc_cleanup_files)
EOF
    if [ "$_rc_cleaned" = "1" ]; then
        row_ok  "Profiles" "PATH entries removed from shell profiles"
        # Not in reinstall mode: fix_path re-adds the same lines a few steps later, so
        # telling the operator to open a new terminal would be advice against the truth.
        [ "$preserve_data" = "1" ] || row_warn "Note" "open a new terminal to apply PATH changes"
    else
        row_warn "Profiles" "no navig PATH entries in shell profiles — skipping"
    fi

    # 6. Done
    if [ "$preserve_data" = "1" ]; then
        if [ "${_uninstall_ok}" = "1" ]; then
            row_ok "Cleared" "previous installation removed — user data kept"
        else
            row_warn "Cleared" "previous installation removed with warnings — check output above."
        fi
    elif [ "${_uninstall_ok}" = "1" ]; then
        row_ok "Done" "$_nav_str fully uninstalled."
    else
        row_warn "Done" "$_nav_str removed with warnings — check output above."
    fi
    return 0
}

# ── Actions ───────────────────────────────────────────────────
# ONE list. The positional case, the validator, the usage text and the invalid-action
# error all read from it, so an action can no longer be advertised without being handled
# — which is precisely how `reinstall` and `repair` shipped as accepted-and-ignored.
_NAVIG_ACTIONS="install uninstall reinstall repair"

_action_is_valid() {
    case " $_NAVIG_ACTIONS " in *" ${1:-} "*) return 0 ;; esac
    return 1
}

# `repair` is an alias for `reinstall`, mirroring install.ps1's Normalize-NavigAction so
# the same word means the same thing on both platforms.
_action_is_reinstall() {
    [ "${1:-}" = "reinstall" ] || [ "${1:-}" = "repair" ]
}

# The extras the CURRENT runtime carries, so a reinstall/repair (which deletes the runtime)
# rebuilds the same capabilities. Only `interactive` was ever reinstalled, so an enabled
# Twilio SMS channel came back without its SDK and refused to register. Probed from the old
# venv BEFORE teardown; prints a comma list for `navig[...]`.
_navig_install_extras() {
    local extras="interactive"
    if [ -x "$RUNTIME_VENV_PY" ] && "$RUNTIME_VENV_PY" -c "import twilio" >/dev/null 2>&1; then
        extras="$extras,sms"
    fi
    printf '%s' "$extras"
}

_actions_help() {
    printf '%s' "$_NAVIG_ACTIONS" | sed 's/ / | /g'
}

# ── Argument defaults ─────────────────────────────────────────
_VERSION="${NAVIG_VERSION:-}"
_ACTION="${NAVIG_ACTION:-install}"
_PROFILE="${NAVIG_PROFILE:-}"
_YES=0
_DRY_RUN=0
_HELP=0
[ "${NAVIG_VERBOSE:-0}" = "1" ] && NAV_VERBOSE=1 || NAV_VERBOSE=0

# ── Argument parsing ──────────────────────────────────────────
_parse_args() {
    while [ $# -gt 0 ]; do
        case "$1" in
            -v|--version)    shift; _VERSION="${1:-}"  ;;
            -a|--action)     shift; _ACTION="${1:-}"   ;;
            -p|--profile)    shift; _PROFILE="${1:-}"  ;;
            --profile=*)     _PROFILE="${1#--profile=}" ;;
            -y|--yes)        _YES=1                     ;;
            --dry-run)       _DRY_RUN=1                 ;;
            --verbose|-V)    NAV_VERBOSE=1              ;;
            -h|--help)       _HELP=1                    ;;
            # Bare positional subcommand, from the one action list. Anything else is
            # ignored, exactly as before.
            *) if _action_is_valid "$1"; then _ACTION="$1"; fi ;;
        esac
        shift
    done
}

show_usage() {
    printf "NAVIG Installer\n\n"
    printf "Usage:\n"
    printf "  curl -fsSL https://navig.run/install.sh | bash\n"
    printf "  bash install.sh [OPTIONS]\n\n"
    printf "Options:\n"
    printf "  -v <ver>    Pin version\n"
    printf "  -a <mode>   %s  (repair = reinstall)\n" "$(_actions_help)"
    printf "  -p <name>   Apply an installation profile after install (cli | minimal | server | full)\n"
    printf "  -y          Skip prompts\n"
    printf "  --verbose   Verbose output\n"
    printf "  --dry-run   Preview only\n"
    printf "  -h          Show this help\n"
}

# ── Main ──────────────────────────────────────────────────────
main() {
    [ "${NAVIG_INSTALL_SH_NO_RUN:-0}" = "1" ] && return

    # Always parse args — works both as a script and when piped via curl | bash -s -- uninstall
    _parse_args "$@"

    if [ "$_HELP" = "1" ]; then show_usage; return; fi
    if ! _action_is_valid "$_ACTION"; then
        print_failure \
            "invalid action" \
            "Unsupported action: $_ACTION" \
            "Use one of: $(_actions_help)" \
            "bash install.sh --action install"
        return 1
    fi

    if [ "$_DRY_RUN" = "1" ]; then
        printf "Dry run mode - no changes will be made\n"
    fi
    export NAVIG_VERBOSE="$NAV_VERBOSE"

    _init_term
    _init_colors
    print_header

    # ── Dry-run preview path (never mutates host) ────────────
    if [ "$_DRY_RUN" = "1" ]; then
        print_section "Dry run"
        row_ok "Action" "$_ACTION"
        # Parsing only: the profile itself is validated and applied by
        # `navig init --profile` (Python owns the valid-name list), which a
        # dry run never reaches — so a bogus name previews, and fails loudly,
        # nonzero, on a real run.
        if [ -n "$_PROFILE" ]; then
            row_ok "Profile" "$_PROFILE"
        fi
        row_ok "Status" "Dry run complete"
        return
    fi

    # ── Uninstall path ────────────────────────────────────────
    if [ "$_ACTION" = "uninstall" ]; then
        _inst_ver=$(navig --version 2>&1 | grep -oE '[0-9]+[.][0-9.]+' | head -1 || true)
        uninstall_navig 0 "${_inst_ver:-}"
        return
    fi

    # ── Reinstall / repair: tear the old install down, then fall through to install ──
    # `reinstall` and `repair` were accepted, validated and documented from the start but
    # never dispatched anywhere, so both silently did a plain overlay install — leaving
    # exactly the stale runtime a reinstall exists to replace. install.ps1 has always had
    # this branch (Invoke-NavigUninstall -PreserveUserData -ForReinstall), and
    # uninstall_navig's whole preserve_data=1 path was written for it and unreachable.
    # User data is preserved; only the managed runtime, shim and PATH lines go, and the
    # install below re-adds the PATH lines idempotently (fix_path).
    local extras; extras=$(_navig_install_extras)
    if _action_is_reinstall "$_ACTION"; then
        if [ -d "$RUNTIME_DIR" ] || [ -e "$SHIM_PATH" ]; then
            print_section "Reinstall"
            uninstall_navig 1
        else
            log_verbose "Reinstall: nothing installed — continuing as a plain install"
        fi
    fi

    # ── Environment ───────────────────────────────────────────
    print_section "Environment"
    detect_os
    local arch; arch=$(uname -m)
    row_ok "OS"    "${OS_TYPE:-$(uname)} $(_sym bullet) $arch"
    row_ok "Shell" "${SHELL:-sh}"

    # ── Runtime ───────────────────────────────────────────────
    # NAVIG bundles its own pinned Python. Nothing is required up front and
    # the system Python is never detected, used, or modified.
    print_section "Runtime"
    row_step "Python" "preparing isolated runtime..."
    if [ "$_DRY_RUN" != "1" ]; then
        install_navig_runtime || {
            print_failure \
                "Could not prepare the NAVIG runtime" \
                "Failed to fetch uv or build the isolated Python $PYTHON_SERIES environment." \
                "Check your network / proxy and re-run. Your system Python is never touched." \
                "curl -fsSL https://navig.run/install.sh | bash"
            exit 1
        }
    fi
    row_ok "Python" "$PYTHON_SERIES $(_sym bullet) isolated (~/.navig/runtime)"

    # ── Install ───────────────────────────────────────────────
    print_section "Install"
    local spec="navig[$extras]"
    [ -n "$_VERSION" ] && spec="navig[$extras]==$_VERSION"
    # NAVIG_INSTALL_SPEC: install THIS spec (a local wheel or path) instead of the PyPI
    # release — how the clean-machine CI tier installs the tree under test.
    [ -n "${NAVIG_INSTALL_SPEC:-}" ] && spec="$NAVIG_INSTALL_SPEC"
    row_step "navig" "installing $spec ..."
    if [ "$_DRY_RUN" != "1" ]; then
        install_navig_uv_pip "$spec" || {
            print_failure \
                "navig install failed" \
                "uv exited with a non-zero code while installing navig into the runtime." \
                "Run manually to see the full output." \
                "$UV_EXE pip install --python \"$RUNTIME_VENV_PY\" --upgrade \"$spec\""
            exit 1
        }
    fi
    row_ok "navig" "installed"

    # ── PATH ──────────────────────────────────────────────────
    if [ "$_DRY_RUN" != "1" ]; then make_shim || row_warn "shim" "could not create $SHIM_PATH"; fi
    fix_path "$SHIM_DIR"
    row_ok "PATH" "$(_sym bullet) $SHIM_DIR"
    setup_config

    # ── Verify ────────────────────────────────────────────────
    print_section "Verify"
    if [ "$_DRY_RUN" = "1" ]; then
        row_ok "navig" "DRY RUN — skipped"
    else
        local nav_ver
        if ! nav_ver=$(verify_navig); then
            print_failure \
                "navig not callable" \
                "navig was installed but is not found on PATH in this session." \
                "Source your shell profile and retry." \
                "source ~/.bashrc && navig --version"
            exit 1
        fi
        local clean_ver; clean_ver=$(echo "$nav_ver" | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1 || echo "$nav_ver")
        row_ok "navig" "$clean_ver"

        # Write install marker so reinstall detection works
        mkdir -p "$HOME/.navig"
        printf "%s\n" "${clean_ver}" > "$HOME/.navig/install.marker"
        log_verbose "Wrote install marker: $HOME/.navig/install.marker"
        _write_terminal_json

        # ── Daemon auto-start / installation profile ─────────────
        # Without -p/--profile this branch is today's path, byte for byte.
        # With one, the PROFILE owns service registration — its `daemon`
        # manifest is applied by `navig init --profile` below (cli/minimal
        # register nothing; server/full register with their flags) — so this
        # script must not also run register_navig_daemon here. NAVIG_NO_DAEMON
        # wins in BOTH paths: checked inside register_navig_daemon for the base
        # path, and before the profile init runs below.
        if [ -n "$_PROFILE" ]; then
            if [ -n "${NAVIG_NO_DAEMON:-}" ]; then
                row_warn "service" "skipped (NAVIG_NO_DAEMON)"
            fi
            if ! "$RUNTIME_VENV/bin/navig" init --profile "$_PROFILE"; then
                print_failure \
                    "installation profile failed" \
                    "navig init --profile $_PROFILE exited non-zero (unknown profile, or a step failed)." \
                    "Valid names are printed by init above; preview with the dry run." \
                    "navig init --profile full --dry-run"
                exit 1
            fi
            row_ok "profile" "$_PROFILE applied"
        elif register_navig_daemon; then
            row_ok   "service" "auto-start enabled"
        else
            row_warn "service" "skipped — run 'navig service install' later"
        fi
        # ── Optional: fzf (best picker UI) ───────────────────────
        if ! command -v fzf > /dev/null 2>&1; then
            _fzf_installed=0
            _as_root=""
            if [ "$(id -u)" = "0" ]; then
                _as_root=" "
            elif command -v sudo > /dev/null 2>&1 && sudo -n true > /dev/null 2>&1; then
                _as_root="sudo -n"
            fi
            case "${OS_PKG:-unknown}" in
                brew)
                    if command -v brew > /dev/null 2>&1; then
                        row_step "fzf" "installing via brew..."
                        brew install fzf > /dev/null 2>&1 && _fzf_installed=1 || true
                    fi ;;
                apt|dnf|pacman)
                    if [ -n "$_as_root" ]; then
                        row_step "fzf" "installing via $OS_PKG..."
                        case "$OS_PKG" in
                            apt)    $_as_root apt-get install -y -qq fzf > /dev/null 2>&1 && _fzf_installed=1 || true ;;
                            dnf)    $_as_root dnf install -y -q fzf > /dev/null 2>&1 && _fzf_installed=1 || true ;;
                            pacman) $_as_root pacman -S --noconfirm --quiet fzf > /dev/null 2>&1 && _fzf_installed=1 || true ;;
                        esac
                    fi ;;
            esac
            if [ "$_fzf_installed" = "1" ]; then
                row_ok "fzf" "installed (best picker UI)"
            else
                log_hint "fzf optional — install for the best picker UI:"
                case "${OS_PKG:-unknown}" in
                    brew)   log_hint "  brew install fzf" ;;
                    apt)    log_hint "  sudo apt install fzf" ;;
                    dnf)    log_hint "  sudo dnf install fzf" ;;
                    pacman) log_hint "  sudo pacman -S fzf" ;;
                    *)      log_hint "  https://github.com/junegunn/fzf#installation" ;;
                esac
            fi
        else
            row_ok "fzf" "already installed"
        fi
        # ── Done ──────────────────────────────────────────────
        print_done "$clean_ver"
    fi
}

main "$@"
