#!/usr/bin/env bash
# sing-box + Dify + frp + 防火墙 + 启动 / 健康检查
# 由 ai_stack/ai-stack-setup.sh 统一 source；不可独立运行。

# ═══════════════════════════════════════════════════════════════════
# sing-box AnyTLS（幂等版本检查）
# ═══════════════════════════════════════════════════════════════════
install_singbox() {
  $INST_SINGBOX || return 0
  step "安装 sing-box"

  local _ver
  _ver=$(curl -fsSL "https://api.github.com/repos/SagerNet/sing-box/releases/latest" \
    | jq -r '.tag_name' | tr -d 'v') || true
  # 验证版本号格式（防止 jq 返回 null 或空值）
  [[ "$_ver" =~ ^[0-9]+\.[0-9]+\.[0-9]+ ]] || _ver="1.13.0"

  local _cur=""
  command -v sing-box &>/dev/null && \
    _cur=$(sing-box version 2>/dev/null | awk 'NR==1{print $NF}') || true

  if [[ "$_cur" == "$_ver" ]]; then
    log "sing-box $_ver 已是最新，跳过"
    return 0
  fi

  local _arch
  case $(uname -m) in
    x86_64)  _arch="amd64" ;;
    aarch64) _arch="arm64" ;;
    armv7l)  _arch="armv7" ;;
    *)       err "不支持的架构：$(uname -m)" ;;
  esac

  wget -qO /tmp/sb.tar.gz \
    "https://github.com/SagerNet/sing-box/releases/download/v${_ver}/sing-box-${_ver}-linux-${_arch}.tar.gz" \
    || err "sing-box 下载失败"
  tar -xzf /tmp/sb.tar.gz -C /tmp/ || err "sing-box 解压失败"
  install -m 755 "/tmp/sing-box-${_ver}-linux-${_arch}/sing-box" "$SINGBOX_BIN" || err "sing-box 安装失败"
  rm -rf /tmp/sb.tar.gz "/tmp/sing-box-${_ver}-linux-${_arch}"
  log "sing-box $($SINGBOX_BIN version | awk '/sing-box/{print $2}')"
}

# 只在端口拓扑变化时重建规则表, 事务前结算旧表仍可核实的尾差.
setup_clash_nft() (
  $INST_SINGBOX || return 0
  command -v nft &>/dev/null || { warn "nft 未安装，无法同步限额"; return 1; }
  [[ -x "$(_clash_py)" ]] || return 1
  exec 9>/run/clash_subs.lock || return 1
  flock -x 9 || return 1
  local _rules
  _rules=$(python3 "$(_clash_py)" --base "$(_clash_dir)" nft-config) || return 1

  # 解析期望端口集（来自 nft-config 输出的 c-in-<port> 计数器）
  local _want
  _want=$(sed -n 's/^[[:space:]]*counter c-in-\([0-9][0-9]*\).*$/\1/p' <<<"$_rules" | sort -un | tr '\n' ' ')

  local _tables
  _tables=$(nft list tables) || return 1
  if grep -Fxq 'table inet clash_subs' <<<"$_tables"; then
    # 当前已有 table → 比较端口集
    local _have
    local _table
    _table=$(nft list table inet clash_subs) || return 1
    _have=$(sed -n 's/^[[:space:]]*counter c-in-\([0-9][0-9]*\).*$/\1/p' <<<"$_table" | sort -un | tr '\n' ' ')
    if [[ "$_have" == "$_want" ]]; then
      # 端口集未变 → 跳过 reload，counter 保留
      return 0
    fi
    local _snapshot _status=0
    _snapshot=$(nft -a -j list table inet clash_subs) || return 1
    python3 "$(_clash_py)" --base "$(_clash_dir)" usage-from-nft --json - <<<"$_snapshot" || _status=$?
    if [[ "$_status" == 2 ]]; then
      warn "旧计数存在缺口，已保存可核实部分，重建后须校准"
    elif [[ "$_status" != 0 ]]; then
      return "$_status"
    fi
    _rules=$(python3 "$(_clash_py)" --base "$(_clash_dir)" nft-config) || return 1
    _rules=$'delete table inet clash_subs\n'"$_rules"
  fi

  printf '%s\n' "$_rules" | nft -f - || { warn "nft 加载失败，限额未生效"; return 1; }
)

