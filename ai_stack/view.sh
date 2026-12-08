#!/usr/bin/env bash
# show_secrets / show_db_connection / show_config / 服务管理
# 由 ai_stack/ai-stack-setup.sh 统一 source；不可独立运行。

# ═══════════════════════════════════════════════════════════════════
# 密钥信息查看
# ═══════════════════════════════════════════════════════════════════
show_secrets() {
  print_header "密钥信息"

  echo -e "  ${W}服务密钥${N}"
  if [[ "${INST_NEWAPI:-false}" == "true" ]]; then
    echo "    New-API Token  : ${NEWAPI_TOKEN:-未设置}"
    echo -e "    ${DIM}修改：编辑 ${BASE_DIR}/.env → NEWAPI_TOKEN=新值，然后 docker restart new-api${N}"
    echo ""
  fi
  if [[ "${INST_LITELLM:-false}" == "true" ]]; then
    echo "    LiteLLM Key    : ${LITELLM_KEY:-未设置}"
    echo -e "    ${DIM}修改：编辑 ${BASE_DIR}/.env → LITELLM_KEY=新值，然后 docker restart litellm${N}"
    echo ""
  fi
  if [[ "${INST_DIFY:-false}" == "true" ]]; then
    echo "    Dify Secret    : ${DIFY_SECRET:-未设置}"
    echo -e "    ${DIM}修改：编辑 ${BASE_DIR}/.env → DIFY_SECRET=新值，然后 docker compose up -d dify${N}"
    echo ""
  fi
  if [[ "${INST_KIRO:-false}" == "true" ]]; then
    local _kiro_cfg="${BASE_DIR}/kiro-rs/config/config.json"
    local _kiro_key _kiro_admin
    _kiro_key=$(python3 -c "import json; d=json.load(open('$_kiro_cfg')); print(d.get('apiKey','未设置'))" 2>/dev/null || echo "读取失败")
    _kiro_admin=$(python3 -c "import json; d=json.load(open('$_kiro_cfg')); print(d.get('adminApiKey','未设置'))" 2>/dev/null || echo "读取失败")
    echo -e "  ${W}kiro-rs${N}"
    echo "    API Key        : ${_kiro_key}"
    echo "    Admin Key      : ${_kiro_admin}"
    echo "    内网地址       : http://kiro-rs:8990  （渠道类型：Anthropic）"
    echo -e "    ${DIM}修改 API/Admin Key：编辑 ${_kiro_cfg}，然后 docker restart kiro-rs${N}"
    echo -e "    ${DIM}修改 Token（Kiro账号）：编辑 ${BASE_DIR}/kiro-rs/config/credentials.json → refreshToken，然后 docker restart kiro-rs${N}"
    echo ""
  fi
  if [[ "${INST_9ROUTER:-false}" == "true" ]]; then
    echo -e "  ${W}9router${N}"
    echo "    内网地址       : http://9router:20128"
    echo "    外部端口       : 127.0.0.1:13003"
    echo -e "    ${DIM}Web 管理界面：https://${PREFIX_9ROUTER:-9r}.${DOMAIN:-<域名>}  （添加 provider 在此操作）${N}"
    echo ""
  fi

  if [[ "${INST_SINGBOX:-false}" == "true" ]]; then
    echo -e "  ${W}sing-box AnyTLS${N}"
    echo "    端口段         : ${CLASH_PORT_MIN:-13443}-${CLASH_PORT_MAX:-13458}（每订阅一个）"
    if [[ -x "$(_clash_py)" ]]; then
      python3 "$(_clash_py)" --base "$(_clash_dir)" list --brief 2>/dev/null | sed 's/^/  /'
    else
      echo "    订阅信息       : 见菜单 → Clash 订阅管理 → 查询单条"
    fi
    echo ""
  fi

  if [[ "${DEPLOY_MODE:-}" == "distributed" ]]; then
    echo -e "  ${W}frp 内网穿透${N}"
    echo "    端口           : ${FRP_PORT:-未设置}"
    echo "    Token          : ${FRP_TOKEN:-未设置}"
    echo ""
  fi

  echo -e "  ${DIM}完整配置文件：cat ${BASE_DIR}/.env${N}"
}

# ═══════════════════════════════════════════════════════════════════
# PostgreSQL / Redis 连接配置查看
# ═══════════════════════════════════════════════════════════════════
show_db_connection() {
  print_header "PostgreSQL / Redis 连接配置"

  if [[ "${INST_SUB2API:-false}" == "true" ]]; then
    echo -e "  ${C}┌─ Sub2API → PostgreSQL ────────────────────────────┐${N}"
    echo -e "  ${C}│${N}  主机        ${W}ai-db${N}        Docker 容器名，同网络内自动解析"
    echo -e "  ${C}│${N}  端口        ${W}5432${N}         PostgreSQL 默认端口"
    echo -e "  ${C}│${N}  用户名      ${W}ai${N}           安装脚本创建的用户"
    echo -e "  ${C}│${N}  密码        ${W}见下方${N}       安装时随机生成"
    echo -e "  ${C}│${N}  数据库名称  ${W}sub2api${N}      安装脚本已自动创建"
    echo -e "  ${C}│${N}  SSL 模式    ${W}disable${N}      容器间内网通信，无需加密"
    echo -e "  ${C}│${N}  启用 TLS    ${W}否${N}           同上"
    echo -e "  ${C}│${N}"
    echo -e "  ${C}│${N}  ${DIM}密码保存在 .env 文件中，运行以下命令查看：${N}"
    echo -e "  ${C}│${N}  ${G}grep AI_DB_PASS ${BASE_DIR}/.env${N}"
    echo -e "  ${C}│${N}  ${DIM}状态：已自动配置（config.yaml）${N}"
    echo -e "  ${C}└────────────────────────────────────────────────────┘${N}"
    echo ""

    echo -e "  ${C}┌─ Sub2API → Redis ─────────────────────────────────┐${N}"
    echo -e "  ${C}│${N}  地址        ${W}ai-redis${N}     Docker 容器名，同网络自动解析"
    echo -e "  ${C}│${N}  端口        ${W}6379${N}         Redis 默认端口"
    echo -e "  ${C}│${N}  密码        ${W}留空${N}         容器内网无需密码"
    echo -e "  ${C}│${N}  数据库      ${W}0${N}            默认 DB"
    echo -e "  ${C}│${N}"
    echo -e "  ${C}│${N}  ${DIM}状态：已自动配置（config.yaml）${N}"
    echo -e "  ${C}└────────────────────────────────────────────────────┘${N}"
    echo ""
  fi

  if [[ "${INST_NEWAPI:-false}" == "true" ]]; then
    echo -e "  ${C}┌─ New-API → PostgreSQL ────────────────────────────┐${N}"
    echo -e "  ${C}│${N}  数据库      ${W}newapi${N}       安装脚本已自动创建"
    echo -e "  ${C}│${N}  连接方式    ${W}SQL_DSN${N}      环境变量自动注入"
    echo -e "  ${C}│${N}"
    echo -e "  ${C}│${N}  ${G}状态：已自动配置，无需手动操作${N}"
    echo -e "  ${C}└────────────────────────────────────────────────────┘${N}"
    echo ""
  fi
}

# ═══════════════════════════════════════════════════════════════════
# 配置查询与修改
# ═══════════════════════════════════════════════════════════════════
show_config() {
  while true; do
    print_header "配置查询与修改"

    if [[ ! -f "$BASE_DIR/.env" ]]; then
      warn "未找到 $BASE_DIR/.env，可能尚未安装"
      echo ""
      read -erp "  按回车返回..." _
      return 0
    fi

    source "$BASE_DIR/.env" 2>/dev/null
    detect_installed_services || return 1

    # 用实际检测结果同步 INST_* 变量（.env 可能缺失或过时）
    $SVC_NEWAPI_INSTALLED  && INST_NEWAPI=true
    $SVC_WEBUI_INSTALLED   && INST_WEBUI=true
    $SVC_LITELLM_INSTALLED && INST_LITELLM=true
    $SVC_SUB2API_INSTALLED && INST_SUB2API=true
    $SVC_DIFY_INSTALLED    && INST_DIFY=true
    $SVC_SINGBOX_INSTALLED && INST_SINGBOX=true
    $SVC_CADDY_INSTALLED   && INST_CADDY=true
    $SVC_PGSQL_INSTALLED   && INST_PGSQL=true
    $SVC_REDIS_INSTALLED   && INST_REDIS=true
    # 配置中的旧地址不代表当前主机, 展示本次启动探测到的结果.
    VPS_IP="$PUBLIC_IP"
    show_public_ips
    echo ""

    # 运行状态
    echo -e "  ${W}运行状态${N}"
    show_service_status
    echo ""

    # 访问地址
    local _domain="${DOMAIN:-}"
    local _ip="${VPS_IP:-未知}"
    if [[ -n "$_domain" ]]; then
      echo -e "  ${W}访问地址${N}"
      _show_url_entry() {
        local _name="$1" _prefix="$2" _port="$3" _inst="$4" _exposed="$5"
        if [[ "$_inst" == "true" ]]; then
          if [[ "$_exposed" == "true" ]]; then
            printf "    %-10s → ${C}https://${_prefix}.${_domain}${N}  ${DIM}(${_ip}:${_port})${N}\n" "$_name"
          else
            printf "    %-10s → ${DIM}https://${_prefix}.${_domain}  [已关闭]${N}\n" "$_name"
          fi
        fi
      }
      # 判断 kiro-rs 是否在 Caddyfile 中暴露
      local _kiro_cf="${BASE_DIR}/caddy/Caddyfile"
      local _kiro_exposed=false
      grep -q "^${PREFIX_KIRO:-kiro}\.${_domain}" "$_kiro_cf" 2>/dev/null && _kiro_exposed=true
      _show_url_entry "New-API"   "${PREFIX_NEWAPI}"   "13000" "${INST_NEWAPI:-false}"  "true"
      _show_url_entry "OpenWebUI" "${PREFIX_WEBUI}"    "13010" "${INST_WEBUI:-false}"   "true"
      _show_url_entry "LiteLLM"   "${PREFIX_LITELLM}"  "14000" "${INST_LITELLM:-false}" "true"
      _show_url_entry "Sub2API"   "${PREFIX_SUB2API}"  "13001" "${INST_SUB2API:-false}" "true"
      _show_url_entry "Dify"      "${PREFIX_DIFY}"     "13080" "${INST_DIFY:-false}"    "true"
      _show_url_entry "kiro-rs"   "${PREFIX_KIRO:-kiro}" "13002" "${INST_KIRO:-false}"  "$_kiro_exposed"
      local _9r_exposed=false
      grep -q "^${PREFIX_9ROUTER:-9r}\.${_domain}" "$_kiro_cf" 2>/dev/null && _9r_exposed=true
      _show_url_entry "9router"   "${PREFIX_9ROUTER:-9r}" "13003" "${INST_9ROUTER:-false}" "$_9r_exposed"
      if [[ "${INST_SINGBOX:-false}" == "true" ]]; then
        local _vps_exposed=false
        grep -q "^${PREFIX_VPS:-vps}\.${_domain}" "$_kiro_cf" 2>/dev/null && _vps_exposed=true
        _show_url_entry "Clash订阅" "${PREFIX_VPS:-vps}" "13888" "true" "$_vps_exposed"
      fi
      unset -f _show_url_entry
    elif [[ -n "${VPS_IP:-}" ]]; then
      echo -e "  ${W}访问地址（HTTP 直连）${N}"
      [[ "${INST_NEWAPI:-false}"  == "true" ]] && echo "    New-API   → http://${_ip}:13000"
      [[ "${INST_WEBUI:-false}"   == "true" ]] && echo "    OpenWebUI → http://${_ip}:13010"
      [[ "${INST_LITELLM:-false}" == "true" ]] && echo "    LiteLLM   → http://${_ip}:14000"
      [[ "${INST_SUB2API:-false}" == "true" ]] && echo "    Sub2API   → http://${_ip}:13001"
      [[ "${INST_DIFY:-false}"    == "true" ]] && echo "    Dify      → http://${_ip}:13080"
      [[ "${INST_KIRO:-false}"    == "true" ]] && echo "    kiro-rs   → http://${_ip}:13002"
      [[ "${INST_9ROUTER:-false}" == "true" ]] && echo "    9router   → http://${_ip}:13003"
    fi
    echo ""

    # 内网地址（Docker ai-stack 网络）
    echo -e "  ${W}内网地址${N}  ${DIM}（Docker ai-stack 网络内直连）${N}"
    [[ "${INST_NEWAPI:-false}"  == "true" ]] && echo "    new-api   → http://new-api:3000"
    [[ "${INST_WEBUI:-false}"   == "true" ]] && echo "    openwebui → http://openwebui:3000"
    [[ "${INST_LITELLM:-false}" == "true" ]] && echo "    litellm   → http://litellm:4000"
    [[ "${INST_SUB2API:-false}" == "true" ]] && echo "    sub2api   → http://sub2api:8080"
    [[ "${INST_DIFY:-false}"    == "true" ]] && echo "    dify      → http://dify-nginx:80"
    [[ "${INST_KIRO:-false}"    == "true" ]] && echo "    kiro-rs   → http://kiro-rs:8990"
    [[ "${INST_9ROUTER:-false}" == "true" ]] && echo "    9router   → http://9router:20128"
    [[ "${INST_PGSQL:-false}"   == "true" ]] && echo "    ai-db     → ai-db:5432"
    [[ "${INST_REDIS:-false}"   == "true" ]] && echo "    ai-redis  → ai-redis:6379"
    echo ""

    # 部署信息
    echo -e "  ${W}部署信息${N}"
    echo "    部署模式  : ${DEPLOY_MODE:-allinone}"
    [[ -n "$_domain" ]] && echo "    域名      : ${_domain}"
    [[ -n "${EMAIL:-}" ]] && echo "    LE 邮箱   : ${EMAIL}"
    echo "    配置文件  : ${BASE_DIR}/.env"
    echo ""

    # 菜单项（动态构建）
    local -a _menu_labels=()
    local -a _menu_actions=()
    _menu_labels+=("域名配置")
    _menu_actions+=("domain_cfg")
    _menu_labels+=("查看密钥信息")
    _menu_actions+=("secrets")
    if [[ "${INST_NEWAPI:-false}" == "true" ]]; then
      _menu_labels+=("刷新品牌资源（同步 ai_stack/doc/ 下的 logo 等到 Caddy）")
      _menu_actions+=("brand")
    fi
    if [[ "${INST_SINGBOX:-false}" == "true" ]]; then
      _menu_labels+=("Clash 订阅管理（查询 / 新增 / 编辑 / 删除 / 默认值 / 刷新）")
      _menu_actions+=("clash_sub")
    fi
    if [[ "${INST_PGSQL:-false}" == "true" ]] || [[ "${INST_REDIS:-false}" == "true" ]]; then
      _menu_labels+=("查看 PostgreSQL / Redis 连接配置")
      _menu_actions+=("dbconn")
    fi
    _menu_labels+=("服务管理（启动 / 停止 / 重启 / 操作记录）")
    _menu_actions+=("services")
    local _m_cnt=${#_menu_labels[@]}

    for (( i=0; i<_m_cnt; i++ )); do
      printf "    ${W}[%d]${N} %s\n" "$((i+1))" "${_menu_labels[$i]}"
    done
    echo ""
    echo -e "    ${DIM}[0] 返回主菜单${N}"
    echo ""

    read -erp "  选择：" _input
    [[ -z "$_input" ]] && continue
    [[ "$_input" == "0" ]] && break

    if [[ "$_input" =~ ^[0-9]+$ ]] && [[ $_input -ge 1 ]] && [[ $_input -le $_m_cnt ]]; then
      case "${_menu_actions[$((_input-1))]}" in
        domain_cfg)
          domain_config_menu ;;
        secrets)
          show_secrets
          echo ""
          read -erp "  按回车继续..." _ ;;
        brand)
          refresh_brand_assets
          echo ""
          read -erp "  按回车继续..." _ ;;
        clash_sub)
          refresh_clash_subscription
          echo ""
          read -erp "  按回车继续..." _ ;;
        dbconn)
          show_db_connection
          echo ""
          read -erp "  按回车继续..." _ ;;
        services)
          manage_services ;;
      esac
    fi
  done
}

