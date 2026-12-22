# Gemini Bridge Fixed-URL Relay

轻量级专用 MCP 固定中转服务：
- **Google 一键登录**（`openid / email / profile`，无需上传 Logo、无需 Google 审核，免费发布）
- **可选 Cloudflare Turnstile** 无感人机校验
- **永久固定子域名**：`https://<slug>.relay.example.com/mcp`（重启电脑永不变）
- **4 道防刷保护**：仅白名单 MCP/OAuth 路径、单账号 1 条活跃隧道、每分钟限频（默认 120 RPM）、每日流量配额（默认 200 MB/天）+ 管理员一键封禁

## 快速部署（海外 VPS，5 分钟）

1. **配置 DNS**：将域名托管在 Cloudflare，添加两条 A 记录指向你的 VPS IP：
   - `relay.example.com` → `<VPS IP>`
   - `*.relay.example.com` → `<VPS IP>`
2. **创建 Google OAuth 客户端**：
   - 前往 Google Cloud Console → Google Auth Platform / Credentials → 创建 OAuth 2.0 Web Client
   - Authorized redirect URI 填：`https://relay.example.com/auth/google/callback`
   - 同意屏幕仅保留 `openid / email / profile`，不传 Logo，类型选 External，直接 Publish App
3. **启动服务**：
   ```bash
   cp .env.example .env
   # 填入 RELAY_BASE_DOMAIN / GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET / RELAY_ADMIN_SECRET
   docker compose up -d --build
   ```
4. **管理员常用命令**：
   ```bash
   # 查看今日流量排行与活跃隧道数
   curl -H "Authorization: Bearer $RELAY_ADMIN_SECRET" https://relay.example.com/admin/usage

   # 封禁滥用账号（立即断开其隧道）
   curl -X POST -H "Authorization: Bearer $RELAY_ADMIN_SECRET" \
     -H "Content-Type: application/json" \
     -d '{"slug":"abcdefghij","banned":true}' \
     https://relay.example.com/admin/ban
   ```
