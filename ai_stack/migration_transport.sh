#!/usr/bin/env bash
# 仅通过受信 SSH 拉取已封存的单个文件。所有路径固定，源端不接收路径参数。
set -euo pipefail
umask 077
export LC_ALL=C
export PATH=/usr/sbin:/usr/bin:/sbin:/bin

base=/var/lib/howe-migration
runner=$base/migration_transport.sh
outgoing=$base/outgoing/artifact.tar
seal_file=$base/outgoing/.transport-seal
incoming=$base/incoming/artifact.tar
incoming_digest=$base/incoming/artifact.tar.sha256
partial=$base/incoming/.artifact.part
partial_digest=$base/incoming/.sha256.part
credentials=$base/transport-client
keys=/root/.ssh/authorized_keys
marker=howe-migration-transport-v1
unit=howe-migration-transport.service

fail() { printf '%s\n' "$*" >&2; exit 1; }

# 每次阻塞操作使用剩余预算，完成时再核对时钟。
remaining() {
    local end=$1 now
    [[ "$end" =~ ^[1-9][0-9]{0,9}$ ]] || fail 'invalid deadline epoch'
    now=$(date +%s)
    (( end > now )) || fail 'deadline elapsed'
    printf '%s\n' "$((end-now))"
}

bounded() {
    local end=$1 seconds
    shift
    seconds=$(remaining "$end") || return
    timeout -s KILL "$seconds" "$@"
}

private_dir() {
    [[ ! -L "$1" ]] || fail 'private directory is a symlink'
    if [[ ! -d "$1" ]]; then mkdir -m 700 -- "$1"; fi
    [[ "$(stat -c '%u:%a' -- "$1")" == 0:700 ]] || fail 'directory must be root-owned and mode 0700'
}

private_file() {
    [[ -f "$1" && ! -L "$1" ]] || fail 'expected a regular private file'
    case "$(stat -c '%u:%a:%h' -- "$1")" in
        0:400:1|0:600:1) ;;
        *) fail 'file must be root-owned, mode 0400 or 0600, with one link' ;;
    esac
}

install_runner() {
    local tmp source=${BASH_SOURCE[0]}
    [[ -f "$source" ]] || fail 'invoke this entrypoint from an approved script file'
    tmp=$(mktemp "$base/.runner.XXXXXXXX")
    install -m 700 -- "$source" "$tmp"
    mv -fT -- "$tmp" "$runner"
}

lock_transport() {
    # 保持描述符打开直至本次入口结束。
    exec 9>>"$base/.transport-lock"
    flock -n 9 || fail 'another transport operation is active'
}

