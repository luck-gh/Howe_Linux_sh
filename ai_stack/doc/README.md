# Clash 订阅子系统 — 配置与节点命名

本目录(`ai_stack/doc/`)是 Clash 多订阅子系统的核心代码,部署到 `/opt/ai-stack/clash/`。

## 订阅管理页的读取与同步

进入管理页、查看订阅及取消编辑只读取当前磁盘配置, 不复制脚本、重写配置或部署 systemd 单元,
不启动/重启订阅 HTTP 服务, 不运行统计流水线、质量查询或订阅渲染. 文件缺失明确停止,
首屏读取 defaults.yaml/subs.yaml, 拒绝空文档、null 或错误顶层结构并向上传递 YAML 解析错误;
显式 subscriptions: [] 是合法空列表. nodes.yaml/template.yaml 在浏览首屏时仅检查存在,
不承诺已校验其内容. 不用内存缓存或旧画面掩盖错误.
每次进入及返回列表均重新读取配置; 用量来自已有统计记录, 详情保留“统计更新于”, 不称为实时采集.
首次安装、恢复以及用户主动选择 `[7] 同步配置` 仍走完整初始化/部署与证书校验路径;
保存编辑后的统计、限额执行和配置更新流程不变. 仓库更新不再因浏览菜单自动覆盖已安装的 Python 脚本.

- **仅调整现有单份订阅的流量上限**时，在运行目录执行 `python3 -B clash_subs.py --base "$PWD" edit "$name" --traffic-gb 256`。先核对登记名、旧值和停用状态。该命令以 GiB 为单位，保留本期已用量、重置日和默认额度。提高仍在用的订阅额度后，从原地址核对 `Subscription-Userinfo` 的 `total`，等待后台刷新后再检查余额提示。此命令本身不执行限额阻断或解封。
- **[3] 编辑订阅 → [r] 复位本期用量**：输入一个编号、用空格分隔多个编号，或选 **[a] 复位全部订阅**。确认后结清复位前的未入账流量，将所选订阅的本期用量清零，并重新读取管理列表。累计用量、到期日和每月重置日继续沿用，已过期订阅保持停用，共享计量通过共享账本处理。
- **[3] 编辑订阅 → [d] 统一到期日**：输入 `YYYY-MM-DD`，核对当前全部订阅的新旧日期后确认。应用后重新读取管理列表，沿用各条订阅的端口、认证、流量额度和已用量。到期或超额的端口按原规则停用。

隔离回归与计时入口 (只创建临时合成数据, systemctl 全部模拟, 网络调用被拒绝):

```bash
python3 -m unittest discover -s tests -p test_clash_menu.py -v
python3 tests/test_clash_menu.py --benchmark --repetitions 5
# 对比另存的修改前 clash.sh; 不读取真实安装目录
python3 tests/test_clash_menu.py --benchmark --shell /private/before-clash.sh --repetitions 5
```

计时从进入管理函数到首个选择提示, 以及选择编辑到字段提示, 不计人工输入等待.
分别记录 Python 调用、解释器/模块加载、YAML 读取和展示耗时; 不把模拟 systemctl 耗时视为生产服务延迟.
HTTP 订阅端的 5 秒防抖不在菜单读取调用链中, 也不是进入页面必须等待的 5 秒.

## 节点入口与 DNS

`nodes.yaml` 是自建节点连接地址的唯一配置来源. 首次安装可填写稳定域名或 IP;
回车明确选择当前 IPv4, 输入结束或非法地址会停止安装. 初始化订阅之后才生成 sing-box 入站,
避免新建的默认订阅未进入服务端配置. `list --names` 在没有订阅时输出为空, 供脚本判断.
首装同时启用 Caddy 并填写节点域名时默认开启受信任 TLS; IP 或未启用 Caddy 的安装保留显式跳过校验模式.

已有安装使用 `Clash 订阅管理 → [e] 节点入口`, 或在仓库中执行:

```bash
python3 ai_stack/doc/clash_subs.py --base /opt/ai-stack/clash node-endpoint
python3 ai_stack/doc/clash_subs.py --base /opt/ai-stack/clash node-endpoint \
  --from-server 192.0.2.10 --server node.example.com
python3 ai_stack/doc/clash_subs.py --base /opt/ai-stack/clash render --all
```

修改仅匹配指定的原 `server`, 保留 SNI, 端口, 密码及其他入口; 如需修改 SNI, 必须显式指定
`--sni`. SNI 属于服务端 TLS 契约, 不能跟随所有 IP 批量替换. 命令不创建 DNS 记录;
先确认域名 A/AAAA 指向可用节点, 再更新订阅. 客户端更新一次后才能取得域名版配置.
静态出口节点的客户端入口复用自建节点地址, 外购节点保留其自身地址.

### SNI、证书与自动续期

