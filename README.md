# 云汐雷达 Yunsea 多服务器集群

这是独立的集群项目，使用中央面板调度多台雷达节点。现有单机项目与数据目录保持独立。

## 组件与流程

- 用户使用开通卡密创建雷达，并在 `/renew/pay` 使用在线支付续期实例。旧公开路径 `/renew` 会重定向到在线续期页。
- 中央控制器提供管理员面板、卡密兑换、节点登记、调度和到期清理。
- 管理员可生成开通卡密，卡密首组固定使用 `CRE` 加有效天数，并补齐到七位，后面三组各四位大写字母或数字。例如 30 天卡密为 `CRE30XX-XXXX-XXXX-XXXX`，365 天为 `CRE365X-XXXX-XXXX-XXXX`。客户可在 `/` 开通雷达，在 `/renew/pay` 在线续期。管理员可以在“续期实例”页面填写天数进行人工续期。在线续期成功后，未到期实例从原到期时间延长，已到期实例从当前时间续起并尝试恢复原容器。
- 管理员的“续期实例”页面输入完整开通卡密正文和天数，不需要查询数据库内部记录 ID。卡密必须已兑换并关联到仍存在的雷达实例。
- PostgreSQL 保存节点、一次性注册码、卡密摘要和实例状态。卡密使用 `LICENSE_HASH_KEY` 生成 HMAC 摘要用于兑换校验，并使用 Fernet 加密保存副本供管理员在卡密列表查看和复制，数据库不保存卡密明文。此密钥必须长期保留，否则现有卡密无法校验或解密。旧版本已经生成、数据库仅保存摘要的卡密不能恢复原文。Docker named volume `postgres-data` 保存数据库文件。
- Caddy 提供中央面板 HTTPS 和证书续期。中央控制器本身只在 Docker 网络中监听。
- 每台雷达节点运行 `node_agent.py` systemd 服务。节点代理提供健康检查、资源心跳、实例创建、查询、删除和流量接口。
- 管理员从中央面板登记节点并生成 15 分钟有效的一次性注册码。注册码绑定节点 ID 和 API 地址。首次登记成功后，完全相同的注册码请求可在 2 分钟内重试取回已签发凭证，以恢复响应丢失；换节点、换 API 地址或超过重试窗口都会被拒绝。节点凭证写入中央控制器的 `node-secrets.json`，数据库保存凭证摘要。
- 节点每 30 秒向中央面板发送心跳，包含 CPU 负载、内存、磁盘和实例数。中央控制器每 60 秒检查节点 API。节点只有在启用调度、心跳新鲜且 API 探测成功时参与调度。内存或磁盘使用率达到 95% 的节点暂停接受新实例，排空节点继续运行已有实例。
- 自动兑换先从健康、参与调度且有容量的节点中选择数值最小的优先级，再在同优先级节点内优先匹配管理员配置的客户端 IP/CIDR，并按实例数与容量比例选择节点。管理员可设置 1–9999，数字越小越优先；现有节点和新接入节点默认是 1，同优先级继续使用原有的网段及负载分配规则。用户手动选择的节点不受优先级限制。节点在配置端口范围内随机选择空闲端口，并在冲突时重试。新容器启动后需确认运行状态，启动失败会清理该容器。
- 客户可在兑换页使用自动调度，或选择一个在线且有容量的节点。节点选择卡片只展示节点名称、带宽占用百分比和带宽上限，不展示节点域名、IP、内存、速率或实例数。没有运行中的雷达容器时显示 0%；有容器时首个速率样本需等待下一轮约 30 秒的采样。节点列表资源与带宽占用每 30 秒刷新。
- 新建容器以主机端口命名，例如 `nexoradar-21559`。Agent 通过容器标签重试同一个实例，旧命名的容器仍可管理。
- 管理员可暂停或恢复已开通的雷达容器。暂停会停止 Docker 容器，但卡密和到期时间保留，租期继续计算。到期时已暂停的实例直接标记到期。删除卡密时，面板先请求节点删除对应 Docker 实例，节点确认后才删除实例和卡密数据库记录；节点不可达时保留记录并报告失败。运行总览分别统计未使用卡密和有效雷达实例。有效实例是未到期的开通实例，运行中或暂停都计入。已兑换的续费卡密不重复计为有效实例，已删除或撤销的卡密不计入未使用数量。
- 开通请求超时时，中央面板保留原实例 ID 并退避重试。客户可再次提交原卡密查询结果，租期从确认开通时计算。
- 管理后台浏览器每 15 秒刷新实例上传、下载速率显示，中央面板默认每 30 秒采集一次 Docker stats。节点采样过期或无法读取时，速率列显示采样状态。
- 到期任务每 30 秒检查实例。到期后先停止容器并保留端口、地址及面板记录，节点不可达时继续重试。确认停止后满 5 天，系统向节点发送删除请求并标记“容器已清理”，保留卡密与实例历史记录。清理成功后不能恢复原容器或按原地址续期。管理员在卡密与实例表中删除实例后，相应容器会被删除、端口释放、卡密撤销。