# 只保留手工认证的 Ed25519 公钥字段，拒绝额外的键和行。
read_public_key() {
    local file=$1 kind material comment
    local -a lines
    mapfile -t lines < "$file"
    (( ${#lines[@]} == 1 )) || fail 'expected one Ed25519 public key'
    read -r kind material comment <<< "${lines[0]}"
    [[ "$kind" == ssh-ed25519 && "$material" =~ ^[A-Za-z0-9+/]{68}$ ]] ||
        fail 'invalid Ed25519 public key'
    ssh-keygen -l -f "$file" >/dev/null || fail 'invalid Ed25519 public key'
    printf '%s %s\n' "$kind" "$material"
}

init_target() {
    local trusted tmp
    trusted=$(read_public_key "$1")
    if [[ -d "$credentials" ]]; then
        private_dir "$credentials"
        private_file "$credentials/known_hosts"
        [[ "$(cat "$credentials/known_hosts")" == "howe-migration-source $trusted" ]] ||
            fail 'pinned source key differs from existing pin'
        private_file "$credentials/key"
        cat "$credentials/key.pub"
        return
    fi
    install_runner
    tmp=$(mktemp -d "$base/.client.XXXXXXXX")
    trap 'rm -rf -- "$tmp"' RETURN
    ssh-keygen -q -t ed25519 -N '' -C "$marker" -f "$tmp/key"
    printf 'howe-migration-source %s\n' "$trusted" > "$tmp/known_hosts"
    ssh-keygen -l -f "$tmp/known_hosts" >/dev/null
    mv -T -- "$tmp" "$credentials"
    trap - RETURN
    cat "$credentials/key.pub"
}

check_keys_file() {
    [[ ! -L /root/.ssh && ! -L "$keys" ]] || fail 'SSH authorization path is a symlink'
    if [[ ! -d /root/.ssh ]]; then mkdir -m 700 /root/.ssh; fi
    if [[ ! -e "$keys" ]]; then install -m 600 /dev/null "$keys"; fi
    [[ -f "$keys" && "$(stat -c '%u:%h' -- "$keys")" == 0:1 ]] ||
        fail 'unsupported authorized_keys ownership or file type'
}

authorize() {
    local key end=$2 expiry line
    remaining "$end" >/dev/null
    key=$(read_public_key "$1")
    expiry=$(date -u -d "@$end" +%Y%m%d%H%M%SZ)
    check_keys_file
    install_runner
    printf -v line 'restrict,expiry-time="%s",command="/bin/bash %s serve %s" %s %s' \
        "$expiry" "$runner" "$end" "$key" "$marker"
    if grep -Fxq -- "$line" "$keys"; then
        echo 'authorization=present'
        return
    fi
    # 避免同一公钥已由其他授权行放行，或与上一次迁移授权并存。
    if grep -Fq -- "${key#* }" "$keys" || grep -Eq " $marker$" "$keys"; then
        fail 'key already registered or previous migration authorization requires revocation'
    fi
    if [[ -s "$keys" && "$(tail -c 1 "$keys" | wc -l)" == 0 ]]; then printf '\n' >> "$keys"; fi
    printf '%s\n' "$line" >> "$keys"
    echo 'authorization=installed'
}

revoke() {
    local tmp
    [[ -e "$keys" ]] || { echo 'authorization=absent'; return; }
    check_keys_file
    # 撤销只删本入口生成的行。已有键及其选项不作重写。
    tmp=$(mktemp /root/.ssh/.howe-migration-keys.XXXXXXXX)
    awk -v runner="$runner" -v marker="$marker" '
        index($0,"restrict,expiry-time=\"")==1 &&
        index($0, ",command=\"/bin/bash " runner " serve ") &&
        $(NF-2)=="ssh-ed25519" && $NF==marker {next}
        {print}
    ' "$keys" > "$tmp"
    if ! cmp -s -- "$keys" "$tmp"; then
        chmod --reference="$keys" "$tmp"
        chown --reference="$keys" "$tmp"
        mv -fT -- "$tmp" "$keys"
    else
        rm -- "$tmp"
    fi
    echo 'authorization=absent'
}

# 设备、inode、字节数、mtime 与 ctime 均须对应已算过摘要的同一打开文件。
fingerprint() { stat -Lc '%d:%i:%s:%y:%z' -- "$1"; }

seal_source() {
    local end=$1 fd digest size facts tmp
    remaining "$end" >/dev/null
    private_dir "$base/outgoing"
    private_file "$outgoing"
    exec {fd}<"$outgoing"
    facts=$(fingerprint "/proc/$$/fd/$fd")
    size=$(stat -Lc '%s' "/proc/$$/fd/$fd")
    (( size > 0 )) || fail 'artifact is empty'
    digest=$(bounded "$end" sha256sum <&"$fd")
    [[ "$facts" == "$(fingerprint "/proc/$$/fd/$fd")" ]] || fail 'artifact changed while sealing'
    remaining "$end" >/dev/null
    tmp=$(mktemp "$base/outgoing/.seal.XXXXXXXX")
    printf '%s %s %s\n%s\n' "$end" "${digest%% *}" "$size" "$facts" > "$tmp"
    mv -fT -- "$tmp" "$seal_file"
    printf 'sealed_bytes=%s sha256=%s\n' "$size" "${digest%% *}"
}

serve() {
    local end=$1 fd sealed_end digest size facts
    case "${SSH_ORIGINAL_COMMAND-}" in
        howe-migration-status|howe-migration-pull) ;;
        *) fail 'operation denied' ;;
    esac
    remaining "$end" >/dev/null
    if [[ ! -e "$seal_file" && ! -L "$seal_file" &&
        "$SSH_ORIGINAL_COMMAND" == howe-migration-status ]]; then
        printf 'WAIT\n'
        return
    fi
    private_file "$seal_file"
    private_file "$outgoing"
    {
        read -r sealed_end digest size
        IFS= read -r facts
    } < "$seal_file"
    [[ "$sealed_end" == "$end" ]] || fail 'sealed deadline does not match authorization'
    exec {fd}<"$outgoing"
    [[ "$facts" == "$(fingerprint "/proc/$$/fd/$fd")" ]] || fail 'artifact changed after sealing'
    if [[ "$SSH_ORIGINAL_COMMAND" == howe-migration-status ]]; then
        printf 'READY\n'
        return
    fi
    printf '%s %s\n' "$digest" "$size"
    bounded "$end" cat <&"$fd"
}

receive() {
    local partial=$1 header digest size available
    IFS= read -r -n 96 header || fail 'missing transfer header'
    [[ "$header" =~ ^([a-f0-9]{64})\ ([1-9][0-9]{0,14})$ ]] || fail 'invalid transfer header'
    digest=${BASH_REMATCH[1]}
    size=${BASH_REMATCH[2]}
    available=$(df -Pk -- "$partial" | awk 'NR==2 {print $4}') || fail 'target disk space unknown'
    [[ "$available" =~ ^[0-9]+$ ]] || fail 'target disk space unknown'
    (( available * 1024 > size )) || fail 'insufficient target disk space'
    head -c "$((size+1))" > "$partial" || fail 'writing incoming artifact failed'
    [[ "$(stat -c %s -- "$partial")" == "$size" ]] || fail 'unexpected transfer size'
    printf '%s\n' "$digest"
}

valid_host() {
    # 允许 DNS、IPv4 或裸 IPv6，拒绝 OpenSSH 参数和登录名。
    [[ "$1" =~ ^[A-Za-z0-9:][A-Za-z0-9.:-]*$ ]] || fail 'invalid source host'
}

ssh_source() {
    local end=$1 host=$2 operation=$3
    bounded "$end" ssh -F /dev/null -nT \
        -o BatchMode=yes -o IdentitiesOnly=yes -o IdentityAgent=none \
        -o StrictHostKeyChecking=yes -o GlobalKnownHostsFile=/dev/null \
        -o "UserKnownHostsFile=$credentials/known_hosts" -o HostKeyAlias=howe-migration-source \
        -o HostKeyAlgorithms=ssh-ed25519 -o CheckHostIP=no -o UpdateHostKeys=no \
        -o ConnectTimeout=10 -o ServerAliveInterval=10 -o ServerAliveCountMax=3 \
        -o LogLevel=QUIET -i "$credentials/key" -l root -- "$host" "$operation"
}

verify_completed() {
    local line actual
    private_file "$incoming"
    private_file "$incoming_digest"
    [[ "$(stat -c %s -- "$incoming_digest")" == 79 ]] || fail 'invalid completed digest record'
    IFS= read -r line < "$incoming_digest" || fail 'invalid completed digest record'
    [[ "$line" =~ ^[a-f0-9]{64}\ \ artifact\.tar$ ]] || fail 'invalid completed digest record'
    actual=$(sha256sum < "$incoming")
    [[ "$line" == "${actual%% *}  artifact.tar" ]] || fail 'completed artifact digest mismatch'
}

pull() {
    local host=$1 end=$2 digest actual ready seconds
    valid_host "$host"
    if [[ -e "$incoming" || -L "$incoming" ]]; then
        verify_completed
        echo 'transfer=already_complete'
        return
    fi
    remaining "$end" >/dev/null
    private_dir "$credentials"
    private_file "$credentials/key"
    private_file "$credentials/known_hosts"
    private_dir "$base/incoming"
    # 只等待源端通过已认证会话明确返回 WAIT。认证、协议或封包错误直接失败。
    while :; do
        ready=$(ssh_source "$end" "$host" howe-migration-status | head -c 16) ||
            fail 'source readiness query failed'
        case "$ready" in
            READY) break ;;
            WAIT)
                seconds=$(remaining "$end")
                (( seconds > 5 )) && seconds=5
                sleep "$seconds"
                ;;
            *) fail 'invalid source readiness response' ;;
        esac
    done
    rm -f -- "$partial" "$partial_digest"
    : > "$partial"
    trap 'rm -f -- "$partial" "$partial_digest"' EXIT
    digest=$(ssh_source "$end" "$host" howe-migration-pull | receive "$partial")
    actual=$(bounded "$end" sha256sum < "$partial")
    [[ "${actual%% *}" == "$digest" ]] || fail 'transfer digest mismatch'
    printf '%s  artifact.tar\n' "$digest" > "$partial_digest"
    remaining "$end" >/dev/null
    # 先发布摘要，再以同目录原子 rename 发布完成标志。
    mv -fT -- "$partial_digest" "$incoming_digest"
    mv -T -- "$partial" "$incoming"
    trap - EXIT
    printf 'transfer=complete sha256=%s\n' "$digest"
}

