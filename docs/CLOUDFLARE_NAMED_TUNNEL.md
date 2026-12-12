# Cloudflare Named Tunnel (CFNT) 固定域名接入指南

> **English summary below** | **简体中文**

当你使用默认的免费临时隧道（`gemini-bridge tunnel` / `trycloudflare.com`）遇到 **HTTP 429 限流**（常见于共享代理/机场出口 IP）时，`gemini-bridge tunnel` 已内置**自动降级到 `localhost.run` SSH 临时隧道**（也可通过 `--tunnel-provider localhost.run` 直接指定），可满足快速恢复连接的需求。

但如果你希望**公网 HTTPS 域名永久固定**、不再受临时隧道重启换址影响（无需每次重启都在 Gemini 中更新 `/mcp` 地址与重新 `approve`），推荐使用 **Cloudflare Named Tunnel（固定域名隧道）**。Named Tunnel 走你自己的 Cloudflare 账号配额，**无 429 匿名限流，且域名永久不变**。

---

## 前置条件

1. **一个免费 Cloudflare 账号**（Free 计划即可，无需付费）。
2. **一个已托管在 Cloudflare DNS 下的域名**：
   - Cloudflare Named Tunnel **不提供**免费的 `trycloudflare.com` 固定二级域名，必须绑定你自己的域名。
   - 若在配置路由时下拉框显示 **`No zones found`**，说明当前 Cloudflare 账号下还没有已激活的域名（Zone），需先在 Cloudflare 控制台 **Websites / Onboard a domain** 添加域名并把域名商处的 NS 服务器改为 Cloudflare 提供的地址。
3. **本机已安装 `cloudflared`**：
   - Windows：`winget install Cloudflare.cloudflared`（安装后重开终端，或确保在 `PATH` 中）。
   - Linux / macOS：参考 [Cloudflare 官方安装源](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) 安装 `cloudflared`。

---

## 第一步：创建隧道并获取 Token