## 部署中央面板

先将面板域名解析到中央服务器，并允许公网 TCP 80 和 443。服务器需要 systemd、Docker Engine、Docker Compose 插件和 OpenSSL。进入本目录执行：

```bash
sudo bash ./deploy-controller.sh panel.example.com
```

首次部署会生成权限为 `0600` 的 `.env`，其中包含随机管理员密码和数据库密码。安装脚本会打印管理员密码。请保存密码，并将 `.env` 及数据库备份放在安全位置。再次部署会保留已有 `.env`，不会覆盖已有密码。不要把 `.env` 提交到 GitHub，仓库中的 `.env.example` 仅作配置模板。

`.env` 中的 `LICENSE_HASH_KEY` 和 `BACKUP_ENCRYPTION_KEY` 都是持久数据密钥。将 `.env` 加密备份到服务器以外的位置。卡密创建后不要更换 `LICENSE_HASH_KEY`，否则已有卡密无法再被验证。需要读取数据库或迁移快照时，必须使用创建备份时的 `BACKUP_ENCRYPTION_KEY`。管理员密码可以按常规方式轮换，数据库密码变更时需同步更新 PostgreSQL 凭证。

登录后可在管理面板的“账户安全”区域修改管理员密码。操作时需要验证当前密码，新密码使用 Argon2id 哈希并保存到持久化 `controller-data` 卷中的 `/data/admin-password.hash`，其他已登录会话会退出。保留 `controller-data` 卷，以便容器重建后继续使用新密码。首次部署和该文件不存在时，面板仍使用 `.env` 中的初始管理员密码或哈希。

## 易支付与雷达续期

雷达开通继续使用开通卡密。管理面板的“支付设置”页配置易支付 v1（MD5）或 v2（RSA），设置 30 天实例续期价格、用户承担的手续费、请求超时和回调地址。“支付订单”页单独显示最近的订单状态和网关流水。客户输入原开通卡密后可用支付宝或微信支付，付款成功会直接延长该卡密对应雷达实例的有效期，不会生成续费卡密。未到期实例从原到期时间延长，已到期实例从当前时间续起并尝试启动原容器。原容器已删除或节点不可达时，在线付款入口会拒绝建单或由网关重试通知，管理员可在“续期实例”页面人工处理。

订单金额由控制器从保存的套餐和手续费配置计算，浏览器提交值不会改变价格。异步通知必须通过签名、商户号、支付方式和应付金额校验，重复通知不会重复续期。历史支付订单仍保留原有卡密交付逻辑。

支付设置文件保存于持久化 `controller-data` 卷的 `/data/payment-settings.json`，权限为 `0600`。备份该卷时应把易支付密钥纳入同等保密保护。后台表单不回显密钥，空白输入会保留当前值。

真实收款需要将 `PUBLIC_URL` 配置为易支付服务器可访问的公网 HTTPS 面板域名，并确保 `PUBLIC_URL/payments/epay/notify` 能到达控制器。管理页面会显示当前异步通知和同步返回地址。WSL 的 `http://<WSL 地址>:8080` 适合本地浏览和开发，但不能作为真实支付回调地址，面板会阻止在非 HTTPS `PUBLIC_URL` 下启用在线支付。WSL Compose 覆盖文件默认开启本地模拟付款，在线续期页面会显示“模拟在线续期”按钮，可验证订单和实例续期流程，不会请求易支付或产生真实扣款。正式环境的 `compose.yaml` 不启用此模式。WSL 环境可在 `.env` 设置 `WSL_PUBLIC_URL=https://panel.example.com`，再由公网反向代理把该域名的回调请求转发到 WSL 的 8080 端口。准备切换为 WSL 上的真实易支付时，同时设置 `WSL_PAYMENT_TEST_MODE=0` 并配置易支付账号密钥。

