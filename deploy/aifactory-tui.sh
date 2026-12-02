#!/usr/bin/env bash
# Terminal UI for aifactory-setup.sh: the animated TCMB AI Factory splash,
# spinners for long steps and readable failures.
#
# This file is sourced, never executed. It only draws when stdout is a capable
# terminal; otherwise aifactory-setup.sh keeps printing its plain
# "[aifactory-setup] ..." lines (automation, the root updater, CI and log
# files see exactly the output they always did).
#
#   --plain / AIFACTORY_PLAIN=1     force the plain output
#   AIFACTORY_NO_ANIMATION=1        keep the styled output, skip all motion
#   NO_COLOR=1                      keep the layout, drop the colours
#
# While a step runs, its command output goes to the setup log instead of the
# screen; the last line is shown under the spinner and the tail is printed if
# the step fails.

AIF_TUI=0
# Read by fail() in aifactory-setup.sh.
# shellcheck disable=SC2034
AIF_STEP_ACTIVE=0
AIF_GLYPHS=ascii
AIF_COLOR=none
AIF_ANIMATE=1
AIF_COLS=80
AIF_ROWS=24
AIF_TTY=1
AIF_LOG=""
AIF_SPINNER_PID=""
AIF_STEP_LABEL=""
AIF_STEP_STARTED=0
AIF_STEP_LOG_OFFSET=0
AIF_ERROR_SHOWN=0
AIF_CURSOR_HIDDEN=0

# The installer mark: a crescent with an AI spark, drawn as 32x28 pixels. Two
# pixels share one terminal cell through the half-block characters.
#   r crescent   s spark   w spark core   m small spark
AIF_LOGO_PIXELS=(
    "...........rrrrrrr.............."
    "........rrrrrrr................."
    ".......rrrrrr...............m..."
    ".....rrrrrrr...............mmm.."
    "....rrrrrrr.................m..."
    "....rrrrrr......................"
    "...rrrrrrr............s........."
    "..rrrrrrr.............s........."
    "..rrrrrrr............sss........"
    "..rrrrrr.............sss........"
    ".rrrrrrr...........sssssss......"
    ".rrrrrrr.........ssssswsssss...."
    ".rrrrrrr...........sssssss......"
    ".rrrrrrr.............sss........"
    ".rrrrrrr.............sss........"
    ".rrrrrrrr.............s........."
    ".rrrrrrrr.............s........."
    ".rrrrrrrr......................."
    "..rrrrrrrr......................"
    "..rrrrrrrrr....................."
    "..rrrrrrrrrr...................."
    "...rrrrrrrrrr..................."
    "....rrrrrrrrrrr................."
    "....rrrrrrrrrrrrr.....rrrr......"
    ".....rrrrrrrrrrrrrrrrrrrr......."
    ".......rrrrrrrrrrrrrrrr........."
    "........rrrrrrrrrrrrrr.........."
    "...........rrrrrrrr............."
)
# The animation frame (0-9, then a-z) at which each pixel is drawn: the
# crescent is swept from its upper horn to its lower one, then the sparks
# open from their centres.
AIF_LOGO_ORDER=(
    "...........2111100.............."
    "........3222111................."
    ".......332222...............o..."
    ".....3333322...............ono.."
    "....4433332.................o..."
    "....444333......................"
    "...4444433............l........."
    "..5554444.............k........."
    "..5555444............jjj........"
    "..555555.............ihi........"
    ".6665555...........jihghij......"
    ".6666665.........lkjhgfghjkl...."
    ".6666666...........jihghij......"
    ".7766666.............ihi........"
    ".7777777.............jjj........"
    ".77777778.............k........."
    ".77788888.............l........."
    ".88888889......................."
    "..88889999......................"
    "..8889999aa....................."
    "..899999aaab...................."
    "...9999aaabbb..................."
    "....99aaaabbccc................."
    "....9aaaabbbcccdd.....ffgg......"
    ".....aaabbbbcccddeeeeffff......."
    ".......abbbbcccdddeeeff........."
    "........bbbccccdddeeee.........."
    "...........ccccddde............."
)
AIF_LOGO_WIDTH=32
AIF_LOGO_ROWS=14
AIF_LOGO_LAST_FRAME=24
AIF_LOGO_SETTLED=1000