`server` 决定连接地址, `sni` 决定 TLS 名称; SNI 不会将连接重新导向其中填写的 IP.
严格 TLS 使用自己的完整节点域名, 不能用 Google 等无关域名代替证书身份.
节点池中的 `skip_cert_verify: false` 会同时作用于自建节点、静态出口节点和对应信息节点,
下发为 `skip-cert-verify: false`; 外购节点保持供应方配置. 未单独填写 SNI 时, 客户端生成器使用节点自身地址.

严格模式复用本项目安装的官方 Caddy systemd 服务: `caddy` 用户、默认 HOME
`/var/lib/caddy`、默认 FileStorage, 不支持自定义 HOME、XDG_DATA_HOME、EnvironmentFile 或 storage.
节点 HTTPS 站点只返回 404, 固定使用 Let's Encrypt ACME; Caddy 负责首次签发和持续续期.
sing-box 以 root 读取以下受限文件, 不复制私钥、不放宽权限、无需额外续期定时任务:

```text
/var/lib/caddy/.local/share/caddy/certificates/acme-v02.api.letsencrypt.org-directory/<节点域名>/<节点域名>.crt
/var/lib/caddy/.local/share/caddy/certificates/acme-v02.api.letsencrypt.org-directory/<节点域名>/<节点域名>.key
```

这些路径属于上述受控安装契约. 脚本检查运行环境、DNS SAN、有效期、系统信任链和私钥匹配;
证书缺失或校验失败会停止生成, 不退回自签证书. 所有严格节点须使用同一个 SNI,
因为当前服务端入站共用一张证书. 节点域名必须直连, 80/443 须持续可达以供 ACME 验证.
首次安装最多等待 120 秒; 超时后检查 DNS 和 Caddy 日志再重试.

已有安装升级时, 先备份并由 Caddy 签发节点证书. 在维护锁内准备候选节点配置,
让 sing-box 加载并验证该证书后, 才发布严格校验订阅. 以下命令只修改候选节点字段,
不会签发证书或重载服务; `--base` 应指向候选目录, 验证后再发布:

```bash
python3 ai_stack/doc/clash_subs.py --base /path/to/candidate-clash node-endpoint \
  --from-server node.example.com --server node.example.com \
  --sni node.example.com --verify-cert
```

重载正在使用的代理前, 先验证独立管理通道及备用线路, 准备不依赖当前会话的服务器侧自动回滚,
向用户提供可独立执行的一键恢复、回退点、步骤和影响并完成回退检查. 准备新鲜完整的回退快照,
保留客户端旧配置; 服务重载可能中断代理连接. 不满足这些条件时不要重载.

本轮 TLS 发布的限定回退工具 `ai_stack/clash_rollback.py` 使用 `--snapshot` 指定快照目录,
默认或显式 `--check` 只检查, 显式 `--apply` 才恢复并重载 sing-box. 快照包含 `nodes.yaml`,
`clash_subs.py`, `server.json` 和各订阅的 `output/<token>/clash.yaml`; 工具保留当前生成器,
仅恢复节点池、订阅输出和服务端配置, 不覆盖账单、密码、DNS、Caddy 或防火墙.
快照订阅的用量显示名称可能暂时过期, 账单数据不变. 已缓存严格校验配置的客户端在回退到自签证书后
需要更新订阅或切回保留的旧配置; 本机检查通过不等于大陆客户端验收.

服务端刷新根据节点池选择域名证书, 不再因 VPS IP 改变而重签严格节点的证书.
迁移严格节点必须同时恢复 `ai-config`、`clash`、`singbox` 和 `caddy` 所需配置及证书数据,
并保持 Caddy 运行负责续期; 仅复制 sing-box 配置不足以完成恢复. DNS 尚未切换时可使用已恢复的有效证书,
不能假定目标机能立即重新签发. sing-box 监听证书文件变更, 续期无需额外重启;
不要把整个证书目录替换掉, 以免破坏文件监听.

