# 微信红包（agent-wechat v4.7.0）双端混合接入设计

为 `wechat-telegram-bridge` 接入 `agent-wechat >= 4.7.0` 普通微信红包的查看与拆开能力，实现群内 Bot 一键直拆 + Mini App 红金弹窗查看详情与分页（无 `WEB_APP_URL` 时自动降级为纯 Bot 文本卡片）。

- Design: `.artideck/artifacts/document/red-packets/doc.xml`
- Read: `adeck get --artifact document/red-packets --detail --project-dir f:\代码\wechat-telegram-bridge` (through the adeck:artifacts launcher)
- Boards: none
- Approved: 2026-12-13
