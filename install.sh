#!/usr/bin/env bash
set -euo pipefail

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
            printf "Enter SSH address (e.g. blackbee@office-raid.local): " >&2
        fi
        IFS= read -r ssh_addr

        if [ -z "${ssh_addr}" ]; then
            echo "Warning: SSH address empty! Defaulting to blackbee@office-raid.local" >&2
            ssh_addr="blackbee@office-raid.local"
        fi

        rsync -rlptDz --info=progress2 -e ssh bbmenu* "${ssh_addr}:~/.local/bin/"
        ;;
esac

