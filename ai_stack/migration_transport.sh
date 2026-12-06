#!/usr/bin/env bash
# 仅通过受信 SSH 拉取已封存的单个文件。所有路径固定，源端不接收路径参数。
set -euo pipefail
umask 077
export LC_ALL=C
export PATH=/usr/sbin:/usr/bin:/sbin:/bin

base=/var/lib/howe-migration
keys=/root/.ssh/authorized_keys

fail() { printf '%s\n' "$*" >&2; exit 1; }

generation() {
    local suffix=
    transport_generation=$1
    generation_args=()
    if [[ "$1" != online ]]; then suffix="-$1"; generation_args=("$1"); fi
    runner=$base/migration_transport$suffix.sh
    forced_runner=$runner
    if [[ "$1" != online ]]; then forced_runner="$runner $1"; fi
    outgoing=$base/outgoing$suffix/artifact.tar
    seal_file=$base/outgoing$suffix/.transport-seal
    incoming_dir=$base/incoming$suffix
    incoming=$incoming_dir/artifact.tar
    incoming_digest=$incoming.sha256
    partial=$incoming_dir/.artifact.part
    partial_digest=$incoming_dir/.sha256.part
    reconstructed=$incoming_dir/.reconstructed.part
    credentials=$base/transport-client$suffix
    marker=howe-migration-transport-v1$suffix
    unit=howe-migration-transport$suffix.service
    transport_lock=$base/.transport$suffix-lock
}

generation online
machine_id() { sha256sum /etc/machine-id | cut -d' ' -f1; }
check_identity() { [[ "$1" =~ ^[0-9a-f]{64}$ && "$1" != "$(machine_id)" ]] || fail 'invalid peer machine identity'; }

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
    if [[ "$transport_generation" == final ]]; then
        local dir helper
        dir=$(dirname -- "$source")
        for helper in migration_delta.py migration_lease.py migration_window.py; do
            tmp=$(mktemp "$base/.helper.XXXXXXXX")
            install -m 600 -- "$dir/$helper" "$tmp"
            mv -fT -- "$tmp" "$base/$helper"
        done
    fi
    tmp=$(mktemp "$base/.runner.XXXXXXXX")
    install -m 700 -- "$source" "$tmp"
    mv -fT -- "$tmp" "$runner"
}