# ═══════════════════════════════════════════════════════════════════
# 服务管理（启动 / 停止 / 重启）
# ═══════════════════════════════════════════════════════════════════
_service_snapshot() {
  howe_query "服务状态" 32 python3 -B "$_AI_STACK_DIR/service_control.py" --base "$BASE_DIR" snapshot "$@"
}

_service_format() {
  local _source=$1 _actual=$2 _desired=$3 _result=$4 _prefix _label _color=$DIM
  case "$_source" in
    installed)   _prefix="已部署" ;;
    downloaded)  _prefix="已下载" ;;
    not-downloaded) _prefix="镜像未下载" ;;
    absent)      _prefix="未配置/安装" ;;
    *)           _prefix="安装状态未知" ;;
  esac
  case "$_actual" in
    running) _label="运行中"; _color=$G ;;
    stopped) _label="已停止" ;;
    failed) _label="运行失败"; _color=$Y ;;
    missing) _label="尚未启动" ;;
    changing) _label="状态转换中"; _color=$Y ;;
    paused) _label="已暂停"; _color=$Y ;;
    partial) _label="部分容器运行中"; _color=$Y ;;
    unavailable) _label="服务定义不可用"; _color=$Y ;;
    *) _label="运行状态未知"; _color=$Y ;;
  esac
  if [[ "$_result" == pending ]]; then
    _label="$_label（上次操作待核对）"
  elif [[ "$_desired" == running && "$_actual" =~ ^(stopped|failed|missing|partial)$ ]]; then
    _label="异常停止"
    _color="$W$R"
  elif [[ "$_desired" == stopped && "$_actual" =~ ^(stopped|failed|missing)$ ]]; then
    _label="手动停止"
  elif [[ "$_desired" == stopped && "$_actual" == running ]]; then
    _label="运行中（与手动停止记录不一致）"
    _color=$Y
  fi
  printf '%b' "$_prefix · $_color$_label$N"
}

_service_status_page() {
  local _summary=$1 _snapshot _entry _key _name _rest _source _actual _desired _stamp _last _result _actions
  local _running=0 _ready=0 _unknown=0 _unexpected=0
  local -a _entries=("${SVC_REGISTRY_STACK[@]}" "FRPS|FRP 服务端|systemd|frps")
  local -A _names=()
  _snapshot=$(_service_snapshot "${_entries[@]}") || return 1
  for _entry in "${_entries[@]}"; do
    IFS='|' read -r _key _name _rest <<< "$_entry"
    _names[$_key]=$_name
  done
  while IFS='|' read -r _key _source _actual _desired _stamp _last _result _actions; do
    if [[ "$_summary" == true ]]; then
      [[ "$_actual" == running ]] && ((_running += 1))
      [[ "$_source" == installed || "$_source" == downloaded ]] && ((_ready += 1))
      [[ "$_actual" == unknown || "$_source" == unknown ]] && ((_unknown += 1))
      [[ "$_desired" == running && "$_result" != pending && "$_actual" =~ ^(stopped|failed|missing|partial)$ ]] && ((_unexpected += 1))
    else
      printf '    %-15s %s\n' "${_names[$_key]}" "$(_service_format "$_source" "$_actual" "$_desired" "$_result")"
    fi
  done <<< "$_snapshot"
  if [[ "$_summary" == true ]]; then
    printf '  运行中 %d / 已准备 %d，状态未知 %d\n' "$_running" "$_ready" "$_unknown"
    (( _unexpected == 0 )) || printf '  %b异常停止 %d 项，请进入服务管理%b\n' "$W$R" "$_unexpected" "$N"
  fi
}

show_service_status() { _service_status_page false; }

_service_action_label() {
  case "$1" in
    start) printf '启动' ;;
    stop) printf '停止' ;;
    restart) printf '重启' ;;
  esac
}

_service_result_label() {
  case "$1" in
    done) printf '已核验' ;;
    failed) printf '失败' ;;
    pending) printf '待核对' ;;
  esac
}

_service_show_history() {
  local _entry=$1 _records _stamp _action _result _before _after
  _records=$(python3 -B "$_AI_STACK_DIR/service_control.py" --base "$BASE_DIR" history "$_entry") || return 1
  if [[ -z "$_records" ]]; then
    info "尚无通过服务管理执行的操作"
    return 0
  fi
  while IFS='|' read -r _stamp _action _result _before _after; do
    printf '  %s  %s  %s\n' "$_stamp" "$(_service_action_label "$_action")" "$(_service_result_label "$_result")"
  done <<< "$_records"
}

_service_detail() {
  local _entry=$1 _name=$2 _row _key _source _actual _desired _stamp _last _result _options _action _label
  local -a _available _choices _labels
  while true; do
    print_header "$_name 服务管理"
    _row=$(_service_snapshot "$_entry") || return 1
    IFS='|' read -r _key _source _actual _desired _stamp _last _result _options <<< "$_row"
    printf '  %s\n' "$(_service_format "$_source" "$_actual" "$_desired" "$_result")"
    if [[ "$_last" != - ]]; then
      printf '  上次人工操作 %s  %s  %s\n' "$_stamp" "$(_service_action_label "$_last")" "$(_service_result_label "$_result")"
    fi
    IFS=',' read -ra _available <<< "$_options"
    _choices=(); _labels=()
    for _action in "${_available[@]}"; do
      [[ "$_action" == - ]] && continue
      _label=$(_service_action_label "$_action")
      if [[ "$_action" == start && "$_desired" == running && "$_result" != pending && "$_actual" =~ ^(stopped|failed|missing|partial)$ ]]; then
        printf -v _label '%b' "$W$Y启动（恢复异常停止）$N"
      fi
      _choices+=("$_action")
      _labels+=("$_label")
    done
    if [[ "$_key" =~ ^(SINGBOX|CADDY)$ && "$_source" == installed ]]; then
      info "代理相关服务的停止和重启须经独立管理通道与回退流程"
    fi
    _choices+=(history)
    _labels+=("查看操作记录")
    input_choose "$_name 操作" "${_labels[@]}"
    [[ $INPUT_RESULT -eq -1 ]] && return 0
    _action=${_choices[$INPUT_RESULT]}
    if [[ "$_action" == history ]]; then
      _service_show_history "$_entry"
    elif python3 -B "$_AI_STACK_DIR/service_control.py" --base "$BASE_DIR" control "$_action" "$_entry"; then
      log "$_name 已完成$(_service_action_label "$_action")，状态已核验"
    fi
    read -erp "  按回车继续..." _ || return 0
  done
}

manage_services() {
  local _entry _key _name _rest _snapshot _source _actual _desired _stamp _last _result _actions
  local -a _entries=("${SVC_REGISTRY_STACK[@]}" "FRPS|FRP 服务端|systemd|frps") _labels _keys
  local -A _names=() _specs=()
  for _entry in "${_entries[@]}"; do
    IFS='|' read -r _key _name _rest <<< "$_entry"
    _names[$_key]=$_name
    _specs[$_key]=$_entry
  done
  while true; do
    print_header "服务状态与控制"
    _snapshot=$(_service_snapshot "${_entries[@]}") || return 1
    _labels=(); _keys=()
    while IFS='|' read -r _key _source _actual _desired _stamp _last _result _actions; do
      _keys+=("$_key")
      _labels+=("${_names[$_key]}  $(_service_format "$_source" "$_actual" "$_desired" "$_result")")
    done <<< "$_snapshot"
    input_choose "选择服务" "${_labels[@]}"
    [[ $INPUT_RESULT -eq -1 ]] && return 0
    _key=${_keys[$INPUT_RESULT]}
    _service_detail "${_specs[$_key]}" "${_names[$_key]}"
  done
}

