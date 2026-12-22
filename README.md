# Loon 面板

iPhone Loon 的网页面板：概览、订阅剩余流量、策略组切换/测速、流量排行、模式切换、规则查看/搜索/命中测试、请求记录、DNS 查询、MITM 状态、日志列表。
后端 Python 标准库实现，无第三方依赖；浏览器只和 NAS 通信，MCP Key 只存在服务端。

## 部署（fnOS NAS）

1. 把本目录传到 NAS，例如 `/vol1/docker/loon-panel/`。
2. 在该目录执行：

   ```bash
   docker compose up -d --build
   ```

3. 手机浏览器打开 `http://NAS的IP:8898`（或 tailnet 地址）。

## 首次配置

第一次打开会显示配置表单：

- **Loon MCP 地址**：默认 `https://你的节点名.你的tailnet.ts.net/mcp`（Tailscale HTTPS 直连），一般不用改。
- **Loon MCP Key**：Loon → AI → MCP 里的 Key，粘贴进来。只保存在 NAS 的 `data/config.json`（600 权限），不下发到浏览器。
- **面板密码**：自己设一个，以后打开面板登录用（哈希存储）。

前提：iPhone Loon 已更新到支持 Tailscale HTTPS MCP 的版本并申请好证书；
切策略组/模式还需要 Loon MCP 的「脚本管理」权限已开启。

## 安全说明

- 只在局域网 / tailnet 内访问，**不要**把 8898 端口映射到公网（面板是 HTTP 明文，靠内网隔离）。
- 订阅链接只在服务端解析和使用，接口不向前端返回订阅 URL。
- 忘记面板密码：删掉 `data/config.json` 后重启容器，重新走首次配置。
- 会话 cookie 为 HttpOnly，服务重启后需重新登录。
