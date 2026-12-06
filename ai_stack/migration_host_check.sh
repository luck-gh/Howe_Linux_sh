#!/usr/bin/env bash
# 迁移盘点只读入口。在 VPS 上运行，输出仅包含容量、服务标识及配置存在性。
set -uo pipefail
export LC_ALL=C
exec 2>/dev/null

section() { printf '\n[%s]\n' "$1"; }
present() {
    if "$@"; then printf 'yes\n'; else printf 'no\n'; fi
}

section host
date -u '+utc=%FT%TZ'
awk -F= '/^(ID|VERSION_ID)=/ {print}' /etc/os-release
printf 'kernel_arch=%s %s\n' "$(uname -r)" "$(uname -m)"
printf 'cpu_count=%s\n' "$(nproc)"
awk '/^(MemTotal|MemAvailable|SwapTotal|SwapFree):/ {print}' /proc/meminfo
for label in root ai_data docker_data; do
    case "$label" in
        root) path=/ ;;
        ai_data) path=/opt/ai-stack ;;
        docker_data) path=/var/lib/docker ;;
    esac
    if [[ -d "$path" ]]; then
        df -B1 --output=size,used,avail,pcent "$path" | awk -v label="$label" 'NR==2 {print label, $0}'
    fi
done

section docker
if command -v docker >/dev/null; then
    timeout 8 docker ps -a --format '{{.Names}} {{.State}} {{.Status}}' || echo 'containers=unavailable'
    if ids=$(timeout 6 docker image ls -q | sort -u) && [[ -n "$ids" ]]; then
        # 镜像逻辑大小可能重复计入共享层。
        mapfile -t image_ids <<< "$ids"
        timeout 8 docker image inspect --format '{{.Size}}' "${image_ids[@]}" |
            awk '/^[0-9]+$/ {count++; bytes+=$1} END {if (count) printf "images=%d logical_bytes=%.0f\n", count, bytes}' ||
            echo 'image_size=unavailable'
    else
        echo 'image_size=unavailable_or_empty'
    fi
else
    echo 'docker=absent'
fi

section services
systemctl list-units --all --type=service --no-legend --no-pager --plain |
    awk '$3=="active" || $1 ~ /^(caddy|sing-box|docker|containerd|clash|howe)/ {print $1, $3, $4}' ||
    echo 'loaded_services=unavailable'
systemctl list-unit-files --type=service --no-legend --no-pager --plain |
    awk '$1 ~ /^(caddy|sing-box|docker|containerd|clash|howe)/ {print $1, $2}' ||
    echo 'project_service_files=unavailable'
systemctl list-unit-files --type=timer --no-legend --no-pager --plain |
    awk '$1 ~ /\.timer$/ {print $1, $2}' || echo 'timer_files=unavailable'
systemctl list-units --all --type=timer --no-legend --no-pager --plain |
    awk '$1 ~ /\.timer$/ {print $1, $3, $4}' || echo 'loaded_timers=unavailable'

