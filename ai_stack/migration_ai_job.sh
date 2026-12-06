#!/usr/bin/env bash
# 两端各由 systemd 启动一次. 只处理 AI, 数据传输与写权由已登记的专用 SSH 通道交接.
set -euo pipefail
umask 077
base=/var/lib/howe-migration
module=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
source_fence=$base/fence-preparation
target_fence=$base/target-ai-fence
usage() { echo 'usage: migration_ai_job.sh source DEADLINE_EPOCH | target DEADLINE_EPOCH SOURCE_HOST' >&2; exit 2; }
[[ $# -ge 2 && $2 =~ ^[1-9][0-9]{9}$ ]] || usage
role=$1
deadline=$2
[[ $EUID == 0 && $(date +%s) -lt $deadline ]] || exit 1

transport() { bash "$module/migration_transport.sh" final "$@"; }
target_ai() { python3 -B "$module/migration_target_ai.py" "$@"; }
phase() { printf 'AI_MIGRATION role=%s stage=%s\n' "$role" "$1"; }

recover_source() {
    local result=$?
    trap - EXIT
    if (( result != 0 )) && [[ -f "$source_fence/state.json" ]]; then
        phase checking-source-recovery
        # 恢复入口持同一切换锁, 写权已经交付便保持源 AI 关闭.
        bash "$source_fence/restore.sh" || echo 'SOURCE_TIMER_REMAINS_RESPONSIBLE' >&2
    fi
    exit "$result"
}

case "$role:$#" in
    source:2)
        target_id=$(cat "$base/outgoing-final/.target-machine")
        full="$base/outgoing-final/final-complete.tar"
        ready="$base/readiness.json"
        [[ ! -e "$full" && ! -e "$base/outgoing-final/artifact.tar" && ! -e "$base/write-release.json" ]]
        phase preflight
        bash "$module/migration_source.sh" check-stop
        python3 -B "$module/migration_window.py" prepare "$ready" "$target_id" "$deadline"
        python3 -B "$module/migration_caddyfile.py" check-live "$source_fence"
        trap recover_source EXIT
        phase fence-ai
        python3 -B "$module/migration_caddyfile.py" apply "$source_fence" --approval "$base/source-fence-approval.json"
        phase final-snapshot
        bash "$module/migration_source.sh" final "$full" "$target_id" "$source_fence" 120 "$deadline" "$ready"
        phase delta
        python3 -B "$module/migration_delta.py" create "$base/outgoing/artifact.tar" "$full" "$base/outgoing-final/artifact.tar"
        transport seal "$deadline" delta
        phase waiting-for-target-restore
        transport wait-release "$source_fence" "$deadline"
        phase source-write-authority-released
        ;;
    target:3)
        source_host=$3
        phase verify-target
        if [[ ! -f "$base/target-ai-state.json" ]]; then
            target_ai close-target-ingress "$target_fence" --approval "$base/target-fence-approval.json"
        fi
        target_ai check-target-fenced "$target_fence"
        phase receive-final-data
        transport pull "$source_host" "$deadline"
        phase restore-final-data
        target_ai prepare
        if [[ ! -f "$base/incoming-final/source-write-release.json" ]]; then
            phase confirm-target-restored
            transport confirm-restored "$source_host" "$deadline"
            transport wait-grant "$source_host" "$deadline"
        fi
        phase start-authorized-applications
        target_ai start "$target_fence"
        phase ready-for-user-test
        ;;
    *) usage ;;
esac