# 重写 sing-box config 并 restart + 同步 nftables（订阅增/删/改密码 / disabled 后调用）
# 仅在 config 真的发生变化时才 restart sing-box（避免断开在线客户端连接）
reload_clash_subscription() {
  $INST_SINGBOX || return 0
  command -v sing-box &>/dev/null || { warn "sing-box 未安装, 无法应用订阅服务端配置"; return 1; }
  local _cfg=/etc/sing-box/config.json _old_hash=""
  [[ -f "$_cfg" ]] && _old_hash=$(sha256sum "$_cfg" | awk '{print $1}')
  write_singbox_config || return 1
  setup_clash_nft || return 1
  _sync_clash_ufw || true
  if systemctl is-active sing-box &>/dev/null; then
    local _new_hash=""
    [[ -f "$_cfg" ]] && _new_hash=$(sha256sum "$_cfg" | awk '{print $1}')
    if [[ "$_old_hash" != "$_new_hash" ]]; then
      systemctl restart sing-box || {
        warn "sing-box restart 失败（配置已更新但服务未重启）"
        return 1
      }
    fi
  fi
}

write_singbox_config() {
  $INST_SINGBOX || return 0

  # 使用本次探测结果覆盖旧 .env 中的地址; 探测失败时不落盘.
  use_current_ipv4 || return 1

  local _tls_domain _tls_dir _tls_cert="$SINGBOX_DIR/cert.pem" _tls_key="$SINGBOX_DIR/key.pem" _tls_name="$VPS_IP"
  _tls_domain=$(_clash_tls_domain) || return 1
  if [[ -n "$_tls_domain" ]]; then
    if ! ${INST_CADDY:-false}; then
      warn "严格 TLS 节点需要启用 Caddy 管理证书"
      return 1
    fi
    _tls_dir=$(_caddy_node_cert_dir "$_tls_domain") || return 1
    _tls_cert="$_tls_dir/$_tls_domain.crt"
    _tls_key="$_tls_dir/$_tls_domain.key"
    _tls_name="$_tls_domain"
    _verify_clash_tls_certificate "$_tls_cert" "$_tls_key" "$_tls_name" || return 1
  else
    # 明确选择跳过校验的 IP/旧节点继续使用自签模式, 严格模式绝不回退到这里.
    local _need_regen=true
    if [[ -f "$_tls_cert" ]] && [[ -n "$VPS_IP" ]]; then
      local _cur_cn
      _cur_cn=$(openssl x509 -in "$_tls_cert" -noout -subject 2>/dev/null \
              | sed -n 's/.*CN *= *\([^,]*\).*/\1/p')
      [[ "$_cur_cn" == "$VPS_IP" ]] && _need_regen=false
    fi
    if $_need_regen; then
      openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 \
        -keyout "$_tls_key" -out "$_tls_cert" \
        -days 3650 -nodes -subj "/CN=${VPS_IP}" 2>/dev/null || return 1
      log "自签 TLS 证书已生成（CN=${VPS_IP}, 10年）"
    else
      info "TLS 证书已存在（CN=${VPS_IP}），保持不变"
    fi
  fi

  # 证书就绪后才处理服务文件.
  touch /var/log/sing-box.log 2>/dev/null || true

  # 多 inbound：每订阅独立 anytls 端口；clash_subs.py 输出 inbounds[] JSON
  local _inbounds_json="[]"
  local _outbounds_json='[{"type":"direct","tag":"direct"}]'
  local _user_route_rules_json="[]"
  if [[ -x "$(_clash_py)" ]] && [[ -f "$(_clash_dir)/subs.yaml" ]]; then
    _inbounds_json=$(python3 "$(_clash_py)" --base "$(_clash_dir)" \
                       sing-box-inbounds \
                       --tls-cert "$_tls_cert" \
                       --tls-key  "$_tls_key" \
                       --server-name "$_tls_name") || return 1
    # 静态 IP 出口：远端 socks5/anytls outbound + user→outbound 路由规则
    local _ob _rr
    _ob=$(python3 "$(_clash_py)" --base "$(_clash_dir)" sing-box-outbounds 2>/dev/null) \
      && echo "$_ob" | jq -e 'type == "array" and length > 0' >/dev/null 2>&1 \
      && _outbounds_json="$_ob"
    _rr=$(python3 "$(_clash_py)" --base "$(_clash_dir)" sing-box-route-rules 2>/dev/null) \
      && echo "$_rr" | jq -e 'type == "array"' >/dev/null 2>&1 \
      && _user_route_rules_json="$_rr"
  fi
  # sing-box 至少要有一个 inbound 才能起。空时塞一个监听 127.0.0.1 的占位 inbound
  if ! echo "$_inbounds_json" | jq -e 'type == "array" and length > 0' >/dev/null 2>&1; then
    _inbounds_json=$(jq -nc --arg cert "$SINGBOX_DIR/cert.pem" --arg key "$SINGBOX_DIR/key.pem" \
      --arg sni "${VPS_IP}" '[
      {"type":"direct","tag":"placeholder","listen":"127.0.0.1","listen_port":1}
    ]')
  fi
  # 静态 IP 路由规则拼到固定的 sniff / dns hijack 之后，final 仍是 direct
  local _route_rules_json
  _route_rules_json=$(jq -nc --argjson user_rules "$_user_route_rules_json" '
    [{"action":"sniff"},{"protocol":"dns","action":"hijack-dns"}] + $user_rules
  ')
  # 用 jq 拼出完整 config（避免手拼 JSON 出错），再写盘
  # 日志用 warn：info 级别每条连接记一行，日志会涨到 GB 级
  local _cfg_json
  _cfg_json=$(jq -n \
    --argjson inbounds  "$_inbounds_json" \
    --argjson outbounds "$_outbounds_json" \
    --argjson rules     "$_route_rules_json" \
    '{
      log: { level: "warn", timestamp: true, output: "/var/log/sing-box.log" },
      dns: {
        servers: [
          { tag: "cf",  type: "tls", server: "1.1.1.1" },
          { tag: "ali", type: "udp", server: "223.5.5.5" }
        ],
        final: "cf"
      },
      inbounds:  $inbounds,
      outbounds: $outbounds,
      route: {
        default_domain_resolver: "cf",
        rules: $rules,
        final: "direct",
        auto_detect_interface: true
      }
    }')
  printf '%s\n' "$_cfg_json" > "$SINGBOX_DIR/config.json"
  chmod 600 "$SINGBOX_DIR/config.json"

  cat > /etc/systemd/system/sing-box.service <<'UNIT'
[Unit]
Description=sing-box AnyTLS 代理（多订阅独立端口）
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
ExecStart=/usr/local/bin/sing-box run -c /etc/sing-box/config.json
ExecReload=/bin/kill -HUP $MAINPID
Restart=on-failure
RestartSec=10s
LimitNOFILE=1048576
[Install]
WantedBy=multi-user.target
UNIT

  systemctl daemon-reload || return 1
  systemctl enable --now sing-box || return 1
  local _n
  _n=$(echo "$_inbounds_json" | jq 'length' 2>/dev/null || echo "?")
  log "sing-box 已启动（${_n} 个订阅 inbound）"
}

# ═══════════════════════════════════════════════════════════════════
# frp 服务端（分布式，幂等）
# ═══════════════════════════════════════════════════════════════════
activate_frp_server() {
  systemctl daemon-reload && systemctl enable frps && systemctl "$1" frps
}

install_frp_server() {
  [[ "$DEPLOY_MODE" != "distributed" ]] && return 0
  step "安装 frp 穿透服务端"

  if ! command -v frps &>/dev/null; then
    local _ver
    _ver=$(curl -fsSL "https://api.github.com/repos/fatedier/frp/releases/latest" \
      | jq -r '.tag_name' | tr -d 'v') || _ver="0.61.0"
    local _arch
    case $(uname -m) in
      x86_64)  _arch="amd64" ;;
      aarch64) _arch="arm64" ;;
      armv7l)  _arch="arm"   ;;
      *)       err "不支持的架构" ;;
    esac
    local _tb="frp_${_ver}_linux_${_arch}.tar.gz"
    log "下载 frp v${_ver}..."
    wget -qO /tmp/frp.tar.gz \
      "https://github.com/fatedier/frp/releases/download/v${_ver}/${_tb}" \
      || err "frp 下载失败"
    tar -xzf /tmp/frp.tar.gz -C /tmp/ || err "frp 解压失败"
    install -m 755 "/tmp/frp_${_ver}_linux_${_arch}/frps" /usr/local/bin/frps || err "frps 安装失败"
    rm -rf /tmp/frp.tar.gz "/tmp/frp_${_ver}_linux_${_arch}"
  else
    log "frps 已存在，跳过下载"
  fi

  mkdir -p /etc/frp
  cat > /etc/frp/frps.toml <<EOF