“账户安全”页面还可修改管理员登录入口。默认入口为 `/admin`。自定义入口须以 `/` 开头，后接 5–64 位英文字母、数字、连字符或下划线。保存时须重新输入当前管理员密码并通过 CSRF 校验。新路径先作为待生效设置保存到持久化 `controller-data` 卷的 `/data/admin-login-path.pending`，当前会话继续使用原入口。退出登录时，新路径会应用并写入 `/data/admin-login-path`，之后管理页面均以新入口为前缀，例如入口 `/Yunsea` 对应节点页 `/Yunsea/nodes`、卡密页 `/Yunsea/cards`。未登录访问旧 `/admin` 页面会返回 404。保留 `controller-data` 卷并将这两个登录入口文件纳入备份。如果忘记自定义路径，可在项目目录运行以下命令删除当前及待生效设置并重启控制器，入口会恢复为 `/admin`。

```bash
docker compose exec controller python -c 'from pathlib import Path; Path("/data/admin-login-path").unlink(missing_ok=True); Path("/data/admin-login-path.pending").unlink(missing_ok=True)'
docker compose restart controller
```

也可在首次部署前用 Argon2id 配置管理员密码。更新镜像后可运行以下命令生成摘要：

```bash
docker compose exec controller python -c 'from argon2 import PasswordHasher; from getpass import getpass; print(PasswordHasher().hash(getpass()))'
```

将输出放入 `.env` 中的 `ADMIN_PASSWORD_HASH='这里填写完整摘要'`。使用单引号保留摘要中的美元符号。删除原 `ADMIN_PASSWORD` 配置并执行 `docker compose up -d --force-recreate controller` 后，用生成摘要时输入的密码登录。管理登录同一来源地址 5 分钟内最多尝试 5 次。

首次部署访问 `https://panel.example.com/admin` 登录。设置自定义入口后，使用“账户安全”页面显示的路径登录。若主机已有 Docker 网络使用默认子网，先修改 `.env` 中的 `EDGE_SUBNET` 和 `BACKEND_SUBNET`。给 `CADDY_IP` 和 `CONTROLLER_EDGE_IP` 在边缘子网内分别分配一个地址，并将 `TRUSTED_PROXY_CIDRS` 更新为新的 Caddy 地址，再启动服务。

常用检查命令：

```bash
docker compose ps
docker compose logs --tail=100 https controller postgres
curl -fsS -o /dev/null -w '%{http_code}\n' https://panel.example.com/
curl -fsS https://panel.example.com/health
```

`/health` 会执行 PostgreSQL 查询，返回控制器和数据库连接状态。发现失效连接时，控制器会尝试重连。

若服务器访问默认镜像仓库或 Python 软件源超时，可在 `.env` 中配置可访问的 `POSTGRES_IMAGE`、`CADDY_IMAGE`、`PYTHON_BASE_IMAGE` 和 `PIP_INDEX_URL`，或使用已配置镜像加速的 Docker。节点安装支持通过 `RADAR_BASE_IMAGE`、`RADAR_BINARY_URL` 指定所在机房可访问的镜像和二进制分发地址。

### 中央面板环境变量

`deploy-controller.sh` 首次运行会创建 `.env` 和随机密钥。除表中明确标为可选项外，不建议删除安装脚本生成的设置。

