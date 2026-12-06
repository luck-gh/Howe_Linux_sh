#!/usr/bin/env bash
# 迁移盘点只读入口。在 VPS 上运行，输出仅包含容量、服务标识及配置存在性。
set -uo pipefail
export LC_ALL=C
exec 2>/dev/null

if [[ ${1:-} == --remaining ]]; then
    # 明确约束输出。完整配置、argv、计划正文、用户实例和路径只供本机识别。
    exec python3 -B - <<'PY'
from collections import Counter
from functools import lru_cache
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import subprocess


SAFE = re.compile(r"[a-zA-Z][a-zA-Z0-9._+@-]{0,79}")
UNIT = re.compile(r"([a-zA-Z][a-zA-Z0-9._-]{0,75})(?:@[^\s]*)?\.(service|timer)")
KNOWN_AI = {
    "new-api": "new-api", "sub2api": "sub2api", "ai-db": "ai-db", "ai-redis": "ai-redis",
    "9router": "9router", "nrouter": "9router", "kiro-rs": "kiro-rs",
}

try:
    private_names = {fields[0].lower() for line in Path("/etc/passwd").read_text(errors="replace").splitlines()
                     if len(fields := line.split(":")) > 2 and fields[2].isdigit() and 1000 <= int(fields[2]) < 65534}
except OSError:
    private_names = set()


def public_name(name):
    pieces = set(re.findall(r"[a-z0-9]+", name.lower()))
    return (SAFE.fullmatch(name) and not pieces & private_names and
            not re.search(r"[a-zA-Z0-9]{28,}", name))


def query(*argv, timeout=6):
    try:
        result = subprocess.run(argv, capture_output=True, timeout=timeout, check=False,
                                text=True, errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def family(name):
    prefix = name.split(".", 1)[0]
    if prefix in {"frps", "frpc"}:
        return "frp"
    if prefix == "caddy":
        return "caddy"
    if prefix == "sing-box" or prefix.startswith(("clash-", "howe-clash-")):
        return "clash"
    if prefix in {"docker", "containerd"}:
        return "docker-infra"
    return "remaining"


@lru_cache(maxsize=256)
def owner(path):
    if not path.startswith("/") or ".." in PurePosixPath(path).parts:
        return "unknown"
    if shutil.which("dpkg-query"):
        candidates = (path, path.removeprefix("/usr")) if path.startswith("/usr/lib/systemd/") else (path,)
        for candidate in candidates:
            output = query("dpkg-query", "-S", "--", candidate, timeout=3)
            if output:
                package = output.partition(": ")[0].split(":", 1)[0]
                return package if public_name(package) else "package-owned"
    elif shutil.which("rpm"):
        output = query("rpm", "-qf", "--qf", "%{NAME}", "--", path, timeout=3)
        if output:
            return output if public_name(output) else "package-owned"
    return "local-or-unowned"


def name_of_unit(raw):
    match = UNIT.fullmatch(raw)
    if not match:
        return None
    base, kind = match.groups()
    if not public_name(base):
        return None
    return f"{base}{'@' if '@' in raw else ''}.{kind}"


def systemd():
    print("[remaining_systemd]")
    active = query("systemctl", "list-units", "--all", "--type=service,timer", "--plain",
                   "--no-legend", "--no-pager")
    enabled = query("systemctl", "list-unit-files", "--type=service,timer", "--no-legend", "--no-pager")
    if active is None or enabled is None:
        print("systemd=unavailable")
        return
    units = {}
    for line in active.splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[2] in {"active", "activating", "failed"}:
            units[fields[0]] = fields[2]
    for line in enabled.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1] in {"enabled", "enabled-runtime", "linked", "linked-runtime"}:
            units.setdefault(fields[0], "enabled")
    counts = Counter()
    grouped = Counter()
    for unit, state in sorted(units.items()):
        normalized = name_of_unit(unit)
        if normalized is None:
            counts["unparsed"] += 1
            continue
        scope = family(normalized)
        counts[scope] += 1
        if scope != "remaining":
            continue
        path = query("systemctl", "show", "--property=FragmentPath", "--value", unit)
        package = owner(path.strip()) if path else "unknown"
        script = None
        if package == "local-or-unowned" and normalized.endswith(".service"):
            command = query("systemctl", "show", "--property=ExecStart", "--value", unit)
            if command and (match := re.search(r"argv\[\]=(.*?)\s+;", command)):
                script = script_ref(match[1])
        grouped[normalized, package, state, script[0] if script else "-"] += 1
    for (name, package, state, script), count in sorted(grouped.items()):
        print(f"unit={name} package={package} state={state} script={script} count={count}")
    print(" ".join(f"{label}={counts[label]}" for label in
                   ("remaining", "frp", "clash", "caddy", "docker-infra", "unparsed")))


