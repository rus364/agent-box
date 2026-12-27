# An earlier Bash may launch the terminal, so keep BASH_ENV for its children.
if [[ $(umask) == 0000 ]]; then
    umask "${AGENT_BOX_AGY_UMASK:-0077}"
fi