| 变量 | 默认值或来源 | 用途与保管要求 |
| --- | --- | --- |
| `PANEL_DOMAIN` | 部署脚本参数 | 面板 HTTPS 域名，DNS 必须指向中央服务器。 |
| `ADMIN_PASSWORD` | 首次安装时随机生成 | 管理员登录密码，属于秘密。`ADMIN_PASSWORD` 与 `ADMIN_PASSWORD_HASH` 必须至少配置一个。 |
| `ADMIN_PASSWORD_HASH` | 空 | 初始管理员密码的可选 Argon2id 摘要。面板保存的新密码位于持久化 `controller-data` 卷中，并优先使用。 |
| `ADMIN_LOGIN_PATH_FILE` | `/data/admin-login-path` | 当前管理员登录入口路径文件。位于持久化 `controller-data` 卷中，需随该卷备份。 |
| `ADMIN_LOGIN_PATH_PENDING_FILE` | `/data/admin-login-path.pending` | 待生效的管理员登录入口路径。退出登录时应用；位于持久化 `controller-data` 卷中，需随该卷备份。 |
| `POSTGRES_DB`、`POSTGRES_USER` | `nexoradar` | PostgreSQL 数据库名和用户。初始化后更改需要迁移数据库。 |
| `POSTGRES_PASSWORD` | 首次安装时随机生成 | PostgreSQL 凭证，属于秘密，需与数据库卷一起保管。 |
| `LICENSE_HASH_KEY` | 首次安装时随机生成 | 卡密 HMAC 密钥，属于长期秘密。卡密生成后不可更换，否则已有卡密无法验证。 |
| `BACKUP_ENCRYPTION_KEY` | 首次安装时随机生成 | 数据库备份及迁移快照的加密和校验密钥，属于长期秘密。必须保留与备份对应的原值。 |
| `DATABASE_URL` | 空 | 可选 PostgreSQL 连接 URI。设置后优先于 `PGHOST` 等分项连接变量，URI 中可能含数据库密码。Compose 默认不设置。 |
| `PGHOST`、`PGPORT`、`PGDATABASE`、`PGUSER`、`PGPASSWORD` | Compose 中为 `postgres`、`5432`、`POSTGRES_DB`、`POSTGRES_USER`、`POSTGRES_PASSWORD` | 控制器连接 PostgreSQL 的分项配置。仅在不用 `DATABASE_URL` 时读取，`PGPASSWORD` 属于秘密。 |
| `PUBLIC_URL` | Compose 中根据 `PANEL_DOMAIN` 设为 `https://...` | 对外面板根地址，生成节点安装和回调地址。开发默认值为 `http://localhost:8080`。 |
| `CONTROLLER_PORT` | `8080` | 控制器容器内 HTTP 监听端口，通常无需更改。 |
| `HEARTBEAT_MAX_AGE` | `120` 秒 | 心跳被判定为过期前允许的最长秒数。 |
| `TRUSTED_PROXY_CIDRS` | 本地回环地址和 Compose Caddy 地址 | 允许读取转发客户端 IP 的代理网段。更改 Docker 子网或代理时要同步更新。 |
| `NODE_SECRETS_FILE` | `/data/node-secrets.json` | 节点凭证文件路径。默认位于持久化控制器卷中，必须纳入备份。 |

Compose 的可选基础设施变量如下。默认静态 IP 与网络子网需要彼此匹配，若与主机现有 Docker 网络冲突，应同时调整子网、`CADDY_IP`、`CONTROLLER_EDGE_IP` 和可信代理网段。

| 变量 | 默认值 | 作用 |
| --- | --- | --- |
| `POSTGRES_IMAGE`、`CADDY_IMAGE`、`PYTHON_BASE_IMAGE` | `postgres:17-alpine`、`caddy:2-alpine`、`python:3.12-slim` | 替换 Compose 镜像来源。 |
| `PIP_INDEX_URL` | `https://pypi.org/simple` | 控制器镜像构建时使用的 Python 软件源。 |
| `EDGE_SUBNET`、`BACKEND_SUBNET` | `172.30.0.0/24`、`172.31.0.0/24` | Caddy/控制器边缘网络与 PostgreSQL 内部网络。 |
| `CADDY_IP`、`CONTROLLER_EDGE_IP` | `172.30.0.2`、`172.30.0.3` | 边缘 Docker 网络内的固定地址。 |
| `WSL_PANEL_IP` | 无 | 仅用于 `compose.wsl.yaml`，填写 WSL 内可从 Windows 访问的控制器 IPv4 地址。 |
| `WSL_PUBLIC_URL` | `http://<WSL_PANEL_IP>:8080` | 可选，填写代理到 WSL 控制器的公网 HTTPS 地址，用于真实支付回调。 |
| `TRAFFIC_SAMPLE_INTERVAL_SECONDS` | `30` | 中央面板读取各节点容器流量计数器的间隔，允许 15–300 秒。增大后可减少 Docker stats 采集开销，流量速率数据更新也会相应变慢。 |
| `WSL_PAYMENT_TEST_MODE` | `1` | WSL 默认使用无真实扣款的模拟付款。切换真实易支付时设为 `0`。 |

中央 `.env` 同时被部署、备份和恢复脚本读取。使用该文件中的 shell 风格引号时，请保持每行是有效的 shell 赋值，并继续将权限限制为 `0600`。

## 接入雷达节点

节点需要 Linux、systemd、出站 HTTPS 和可从中央面板访问的节点 API。自动安装会尝试通过系统包管理器安装 Docker，必要时调用 Docker 官方安装脚本，并要求 Docker Engine API 1.44 或更新版本。管理员在 `/admin` 填写节点 ID、名称、公网连接地址、节点 API 地址、实例容量、带宽上限、端口范围和可选的客户端 IP/CIDR，然后在目标节点执行生成的一次性安装命令。带宽上限缺省为 100 Mbps，可按节点实际线路填写 1–100000 Mbps。已登记节点升级后也可直接在节点列表修改该值。旧数据库中的节点升级时会先按 100 Mbps 初始化，部署后应按实际线路容量核对。