# ═══════════════════════════════════════════════════════════════════
# 单服务镜像升级 / 回滚（仅 docker 类型服务）
# ═══════════════════════════════════════════════════════════════════
# 元数据布局（位于 BASE_DIR）：
#   upgrade/history/<svc>.log       每行：<UTC时间戳> <镜像引用> <镜像ID>
#   upgrade/db_backups/<svc>-*.sql.gz   pg_dump 自动备份（依赖 PG 的服务）
# 仅保留最近 5 代 image 记录与 5 份 DB 备份，避免磁盘膨胀。
# ═══════════════════════════════════════════════════════════════════

_UPGRADE_DIR()    { echo "${BASE_DIR}/upgrade"; }
_HISTORY_FILE()   { echo "$(_UPGRADE_DIR)/history/$1.log"; }
_DB_BACKUP_DIR()  { echo "$(_UPGRADE_DIR)/db_backups"; }
_KEEP_GENERATIONS=2

# 服务是否依赖 PostgreSQL（决定是否自动 pg_dump）
# new-api → newapi 库；sub2api → sub2api 库
_svc_pg_db() {
  case "$1" in
    new-api) echo "newapi" ;;
    sub2api) echo "sub2api" ;;
    *) echo "" ;;
  esac
}

_upgrade_scope_matches_service() {
  local _scope="$1" _svc="$2"
  case "$_scope" in
    ai-pg) [[ -n "$(_svc_pg_db "$_svc")" || "$_svc" == "ai-db" ]] ;;
    ai-data)
      case "$_svc" in new-api|sub2api|litellm|openwebui) return 0 ;; *) return 1 ;; esac ;;
    ai-config)
      case "$_svc" in new-api|sub2api|litellm|openwebui|ai-db|ai-redis|dify-nginx|kiro-rs|9router) return 0 ;; *) return 1 ;; esac ;;
    singbox) [[ "$_svc" == "sing-box" ]] ;;
    caddy) [[ "$_svc" == "caddy" ]] ;;
    kiro) [[ "$_svc" == "kiro-rs" ]] ;;
    nrouter) [[ "$_svc" == "9router" ]] ;;
    *) return 1 ;;
  esac
}