# "TCMB" and "AI FACTORY" in a 3x5 pixel font, again two pixels per cell.
AIF_WORD_TCMB=(
    "▀█▀ █▀▀ █▄ ▄█ █▀▄"
    " █  █   █ ▀ █ █▀▄"
    " ▀  ▀▀▀ ▀   ▀ ▀▀ "
)
AIF_WORD_FACTORY=(
    "█▀█ █    █▀▀ █▀█ █▀▀ ▀█▀ █▀█ █▀▄ █ █"
    "█▀█ █    █▀  █▀█ █    █  █ █ █▀▄  █ "
    "▀ ▀ ▀    ▀   ▀ ▀ ▀▀▀  ▀  ▀▀▀ ▀ ▀  ▀ "
)
AIF_PANEL_WIDTH=36
AIF_TAGLINE="Yapay Zeka Geliştirme Platformu"
AIF_TAGLINE_ASCII="Yapay Zeka Gelistirme Platformu"

aif_put() {
    printf '%s' "$*" 1>&"${AIF_TTY}"
}

aif_line() {
    printf '%s\n' "$*" 1>&"${AIF_TTY}"
}

aif_pause() {
    if [[ "${AIF_ANIMATE}" -eq 1 ]]; then
        sleep "$1"
    fi
}

aif_hide_cursor() {
    AIF_CURSOR_HIDDEN=1
    aif_put $'\e[?25l'
}

aif_show_cursor() {
    if [[ "${AIF_CURSOR_HIDDEN}" -eq 1 ]]; then
        AIF_CURSOR_HIDDEN=0
        aif_put $'\e[?25h'
    fi
}

# Decide whether this terminal gets the animated UI. Returns non-zero for the
# plain output.
aif_tui_detect() {
    local argument charmap colors
    for argument in "$@"; do
        if [[ "${argument}" == "--plain" ]]; then
            return 1
        fi
    done
    if [[ "${AIFACTORY_PLAIN:-0}" == "1" ]]; then
        return 1
    fi
    if [[ ! -t 1 || ! -t 2 ]]; then
        return 1
    fi
    case "${TERM:-dumb}" in
        dumb|unknown) return 1 ;;
    esac

    # sudo drops COLORTERM, so most runs use the 256-colour palette.
    if [[ -n "${NO_COLOR:-}" ]]; then
        AIF_COLOR=none
    elif [[ "${COLORTERM:-}" == "truecolor" || "${COLORTERM:-}" == "24bit" ]]; then
        AIF_COLOR=truecolor
    else
        colors="$(tput colors 2>/dev/null || true)"
        if [[ "${TERM}" == *256color* ]] || [[ "${colors}" =~ ^[0-9]+$ && "${colors}" -ge 256 ]]; then
            AIF_COLOR=256
        else
            AIF_COLOR=16
        fi
    fi

    # The Linux virtual console has neither Braille nor most symbols.
    charmap="$(locale charmap 2>/dev/null || true)"
    if [[ "${charmap}" == "UTF-8" && "${TERM}" != "linux" ]]; then
        AIF_GLYPHS=unicode
    else
        AIF_GLYPHS=ascii
    fi

    if [[ "${AIFACTORY_NO_ANIMATION:-0}" == "1" ]]; then
        AIF_ANIMATE=0
    fi
    return 0
}

aif_measure() {
    local size
    size="$(stty size 2>/dev/null <&"${AIF_TTY}" || true)"
    if [[ "${size}" =~ ^([0-9]+)\ ([0-9]+)$ ]] \
        && [[ "${BASH_REMATCH[1]}" -gt 0 && "${BASH_REMATCH[2]}" -gt 0 ]]; then
        AIF_ROWS="${BASH_REMATCH[1]}"
        AIF_COLS="${BASH_REMATCH[2]}"
    else
        AIF_ROWS="${LINES:-24}"
        AIF_COLS="${COLUMNS:-80}"
    fi
}