launch() {
    local host=$1 end=$2 seconds
    valid_host "$host"
    if [[ -e "$incoming" || -L "$incoming" ]]; then
        verify_completed
        echo 'transfer=already_complete'
        return
    fi
    seconds=$(remaining "$end")
    [[ -x "$runner" ]] || fail 'run init-target first'
    if systemctl is-active --quiet "$unit"; then
        echo 'transfer=running'
        return
    fi
    if systemctl is-failed --quiet "$unit"; then systemctl reset-failed "$unit"; fi
    systemd-run --quiet --unit="$unit" --property="RuntimeMaxSec=${seconds}s" \
        --property=TimeoutStopSec=2s --property=KillMode=control-group \
        /bin/bash "$runner" pull "$host" "$end"
    echo 'transfer=launched'
}

status() {
    local state
    if [[ -e "$incoming" || -L "$incoming" ]]; then
        verify_completed
        printf 'transfer=complete bytes=%s\n' "$(stat -c %s -- "$incoming")"
    elif state=$(systemctl is-active "$unit"); then
        printf 'transfer=%s\n' "$state"
    else
        printf 'transfer=not_complete service=%s\n' "$state"
    fi
}

main() {
    local op=${1:-}
    [[ -z "$op" ]] || shift
    case "$op:$#" in
        init-target:1|authorize:2|seal:1|launch:2|pull:2|status:0|revoke:0|serve:1) ;;
        *) fail 'usage: migration_transport.sh {init-target HOST_KEY_FILE|authorize TARGET_PUBLIC_KEY_FILE DEADLINE_EPOCH|seal DEADLINE_EPOCH|launch SOURCE_HOST DEADLINE_EPOCH|status|revoke}' ;;
    esac
    [[ "$EUID" == 0 ]] || fail 'transport requires root'
    if [[ "$op" == serve ]]; then serve "$@"; return; fi
    if [[ "$op" == status ]]; then status; return; fi
    private_dir "$base"
    if [[ "$op" != launch ]]; then lock_transport; fi
    case "$op" in
        init-target) init_target "$@" ;;
        authorize) authorize "$@" ;;
        seal) seal_source "$@" ;;
        launch) launch "$@" ;;
        pull) pull "$@" ;;
        revoke) revoke ;;
    esac
}

main "$@"
