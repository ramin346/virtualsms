#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
root="$HOME/.local/share/virtualsms"
data="$root/data"
request="$data/update.request"
status="$data/update.status"
[[ -f "$request" ]] || exit 0
rm "$request"

previous=$(readlink "$root/current")
stopped=0
stage=""
switch_to() {
    ln -sfn "$1" "$root/next"
    mv -Tf "$root/next" "$root/current"
}
rollback() {
    trap - ERR
    if [[ -n "$stage" ]]; then rm -rf -- "$stage"; fi
    if (( stopped )); then
        switch_to "$previous"
        systemctl --user reset-failed virtualsms.service || true
        if systemctl --user restart virtualsms.service; then
            printf '%s\n' 'نصب ناموفق بود. راه‌اندازی نسخهٔ قبلی درخواست شد.' > "$status"
        else
            printf '%s\n' 'نصب ناموفق بود. راه‌اندازی نسخهٔ قبلی هم خطا داد.' > "$status"
        fi
    else
        printf '%s\n' 'آماده‌سازی نسخهٔ جدید ناموفق بود.' > "$status"
    fi
    exit 1
}
trap rollback ERR
printf '%s\n' 'در حال بررسی نسخهٔ منتشرشده…' > "$status"

endpoint=https://api.github.com/repos/ramin346/virtualsms/releases/latest
code=$(curl --silent --show-error --max-time 20 --output "$data/release.json" --write-out '%{http_code}' "$endpoint")
if [[ "$code" == 404 ]]; then
    printf '%s\n' 'هنوز نسخه‌ای در GitHub Releases منتشر نشده است.' > "$status"
    exit 0
fi
[[ "$code" == 200 ]]
tag=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["tag_name"])' "$data/release.json")
[[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]
git -C "$root/repo" fetch --no-tags origin "refs/tags/$tag"
commit=$(git -C "$root/repo" rev-parse FETCH_HEAD^{commit})
version="$root/releases/$commit"
if [[ "$version" == "$previous" ]]; then
    printf '%s\n' 'آخرین نسخه نصب است.' > "$status"
    exit 0
fi
if [[ ! -d "$version" ]]; then
    stage=$(mktemp -d "$root/releases/.stage.XXXXXX")
    git -C "$root/repo" archive "$commit" | tar -xf - -C "$stage"
    mv "$stage" "$version"
    stage="$version"
    python3 -m venv "$version/.venv"
    "$version/.venv/bin/pip" install --disable-pip-version-check -r "$version/requirements.txt"
    "$version/.venv/bin/python" -m py_compile "$version"/{main,bot,shop,store,provider}.py
    stage=""
fi

stopped=1
systemctl --user stop virtualsms.service
python3 - "$data" <<'PY'
import sqlite3
import sys
import time
from pathlib import Path
data = Path(sys.argv[1])
with sqlite3.connect(data / "shop.db") as source, sqlite3.connect(data / f"before-update-{time.time_ns()}.db") as target:
    source.backup(target)
PY
switch_to "$version"
systemctl --user start virtualsms.service
for try in {1..20}; do
    if systemctl --user is-active --quiet virtualsms.service && curl -fsS --max-time 2 http://127.0.0.1:8080/healthz >/dev/null; then
        printf 'نسخهٔ %s نصب شد.\n' "$tag" > "$status"
        exit 0
    fi
    sleep 2
done
rollback