aif_palette() {
    local esc=$'\e'
    C_RESET="${esc}[0m"
    C_BOLD="${esc}[1m"
    case "${AIF_COLOR}" in
        truecolor)
            C_BRAND="${esc}[38;2;230;0;57m"
            C_GOLD="${esc}[38;2;223;207;138m"
            C_OK="${esc}[38;2;63;185;80m"
            C_WARN="${esc}[38;2;219;171;9m"
            C_MUTED="${esc}[38;2;125;133;144m"
            C_GLOW="${esc}[1;38;2;245;200;66m"
            ;;
        256)
            C_BRAND="${esc}[38;5;160m"
            C_GOLD="${esc}[38;5;186m"
            C_OK="${esc}[38;5;71m"
            C_WARN="${esc}[38;5;178m"
            C_MUTED="${esc}[38;5;245m"
            C_GLOW="${esc}[1;38;5;221m"
            ;;
        16)
            C_BRAND="${esc}[31m"
            C_GOLD="${esc}[33m"
            C_OK="${esc}[32m"
            C_WARN="${esc}[33m"
            C_MUTED="${esc}[2m"
            C_GLOW="${esc}[1;33m"
            ;;
        *)
            C_BRAND=""
            C_GOLD=""
            C_OK=""
            C_WARN=""
            C_MUTED="${esc}[2m"
            C_GLOW="${esc}[1m"
            ;;
    esac
    if [[ "${AIF_GLYPHS}" == "unicode" ]]; then
        G_BAR="│"
        G_ACTIVE="◆"
        G_OK="✓"
        G_FAIL="✗"
        G_WARN="▲"
        G_END="└"
        G_DOT="·"
        G_RULE="─"
        G_ELLIPSIS="…"
        AIF_SPINNER_FRAMES=("⠋" "⠙" "⠹" "⠸" "⠼" "⠴" "⠦" "⠧" "⠇" "⠏")
    else
        G_BAR="|"
        G_ACTIVE="*"
        G_OK="+"
        G_FAIL="x"
        G_WARN="!"
        G_END="\`"
        G_DOT="-"
        G_RULE="-"
        G_ELLIPSIS="..."
        AIF_SPINNER_FRAMES=("|" "/" "-" "\\")
        AIF_TAGLINE="${AIF_TAGLINE_ASCII}"
    fi
}

aif_log_open() {
    local candidate="${AIFACTORY_SETUP_LOG:-/var/log/aifactory-setup.log}"
    if ! (umask 077; : >>"${candidate}") 2>/dev/null; then
        candidate="$(mktemp --suffix=.log "${TMPDIR:-/tmp}/aifactory-setup.XXXXXX")"
    fi
    AIF_LOG="${candidate}"
    export AIFACTORY_SETUP_LOG="${AIF_LOG}"
    printf '\n===== aifactory-setup %s =====\n' "$(date '+%Y-%m-%d %H:%M:%S %z')" >>"${AIF_LOG}"
}

# --- emblem -----------------------------------------------------------------

# Sets AIF_PX to the SGR foreground parameters of one emblem pixel at the
# given animation frame, or to "" while the pixel is not drawn yet.
# Arguments: class order x y frame
aif_logo_pixel() {
    local class="$1" age=$(( $5 - $2 )) shade=$(( $3 + $4 ))
    AIF_PX=""
    if [[ "${class}" == "." ]] || (( age < 0 )); then
        return 0
    fi
    # A pixel is drawn white, then pink, before it settles: the glowing tip
    # of the stroke.
    case "${AIF_COLOR}:${age}" in
        none:*) AIF_PX="39"; return 0 ;;
        truecolor:0) AIF_PX="38;2;255;224;130"; return 0 ;;
        truecolor:1) AIF_PX="38;2;255;130;160"; return 0 ;;
        256:0) AIF_PX="38;5;222"; return 0 ;;
        256:1) AIF_PX="38;5;211"; return 0 ;;
        16:0) AIF_PX="93"; return 0 ;;
    esac
    case "${AIF_COLOR}:${class}" in
        truecolor:r) AIF_PX="38;2;$(( 238 - shade ));0;$(( 58 - shade / 4 ))" ;;
        truecolor:w) AIF_PX="38;2;255;240;176" ;;
        truecolor:*) AIF_PX="38;2;240;180;41" ;;
        256:r) AIF_PX="38;5;160" ;;
        256:w) AIF_PX="38;5;229" ;;
        256:*) AIF_PX="38;5;214" ;;
        16:r) AIF_PX="31" ;;
        16:w) AIF_PX="93" ;;
        *) AIF_PX="33" ;;
    esac
}