def user_systemd():
    print("[user_systemd_enable_links]")
    roots = [Path("/etc/systemd/user"), Path("/root/.config/systemd/user"),
             *Path("/home").glob("*/.config/systemd/user")]
    infrastructure = {"dbus.service", "gpg-agent.service", "pipewire.service", "pipewire-pulse.service",
                      "wireplumber.service", "xdg-user-dirs.service", "systemd-tmpfiles-clean.timer",
                      "systemd-tmpfiles-setup.service"}
    grouped = Counter()
    total = 0
    for root in roots:
        for pattern in ("*.wants/*.service", "*.wants/*.timer", "*.requires/*.service", "*.requires/*.timer"):
            for path in root.glob(pattern):
                total += 1
                name = name_of_unit(path.name)
                if name:
                    category = "user-infra" if name in infrastructure else family(name)
                    grouped[name, category] += 1
    for (name, category), count in sorted(grouped.items()):
        print(f"unit={name} category={category} count={count}")
    print(f"user_enable_links={total} unparsed={total - sum(grouped.values())}")


def script_ref(raw):
    try:
        tokens = shlex.split(raw, comments=True)
    except ValueError:
        return None
    if not tokens:
        return None
    path = tokens[0]
    if PurePosixPath(path).name in {"bash", "sh", "dash", "python", "python3", "perl", "ruby", "node"}:
        if len(tokens) < 2 or not tokens[1].startswith("/"):
            return None
        path = tokens[1]
    if not path.startswith("/"):
        path = shutil.which(path) or ""
    name = PurePosixPath(path).name
    if not public_name(name):
        return None
    package = owner(path)
    return (name, package) if package != "local-or-unowned" or name.endswith((".sh", ".py", ".pl", ".rb", ".js")) else None


def cron():
    print("[remaining_cron]")
    paths = [(path, True) for path in (Path("/etc/crontab"), *Path("/etc/cron.d").glob("*"))]
    paths += [(path, False) for pattern in ("*", "crontabs/*") for path in Path("/var/spool/cron").glob(pattern)]
    counts = Counter()
    scripts = Counter()
    seen = set()
    for path, system in paths:
        if path.is_symlink() or not path.is_file():
            continue
        try:
            st = path.stat()
            if (st.st_dev, st.st_ino) in seen:
                continue
            content = path.read_text(errors="replace")
        except OSError:
            counts["unreadable_files"] += 1
            continue
        seen.add((st.st_dev, st.st_ino))
        counts["readable_files"] += 1
        for line in content.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or re.match(r"[a-zA-Z_][a-zA-Z_0-9]*\s*=", line):
                continue
            counts["jobs"] += 1
            prefix = (1 if line.startswith("@") else 5) + int(system)
            fields = line.split(maxsplit=prefix)
            reference = script_ref(fields[prefix]) if len(fields) > prefix else None
            if reference:
                scripts[reference] += 1
            else:
                counts["unresolved_jobs"] += 1
    for period in ("hourly", "daily", "weekly", "monthly"):
        for path in Path(f"/etc/cron.{period}").glob("*"):
            if path.is_file() and path.stat().st_mode & 0o111 and public_name(path.name):
                scripts[path.name, owner(str(path))] += 1
                counts["periodic_scripts"] += 1
    for (name, package), count in sorted(scripts.items()):
        print(f"script={name} package={package} count={count}")
    print(" ".join(f"{key}={counts[key]}" for key in
                   ("readable_files", "unreadable_files", "jobs", "unresolved_jobs", "periodic_scripts")))
    at = query("atq") if shutil.which("atq") else ""
    print(f"at_jobs={len(at.splitlines()) if at is not None else 'unavailable'}")


def docker():
    print("[remaining_docker]")
    containers = query("docker", "ps", "-a", "--format", "{{.Names}}\t{{.State}}")
    if containers is None:
        print("docker=unavailable")
        return
    known = set()
    counts = Counter()
    for line in containers.splitlines():
        name, sep, state = line.partition("\t")
        if sep and name in KNOWN_AI:
            if state == "running":
                known.add(KNOWN_AI[name])
        elif sep:
            counts["running" if state == "running" else "other"] += 1
    print(f"known_ai_running={len(known)} other_running={counts['running']} other_inactive={counts['other']}")


systemd()
user_systemd()
cron()
docker()
print("[claude_cli]")
if shutil.which("claude"):
    result = query("claude", "--version")
    version = re.match(r"\s*(\d+\.\d+\.\d+)\b", result or "")
    print(f"version={version[1] if version else 'unavailable'}")
else:
    print("version=absent")
PY
fi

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
