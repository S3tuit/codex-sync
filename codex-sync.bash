# Source from ~/.bashrc after setup and verification. Preserve Codex's I/O and exit status.
function codex {
    case "${1-}" in
        -h|--help|-V|--version|help|login|logout|completion|app-server|mcp)
            command codex "$@"
            return
            ;;
    esac
    local status=0
    if ! timeout 60s "$HOME/.local/bin/codex-sync" pull >&2; then
        printf '%s\n' 'Codex sync could not finish. Local conversations may be stale.' >&2
    fi
    command codex "$@" || status=$?
    if ! "$HOME/.local/bin/codex-sync" sync >&2; then
        printf '%s\n' 'Codex sync incomplete. Check the warning before switching laptops.' >&2
    fi
    return "$status"
}