section cron
shopt -s nullglob
cron_files=(/etc/cron.d/* /etc/crontab /var/spool/cron/crontabs/* /var/spool/cron/*)
declare -A seen_cron=()
cron_jobs=0
cron_count=0
for path in "${cron_files[@]}"; do
    [[ -f "$path" && -r "$path" && -z "${seen_cron[$path]+seen}" ]] || continue
    seen_cron[$path]=1
    ((cron_count += 1))
    if count=$(awk '/^[[:space:]]*([#]|$)/ || /^[[:space:]]*[A-Za-z_][A-Za-z0-9_]*[[:space:]]*=/ {next} {n++} END {print n+0}' "$path"); then
        ((cron_jobs += count))
    fi
done
printf 'readable_schedule_files=%d job_lines=%d\n' "$cron_count" "$cron_jobs"
for period in hourly daily weekly monthly; do
    count=0
    for path in /etc/cron."$period"/*; do
        [[ -f "$path" && -x "$path" ]] && ((count += 1))
    done
    printf '%s_executables=%d\n' "$period" "$count"
done

section listeners
ss -H -lntu | awk '{port=$5; sub(/^.*:/, "", port); if (port ~ /^[0-9]+$/) print $1, port}' |
    sort -u || echo 'listeners=unavailable'

section caddy
printf 'standard_caddyfile='; present test -r /etc/caddy/Caddyfile
if [[ -r /etc/caddy/Caddyfile ]]; then
    printf 'standard_import_directives='
    awk '$1=="import" {n++} END {print n+0}' /etc/caddy/Caddyfile
fi
if start=$(systemctl show caddy.service --property=ExecStart --value) && [[ -n "$start" ]]; then
    printf 'unit_resume='; present grep -Eq -- '(^|[[:space:]])--resume([[:space:];}]|$)' <<< "$start"
else
    echo 'unit_resume=unknown'
fi
# 只读取本地管理 API，管道下游只输出实体数量，不输出配置正文。
if command -v curl >/dev/null && command -v python3 >/dev/null; then
    curl -q --noproxy '*' --max-time 4 --max-filesize 4194304 -fsS http://127.0.0.1:2019/config/ |
        python3 -c '
import json
import sys

apps = json.load(sys.stdin).get("apps", {})
servers = apps.get("http", {}).get("servers", {})
print("live_http_servers=%d live_http_routes=%d" %
      (len(servers), sum(len(server.get("routes", [])) for server in servers.values())))
' || echo 'live_config=unavailable'
else
    echo 'live_config=unavailable'
fi

section entrypoints
for dir in /root/Howe_Linux_sh/ai_stack /opt/Howe_Linux_sh/ai_stack "$PWD/ai_stack" "$PWD"; do
    [[ -f "$dir/ai-stack-setup.sh" ]] || continue
    case "$dir" in
        /root/Howe_Linux_sh/ai_stack|/opt/Howe_Linux_sh/ai_stack) printf '%s\n' "$dir" ;;
        *) echo 'current_directory_checkout' ;;
    esac
    for name in ai-stack-setup.sh ai_migrate.sh release_manage.sh backup_manage.sh clash.sh migrate.sh; do
        printf '%s=' "$name"; present test -r "$dir/$name"
    done
    break
done
[[ -f "$dir/ai-stack-setup.sh" ]] || echo 'standard_checkout=absent'

section tools
for name in rsync ssh age docker python3 caddy sing-box frps frpc nft iptables vnstat claude codex gemini opencode; do
    printf '%s=' "$name"
    if command -v "$name" >/dev/null; then echo yes; else echo no; fi
done

section ssh_local_aliases
# 只解析直接写入 Host 的名称，避免 ssh -G 触发用户配置中的 Match exec。
for name in "${@:-}"; do
    [[ -n "$name" ]] || { echo 'explicit_alias_checks=not_requested'; break; }
    [[ "$name" =~ ^[A-Za-z][A-Za-z0-9_-]*$ ]] || { echo 'explicit_alias_check=invalid'; continue; }
    printf 'explicit_alias_present='
    if [[ -r "$HOME/.ssh/config" ]]; then
        present awk -v alias="$name" '
            tolower($1)=="host" {
                for (i=2; i<=NF && substr($i,1,1)!="#"; i++) if ($i==alias) found=1
            }
            END {exit !found}
        ' "$HOME/.ssh/config"
    else
        echo 'unknown'
    fi
done

section backup_sizes
backup_root=/var/backups/howe
if [[ -r /etc/howe-backup.conf ]]; then
    configured_root=$(awk '/^ROOT=/ {path=substr($0,6)} END {print path}' /etc/howe-backup.conf)
    [[ -z "$configured_root" ]] || backup_root=$configured_root
fi
for label in howe howe_clash_shared; do
    case "$label" in
        howe) path=$backup_root ;;
        howe_clash_shared) path=/var/backups/howe-clash-shared ;;
    esac
    if [[ "$path" != /* || "$(realpath -e -- "$path")" == / ]]; then
        printf '%s allocated_bytes=invalid_root\n' "$label"
        continue
    fi
    if [[ -d "$path" ]]; then
        if size=$(timeout 6 du -sx -B1 -- "$path"); then
            printf '%s allocated_bytes=%s\n' "$label" "${size%%[[:space:]]*}"
        else
            printf '%s allocated_bytes=unavailable\n' "$label"
        fi
    else
        printf '%s absent\n' "$label"
    fi
done