_upgrade_backup_scopes_for_services() {
  declare -F backup_conf_get >/dev/null 2>&1 || return 0
  local _csv; _csv=$(backup_conf_get DEFAULT_SCOPES "$BACKUP_DEFAULT_SCOPES_DEFAULT")
  [[ -z "$_csv" ]] && return 0

  local -a _defaults=()
  local _s
  for _s in ${_csv//,/ }; do
    _s="${_s//[[:space:]]/}"
    [[ -n "$_s" ]] && _defaults+=("$_s")
  done

  local -A _seen=()
  local -a _out=()
  local _svc
  for _svc in "$@"; do
    for _s in "${_defaults[@]}"; do
      _upgrade_scope_matches_service "$_s" "$_svc" || continue
      [[ -n "${_seen[$_s]:-}" ]] && continue
      _seen["$_s"]=1
      _out+=("$_s")
    done
  done

  if (( ${#_out[@]} > 0 )); then printf '%s\n' "${_out[@]}"; fi
}

# 取容器当前镜像引用（如 calciumion/new-api:latest）和镜像 ID
_svc_image_ref() {
  docker inspect --format '{{.Config.Image}}' "$1" 2>/dev/null
}
_svc_image_id() {
  docker inspect --format '{{.Image}}' "$1" 2>/dev/null
}

_compose_image_ref() {
  (cd "$BASE_DIR" && docker compose config --format json) | python3 -c \
    'import json,sys; print(json.load(sys.stdin)["services"][sys.argv[1]]["image"])' "$1"
}

_docker_history_references_image() {
  local _want="$1" _f _ts _ref _id
  for _f in "$(_UPGRADE_DIR)"/history/*.log; do
    [[ -f "$_f" ]] || continue
    while read -r _ts _ref _id; do
      [[ "$_id" == "$_want" ]] && return 0
    done < "$_f"
  done
  return 1
}

_prune_docker_image_if_unreferenced() {
  local _id="$1"
  [[ -z "$_id" || "$_id" == "unknown" ]] && return 0
  _docker_history_references_image "$_id" && return 0
  docker image inspect "$_id" >/dev/null 2>&1 || return 0
  docker image rm "$_id" >/dev/null 2>&1 && info "已清理未被回滚历史引用的旧镜像：${_id:0:19}"
  return 0
}

_prune_unreferenced_dangling_images() {
  local _id _full_id
  while read -r _id; do
    [[ -z "$_id" ]] && continue
    _full_id=$(docker image inspect "$_id" --format '{{.Id}}' 2>/dev/null || true)
    _prune_docker_image_if_unreferenced "${_full_id:-$_id}"
  done < <(docker images -f dangling=true --format '{{.ID}}' 2>/dev/null || true)
}

# 记录一代 image 历史；超过保留代数则截断（保留最近 N 行）
_record_image_history() {
  local _svc="$1" _ref="$2" _id="$3" _protected="${4:-}"
  local _f; _f=$(_HISTORY_FILE "$_svc")
  mkdir -p "$(dirname "$_f")"
  printf '%s %s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$_ref" "$_id" >> "$_f"
  local _keep_lines=$_KEEP_GENERATIONS
  if [[ -s "$_f" ]] && (( $(wc -l < "$_f") > _keep_lines )); then
    local -a _old_ids=()
    mapfile -t _old_ids < <(head -n -"$_keep_lines" "$_f" | awk '{print $3}' | sed '/^$/d')
    tail -n "$_keep_lines" "$_f" > "${_f}.tmp" && mv "${_f}.tmp" "$_f"
    local _old_id
    for _old_id in "${_old_ids[@]}"; do
      [[ "$_old_id" == "$_protected" ]] || _prune_docker_image_if_unreferenced "$_old_id"
    done
  fi
}

# 自动 pg_dump（仅依赖 PG 的服务）。返回备份文件路径到全局 LAST_DB_BACKUP，无备份时为空。
LAST_DB_BACKUP=""
_dump_db_if_needed() {
  LAST_DB_BACKUP=""
  local _svc="$1"
  local _db; _db=$(_svc_pg_db "$_svc")
  [[ -z "$_db" ]] && return 0
  docker ps --format '{{.Names}}' 2>/dev/null | grep -Fxq 'ai-db' || {
    warn "ai-db 容器未运行, 无法完成 ${_db} 升级前备份"
    return 1
  }
  local _dir; _dir=$(_DB_BACKUP_DIR)
  mkdir -p "$_dir"
  local _ts; _ts=$(date +%Y%m%d-%H%M%S)
  local _out="${_dir}/${_svc}-${_ts}.sql.gz"
  info "备份 ${_db} → ${_out}"
  if docker exec ai-db pg_dump -U ai "$_db" 2>/dev/null | gzip > "$_out"; then
    if [[ ! -s "$_out" ]]; then
      rm -f "$_out"
      warn "pg_dump 输出为空，已删除空文件"
      return 1
    fi
    LAST_DB_BACKUP="$_out"
    log "DB 备份完成：$(du -h "$_out" | awk '{print $1}')"
    # 清理过旧备份（按 mtime 倒序保留 N 份）
    ls -1t "$_dir"/${_svc}-*.sql.gz 2>/dev/null \
      | tail -n +$((_KEEP_GENERATIONS+1)) | xargs -r rm -f
  else
    rm -f "$_out"
    warn "pg_dump 失败，未生成备份"
    return 1
  fi
}

upgrade_single_service() {
  local _name="$1" _svc="$2"

  # 容器存在性
  if ! docker inspect "$_svc" &>/dev/null; then
    warn "容器 ${_svc} 不存在，无法升级（请先安装）"
    return 1
  fi

  # compose 中是否还存在该 service（防止 compose 文件被覆盖成空）
  if ! (cd "$BASE_DIR" && docker compose config --services 2>/dev/null | grep -Fxq "$_svc"); then
    warn "${BASE_DIR}/docker-compose.yml 中找不到 service '${_svc}'"
    info "可能被覆盖成空文件。请先到主菜单 → 安装 / 重新生成配置 重新生成 compose"
    return 1
  fi

  local _cur_ref _cur_id _desired_ref
  _cur_ref=$(_svc_image_ref "$_svc") || return 1
  _cur_id=$(_svc_image_id "$_svc") || return 1
  _desired_ref=$(_compose_image_ref "$_svc") || return 1

  echo ""
  echo -e "  ${W}升级 ${_name}${N}"
  echo -e "    当前镜像  : ${C}${_cur_ref}${N}"
  echo -e "    镜像 ID   : ${DIM}${_cur_id}${N}"
  local _db; _db=$(_svc_pg_db "$_svc")
  [[ -n "$_db" ]] && echo -e "    数据库    : ${C}${_db}${N}（升级前自动 pg_dump）"
  echo ""
  local _go
  if [[ "${_BATCH_UPGRADE_YES:-}" == "1" ]]; then
    _go=true; echo -e "  ${DIM}（全部升级：自动确认）${N}"
  else
    askyn _go "确认拉取新镜像并重建容器？" "y"
  fi
  $_go || { info "已取消"; return 0; }

  # 3) 拉新镜像
  step "docker compose pull ${_svc}"
  if ! (cd "$BASE_DIR" && docker compose pull "$_svc"); then
    warn "镜像拉取失败"
    [[ -n "$LAST_DB_BACKUP" ]] && \
      echo -e "  ${DIM}DB 备份保留在：${LAST_DB_BACKUP}${N}"
    return 1
  fi

  # 拉完后 ref 仍指向同一个 image ID，说明远端没有更新版本——跳过重建
  local _post_pull_id
  _post_pull_id=$(docker image inspect "$_desired_ref" --format '{{.Id}}') || return 1
  if [[ -n "$_post_pull_id" && "$_post_pull_id" == "$_cur_id" ]]; then
    local _repair_health=false _health
    case "$_svc" in
      9router|kiro-rs)
        _health=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$_svc") || return 1
        if [[ "$_health" == unhealthy ]]; then _repair_health=true; fi
        ;;
    esac
    if ! $_repair_health; then
      info "镜像已是最新（${_cur_id:0:19}），跳过容器重建"
      return 0
    fi
    info "镜像版本未变, 将备份并修复已知健康探针"
  fi

  # 远端确有新镜像后再备份，避免无升级也产生回滚文件和数据备份。
  _upgrade_pre_backup_hook "$_svc" docker || return 1
  if [[ -n "$_db" ]]; then
    _dump_db_if_needed "$_svc" || { warn "数据库备份失败, 已停止升级"; return 1; }
  fi
  _record_image_history "$_svc" "$_cur_ref" "$_cur_id"
  _repair_known_healthcheck "$_svc" || return 1

  # 4) up -d 重建（--no-deps 防止重建依赖容器，例如 ai-db）
  step "docker compose up -d --no-deps ${_svc}"
  if ! (cd "$BASE_DIR" && docker compose up -d --no-deps --pull never --wait --wait-timeout 180 "$_svc"); then
    warn "容器启动失败，准备回滚提示"
    echo ""
    echo -e "  ${R}启动失败${N}，可执行回滚："
    echo -e "    服务管理 → ${_name} → 回滚版本"
    [[ -n "$LAST_DB_BACKUP" ]] && \
      echo -e "    DB 恢复    : gunzip -c ${LAST_DB_BACKUP} | docker exec -i ai-db psql -U ai ${_db}"
    return 1
  fi

  local _new_id
  _new_id=$(_svc_image_id "$_svc")
  echo ""
  echo -e "  ${W}升级完成${N}"
  echo -e "    旧镜像 ID : ${DIM}${_cur_id}${N}"
  echo -e "    新镜像 ID : ${G}${_new_id}${N}"
  [[ -n "$LAST_DB_BACKUP" ]] && \
    echo -e "    DB 备份    : ${C}${LAST_DB_BACKUP}${N}"
  echo ""
  echo -e "  ${W}最近日志${N}"
  docker logs --tail 30 "$_svc" 2>&1 | sed 's/^/    /'
  echo ""
  _prune_unreferenced_dangling_images
  log "${_name} 升级完成"
}

rollback_single_service() {
  local _name="$1" _svc="$2"
  local _f; _f=$(_HISTORY_FILE "$_svc")

  # compose 中是否还存在该 service
  if ! (cd "$BASE_DIR" && docker compose config --services 2>/dev/null | grep -Fxq "$_svc"); then
    warn "${BASE_DIR}/docker-compose.yml 中找不到 service '${_svc}'"
    info "请先到主菜单 → 安装 / 重新生成配置 重新生成 compose"
    return 1
  fi

  if [[ ! -s "$_f" ]]; then
    warn "无历史镜像记录（${_f} 不存在或为空）"
    info "首次回滚需先经历过一次升级。如需手动恢复，参考：docker images | grep ${_svc}"
    return 1
  fi

  echo ""
  echo -e "  ${W}回滚 ${_name}${N}"
  echo -e "    候选历史镜像（最新在下，最多 ${_KEEP_GENERATIONS} 代）："
  echo ""

  local -a _items=()
  while IFS= read -r _line; do
    [[ -z "$_line" ]] && continue
    _items+=("$_line")
  done < "$_f"

  local _cnt=${#_items[@]} _i
  for (( _i=0; _i<_cnt; _i++ )); do
    local _ts _ref _id
    read -r _ts _ref _id <<< "${_items[$_i]}"
    local _exists="${R}本地已删${N}"
    docker image inspect "$_id" &>/dev/null && _exists="${G}本地存在${N}"
    printf "    ${W}[%d]${N}  %s  %-40s  ${DIM}%s${N}  %b\n" \
      "$((_i+1))" "$_ts" "$_ref" "${_id:0:19}" "$_exists"
  done
  echo ""
  echo -e "    ${DIM}[0] 取消${N}"
  echo ""

  local _input
  read -erp "  选择回滚目标：" _input
  [[ "$_input" == "0" || -z "$_input" ]] && { info "已取消"; return 0; }

  if ! [[ "$_input" =~ ^[0-9]+$ ]] || (( _input < 1 || _input > _cnt )); then
    warn "无效编号"
    return 1
  fi

  local _target="${_items[$((_input-1))]}"
  local _ts _ref _id
  read -r _ts _ref _id <<< "$_target"

  if ! docker image inspect "$_id" &>/dev/null; then
    warn "本地已无该镜像（${_id:0:19}）。"
    echo -e "  ${DIM}如能从仓库重新拉取同一 digest，可手动 docker pull ${_ref} 后再试${N}"
    return 1
  fi

  # 取当前 image，作为"回滚的回滚"锚点
  local _cur_ref _cur_id _desired_ref
  _cur_ref=$(_svc_image_ref "$_svc") || return 1
  _cur_id=$(_svc_image_id "$_svc") || return 1
  _desired_ref=$(_compose_image_ref "$_svc") || return 1
  [[ "$_desired_ref" != *@sha256:* ]] || { warn "Compose 使用不可变 digest, 请先明确修改镜像引用再回滚"; return 1; }

  echo ""
  echo -e "  将回滚到：${C}${_ref}${N}  ${DIM}(${_id:0:19})${N}"
  echo -e "  当前镜像：${C}${_cur_ref}${N}  ${DIM}(${_cur_id:0:19})${N}"
  echo ""

  # DB 恢复选项
  local _db; _db=$(_svc_pg_db "$_svc")
  local _restore_db=false
  local _backup=""
  if [[ -n "$_db" ]]; then
    local _dir; _dir=$(_DB_BACKUP_DIR)
    mapfile -t _bks < <(ls -1t "$_dir"/${_svc}-*.sql.gz 2>/dev/null || true)
    if (( ${#_bks[@]} > 0 )); then
      echo -e "  ${W}可用 DB 备份：${N}"
      local _j
      for (( _j=0; _j<${#_bks[@]}; _j++ )); do
        printf "    ${W}[%d]${N}  %s  ${DIM}%s${N}\n" \
          "$((_j+1))" "$(basename "${_bks[$_j]}")" \
          "$(date -r "${_bks[$_j]}" '+%F %T')"
      done
      echo -e "    ${DIM}[0] 不恢复 DB（仅切镜像）${N}"
      echo ""
      local _bin
      read -erp "  选择 DB 备份（默认 0）：" _bin
      _bin=${_bin:-0}
      if [[ "$_bin" =~ ^[0-9]+$ ]] && (( _bin >= 1 && _bin <= ${#_bks[@]} )); then
        _backup="${_bks[$((_bin-1))]}"
        _restore_db=true
      fi
    else
      info "无可用 DB 备份，仅切换镜像"
    fi
  fi

  local _go
  if $_restore_db; then
    warn "将覆盖 ${_db} 数据库内容（先 DROP 再 RESTORE），不可撤销"
    askyn _go "确认执行回滚？" "n"
  else
    askyn _go "确认切换镜像（不动数据库）？" "y"
  fi
  $_go || { info "已取消"; return 0; }

  # 把当前 image 也写一笔到历史，便于"回滚的回滚"
  _record_image_history "$_svc" "$_cur_ref" "$_cur_id" "$_id" || return 1

  # 关键：不动 docker-compose.yml。
  # 用 docker tag 让当前 ref 重新指向旧 image ID。
  # compose up -d --force-recreate 重建容器即可加载到新 ref 指向的镜像。
  # 下次"升级镜像"会执行 docker compose pull，自然把 ref 拉回最新。
  if ! docker tag "$_id" "$_desired_ref"; then
    warn "docker tag 失败"
    return 1
  fi

  if $_restore_db; then
    gzip -t "$_backup" || { warn "数据库备份损坏, 已停止回滚"; return 1; }
    (cd "$BASE_DIR" && docker compose stop "$_svc") || return 1
    _bk_pg_recreate "$_db" || return 1
    gunzip -c "$_backup" | docker exec -i ai-db psql -U ai -d "$_db" -v ON_ERROR_STOP=1 || {
      warn "数据库恢复失败, 业务保持停止, 请排查后重试"
      return 1
    }
  fi
  if ! (cd "$BASE_DIR" && docker compose up -d --no-deps --pull never --force-recreate --wait --wait-timeout 60 "$_svc"); then
    warn "回滚后服务未通过健康检查"
    return 1
  fi

  echo ""
  log "${_name} 已回滚到 ${_ref}（${_id:0:19}）"
  echo -e "  ${DIM}本地 ref ${_desired_ref} 已重指向旧 image；下次执行升级会重新 pull 拉回最新版${N}"
  echo ""
  echo -e "  ${W}最近日志${N}"
  docker logs --tail 30 "$_svc" 2>&1 | sed 's/^/    /'
}

# ═══════════════════════════════════════════════════════════════════
# 顶层菜单：升级 / 回滚单服务
# 列出已安装的 docker 类服务，选服务 → 选升级或回滚
# ═══════════════════════════════════════════════════════════════════
# ═══════════════════════════════════════════════════════════════════
# 顶层菜单：升级 / 回滚单服务（程序版本）
#
# 注意：本菜单只管"程序版本"——容器镜像 / 二进制版本的升级和回滚。
#       数据 / 配置文件的备份恢复在主菜单的「备份 / 恢复」中。
# ═══════════════════════════════════════════════════════════════════

# ── 更新结果缓存 ─────────────────────────────────────────────────
# 缓存目录与 TTL：
#   /tmp/howe-upd-cache/<key>     单服务一行：<key>|<name>|<cur>|<new>|<state>
#   /tmp/howe-upd-cache/.ts       最近一次完整刷新的时间戳（秒）
# 默认 TTL 600 秒（10 分钟），同会话进入菜单时不重复跑网络查询。
_UPDATE_CACHE_DIR="/tmp/howe-upd-cache"
_UPDATE_CACHE_TTL=600

_update_cache_ts_file() { echo "${_UPDATE_CACHE_DIR}/.ts"; }

_update_cache_valid() {
  local _ts_file; _ts_file=$(_update_cache_ts_file)
  [[ -s "$_ts_file" ]] || return 1
  local _ts _now
  _ts=$(cat "$_ts_file" 2>/dev/null) || return 1
  [[ "$_ts" =~ ^[0-9]+$ ]] || return 1
  _now=$(date +%s)
  (( _now - _ts < _UPDATE_CACHE_TTL ))
}

_update_cache_get() {
  local _key=$1 _f="${_UPDATE_CACHE_DIR}/${_key}"
  [[ -s "$_f" ]] || return 1
  local _ck _cn _cur _new _state
  IFS='|' read -r _ck _cn _cur _new _state < "$_f"
  echo "${_cur}|${_new}|${_state}"
}

_update_cache_invalidate() {
  rm -f "$(_update_cache_ts_file)" 2>/dev/null
}

# 后台并发刷新缓存：把所有已安装服务的检查结果写入 _UPDATE_CACHE_DIR
# 网络全部失败时不写时间戳，避免假"已检查"卡住 TTL。
_update_cache_refresh() {
  mkdir -p "$_UPDATE_CACHE_DIR" 2>/dev/null || return 1

  local -a _SVCS=()
  local _entry _key _name _type _target _var
  for _entry in "${SVC_REGISTRY_STACK[@]:-}"; do
    [[ -z "$_entry" ]] && continue
    IFS='|' read -r _key _name _type _target <<< "$_entry"
    [[ "$_type" != "docker" && "$_type" != "systemd" ]] && continue
    _var="SVC_${_key}_INSTALLED"
    [[ "${!_var:-}" == "true" ]] && _SVCS+=("${_key}|${_name}|${_type}|${_target}")
  done

  [[ ${#_SVCS[@]} -eq 0 ]] && return 0

  local _i
  for (( _i=0; _i<${#_SVCS[@]}; _i++ )); do
    IFS='|' read -r _key _name _type _target <<< "${_SVCS[$_i]}"
    # 包一层子 shell + 失败兜底，确保哪怕命令异常也写出"检查失败"行
    (
      _check_one_update "$_key" "$_name" "$_type" "$_target" "${_UPDATE_CACHE_DIR}/${_key}" 2>/dev/null \
        || echo "${_key}|${_name}|-|检查失败|?" > "${_UPDATE_CACHE_DIR}/${_key}"
      [[ -s "${_UPDATE_CACHE_DIR}/${_key}" ]] \
        || echo "${_key}|${_name}|-|检查失败|?" > "${_UPDATE_CACHE_DIR}/${_key}"
    ) &
  done
  wait

  # 是否至少有一项检查成功（state 为 ✓ 或 ↑）
  local _ok=0 _f _ck _cn _ccur _cnew _cstate
  for (( _i=0; _i<${#_SVCS[@]}; _i++ )); do
    IFS='|' read -r _key _ _ _ <<< "${_SVCS[$_i]}"
    _f="${_UPDATE_CACHE_DIR}/${_key}"
    [[ -s "$_f" ]] || continue
    IFS='|' read -r _ck _cn _ccur _cnew _cstate < "$_f"
    if [[ "$_cstate" == "✓" || "$_cstate" == "↑" ]]; then
      _ok=1
      break
    fi
  done

  if (( _ok )); then
    date +%s > "$(_update_cache_ts_file)"
  else
    # 全部失败：不写时间戳，下次进菜单会自动重试（避免假"已检查"）
    _update_cache_invalidate
  fi
  return 0
}

# ── 批量检查更新 ─────────────────────────────────────────────────
# 并发查询每个已安装服务的当前版本与上游最新版本，输出对比表。
# docker 服务用 buildx imagetools 拿 registry digest 与本地 RepoDigests 比对；
# systemd 服务用各自的 latest_ver 函数。
_check_one_update() {
  local _key=$1 _name=$2 _type=$3 _svc=$4 _out=$5
  local _cur="-" _new="-" _state="?"

  if [[ "$_type" == "docker" ]]; then
    # 镜像引用（带 tag）
    local _ref _image_id _local_digest _remote_digest
    _ref=$(_svc_image_ref "$_svc" 2>/dev/null) || return 1
    [[ -z "$_ref" ]] && { echo "${_key}|${_name}|未运行|-|-" > "$_out"; return; }

    # 标签可能已被 pull 更新, 检查实际容器使用的不可变 image ID.
    _image_id=$(_svc_image_id "$_svc") || return 1
    _local_digest=$(docker image inspect "$_image_id" --format '{{if .RepoDigests}}{{(index .RepoDigests 0)}}{{end}}' 2>/dev/null | sed 's/.*@//') || return 1
    # 上游 manifest digest（imagetools 返回 list digest，与 RepoDigests 同源）
    _remote_digest=$(timeout 10 docker buildx imagetools inspect "$_ref" --format '{{.Manifest.Digest}}' 2>/dev/null) || _remote_digest=""

    _cur=$_ref
    if [[ -z "$_remote_digest" ]]; then
      _new="检查失败"
      _state="?"
    elif [[ -z "$_local_digest" ]]; then
      _new="$_remote_digest"
      _state="?"
    elif [[ "$_local_digest" == "$_remote_digest" ]]; then
      _new="${_remote_digest:0:19}…"
      _state="✓"
    else
      _new="${_remote_digest:0:19}…"
      _state="↑"
    fi
  else
    case "$_svc" in
      sing-box)
        _cur=$(_singbox_cur_ver 2>/dev/null)
        _new=$(timeout 10 bash -c '
          curl -fsSL --max-time 8 "https://api.github.com/repos/SagerNet/sing-box/releases/latest" 2>/dev/null \
            | jq -r ".tag_name" 2>/dev/null | tr -d "v"
        ')
        ;;
      caddy)
        _cur=$(caddy version 2>/dev/null | head -1 | awk '{print $1}' | tr -d 'v')
        _new=$(timeout 10 bash -c '
          curl -fsSL --max-time 8 "https://api.github.com/repos/caddyserver/caddy/releases/latest" 2>/dev/null \
            | jq -r ".tag_name" 2>/dev/null | tr -d "v"
        ')
        ;;
    esac
    [[ -z "$_cur" ]] && _cur="-"
    # 把 jq 在 API 失败时返回的 "null" / 非数字字符串当作失败
    if [[ -z "$_new" || "$_new" == "null" || ! "$_new" =~ ^[0-9] ]]; then
      _state="?"; _new="检查失败"
    elif [[ "$_cur" == "-" ]]; then
      # 拿到了上游版本但本地未安装/读不到 → 不要显示为"可升级"
      _state="?"
    elif [[ "$_cur" == "$_new" ]]; then
      _state="✓"
    else
      _state="↑"
    fi
  fi

  echo "${_key}|${_name}|${_cur}|${_new}|${_state}" > "$_out"
}

check_all_updates() {
  # 第一个参数：force=1 强制刷新缓存（[c] 入口默认强制刷新）
  local _force=${1:-1}
  print_header "检查所有服务更新"
  if [[ ! -f "$BASE_DIR/.env" ]]; then
    warn "未找到配置文件，可能尚未安装"
    echo ""; read -erp "  按回车返回..." _; return 0
  fi
  source "$BASE_DIR/.env" 2>/dev/null
  detect_installed_services || return 1

  local -a _SVCS=()
  local _entry _key _name _type _target _var
  for _entry in "${SVC_REGISTRY_STACK[@]}"; do
    IFS='|' read -r _key _name _type _target <<< "$_entry"
    [[ "$_type" != "docker" && "$_type" != "systemd" ]] && continue
    _var="SVC_${_key}_INSTALLED"
    [[ "${!_var}" == "true" ]] && _SVCS+=("${_key}|${_name}|${_type}|${_target}")
  done

  if [[ ${#_SVCS[@]} -eq 0 ]]; then
    warn "未检测到已安装的服务"
    echo ""; read -erp "  按回车返回..." _; return 0
  fi

  if [[ "$_force" == "1" ]] || ! _update_cache_valid; then
    echo -e "  ${DIM}并发查询中（最多约 15 秒）...${N}"
    echo ""
    _update_cache_refresh
  else
    local _ts; _ts=$(cat "$(_update_cache_ts_file)" 2>/dev/null)
    local _age=$(( $(date +%s) - _ts ))
    echo -e "  ${DIM}使用 ${_age} 秒前的检查结果（按 r 强制刷新）${N}"
    echo ""
  fi

  # 输出汇总
  printf "  ${W}%-12s %-40s %-22s %s${N}\n" "服务" "当前" "最新" "状态"
  echo -e "  ${DIM}─────────────────────────────────────────────────────────────────────────${N}"
  local _n_upgrade=0 _n_unknown=0 _i
  for (( _i=0; _i<${#_SVCS[@]}; _i++ )); do
    IFS='|' read -r _key _name _type _target <<< "${_SVCS[$_i]}"
    local _f="${_UPDATE_CACHE_DIR}/${_key}"
    if [[ ! -s "$_f" ]]; then
      _n_unknown=$((_n_unknown+1))
      printf '  %-12s %s\n' "$_name" '检查结果缺失'
      continue
    fi
    local _ck _cn _cur _new _state
    IFS='|' read -r _ck _cn _cur _new _state < "$_f"
    local _color
    case "$_state" in
      "↑") _color=$Y; _n_upgrade=$((_n_upgrade+1)) ;;
      "✓") _color=$G ;;
      *)   _color=$DIM; _n_unknown=$((_n_unknown+1)) ;;
    esac
    printf "  %-12s %-40s %-22s ${_color}%s${N}\n" "$_name" "${_cur:0:38}" "${_new:0:20}" "$_state"
  done
  echo ""
  echo -e "  ${DIM}状态：${G}✓${N}${DIM} 已最新   ${Y}↑${N}${DIM} 可升级   ${DIM}? 检查失败${N}"
  echo ""
  if (( _n_upgrade > 0 )); then
    echo -e "  ${Y}有 ${_n_upgrade} 个服务可升级${N}，可在下方菜单选择对应服务进行升级"
  elif (( _n_unknown == 0 )); then
    echo -e "  ${G}全部已是最新${N}"
  fi
  if (( _n_unknown > 0 )); then
    warn "${_n_unknown} 个服务未能确认版本, 不能判定全部已是最新"
  fi
  echo ""
  read -erp "  按回车返回（输入 r 强制刷新）：" _ans
  if [[ "${_ans,,}" == "r" ]]; then
    _update_cache_invalidate
    check_all_updates 1
  fi
}

# ═══════════════════════════════════════════════════════════════════
# 全部升级：把所有「可升级（↑）」的已安装服务依次升级
# - 仅升级缓存状态为 ↑ 的服务；? / ✓ 跳过
# - 升级前自动备份在此集中做一次（受 AUTO_BEFORE_UPGRADE 控制），
#   之后逐个服务通过 _BATCH_UPGRADE_BACKUP_DONE 跳过重复备份
# - 各服务升级确认通过 _BATCH_UPGRADE_YES 自动应答
# 参数：传入 "key|name|type|target" 形式的服务数组
# ═══════════════════════════════════════════════════════════════════
upgrade_all_services() {
  local -a _SVCS=("$@")

  # 筛出缓存里状态为 ↑ 的服务
  local -a _TODO=()
  local _e _key _name _type _svc
  for _e in "${_SVCS[@]}"; do
    IFS='|' read -r _key _name _type _svc <<< "$_e"
    local _cf="${_UPDATE_CACHE_DIR}/${_key}"
    [[ -s "$_cf" ]] || continue
    local _ck _cn _ccur _cnew _cstate
    IFS='|' read -r _ck _cn _ccur _cnew _cstate < "$_cf"
    [[ "$_cstate" == "↑" ]] && _TODO+=("$_e")
  done

  print_header "全部升级（程序版本）"
  if [[ ${#_TODO[@]} -eq 0 ]]; then
    echo -e "  ${G}没有检测到可升级的服务${N}"
    echo -e "  ${DIM}如缓存过期或网络刚恢复，可先按 [r] 重新检查更新${N}"
    echo ""
    read -erp "  按回车返回..." _
    return 0
  fi

  echo -e "  ${Y}以下 ${#_TODO[@]} 个服务将被升级：${N}"
  echo ""
  for _e in "${_TODO[@]}"; do
    IFS='|' read -r _key _name _type _svc <<< "$_e"
    local _cf="${_UPDATE_CACHE_DIR}/${_key}"
    local _ck _cn _ccur _cnew _cstate
    IFS='|' read -r _ck _cn _ccur _cnew _cstate < "$_cf"
    printf "    ${W}•${N} %-12s  ${Y}→ %s${N}\n" "$_name" "${_cnew:0:40}"
  done
  echo ""

  local _go
  askyn _go "确认依次升级以上全部服务？（每个服务升级时不再单独确认）" "n"
  $_go || { info "已取消"; echo ""; read -erp "  按回车返回..." _; return 0; }

  # 集中做一次升级前自动备份（若开启），之后各服务跳过重复备份
  export _BATCH_UPGRADE_BACKUP_DONE=0
  if declare -F backup_conf_get >/dev/null 2>&1; then
    local _ab; _ab=$(backup_conf_get AUTO_BEFORE_UPGRADE "$BACKUP_AUTO_BEFORE_UPGRADE_DEFAULT")
    if [[ "$_ab" == "true" ]]; then
      local -a _targets=()
      for _e in "${_TODO[@]}"; do
        IFS='|' read -r _key _name _type _svc <<< "$_e"
        _targets+=("$_svc")
      done
      local -a _scopes=()
      mapfile -t _scopes < <(_upgrade_backup_scopes_for_services "${_targets[@]}")
      if (( ${#_scopes[@]} > 0 )); then
        echo ""
        info "全部升级前自动备份：${_scopes[*]}"
        local _dir
        if _dir=$(backup_create "全部升级前自动备份" "${_scopes[@]}") && \
           python3 "$BACKUP_LIB_DIR/backup_archive.py" verify "$_dir" --complete; then
          log "已备份 → $(basename "$_dir")"
          local _keep; _keep=$(backup_conf_get KEEP "$BACKUP_KEEP_DEFAULT")
          backup_apply_retention "$_keep" >/dev/null 2>&1
          _BATCH_UPGRADE_BACKUP_DONE=1
        else
          warn "集中备份失败或不完整, 已停止全部升级"
          unset _BATCH_UPGRADE_BACKUP_DONE
          return 1
        fi
      else
        info "默认备份范围中没有匹配本次待升级服务的项目，跳过集中备份"
      fi
    fi
  fi

  export _BATCH_UPGRADE_YES=1

  local _total=${#_TODO[@]} _idx=0 _ok=0 _fail=0
  local -a _failed=()
  for _e in "${_TODO[@]}"; do
    IFS='|' read -r _key _name _type _svc <<< "$_e"
    _idx=$((_idx+1))
    echo ""
    echo -e "${W}${C}  ── [${_idx}/${_total}] 升级 ${_name} ───────────────────────────${N}"
    if [[ "$_type" == "docker" ]]; then
      if upgrade_single_service "$_name" "$_svc"; then _ok=$((_ok+1)); else _fail=$((_fail+1)); _failed+=("$_name"); fi
    else
      if upgrade_systemd_service "$_name" "$_svc"; then _ok=$((_ok+1)); else _fail=$((_fail+1)); _failed+=("$_name"); fi
    fi
    # 升级后让该服务缓存失效
    rm -f "${_UPDATE_CACHE_DIR}/${_key}" 2>/dev/null
  done

  unset _BATCH_UPGRADE_YES _BATCH_UPGRADE_BACKUP_DONE
  _update_cache_invalidate

  echo ""
  echo -e "${W}  ── 全部升级完成 ──────────────────────────────${N}"
  echo -e "    ${G}成功 ${_ok}${N}   ${R}失败 ${_fail}${N}   共 ${_total}"
  if (( _fail > 0 )); then
    echo -e "    ${R}失败服务：${_failed[*]}${N}"
    echo -e "    ${DIM}可进入对应服务单独重试，或执行回滚${N}"
  fi
  echo ""
  read -erp "  按回车返回..." _
  (( _fail == 0 ))
}

upgrade_rollback_menu() {
  while true; do
    print_header "升级 / 回滚单服务（程序版本）"
    echo -e "  ${DIM}本菜单管理容器镜像 / 二进制版本。数据与配置的备份恢复见主菜单「备份 / 恢复」${N}"
    echo ""

    if [[ ! -f "$BASE_DIR/.env" ]]; then
      warn "未找到配置文件，可能尚未安装"
      echo ""
      read -erp "  按回车返回..." _
      return 0
    fi

    source "$BASE_DIR/.env" 2>/dev/null
    detect_installed_services || return 1

    # 列出所有已安装服务（docker + systemd）
    # docker 类：走 upgrade_single_service / rollback_single_service
    # systemd 类：走 upgrade_systemd_service / rollback_systemd_service
    local -a _SVCS=()
    for _entry in "${SVC_REGISTRY_STACK[@]}"; do
      IFS='|' read -r _key _name _type _target <<< "$_entry"
      [[ "$_type" != "docker" && "$_type" != "systemd" ]] && continue
      local _var="SVC_${_key}_INSTALLED"
      [[ "${!_var}" == "true" ]] && _SVCS+=("${_key}|${_name}|${_type}|${_target}")
    done

    if [[ ${#_SVCS[@]} -eq 0 ]]; then
      warn "未检测到已安装的服务"
      echo ""
      read -erp "  按回车返回..." _
      return 0
    fi

    # 进入菜单仅查询本机; 上游版本由用户按 [r] 显式刷新.
    local _cache_age_hint=""
    if _update_cache_valid; then
      local _ts; _ts=$(cat "$(_update_cache_ts_file)" 2>/dev/null)
      local _age=$(( $(date +%s) - _ts ))
      _cache_age_hint="  ${DIM}（版本检查 ${_age} 秒前 · [r] 强制刷新）${N}"
    else
      _cache_age_hint="  ${Y}（尚无有效版本检查 · [r] 查询上游）${N}"
    fi

    local _scnt=${#_SVCS[@]} _i
    echo -e "  ${DIM}选择要升级或回滚的服务${N}${_cache_age_hint}"
    echo ""
    local _n_upgrade=0
    for (( _i=0; _i<_scnt; _i++ )); do
      local _key _name _type _svc
      IFS='|' read -r _key _name _type _svc <<< "${_SVCS[$_i]}"
      local _ver="${DIM}（未运行）${N}"
      if [[ "$_type" == "docker" ]]; then
        if docker inspect "$_svc" &>/dev/null; then
          local _r; _r=$(_svc_image_ref "$_svc")
          [[ -n "$_r" ]] && _ver="${C}${_r}${N}"
        fi
      else
        # systemd：取版本号
        case "$_svc" in
          sing-box)
            command -v sing-box &>/dev/null && \
              _ver="${C}sing-box $(sing-box version 2>/dev/null | awk 'NR==1{print $NF;exit}')${N}"
            ;;
          caddy)
            command -v caddy &>/dev/null && \
              _ver="${C}$(caddy version 2>/dev/null | head -1 | awk '{print $1}')${N}"
            ;;
        esac
      fi

      # 从缓存读取最新版本与状态，拼成「最新版本」标签
      local _latest_label=""
      local _cf="${_UPDATE_CACHE_DIR}/${_key}"
      if [[ -s "$_cf" ]]; then
        local _ck _cn _ccur _cnew _cstate
        IFS='|' read -r _ck _cn _ccur _cnew _cstate < "$_cf"
        case "$_cstate" in
          "↑") _latest_label="  ${Y}↑ 可升级 → ${_cnew:0:32}${N}"; _n_upgrade=$((_n_upgrade+1)) ;;
          "✓") _latest_label="  ${G}✓ 已是最新${N}" ;;
          *)   _latest_label="  ${DIM}? 检查失败${N}" ;;
        esac
      else
        _latest_label="  ${DIM}? 网络不可用${N}"
      fi

      local _desc; _desc=$(svc_desc_by_key "$_key")
      printf "    ${W}[%d]${N}  %-12s  %b%b\n" "$((_i+1))" "$_name" "$_ver" "$_latest_label"
      [[ -n "$_desc" ]] && printf "         ${DIM}%s${N}\n" "$_desc"
    done
    echo ""
    if (( _n_upgrade > 0 )); then
      echo -e "  ${Y}有 ${_n_upgrade} 个服务可升级${N}"
      echo ""
      echo -e "    ${W}[a]${N}  ${Y}全部升级（升级以上 ${_n_upgrade} 个可升级服务）${N}"
    fi
    echo -e "    ${W}[c]${N}  ${DIM}查看更新检查详情${N}"
    echo -e "    ${W}[r]${N}  ${DIM}重新检查所有服务更新${N}"
    echo -e "    ${DIM}[0] 返回上级菜单${N}"
    echo ""

    local _input
    read -erp "  选择服务：" _input
    [[ "$_input" == "0" || -z "$_input" ]] && break
    if [[ "${_input,,}" == "c" ]]; then
      # 复用现有详情页（默认强制刷新一次，与原行为一致）
      check_all_updates 1
      continue
    fi
    if [[ "${_input,,}" == "r" ]]; then
      _update_cache_invalidate
      _need_initial_check=1
      continue
    fi
    if [[ "${_input,,}" == "a" ]]; then
      upgrade_all_services "${_SVCS[@]}"
      _need_initial_check=1
      continue
    fi

    if ! [[ "$_input" =~ ^[0-9]+$ ]] || (( _input < 1 || _input > _scnt )); then
      warn "无效编号"
      sleep 1
      continue
    fi

    local _idx=$((_input - 1))
    local _key _name _type _svc
    IFS='|' read -r _key _name _type _svc <<< "${_SVCS[$_idx]}"

    while true; do
      clear
      echo -e "${W}${C}  ── ${_name} ─────────────────────────────────────${N}"
      echo ""
      if [[ "$_type" == "docker" ]]; then
        if docker inspect "$_svc" &>/dev/null; then
          echo -e "  当前镜像：${C}$(_svc_image_ref "$_svc")${N}"
          echo -e "  镜像 ID  ：${DIM}$(_svc_image_id "$_svc")${N}"
        else
          echo -e "  ${Y}容器不存在${N}"
        fi
      else
        # systemd
        case "$_svc" in
          sing-box)
            local _v; _v=$(sing-box version 2>/dev/null | awk 'NR==1{print $NF;exit}')
            [[ -n "$_v" ]] && echo -e "  当前版本：${C}sing-box ${_v}${N}" || echo -e "  ${Y}sing-box 未安装${N}"
            ;;
          caddy)
            local _v; _v=$(caddy version 2>/dev/null | head -1)
            [[ -n "$_v" ]] && echo -e "  当前版本：${C}${_v}${N}" || echo -e "  ${Y}caddy 未安装${N}"
            ;;
        esac
      fi

      local _hist; _hist=$(_HISTORY_FILE "$_svc")
      if [[ -s "$_hist" ]]; then
        echo -e "  历史代数：${G}$(wc -l < "$_hist")${N} 代可回滚"
      else
        echo -e "  历史代数：${DIM}0（升级一次后即可回滚）${N}"
      fi

      # 从缓存读取最新版本/状态
      local _cf="${_UPDATE_CACHE_DIR}/${_key}"
      if [[ -s "$_cf" ]]; then
        local _ck _cn _ccur _cnew _cstate
        IFS='|' read -r _ck _cn _ccur _cnew _cstate < "$_cf"
        case "$_cstate" in
          "↑") echo -e "  最新版本：${Y}${_cnew}${N}  ${Y}↑ 可升级${N}" ;;
          "✓") echo -e "  最新版本：${G}${_cnew}${N}  ${G}✓ 已是最新${N}" ;;
          *)   echo -e "  最新版本：${DIM}检查失败${N}" ;;
        esac
      fi
      echo ""

      if [[ "$_type" == "docker" ]]; then
        input_choose "${_name} 操作" "升级镜像" "回滚版本"
      else
        input_choose "${_name} 操作" "升级版本" "回滚版本"
      fi
      [[ $INPUT_RESULT -eq -1 ]] && break

      echo ""
      case $INPUT_RESULT in
        0)
          if [[ "$_type" == "docker" ]]; then
            upgrade_single_service "$_name" "$_svc" || true
          else
            upgrade_systemd_service "$_name" "$_svc" || true
          fi
          # 升级后让缓存失效，回到菜单时自动重新检查
          _update_cache_invalidate
          rm -f "${_UPDATE_CACHE_DIR}/${_key}" 2>/dev/null
          _need_initial_check=1
          ;;
        1)
          if [[ "$_type" == "docker" ]]; then
            rollback_single_service "$_name" "$_svc" || true
          else
            rollback_systemd_service "$_name" "$_svc" || true
          fi
          _update_cache_invalidate
          rm -f "${_UPDATE_CACHE_DIR}/${_key}" 2>/dev/null
          _need_initial_check=1
          ;;
      esac
      break_end
    done
  done
}

# ═══════════════════════════════════════════════════════════════════
# systemd 类服务升级 / 回滚（sing-box / caddy）
# 元数据布局：
#   upgrade/history/<svc>.log     每行：<UTC时间> <旧版本> <备份引用>
#     - sing-box：备份引用 = 备份二进制路径
#     - caddy：备份引用 = apt 版本号字符串
#   upgrade/bin/sing-box-<ver>-<时间戳>   旧 sing-box 二进制
# ═══════════════════════════════════════════════════════════════════

_BIN_BACKUP_DIR() { echo "$(_UPGRADE_DIR)/bin"; }

_singbox_cur_ver() {
  command -v sing-box &>/dev/null || return 1
  # sing-box 输出："sing-box version 1.13.12" → 取第 3 字段
  sing-box version 2>/dev/null | awk 'NR==1{print $NF;exit}'
}
_singbox_latest_ver() {
  curl -fsSL --max-time 8 "https://api.github.com/repos/SagerNet/sing-box/releases/latest" 2>/dev/null \
    | jq -r '.tag_name' 2>/dev/null | tr -d 'v'
}
_caddy_cur_ver() {
  command -v caddy &>/dev/null || return 1
  caddy version 2>/dev/null | head -1 | awk '{print $1}'
}

upgrade_systemd_service() {
  local _name="$1" _svc="$2"
  case "$_svc" in
    sing-box) _upgrade_singbox "$_name" ;;
    caddy)    _upgrade_caddy "$_name" ;;
    *) warn "未知 systemd 服务：${_svc}"; return 1 ;;
  esac
}

# 升级前自动备份 hook
# 备份范围统一读 DEFAULT_SCOPES（与设置页「默认备份范围」一致）
# 在「全部升级」批量场景下，由调用方先做一次集中备份并设置 _BATCH_UPGRADE_BACKUP_DONE=1，
# 这里直接跳过逐个服务的重复备份。
_upgrade_pre_backup_hook() {
  local _svc=$1 _type=$2
  declare -F backup_conf_get >/dev/null 2>&1 || return 0
  local _enabled; _enabled=$(backup_conf_get AUTO_BEFORE_UPGRADE "$BACKUP_AUTO_BEFORE_UPGRADE_DEFAULT")
  [[ "$_enabled" != "true" ]] && return 0

  if [[ "${_BATCH_UPGRADE_BACKUP_DONE:-}" == "1" ]]; then
    echo ""
    info "升级前自动备份：已在「全部升级」入口集中完成，跳过 ${_svc}"
    return 0
  fi

  local -a _scopes=()
  mapfile -t _scopes < <(_upgrade_backup_scopes_for_services "$_svc")
  if (( ${#_scopes[@]} == 0 )); then
    info "默认备份范围中没有匹配 ${_svc} 的项目，跳过升级前自动备份"
    return 0
  fi

  echo ""
  info "升级前自动备份：${_scopes[*]} （服务：$_svc）"
  local _dir
  _dir=$(backup_create "升级前自动备份：${_svc}" "${_scopes[@]}") || return 1
  if python3 "$BACKUP_LIB_DIR/backup_archive.py" verify "$_dir" --complete; then
    log "已备份 → $(basename "$_dir")"
    local _keep; _keep=$(backup_conf_get KEEP "$BACKUP_KEEP_DEFAULT")
    backup_apply_retention "$_keep" >/dev/null 2>&1
  else
    warn "自动备份不完整, 已停止升级"
    return 1
  fi
}

rollback_systemd_service() {
  local _name="$1" _svc="$2"
  case "$_svc" in
    sing-box) _rollback_singbox "$_name" ;;
    caddy)    _rollback_caddy "$_name" ;;
    *) warn "未知 systemd 服务：${_svc}"; return 1 ;;
  esac
}

# ───────────────── sing-box ─────────────────
_upgrade_singbox() {
  local _name="$1"
  local _cur _latest _arch
  _cur=$(_singbox_cur_ver) || { warn "sing-box 未安装"; return 1; }

  echo ""
  echo -e "  ${W}升级 ${_name}${N}"
  echo -e "    当前版本  : ${C}${_cur}${N}"
  info "查询 GitHub 最新版本..."
  _latest=$(_singbox_latest_ver)
  if [[ -z "$_latest" || ! "$_latest" =~ ^[0-9] ]]; then
    warn "无法获取最新版本（GitHub API 不可达）"
    return 1
  fi
  echo -e "    最新版本  : ${C}${_latest}${N}"
  if [[ "$_cur" == "$_latest" ]]; then
    info "已是最新，无需升级"
    return 0
  fi
  echo ""
  local _go
  if [[ "${_BATCH_UPGRADE_YES:-}" == "1" ]]; then
    _go=true; echo -e "  ${DIM}（全部升级：自动确认）${N}"
  else
    askyn _go "确认升级到 ${_latest}？" "y"
  fi
  $_go || { info "已取消"; return 0; }

  case $(uname -m) in
    x86_64)  _arch="amd64" ;;
    aarch64) _arch="arm64" ;;
    armv7l)  _arch="armv7" ;;
    *) warn "不支持的架构：$(uname -m)"; return 1 ;;
  esac

  _upgrade_pre_backup_hook "sing-box" systemd || return 1

  # 备份旧二进制
  local _bdir; _bdir=$(_BIN_BACKUP_DIR)
  mkdir -p "$_bdir"
  local _bak="${_bdir}/sing-box-${_cur}-$(date +%Y%m%d-%H%M%S)"
  if ! cp "$SINGBOX_BIN" "$_bak"; then
    warn "备份旧二进制失败"
    return 1
  fi
  log "旧二进制已备份：${_bak}"

  # 写历史栈
  local _f; _f=$(_HISTORY_FILE "sing-box")
  mkdir -p "$(dirname "$_f")"
  printf '%s %s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$_cur" "$_bak" >> "$_f"
  if [[ -s "$_f" ]] && (( $(wc -l < "$_f") > _KEEP_GENERATIONS )); then
    tail -n "$_KEEP_GENERATIONS" "$_f" > "${_f}.tmp" && mv "${_f}.tmp" "$_f"
    # 历史栈外的备份二进制清掉
    ls -1t "$_bdir"/sing-box-* 2>/dev/null | tail -n +$((_KEEP_GENERATIONS+1)) | xargs -r rm -f
  fi

  # 下载并安装
  step "下载 sing-box ${_latest}"
  if ! wget -qO /tmp/sb.tar.gz \
      "https://github.com/SagerNet/sing-box/releases/download/v${_latest}/sing-box-${_latest}-linux-${_arch}.tar.gz"; then
    warn "下载失败"
    return 1
  fi
  if ! tar -xzf /tmp/sb.tar.gz -C /tmp/; then
    warn "解压失败"
    rm -f /tmp/sb.tar.gz
    return 1
  fi
  if ! install -m 755 "/tmp/sing-box-${_latest}-linux-${_arch}/sing-box" "$SINGBOX_BIN"; then
    warn "安装失败"
    return 1
  fi
  rm -rf /tmp/sb.tar.gz "/tmp/sing-box-${_latest}-linux-${_arch}"

  step "重启 sing-box"
  if systemctl restart sing-box; then
    sleep 2
    if systemctl is-active sing-box &>/dev/null; then
      log "sing-box 已升级到 $(_singbox_cur_ver)"
    else
      warn "服务未起来，可执行回滚（菜单 → 升级 / 回滚 → sing-box → 回滚版本）"
      systemctl status sing-box --no-pager 2>&1 | tail -20 | sed 's/^/    /'
      return 1
    fi
  else
    warn "restart 失败"
    return 1
  fi
}

_rollback_singbox() {
  local _name="$1"
  local _f; _f=$(_HISTORY_FILE "sing-box")
  if [[ ! -s "$_f" ]]; then
    warn "无历史记录，无法回滚（${_f} 不存在）"
    return 1
  fi

  local -a _items=()
  while IFS= read -r _l; do
    [[ -z "$_l" ]] && continue
    _items+=("$_l")
  done < "$_f"

  echo ""
  echo -e "  ${W}回滚 ${_name}${N}    ${DIM}（候选为升级前的旧版本）${N}"
  local _cnt=${#_items[@]} _i
  for (( _i=0; _i<_cnt; _i++ )); do
    local _ts _ver _bak
    read -r _ts _ver _bak <<< "${_items[$_i]}"
    local _exists="${R}备份缺失${N}"
    [[ -f "$_bak" ]] && _exists="${G}可用${N}"
    printf "    ${W}[%d]${N}  %s  ${C}%s${N}  ${DIM}%s${N}  %b\n" \
      "$((_i+1))" "$_ts" "$_ver" "$_bak" "$_exists"
  done
  echo ""
  echo -e "    ${DIM}[0] 取消${N}"
  echo ""
  local _input
  read -erp "  选择回滚目标：" _input
  [[ "$_input" == "0" || -z "$_input" ]] && { info "已取消"; return 0; }
  if ! [[ "$_input" =~ ^[0-9]+$ ]] || (( _input < 1 || _input > _cnt )); then
    warn "无效编号"; return 1
  fi
  local _ts _ver _bak
  read -r _ts _ver _bak <<< "${_items[$((_input-1))]}"
  if [[ ! -f "$_bak" ]]; then
    warn "备份文件已不存在：${_bak}"
    return 1
  fi

  local _go
  askyn _go "确认把 sing-box 回滚到 ${_ver}？" "n"
  $_go || { info "已取消"; return 0; }

  # 把当前版本也写一笔，便于"回滚的回滚"
  local _cur; _cur=$(_singbox_cur_ver)
  if [[ -n "$_cur" ]]; then
    local _bdir; _bdir=$(_BIN_BACKUP_DIR)
    mkdir -p "$_bdir"
    local _curbak="${_bdir}/sing-box-${_cur}-$(date +%Y%m%d-%H%M%S)"
    cp "$SINGBOX_BIN" "$_curbak" 2>/dev/null && \
      printf '%s %s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$_cur" "$_curbak" >> "$_f"
  fi

  if ! install -m 755 "$_bak" "$SINGBOX_BIN"; then
    warn "二进制覆盖失败"
    return 1
  fi
  if systemctl restart sing-box; then
    sleep 2
    if systemctl is-active sing-box &>/dev/null; then
      log "sing-box 已回滚到 $(_singbox_cur_ver)"
    else
      warn "服务未起来"
      systemctl status sing-box --no-pager 2>&1 | tail -20 | sed 's/^/    /'
      return 1
    fi
  else
    warn "restart 失败"
    return 1
  fi
}

# ───────────────── caddy ─────────────────
_upgrade_caddy() {
  local _name="$1"
  local _cur; _cur=$(_caddy_cur_ver) || { warn "caddy 未安装"; return 1; }

  echo ""
  echo -e "  ${W}升级 ${_name}${N}"
  echo -e "    当前版本  : ${C}${_cur}${N}"
  info "apt update（仅 caddy 源）..."
  apt-get update -qq -o Dir::Etc::sourcelist="sources.list.d/caddy-stable.list" \
                       -o Dir::Etc::sourceparts="-" \
                       -o APT::Get::List-Cleanup="0" 2>&1 | tail -5

  local _candidate
  _candidate=$(apt-cache policy caddy 2>/dev/null | awk '/Candidate:/{print $2;exit}')
  echo -e "    候选版本  : ${C}${_candidate:-未知}${N}"
  if [[ -z "$_candidate" || "$_candidate" == "(none)" ]]; then
    warn "apt 看不到候选版本"
    return 1
  fi

  if dpkg --compare-versions "$_candidate" le "$(dpkg -s caddy 2>/dev/null | awk '/^Version:/{print $2}')" 2>/dev/null; then
    info "已是最新或更高版本，无需升级"
    return 0
  fi

  local _go
  if [[ "${_BATCH_UPGRADE_YES:-}" == "1" ]]; then
    _go=true; echo -e "  ${DIM}（全部升级：自动确认）${N}"
  else
    askyn _go "确认升级 caddy 到 ${_candidate}？" "y"
  fi
  $_go || { info "已取消"; return 0; }

  _upgrade_pre_backup_hook "caddy" systemd || return 1

  # 写历史栈（升级前版本号）
  local _f; _f=$(_HISTORY_FILE "caddy")
  mkdir -p "$(dirname "$_f")"
  local _cur_apt; _cur_apt=$(dpkg -s caddy 2>/dev/null | awk '/^Version:/{print $2}')
  printf '%s %s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$_cur" "${_cur_apt:-unknown}" >> "$_f"
  if [[ -s "$_f" ]] && (( $(wc -l < "$_f") > _KEEP_GENERATIONS )); then
    tail -n "$_KEEP_GENERATIONS" "$_f" > "${_f}.tmp" && mv "${_f}.tmp" "$_f"
  fi

  # 解锁（如果之前回滚 hold 过）
  apt-mark unhold caddy >/dev/null 2>&1 || true

  step "apt-get install --only-upgrade caddy"
  if ! apt-get install -y -qq --only-upgrade caddy; then
    warn "升级失败"
    return 1
  fi

  step "重载 caddy"
  systemctl reload caddy 2>&1 || systemctl restart caddy 2>&1
  sleep 1
  if systemctl is-active caddy &>/dev/null; then
    log "caddy 已升级到 $(_caddy_cur_ver)"
  else
    warn "服务未起来"
    systemctl status caddy --no-pager 2>&1 | tail -20 | sed 's/^/    /'
    return 1
  fi
}

_rollback_caddy() {
  local _name="$1"
  local _f; _f=$(_HISTORY_FILE "caddy")
  if [[ ! -s "$_f" ]]; then
    warn "无历史记录，无法回滚（${_f} 不存在）"
    return 1
  fi

  echo ""
  echo -e "  ${W}回滚 ${_name}${N}    ${DIM}（候选为升级前的 apt 版本号）${N}"
  local -a _items=()
  while IFS= read -r _l; do
    [[ -z "$_l" ]] && continue
    _items+=("$_l")
  done < "$_f"

  local _cnt=${#_items[@]} _i
  for (( _i=0; _i<_cnt; _i++ )); do
    local _ts _ver _apt
    read -r _ts _ver _apt <<< "${_items[$_i]}"
    printf "    ${W}[%d]${N}  %s  ${C}%s${N}  ${DIM}apt:%s${N}\n" \
      "$((_i+1))" "$_ts" "$_ver" "$_apt"
  done
  echo ""
  echo -e "  ${DIM}提示：apt 仓库不一定保留历史版本，可执行 apt-cache madison caddy 查看实际可用版本${N}"
  echo -e "    ${DIM}[0] 取消    [m] 显示 apt-cache madison caddy${N}"
  echo ""

  local _input
  read -erp "  选择回滚目标：" _input
  if [[ "${_input,,}" == "m" ]]; then
    apt-cache madison caddy 2>&1 | sed 's/^/    /'
    echo ""
    read -erp "  选择回滚目标：" _input
  fi
  [[ "$_input" == "0" || -z "$_input" ]] && { info "已取消"; return 0; }
  if ! [[ "$_input" =~ ^[0-9]+$ ]] || (( _input < 1 || _input > _cnt )); then
    warn "无效编号"; return 1
  fi

  local _ts _ver _apt
  read -r _ts _ver _apt <<< "${_items[$((_input-1))]}"
  if [[ "$_apt" == "unknown" ]]; then
    warn "历史栈缺少 apt 版本号，无法精确降级"
    return 1
  fi

  # 检查 apt 仓库是否还有该版本
  if ! apt-cache madison caddy 2>/dev/null | grep -q " ${_apt} "; then
    warn "apt 仓库已不再提供版本 ${_apt}"
    info "可用版本：" && apt-cache madison caddy 2>&1 | sed 's/^/    /'
    return 1
  fi

  local _go
  askyn _go "降级 caddy 到 ${_apt} 并 hold（防自动升级）？" "n"
  $_go || { info "已取消"; return 0; }

  # 把当前版本也写一笔
  local _cur; _cur=$(_caddy_cur_ver)
  local _cur_apt; _cur_apt=$(dpkg -s caddy 2>/dev/null | awk '/^Version:/{print $2}')
  printf '%s %s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${_cur:-unknown}" "${_cur_apt:-unknown}" >> "$_f"

  step "apt-get install caddy=${_apt}"
  if ! apt-get install -y -qq --allow-downgrades "caddy=${_apt}"; then
    warn "降级失败（仓库可能未提供该版本）"
    return 1
  fi
  apt-mark hold caddy >/dev/null 2>&1 || true
  log "caddy 已锁定在 ${_apt}（apt-mark hold）。下次升级前请先 apt-mark unhold caddy"

  systemctl reload caddy 2>&1 || systemctl restart caddy 2>&1
  sleep 1
  if systemctl is-active caddy &>/dev/null; then
    log "caddy 已回滚到 $(_caddy_cur_ver)"
  else
    warn "服务未起来"
    systemctl status caddy --no-pager 2>&1 | tail -20 | sed 's/^/    /'
    return 1
  fi
}

# ═══════════════════════════════════════════════════════════════════
# 域名配置：重新配置域名 / 开启-关闭服务的域名暴露
# ═══════════════════════════════════════════════════════════════════

# _svc_is_exposed <subdomain>  →  0=是 1=否
_svc_is_exposed() {
  grep -q "^${1}\.${DOMAIN}" "${BASE_DIR}/caddy/Caddyfile" 2>/dev/null
}

# _svc_set_expose <subdomain> <port> <true|false>
_svc_set_expose() {
  local _host="$1" _port="$2" _expose="$3"
  local _cf="${BASE_DIR}/caddy/Caddyfile"
  local _tls="tls ${EMAIL:-}"
  [[ -z "${EMAIL:-}" ]] && _tls="# tls（未填邮箱）"

  if [[ "$_expose" == "true" ]]; then
    _svc_is_exposed "$_host" && { info "${_host}.${DOMAIN} 已处于开启状态"; return 0; }
    cat >> "$_cf" <<EOF

${_host}.${DOMAIN} {
  ${_tls}
  reverse_proxy 127.0.0.1:${_port}
}
EOF
  else
    _svc_is_exposed "$_host" || { info "${_host}.${DOMAIN} 已处于关闭状态"; return 0; }
    python3 - "$_cf" "${_host}.${DOMAIN}" <<'PYEOF'
import sys, re
path, host = sys.argv[1], sys.argv[2]
with open(path) as f:
    content = f.read()
content = re.sub(r'\n?' + re.escape(host) + r' \{[^}]*\}', '', content)
with open(path, 'w') as f:
    f.write(content)
PYEOF
  fi

  caddy fmt --overwrite "$_cf" 2>/dev/null || true
  caddy reload --config "$_cf" 2>&1 && log "Caddy 已重载" || warn "Caddy reload 失败"
}

# 切换指定服务域名暴露：显示所有已安装服务列表，用户输入编号切换
_toggle_expose_menu() {
  # 定义：显示名|变量前缀|端口|INST变量
  local -a _SVC_DEFS=(
    "New-API|${PREFIX_NEWAPI:-aapi}|13000|${INST_NEWAPI:-false}"
    "Sub2API|${PREFIX_SUB2API:-s2a}|13001|${INST_SUB2API:-false}"
    "OpenWebUI|${PREFIX_WEBUI:-chat}|13010|${INST_WEBUI:-false}"
    "LiteLLM|${PREFIX_LITELLM:-lb}|14000|${INST_LITELLM:-false}"
    "Dify|${PREFIX_DIFY:-dify}|13080|${INST_DIFY:-false}"
    "kiro-rs|${PREFIX_KIRO:-kiro}|13002|${INST_KIRO:-false}"
    "9router|${PREFIX_9ROUTER:-9r}|13003|${INST_9ROUTER:-false}"
  )

  # 过滤出已安装的
  local -a _installed=()
  for _def in "${_SVC_DEFS[@]}"; do
    IFS='|' read -r _n _h _p _inst <<< "$_def"
    [[ "$_inst" == "true" ]] && _installed+=("$_def")
  done

  if [[ ${#_installed[@]} -eq 0 ]]; then
    warn "无已安装服务"; return 0
  fi

  local _cf="${BASE_DIR}/caddy/Caddyfile"
  echo ""
  echo -e "  选择要切换的服务（当前状态）："
  echo ""
  for (( i=0; i<${#_installed[@]}; i++ )); do
    IFS='|' read -r _n _h _p _inst <<< "${_installed[$i]}"
    if _svc_is_exposed "$_h"; then
      printf "    ${W}[%d]${N} %-10s  ${G}开启${N} → 点击关闭\n" "$((i+1))" "$_n"
    else
      printf "    ${W}[%d]${N} %-10s  ${DIM}关闭${N} → 点击开启\n" "$((i+1))" "$_n"
    fi
  done
  echo ""
  echo -e "    ${DIM}[0] 返回${N}"
  echo ""

  local _input
  read -erp "  选择：" _input
  [[ -z "$_input" || "$_input" == "0" ]] && return 0
  if [[ "$_input" =~ ^[0-9]+$ ]] && (( _input >= 1 && _input <= ${#_installed[@]} )); then
    IFS='|' read -r _n _h _p _inst <<< "${_installed[$((_input-1))]}"
    if _svc_is_exposed "$_h"; then
      _svc_set_expose "$_h" "$_p" false
    else
      _svc_set_expose "$_h" "$_p" true
    fi
  fi
}

_check_domain_status() {
  echo ""
  echo -e "  ${W}域名 DNS / HTTPS 检测${N}  ${DIM}（需要几秒，请稍候）${N}"
  echo ""
  local _cf="${BASE_DIR}/caddy/Caddyfile"
  local -a _prefixes=()
  _svc_is_exposed "${PREFIX_NEWAPI:-aapi}"   && _prefixes+=("${PREFIX_NEWAPI:-aapi}")
  _svc_is_exposed "${PREFIX_SUB2API:-s2a}"   && _prefixes+=("${PREFIX_SUB2API:-s2a}")
  _svc_is_exposed "${PREFIX_WEBUI:-chat}"    && _prefixes+=("${PREFIX_WEBUI:-chat}")
  _svc_is_exposed "${PREFIX_LITELLM:-lb}"    && _prefixes+=("${PREFIX_LITELLM:-lb}")
  _svc_is_exposed "${PREFIX_DIFY:-dify}"     && _prefixes+=("${PREFIX_DIFY:-dify}")
  _svc_is_exposed "${PREFIX_KIRO:-kiro}"     && _prefixes+=("${PREFIX_KIRO:-kiro}")
  _svc_is_exposed "${PREFIX_9ROUTER:-9r}"    && _prefixes+=("${PREFIX_9ROUTER:-9r}")
  _svc_is_exposed "${PREFIX_VPS:-vps}"       && _prefixes+=("${PREFIX_VPS:-vps}")

  local _cf_ip
  _cf_ip=$(grep -oE '[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+' <<< "$(dig +short "${_prefixes[0]:-aapi}.${DOMAIN}" A @1.1.1.1 2>/dev/null)" | head -1)

  for _p in "${_prefixes[@]}"; do
    local _fqdn="${_p}.${DOMAIN}"
    local _dns _http _dns_st _http_st
    _dns=$(dig +short "$_fqdn" A @1.1.1.1 2>/dev/null | head -1)
    if [[ -z "$_dns" ]]; then
      _dns_st="${R}DNS未解析${N}"
    else
      _dns_st="${G}${_dns}${N}"
    fi
    _http=$(curl -sI --max-time 6 "https://${_fqdn}/" 2>/dev/null | grep "^HTTP" | awk '{print $2}')
    if [[ "$_http" =~ ^[23] ]]; then
      _http_st="${G}HTTPS ${_http}${N}"
    elif [[ -n "$_http" ]]; then
      _http_st="${Y}HTTPS ${_http}${N}"
    else
      _http_st="${R}HTTPS 超时/失败${N}"
    fi
    printf "    %-8s  %-35s  DNS: %b  %b\n" "$_p" "$_fqdn" "$_dns_st" "$_http_st"
  done
  echo ""
}

domain_config_menu() {
  while true; do
    print_header "域名配置"
    [[ -f "$BASE_DIR/.env" ]] && source "$BASE_DIR/.env" 2>/dev/null
    detect_installed_services || return 1

    echo -e "  ${W}域名暴露状态${N}  （域名：${C}${DOMAIN:-未配置}${N}）"
    echo ""
    if [[ -n "${DOMAIN:-}" ]]; then
      local _cf="${BASE_DIR}/caddy/Caddyfile"
      for _def in \
        "New-API|${PREFIX_NEWAPI:-aapi}|${INST_NEWAPI:-false}" \
        "Sub2API|${PREFIX_SUB2API:-s2a}|${INST_SUB2API:-false}" \
        "OpenWebUI|${PREFIX_WEBUI:-chat}|${INST_WEBUI:-false}" \
        "LiteLLM|${PREFIX_LITELLM:-lb}|${INST_LITELLM:-false}" \
        "Dify|${PREFIX_DIFY:-dify}|${INST_DIFY:-false}" \
        "kiro-rs|${PREFIX_KIRO:-kiro}|${INST_KIRO:-false}" \
        "9router|${PREFIX_9ROUTER:-9r}|${INST_9ROUTER:-false}" \
        "Clash订阅|${PREFIX_VPS:-vps}|${INST_SINGBOX:-false}"
      do
        IFS='|' read -r _n _h _inst <<< "$_def"
        [[ "$_inst" != "true" ]] && continue
        if _svc_is_exposed "$_h"; then
          printf "    %-10s  ${G}开启${N}  https://${_h}.${DOMAIN}\n" "$_n"
        else
          printf "    %-10s  ${DIM}关闭${N}  https://${_h}.${DOMAIN}\n" "$_n"
        fi
      done
    else
      echo -e "    ${DIM}未配置域名${N}"
    fi
    echo ""

    echo -e "    ${W}[1]${N} 重新配置域名（更换域名 / 重新生成 Caddyfile）"
    [[ -n "${DOMAIN:-}" ]] && echo -e "    ${W}[2]${N} 切换指定服务的域名暴露"
    [[ -n "${DOMAIN:-}" ]] && echo -e "    ${W}[3]${N} 检测所有域名 DNS 和 HTTPS 状态"
    echo ""
    echo -e "    ${DIM}[0] 返回${N}"
    echo ""

    local _input
    read -erp "  选择：" _input
    [[ -z "$_input" ]] && continue
    case "$_input" in
      0) break ;;
      1) reconfigure_domain ;;
      2) [[ -n "${DOMAIN:-}" ]] && { _toggle_expose_menu; echo ""; read -erp "  按回车继续..." _; } ;;
      3) [[ -n "${DOMAIN:-}" ]] && { _check_domain_status; read -erp "  按回车继续..." _; } ;;
    esac
  done
}