节点 API 默认监听 TCP 8081。推荐使用 WireGuard 等私网，让中央面板通过私网 HTTP 访问节点 API。填写私网 HTTP API 地址时，Agent 默认监听 `0.0.0.0:8081`，防火墙必须限制 8081 仅允许中央面板或 VPN 网段访问。公网节点使用 HTTPS API 域名。API 地址未指定端口或使用 443 时，Caddy 使用默认自动 HTTPS，尝试 HTTP-01 或 TLS-ALPN-01，因此需要公网 80/443 能到达节点。API 地址显式使用非 443 自定义端口（例如 `:8443`）时，安装器使用阿里云 DNS-01；节点不需要入站 80/443，只需让中央面板访问填写的 API 端口，并让域名解析到节点。DNS-01 分支会在节点 Docker 中构建带 AliDNS 模块的 Caddy。安装时会提示输入 Aliyun RAM AccessKey ID 和 Secret；建议创建只用于 DNS 记录管理的 RAM 用户，不要使用主账号密钥。凭据保存在节点 `/opt/nexoradar-cluster-node/aliyun-dns.env`，权限为 `0600`，并注入 Caddy 容器供证书续期使用。Caddy 证书和 ACME 状态保存在 `nexoradar-node-caddy-data` 卷，配置保存在 `/opt/nexoradar-cluster-node/api-proxy/Caddyfile`。默认从 `caddy:2-builder` 构建 AliDNS 插件，并使用 `goproxy.cn` 下载 Go 模块；如果该代理不可用，可通过 `CADDY_GOPROXY` 覆盖。若在 DNS-01 分支设置 `CADDY_IMAGE`，必须指向已包含 `dns.providers.alidns` 的自定义 Caddy 镜像。中央面板服务器兼作节点时，使用 Docker 网桥主机地址，例如 `http://172.30.0.1:8081`，安装脚本会跳过第二个 Caddy。雷达节点还需按端口范围开放客户访问端口。

接入命令按固定顺序包含中央面板 URL、注册码、节点 ID、节点名称、客户连接域名或 IP、节点控制 API URL。客户连接地址应解析到雷达节点。控制 API URL 也必须指向这台雷达节点的 Agent，例如私网 `http://10.8.0.2:8081`、公网 `https://zj2-api.example.com` 或 `https://zj2-api.example.com:8443`，不能填写中央面板自身的域名。公网 HTTPS API 的 A/AAAA 记录要指向节点；`:8443` 地址通过 AliDNS API 写入 DNS-01 临时 TXT 记录。

管理员生成的一次性安装命令会把注册参数作为脚本位置参数传入，包括控制器 URL、注册码、节点 ID、名称、客户连接地址和节点 API URL。注册成功后，凭证和 Agent 设置写入 `/opt/nexoradar-cluster-node/node.env`，文件含 `NODE_TOKEN`，应视为秘密并限制访问权限。管理员可在雷达节点列表配置自动调度优先级，数字越小越优先，范围为 1–9999。可调整的 Agent 变量如下。修改 `node.env` 后用 `systemctl restart nexoradar-node` 应用。

| 变量 | 默认值或来源 | 用途与保管要求 |
| --- | --- | --- |
| `NODE_TOKEN` | 中央面板注册时签发 | 节点 API Bearer 凭证，属于秘密。保留原值，不能提交到代码仓库或发给客户。 |
| `NODE_ID` | 注册时签发，缺省回退到主机名 | 中央平台中的稳定节点标识，不应手工改名。 |
| `NODE_PUBLIC_IP`、`NODE_PUBLIC_HOST` | 注册时填写的客户连接地址；后者缺省回退到前者 | 节点状态上报的外部 IP/域名。面板节点设置还可更新客户展示域名。 |
| `NODE_PORT_MIN`、`NODE_PORT_MAX` | `9000`、`25000` | 雷达容器可分配的主机端口范围，程序会限制在 9000–25000 之间。应确保云防火墙及系统防火墙开放所需 TCP 端口。 |
| `NODE_API_PORT`、`NODE_BIND_ADDRESS` | `8081`、`0.0.0.0` | Agent API 监听端口和 IPv4 绑定地址。公网监听时必须用防火墙限制来源。 |
| `CONTROLLER_URL` | 注册时签发的控制器 URL | 节点心跳上报目标。保持为中央面板可访问的地址。 |
| `RADAR_IMAGE` | `nexoradar:latest` | 创建雷达容器时使用的本地镜像标签。 |
| `RADAR_CPUS`、`RADAR_MEMORY_MB`、`RADAR_PIDS` | `0`、`0`、`0` | 每实例 CPU、内存 MiB、进程数上限；`0` 表示不设该项限制。设置正值时，最低分别为大于 0、64 MiB 和 8 个进程。 |
| `DOCKER_SOCKET` | `/var/run/docker.sock` | 节点 Agent 连接 Docker Engine 的 Unix socket，通常不应更改。 |
| `NODE_MIGRATION_STATE_DIR` | `/opt/nexoradar-cluster-node/migrations` | 迁移取消标记的持久目录。升级 Agent 时保留。 |
| `NODE_LEGACY_MAP` | `/opt/nexoradar-cluster-node/legacy-instances.json` | 导入单机旧容器时使用的容器 ID 映射文件。迁移后仍由原雷达节点 Agent 使用，必须保留在该节点；普通新部署无需设置。 |