lock_transport() {
    # 保持描述符打开直至本次入口结束。
    exec 9>>"$transport_lock"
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
    local trusted tmp source_id=${2:-}
    trusted=$(read_public_key "$1")
    if [[ "$transport_generation" == final ]]; then check_identity "$source_id"; fi
    if [[ -d "$credentials" ]]; then
        private_dir "$credentials"
        private_file "$credentials/known_hosts"
        [[ "$(cat "$credentials/known_hosts")" == "howe-migration-source $trusted" ]] ||
            fail 'pinned source key differs from existing pin'
        private_file "$credentials/key"
        if [[ "$transport_generation" == final ]]; then
            private_file "$credentials/source-machine"
            [[ "$(cat "$credentials/source-machine")" == "$source_id" ]] || fail 'source machine enrollment differs'
            install_runner
        fi
        cat "$credentials/key.pub"
        return
    fi
    install_runner
    tmp=$(mktemp -d "$base/.client.XXXXXXXX")
    trap 'rm -rf -- "$tmp"' RETURN
    ssh-keygen -q -t ed25519 -N '' -C "$marker" -f "$tmp/key"
    printf 'howe-migration-source %s\n' "$trusted" > "$tmp/known_hosts"
    if [[ "$transport_generation" == final ]]; then
        printf '%s\n' "$source_id" > "$tmp/source-machine"
    fi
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
    local key end=$2 expiry line target_id=${3:-} enrollment
    remaining "$end" >/dev/null
    key=$(read_public_key "$1")
    expiry=$(date -u -d "@$end" +%Y%m%d%H%M%SZ)
    lock_authorizations
    check_keys_file
    if [[ "$transport_generation" == final ]]; then
        check_identity "$target_id"
        private_dir "$base/outgoing-final"
        enrollment=$base/outgoing-final/.target-machine
        if [[ -e "$enrollment" || -L "$enrollment" ]]; then
            private_file "$enrollment"
            [[ "$(cat "$enrollment")" == "$target_id" ]] || fail 'target machine enrollment differs'
        else
            printf '%s\n' "$target_id" > "$enrollment"
        fi
    fi
    install_runner
    printf -v line 'restrict,expiry-time="%s",command="/bin/bash %s serve %s" %s %s' \
        "$expiry" "$forced_runner" "$end" "$key" "$marker"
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
    lock_authorizations
    [[ -e "$keys" ]] || { echo 'authorization=absent'; return; }
    check_keys_file
    # 撤销只删本入口生成的行。已有键及其选项不作重写。
    tmp=$(mktemp /root/.ssh/.howe-migration-keys.XXXXXXXX)
    awk -v runner="$forced_runner" -v marker="$marker" '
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

lock_authorizations() {
    exec 8>>"$base/.transport-authorized-keys.lock"
    flock -n 8 || fail 'another migration key change is active'
}

# 设备、inode、字节数、mtime 与 ctime 均须对应已算过摘要的同一打开文件。
fingerprint() { stat -Lc '%d:%i:%s:%y:%z' -- "$1"; }

seal_source() {
    local end=$1 kind=${2:-} fd digest size facts tmp manifest_id=
    remaining "$end" >/dev/null
    private_dir "$(dirname -- "$outgoing")"
    private_file "$outgoing"
    exec {fd}<"$outgoing"
    facts=$(fingerprint "/proc/$$/fd/$fd")
    if [[ "$transport_generation" == final ]]; then
        [[ "$kind" == full || "$kind" == delta ]] || fail 'expected full or delta final artifact'
        local target_id
        local -a args=()
        private_file "$base/outgoing-final/.target-machine"
        target_id=$(cat "$base/outgoing-final/.target-machine")
        [[ "$kind" != delta ]] || args=(--baseline "$base/outgoing/artifact.tar")
        manifest_id=$(bounded "$end" python3 "$base/migration_delta.py" verify-final "$outgoing" \
            "$(machine_id)" "$target_id" "${args[@]}")
        [[ "$facts" == "$(fingerprint "$outgoing")" ]] || fail 'artifact changed while verifying final manifest'
    fi
    size=$(stat -Lc '%s' "/proc/$$/fd/$fd")
    (( size > 0 )) || fail 'artifact is empty'
    if [[ "$transport_generation" == final ]]; then
        bounded "$end" python3 -B "$base/migration_window.py" check-wire "$end" "$size"
    fi
    digest=$(bounded "$end" sha256sum <&"$fd")
    [[ "$facts" == "$(fingerprint "/proc/$$/fd/$fd")" ]] || fail 'artifact changed while sealing'
    remaining "$end" >/dev/null
    tmp=$(mktemp "$(dirname -- "$outgoing")/.seal.XXXXXXXX")
    printf '%s %s %s %s %s\n%s\n' "$end" "${digest%% *}" "$size" "$kind" "$manifest_id" "$facts" > "$tmp"
    mv -fT -- "$tmp" "$seal_file"
    printf 'sealed_bytes=%s sha256=%s\n' "$size" "${digest%% *}"
}

serve() {
    local end=$1 fd sealed_end digest size facts kind manifest_id received=
    case "${SSH_ORIGINAL_COMMAND-}" in
        howe-migration-status|howe-migration-pull) ;;
        howe-migration-grant|howe-migration-grant-status)
            [[ "$transport_generation" == final ]] || fail 'operation denied'
            remaining "$end" >/dev/null
            exec 7<"$base/source-cutover.lock"
            bounded "$end" flock -s 7
            if [[ "$SSH_ORIGINAL_COMMAND" == howe-migration-grant-status ]]; then
                bounded "$end" python3 -B "$base/migration_lease.py" source-grant status
            else
                bounded "$end" python3 -B "$base/migration_lease.py" source-grant send
            fi
            return
            ;;
        *)
            [[ "$transport_generation" == final &&
                "${SSH_ORIGINAL_COMMAND-}" =~ ^howe-migration-received\ ([a-f0-9]{64})$ ]] || fail 'operation denied'
            received=${BASH_REMATCH[1]}
            exec 7<"$base/source-cutover.lock"
            bounded "$end" flock -x 7
            ;;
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
        read -r sealed_end digest size kind manifest_id
        IFS= read -r facts
    } < "$seal_file"
    [[ "$sealed_end" == "$end" ]] || fail 'sealed deadline does not match authorization'
    exec {fd}<"$outgoing"
    [[ "$facts" == "$(fingerprint "/proc/$$/fd/$fd")" ]] || fail 'artifact changed after sealing'
    if [[ -n "$received" ]]; then
        [[ "$manifest_id" == "$received" ]] || fail 'target receipt differs from sealed manifest'
        bounded "$end" python3 -B "$base/migration_lease.py" record-restored "$received"
        return
    fi
    if [[ "$SSH_ORIGINAL_COMMAND" == howe-migration-status ]]; then
        printf 'READY\n'
        return
    fi
    if [[ "$transport_generation" == final ]]; then
        [[ "$kind" == full || "$kind" == delta ]] || fail 'invalid final artifact seal'
        exec 7<"$base/source-cutover.lock"
        bounded "$end" flock -x 7
        bounded "$end" python3 -B "$base/migration_window.py" reserve-wire "$end" "$size" "$digest"
        exec 7<&-
        printf '%s %s %s\n' "$digest" "$size" "$kind"
    else
        printf '%s %s\n' "$digest" "$size"
    fi
    bounded "$end" cat <&"$fd"
}

