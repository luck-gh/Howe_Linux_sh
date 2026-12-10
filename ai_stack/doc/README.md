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

## 轻量计量、订阅生成和整机额度

`clash-subs-stats.timer` 每 10 分钟触发原有 oneshot。它依次检查订阅与整机账本的计划到期时间，分别记录最后成功时间和错误。晚到或错过多轮时各补采一次，保留原计划时间网格。`bash howe.sh clash-meter --status` 查看调度和限额结果。限额显示「未生效」时，以现场回读重新确认。

订阅账本把端口基线和入账字节一并写入 `subs.yaml`，首次使用旧数据时读取已有 `.nft_state.yaml`。账期交界且无法分配的差额计入总量和待校准项，人工停用独立于到期和超额。两方向防火墙均按 `disabled_ports` 执行，计量路径不运行 YAML 渲染、外购查询或节点探测。

原订阅 HTTP 服务把定时和按需触发合并到一个串行生成线程。只有渲染进程使用 `nice +10`。捕获输入和发布时短暂持有计量锁，联网在锁之外。拉取先返回上次完整生成的 YAML，用量响应头读取当前订阅账本。生成或并发校验失败时保留上次文件。每日时间仍使用服务器时区和原设定。

整机账本读取 `eth0` 的 RX/TX，与订阅计量独立。`bash howe.sh clash-host-meter status` 查看样本和待校准原因；`sample` 可在计划重启或账期交界补采。`calibrate` 要求同一时点的面板和网卡样本、额度字节与单位、计费方向、确切账期和时区。跨期漏采或突然重启时保留可证实流量并标为待校准。只有 Howe 订阅的「VPS 节点」组首显示整机余额。

双向套餐的面板只显示下次重置日期时，可用 `bash howe.sh clash-host-meter estimate`。先用 `sample` 取得同期最新样本，再传 `--sampled-at`、`--used-bytes`、`--quota-bytes`、`--unit`、`--direction both` 和 `--reset-date YYYY-MM-DD`。Howe 显示带采样时刻的估算余额，后续叠加可验证的同代网卡差额。任何民用时区可能进入重置日期后，停止显示本期估算，保留待分配字节，等面板复核账期。

上线入口为 `bash howe.sh clash-meter-release preview`。核对候选摘要，验证独立管理和备用线路并交付下列恢复命令后，才用 `apply` 启动保护期。保护期暂缓计量定时器，原订阅 HTTP 会短暂重启。试运行期间暂停手工设置订阅、手工入账和校准。大陆客户端、备用线路及原订阅均通过后使用 `accept`。需要手工恢复时，从独立控制台的 root shell 执行以下命令。

```bash
/usr/bin/python3 -B /var/lib/howe-clash-meter-release/rollback.py rollback
```

自动回退独立于 SSH。若服务器在保护期自行重启，通过控制台执行该恢复命令。`status` 可查保护期、备份和恢复点。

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

从仓库根目录运行 `bash ai_stack/ai-stack-setup.sh`, 依次选择「AI 服务栈管理 → 配置查询与修改 → Clash 订阅管理 → [10] 服务包分流」, 再选择全局默认或某个订阅, 设置该服务包的出口。

| 服务包 | 内置默认 |
|---|---|
| AI (`ai`)、IP 查询 (`ip`) | 静态 IP (`static`) |
| 流媒体 (`streaming`)、开发 (`dev`) | 高速 (`speed`) |
| 金融 (`banking`)、社交 (`social`) | 默认代理 (`default`) |

`defaults.yaml` 的 `defaults.pack_routes` 逐包覆盖内置默认, `subs.yaml` 各订阅的
`pack_routes` 再逐包覆盖全局。订阅选择「继承全局默认」会移除该包的订阅级覆盖。

「高速」默认选「VPS 节点」, 有「静态IP」或「外购」组的订阅还可手动选这些组。
四个出口组齐全时, 客户端组列表和主代理组中的出口选项依次为「VPS 节点」「静态IP」「高速」「外购」。
主代理组也可选择「高速」。选中子组后, 流量使用该子组当前选项。
要使用实际的静态出口, 在「静态IP」组选择具体静态节点; 组首的服务包说明项使用 VPS 出口。
选「默认代理」的包沿用模板规则。
选「静态 IP」但订阅没有可用静态组时, 该包也沿用模板规则。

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

在已部署目录中可用同一入口查询和发布客户端配置。

```bash
python3 clash_subs.py --base . pack-routes
python3 clash_subs.py --base . pack-routes --name NAME
python3 clash_subs.py --base . pack-routes --set streaming speed
python3 clash_subs.py --base . pack-routes --name NAME --set ai inherit
python3 clash_subs.py --base . pack-routes --apply
```

`--set` 保存后发布受影响的已有订阅, 全局修改仅影响继承该包的订阅。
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
| `clash_subs_stats.py` | 同一个 systemd oneshot, 独立调度端口和整机计量 |
| `clash_port_meter.py` | nft 端口基线、原子账本和限额回读 |
| `clash_host_meter.py` | eth0 的原始计数、账期和面板校准 |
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