节点首次安装时也可通过环境变量 `RADAR_BASE_IMAGE` 和 `RADAR_BINARY_URL` 替换基础镜像或雷达二进制下载源。这两个变量只影响安装阶段的镜像构建和文件下载，不会自动写入 `node.env`。默认二进制下载源需从节点服务器可访问。

新建实例默认不设置每容器 CPU、内存和进程数上限，实际可用资源由节点主机与 Docker 共同决定。可在节点的 `/opt/nexoradar-cluster-node/node.env` 中设置 `RADAR_CPUS`、`RADAR_MEMORY_MB` 和 `RADAR_PIDS` 的正值来重新启用单项限制；设为 `0` 表示不限制。重启 Agent 后只影响后续创建的实例。既有容器需通过 `docker update` 单独解除限制，无需重建或停止容器。

节点状态可通过以下命令检查：

```bash
systemctl status nexoradar-node
journalctl -u nexoradar-node -n 100 --no-pager
```

中央面板节点表中的“在线”状态要求心跳和最近一次 API 探测都正常。维护、排空、手动下线和禁用状态会阻止新实例调入。管理员可在节点表直接修改客户连接域名或公网地址，并同步更新该节点已有实例的地址。节点控制 API 地址在接入时配置，后续在节点表只读显示，不支持修改。

移除节点前先将调度状态设为“排空中”，迁移实例并处理所有到期或暂停实例。节点仍有关联实例或未完成任务时，面板会拒绝删除。删除只移除控制面板登记、一次性注册码和节点凭证，不会停止节点服务器或删除 Docker 容器。确认节点上没有需要保留的容器后，再在节点服务器停止 `nexoradar-node` 服务并按需清理 Docker 容器和 API 反向代理。

## 更新已登记的节点 Agent

中央面板升级后，在已有节点执行以下命令。将 `panel.example.com` 换成实际面板域名。

```bash
sudo bash -c '
  set -e
  cd /opt/nexoradar-cluster-node
  curl -fsSL https://panel.example.com/node-agent.py -o node_agent.py.new
  python3 -m py_compile node_agent.py.new
  mv node_agent.py.new node_agent.py
  systemctl restart nexoradar-node
  systemctl is-active nexoradar-node
'
```

升级保留 `node.env`、节点凭证和运行中的雷达容器。升级后在后台确认节点恢复心跳。

### 节点安装时大文件下载中断

首次安装会从 `RADAR_BINARY_URL` 下载约 302 MB 的雷达可执行文件。若服务器到下载源的连接中断，旧安装脚本会直接退出。更新后的安装脚本会对部分文件续传并重试五次；重试仍失败时，检查节点服务器能否访问下载源，或在运行安装命令前把 `RADAR_BINARY_URL` 设置为该节点可访问的同版本二进制文件地址。续传文件暂存于 `/opt/nexoradar-cluster-node/nexoradar.part`。

## 更换实例节点

先确认目标节点已在线、有空余容量，且公网域名或 IP 指向目标机器。登录管理后台，在“卡密与实例”选中实例的目标节点并提交“更换节点”，然后到“迁移任务”查看进度。

1. 控制器在 PostgreSQL 中保存迁移任务，并为目标节点预留一个实例名额。
2. 目标 Agent 启动容器并检查本机映射端口可以连接。成功后，控制器更新实例所属节点和客户连接地址，保留原卡密与到期时间。
3. 控制器按原容器完整 Docker ID 清理源节点容器。清理成功后，任务显示“已完成”。客户可用原卡密查询新地址，并在客户端更新连接配置。