# Sets AIF_CELL to one terminal cell of the emblem (two stacked pixels).
# Arguments: column row frame
aif_logo_cell() {
    local x="$1" row="$2" frame="$3" top bottom background
    local upper=$(( row * 2 )) lower=$(( row * 2 + 1 ))
    aif_logo_pixel "${AIF_LOGO_PIXELS[upper]:x:1}" \
        "${AIF_LOGO_FRAME[upper * AIF_LOGO_WIDTH + x]}" "${x}" "${upper}" "${frame}"
    top="${AIF_PX}"
    aif_logo_pixel "${AIF_LOGO_PIXELS[lower]:x:1}" \
        "${AIF_LOGO_FRAME[lower * AIF_LOGO_WIDTH + x]}" "${x}" "${lower}" "${frame}"
    bottom="${AIF_PX}"
    if [[ -z "${top}" && -z "${bottom}" ]]; then
        AIF_CELL=$'\e[0m '
    elif [[ -z "${bottom}" ]]; then
        AIF_CELL=$'\e[0;'"${top}m▀"
    elif [[ -z "${top}" ]]; then
        AIF_CELL=$'\e[0;'"${bottom}m▄"
    elif [[ "${top}" == "${bottom}" ]]; then
        AIF_CELL=$'\e[0;'"${top}m█"
    else
        if [[ "${bottom}" == 38\;* ]]; then
            background="48;${bottom#38;}"
        else
            background="$(( bottom + 10 ))"
        fi
        AIF_CELL=$'\e[0;'"${top};${background}m▀"
    fi
}

# Decode AIF_LOGO_ORDER into AIF_LOGO_FRAME (one integer per pixel).
aif_logo_prepare() {
    local alphabet="0123456789abcdefghijklmnopqrstuvwxyz" x y line character prefix
    AIF_LOGO_FRAME=()
    for (( y = 0; y < AIF_LOGO_ROWS * 2; y++ )); do
        line="${AIF_LOGO_ORDER[y]}"
        for (( x = 0; x < AIF_LOGO_WIDTH; x++ )); do
            character="${line:x:1}"
            if [[ "${character}" == "." ]]; then
                AIF_LOGO_FRAME+=(9999)
            else
                prefix="${alphabet%%"${character}"*}"
                AIF_LOGO_FRAME+=("${#prefix}")
            fi
        done
    done
}

# Sets AIF_ROW to one finished emblem row.
aif_logo_row() {
    local row="$1" x
    AIF_ROW=""
    for (( x = 0; x < AIF_LOGO_WIDTH; x++ )); do
        aif_logo_cell "${x}" "${row}" "${AIF_LOGO_SETTLED}"
        AIF_ROW+="${AIF_CELL}"
    done
    AIF_ROW+="${C_RESET}"
}

# --- splash -----------------------------------------------------------------

# Sets AIF_PANEL to the line next to the emblem at the given emblem row.
aif_splash_panel_line() {
    local row="$1" rule
    case "${row}" in
        1|2|3) AIF_PANEL="${C_BOLD}${AIF_WORD_TCMB[row - 1]}${C_RESET}" ;;
        5|6|7) AIF_PANEL="${C_BRAND}${AIF_WORD_FACTORY[row - 5]}${C_RESET}" ;;
        9) AIF_PANEL="${AIF_TAGLINE}" ;;
        10)
            printf -v rule '%*s' "${AIF_PANEL_WIDTH}" ''
            AIF_PANEL="${C_GOLD}${rule// /${G_RULE}}${C_RESET}"
            ;;
        11) AIF_PANEL="${C_MUTED}${AIF_SPLASH_INFO}${C_RESET}" ;;
        *) AIF_PANEL="" ;;
    esac
}

aif_splash_full_static() {
    local row
    aif_line ""
    for (( row = 0; row < AIF_LOGO_ROWS; row++ )); do
        aif_logo_row "${row}"
        aif_splash_panel_line "${row}"
        aif_line "   ${AIF_ROW}    ${AIF_PANEL}"
    done
    aif_line ""
}

# Draw text at an emblem row and a screen column; the cursor rests on the
# line below the splash between frames.
aif_splash_at() {
    AIF_FRAME+=$'\e7\e['"$(( AIF_LOGO_ROWS + 1 - $1 ))"$'A\e['"$2"$'G'"$3"$'\e8'
}

