# Telegram 不可达期间的微信事件持久化重试设计（Issue #6）

为 `wechat-telegram-bridge` 新增基于 SQLite `tg_outbox` 的持久化待投递队列与后台退避补发机制，覆盖全部 9 类发往 Telegram 的微信 SSE 事件及异步子路径（微信媒体组 flush、`_deferred_outgoing`、未绑群卡片），同时兼容 Bot API 与 MTProto 传输层。

- Design: `.artideck/artifacts/document/tg-delivery-retry/doc.xml`
- Read: `adeck get --artifact document/tg-delivery-retry --detail --project-dir f:\代码\wechat-telegram-bridge` (through the adeck:artifacts launcher)
- Boards: none
- Approved: 2026-12-22