证书加载与续期机制参考 [Caddy 自动 HTTPS](https://caddyserver.com/docs/automatic-https) 和
[sing-box TLS 文件热加载](https://sing-box.sagernet.org/configuration/shared/tls/).

### DNS 分工

HTTPS 订阅域名可经 CDN, AnyTLS 节点域名需要直达节点端口. 使用 Cloudflare 普通代理时,
节点记录应为“仅 DNS”, 不能直接复用解析到 CDN 的订阅入口. 迁移时脚本保留已有节点域名;
目标端协议, 端口, 凭据和 TLS 配置验收后, 再切换节点记录及订阅入口的回源目标.
DNS 缓存与现有连接不会即时迁移.

模板按实际出站处理解析, 不维护国内外网站 DNS 名单:

- `nameserver` 只配置 `https://1.1.1.1/dns-query#代理`, 需要客户端解析时通过所选主代理组访问 Cloudflare DoH.
- `proxy-server-nameserver: [system]` 通过客户端系统 DNS 解析节点, 避免建立代理前依赖代理.
- `direct-nameserver: [system]` 供已有规则判定 DIRECT 的连接使用. 完全绕过 Clash 的应用继续使用自身/系统 DNS.
- 原订阅域名独立使用系统解析, 便于线路故障时下载配置. 新配置不设置海外域名白名单、国内默认解析或 fallback.
- 支持域名传递的代理连接可将目标域名交给实际代理端解析. 按 IP 匹配规则时可能先解析再定出站,
  此类预解析使用主代理组, 不能保证与最终选中的其他代理组出口相同. 应用提前本地解析的查询不受本配置控制.

已有 `template.yaml` 在普通刷新时保留, 不自动覆盖自定义配置. 显式采用新 DNS 路径时,
先复制完整 Clash 目录作为候选, 再运行以下命令; 省略 `--subscription-host` 表示没有域名订阅入口:

```bash
python3 ai_stack/doc/clash_subs.py --base /path/to/candidate-clash dns-routing \
  --source-template ai_stack/doc/vps.yaml --subscription-host sub.example.com
python3 ai_stack/doc/clash_subs.py --base /path/to/candidate-clash render --all
```

命令保留现有访问规则、节点、DNS 监听和 fake-ip 设置, 显式替换 DNS 路由字段; 采用模板中的第一个代理组,
不新增流量分流规则. 使用者须让该组的选择与预期代理出口一致. 验证候选后再持维护锁发布模板和订阅,
不需要重载 Caddy 或 sing-box. 发布前提供可独立执行的 DNS 回退, 保留客户端旧配置及可用备用线路;
自动更新订阅也可能让客户端立即采用新 DNS. 客户端更新订阅后生效, DNS 覆写和浏览器自定义 DNS 需另行核对.

节点域名迁移时保留, DNS 解析器不随 VPS 的 IP 改写. `system` 指运行客户端的设备,
服务器上的隔离测试不能证明大陆 Windows 的系统 DNS 与冷启动行为, 仍须实际验收.

字段语义参考 [Mihomo DNS](https://wiki.metacubex.one/config/dns/),
[TLS](https://wiki.metacubex.one/config/proxies/tls/) 与
[Cloudflare 代理状态](https://developers.cloudflare.com/dns/proxy-status/).

## 服务包分流

从仓库根目录运行 `bash ai_stack/ai-stack-setup.sh`，进入「AI 服务栈管理 → 配置查询与修改 → Clash 订阅管理 → [10] 服务包分流」，选择全局默认或单份订阅。第一级按渠道统计包数，只显示编号、包名和当前渠道数字。第二级直接编辑包内规则。规则继承所在包的渠道，不增加客户端选择组。

| 渠道 | 名称 | 作用 |
| --- | --- | --- |
| 1 | 高速 | 使用订阅已有的「高速」选择组 |
| 2 | VPS 节点 | 使用「VPS 节点」选择组 |
| 3 | 默认 | 沿用模板和该包已有的默认路由语义 |
| 4 | 直连 | 使用 DIRECT |
| 5 | 静态 IP | 使用已有的「静态IP」选择组 |

| 包编号 | 服务包 | 内置渠道 |
| --- | --- | --- |
| 1 | AI 服务 (`ai`) | 5 |
| 2 | 流媒体 (`streaming`) | 1 |
| 3 | 开发与下载 (`dev`) | 1 |
| 4 | 支付与金融 (`banking`) | 3 |
| 5 | IP 检测 (`ip`) | 5 |
| 6 | 国内服务 (`direct`) | 4 |
| 7 | Windows (`windows`) | 4 |

**编辑与保存**

在支持方向键的终端中用 ↑↓ 或翻页键选择，回车在底栏编辑，Esc 取消当前输入。长列表随光标滚动。快捷命令按空格分隔，字母不区分大小写，输入后回车。星号标记暂存修改。空闲时阻塞等待按键，退出时恢复终端。未启用交互终端时支持同样的整行命令。

| 位置 | 输入 | 操作 |
| --- | --- | --- |
| 一级 | `5 1` | 将 IP 检测改为高速，其他包保持原渠道 |
| 一级 | `2 E` / `2 R` | 进入流媒体规则列表 / 恢复该包的渠道和规则 |
| 二级 | `12 E` / `5 S example.org` | 编辑第 12 条 / 将第 5 条改为后缀匹配。已有相同规则时拒绝重复 |
| 二级 | `5 K` / `A S example.com` / `5 X` | 保留值改类型 / 增加后缀 / 删除第 5 条 |
| 两级 | `R` | 一级恢复全部包的渠道和规则，二级只恢复当前包的规则列表。全局恢复内置值，单订阅恢复继承 |
| 两级 | `S` / `0` | 统一保存全部暂存项 / 返回。二级返回时保留修改，一级有改动时须明确确认丢弃 |

D 为精确主机，S 为域名后缀，K 为关键词，4 和 6 分别为 IPv4 和 IPv6 CIDR。编辑器校验域名、地址族、掩码、重复规则、跨包网段冲突和固定直连。精确例外优先，后缀按包含关系排序，关键词靠后，地址规则使用 `no-resolve`。输入 `12 3` 会按第 12 个包处理，当前只有七个包，越界会报错。包内无独立渠道。

`defaults.yaml` 的 `defaults.pack_routes` 和 `defaults.pack_rules` 分别覆盖内置渠道与规则。单份订阅在 `subs.yaml` 逐包覆盖全局，缺键即继承。修改列表时保存该包完整列表，空列表表示清空。保存只提交分流字段，在锁内重新读取账本，拒绝覆盖其他会话已保存的分流变化。打开菜单和移动光标不触发渲染。存量独立 `social` 设置会停止发布，须先确认与 `streaming` 合并后的目标。旧版静态包清单若不同于已核对的 AI 和 IP 检测组合，也要先审阅。

**首条命中与缺组处理**

- Telegram 以 `K telegram` 及 6 条 IPv4、3 条 IPv6 网段跟随流媒体包，与 YouTube、Twitter/X、Facebook、Instagram 共用渠道。`t.me`、`telegra.ph`、`telesco.pe` 和 `tdesktop.com` 不含该关键词，按其他规则匹配。未开通高速、已关闭或选择的组不存在时，流媒体回到本订阅主代理组。显式选择其他可用渠道时整个包一起切换。
- 缺组的订阅列出不可用渠道，编号固定。AI 和 IP 检测无静态组时按原模板处理，保留模板中 OpenAI、Anthropic 的主代理规则。支付与金融默认交给模板。国内服务与 Windows 选择默认时走主代理，目标组不可用时保留直连。开发下载端点的例外见下表。
- 国内服务含豆包、DeepSeek、东方财富、天眼查及华住，东方财富使用 `K eastmoney` 和 `S dfcfw.com`。关键词匹配域名任意位置，包括无关域名中的同一字符串。Windows 限于联网探测、更新及商店目录和下载端点，Office 与登录规则沿用模板。
- 「高速」默认选「VPS 节点」，拥有静态或外购组时可在组内选择。静态组的说明项使用 VPS 出口，实际使用静态出口时应保持原静态节点选中。仅更新规则不会改节点与组成员，说明项在下一次完整生成时更新。
- 固定直连不计入包数。仅生成本机已核验的 SSH 公网 IPv4，另含服务商后缀 `dmit.io`、`bwh81.net`、`bandwagonhost.com`、`64clouds.com`，以及精确主机 [Vultr](https://my.vultr.com/)、[DigitalOcean](https://cloud.digitalocean.com/)、[Akamai Cloud](https://cloud.linode.com/)、[Hetzner](https://console.hetzner.com/)。
- 固定直连覆盖六种远控工具的域名后缀。包括 [ToDesk](https://www.todesk.com/helpcenter/solo-63.html) 的 `todesk.com`、[向日葵](https://sunlogin.oray.com/news/51343.html) 的 `oray.com` 和 `oray.net`、[AnyDesk](https://support.anydesk.com/v1/docs/firewall) 的 `anydesk.com`、[TeamViewer](https://www.teamviewer.com/en/global/support/knowledge-base/teamviewer-remote/troubleshooting/ports-used-by-teamviewer/) 的 `teamviewer.com`、[RustDesk](https://github.com/rustdesk/hbb_common/blob/main/src/config.rs) 的 `rustdesk.com` 和 [RayLink](https://www.raylink.live/) 的 `raylink.live`。后缀匹配不会将 `autodesk.com` 或 `toray.com` 纳入。应用直接连接 IP、自建中继或其他域名时仍按原有规则处理。
- 环回与私网保留 `127/8`、`10/8`、`172.16/12`、`192.168/16`、`::1/128`、`fc00::/7` 和 `fe80::/10`。移除整段 Apple、共享地址、Fake-IP 和组播直连。局域网发现只在指定组播目的和 UDP 端口保留 mDNS、LLMNR、SSDP。使用 [Tailscale 等共享地址组网](https://tailscale.com/docs/reference/reserved-ip-addresses) 时，先检查个人路由和必要的特定直连例外。
- 订阅 YAML 的 `rules` 以注释分段。解析后按[首条命中](https://wiki.metacubex.one/config/rules/)执行，客户端规则页可搜索域名、网段和目标。客户端的个人前置规则仍可能先命中。刷新订阅不重新探测管理地址，首次安装和迁移先完成[本机登记](#每台服务器独立登记-ssh-入口)。

开发包保留 GitHub 的现有分流，并为以下下载服务生成独立规则。

| 用途 | 精确域名或下载专用后缀 |
|---|---|
| npm 软件源 | `registry.npmjs.org` |
| pip 软件索引与安装文件 | `pypi.org`、`files.pythonhosted.org` |
| PyTorch CPU / CUDA 等 wheel | `download.pytorch.org` |
| Hugging Face Xet | `cas-server.xethub.hf.co`、`cas-server.xethub-eu.hf.co`、`transfer.xethub.hf.co`、`transfer.xethub-eu.hf.co` |
| Hugging Face LFS | `cdn-lfs.hf.co`、`cdn-lfs-us-1.hf.co`、`cdn-lfs-eu-1.hf.co` |
| Hugging Face CDN | 后缀 `aws.cdn.hf.co`、`us.gcp.cdn.hf.co`，包含各自的区域子域 |

这些下载规则采用本订阅的开发包出口。选择默认或所选组不可用时，下载走订阅主代理组，先于地域与兜底规则匹配。模板中优先的直连和拒绝例外仍生效。`pip install openai` 的索引和 wheel 走开发包，运行时访问 `api.openai.com` 走原有 AI 分流。Hugging Face 网页、登录、Hub 元数据与在线推理沿用原规则。Xet 的 CAS 域名同时承载上传和下载，两种请求共用该域名的出口。[Hugging Face 下载说明](https://huggingface.co/docs/hub/models-downloading#downloading-behind-a-proxy-or-firewall) · [官方域名清单](https://huggingface.co/.well-known/meta.json)

订阅管理的 `add` 和 `edit` 支持 `--speed-group off` 或 `--speed-group on`。未显式设置的已有订阅沿用已发布的高速组状态；首次生成的新订阅沿用原有开组默认值。

在已部署目录中可用同一入口查询和发布客户端配置。仅更新规则时沿用节点、分组和 DNS。

```bash
python3 clash_subs.py --base . pack-routes
python3 clash_subs.py --base . pack-routes --name NAME
python3 clash_subs.py --base . pack-routes --set streaming speed
python3 clash_subs.py --base . pack-routes --name NAME --set ai inherit
python3 clash_subs.py --base . pack-routes --apply
```

`--set` 保存后重新生成当前范围内订阅的规则，全局修改不会覆盖已有的订阅级选择。
`--apply` 用当前设置更新已有订阅的分流, 可加 `--name NAME` 限定单个订阅。
发布复用已有节点, 无需触发统计或 IP 质量刷新, 客户端更新订阅后生效。

## 节点命名统一规范(物理节点)

```
[自建/静态/外购](宅/机-%d)[anno] 国旗 国家·城市 (IP)
└─ 类别 ──┘└── 风险后缀 ─┘└备注┘└── geo 标签 ──┘ └ IP ┘
```

**段位含义**:

| 段位 | 取值 | 关闭后 |
|---|---|---|
| 类别 | `[自建]` / `[静态]` / `[外购]` | 不可关 |
| 风险后缀 `(宅/机-%d)` | `宅`/`机` + 风险分 0-100 (越小越好) | 显示为空,该段消失 |
| 备注 `[anno]` | 静态 IP 资源可选(中英文/数字/空格/-_, ≤12 字符) | 资源未填则不显示 |
| geo 标签 | `🇺🇸 美国·洛杉矶` | 查询失败时退化为 server 字符串 |
| IP `(xxx)` | 实测出口 IP | 显示为空,该段消失 |

**示例**(全开 / 关风险 / 关 IP / 都关 / 带 annotation):

```
[自建](机-66) 🇺🇸 美国 · 洛杉矶 (192.0.2.10)
[自建] 🇺🇸 美国 · 洛杉矶 (192.0.2.10)
[自建](机-66) 🇺🇸 美国 · 洛杉矶
[自建] 🇺🇸 美国 · 洛杉矶
[静态](宅-0)[好用1] 🇺🇸 美国 · 洛杉矶 (198.51.100.20)
```

**静态 IP 资源录入格式**:

```
[annotation:]host:port:user:password   # 4 或 5 段
[annotation:]host:port:password        # 3 或 4 段(无认证用户名)
```

冒号段数自动判别:第 2 段是不是合法端口数字。`annotation` 仅出现在节点名前置标签,**不进去重键**(同一个 socks5 资源不同 annotation 仍算重复)。

## 三类节点的处理差异

| 类别 | server 含义 | 真实出口 IP 来源 | 评分 | 命名生成 |
|---|---|---|---|---|
| `[自建]` | VPS 域名/IP | VPS 本机 `curl ipify`(直发) | ✓ | 自动 |
| `[静态]` | 客户端: 自建 VPS 入口; 资源池: socks5 入口(IP 或域名) | `curl --socks5-hostname` 走远端 socks5 测 ipify | ✓ | 自动 |
| `[外购]` | 机场 anytls/vless/... 入口 | 协议私有,无法实测 | **✗ 不评分** | 沿用机场原 name,仅加 `[外购] ` 前缀 |

**外购例外说明**: 外购协议是 anytls/vless/vmess 等私有协议,Python 无法直接连。若强行按 server 字段查 quality,得到的是入口 LB 而不是真实落地,误差大。因此**外购组始终不参与评分**,节点名沿用机场原始 name。

## 信息节点(不参与排序/评分)

`[自建]`/`[静态]` 的信息节点由我们生成(显示在组首):

- `[自建] 剩余流量:xx GB`
- `[自建] 距离下次重置:xx 天`
- `[自建] 套餐到期:YYYY-MM-DD`
- `[静态] 服务包: ai,ip` (显示该订阅当前指向静态 IP 的包)
- `[静态] 关键词: (无)`

`[外购]` 的信息节点由机场塞在 yaml 里(name 含关键词 `剩余/流量/重置/到期/倍率/套餐/公告/续费/官网/距离/工单/客服/群组/网址/域名/节点信息`),识别后置顶,不评分不排序。

## 排序规则

每组组内顺序:

```
信息节点(原序) → 真实节点(按风险升序,失败排末尾)
```

组之间顺序:`自建 → 静态 → 外购`。

## 缓存机制

| 文件 | 用途 | TTL |
|---|---|---|
| `.ip_geo_cache.yaml` | 地理位置(国旗/国家/城市) | 7 天,失败 1h |
| `.ip_quality_cache.yaml` | 风险分 + 类型(宅/机) | 24 小时,失败 1h |

- 缓存键统一是 IP(域名先 DNS 解析后用解析结果)
- 进程内 `_ip_*_memo` 同一次 render 同一 IP 只查一次
- 出口 IP 探测内存级缓存(`_exit_ip_memo`),render 进程结束即丢

## 配置开关(defaults)

```yaml
quality_check_enabled: off      # 风险检测总开关
quality_check_for_self: on      # 检测 [自建]
quality_check_for_static: on    # 检测 [静态]
# 外购不评分,无独立开关
quality_source: free            # free=proxycheck 匿名 / scamalytics
scamalytics_url: ""             # scamalytics 完整 URL(优先于 proxycheck)
proxycheck_api_key: ""          # 空走匿名 100/天,有 key 1000/天
exit_ip_show_enabled: on        # (IP) 显示总开关
exit_ip_show_for_self: on       # [自建] 末尾 (IP)
exit_ip_show_for_static: on     # [静态] 末尾 (IP)
```

通过 `howe.sh → Clash 订阅管理 → IP 检测` 子菜单可视化配置。

## 关键文件

| 文件 | 职责 |
|---|---|
| `clash_subs.py` | 订阅 CRUD + 渲染 + nft 差分入账 + enforce 限流 |
| `clash_subs_stats.py` | systemd timer 驱动的轮询执法流水线 |
| `clash_subs_serve.py` | HTTP 服务(127.0.0.1:13888),客户端拉取时触发防抖 stats |

## 菜单风格约定

`ai_stack/clash.sh` 里的所有菜单按以下三种风格之一实现,新增菜单优先复用现有助手 (`_clash_field_loop` / `_clash_field_originals_from` / `_quality_get` / `_quality_set` 等),不重写。

### 风格 A — 动作型主菜单

每行 = 一个独立动作(列出 / 添加 / 删除 / 替换 / 清空)。选号进入子流程,完成后回主菜单。

适用: 一组互相独立、各自有完整流程的操作。范例: `_clash_menu_static` (静态 IP 资源管理)、订阅管理顶层。

### 风格 B — 批量字段编辑器

每行 = 一个**字段**,显示当前值或 `[修改] 暂存值`。选号编辑 → 暂存到 `_values[]` → `[0/回车]` 才批量提交,`[N]` 放弃。

适用: 多个字段一起改、需要预览所有改动后再保存的场景。范例: `_clash_menu_defaults` / `_clash_menu_add` / `_static_menu_strategy`。**助手**: `_clash_field_loop`。

### 风格 D — 立即生效字段表

每行 = 一个字段(状态展示),选号立即写盘,主菜单重绘新值,无暂存。

适用: 多个独立开关或配置项,改一项立即看到效果,误改可立刻反向操作。范例: `_clash_menu_quality` (IP 检测)。

**字段三种类型对应不同操作语义**:

| 类型 | 选号后 | 例子 |
|---|---|---|
| 布尔 | 立即 toggle (on↔off),不弹子界面 | 评分总开关 / 自建评分 |
| 枚举 | 弹子选择器([1] 选项A [2] 选项B),选完即写 | 数据源 (free / scamalytics / lookup_scrape) |
| 文本 | 弹单行输入提示;空回车=不变,`-`=清空,文本=保存 | scamalytics URL / proxycheck key |

**字段值的展示**:

- 布尔: `${G}on${N}` / `${DIM}off${N}` 颜色区分
- 枚举: 当前值原样显示
- 文本(可能较长): 统一用 `(已配置)` / `(未配置)` 简化,不暴露原文

### 通用约定

- 进入菜单先调 `_xxx_print_overview` 或表头,显示当前关键状态
- 退出键: `[0 / 回车]` 返回上层 + `[q]` 退出整个订阅管理菜单 (复用 `_STATIC_QUIT` 模式,变量名按菜单命名)
- 操作动作(非字段): 用字母编号区分字段编号 (例: `[c] 清空缓存`)
- 字段编辑器或子选择器**不允许**用户输入字符串确认布尔值;布尔即 toggle


### 每台服务器独立登记 SSH 入口

先在服务商控制面核对这台机器的公网 IPv4 或 NAT 端口映射，再通过独立管理通道核实连接到预期主机。出站探测、节点域名、订阅域名和 CDN 都不能证明 SSH 入口。每台机器单独操作，不从迁移包复制登记，也不把实际地址提交到仓库。

在仓库根目录执行以下命令。变量 `SSH_IPV4` 由操作者填入**已经核验的入口**。两种登记方式只选一种，登记本身会更新已有订阅。

```bash
# 普通入口，要求本次 VPS_IP 发现与已核验入口一致
bash ai_stack/ai-stack-setup.sh clash-ssh --confirm "$SSH_IPV4"
# NAT 映射，要求独立核验映射，仍须成功发现有效的公网 IPv4
bash ai_stack/ai-stack-setup.sh clash-ssh --nat "$SSH_IPV4"
# 只核对，随后按需只重新生成现有订阅的规则
bash ai_stack/ai-stack-setup.sh clash-ssh --check
bash ai_stack/ai-stack-setup.sh clash-ssh
```

- 入口复用 `lib/public_ip.sh` 的 IPv4 探测。普通模式发现漂移、两种模式探测失败或输入非法都停止发布。NAT 模式保留已核验的映射地址，映射变更后必须重新核验并登记。脚本不会猜测新入口。
- 默认输入为订阅目录的同级文件 `/opt/ai-stack/clash.ssh-ipv4.yaml`，权限 0600。只保存 `address` 和是否独立核验 NAT 映射的 `nat` 布尔值。实验环境可在 `clash-ssh` 后先给 `--base DIR`，对应 `DIR.ssh-ipv4.yaml`。输入、发布目录和备份不得进 Git。
- 空机先准备 Python 3、PyYAML 和 curl，再登记。安装、重新生成安装配置及迁移激活都须先核对目标机输入。目标迁移预演仅借用目标机输入生成候选，准备与激活时再次比对输入摘要。旧机的输入随旧机保留。运行脚本有差异时先审阅和合并，禁止以仓库整文件覆盖。首次接入已有订阅前要保留全部原产物，缺少节点或分组时停止。
- SSH 规则在每份订阅首位，格式为 `IP-CIDR,<当前入口>/32,DIRECT,no-resolve`。服务端例外以 `template.yaml` 为准，手写同址规则在地址变化后仍保留。先核对仅存在于旧产物的手工规则并将必要的服务端例外放回模板。不要直接编辑可再生的输出。仅重生成沿用已发布的节点、分组和 DNS，不重载服务，不刷新出口或质量信息。
- 按需刷新和 `render --all` 读取已经登记的输入，不发起 SSH 地址发现。没有有效输入就不生成新的订阅。刷新失败会记录错误，保留完整的旧快照。HTTP 200 可能是旧快照，必须解析每份 YAML 对比规则和实际目标。
- 写入与计量共用锁顺序。所有候选都生成并回读后才逐项原子替换，发布后再逐份回读，失败时逆序撤销。强制中断或回退失败遗留 `.clash-publish/` 时暂停发布。仓库配套下载服务也会拒绝混合快照，异步计量版仍可读取已有产物，目录中 `destinations.yaml` 按零起始编号对应旧文件 `N.old`。先隔离写入，核对并恢复完整备份，确认输入与每份产物一致后再移走残留目录。不得直接删掉标记继续发布。

### 仅分流发布与恢复

已有线上计量实现时使用 `ai_stack/clash_routes_release.py`。先对照管理仓库与运行目录内的生成、统计、下载三脚本。分别在两个原生成器上合并分流改动，再用运行版本对应的计量和下载程序隔离验证。发布入口更新清单指定的管理脚本、两份独立候选生成器、主机登记和现有订阅的规则，按需同步模板中的主域直连规则，不调用菜单 [7]，不替换计量、下载程序或重启服务。

首装用安装时的 `DOMAIN` 生成主域及子域直连。已有模板默认不扩大直连范围。要从 `vps.example.com` 扩展到自有的 `example.com`，在下面的 `inputs` 数组中加入 `--direct-domain example.com`。预检要求完整站点与主域匹配，只替换模板中唯一对应的直连规则。DNS 解析策略、Caddy 核验及下载仍使用完整订阅主机。原模板有冲突时停止发布。回退会一并还原模板，保留后来修改的配额和新增用量。

候选目录按发布脚本的 `CODE` 列表放文件，`runtime/clash_subs.py` 是保留现用计量的版本。独立核对后提供 JSON 清单。字段 `installed` 按 `CODE`、`PROTECTED` 和 `host` 记录当前文件的 SHA-256，未安装的新文件填 `null`。`candidates` 记录各候选文件摘要，`core` 记录已验证 Mihomo 的摘要。清单和备份只放私有目录。普通 SSH 直连场景必须同时匹配客户端已核实的数字入口、当前连接的服务端地址及本次公网探测。NAT 映射不使用这一自动发布路径。

```bash
release=(python3 -B "$source/ai_stack/clash_routes_release.py" --repository "$repo")
inputs=(--source "$source" --baseline "$baseline" --core "$mihomo" --core-dir "$core_dir")
printf '%s\n' "$SSH_IPV4" | "${release[@]}" check "${inputs[@]}"
# 确认核对范围与回退入口后执行
printf '%s\n' "$SSH_IPV4" | "${release[@]}" publish "${inputs[@]}"
# backup 取本次 BACKUP 输出的目录名
"${release[@]}" check-restore "$backup"
"${release[@]}" verify --backup "$backup" --wait-refresh 180
# 仅在需要恢复时执行
"${release[@]}" restore "$backup"
"${release[@]}" verify
```

预检先用原生成器复算已发布规则，发现仅存在于发布文件中的手工差异就停止。新候选逐一通过 Mihomo 解析、重复生成和非规则字段比较。发布前在统计锁和目录锁内复核摘要，创建独立私有快照并回读，每次单独保存，不轮换旧备份。发布中断后若有 `routes-pending`，先核对其记录的回退点，执行 `check-restore` 和 `restore` 后再验证，禁止直接删标记。恢复会反向更新受管脚本和规则，不用旧订阅文件覆盖新的节点及流量信息，后续已有独立改动时拒绝过期回退。

`verify` 从模板和 Caddy 确认原站点，在原 HTTPS 地址核对实际响应正文和计量头。加 `--all-sites` 时也核对当前主域的站点。加 `--origin` 只经本机 Caddy 检查源站，仍严格验证每个主机名和证书链，必须单独报告公网结果。指定 `--backup` 时还对比规则摘要及当前管理入口。轻量计量版异步刷新在运行目录的 `.render-*` 私有副本生成，使用所属运行目录的本机登记。指定 `--wait-refresh` 时必须观察到全部产物被重新生成，超时不算成功。真实客户端的个人覆写、当前选中节点、实际出站与境外访问仍需单独验收。

### 上线前验收和回退

1. 先备份目标机的登记文件、生成器、统计和下载脚本、模板、配置与全套订阅产物。在私有副本逐一审阅 `clash_subs.py`、`clash_subs_stats.py` 和 `clash_subs_serve.py` 的线上差异，尤其保留差分入账、周期重置、超限和到期停用、告警与下载响应头。逐项合并后再验。不要使用订阅菜单 [7] 或整包安装替代合并。
2. Linux 隔离环境运行 `bash tests/public_ip.sh`、`bash tests/lifecycle.sh`，再运行 `python3 -m unittest discover -s tests -p 'test_*.py' -v`。在仅回环网络的独立 Linux 环境可将 `HOWE_TEST_MIHOMO` 与 `HOWE_TEST_MIHOMO_DIR` 指向测试内核与离线 GEO 数据目录，`HOWE_TEST_CLASH_RUNTIME` 指向已审阅且不含生产数据的异步计量运行脚本副本。使用独立的 Mihomo 配置目录逐份执行 `mihomo -t -d "$TEST_DIR" -f "$CANDIDATE"`。确认订阅入口、节点、DNS、其他规则和计量没有意外变化。
3. 经批准后逐机登记，核对每条原订阅的完整 YAML。再次按需刷新，复核 SSH 首条规则、旧址清理、精确例外、流媒体内各站点的共同出口。使用隔离客户端验证域名、IPv4 和 IPv6 首条命中与实际出口，再验证原节点与静态出口。失败时在写锁保护下成套恢复原脚本、登记和产物，保留发布后新增的流量账本与计数器，不用旧账本覆盖新用量。再次从原订阅逐份验证。

### Windows 本机管理地址直连

以下示例中的域名应替换为个人管理域名，只放在隔离客户端的个人覆写中，置于宽泛代理和 MATCH 前。它匹配域名及子域名，不匹配 SSH 别名，不展开任何 DNS 或 CDN 地址。

```text
DOMAIN-SUFFIX,example.com,DIRECT
```

保留现有手工 SSH 应急直连及其他个人覆写。SSH 别名中的 HostName 如果仍指向旧 IP，须单独核验并更新，刷新订阅不会修改它。先备份本机覆写，在隔离副本中检查域名和子域名命中 DIRECT、无关域名及现有例外不变。回退时只撤掉新增行或恢复原副本。个人规则不上传服务器。