创建和清理分别按 15、30、60 秒退避重试。任一阶段连续失败四次后，可在“迁移任务”中点击“重试迁移”。控制器重启后会继续读取队列。目标启动失败时，客户继续使用原地址。目标已切换而旧容器尚未清理时，新地址已经生效。迁移准备阶段若租期结束，任务会撤销本次目标容器。迁移会启动新的雷达进程，实例内部会话和数据取决于应用的存储方式。

节点升级时保留 Agent 的 `/opt/nexoradar-cluster-node/migrations` 目录。该目录保存已撤销操作标记，可通过 `NODE_MIGRATION_STATE_DIR` 设置其他持久化路径。

## 本地验证

在本目录运行：

```bash
python -m unittest discover -s tests -v
python -m compileall -q controller.py node_agent.py scheduling.py tests
```

测试覆盖注册码单次消费、心跳鉴权、节点 API 地址检查、客户端 IP 代理链、并发兑换、调度、卡密状态、过期清理和节点 API 行为。PostgreSQL 集成测试还会检查表迁移、索引、连接复用、事务回滚和实际兑换持久化。默认运行会跳过 PostgreSQL 和 Docker 测试。独立测试 Compose 项目使用临时数据库运行完整测试套件，不会连接集群或单机数据库：

```bash
docker compose -f compose.test.yaml up --build --abort-on-container-exit --exit-code-from controller-tests
docker compose -f compose.test.yaml down --remove-orphans
```

可在一次性 Linux Docker 节点构建 `nexoradar:latest` 后运行：

```bash
NEXORADAR_DOCKER_E2E=1 python -m unittest discover -s tests -p 'test_docker_e2e.py' -v
```

控制器到节点再到 Docker 的完整兑换、到期停止和原址续期测试会挂载 Docker socket 并在主机创建真实容器，只能在一次性 Linux 测试机运行。先准备 `nexoradar:latest`，例如 `docker build -t nexoradar:latest /opt/nexoradar-cluster-node`，然后运行：

```bash
docker compose -f compose.test.yaml --profile docker-e2e run --build --rm cluster-e2e
docker compose -f compose.test.yaml down --remove-orphans
```

## 迁移现有单机 SQLite

先在中央服务器完成部署并登记原雷达服务器节点，确认节点在线且旧容器仍在运行。停止旧面板写入及到期清理，但保留雷达容器运行。将集群项目里的 `migrate_single_node.py`、`card_codes.py` 拷贝到旧服务器。旧服务器与中央控制器必须使用相同的 `LICENSE_HASH_KEY` 和 `BACKUP_ENCRYPTION_KEY`。从中央服务器的 `.env` 安全读取这两个值，然后在旧服务器当前 shell 中隐藏输入，不要把密钥写入命令参数、迁移文件或 shell 历史。准备阶段需要 Python 3、SQLite 和 OpenSSL，不需要 PostgreSQL 或 cryptography Python 包。

```bash
read -rsp 'LICENSE_HASH_KEY: ' LICENSE_HASH_KEY; printf '\n'; export LICENSE_HASH_KEY
read -rsp 'BACKUP_ENCRYPTION_KEY: ' BACKUP_ENCRYPTION_KEY; printf '\n'; export BACKUP_ENCRYPTION_KEY
umask 077
docker stop nexoradar-panel
docker ps -aq --filter 'name=nexoradar-' | xargs -r docker inspect > containers-inspect.json
test -s containers-inspect.json || printf '[]\n' > containers-inspect.json
sudo --preserve-env=LICENSE_HASH_KEY,BACKUP_ENCRYPTION_KEY python3 migrate_single_node.py /opt/nexoradar-panel/data/panel.db \
  --prepare --backup panel-snapshot.db.enc \
  --container-inspect containers-inspect.json \
  --legacy-map /opt/nexoradar-cluster-node/legacy-instances.json
```

准备命令生成经过加密的 `panel-snapshot.db.enc`、其 `panel-snapshot.db.enc.hmac` 校验文件，以及 Agent 所需的 `legacy-instances.json` 映射文件。映射文件已经写入原雷达节点 Agent 的 `/opt/nexoradar-cluster-node/legacy-instances.json`，Agent 之后会依靠它按 Docker 完整 ID 找到旧容器。不要从原节点移走或覆盖该文件。将它另复制一份到中央服务器项目目录，仅供导入程序核对。加密快照、HMAC 文件和 `containers-inspect.json` 也安全传输到中央服务器项目目录，导入时复制进控制器容器：