# frp 服务端
bindPort = ${FRP_PORT}
[auth]
method = "token"
token = "${FRP_TOKEN}"
[log]
to = "/var/log/frps.log"
level = "info"
maxDays = 3
EOF
  chmod 600 /etc/frp/frps.toml

  cat > /etc/systemd/system/frps.service <<'UNIT'
[Unit]
Description=frp 服务端（AI Stack 分布式穿透）
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
ExecStart=/usr/local/bin/frps -c /etc/frp/frps.toml
Restart=on-failure
RestartSec=5s
LimitNOFILE=1048576
[Install]
WantedBy=multi-user.target
UNIT

  activate_frp_server start || return 1
  log "frps 已启动，监听端口 ${FRP_PORT}"
}

# ═══════════════════════════════════════════════════════════════════
# 防火墙（幂等，不 reset，逐条 allow）
# ═══════════════════════════════════════════════════════════════════
configure_firewall() {
  step "配置 UFW 防火墙"
  ufw default deny incoming  &>/dev/null
  ufw default allow outgoing &>/dev/null

  ufw allow ssh    comment 'SSH'   &>/dev/null
  ufw allow 80/tcp comment 'HTTP'  &>/dev/null
  ufw allow 443/tcp comment 'HTTPS' &>/dev/null
  $INST_SINGBOX && ufw allow "$(_clash_port_range)/tcp" comment 'Clash anytls subs' &>/dev/null

  if [[ "$DEPLOY_MODE" == "distributed" ]]; then
    ufw allow "${FRP_PORT}/tcp" comment 'frp tunnel' &>/dev/null
  fi

  # 无 Caddy 时：服务直接暴露端口，需开放防火墙
  if ! $INST_CADDY; then
    $INST_NEWAPI  && ufw allow 13000/tcp comment 'New-API direct' &>/dev/null
    $INST_WEBUI   && [[ "${LOC_WEBUI:-vps}" == "vps" ]] && ufw allow 13010/tcp comment 'OpenWebUI direct' &>/dev/null
    $INST_LITELLM && [[ "${LOC_LITELLM:-vps}" == "vps" ]] && ufw allow 14000/tcp comment 'LiteLLM direct' &>/dev/null
    $INST_SUB2API && [[ "${LOC_SUB2API:-vps}" == "vps" ]] && ufw allow 13001/tcp comment 'Sub2API direct' &>/dev/null
  fi

  ufw --force enable &>/dev/null
  log "防火墙已更新："
  ufw status | grep -E 'ALLOW|Status' | sed 's/^/  /'
}

