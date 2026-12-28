# bash completion for apt-try
_apt_try() {
    local cur prev words cword
    _init_completion 2>/dev/null || {
        cur="${COMP_WORDS[COMP_CWORD]}"
        prev="${COMP_WORDS[COMP_CWORD-1]}"
        words=("${COMP_WORDS[@]}")
        cword=$COMP_CWORD
    }
    local commands="install keep extend list status check remove history doctor"
    local global_opts="--root --json --version --help"
    local cmd="" i
    for ((i=1; i<cword; i++)); do
        case "${words[i]}" in
            install|keep|extend|list|status|check|remove|history|doctor)
                cmd="${words[i]}"; break ;;
        esac
    done
    if [[ -z "$cmd" ]]; then
        COMPREPLY=($(compgen -W "$commands $global_opts" -- "$cur"))
        return
    fi
    case "$cmd" in
        install)
            case "$prev" in
                --days) return ;;
            esac
            if [[ "$cur" == -* ]]; then
                COMPREPLY=($(compgen -W "--days --no-timer --force --rollback-on-fail --dry-run --remove-only --allow-removals --help" -- "$cur"))
            elif declare -F _apt_packages >/dev/null; then
                _apt_packages
            else
                COMPREPLY=($(compgen -W "$(apt-cache pkgnames 2>/dev/null)" -- "$cur"))
            fi
            ;;
        keep|remove|extend)
            if [[ "$cmd" == extend && "$cur" == -* ]]; then
                COMPREPLY=($(compgen -W "--days --until --help" -- "$cur"))
            elif [[ "$cmd" == remove && "$cur" == -* ]]; then
                COMPREPLY=($(compgen -W "--yes --help" -- "$cur"))
            else
                # complete from active trial packages
                local trials
                trials=$(apt-try --json list 2>/dev/null | \
                    grep -o '"requested": \[[^]]*\]' | \
                    grep -o '"[a-z0-9][a-z0-9+.-]*"' | tr -d '"' | sort -u)
                COMPREPLY=($(compgen -W "$trials" -- "$cur"))
            fi
            ;;
        check)
            COMPREPLY=($(compgen -W "--dry-run --yes --help" -- "$cur")) ;;
        history)
            COMPREPLY=($(compgen -W "-n --help" -- "$cur")) ;;
        doctor)
            COMPREPLY=($(compgen -W "--fix --help" -- "$cur")) ;;
        *)
            COMPREPLY=($(compgen -W "--help" -- "$cur")) ;;
    esac
}
complete -F _apt_try apt-try
