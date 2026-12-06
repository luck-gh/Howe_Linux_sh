#!/usr/bin/env bash
# 在线应急保全. 分项对应不同的快照时刻, 仅用于恢复素材保全.
set -euo pipefail
umask 077
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
stop_contract() {
  # 未显式设置 StopSignal 的容器会省略该 JSON 字段, Docker 的默认停止信号为 SIGTERM.
  timeout 5 docker inspect --format '{{.Id}} {{or (index .Config "StopSignal") "SIGTERM"}} {{.State.Status}} {{.RestartCount}}' "$1"
}
check_kiro_stop() {
  local inspected identity running namespace output row
  if ! inspected=$(timeout 5 docker inspect --format '{{.Id}} {{.State.Running}} {{printf "%q" .HostConfig.PidMode}}' kiro-rs 2>/dev/null); then
    echo 'KIRO_STOP_CHECK_UNAVAILABLE' >&2; return 1
  fi
  read -r identity running namespace <<< "$inspected"
  if [[ ! $identity =~ ^[0-9a-f]{64}$ || $running != true || ( $namespace != '""' && $namespace != '"private"' ) ]]; then
    echo 'KIRO_STOP_CHECK_REQUIRES_RUNNING_PRIVATE_PID_NAMESPACE' >&2; return 1
  fi
  if ! output=$(timeout 8 docker exec -i "$identity" /bin/sh -s 2>/dev/null <<'KIRO_PROC'
set -eu
set -- /proc/1/status
# children 按 PID1 各线程列出直接子进程. 不读 cmdline、environ、网络或宿主 PID.
seen=' '
for children_file in /proc/1/task/*/children; do
    [ -r "$children_file" ] || exit 1
    children=''
    IFS= read -r children < "$children_file" || :
    for child in $children; do
        case "$child" in ''|*[!0-9]*) exit 1 ;; esac
        [ "$child" != "$$" ] || continue
        case "$seen" in *" $child "*) continue ;; esac
        seen="$seen$child "
        [ -r "/proc/$child/status" ] || exit 1
        set -- "$@" "/proc/$child/status"
    done
done
exec awk '
function setbit(mask, sig,  offset, digit) {
    offset = sig - 1
    digit = index("0123456789abcdef", tolower(substr(mask, length(mask) - int(offset / 4), 1))) - 1
    return int(digit / (2 ^ (offset % 4))) % 2
}
function disposition(sig) {
    if (setbit(ignored, sig)) return "ignored"
    if (setbit(caught, sig)) return "caught"
    return "default"
}
function emit(  kind) {
    if (!started) return
    if (pid == "" || parent == "" || length(ignored) < 4 || length(caught) < 4 ||
        ignored ~ /[^0-9a-fA-F]/ || caught ~ /[^0-9a-fA-F]/ || (pid != 1 && parent != 1)) exit 1
    kind = "other"
    if (name == "kiro-rs") kind = "kiro-rs"
    else if (name ~ /^(docker-init|tini|dumb-init|s6-svscan)$/) kind = "init"
    else if (name ~ /^(sh|ash|bash|busybox)$/) kind = "shell"
    printf "pid=%d relation=%s category=%s SIGTERM=%s SIGINT=%s SIGQUIT=%s\n", pid, \
        (pid == 1 ? "pid1" : "child"), kind, disposition(15), disposition(2), disposition(3)
}
FNR == 1 { emit(); started = 1; pid = parent = name = caught = ignored = "" }
$1 == "Name:" { name = $2 }
$1 == "Pid:" { pid = $2 }
$1 == "PPid:" { parent = $2 }
$1 == "SigCgt:" { caught = $2 }
$1 == "SigIgn:" { ignored = $2 }
END { emit() }
' "$@"
KIRO_PROC
); then
    echo 'KIRO_STOP_CHECK_PROC_UNVERIFIED' >&2; return 1
  fi
  [[ $output == pid=1\ relation=pid1\ * ]] || return 1
  while IFS= read -r row; do
    [[ $row =~ ^pid=[1-9][0-9]*\ relation=(pid1|child)\ category=(kiro-rs|init|shell|other)\ SIGTERM=(caught|ignored|default)\ SIGINT=(caught|ignored|default)\ SIGQUIT=(caught|ignored|default)$ ]] || return 1
  done <<< "$output"
  printf '%s\n' "$output"
}
if [[ ${1:-} == help || $# == 0 ]]; then
  printf '%s\n' '用法: migration_source.sh online NEW_PRIVATE_ARTIFACT.tar' \
    '      migration_source.sh final NEW_PRIVATE_ARTIFACT.tar TARGET_SHA256 FENCE_DIRECTORY DRAIN_SECONDS DEADLINE_EPOCH READINESS_JSON' \
    '      migration_source.sh check-ingress | check-stop | check-kiro-stop | check-kiro-json' \
    '仅在保全完整后发布 tar. 失败明细留在 root 私有的临时目录.'
  exit 0
fi
if [[ $# == 1 && $1 == check-kiro-stop ]]; then
  check_kiro_stop
  exit
fi
if [[ $# == 1 && $1 == check-stop ]]; then
  for container in new-api sub2api 9router kiro-rs; do
    actual=$(stop_contract "$container")
    read -r identity signal status restarts <<< "$actual"
    [[ $identity =~ ^[0-9a-f]{64}$ && $signal =~ ^(SIGTERM|TERM|15)$ && $status == running && $restarts =~ ^[0-9]+$ ]] || exit 1
    printf 'AI_GRACEFUL_STOP_CHECKED container=%s signal=%s\n' "$container" "$signal"
  done
  exit 0
fi
if [[ $# == 1 && $1 == check-ingress ]]; then
  exec python3 -B "$source_dir/migration_ingress.py"
fi
kiro_diagnostic=false
if [[ $# == 1 && $1 == check-kiro-json && $EUID == 0 ]]; then
  kiro_diagnostic=true
  base=/var/lib/howe-migration
  BACKUP_AI_BASE=${AI_MIG_BASE:-/opt/ai-stack}
  stage=$(mktemp -d)
  deadline=$(( $(date +%s) + 60 ))
  trap 'rm -f -- "$stage/.kiro-json-before"; rmdir -- "$stage"' EXIT
else
[[ $EUID == 0 && ( ( $# == 2 && $1 == online ) || ( $# == 7 && $1 == final ) ) ]] || {
  echo '要求 root 和有效保全阶段参数, 请见 help' >&2; exit 1;
}
mode=$1
point=$2
base=/var/lib/howe-migration
if [[ $mode == final ]]; then
  source_id=$(sha256sum /etc/machine-id | cut -d' ' -f1)
  target_id=$3 fence=$4 drain=$5 deadline=$6 readiness=$7
  [[ $source_id =~ ^[0-9a-f]{64}$ && $target_id =~ ^[0-9a-f]{64}$ && $source_id != "$target_id" &&
    $drain =~ ^[1-9][0-9]{0,4}$ && $deadline =~ ^[1-9][0-9]{0,9}$ ]] || exit 1
  [[ -d $base && ! -L $base && $(stat -c '%u:%a' -- "$base") == 0:700 &&
    ! -L $base/source-cutover.lock ]] || exit 1
  exec {cutover_lock}>>"$base/source-cutover.lock"
  flock -n "$cutover_lock" || { echo '源端切换动作正在执行' >&2; exit 1; }
  [[ ! -e $base/write-release.json && ! -L $base/write-release.json ]] || { echo '源端已交出写权' >&2; exit 1; }
  [[ -f $base/outgoing-final/.target-machine && ! -L $base/outgoing-final/.target-machine &&
    $(cat "$base/outgoing-final/.target-machine") == "$target_id" ]] || { echo '目标主机尚未登记' >&2; exit 1; }
fi
[[ $point == /* && ! -e $point && ! -L $point && $(basename -- "$point") =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*\.tar$ ]] || exit 1
parent=$(dirname -- "$point")
[[ $(realpath -e -- "$parent") == "$parent" && $(stat -c '%u:%a' -- "$parent") == 0:700 ]] || {
  echo '保全根目录必须是规范路径且由 root 独占 (0700)' >&2; exit 1;
}
point=$parent/$(basename -- "$point")
[[ ! -L $parent/.source-preservation.lock ]] || exit 1
exec {lock}>"$parent/.source-preservation.lock"
flock -n "$lock" || { echo '该目录已有保全作业' >&2; exit 1; }
[[ ! -e $point && ! -L $point ]] || exit 1
stage=$(mktemp -d "$parent/.source-incomplete.XXXXXXXX")
phase=preflight
exec {journal_stdout}>&1
exec {journal_stderr}>&2
trap 'rc=$?; if (( rc != 0 )); then printf "SOURCE_PRESERVATION_FAILED phase=%s\n" "$phase" >&"$journal_stderr"; fi' EXIT
exec >"$stage/.capture.log" 2>&1

BACKUP_AI_BASE=${AI_MIG_BASE:-/opt/ai-stack}
export BACKUP_AI_BASE
# shellcheck source=core.sh
source "$source_dir/core.sh"
# shellcheck source=backup_lib.sh
source "$source_dir/backup_lib.sh"
fi
phase_log() {
  phase=$1
  printf 'SOURCE_PRESERVATION phase=%s\n' "$phase" >&"$journal_stdout"
}
final_budget() {
  local now
  now=$(date +%s)
  (( deadline > now )) || { echo '最终停写已超出截止时间' >&2; return 1; }
  printf '%s\n' "$((deadline-now))"
}
final_run() {
  local remaining
  remaining=$(final_budget) || return 1
  timeout -s KILL "$remaining" "$@"
}
capture_command() {
  local seconds=$1 remaining
  shift
  if [[ $mode == final ]]; then
    remaining=$(final_budget) || return 1
    if (( remaining < seconds )); then seconds=$remaining; fi
  fi
  timeout -s KILL "$seconds" "$@"
}
check_fence() { final_run python3 -B "$source_dir/migration_caddyfile.py" check-fenced "$fence"; }
ai_apps=(new-api sub2api 9router kiro-rs)
declare -A ai_stop_ids ai_stop_restarts
kiro_bounded_stop=false
drain_cli() {
  local remaining
  remaining=$(final_budget) || return 1
  if (( remaining > 5 )); then remaining=5; fi
  timeout --foreground --signal=TERM "$remaining" "$@"
}
stopped_apps() {
  local container state status exit_code oom restarts failed=0 waiting=0
  for container in "${ai_apps[@]}"; do
    if ! state=$(drain_cli docker inspect --format '{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}} {{.RestartCount}}' "${ai_stop_ids[$container]}"); then
      printf 'AI_STOP_UNVERIFIED container=%s\n' "$container" >&"$journal_stderr"
      failed=1
      continue
    fi
    read -r status exit_code oom restarts <<< "$state"
    if [[ $oom != false || $restarts != "${ai_stop_restarts[$container]}" ||
          ( $status == exited && $exit_code != 0 && $exit_code != 143 &&
            ! ( $container == kiro-rs && $kiro_bounded_stop == true && $exit_code == 137 ) ) ||
          ( $status != exited && $status != running ) ]]; then
      printf 'AI_STOP_ABNORMAL container=%s status=%s exit=%s oom=%s restarts=%s\n' \
        "$container" "$status" "$exit_code" "$oom" "$restarts" >&"$journal_stderr"
      failed=1
    elif [[ $status == running ]]; then
      waiting=1
    fi
  done
  (( failed == 0 )) || return 2
  (( waiting == 0 ))
}
durable_ai_stop() {
  local root container
  root=$(drain_cli docker info --format '{{.DockerRootDir}}') || return 1
  [[ $root == /* ]] || return 1
  for container in "${ai_apps[@]}"; do
    # Docker 的持久状态记录比当前 exited 更强: unless-stopped 重启时依赖该标志.
    if ! drain_cli python3 -c '
import json, pathlib, sys
identity = sys.argv[2]
with (pathlib.Path(sys.argv[1]) / "containers" / identity / "config.v2.json").open() as stream:
    record = json.load(stream)
raise SystemExit(0 if record["ID"] == identity and record["HasBeenManuallyStopped"] is True else 1)
' "$root" "${ai_stop_ids[$container]}"; then
      printf 'AI_STOP_NOT_DURABLE container=%s\n' "$container" >&"$journal_stderr"
      return 1
    fi
  done
}
kiro_json() {
  final_run python3 - "$BACKUP_AI_BASE/kiro-rs/config" "$base/outgoing/artifact.tar" "$stage/.kiro-json-before" "$1" <<'KIRO_JSON'
import hashlib, json, pathlib, sys, tarfile

root, online, receipt = map(pathlib.Path, sys.argv[1:4])
phase = sys.argv[4]
if root.resolve(strict=True) != root or not root.is_dir():
    raise SystemExit('Kiro 配置根目录不可信')

def describe(data):
    document = json.loads(data)
    if not isinstance(document, (dict, list)):
        raise SystemExit('Kiro 配置不是 JSON 对象或数组')
    return [len(data), hashlib.sha256(data).hexdigest()]

current = {}
for file in root.rglob('*'):
    if file.is_symlink():
        raise SystemExit('Kiro 配置内含符号链接')
    if file.suffix.lower() == '.json':
        if not file.is_file():
            raise SystemExit('Kiro JSON 路径不是普通文件')
        current[file.relative_to(root).as_posix()] = describe(file.read_bytes())
if phase == 'before':
    baseline = {}
    prefix = pathlib.PurePosixPath('kiro-rs/config')
    with tarfile.open(online, 'r:') as outer:
        candidates = [item for item in outer if pathlib.PurePosixPath(item.name).as_posix() == 'ai-bind.tar.gz']
        if len(candidates) != 1 or not candidates[0].isfile():
            raise SystemExit('在线包缺少可靠的业务文件基线')
        with outer.extractfile(candidates[0]) as stream, tarfile.open(fileobj=stream, mode='r|gz') as inner:
            for item in inner:
                path = pathlib.PurePosixPath(item.name)
                if path.is_relative_to(prefix) and path.suffix.lower() == '.json':
                    name = path.relative_to(prefix).as_posix()
                    if not item.isfile() or name in baseline or '..' in path.parts:
                        raise SystemExit('Kiro 在线基线条目不可信')
                    with inner.extractfile(item) as content:
                        baseline[name] = describe(content.read())[0]
    if not baseline or any(
            name not in current or current[name][0] < size for name, size in baseline.items()):
        raise SystemExit('Kiro 在线基线 JSON 有缺失或缩短')
    with receipt.open('x') as stream:
        json.dump(current, stream)
    print(f'KIRO_JSON_PREFLIGHT_OK baseline_files={len(baseline)} current_files={len(current)}')
elif json.loads(receipt.read_text()) != current:
    raise SystemExit('Kiro 优雅窗口内 JSON 集合或内容发生变化')
KIRO_JSON
}
if $kiro_diagnostic; then
  if ! kiro_json before 2>/dev/null; then echo 'KIRO_JSON_PREFLIGHT_FAILED_MISSING_SHORTENED_OR_INVALID' >&2; exit 1; fi
  exit 0
fi
stop_ai_gracefully() {
  local container state identity signal status restarts end rc signal_failed=0 grace=60
  for container in "${ai_apps[@]}"; do
    state=$(stop_contract "$container") || return 1
    read -r identity signal status restarts <<< "$state"
    if [[ ! $identity =~ ^[0-9a-f]{64}$ || $status != running || ! $restarts =~ ^[0-9]+$ ||
          ( $signal != SIGTERM && $signal != TERM && $signal != 15 ) ]]; then
      printf 'AI_STOP_UNSUPPORTED container=%s\n' "$container" >&"$journal_stderr"
      return 1
    fi
    ai_stop_ids[$container]=$identity
    ai_stop_restarts[$container]=$restarts
  done
  check_fence || return 1
  [[ $(check_kiro_stop) == 'pid=1 relation=pid1 category=kiro-rs SIGTERM=default SIGINT=default SIGQUIT=default' ]] || {
    printf '%s\n' 'AI_STOP_KIRO_SIGNAL_PROFILE_CHANGED' >&"$journal_stderr"; return 1;
  }
  kiro_json before || { printf '%s\n' 'AI_STOP_KIRO_JSON_BASELINE_UNVERIFIED' >&"$journal_stderr"; return 1; }
  check_fence || return 1
  (( $(final_budget) > 25 )) || return 1
  for container in "${ai_apps[@]}"; do
    [[ $container != kiro-rs ]] || continue
    # 显式单次 SIGTERM; Docker 此 API 不配置超时后的强杀, 也不改变容器重启策略.
    if ! drain_cli docker kill --signal=SIGTERM "${ai_stop_ids[$container]}" >/dev/null; then
      printf 'AI_STOP_TERM_UNCONFIRMED container=%s\n' "$container" >&"$journal_stderr"
      signal_failed=1
    fi
  done
  # 固定 release 现场已确认 PID1 不捕获 TERM/INT/QUIT. 只有这个容器允许一次标准 Docker 限时停机.
  if ! timeout --foreground --signal=TERM 25 docker stop --timeout 15 "${ai_stop_ids[kiro-rs]}" >/dev/null; then
    printf '%s\n' 'AI_STOP_KIRO_BOUNDED_STOP_UNCONFIRMED' >&"$journal_stderr"
    return 1
  fi
  kiro_bounded_stop=true
  if (( drain < grace )); then grace=$drain; fi
  end=$(( $(date +%s) + grace ))
  while :; do
    if stopped_apps; then
      (( signal_failed == 0 )) || return 1
      durable_ai_stop || return 1
      kiro_json after || { printf '%s\n' 'AI_STOP_KIRO_JSON_REJECTED' >&"$journal_stderr"; return 1; }
      return 0
    else
      rc=$?
    fi
    (( rc != 2 )) || return 1
    if (( $(date +%s) >= end )) || ! final_budget >/dev/null; then
      for container in "${ai_apps[@]}"; do
        state=$(drain_cli docker inspect --format '{{.State.Status}}' "${ai_stop_ids[$container]}") || state=unknown
        if [[ $state != exited ]]; then printf 'AI_STOP_NOT_EXITED container=%s status=%s\n' "$container" "$state" >&"$journal_stderr"; fi
      done
      return 1
    fi
    sleep 1
  done
}
capture() {
  local item=$1; shift
  if ( "$@" ); then
    printf '%s\t%s\n' "$item" captured >> "$stage/scope.tsv"
  else
    printf '%s\t%s\n' "$item" failed >> "$stage/scope.tsv"
    printf 'SOURCE_PRESERVATION_INCOMPLETE scope=%s\n' "$item" >&"$journal_stderr"
  fi
}
report_missing() { printf '%s\t%s\n' "$1" not-present >> "$stage/scope.tsv"; }

# 容量按未压缩输入作保守预估. 不获取镜像、不自动清理空间.
ai_paths=(new-api/data sub2api/data sub2api/config.yaml 9router/data kiro-rs/config ai-db/init-multi-db.sh)
bytes=$(capture_command 30 docker exec ai-db psql -U ai -d postgres -tAc "SELECT sum(pg_database_size(datname)) FROM pg_database WHERE datname IN ('newapi','sub2api');")
[[ $bytes =~ ^[0-9]+$ && $bytes -gt 0 ]]
capacity_paths=()
if [[ $mode == online ]]; then
  capacity_paths=(/etc/caddy /var/lib/caddy /etc/sing-box /etc/frp "$BACKUP_AI_BASE/clash" "$BACKUP_AI_BASE/caddy/Caddyfile")
fi
for path in "${ai_paths[@]}" docker-compose.yml .env ai-redis/data; do
  capacity_paths+=("$BACKUP_AI_BASE/$path")
done
present_paths=()
for path in "${capacity_paths[@]}"; do
  [[ ! -e $path ]] || present_paths+=("$path")
done
allocated=$(du -sc -B1 --apparent-size -x --exclude='*/logs' -- "${present_paths[@]}" | tail -1 | cut -f1)
available=$(df -B1 --output=avail -- "$parent" | tail -1)
[[ $allocated =~ ^[0-9]+$ && $available =~ ^[[:space:]]*[0-9]+$ ]]
(( available > 2 * (bytes + allocated) + 512 * 1024**2 ))

if [[ $mode == final ]]; then
  final_run python3 -B "$source_dir/migration_window.py" prepare "$readiness" "$target_id" "$deadline"
  check_fence
fi

phase_log ai-image-inventory
config_inventory() {
  capture_command 120 python3 "$source_dir/migration_images.py" list > "$stage/images.json" || return 1
  capture_command 30 docker compose --project-directory "$BACKUP_AI_BASE" -f "$BACKUP_AI_BASE/docker-compose.yml" \
    config --format json > "$stage/.compose.resolved" || return 1
  python3 - "$stage" "$BACKUP_AI_BASE" "${ai_paths[@]}" <<'PY' || return 1
import json
from pathlib import Path
import re
import sys

out = Path(sys.argv[1])
services = {'ai-db', 'ai-redis', 'new-api', 'sub2api', '9router', 'kiro-rs'}
images = json.loads((out / 'images.json').read_text())
compose = json.loads((out / '.compose.resolved').read_text())
if set(images) != services or not services.issubset(compose['services']):
    raise SystemExit('源配置缺少预期的六个服务或运行镜像')
if not all(re.fullmatch(r'[^\s@]+@sha256:[0-9a-f]{64}', digest) for digest in images.values()):
    raise SystemExit('存在无法锁定的运行镜像')
unknown = set(compose['services']) - services
if unknown:
    raise SystemExit('Compose 中存在规格外服务; 请核对恢复范围')
base = Path(sys.argv[2])
allowed = {str(base / path) for path in [*sys.argv[3:], 'ai-db/data', 'ai-redis/data']}
volumes = [volume for service in compose['services'].values() for volume in service.get('volumes', [])]
if any(volume['type'] != 'bind' or volume['source'] not in allowed for volume in volumes):
    raise SystemExit('Compose 中存在不在保全范围的挂载; 请核对恢复范围')
# 只写镜像覆盖文件. 源 Compose/.env 另归档, 由 Docker 应用原有变量展开规则.
override = {'services': {name: {'image': images[name], 'pull_policy': 'never'} for name in sorted(services)}}
(out / 'compose.images.json').write_text(json.dumps(override, indent=2) + '\n', encoding='utf-8')
PY
  rm -- "$stage/.compose.resolved" || return 1
}
config_capture() {
  [[ -f $BACKUP_AI_BASE/.env && ! -L $BACKUP_AI_BASE/.env && -f $BACKUP_AI_BASE/docker-compose.yml && ! -L $BACKUP_AI_BASE/docker-compose.yml ]] || return 1
  _bk_do_ai_config "$stage" || return 1
  if [[ $mode == final ]]; then
    # 最终包统一由外层清单签封, 不携带独立备份命令的校验旁文件.
    rm -- "$stage/ai-config.tar.gz.sha256" || return 1
  fi
}
config_inventory
if [[ $mode == online ]]; then phase_log ai-configuration; capture ai-config config_capture; fi

if [[ $mode == final ]]; then
  final_run python3 -B "$source_dir/migration_ingress.py"
  phase_log ai-stop
  stop_ai_gracefully
  pg_without_clients() {
    [[ $(final_run docker exec ai-db psql -U ai -d postgres -tAc \
      "SELECT (SELECT count(*) FROM pg_stat_activity WHERE backend_type IN ('client backend','logical replication worker') AND pid<>pg_backend_pid()) + (SELECT count(*) FROM pg_prepared_xacts);") == 0 ]]
  }
  stopped_apps
  pg_without_clients || { printf '%s\n' 'AI_STOP_POSTGRES_CLIENTS_REMAIN_OR_UNVERIFIED' >&"$journal_stderr"; exit 1; }
fi

postgres_capture() {
  local db names
  names=$(capture_command 30 docker exec ai-db psql -U ai -d postgres -tAc \
    "SELECT datname FROM pg_database WHERE datname NOT IN ('postgres','template0','template1') ORDER BY datname;") || return 1
  [[ $names == $'newapi\nsub2api' ]] || return 1
  mkdir -- "$stage/postgres" || return 1
  for db in newapi sub2api; do
    capture_command 900 docker exec ai-db pg_dump -U ai -d "$db" -Fc --compress=1 > "$stage/postgres/$db.dump" || return 1
    capture_command 120 docker exec -i ai-db pg_restore --list < "$stage/postgres/$db.dump" > /dev/null || return 1
    if [[ $mode == final ]]; then pg_without_clients || return 1; fi
  done
}
if [[ $mode == online ]]; then phase_log postgres; capture postgres postgres_capture; fi

phase_log redis
redis_capture() {
  if [[ $mode == final ]]; then
    local clients rdb
    clients=$(final_run docker exec ai-redis redis-cli --raw CLIENT LIST) || return 1
    [[ $clients == id=* && $clients != *$'\n'* && $clients == *' cmd=client|list '* ]] || return 1
    [[ $(final_run docker exec ai-redis redis-cli --raw CONFIG GET appendonly) == $'appendonly\nno' &&
      $(final_run docker exec ai-redis redis-cli --raw CONFIG GET dir) == $'dir\n/data' &&
      $(final_run docker exec ai-redis redis-cli --raw CONFIG GET dbfilename) == $'dbfilename\ndump.rdb' ]] || return 1
    final_run docker exec ai-redis redis-cli SAVE | grep -Fxq OK || return 1
    final_run docker exec ai-redis redis-check-rdb /data/dump.rdb >/dev/null || return 1
    final_run docker stop --timeout -1 ai-redis >/dev/null || return 1
    [[ $(final_run docker inspect --format '{{.State.Running}}' ai-redis) == false ]] || return 1
    rdb=$BACKUP_AI_BASE/ai-redis/data/dump.rdb
    [[ -f $rdb && $(realpath -e -- "$rdb") == "$rdb" ]] || return 1
    final_run cp -- "$rdb" "$stage/redis.rdb" || return 1
    [[ $(head -c 5 "$stage/redis.rdb") == REDIS && $(stat -c %s -- "$stage/redis.rdb") -gt 14 ]]
    return
  fi
  # 原生在线 RDB 先写普通文件, 供 Redis CLI 截掉 diskless 传输末尾标记.
  timeout 300 docker exec ai-redis sh -c '
    set -eu
    umask 077
    snapshot=$(mktemp /tmp/howe-redis.XXXXXXXX)
    trap '\''rm -f -- "$snapshot"'\'' EXIT HUP INT TERM
    redis-cli --rdb "$snapshot" >&2
    redis-check-rdb "$snapshot" >&2
    cat -- "$snapshot"
  ' > "$stage/redis.rdb" || return 1
  [[ $(head -c 5 "$stage/redis.rdb") == REDIS && $(stat -c %s -- "$stage/redis.rdb") -gt 14 ]]
}
capture redis redis_capture
if [[ $mode == final ]]; then
  ! grep -q $'\tfailed$' "$stage/scope.tsv"
  pg_without_clients
  phase_log postgres
  capture postgres postgres_capture
  ! grep -q $'\tfailed$' "$stage/scope.tsv"
  phase_log ai-configuration
  capture ai-config config_capture
  ! grep -q $'\tfailed$' "$stage/scope.tsv"
fi

phase_log application-files
application_capture() {
  local path
  for path in "${ai_paths[@]}"; do
    [[ -e $BACKUP_AI_BASE/$path && $(realpath -e -- "$BACKUP_AI_BASE/$path") == "$BACKUP_AI_BASE/$path" ]] || return 1
  done
  capture_command 600 tar --force-local -czf "$stage/ai-bind.tar.gz" -C "$BACKUP_AI_BASE" \
    --exclude='*/logs' -- "${ai_paths[@]}"
}
capture ai-bind application_capture

if [[ $mode == online ]]; then
phase_log proxy-and-services
capture clash _bk_do_clash "$stage"
capture singbox _bk_do_singbox "$stage"
capture caddy _bk_do_caddy "$stage"
if [[ -f $BACKUP_AI_BASE/caddy/Caddyfile && ! -L $BACKUP_AI_BASE/caddy/Caddyfile ]]; then
  capture caddy-generated tar --force-local -czf "$stage/caddy-generated.tar.gz" -C "$BACKUP_AI_BASE" caddy/Caddyfile
fi
if [[ -d /etc/frp ]]; then
  capture frps _bk_do_frps "$stage"
elif systemctl is-active --quiet frps.service; then
  capture frps false
else
  report_missing frps
fi
caddy_live_capture() {
  curl -q --noproxy '*' --max-time 8 --max-filesize 4194304 -fsS http://127.0.0.1:2019/config/ \
    > "$stage/caddy-live.json" || return 1
  python3 -m json.tool "$stage/caddy-live.json" > /dev/null
}
capture caddy-live caddy_live_capture
unit_capture() {
  local unit load_state
  for unit in caddy.service sing-box.service frps.service clash-subs-serve.service clash-subs-stats.service clash-subs-stats.timer; do
    load_state=$(systemctl show --property=LoadState --value "$unit") || return 1
    [[ $load_state != not-found ]] || continue
    [[ $load_state == loaded ]] || return 1
    mkdir -p -- "$stage/units" || return 1
    systemctl cat --no-pager "$unit" > "$stage/units/$unit" || return 1
  done
}
capture units unit_capture
if command -v claude >/dev/null || [[ -d /root/.claude ]]; then
  printf '%s\t%s\n' claude-config reinstall-and-sign-in >> "$stage/scope.tsv"
else
  report_missing claude-config
fi

phase_log nonstandard-inventory
inventory_capture() {
  # 仅记录名称和活动状态, 不复制未知业务、SSH、cron 或主机身份.
  timeout 15 docker ps -a --format '{{.Names}} {{.State}}' > "$stage/container-names.txt" || return 1
  timeout 15 systemctl list-units --state=active --type=service,timer --no-legend --no-pager --plain \
    | awk '{print $1}' > "$stage/active-units.txt"
}
capture nonstandard-inventory inventory_capture
else
  # 代理保留在源端直至单独交接; 最终 AI 包从不宣称可接管实时账本.
  stopped_apps
  pg_without_clients
  [[ $(final_run docker inspect --format '{{.State.Running}}' ai-redis) == false ]]
  check_fence
  kiro_json after
  rm -- "$stage/.kiro-json-before"
fi

phase_log seal
if grep -q $'\tfailed$' "$stage/scope.tsv"; then
  printf '%s\n' 'SOURCE_PRESERVATION_INCOMPLETE_PRIVATE_STAGE_RETAINED' >&"$journal_stderr"
  exit 2
fi
capture_command 600 python3 - "$stage" "$mode" "${source_id:-}" "${target_id:-}" <<'PY'
import datetime
import hashlib
import json
from pathlib import Path
import sys

stage = Path(sys.argv[1])
scope = dict(row.split('\t') for row in (stage / 'scope.tsv').read_text().splitlines())
files = {}
for path in sorted(stage.rglob('*')):
    if path.is_file() and not path.name.startswith('.'):
        with path.open('rb') as file:
            digest = hashlib.sha256()
            for block in iter(lambda: file.read(1024 * 1024), b''):
                digest.update(block)
        files[path.relative_to(stage).as_posix()] = {'sha256': digest.hexdigest(), 'size': path.stat().st_size}
manifest = {
    'format': 1, 'kind': 'online-preservation', 'created_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
    'cross_service_consistent': False, 'final_clash_metering': False, 'scope': scope, 'files': files,
}
if sys.argv[2] == 'final':
    manifest.update(kind='final-ai-cutover', cross_service_consistent=True,
                    source_machine=sys.argv[3], target_machine=sys.argv[4])
(stage / 'preservation.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
PY
temp_artifact=$(mktemp "$parent/.archive-incomplete.XXXXXXXX")
capture_command 600 tar --force-local -cf "$temp_artifact" -C "$stage" --exclude='./.capture.log' .
capture_command 120 tar --force-local -tf "$temp_artifact" >/dev/null
if [[ $mode == final ]]; then
  final_run python3 -B "$source_dir/migration_delta.py" verify-final "$temp_artifact" "$source_id" "$target_id" >/dev/null
  check_fence
  stopped_apps
  durable_ai_stop
  pg_without_clients
  [[ $(final_run docker inspect --format '{{.State.Running}}' ai-redis) == false ]]
fi
# 同一文件系统独占发布. 并发出现的同名点保持原样.
ln -T -- "$temp_artifact" "$point"
rm -- "$temp_artifact"
rm -r -- "$stage"
printf 'SOURCE_PRESERVATION_PUBLISHED_%s\n' "${mode^^}" >&"$journal_stdout"