```bash
docker compose cp panel-snapshot.db.enc controller:/tmp/panel-snapshot.db.enc
docker compose cp panel-snapshot.db.enc.hmac controller:/tmp/panel-snapshot.db.enc.hmac
docker compose cp containers-inspect.json controller:/tmp/containers-inspect.json
docker compose cp legacy-instances.json controller:/tmp/legacy-instances.json
docker compose exec -T controller python /app/migrate_single_node.py /tmp/panel-snapshot.db.enc \
  --node-id legacy-node \
  --container-inspect /tmp/containers-inspect.json \
  --legacy-map /tmp/legacy-instances.json
```

将 `legacy-node` 替换为已登记的原节点 ID。控制器容器中的 `/tmp/legacy-instances.json` 只用于导入前核对，它不会被远程节点 Agent 读取。导入会先验证 HMAC 再在临时目录中解密快照。导入遇到重复卡密、正在开通的卡密或缺少原容器的已兑换卡密时会退出，保留集群数据。导入后核对卡密和实例数量，并用已兑换卡密查询原端口。由集群启用管理后，旧面板应保持停止。

## 从旧集群版明文卡密数据库升级

此步骤仅用于早期版本将卡密原文保存在 PostgreSQL `licenses.code` 列中的数据库。先停止旧控制器并用新代码更新项目文件，但暂时不要启动控制器。保留旧 PostgreSQL 数据卷，执行加密备份：

```bash
docker compose stop controller
bash backup-postgres.sh /root/pre-card-hash.dump.enc
```

确认 `.dump.enc` 和 `.dump.enc.hmac` 两个文件都已生成。先构建新控制器镜像，再把两个备份文件只读挂载到一次性容器，校验备份并完成数据库迁移：

```bash
docker compose build controller
docker compose run --rm --no-deps \
  -v /root/pre-card-hash.dump.enc:/tmp/pre-card-hash.dump.enc:ro \
  -v /root/pre-card-hash.dump.enc.hmac:/tmp/pre-card-hash.dump.enc.hmac:ro \
  controller python /app/migrate_plaintext_cards.py --backup /tmp/pre-card-hash.dump.enc
docker compose up -d controller https
```

迁移在单一 PostgreSQL 事务中完成，运行前会验证加密备份 HMAC。原卡密仍可兑换，因为控制器使用同一个 `LICENSE_HASH_KEY` 验证 HMAC 摘要。

## 数据备份

从中央服务项目目录执行。脚本通过 Compose 流式读取数据库，并立即加密为 AES-256-CBC 自定义格式备份。明文 dump 不会写入磁盘。脚本还会生成 `.hmac` 完整性校验文件，备份和校验文件权限为 `0600`，已有目标文件不会被覆盖。

```bash
bash backup-postgres.sh "cluster-$(date +%Y%m%d-%H%M%S).dump.enc"
```

把加密备份和同名 `.hmac` 文件一并复制到新中央服务器，并安全恢复原 `.env` 中的数据库配置、`LICENSE_HASH_KEY` 和 `BACKUP_ENCRYPTION_KEY`。首次恢复时先只启动 PostgreSQL，避免控制器创建业务表：

```bash
docker compose up -d postgres
bash restore-postgres.sh cluster-backup.dump.enc
docker compose up -d controller https
```

恢复脚本在写入前验证 HMAC、确认控制器已停止且目标数据库为空，并使用单事务恢复。不要向已有业务库运行恢复。数据库只保留节点 token 摘要，丢失 `/data/node-secrets.json` 后，现有节点需要重新注册凭证。可在旧控制器运行时安全导出该文件：

```bash
umask 077
docker compose exec -T controller cat /data/node-secrets.json > node-secrets.json
```

有节点密钥备份时，恢复数据库后先创建但不启动控制器容器，再复制密钥文件，然后启动服务：

```bash
docker compose build controller
docker compose create controller
docker compose cp node-secrets.json controller:/data/node-secrets.json
docker compose start controller
docker compose up -d https
```

没有节点密钥备份时，运行 `docker compose up -d controller https`，然后在管理面板重新登记节点。

将 `.env`、数据库备份及 `.hmac`、节点密钥文件分别加密保存到受限的异地存储。

## 已知部署边界

- 已在隔离环境验证 PostgreSQL 14 和 17、Compose 中央面板启动、PostgreSQL 备份，以及真实 `nexoradar:latest` 的创建、删除、到期暂停、原端口续期和双 Agent 节点迁移。
- 跨服务器网络连通性、TLS 节点 API 和正式中央面板部署尚未在多台主机环境验证。投入客户使用前，应在隔离多机测试环境完成验证。
- 管理员会话、一次性兑换结果和成功提示目前保存在控制器内存中，控制器重启后需要重新登录，原兑换结果链接也会失效。卡密、节点和实例记录保存在 PostgreSQL。