receive() {
    local partial=$1 header digest size available kind
    IFS= read -r -n 96 header || fail 'missing transfer header'
    [[ "$header" =~ ^([a-f0-9]{64})\ ([1-9][0-9]{0,14})(\ (full|delta))?$ ]] || fail 'invalid transfer header'
    digest=${BASH_REMATCH[1]}
    size=${BASH_REMATCH[2]}
    kind=${BASH_REMATCH[4]}
    if [[ "$transport_generation" == final ]]; then
        [[ -n "$kind" ]] || fail 'missing final artifact format'
    else
        [[ -z "$kind" ]] || fail 'unexpected final artifact format for online transfer'
    fi
    available=$(df -Pk -- "$partial" | awk 'NR==2 {print $4}') || fail 'target disk space unknown'
    [[ "$available" =~ ^[0-9]+$ ]] || fail 'target disk space unknown'
    (( available * 1024 > size )) || fail 'insufficient target disk space'
    head -c "$((size+1))" > "$partial" || fail 'writing incoming artifact failed'
    [[ "$(stat -c %s -- "$partial")" == "$size" ]] || fail 'unexpected transfer size'
    printf '%s %s\n' "$digest" "$kind"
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
    local artifact=$1 checksum=$1.sha256 end=${2:-} line actual
    private_file "$artifact"
    private_file "$checksum"
    [[ "$(stat -c %s -- "$checksum")" == 79 ]] || fail 'invalid completed digest record'
    IFS= read -r line < "$checksum" || fail 'invalid completed digest record'
    [[ "$line" =~ ^[a-f0-9]{64}\ \ artifact\.tar$ ]] || fail 'invalid completed digest record'
    if [[ -n "$end" ]]; then actual=$(bounded "$end" sha256sum < "$artifact")
    else actual=$(sha256sum < "$artifact"); fi
    [[ "$line" == "${actual%% *}  artifact.tar" ]] || fail 'completed artifact digest mismatch'
}

wait_source_state() {
    local host=$1 end=$2 operation=$3 ready seconds
    while :; do
        ready=$(ssh_source "$end" "$host" "$operation" | head -c 16) ||
            fail 'source readiness query failed'
        case "$ready" in
            READY) return ;;
            WAIT)
                seconds=$(remaining "$end")
                (( seconds > 5 )) && seconds=5
                sleep "$seconds"
                ;;
            *) fail 'invalid source readiness response' ;;
        esac
    done
}

pull() {
    local host=$1 end=$2 header digest actual kind artifact
    valid_host "$host"
    if [[ -e "$incoming" || -L "$incoming" ]]; then
        verify_completed "$incoming"
        echo 'transfer=already_complete'
        return
    fi
    remaining "$end" >/dev/null
    private_dir "$credentials"
    private_file "$credentials/key"
    private_file "$credentials/known_hosts"
    private_dir "$incoming_dir"
    # 只等待源端通过已认证会话明确返回 WAIT。认证、协议或封包错误直接失败。
    wait_source_state "$host" "$end" howe-migration-status
    rm -f -- "$partial" "$partial_digest" "$reconstructed"
    : > "$partial"
    trap 'rm -f -- "$partial" "$partial_digest" "$reconstructed"' EXIT
    header=$(ssh_source "$end" "$host" howe-migration-pull | receive "$partial")
    read -r digest kind <<< "$header"
    actual=$(bounded "$end" sha256sum < "$partial")
    [[ "${actual%% *}" == "$digest" ]] || fail 'transfer digest mismatch'
    artifact=$partial
    if [[ "$kind" == delta ]]; then
        verify_completed "$base/incoming/artifact.tar" "$end"
        bounded "$end" python3 "$base/migration_delta.py" assemble "$base/incoming/artifact.tar" "$partial" "$reconstructed"
        artifact=$reconstructed
        actual=$(bounded "$end" sha256sum < "$artifact")
        digest=${actual%% *}
    fi
    if [[ "$transport_generation" == final ]]; then
        private_file "$credentials/source-machine"
        bounded "$end" python3 "$base/migration_delta.py" verify-final "$artifact" \
            "$(cat "$credentials/source-machine")" "$(machine_id)" >/dev/null
    fi
    printf '%s  artifact.tar\n' "$digest" > "$partial_digest"
    remaining "$end" >/dev/null
    # 先发布摘要，再以同目录原子 rename 发布完成标志。
    mv -fT -- "$partial_digest" "$incoming_digest"
    mv -T -- "$artifact" "$incoming"
    rm -f -- "$partial"
    trap - EXIT
    printf 'transfer=complete sha256=%s\n' "$digest"
}

