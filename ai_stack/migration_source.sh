#!/usr/bin/env bash
# 在线应急保全. 分项对应不同的快照时刻, 仅用于恢复素材保全.
set -euo pipefail
umask 077
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

source_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
if [[ ${1:-} == help || $# == 0 ]]; then
  printf '%s\n' '用法: migration_source.sh online NEW_PRIVATE_ARTIFACT.tar' \
    '仅在保全完整后发布 tar. 失败明细留在 root 私有的临时目录.'
  exit 0
fi
[[ $# == 2 && $1 == online && $EUID == 0 ]] || { echo '要求 root 和 online NEW_PRIVATE_ARTIFACT.tar' >&2; exit 1; }
point=$2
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
phase_log() {
  phase=$1
  printf 'SOURCE_PRESERVATION phase=%s\n' "$phase" >&"$journal_stdout"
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
bytes=$(timeout 30 docker exec ai-db psql -U ai -d postgres -tAc "SELECT sum(pg_database_size(datname)) FROM pg_database WHERE datname IN ('newapi','sub2api');")
[[ $bytes =~ ^[0-9]+$ && $bytes -gt 0 ]]
capacity_paths=(/etc/caddy /var/lib/caddy /etc/sing-box /etc/frp)
for path in "${ai_paths[@]}" clash caddy/Caddyfile docker-compose.yml .env ai-redis/data; do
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

phase_log ai-configuration
config_capture() {
  timeout 120 python3 "$source_dir/migration_images.py" list > "$stage/images.json" || return 1
  timeout 30 docker compose --project-directory "$BACKUP_AI_BASE" -f "$BACKUP_AI_BASE/docker-compose.yml" \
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
  [[ -f $BACKUP_AI_BASE/.env && ! -L $BACKUP_AI_BASE/.env && -f $BACKUP_AI_BASE/docker-compose.yml && ! -L $BACKUP_AI_BASE/docker-compose.yml ]] || return 1
  _bk_do_ai_config "$stage"
}
capture ai-config config_capture

phase_log postgres
postgres_capture() {
  local db names
  names=$(timeout 30 docker exec ai-db psql -U ai -d postgres -tAc \
    "SELECT datname FROM pg_database WHERE datname NOT IN ('postgres','template0','template1') ORDER BY datname;") || return 1
  [[ $names == $'newapi\nsub2api' ]] || return 1
  mkdir -- "$stage/postgres" || return 1
  for db in newapi sub2api; do
    timeout 900 docker exec ai-db pg_dump -U ai -d "$db" -Fc --compress=1 > "$stage/postgres/$db.dump" || return 1
    timeout 120 docker exec -i ai-db pg_restore --list < "$stage/postgres/$db.dump" > /dev/null || return 1
  done
}
capture postgres postgres_capture

phase_log redis
redis_capture() {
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

phase_log application-files
application_capture() {
  local path
  for path in "${ai_paths[@]}"; do
    [[ -e $BACKUP_AI_BASE/$path && $(realpath -e -- "$BACKUP_AI_BASE/$path") == "$BACKUP_AI_BASE/$path" ]] || return 1
  done
  timeout 600 tar --force-local -czf "$stage/ai-bind.tar.gz" -C "$BACKUP_AI_BASE" \
    --exclude='*/logs' -- "${ai_paths[@]}"
}
capture ai-bind application_capture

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

phase_log seal
if grep -q $'\tfailed$' "$stage/scope.tsv"; then
  printf '%s\n' 'SOURCE_PRESERVATION_INCOMPLETE_PRIVATE_STAGE_RETAINED' >&"$journal_stderr"
  exit 2
fi
python3 - "$stage" <<'PY'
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
(stage / 'preservation.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
PY
temp_artifact=$(mktemp "$parent/.archive-incomplete.XXXXXXXX")
tar --force-local -cf "$temp_artifact" -C "$stage" --exclude='./.capture.log' .
tar --force-local -tf "$temp_artifact" >/dev/null
# 同一文件系统独占发布. 并发出现的同名点保持原样.
ln -T -- "$temp_artifact" "$point"
rm -- "$temp_artifact"
rm -r -- "$stage"
printf '%s\n' 'SOURCE_PRESERVATION_PUBLISHED_ONLINE' >&"$journal_stdout"
