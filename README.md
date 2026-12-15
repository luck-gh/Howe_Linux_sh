# Howe_Linux_sh

Linux VPS 管理工具箱，集成 AI 服务栈一键部署与 sing-box + Clash 多订阅代理管理。

## 功能概览

**AI 服务栈**
- New-API / OpenWebUI / LiteLLM / Sub2API / Dify 一键安装
- Caddy 自动 HTTPS 反代
- 支持 All-in-One 与分布式（VPS + 本地）两种部署模式

**代理订阅**
- sing-box AnyTLS 多订阅，每订阅独立端口 + 密码
- nftables 流量统计 + 超额自动限流（无需重启）
- Clash / Mihomo 订阅渲染，支持外购节点合并
- 订阅管理 [10] 提供[七个服务包和五个渠道](ai_stack/doc/README.md#服务包分流)，可按订阅覆盖渠道和逐条规则。
  Telegram、Twitter/X、Facebook、Instagram 与 YouTube 同属流媒体。静态 IP 资源池的上游凭据只留在服务端。
- 订阅 URL 格式：`https://<domain>/sub/<token>/<name>.yaml`
- 节点入口支持稳定域名或 IP, 可在订阅菜单 `[e] 节点入口` 修改; 域名入口在刷新和迁移后保留.
- 域名节点支持受信任 TLS: Caddy 签发并续期, sing-box 热加载证书, 自建与静态入口统一校验证书.
- 客户端模板使用经主代理组访问的统一 DoH, DIRECT 与节点解析使用本机系统 DNS; 显式更新保留已有访问规则.
- 自动生成节点显示名（IP 地理位置 → `[自建] 🇺🇸 美国 · 洛杉矶`）

节点域名须直达 VPS, 与可经 CDN 的 HTTPS 订阅网址分开处理. 配置、迁移和现有安装更新方法见
[Clash 节点入口与 DNS](ai_stack/doc/README.md#节点入口与-dns).

**系统工具**
- 启动页分别探测并显示当前公网 IPv4 / IPv6, IPv6 不可用时明确显示未获取
- 网络测速 / 流媒体解锁检测 / VPS 综合测评
- Docker 安装 / 防火墙管理 / SSH 安全加固
- AI 智能体 CLI 工具安装（Claude Code / OpenCode 等）

## 菜单查询反馈与边界

只读查询先显示当前分支标题和“查询中”, 结果区分成功、失败和超时. 数据不使用旧缓存冒充最新;
查询失败不代表未安装、零用量或已停止. 依赖未知状态的安装、服务操作、配置修改和备份清理停止.
共用 `howe_query` 只为外部只读命令提供顺序超时和 stderr 状态提示, stdout/退出码保留;
不输出命令参数, 不为用户输入、写操作或第三方交互脚本设置通用超时.

| 盘点范围 | 处理 |
|---|---|
| howe/AI 独立主入口 | 公网探测前先标题; IPv4/IPv6 成功、失败、超时分别提示 |
| Docker/AI 服务状态 | 单次 Docker 快照; daemon 失败显示未知并阻止依赖操作; systemd 状态查询有界 |
| AI 升级、域名、服务管理、CLI | 标题先于读取; 版本/安装来源未知停止更新; 上游版本仅显式刷新, 缓存标年龄 |
| 备份与恢复菜单 | 目录、占用、磁盘、timer 读取有界; 失败关闭相关修改; 清理复用同一次成功目录快照 |
| Clash 查询、编辑、默认值、刷新及静态/质量设置 | 本地读取有界并反馈; 读取失败不使用默认值继续写配置或更新timer |
| 内存、fail2ban、系统信息 | Docker 内存读取有界; 状态页不再 reload fail2ban; CPU采样提前提示 |
| 系统/网络/安全/测试静态菜单、迁移主菜单 | 标题已先输出, 无需新增联网查询; 迁移仅路径和本地工具可用性摘要 |

隔离回归覆盖流式首屏、慢查询、成功/失败/超时、原输出/退出码和未知状态关闭.
真实 daemon、服务器负载、终端和第三方交互脚本耗时不由隔离测试证明; 本次不部署或迁移.

## 快速开始

```bash
git clone https://github.com/luck-gh/Howe_Linux_sh.git
cd Howe_Linux_sh
bash howe.sh
```

入口依赖仓库中的模块, 请使用完整克隆, 不单独下载或通过进程替换运行 howe.sh.

更新管理脚本使用 `bash howe.sh update-self`. 仅支持干净的 main 分支快进更新;
存在未提交文件或分叉时停止, 不覆盖本地修改、不创建合并提交. 此入口不升级业务容器.

## 目录结构

```
howe.sh              # 主入口
ai_stack/            # AI 服务栈 + 代理订阅（核心模块）
  ai-stack-setup.sh  # 模块加载入口
  clash.sh           # Clash 多订阅管理
  services.sh        # sing-box / frp / 防火墙
  caddy.sh           # Caddy HTTPS 反代
  compose.sh         # Docker Compose 生成
  lifecycle.sh       # 安装 / 卸载流程
  ...
  doc/               # 分发资源
    clash_subs.py    # 订阅管理 + 渲染脚本
    clash_subs_serve.py# 订阅按需刷新 HTTP 服务
    clash_subs_stats.py# 流量统计 + 限流执法
    vps.yaml         # Clash 配置模板
lib/                 # 基础工具库
modules/             # 功能模块入口
```

## 依赖

- Ubuntu 22.04 / Debian 12（推荐）
- Docker + Docker Compose
- Python 3.10.12+ 与 PyYAML（公网 IP 校验, 归档安全过滤和订阅管理）
- 支持 `up/start --wait` 的 Docker Compose v2（升级与恢复等待健康检查）
- sing-box 1.11+（代理服务，静态 IP 多用户路由依赖此版本）

## 服务状态与控制

从「AI 服务栈管理 → 服务管理」选择容器、系统服务或 FRP。配置查询与修改页也提供服务管理入口。独立查询与控制命令如下。

```bash
bash ai_stack/ai-stack-setup.sh service-status
bash ai_stack/ai-stack-setup.sh service-control
```

状态页只读。已配置的 Compose 服务会区分本地镜像、容器和运行状态。启动缺少容器的服务时使用已有镜像。每次人工操作及其核验结果写入 `BASE_DIR/service-control.sqlite3`，详情可查看最近十次。曾经确认应运行的服务随后停止时，状态及启动选项会高亮。没有操作记录的旧服务只显示实际状态，可执行一次启动来建立预期。Caddy 和 sing-box 的停止或重启走独立代理保护流程。

## 开发验证

```bash
bash tests/public_ip.sh
python3 -m unittest discover -s tests -p 'test_*.py' -v
bash tests/lifecycle.sh
bash tests/update_checks.sh
bash tests/self_update.sh
```

以上测试使用合成数据与模拟服务命令, 不修改业务配置. 覆盖公网地址, 归档路径与摘要,
备份失败中止升级, 镜像回滚, 首次恢复顺序, 迁移健康检查与交互取消.
安装 age 后会运行密钥模式回归; 在内存充足的 Linux 测试机上设置
`HOWE_TEST_AGE_PASSPHRASE=1` 可额外运行真实口令交互测试.

真实数据库与 Compose 集成测试需要本机已有 PostgreSQL 16 镜像:

```bash
POSTGRES_TEST_IMAGE=postgres:16-alpine bash tests/integration_postgres.sh
```

集成测试仅创建自动清理的独立容器与卷, 不拉取镜像, 不开放主机端口,
不挂载生产目录. 测试真实 dump/restore, SQL 回滚及健康/不健康状态.
这些检查不等同于实际业务迁移验收, 正式迁移仍需确认范围, 停机和回退条件.

### 代理与 FRPS 升级准备

以下入口适用于已核对的大妈环境。sing-box 使用独立的 Linux amd64 二进制，Caddy 由 Debian 包管理。无人值守时暂缓这两项升级。以下只读命令无需预备点、用户流量或订阅，默认依次检查两个服务。加 `--service sing-box` 或 `--service caddy` 可单独检查。

```bash
python3 -B ai_stack/proxy_release.py health
```

脚本从 sing-box 的 AnyTLS 配置及 Caddy 解析后的 HTTPS 站点确定监听和域名。用 `ss` 比对服务主进程与监听地址、端口，直连本机回环地址，逐个以原域名发送 SNI，使用系统信任库校验证书链、有效期和域名。每个服务观察 30 秒，观察前后复查进程、配置、服务定义、监听和 TLS。结果列出版本、进程号、监听数、TLS 入口数、服务定义文件数及观察时长。入口为空、监听归属不符、无法确认范围或验证失败时以非零状态退出。检查不会生成订阅或启动后台巡检，也无法证明客户端到服务器的网络路径、代理认证或实际出口正常。

升级前先核对当前版本和官方发布，再指定版本。以下示例只准备文件、演练定时标记和查询状态。

```bash
python3 -B ai_stack/proxy_release.py prepare --sing-box 1.14.9 --caddy 2.11.9
python3 -B ai_stack/proxy_release.py rehearse
# 断开会话，等待至少 10 秒后重新查询
python3 -B ai_stack/proxy_release.py status
python3 -B ai_stack/frps_release.py prepare
python3 -B ai_stack/frps_release.py status
```

代理预备点保留新旧软件包、配置快照、服务主单元与专用 drop-in、独立回退程序和摘要。准备时在大妈的私有目录核对 GitHub 发布摘要、APT 包摘要及旧程序与现有安装的一致性，用新旧程序分别校验配置。候选包不接管正式端口。相同基线、目标、服务定义和脚本可复用已验证的预备点。每个点只做一次 `rehearse`，8 秒的临时定时器仅写标记。确认 `phase=prepared`、`probe_complete=true`、`rollback_ready=true`、`unhealthy=[]` 且 `rollback_unit_installed=false`。这一步没有启用实际回退。

以下操作会影响联网。仅当独立管理通道和备用线路均已实测、当前客户端已备份、用户已提前获知回退点、影响和一键恢复方法并同意试运行，才由操作者使用 `python3 -B ai_stack/proxy_release.py trial --id <事务号> --service <sing-box或caddy> --backup-verified`。每次只处理一个服务。脚本复核基线，先启用并检查 10 分钟的持久化回退计时器，再替换程序。Caddy 的包安装可能重启共享入口。服务检查失败立即尝试回退。会话丢失时由服务器调用预备点内的独立程序回退。

用户保持原 Clash 节点，验证原订阅、节点连接、境外网页和静态出口。涉及 Caddy 还需打开常用 AI 网页。用户明确确认后，才可在期限内执行 `python3 -B ai_stack/proxy_release.py accept --id <事务号> --client-verified`。异常时执行 `python3 -B ai_stack/proxy_release.py rollback --id <事务号>` 并复查状态。只撤销待验收的试运行。处理下一服务须重新准备并核对新事务。

试运行由服务器上的 systemd 任务执行，SSH 只等结果。升级进程及其子进程限时 7 分钟，终止宽限期 15 秒。替换前要求持久化计时器生效、下次触发时间等于本次截止时间、开机恢复服务已启用、预备点完整。回退从私有快照启动，独立于管理仓库和发起会话。未确认就重启时，开机恢复服务会立即处理仍在进行的事务。状态文件先写入并同步，再原子替换并同步目录。回退中断后可重新执行，旧任务按事务号和已持久化的终态退出。

试运行前先核对原版所有入口，失败时停止替换。重启后最多等待约 12 秒，间隔半秒核对运行版本及进程号。新版按升级前的同一份入口清单检查，使用 Linux pidfd 观察主进程 30 秒，退出时立即报错。用户确认时再核对版本、进程号、配置、监听和 TLS。新版检查失败或确认超时将尝试回退。回退后同样观察旧版 30 秒，复验失败会报错，不能当作恢复成功。已恢复的旧版通过程序、进程、配置及服务定义核对后跳过重复安装，仍执行复验。遇到配置路径变化、额外的单元文件或恢复文件损坏时停止覆盖，保留现场供人工检查。

维护脚本改动后，先在 Linux 执行 `python3 -B -m unittest discover -s tests -p 'test_proxy_*.py' -v`。具备 systemd 的隔离测试环境可由管理员显式执行 `python3 -B tests/proxy_systemd.py run`。演练创建私有临时目录、模拟程序与配置和随机命名的 systemd 单元，使用缩短的时限实测确认、候选故障、发起进程退出、持锁卡死、到期恢复和重复执行。通过单独启动开机恢复单元模拟重新开机。每个场景检查原文件内容及单元清理结果。演练不会重启主机或正式服务，不代替用户的实际网络验收。

初装时，`install-source` 只新增三份管理脚本或核对已有相同内容。仅修订代理入口时，从隔离测试通过的目录执行 `python3 -B ai_stack/proxy_release.py install-source --previous-sha256 <已审核的旧入口摘要>`，核对软件包模块及原入口后仅替换 `proxy_release.py`，保留已有事务的独立回退副本。

FRPS 单独保留程序、新旧版本摘要、配置和服务单元。正式更新与手工恢复分别使用 `python3 -B ai_stack/frps_release.py update --prepared <预备点>` 和 `python3 -B ai_stack/frps_release.py rollback --prepared <同一预备点>`。两者均重新核对文件和现有连接，存在在用连接则暂缓。升级后检查失败会尝试恢复旧程序。仍须用真实客户端验收业务映射。

## 备份与迁移约束

迁移只接受当前 manifest v2; 旧格式请用当前脚本重新打包. 打包与解包均核对 scope,
归档摘要和路径, 同名备份点不自动覆盖. 恢复按配置、文件数据、数据库、服务启动顺序执行;
任何失败都会中止. 用户选择暂不启动时返回未完成状态, 不报告迁移验收成功.

新增 frps 配置/启动单元备份, AI 配置备份包含数据库初始化脚本.
主机安全配置仅解压到 `/root/howe-migrate-restore/system-sec`, 需对比目标机配置后处理.
自定义备份路径逐行输入, 支持路径包含空格. 备份有失败项时返回非零, 不用于自动升级.

9router 与 kiro-rs 的健康探针已修正. 已存在容器仍使用创建时的探针,
需要在计划维护时重新生成 Compose 并重建相应服务才会应用.

## 致谢

本项目的系统工具部分（网络测速、流媒体检测、Docker 安装等）参考并借鉴了 [kejilion/sh](https://github.com/kejilion/sh)，该项目同样采用 Apache-2.0 协议。

ECS 启动器来自 [oneclickvirt/ecs](https://github.com/oneclickvirt/ecs), 随仓库版本取自
`01a8003f840292396d1364a1dfef82a9a8f8b597` 的 `goecs.sh`. 更新工具时先下载到临时文件,
语法检查通过后再替换; 综合测评本身涉及外部下载与资源消耗, 未纳入自动回归.
该独立脚本遵循上游 GPL-3.0, 许可证见 [ecs.LICENSE](lib/scripts/ecs.LICENSE).

## License

[Apache-2.0](LICENSE)

第三方脚本保留各自许可证; ECS 例外见上方说明.

本项目基于 Apache-2.0 协议开源，在 [kejilion/sh](https://github.com/kejilion/sh)（Apache-2.0）基础上进行了扩展开发。