# Reveal a word from the left with a bright leading edge.
# Arguments: row column text colour revealed-columns
aif_splash_word() {
    local row="$1" column="$2" text="$3" colour="$4" revealed="$5" settled
    if (( revealed <= 0 )); then
        return 0
    fi
    if (( revealed >= ${#text} + 2 )); then
        aif_splash_at "${row}" "${column}" "${colour}${text}${C_RESET}"
        return 0
    fi
    settled=$(( revealed > 2 ? revealed - 2 : 0 ))
    aif_splash_at "${row}" "${column}" \
        "${colour}${text:0:settled}${C_GLOW}${text:settled:revealed - settled}${C_RESET}"
}

aif_splash_full_animated() {
    local -a bucket=()
    local x row pixel frame index delta entry line column=40 shown ramp rule
    local -a fade=("38;5;238" "38;5;241" "38;5;244" "38;5;248")

    # Which cells change at which frame: a pixel is redrawn when it appears
    # and for the two frames it takes to settle.
    for (( row = 0; row < AIF_LOGO_ROWS; row++ )); do
        for (( x = 0; x < AIF_LOGO_WIDTH; x++ )); do
            for pixel in $(( row * 2 )) $(( row * 2 + 1 )); do
                frame="${AIF_LOGO_FRAME[pixel * AIF_LOGO_WIDTH + x]}"
                if (( frame < 9999 )); then
                    for delta in 0 1 2; do
                        index=$(( frame + delta ))
                        bucket[index]+="${x}:${row} "
                    done
                fi
            done
        done
    done

    aif_hide_cursor
    for (( row = 0; row < AIF_LOGO_ROWS + 2; row++ )); do
        aif_line ""
    done
    for (( frame = 0; frame <= AIF_LOGO_LAST_FRAME + 5; frame++ )); do
        AIF_FRAME=""
        for entry in ${bucket[frame]:-}; do
            x="${entry%%:*}"
            row="${entry##*:}"
            aif_logo_cell "${x}" "${row}" "${frame}"
            aif_splash_at "${row}" "$(( 4 + x ))" "${AIF_CELL}"
        done
        if (( frame >= 3 && frame <= 13 )); then
            for line in 0 1 2; do
                aif_splash_word "$(( 1 + line ))" "${column}" "${AIF_WORD_TCMB[line]}" \
                    "${C_BOLD}" "$(( (frame - 3) * 2 ))"
            done
        fi
        if (( frame >= 8 && frame <= 21 )); then
            for line in 0 1 2; do
                aif_splash_word "$(( 5 + line ))" "${column}" "${AIF_WORD_FACTORY[line]}" \
                    "${C_BRAND}" "$(( (frame - 8) * 3 ))"
            done
        fi
        if (( frame >= 19 && frame <= 23 )); then
            if (( frame == 23 )) || [[ "${AIF_COLOR}" != "truecolor" && "${AIF_COLOR}" != "256" ]]; then
                ramp="${C_RESET}"
            else
                ramp=$'\e['"${fade[frame - 19]}m"
            fi
            aif_splash_at 9 "${column}" "${ramp}${AIF_TAGLINE}${C_RESET}"
        fi
        if (( frame >= 22 && frame <= 27 )); then
            shown=$(( (frame - 21) * 6 ))
            printf -v rule '%*s' "${shown}" ''
            aif_splash_at 10 "${column}" "${C_GOLD}${rule// /${G_RULE}}${C_RESET}"
        fi
        if (( frame == 28 )); then
            aif_splash_at 11 "${column}" "${C_MUTED}${AIF_SPLASH_INFO}${C_RESET}"
        fi
        aif_put "${AIF_FRAME}"
        sleep 0.022
    done
    aif_show_cursor
}

aif_splash_wordmark() {
    local line
    aif_line ""
    for line in "${AIF_WORD_TCMB[@]}"; do
        aif_line "  ${C_BOLD}${line}${C_RESET}"
    done
    aif_line ""
    for line in "${AIF_WORD_FACTORY[@]}"; do
        aif_line "  ${C_BRAND}${line}${C_RESET}"
    done
    aif_line ""
    aif_line "  ${AIF_TAGLINE}"
    aif_line "  ${C_MUTED}${AIF_SPLASH_INFO}${C_RESET}"
    aif_line ""
}

aif_splash_text() {
    aif_line ""
    aif_line "  ${C_BOLD}TCMB ${C_BRAND}AI FACTORY${C_RESET}"
    aif_line "  ${AIF_TAGLINE}"
    aif_line "  ${C_MUTED}${AIF_SPLASH_INFO}${C_RESET}"
    aif_line ""
}

# Arguments: project directory, then the installer arguments.
aif_splash() {
    local project_dir="$1" version="" argument animate="${AIF_ANIMATE}"
    shift
    if [[ -r "${project_dir}/app/__init__.py" ]]; then
        version="$(sed -n "s/^__version__ *= *[\"']\([^\"']*\)[\"'].*/\1/p" \
            "${project_dir}/app/__init__.py" | head -n 1)"
    fi
    AIF_SPLASH_INFO="Setup"
    if [[ -n "${version}" ]]; then
        AIF_SPLASH_INFO+=" ${G_DOT} v${version}"
    fi
    AIF_SPLASH_INFO+=" ${G_DOT} $(hostname 2>/dev/null || printf 'localhost')"
    AIF_SPLASH_INFO="${AIF_SPLASH_INFO:0:AIF_PANEL_WIDTH}"
    # A status query should answer at once.
    for argument in "$@"; do
        if [[ "${argument}" == "status" ]]; then
            animate=0
        fi
    done

    if [[ "${AIF_GLYPHS}" != "unicode" || "${AIF_COLS}" -lt 40 ]]; then
        aif_splash_text
    elif [[ "${AIF_COLS}" -lt 78 || "${AIF_ROWS}" -lt 22 ]]; then
        aif_splash_wordmark
    else
        aif_logo_prepare
        if [[ "${animate}" -eq 1 ]]; then
            aif_splash_full_animated
        else
            aif_splash_full_static
        fi
    fi
}

# --- sections, checks and steps ----------------------------------------------

aif_section() {
    aif_line "  ${C_BRAND}${G_ACTIVE}${C_RESET}  ${C_BOLD}$*${C_RESET}"
    aif_line "  ${C_MUTED}${G_BAR}${C_RESET}"
}

aif_bar() {
    aif_line "  ${C_MUTED}${G_BAR}${C_RESET}${1:+  $1}"
}

# Sets AIF_FITTED to text shortened to a number of columns.
aif_fit() {
    local text="$1" width="$2"
    if (( width < 1 )); then
        AIF_FITTED=""
    elif (( ${#text} > width )); then
        AIF_FITTED="${text:0:width - ${#G_ELLIPSIS}}${G_ELLIPSIS}"
    else
        AIF_FITTED="${text}"
    fi
}

# A finished item: label and what was found.
aif_check() {
    local label="$1" detail="${2:-}" padded
    printf -v padded '%-26s' "${label}"
    aif_fit "${detail}" "$(( AIF_COLS - 36 ))"
    aif_line "  ${C_MUTED}${G_BAR}${C_RESET}  ${C_OK}${G_OK}${C_RESET} ${padded} ${C_MUTED}${AIF_FITTED}${C_RESET}"
    aif_pause 0.05
}

aif_elapsed() {
    local seconds="$1"
    if (( seconds >= 60 )); then
        printf -v AIF_ELAPSED '%dm %02ds' "$(( seconds / 60 ))" "$(( seconds % 60 ))"
    else
        AIF_ELAPSED="${seconds}s"
    fi
}

aif_spinner_start() {
    local label="$1"
    AIF_STEP_LABEL="${label}"
    AIF_STEP_STARTED="${SECONDS}"
    AIF_STEP_LOG_OFFSET="$(wc -c <"${AIF_LOG}" 2>/dev/null || printf '0')"
    printf '\n--- %s\n' "${label}" >>"${AIF_LOG}"
    aif_measure
    if [[ "${AIF_ANIMATE}" -eq 0 ]]; then
        aif_put "  ${C_MUTED}${G_BAR}${C_RESET}  ${C_BRAND}${G_DOT}${C_RESET} ${label}${G_ELLIPSIS}"
        return 0
    fi
    aif_hide_cursor
    (
        trap 'exit 0' TERM
        frame=0
        detail=""
        width=$(( AIF_COLS - 12 ))
        (( width < 20 )) && width=20
        count="${#AIF_SPINNER_FRAMES[@]}"
        length="${#label}"
        while :; do
            aif_elapsed "$(( SECONDS - AIF_STEP_STARTED ))"
            # A highlight travels across the label while the step runs.
            position=$(( (frame % (length + 12)) - 3 ))
            from=$(( position < 0 ? 0 : position ))
            to=$(( position + 3 < 0 ? 0 : position + 3 ))
            shimmer="${label:0:from}${C_GLOW}${label:from:to - from}${C_RESET}${label:to}"
            if (( frame % 4 == 0 )); then
                detail="$(tail -c 2048 "${AIF_LOG}" 2>/dev/null | tail -n 1 || true)"
                detail="${detail##*$'\r'}"
                detail="${detail//[^[:print:]]/}"
                if [[ "${detail}" == "--- ${label}" ]]; then
                    detail=""
                fi
                detail="${detail:0:width}"
            fi
            printf '\r\e[2K  %s%s%s  %s%s%s %s  %s%s%s\n\e[2K  %s%s%s    %s%s%s\e[1A\r' \
                "${C_MUTED}" "${G_BAR}" "${C_RESET}" \
                "${C_BRAND}" "${AIF_SPINNER_FRAMES[frame % count]}" "${C_RESET}" \
                "${shimmer}" \
                "${C_MUTED}" "${AIF_ELAPSED}" "${C_RESET}" \
                "${C_MUTED}" "${G_BAR}" "${C_RESET}" \
                "${C_MUTED}" "${detail}" "${C_RESET}"
            sleep 0.08
            frame=$(( frame + 1 ))
        done
    ) 1>&"${AIF_TTY}" 2>/dev/null &
    AIF_SPINNER_PID=$!
}

# Stop the spinner and leave the cursor at the start of its (cleared) line.
aif_spinner_stop() {
    if [[ -n "${AIF_SPINNER_PID}" ]]; then
        kill -TERM "${AIF_SPINNER_PID}" 2>/dev/null || true
        wait "${AIF_SPINNER_PID}" 2>/dev/null || true
        AIF_SPINNER_PID=""
    fi
    aif_put $'\r\e[J'
    aif_show_cursor
}

# Run a command behind a spinner; its output goes to the setup log. The
# command stays in the foreground of this shell, so errexit, variables set by
# shell functions and Ctrl-C behave exactly as without the UI. A failure ends
# the script and is drawn by aif_on_exit.
aif_step() {
    local label="$1" padded
    shift
    aif_spinner_start "${label}"
    AIF_STEP_ACTIVE=1
    "$@" >>"${AIF_LOG}" 2>&1
    # shellcheck disable=SC2034
    AIF_STEP_ACTIVE=0
    aif_spinner_stop
    aif_elapsed "$(( SECONDS - AIF_STEP_STARTED ))"
    printf -v padded '%-26s' "${label}"
    aif_line "  ${C_MUTED}${G_BAR}${C_RESET}  ${C_OK}${G_OK}${C_RESET} ${padded} ${C_MUTED}${AIF_ELAPSED}${C_RESET}"
    AIF_STEP_LABEL=""
}

# Print text under the guide bar, folded to the terminal width.
aif_paragraph() {
    local colour="$1" text="$2" line width=$(( AIF_COLS - 8 ))
    (( width < 30 )) && width=30
    while IFS= read -r line; do
        aif_line "  ${C_MUTED}${G_BAR}${C_RESET}  ${colour}${line}${C_RESET}"
    done < <(printf '%s\n' "${text}" | fold -s -w "${width}")
}

aif_error() {
    AIF_ERROR_SHOWN=1
    aif_bar
    aif_line "  ${C_BRAND}${G_FAIL}${C_RESET}  ${C_BOLD}Setup cannot continue${C_RESET}"
    aif_paragraph "" "$*"
    aif_line "  ${C_MUTED}${G_END}${C_RESET}"
}

# A message the operator has to act on. Arguments: title, then body lines.
aif_notice() {
    local title="$1" line
    shift
    aif_bar
    aif_line "  ${C_WARN}${G_WARN}${C_RESET}  ${C_BOLD}${title}${C_RESET}"
    aif_bar
    for line in "$@"; do
        aif_bar "${line}"
    done
    aif_line "  ${C_MUTED}${G_END}${C_RESET}"
}

aif_on_exit() {
    local status=$? line count=0 width step_output reason
    trap - EXIT
    if [[ "${AIF_TUI}" -ne 1 ]]; then
        exit "${status}"
    fi
    if (( status == 130 || status == 143 )); then
        if [[ -n "${AIF_STEP_LABEL}" ]]; then
            aif_spinner_stop
            aif_elapsed "$(( SECONDS - AIF_STEP_STARTED ))"
            aif_line "  ${C_MUTED}${G_BAR}${C_RESET}  ${C_WARN}${G_FAIL}${C_RESET} ${AIF_STEP_LABEL}  ${C_MUTED}interrupted after ${AIF_ELAPSED}${C_RESET}"
        fi
        aif_show_cursor
        aif_bar
        aif_line "  ${C_WARN}${G_FAIL}${C_RESET}  ${C_BOLD}Setup interrupted.${C_RESET} ${C_MUTED}Run it again to continue.${C_RESET}"
        aif_line ""
    elif [[ -n "${AIF_STEP_LABEL}" ]]; then
        # A step failed while its output went to the log: show the end of it.
        aif_spinner_stop
        aif_elapsed "$(( SECONDS - AIF_STEP_STARTED ))"
        aif_measure
        aif_line "  ${C_MUTED}${G_BAR}${C_RESET}  ${C_BRAND}${G_FAIL}${C_RESET} ${AIF_STEP_LABEL}  ${C_MUTED}failed after ${AIF_ELAPSED}${C_RESET}"
        aif_bar
        step_output="$(tail -c "+$(( AIF_STEP_LOG_OFFSET + 1 ))" "${AIF_LOG}" 2>/dev/null \
            | grep -v -e '^--- ' -e '^$' || true)"
        reason="$(printf '%s\n' "${step_output}" \
            | sed -n 's/^\[aifactory-setup\] ERROR: //p' | tail -n 1)"
        width=$(( AIF_COLS - 10 ))
        while IFS= read -r line; do
            line="${line##*$'\r'}"
            line="${line//[^[:print:]]/}"
            if [[ -z "${line}" || "${line}" == "[aifactory-setup] ERROR: "* ]]; then
                continue
            fi
            aif_fit "${line}" "${width}"
            aif_line "  ${C_MUTED}${G_BAR}    ${AIF_FITTED}${C_RESET}"
            count=$(( count + 1 ))
        done < <(printf '%s\n' "${step_output}" | tail -n 12)
        if (( count == 0 )); then
            aif_bar "${C_MUTED}  (the command printed nothing)${C_RESET}"
        fi
        aif_bar
        aif_line "  ${C_BRAND}${G_FAIL}${C_RESET}  ${C_BOLD}Setup stopped${C_RESET}"
        if [[ -n "${reason}" ]]; then
            aif_paragraph "" "${reason}"
        fi
        aif_bar "${C_MUTED}Full output: ${AIF_LOG}${C_RESET}"
        aif_line "  ${C_MUTED}${G_END}${C_RESET}"
    elif (( status != 0 )) && [[ "${AIF_ERROR_SHOWN}" -eq 0 ]]; then
        aif_show_cursor
        aif_line "  ${C_BRAND}${G_FAIL}${C_RESET}  ${C_BOLD}Setup stopped (exit ${status})${C_RESET}"
        aif_bar "${C_MUTED}Log: ${AIF_LOG}${C_RESET}"
    fi
    aif_show_cursor
    exit "${status}"
}

# Start the UI when the terminal supports it. Arguments: project directory,
# then the installer arguments. Leaves AIF_TUI=0 for the plain output.
aif_tui_start() {
    local project_dir="$1"
    shift
    if ! aif_tui_detect "$@"; then
        AIF_TUI=0
        return 0
    fi
    AIF_TUI=1
    exec {AIF_TTY}>&1
    aif_measure
    aif_palette
    aif_log_open
    trap aif_on_exit EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    aif_splash "${project_dir}" "$@"
    # The Python installer continues below the same guide bar.
    export AIFACTORY_TUI_SPLASH=1
    export AIFACTORY_TUI_COLOR="${AIF_COLOR}"
    export AIFACTORY_TUI_GLYPHS="${AIF_GLYPHS}"
}

# Hand the terminal back before the Python installer takes over.
aif_tui_finish() {
    if [[ "${AIF_TUI}" -ne 1 ]]; then
        return 0
    fi
    aif_show_cursor
    trap - EXIT INT TERM
    exec {AIF_TTY}>&-
    AIF_TTY=1
}
