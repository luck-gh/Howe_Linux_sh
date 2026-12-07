#!/usr/bin/env bash
# 仅在大妈按已封存的两个事务启用或恢复 Clash。适合由 systemd 独立运行。
set -euo pipefail
umask 077
module=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
[[ $EUID == 0 && $# == 3 ]] || { echo 'usage: migration_proxy_cutover.sh {apply|restore} RUNTIME_PACKAGE CADDY_PACKAGE' >&2; exit 2; }
action=$1 runtime_package=$2 caddy_package=$3

runtime() { python3 -B "$module/migration_proxy_runtime.py" "$@"; }
caddy() { python3 -B "$module/migration_proxy_caddy.py" "$@"; }

restore() {
    local result=0
    if [[ -f "$caddy_package/state.json" ]]; then
        bash "$caddy_package/restore.sh" || result=1
    fi
    if [[ -f "$runtime_package/state.json" ]]; then
        bash "$runtime_package/restore.sh" || result=1
    fi
    return "$result"
}

case "$action" in
    apply)
        [[ ! -e "$runtime_package/state.json" && ! -e "$caddy_package/state.json" ]]
        caddy install-cache "$caddy_package" --approval "$module/caddy-approval.json"
        if ! runtime apply "$runtime_package" --approval "$module/runtime-approval.json" ||
           ! caddy apply "$caddy_package" --approval "$module/caddy-approval.json"; then
            restore || echo 'CLASH_MANUAL_RECOVERY_REQUIRED' >&2
            exit 1
        fi
        # Caddy apply 已核对并写入两项事务的交接状态，此后才可以切换 DNS。
        echo 'CLASH_TARGET_READY_FOR_EXTERNAL_VERIFICATION'
        ;;
    restore) restore ;;
    *) exit 2 ;;
esac