# ═══════════════════════════════════════════════════════════════════
# 启动 VPS Docker 服务
# ═══════════════════════════════════════════════════════════════════
start_services() {
  step "拉取镜像并启动服务"
  if ! has_vps_compose_service; then
    info "本次没有 VPS Docker 服务需要启动"
    return 0
  fi
  cd "$BASE_DIR"

  # 验证 compose 文件
  if ! docker compose config -q 2>/dev/null; then
    err "docker-compose.yml 格式错误，请检查 $BASE_DIR/docker-compose.yml"
  fi

  info "即将拉取以下镜像："
  docker compose config --images 2>/dev/null | sed 's/^/    /'

  docker compose pull || err "镜像拉取失败（如在中国大陆，建议配置 Docker 镜像加速）"
  docker compose up -d || err "服务启动失败，查看日志：docker compose -f $BASE_DIR/docker-compose.yml logs"
  log "容器已启动"
}

# ═══════════════════════════════════════════════════════════════════
# 健康检查（等待容器就绪，最多 90s）
# ═══════════════════════════════════════════════════════════════════
health_check() {
  step "健康检查"
  if ! has_vps_compose_service; then
    info "本次没有 VPS Docker 服务，跳过 Docker 健康检查"
    return 0
  fi
  local _timeout=90 _waited=0 _interval=5

  while [[ $_waited -lt $_timeout ]]; do
    local _starting
    _starting=$(docker compose -f "$BASE_DIR/docker-compose.yml" ps \
      --format '{{.Status}}' 2>/dev/null | grep -c 'starting\|health: starting' || true)
    [[ "$_starting" -eq 0 ]] && break
    info "等待 ${_starting} 个容器就绪...（${_waited}s / ${_timeout}s）"
    sleep $_interval
    _waited=$((_waited+_interval))
  done

  echo ""
  docker compose -f "$BASE_DIR/docker-compose.yml" ps \
    --format "table {{.Service}}\t{{.Status}}" 2>/dev/null | sed 's/^/  /' || true

  local _bad
  _bad=$(docker compose -f "$BASE_DIR/docker-compose.yml" ps \
    --format '{{.Service}} {{.Status}}' 2>/dev/null \
    | awk '$2~/unhealthy|Exit/' || true)

  if [[ -n "$_bad" ]]; then
    warn "以下服务异常："
    echo "$_bad" | sed 's/^/    /'
    warn "查看日志：cd $BASE_DIR && docker compose logs <服务名>"
  else
    log "所有 VPS 服务运行正常"
  fi
  _docker_ps_refresh   # 启动改变了容器状态，刷新快照供菜单重绘
}