1. 登录 [Cloudflare Dashboard](https://dash.cloudflare.com/) → 进入 **Zero Trust / Networking → Tunnels**。
2. 点击 **Create a tunnel** → 连接器类型选择 **Cloudflared** → 下一步。
3. 输入隧道名称（例如 `gemini-bridge`）→ 点击 **Save tunnel**。
4. 进入 **Install and run** 页面后，注意以下两个关键细节：

> [!IMPORTANT]
> **1. 切勿直接执行页面给出的 `service install` 命令**
> 页面会展示 `cloudflared.exe service install eyJhIjoi...`（Linux 为 `sudo cloudflared service install ...`）。**不要把它安装成系统常驻服务**，否则系统服务会长期占用后台并与 `gemini-bridge` 托管的隧道冲突。你只需要复制 `service install ` 后面的那串 **`eyJhIjoi...` Token**。

> [!TIP]
> **2. 向导页 `Next` 按钮灰掉点不动怎么办？**
> Cloudflare 新版创建向导要求**先检测到至少 1 个在线连接器（Connector）**才解锁 `Next`。你可以二选一：
> - **方式 A（推荐）**：在终端临时跑一次连接命令（不注册系统服务）：
>   ```bash
>   cloudflared tunnel --no-autoupdate run --token <你的Token>
>   ```
>   等待 2–3 秒看到 `Registered tunnel connection`，网页下方变成 **Connected** 后即可点 `Next`；等第二步路由保存完，回终端按 `Ctrl+C` 停掉这个临时进程即可。
> - **方式 B**：如果你已经确定要用的域名（例如 `https://bridge.example.com`），也可以直接用第三步的 `gemini-bridge tunnel --tunnel-token ... --origin ...` 启动，同样会立刻点亮 `Next`。

---

## 第二步：配置公网路由（Published application）

在隧道详情页切换到 **Routes（或 Public Hostname）** → 点击 **Add route** → 选择 **Published application**：

| 字段 | 填写内容 | 说明 |
| :--- | :--- | :--- |
| **Subdomain** | 例如 `bridge` | 最终访问地址为 `https://bridge.你的域名` |
| **Domain** | 选择你在 Cloudflare 托管的域名 | 若显示 `No zones found`，需先给账号添加并激活域名 |
| **Path** | **留空** | OAuth 授权与 `/mcp` 端点均挂载在根路径下 |
| **Service URL** | `http://127.0.0.1:47645` | 老版界面为 Type=`HTTP`、URL=`127.0.0.1:47645`；**建议用 `127.0.0.1` 而非 `localhost`**，避免 Windows 解析到 IPv6 `::1` 连不上 |

点击 **Add route / Save** 保存。Cloudflare 会自动在你的域名 DNS 中生成对应的 CNAME 记录并签发 HTTPS 证书。

> [!NOTE]
> `47645` 是 `gemini-bridge` 的默认监听端口（`DEFAULT_PORT`）。若本机 `47645` 被其他程序占用导致服务回退到了随机端口，请释放 `47645` 或在 Service URL 与 `--port` 中保持一致。

---

## 第三步：通过 `gemini-bridge` 启动固定隧道

如果刚才用方式 A 跑了临时 `cloudflared tunnel run`，请先在终端按 `Ctrl+C` 停止它。

### 方式 1：环境变量启动（推荐，Token 不进命令历史）

**Windows PowerShell：**
```powershell
$env:GEMINI_BRIDGE_TUNNEL_TOKEN = "eyJhIjoi..."
$env:GEMINI_BRIDGE_ORIGIN = "https://bridge.example.com"
gemini-bridge tunnel
```

**Linux / macOS：**
```bash
export GEMINI_BRIDGE_TUNNEL_TOKEN="eyJhIjoi..."
export GEMINI_BRIDGE_ORIGIN="https://bridge.example.com"
gemini-bridge tunnel
```

### 方式 2：命令行参数启动

```bash
gemini-bridge tunnel --tunnel-token "eyJhIjoi..." --origin "https://bridge.example.com"
```

### 方式 3：Windows 独立桌面伴侣（`gemini-bridge app`）

运行 `gemini-bridge app`（或桌面快捷方式），在界面内填入 **Tunnel Token** 与 **Origin（`https://bridge.example.com`）** 即可一键启停。

---

## 第四步：接入 Gemini 与常见问题排查

1. 终端会打印固定的 MCP 地址：`https://bridge.example.com/mcp`（若开启桌面伴侣私密网址模式则为 `/mcp/<secret>`）。
2. 将该地址填入 Gemini 网页端「Custom Connected App (MCP)」或官方桌面客户端，首次配对时按提示执行一次 `gemini-bridge approve <配对码>`。
3. **常见问题排查**：
   - **打开域名报 `502 Bad Gateway`**：确认 `gemini-bridge` 已启动且监听在 `127.0.0.1:47645`，同时确认 Cloudflare Route 的 Service URL 协议是 **`http://`** 而不是 `https://`。
   - **之前误执行了 `cloudflared service install`**：
     - Windows 检查并卸载服务：`sc query cloudflared`；如存在且希望改由 `gemini-bridge` 托管，可在管理员终端执行 `cloudflared.exe service uninstall`。
     - Linux 检查并停用：`sudo systemctl disable --now cloudflared`。

---

# Cloudflare Named Tunnel (CFNT) Guide (English)

When Quick Tunnel (`trycloudflare.com`) hits **HTTP 429 rate limits** (common behind shared VPN/proxy exit IPs), `gemini-bridge tunnel` automatically falls back to a temporary **`localhost.run` SSH tunnel** for quick recovery (or you can select it directly with `--tunnel-provider localhost.run`).

For a **permanent custom HTTPS domain** that never hits anonymous 429 limits and survives restarts without updating `/mcp` or re-pairing Gemini, use a **Cloudflare Named Tunnel** instead.

## Prerequisites

1. A free **Cloudflare account**.
2. **A domain managed on Cloudflare DNS** (`No zones found` in the Domain dropdown means you must onboard an active domain/zone to your Cloudflare account first).
3. `cloudflared` installed locally (Windows: `winget install Cloudflare.cloudflared`).

## Setup Steps

1. **Create Tunnel & Copy Token**:
   - Go to **Cloudflare Dashboard → Networking / Zero Trust → Tunnels → Create a tunnel → Cloudflared**.
   - Name it (e.g. `gemini-bridge`) and click **Save tunnel**.
   - **Do NOT run `cloudflared service install <TOKEN>`** (it installs a permanent OS service that conflicts with `gemini-bridge`). Copy only the `eyJ...` token string.
   - If the wizard's **Next** button is disabled until a connector connects, temporarily run `cloudflared tunnel --no-autoupdate run --token <TOKEN>` in a terminal until the dashboard shows **Connected**, click **Next**, finish adding the route, and then stop that temporary process with `Ctrl+C`.
2. **Add Published Application Route**:
   - Open the tunnel's **Routes** tab → **Add route → Published application**.
   - **Subdomain**: e.g. `bridge`
   - **Domain**: select your Cloudflare-hosted domain
   - **Path**: leave empty
   - **Service URL**: `http://127.0.0.1:47645` (prefer `127.0.0.1` over `localhost` on Windows to avoid IPv6 `::1` mismatch; `47645` is `gemini-bridge`'s default port).
3. **Start Gemini Bridge**:
   ```bash
   export GEMINI_BRIDGE_TUNNEL_TOKEN="eyJhIjoi..."
   export GEMINI_BRIDGE_ORIGIN="https://bridge.example.com"
   gemini-bridge tunnel
   ```
   (On Windows PowerShell use `$env:GEMINI_BRIDGE_TUNNEL_TOKEN = "..."` and `$env:GEMINI_BRIDGE_ORIGIN = "https://bridge.example.com"`.)
4. **Pair in Gemini**:
   - Connect using `https://bridge.example.com/mcp` and run `gemini-bridge approve <PAIRING_CODE>` on first pairing.
