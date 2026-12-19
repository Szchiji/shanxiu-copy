# YYCJ 模块（Shanxiu 单项目部署）

YYCJ 已作为 `app/modules/yycj` 模块随 Shanxiu 一起部署。`Procfile` 仍由 `python run.py` 启动；进程通过一个 ASGI 服务分发请求：`/core/*` 等既有页面交给 Flask，YYCJ 的 `/api/*` 与 `/app/*` 交给 FastAPI。无需再部署 YYCJ 项目或单独启动其 Bot。

## 必需配置

- `TG_BOT_TOKEN`：唯一主 Bot token。嵌入运行时会将 YYCJ 内部 `BOT_TOKEN` 强制设为此值，不会使用另一个身份。
- `DATABASE_URL`：Shanxiu 与 YYCJ 共用的 PostgreSQL 数据库连接串。YYCJ 将同一连接地址转换为 `asyncpg` 驱动，不会连接 YYCJ 原来的默认数据库。没有 PostgreSQL 时，YYCJ API 会返回 503，Shanxiu 原有功能仍可启动。
- `SECRET_KEY`：继续按 Shanxiu 原有要求配置。

建议同时配置 `RAILWAY_PUBLIC_DOMAIN` 或 `PUBLIC_BASE_URL`（自动生成 `https://域名/app/`），也可显式设置 `WEBAPP_URL`。Mini App 需要可从 Telegram 访问的 HTTPS 地址。

## 管理员与可选配置

`YYCJ_ADMIN_IDS` 为 YYCJ 超级管理员 Telegram 数字 ID，多个 ID 用逗号分隔。未设置时依次沿用已有 `ADMIN_IDS`，再回退到 Shanxiu 的单一全局 `ADMIN_ID`；不会自动授予群管理员或克隆 Bot 管理员 YYCJ 全局权限。YYCJ 后台运营员仍可通过 YYCJ 自身后台配置。

可继续配置 `REDIS_URL`、`STORAGE_CHAT_ID`、`MESSAGE_RETENTION_HOURS` 等 YYCJ 原有可选项。设置 `YYCJ_ENABLED=0` 可暂时停用 YYCJ 模块。

## 单 Bot 更新链路

Shanxiu 主 PTB Application 独占 Bot 更新接收：有 `RAILWAY_PUBLIC_DOMAIN` 时只设置 `/core/webhook`；否则只启动主 Bot polling。YYCJ 不设置 webhook、不启动 polling，Mini App/API 仍在同一服务中运行。YYCJ 的 aiogram Dispatcher 仅由 PTB 桥接器在同一 asyncio loop 中接收私聊会话/管理员消息、有效 YYCJ 分享深链，以及 `session_*`、`shift:`、`admin_*`、`share_go:` 等 YYCJ 回调。

普通 `/start`、`/help` 和 Shanxiu 命令保持原行为；`/yycj` 打开 YYCJ Mini App，YYCJ 分享深链保留 YYCJ 处理。桥接只转发 YYCJ 专属命令/菜单，以及已进入 YYCJ 会话或 FSM 的消息；普通私聊文字和 Shanxiu 命令不会误触发 YYCJ 搜索。要发关键词搜索，使用 `/search` 或点击 YYCJ 的「🔍 搜索」菜单进入输入状态。现有克隆 Bot 身份及其 handler 生命周期不变，YYCJ Mini App 入口只注册在主 Bot。

部署时运行一个主应用副本和一个 ASGI worker，避免多个进程重复启动同一主 Bot 的 webhook/polling 接收器；需要增加独立 Bot 身份时继续使用 Shanxiu 的克隆 Bot 机制。

YYCJ 的数据库表与 Shanxiu 现有 ORM 表名无冲突。YYCJ 保留自身表初始化和兼容性 DDL；首次部署及升级时，数据库账号需有建表、改表和建索引权限。
