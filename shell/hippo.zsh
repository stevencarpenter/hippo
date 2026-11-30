[[ -n "${_HIPPO_HOOK_LOADED}" ]] && return
zmodload zsh/datetime || return
_HIPPO_HOOK_LOADED=1

autoload -Uz add-zsh-hook

typeset -g _HIPPO_LAST_GIT_CWD=""
typeset -g _HIPPO_LAST_GIT_TS=0
typeset -g _HIPPO_GIT_REPO=""
typeset -g _HIPPO_GIT_BRANCH=""
typeset -g _HIPPO_GIT_COMMIT=""
typeset -g _HIPPO_GIT_DIRTY=""

typeset -g _HIPPO_OUTPUT_HEAD=${_HIPPO_OUTPUT_HEAD:-50}
typeset -g _HIPPO_OUTPUT_TAIL=${_HIPPO_OUTPUT_TAIL:-100}
typeset -g _HIPPO_OUTPUT_FILE="/tmp/hippo-output.$$"
typeset -g _HIPPO_CAPTURE_DIR=""

# Opt in only for noninteractive commands. Ordinary commands keep their TTYs.
hippo_capture() {
    setopt localoptions multios
    if (( ZSH_SUBSHELL != 0 )); then
        print -u2 'hippo_capture: only foreground commands in the parent shell are supported'
        return 2
    fi
    if (( $# == 0 )); then
        print -u2 'usage: hippo_capture command [args...]'
        return 2
    fi
    if [[ -z "${_HIPPO_CAPTURE_DIR}" ]]; then
        local capture_dir
        capture_dir=$(mktemp -d "${TMPDIR:-/tmp}/hippo-capture.XXXXXXXX") || {
            "$@"
            return $?
        }
        _HIPPO_CAPTURE_DIR="${capture_dir:A}"
    fi
    # Native multios copies each stream to its original destination and a file.
    # The group waits for those copies before precmd can send the event.
    { "$@" } >&1 >>|"${_HIPPO_CAPTURE_DIR}/stdout" 2>&2 2>>|"${_HIPPO_CAPTURE_DIR}/stderr"
}

_hippo_capture_cleanup() {
    [[ -n "${_HIPPO_CAPTURE_DIR}" ]] && command rm -rf -- "${_HIPPO_CAPTURE_DIR}"
    _HIPPO_CAPTURE_DIR=""
}

_hippo_truncate_output() {
    local file="$1"
    [[ -f "$file" ]] || return
    [[ -s "$file" ]] || return

    local total head_n tail_n
    total=$(wc -l < "$file")
    total=${total##* }
    head_n=${_HIPPO_OUTPUT_HEAD}
    tail_n=${_HIPPO_OUTPUT_TAIL}

    local max_lines=$(( head_n + tail_n ))
    if (( total <= max_lines )); then
        cat "$file"
    else
        local omitted=$(( total - head_n - tail_n ))
        head -n "${head_n}" "$file"
        printf '... (%d lines omitted) ...\n' "${omitted}"
        tail -n "${tail_n}" "$file"
    fi
}

_hippo_preexec() {
    _HIPPO_CMD="$1"
    _HIPPO_CWD="$PWD"
    _HIPPO_START="${EPOCHREALTIME}"
    : > "${_HIPPO_OUTPUT_FILE}"
}

_hippo_precmd() {
    local exit_code=$?

    [[ -z "${_HIPPO_CMD}" ]] && return

    local end="${EPOCHREALTIME}"
    local duration_ms=$(( (${end} - ${_HIPPO_START}) * 1000 ))
    duration_ms=${duration_ms%.*}
    [[ -z "${duration_ms}" ]] && duration_ms=0

    local now="${EPOCHREALTIME}"
    now=${now%.*}
    if [[ "${_HIPPO_CWD}" != "${_HIPPO_LAST_GIT_CWD}" ]] || (( now - _HIPPO_LAST_GIT_TS >= 5 )); then
        _HIPPO_LAST_GIT_CWD="${_HIPPO_CWD}"
        _HIPPO_LAST_GIT_TS="${now}"
        if git -C "${_HIPPO_CWD}" rev-parse --is-inside-work-tree &>/dev/null; then
            _HIPPO_GIT_BRANCH="$(git -C "${_HIPPO_CWD}" rev-parse --abbrev-ref HEAD 2>/dev/null)"
            _HIPPO_GIT_COMMIT="$(git -C "${_HIPPO_CWD}" rev-parse --short HEAD 2>/dev/null)"
            local origin_url
            origin_url="$(git -C "${_HIPPO_CWD}" config --get remote.origin.url 2>/dev/null)"
            _HIPPO_GIT_REPO=""
            if [[ "${origin_url}" == https://* || "${origin_url}" == http://* || \
                  "${origin_url}" == ssh://*   || "${origin_url}" == git://*  || \
                  "${origin_url}" == *@*:* ]]; then
                local slug="${origin_url%.git}"
                slug="${slug%/}"
                slug="${slug##*:}"
                if [[ "${slug}" == */* ]]; then
                    local repo_name="${slug##*/}"
                    local owner_tail="${slug%/${repo_name}}"
                    local owner_name="${owner_tail##*/}"
                    if [[ -n "${owner_name}" && -n "${repo_name}" ]]; then
                        _HIPPO_GIT_REPO="${owner_name}/${repo_name}"
                    fi
                fi
            fi
            if [[ -z "${_HIPPO_GIT_REPO}" ]]; then
                _HIPPO_GIT_REPO="$(basename "$(git -C "${_HIPPO_CWD}" rev-parse --show-toplevel 2>/dev/null)" 2>/dev/null)"
            fi
            if [[ -n "$(git -C "${_HIPPO_CWD}" status --porcelain 2>/dev/null | head -1)" ]]; then
                _HIPPO_GIT_DIRTY=1
            else
                _HIPPO_GIT_DIRTY=0
            fi
        else
            _HIPPO_GIT_REPO=""
            _HIPPO_GIT_BRANCH=""
            _HIPPO_GIT_COMMIT=""
            _HIPPO_GIT_DIRTY=""
        fi
    fi

    local -a args=(
        send-event shell
        --cmd "${_HIPPO_CMD}"
        --exit "${exit_code}"
        --cwd "${_HIPPO_CWD}"
        --duration-ms "${duration_ms}"
    )

    if [[ -n "${_HIPPO_GIT_REPO}" ]]; then
        args+=(--git-repo "${_HIPPO_GIT_REPO}")
    fi
    if [[ -n "${_HIPPO_GIT_BRANCH}" ]]; then
        args+=(--git-branch "${_HIPPO_GIT_BRANCH}")
    fi
    if [[ -n "${_HIPPO_GIT_COMMIT}" ]]; then
        args+=(--git-commit "${_HIPPO_GIT_COMMIT}")
    fi
    if [[ "${_HIPPO_GIT_DIRTY}" == "1" ]]; then
        args+=(--git-dirty)
    fi

    local capture_dir="${_HIPPO_CAPTURE_DIR}"
    if [[ -n "${capture_dir}" ]]; then
        args+=(--stdout-file "${capture_dir}/stdout" --stderr-file "${capture_dir}/stderr")
    elif [[ -s "${_HIPPO_OUTPUT_FILE}" ]]; then
        local captured
        captured="$(_hippo_truncate_output "${_HIPPO_OUTPUT_FILE}")"
        if [[ -n "${captured}" ]]; then
            args+=(--output "${captured}")
        fi
    fi

    (
        hippo "${args[@]}" &>/dev/null
        [[ -n "${capture_dir}" ]] && command rm -rf -- "${capture_dir}"
    ) &!

    _HIPPO_CAPTURE_DIR=""
    unset _HIPPO_CMD _HIPPO_CWD _HIPPO_START
}

add-zsh-hook preexec _hippo_preexec
add-zsh-hook precmd _hippo_precmd
add-zsh-hook zshexit _hippo_capture_cleanup
