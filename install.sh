#!/usr/bin/env bash
set -euo pipefail

SECRET_FILE="$(dirname "$(realpath "$0")")/secret.sh"

if [[ -f "${SECRET_FILE}" ]]; then
    source "${SECRET_FILE}"
fi

SSH_ADDR="${SSH_ADDR:-}"

if [ -t 0 ]; then
    printf "Local install? [y/N]: " >&2
fi
IFS= read -r local_inst

case "${local_inst}" in
    [yY]|[yY][eE][sS])
        mkdir -p "${HOME}/.local/bin"
        rsync -rlptD --info=progress2 bbmenu* "${HOME}/.local/bin/"
        ;;
    *)
        if [ -t 0 ]; then
            printf "Enter SSH address [%s]: " "${SSH_ADDR}" >&2
        fi
        IFS= read -r ssh_input
        ssh_addr="${ssh_input:-${SSH_ADDR}}"

        if [[ -z "${ssh_addr}" ]]; then
            echo "Error: No SSH address supplied and no default configured." >&2
            exit 1
        fi

        rsync -rlptDz --info=progress2 -e ssh bbmenu* "${ssh_addr}:~/.local/bin/"        ;;
esac