launch() {
    local host=$1 end=$2 seconds
    valid_host "$host"
    if [[ -e "$incoming" || -L "$incoming" ]]; then
        verify_completed "$incoming"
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
        /bin/bash "$runner" "${generation_args[@]}" pull "$host" "$end"
    echo 'transfer=launched'
}

status() {
    local state manifest
    if [[ -e "$incoming" || -L "$incoming" ]]; then
        verify_completed "$incoming"
        if [[ "$transport_generation" == final ]]; then
            private_file "$credentials/source-machine"
            manifest=$(python3 -B "$base/migration_delta.py" verify-final "$incoming" \
                "$(cat "$credentials/source-machine")" "$(machine_id)")
            printf 'final_manifest_sha256=%s\n' "$manifest"
        fi
        printf 'transfer=complete bytes=%s\n' "$(stat -c %s -- "$incoming")"
    elif state=$(systemctl is-active "$unit"); then
        printf 'transfer=%s\n' "$state"
    else
        printf 'transfer=not_complete service=%s\n' "$state"
    fi
}

fetch_grant() {
    local host=$1 end=$2 staging=$incoming_dir/.grant.part
    valid_host "$host"
    remaining "$end" >/dev/null
    verify_completed "$incoming" "$end"
    trap 'rm -f -- "$incoming_dir/.grant.part"' EXIT
    ssh_source "$end" "$host" howe-migration-grant | head -c 1025 > "$staging"
    bounded "$end" python3 -B "$base/migration_lease.py" accept "$staging"
}

release_source() {
    local action=$1 fence=$2 end=$3 dir seconds
    local receipt=$base/outgoing-final/.target-restored.sha256
    if [[ "$action" == wait-release ]]; then
        while [[ ! -e "$receipt" && ! -L "$receipt" ]]; do
            seconds=$(remaining "$end")
            (( seconds > 5 )) && seconds=5
            sleep "$seconds"
        done
    fi
    private_file "$receipt"
    dir=$(dirname -- "${BASH_SOURCE[0]}")
    bounded "$end" python3 -B "$dir/migration_lease.py" release "$fence" "$end" "$dir"
}

confirm_restored() {
    local host=$1 end=$2 manifest response
    valid_host "$host"
    verify_completed "$incoming" "$end"
    manifest=$(bounded "$end" python3 -B "$base/migration_lease.py" check-restored)
    [[ "$manifest" =~ ^[a-f0-9]{64}$ ]] || fail 'target restored receipt returned an invalid digest'
    response=$(ssh_source "$end" "$host" "howe-migration-received $manifest" | head -c 16) ||
        fail 'source did not accept the target restoration receipt'
    [[ "$response" == RECORDED ]] || fail 'invalid restored receipt response'
    echo 'TARGET_RESTORATION_RECORDED_BY_SOURCE'
}

main() {
    case "${1:-}" in
        final) generation "$1"; shift ;;
    esac
    local op=${1:-}
    [[ -z "$op" ]] || shift
    case "$op:$#" in
        launch:2|pull:2|status:0|revoke:0|serve:1) ;;
        init-target:1|authorize:2) [[ "$transport_generation" != final ]] || fail 'final transport requires peer machine enrollment' ;;
        init-target:2|authorize:3) [[ "$transport_generation" == final ]] || fail 'peer machine enrollment applies to final only' ;;
        seal:1) [[ "$transport_generation" != final ]] || fail 'final seal requires full or delta' ;;
        seal:2) [[ "$transport_generation" == final ]] || fail 'online seal takes only the deadline' ;;
        release:2|wait-release:2|confirm-restored:2|fetch-grant:2|wait-grant:2|check-grant:0) [[ "$transport_generation" == final ]] || fail 'write grant applies to final only' ;;
        *) fail 'usage: migration_transport.sh [final] {init-target HOST_KEY_FILE [SOURCE_SHA256]|authorize TARGET_PUBLIC_KEY_FILE DEADLINE_EPOCH [TARGET_SHA256]|seal DEADLINE_EPOCH [full|delta]|launch SOURCE_HOST DEADLINE_EPOCH|status|revoke|confirm-restored SOURCE_HOST DEADLINE_EPOCH|wait-release FENCE_DIRECTORY DEADLINE_EPOCH|wait-grant SOURCE_HOST DEADLINE_EPOCH|check-grant}' ;;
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
        release|wait-release) release_source "$op" "$@" ;;
        confirm-restored) confirm_restored "$@" ;;
        fetch-grant) fetch_grant "$@" ;;
        wait-grant) valid_host "$1"; wait_source_state "$1" "$2" howe-migration-grant-status; fetch_grant "$@" ;;
        check-grant) python3 -B "$base/migration_lease.py" check-target ;;
    esac
}

main "$@"
