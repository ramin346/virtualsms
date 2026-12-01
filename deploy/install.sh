#!/usr/bin/env bash
set -euo pipefail
umask 077

source_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
root="$HOME/.local/share/virtualsms"
units="$HOME/.config/systemd/user"

mkdir -p "$root/data" "$root/releases" "$units"
if [[ ! -f "$root/.env" ]]; then
    install -m 600 "$source_dir/.env.example" "$root/.env"
fi
if [[ ! -d "$root/repo/.git" ]]; then
    git clone https://github.com/ramin346/virtualsms.git "$root/repo"
fi
if [[ ! -L "$root/current" ]]; then
    commit=$(git -C "$source_dir" rev-parse HEAD)
    version="$root/releases/$commit"
    mkdir -p "$version"
    git -C "$source_dir" archive "$commit" | tar -xf - -C "$version"
    python3 -m venv "$version/.venv"
    "$version/.venv/bin/pip" install --disable-pip-version-check -r "$version/requirements.txt"
    ln -s "$version" "$root/current"
fi
install -m 700 "$source_dir/deploy/update.sh" "$root/update.sh"
install -m 644 "$source_dir"/deploy/*.service "$source_dir"/deploy/*.timer "$units/"
systemctl --user daemon-reload
printf 'Configure %s, then run systemctl --user enable --now virtualsms.service virtualsms-update.timer\n' "$root/.env"
