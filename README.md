<div align="center">

<img src="docs/assets/favicon.png" width="64" height="64" alt="wechat-telegram-bridge logo" />

# wechat-telegram-bridge

**基于 MTProto 协议与 Telegram Mini App 的私有化微信 ↔ Telegram 双向桥接**

<p>
  <a href="https://github.com/SpeedupMaster/wechat-telegram-bridge/releases"><img src="https://img.shields.io/badge/version-v1.22.0-07c160?style=flat-square" alt="Version v1.22.0" /></a>
  <img src="https://img.shields.io/badge/Protocol-Telethon_MTProto-2481cc?style=flat-square" alt="Telethon MTProto" />
  <img src="https://img.shields.io/badge/Telegram-8--in--1_Mini_App-6366f1?style=flat-square" alt="Telegram Mini App" />
  <img src="https://img.shields.io/badge/Python-3.11+-3776ab?style=flat-square" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Deploy-Docker_Compose-0db7ed?style=flat-square" alt="Docker Compose" />
</p>

<p>
  <a href="#mtproto">MTProto 架构</a> ·
  <a href="#mini-app">Mini App 全家桶</a> ·
  <a href="#features">消息体验</a> ·
  <a href="#quick-start">快速部署</a> ·
  <a href="#commands">命令速查</a> ·
  <a href="#config">配置参考</a> ·
  <a href="#faq">FAQ</a>
</p>

<br />

<img src="docs/assets/miniapp-showcase.png" width="100%" alt="wechat-telegram-bridge Telegram Mini App 全家桶实景：朋友圈、通讯录、合并聊天记录、实时音视频通话" />

</div>

<br />

基于 [agent-wechat](https://github.com/thisnick/agent-wechat) 与 [Telethon](https://github.com/LonamiWebs/Telethon) 构建的自托管 **微信 ↔ Telegram 双向桥接服务**。它通过 **MTProto 协议直连** 将每个微信私聊和群聊静默映射为独立的 Telegram 群组（或话题），并内置 **8 合 1 仿微信 Telegram Mini App**，让你无需切出 Telegram 即可畅享接近原生的微信收发、大文件直传、朋友圈、通讯录、群管理、收藏夹与实时音视频通话体验。

| 🚀 MTProto 多连接直连 | 📱 8 合 1 仿微信 Mini App | 💬 全类型消息深度对齐 | 🔒 零公网端口私有部署 |
| :--- | :--- | :--- | :--- |
| 后台静默自动建群并同步头像；自研 `512 KiB × 4–8` 多连接并发，突破 Bot API 限制直传最高 **2 GB** 文件 | 单域名解锁朋友圈、通讯录、好友资料、群管理、收藏夹、聊天记录详情、实时音视频通话与内置阅读器 | 双向原图、WXGF 动图↔透明贴纸、语音按需转文字、微信风图文卡片、转账收款、群接龙、拍一拍与真实 `@` | `agent-wechat` 仅监听 `127.0.0.1:6174`；内置 Cloudflare Tunnel 免开端口；内联数字键盘零明文登录防注销 |

---

<a id="mtproto"></a>

## ⚡ 为什么主推 MTProto 协议

相比受限重重的纯 Bot API 转发方案，**MTProto 完整模式**（Telethon 个人号 + Bot 协同）是本项目的核心推荐架构：

```mermaid
flowchart LR
    WX["微信服务器"] <-->|"私聊 / 群聊 / 音视频 / 原图"| AW["agent-wechat<br/>127.0.0.1:6174"]
    AW <-->|"SSE 事件流 + Range 断点下载"| TB["telegram-bridge<br/>Telethon MTProto + Bot"]
    TB <-->|"512 KiB × 4–8 多连接并发"| TG["Telegram 客户端<br/>独立群组 / 头像 / 原生转发"]
    TB --- WA["内置 WebApp<br/>127.0.0.1:8780"]
    WA <-->|"Cloudflare Tunnel / Caddy"| MA["Telegram Mini App<br/>朋友圈 · 通讯录 · 通话 · 收藏 · 聊天记录"]
```

### MTProto 完整模式 vs 官方 HTTP Bot API

| 能力维度 | MTProto 完整模式（主推） | 纯 Bot API 极简模式 |
| :--- | :--- | :--- |
| **大文件体积与速度** | 默认最高 **512 MiB**（对齐 `agent-wechat` 文件/视频上限），自研 **512 KiB × 4–8 并发连接**，跨区 VPS 传大视频提速显著 | 下载上限 20 MB / 上传上限 50 MB，单连接串行 |
| **自动建群与同步头像** | 收到新会话**后台零交互静默建群**（普通群，不占 500 超级群配额），自动同步微信头像与备注 | 机器人无法静默建群，首次需在私聊点卡片手动建群/选群 |
| **消息撤回体验** | 撤回时限内（普通消息 2 分钟、文件 3 小时）直接**删除单条 Telegram 消息**即同步撤回微信端（批量删除/清历史防误触） | 收不到删消息事件，需回复消息发送 `/recall` |
| **原生转发与合并转发** | 直接 `Forward` 单条原样转发、多选合并为 `49/19` 聊天记录，**归属本人发出**并支持 Inline 底部按钮 | 发出的合并卡片归属机器人，需回退处理 |
| **凭证与安全登录** | 填写 `TG_API_ID` + `TG_API_HASH`；内置**内联数字键盘零明文输验证码**与扫码登录，防止泄露注销 | 仅需 `TG_BOT_TOKEN`，免注册 `my.telegram.org` |

> [!TIP]
> **灵活兼容两种会话组织方式**：默认使用 **`groups` 群组模式**（每会话一独立群，同步微信头像、独立通知与归档）；若微信群极多，也可随时切为 **`topics` 话题模式**（单群多话题，且支持用 `/link` 把重点聊天单独绑出为独立群），两种模式绑定关系独立保存，切换无损。

<details>
<summary><b>📊 展开对比：群组模式（<code>groups</code>）vs 话题模式（<code>topics</code>）</b></summary>

| 对比维度 | `groups`（群组模式，默认） | `topics`（话题模式） |
| :--- | :--- | :--- |
| **展现形式** | 每个微信私聊/群聊对应一个独立 Telegram 群 | 集中在同一个开启了「话题」的超级群内（每会话一话题），也可按需用 `/link` 单独绑出独立群 |
| **头像与视觉** | 自动将微信好友/群聊头像同步为 Telegram 群头像 | 话题不支持自定义头像，以颜色图标区分（蓝 = 私聊，绿 = 群聊） |
| **使用体验** | 最接近原生微信，可独立置顶、静音、分组与归档 | 聊天列表更清爽，适合微信群极多不想建大量群的场景 |
| **运行要求** | 推荐配齐 MTProto 凭证实现静默自动建群（也兼容纯 Bot Token 手动点选建群） | 仅需 Bot 设为话题群管理员并授予「管理话题」权限；配 MTProto 凭证同样享受 512 MiB 并发传输 |

> 修改 `.env` 中的 `BRIDGE_MODE` 后，执行 `docker compose up -d --no-deps telegram-bridge` 即可切换生效。
</details>

---

<a id="mini-app"></a>

## 📱 Telegram Mini App 全家桶

只需为内置网页服务（`127.0.0.1:8780`）配置一个公网 HTTPS 域名（`WEB_APP_URL` + `WEB_APP_NAME`），即可在 Telegram 原生界面内一次性解锁 **8 大仿微信 WeUI Mini App**。所有页面均采用 Telegram `initData` 签名 + 桥接主人身份双重校验，并内置后台预热与单飞缓存，点开即用。

### 1. 朋友圈 · 合并聊天记录 · 实时音视频通话

<table>
  <tr>
    <td align="center" width="33%">
      <img src="docs/assets/miniapp-moments.png" width="240" alt="仿微信朋友圈 Mini App 渲染图" /><br />
      <b>📸 朋友圈</b>（<code>/moments</code>）
    </td>
    <td align="center" width="33%">
      <img src="docs/assets/miniapp-history.png" width="240" alt="仿微信合并聊天记录 Mini App 渲染图" /><br />
      <b>📜 合并聊天记录</b>（<code>49/19</code>）
    </td>
    <td align="center" width="33%">
      <img src="docs/assets/miniapp-call.png" width="240" alt="微信实时音视频通话 Mini App 渲染图" /><br />
      <b>📞 实时音视频通话</b>（<code>/call</code>）
    </td>
  </tr>
  <tr>
    <td valign="top">
      • 仿微信封面与吸顶顶栏、九宫格原图灯箱与视频/视频号 Range 流播<br />
      • 点赞、评论、回复、互动红点通知（支持跨设备已读同步）与好友相册浏览<br />
      • <b>发表、置顶与删除动态</b>：支持文字、1–9 图拖拽排图、30 秒短视频、提醒谁看、标签可见范围与个人相册置顶（置顶需 <code>agent-wechat >= 4.15.0</code>）
    </td>
    <td valign="top">
      • 聊天内展示微信风白底摘要卡，点开即见仿微信详情页<br />
      • 自动匹配真实微信头像，同发送者连续发言合并头像<br />
      • 支持原图放大、视频播放、文件下载、<b>嵌套记录逐层展开</b>与分享链接直接阅读
    </td>
    <td valign="top">
      • 单聊来电实时推送，一键拒接或在 Mini App 内直接语音/视频接听与拨打<br />
      • 群聊发 <code>/call</code> 勾选最多 100 人发起多人语音/视频会议，支持通话中追加邀请<br />
      • WebCodecs H.264 直通、镜头翻转、画中画自览与 <b>20 秒断线无感恢复</b>
    </td>
  </tr>
</table>

### 2. 通讯录 · 好友资料 · 微信群管理 · 收藏夹

<table>
  <tr>
    <td align="center" width="25%">
      <img src="docs/assets/miniapp-directory.png" width="195" alt="仿微信通讯录 Mini App 渲染图" /><br />
      <b>📒 通讯录</b>（<code>/contacts</code>）
    </td>
    <td align="center" width="25%">
      <img src="docs/assets/miniapp-contact.png" width="195" alt="好友资料 Mini App 渲染图" /><br />
      <b>👤 好友资料</b>（<code>/contact</code>）
    </td>
    <td align="center" width="25%">
      <img src="docs/assets/miniapp-group.png" width="195" alt="微信群管理 Mini App 渲染图" /><br />
      <b>👥 微信群管理</b>（<code>/group</code>）
    </td>
    <td align="center" width="25%">
      <img src="docs/assets/miniapp-favorites.png" width="195" alt="微信收藏夹 Mini App 渲染图" /><br />
      <b>⭐ 微信收藏夹</b>（<code>/fav</code>）
    </td>
  </tr>
  <tr>
    <td valign="top">
      • 新朋友提醒、星标朋友置顶、仅聊天、群聊、标签、公众号、企业微信与黑名单<br />
      • 支持 A–Z 拼音首字母侧边索引、极速搜索、直接发起聊天/建群与加好友
    </td>
    <td valign="top">
      • 查看微信号、地区、个性签名与添加来源，支持一键改备注、<b>描述、备注图片</b>（需 <code>agent-wechat >= 4.15.0</code>）与勾选标签<br />
      • 开关星标、黑名单、朋友圈权限与免打扰/置顶/折叠，直达发消息与音视频通话
    </td>
    <td valign="top">
      • 成员网格展示（群主/管理员标识），点成员直达好友资料，支持邀请/移出成员、<b>群管理员与群聊邀请确认</b>（需 <code>agent-wechat >= 4.15.0</code>）<br />
      • 一键改群名、群备注与我的群昵称，实时生成群二维码、发布群公告、<b>群置顶消息</b>（<code>/pinmsg</code> / <code>/pins</code>）与折叠/退群
    </td>
    <td valign="top">
      • 仿微信灰底白卡布局，支持分类横条、全文搜索、空间用量与媒体缩略图预览<br />
      • 支持原图灯箱、视频/视频号流播与原文件下载，新建/编辑图文富媒体笔记（最多 30 个附件）、<b>收藏标星与星标筛选</b>（需 <code>agent-wechat >= 4.15.0</code>）及<b>多选批量打标签/删除</b>
    </td>
  </tr>
</table>

### 3. 微信风渲染卡片 & 内置阅读器

聊天内收到分享链接、合并转发或个人名片时，内置 Pillow 渲染引擎（`bridge/cards.py`）会自动清理追踪参数与口令噪点并渲染为微信同款卡片，点击按钮即可留在 Mini App 内原地阅读或播放（朋友圈、收藏夹、聊天记录中的分享链接同样支持在 Mini App 内直接打开）：

<table>
  <tr>
    <td align="center" width="33%"><img src="docs/assets/card-oa-link.png" width="260" alt="微信公众号链接卡片真实渲染" /><br /><sub>公众号 / 图文链接卡片</sub></td>
    <td align="center" width="33%"><img src="docs/assets/card-history.png" width="260" alt="合并转发聊天记录卡片真实渲染" /><br /><sub>合并转发聊天记录卡片（49/19）</sub></td>
    <td align="center" width="33%"><img src="docs/assets/card-contact.png" width="260" alt="微信个人名片卡片真实渲染" /><br /><sub>微信个人名片（支持一键加好友）</sub></td>
  </tr>
</table>

- **公众号与常见网页**：点击「📄 阅读全文」在 Mini App 内原地打开原网页，免去「打开此链接？」确认；附带「🔗 原链接」按钮方便按需切外部浏览器。
- **小红书笔记**：收到链接立即预抓取图文与视频缓存（防止 `xsec_token` 过期），视频内嵌播放、原图长期可看；遇拦截自动原地跳转原笔记。
- **抖音 / 哔哩哔哩视频**：自动解析短链与口令文案，在 Mini App 内通过官方嵌入播放器（`open.douyin.com` / `player.bilibili.com`）全屏播放。

---

<a id="features"></a>

## 💬 全类型消息与原生交互

| 场景 | 体验亮点 |
| :--- | :--- |
| **原图、视频、媒体组与大文件** | 双向默认收发原图并原生对齐**多图/多视频合集**（需 `agent-wechat >= 4.8.0`，旧版自动降级逐条收发）：Telegram 相册自动按序批量发送至微信（≥ 3 项合并为一组，支持部分失败一键原组重试与附言引用），微信媒体组自动按序合并为 Telegram 混合图/视频相册（超 10 项自动分批）且保留单条撤回/引用映射；Telegram「作为文件发送」的静态图片（≤ 25 MB）自动按微信原图送达。微信侧超出 `1 MiB` 自动落盘临时文件并支持 HTTP `Range` 断点续传，发完即删不撑爆内存。 |
| **原生表情包互通** | 微信静态与 WXGF（v0–v5）动图表情自动转为透明通道 Telegram 贴纸（`.webp` / `.webm`）；Telegram 静态/动态贴纸（`.tgs` / `.webm`）与 GIF 自动转为微信原生表情并内置缓存。 |
| **语音条、转文字与消息翻译** | 内置 `ffmpeg` 双向转码原生语音条（OGG/Opus）；每条微信语音下方默认附带「**📝 转文字**」按钮，非中文文字/引用/已转文字语音默认附带「**🌐 翻译**」按钮，免额外配置直接调用微信原生转文字与消息翻译并复用本地缓存（需 `agent-wechat >= 4.15.0`），若微信端已有转写/译文则直接展示。 |
| **聊天交互对齐** | 双向引用回复（支持整条与划词部分文本引用，后者需 `agent-wechat >= 4.14.0`）；群内 `@成员` / `@所有人` 触发真实微信强提醒（收到 `@` 自动加 `🔔@我` 标记）；MTProto 模式下自动将 Telegram「正在输入 / 录制语音」状态同步到微信 1:1 私聊（`TYPING_INDICATOR`，需 `agent-wechat >= 4.8.0`）；原生转发逐条/合并直达；手机端发出的消息静音同步，Telegram 回复自动标已读；`//` 开头仅留 Telegram 内部备注。 |
| **微信特色消息** | 支持视频号（含视频下载）与直播、各类名片（陌生人名片一键加好友）、仿微信「收款前 / 收款后」原地变暗转账卡片（发出靠右、收入「💰 收款 / ↩️ 退还」二次确认）、仿微信「领取前 / 领取后」原地变暗红包卡片与一键「🧧 拆红包」（金额直接上卡）及红金 Mini App / 纯 Bot 领取详情分页（需 `agent-wechat >= 4.7.0`）、群收款状态卡、群接龙发起与一键参与、拍一拍（含撤回同步）、双向地理位置收发（微信位置渲染原生 Venue 卡片；Telegram 发送位置/地点默认按 `GCJ-02` 直达微信防二次偏移，纯坐标自动逆地理编码补全中文地名与详细地址，免 Key 开箱即用并支持可选腾讯/高德 Key 增强，需 `agent-wechat >= 4.15.0`）与 `/oaforum` 公众号专用话题群。 |

---

<a id="quick-start"></a>

## 🚀 5 分钟快速开始

本方案将 `agent-wechat` 与 `telegram-bridge` 部署在同一台 Linux VPS 上（`x86_64` / `linux/amd64`）。容器使用 Host 网络，`agent-wechat` 仅监听回环地址 `127.0.0.1:6174`，**不向公网暴露任何端口**。

### 第一步：准备 Telegram 凭证（推荐配齐 MTProto）

1. **`TG_BOT_TOKEN`（必填）**：私聊 [@BotFather](https://t.me/BotFather) 发送 `/newbot` 创建机器人获取。
2. **`TG_API_ID` & `TG_API_HASH`（强烈推荐）**：登录 [my.telegram.org](https://my.telegram.org) → *API development tools* 创建应用获取，用于启用 **MTProto 完整模式**（后台静默自动建群、512 MiB 多连接并发传输、删消息即撤回）。
   - *注：若暂时无法申请，两项也可留空，仅凭 `TG_BOT_TOKEN` 走 HTTP Bot API 启动体验（`groups` / `topics` 均可用）。*

### 第二步：一键初始化与启动

```bash
git clone https://github.com/SpeedupMaster/wechat-telegram-bridge.git
cd wechat-telegram-bridge
sh setup.sh
```

`setup.sh` 会引导填写 `.env`、初始化 `./data/` 目录、拉起全部容器并打印一次性配对码：

```text
在 Telegram 里打开你的机器人，发送：

    /login 3f9a1c07
```

<details>
<summary><b>💡 不使用 <code>setup.sh</code>？查看手动部署命令</b></summary>

```bash
cp .env.example .env
# 编辑 .env 填入 TG_BOT_TOKEN、TG_API_ID、TG_API_HASH
docker compose up -d
docker compose logs telegram-bridge | grep "PAIRING CODE"
```
</details>

### 第三步：配对与零明文登录

在 Telegram 私聊你的机器人完成以下 3 步：

1. **安全配对**：发送 `/login 配对码`（仅能查看服务器日志的人可完成配对）。
2. **登录 Telegram 账号（MTProto 模式）**：
   - **💬 验证码登录（推荐）**：点「📱 一键使用当前手机号」→ 收到验证码后在**内联数字键盘**逐位点按并确认（全程不发明文验证码，防 Telegram 判定泄露注销）→ 如开了两步验证按提示输入密码（验证后自动秒删）。
   - **📷 扫码登录**：在电脑/网页端打开对话时，可用手机 Telegram「设置 → 设备 → 关联桌面设备」扫码完成。
   - *若使用话题模式（`BRIDGE_MODE=topics`），建一个开启「话题」的群、把 Bot 设为管理员（勾选「管理话题」）并在群内发 `/forum` 即可。*
3. **登录微信**：机器人自动触发微信登录（老设备优先推送**手机一键确认**，首次则发送二维码）；收到「**✅ 微信已登录**」即部署完成！

> [!TIP]
> **手机点击「登录」后久未响应？** 部分微信环境在设备确认登录时需要手机直连服务器 TCP `8050-8100` 端口。若约 90 秒仍无响应，在 VPS 防火墙临时放行 TCP `8050-8100`，登录成功后关闭即可。

### 第四步：开启 Mini App 全家桶（强烈推荐）

为本机 `127.0.0.1:8780` 配上一个公网 HTTPS 地址并在 `@BotFather` 注册短名称，即可解锁上文全部 8 大 Mini App（包括浏览器要求 HTTPS 的实时音视频通话）。

#### 1. 配置公网 HTTPS（推荐内置 Cloudflare Tunnel，免开端口、免证书）

1. 登录 Cloudflare 控制台 → **Zero Trust → Networks → Tunnels** → 创建 **Cloudflared** 隧道并复制 Token（`eyJ...`）。
2. 在隧道的 **Public Hostname** 添加一条路由：子域名如 `app.example.com`，**Service Type** 选 `HTTP`，**URL** 填 `127.0.0.1:8780`。
3. 在 `.env` 中加入以下配置并启动隧道：
   ```ini
   WEB_APP_URL=https://app.example.com
   COMPOSE_PROFILES=cloudflare
   CF_TUNNEL_TOKEN=eyJ...
   ```
   ```bash
   docker compose up -d cloudflared
   docker compose up -d --no-deps telegram-bridge
   ```

> [!WARNING]
> 请勿对该子域名启用 Cloudflare Access 鉴权、Bot Fight Mode 或交互式质询，否则 Mini App 无法加载或通话 WebSocket 会断开；也不要使用每次重启都会变域名的 `trycloudflare.com` 临时隧道。

<details>
<summary><b>🌐 使用自建 Caddy / Nginx 反向代理（替代 Cloudflare Tunnel）</b></summary>

1. 将域名（如 `app.example.com`）解析至 VPS 公网 IP 并放行 `80` / `443`。
2. **Caddy 示例**（自动签证书并原生支持 WebSocket）：
   ```caddyfile
   app.example.com {
       reverse_proxy 127.0.0.1:8780
   }
   ```
   **Nginx 注意**：需显式开启 WebSocket 升级头（`proxy_http_version 1.1; proxy_set_header Upgrade $http_upgrade; proxy_set_header Connection "upgrade";`）并将 `proxy_read_timeout` 设为 `3600s`（支持挂载子路径如 `https://example.com/wxapp`，转发时需保留前缀）。
3. 在 `.env` 写入 `WEB_APP_URL=https://app.example.com` 并执行 `docker compose up -d --no-deps telegram-bridge`。
</details>

#### 2. 在 `@BotFather` 注册为原生 Mini App

1. 私聊 `@BotFather` 发送 `/newapp` → 选择你的机器人 → **Web App URL** 填你的 `WEB_APP_URL` → 设置一个短名称（如 `app`）。
   - *顺手推荐*：给机器人开启 `/setinline` 并顺手开启 **`/setinlinefeedback` → `100%`**，这样在 MTProto 群组模式下，你本人发出的名片、合并转发聊天记录以及手机端发出的微信红包都会靠右显示且自带底部原生按钮（单聊发出的右侧红包在对方领取后也能原地变暗并保留按钮）。
2. 将短名称写入 `.env` 并无感重启桥接容器：
   ```ini
   WEB_APP_NAME=app
   ```
   ```bash
   docker compose up -d --no-deps telegram-bridge
   ```

<details>
<summary><b>🎙️ 实时音视频通话使用说明与上游限制</b></summary>

- **麦克风与摄像头**：首次接听/拨打需授权权限；若个别客户端内置 WebView 不支持采集，页面会提示「在浏览器中打开」；摄像头未授权时自动降级为仅语音。
- **防回声与断线恢复**：建议佩戴耳机并保持页面在前台；若误关页面，**20 秒内**点消息卡片上的「🎧 通话界面」即可无缝恢复，超时则自动挂断。
- **协议与时长**：支持 Calls Protocol v3 / v4 自动协商（视频需 `agent-wechat >= 3.0.0`，v4 需 `>= 3.8.0` 支持切镜头与拥塞清队）；单聊与群发起呼叫时自动播放 Soft Ripple 去电回铃音（接通、首位成员入会或取消挂断即时静音）；单聊来电可接听 58 秒、群邀请 45 秒、主叫 60 秒无应答自动取消（`>= 4.0.0`）；单次通话最长 **24 小时**（需 `agent-wechat >= 4.15.0`，旧版上限为 20 分钟）。
- **原生 P2P VoIP 息屏接听（`/voip`）**：在配置 `TG_API_ID` / `TG_API_HASH` 后，可在机器人私聊发 `/voip` 登录第二个 Telegram 用户账号作为「话务桥接小号」（内置 `ntgcalls` WebRTC 引擎），解锁 **iOS CallKit / Android 锁屏全屏响铃、蓝牙耳机/车载按键直接接听、贴耳息屏以及 1v1 与群视频原生画中画悬浮窗**（覆盖 1v1 语音、微信群语音实时混音、1v1 视频及最多 4 路自适应宫格同屏的原生群视频；主号隐私设置 `Calls` 建议将小号加入 `Always Allow`）。
- **群管理权限说明**：按仓库 `compose.yaml` 部署时自动使用 daemon owner 令牌，自带完整 `admin` 权限，无需额外配置。
</details>

---

<a id="commands"></a>

## 🎯 日常使用与命令速查

### 5 个高频实用技巧

1. **原样转发 / 合并转发**：直接用 Telegram 原生 **Forward** 即可——单条自动原样转发，多选多条自动合并打包为微信 `49/19` 聊天记录卡片。
2. **双向引用与真实 `@`**：长按回复消息即微信引用；群内打 `@成员名` 或 `@所有人` 触发微信原生强提醒（发 `/members` 可一键点按复制）。
3. **极速撤回**：消息发出后在撤回时限内（普通消息 **2 分钟**、文件 **3 小时**）直接删除该单条消息（或回复发 `/recall`）即可同步撤回微信端。
4. **发无损原图**：直接发图或勾选「**作为文件发送**」（≤ 25 MB 静态图），到达微信均展示为高清原图。
5. **内部备注**：以 `//` 开头的消息仅保留在 Telegram 群/话题内，不会发到微信。

### 最高频命令一览

机器人启动时会自动注册斜杠 `/` 菜单（私聊与群聊独立展示），无需去 `@BotFather` 手动配置：

| 命令 | 场景 | 功能说明 |
| :--- | :---: | :--- |
| `/contacts` | 私聊 | 打开仿微信 **通讯录 Mini App**（新朋友、星标、群聊、标签、公众号、黑名单、加好友，别名 `/txl`） |
| `/moments [好友]` | 私聊 / 好友群 | 打开仿微信 **朋友圈 Mini App** 或指定好友相册（支持发/删动态与点赞评论，别名 `/pyq`） |
| `/fav [关键词]` | 私聊 / 群内 | 浏览与管理 **微信收藏夹 Mini App**；群内回复消息发 `/fav` 可直接收藏该消息（别名 `/favorites`） |
| `/call [成员]` | 好友 / 微信群 | 发起单聊语音/视频通话，或在微信群内勾选成员发起多人音视频通话 |
| `/contact` | 好友会话 | 打开 **好友资料 Mini App**（备注、标签、星标、黑名单、朋友圈权限、发起通话，别名 `/info`） |
| `/group` | 微信群 | 打开 **群管理 Mini App**（成员网格、群二维码、群公告、群备注、邀请/踢人、退群，别名 `/groupinfo`） |
| `/find [关键词]` | 私聊 | 搜索微信联系人/群聊（支持拼音、标签名与群备注），点按钮直接打开会话 |
| `/transfers` | 私聊 / 群内 | 查看待处理微信转账，支持二次确认收款或退还 |
| `/card [关键词]` | 任意会话 | 向当前会话发送好友、公众号或本人的微信名片（别名 `/sharecard`） |
| `/status` | 私聊 | 查看运行时长、收发统计、绑定会话数、微信在线态与待处理请求/转账数 |

<details>
<summary><b>📖 展开查看完整命令速查表（全部私聊与群/话题命令）</b></summary>

#### 私聊机器人命令

| 命令 | 说明 |
| :--- | :--- |
| `/find [关键词]` | 搜索联系人与微信群（不填列出最近会话；支持拼音/首字母、标签名与群备注搜索） |
| `/open [关键词]` | 为指定联系人或微信群新建 Telegram 群/话题并主动发起聊天 |
| `/chats [关键词]` | 查看当前已绑定的所有微信会话列表（别名 `/list`） |
| `/link [关键词]` | `groups` 模式交互式绑定现有 Telegram 群；也支持 `/link 微信ID TG群ID` 直接绑定独立群 |
| `/contacts` | 打开仿微信通讯录 Mini App（别名 `/txl`） |
| `/moments [好友 \| me \| ID]` | 打开朋友圈或指定好友相册 Mini App（别名 `/pyq`，需配 `WEB_APP_URL`） |
| `/fav [关键词 \| 类型 \| tags]` | 浏览、搜索与管理微信收藏夹（配 `WEB_APP_URL` 附 Mini App 入口，别名 `/favorites`） |
| `/requests` | 查看待处理的微信好友请求并一键通过（支持「仅聊天」或「通过并聊天」） |
| `/transfers [in \| out]` | 查看待处理的微信转账并二次确认收款或退还 |
| `/labels [add \| rename \| del \| refresh]` | 查看与管理微信联系人标签 |
| `/add 微信号 [验证消息]` | 按微信号搜索用户并发送好友请求 |
| `/newgroup 关键词 … [\| 群名]` | 搜索并勾选至少 2 位好友新建微信群 |
| `/syncnames` | 从微信重新拉取全部好友资料与备注（不批量改 Telegram 标题，完成后列出不一致会话） |
| `/status` | 查看运行时长、收发统计、微信登录态与待处理提醒 |
| `/wxlogin` | 手动触发微信重新登录（手机确认或扫码） |
| `/voip` | 登录或管理原生 VoIP 话务桥接小号（支持测试响铃、动态开关与解绑） |
| `/start` | 查看精简介绍、当前运行模式与快速上手说明 |
| `/help` | 查看完整使用指南 |

#### 桥接群 / 话题内命令

| 命令 | 适用 | 说明 |
| :--- | :---: | :--- |
| `/wx` | 通用 | 查看当前群/话题绑定的微信名称与原始会话 ID |
| `/contact` | 好友 | 打开好友资料卡 / Mini App（备注、标签、星标、黑名单、朋友圈权限，别名 `/info`） |
| `/group` | 微信群 | 打开微信群资料卡 / Mini App（成员、公告、二维码、邀请/移出、退群，别名 `/groupinfo`） |
| `/call [成员]` | 通用 | 拨打单聊/群语音与视频通话（需配 `/voip` 话务小号或 `WEB_APP_URL`） |
| `/card [关键词 \| me]` | 通用 | 发送好友、公众号或本人的原生微信名片（别名 `/sharecard`） |
| `/pat [成员 \| me]` | 通用 | 拍一拍好友或群成员（支持回复消息直接拍发送者，`/pat me` 拍自己） |
| `/jielong [标题 \| 第一条]` | 微信群 | 发起群接龙；回复接龙发 `/jielong 内容` 或点「➕ 参与接龙」按钮参与 |
| `/fav [add 文字]` | 通用 | 回复消息收藏到微信收藏夹，或直接新建文字收藏 |
| `/remark [新备注]` | 通用 | 修改好友备注或群私有备注（`/remark -` 清除，留空查看） |
| `/labels` | 好友 | 快速编辑该好友的微信标签 |
| `/moments` | 好友 | 在 Mini App 中打开该好友的朋友圈（别名 `/pyq`） |
| `/transfers [in \| out \| all]` | 通用 | 查看当前会话（或全部会话）待处理微信转账 |
| `/members [关键词]` | 微信群 | 列出群成员，点代码块即可复制 `@名字`（别名 `/at`） |
| `/announce [内容]` | 微信群 | 发布纯文本群公告（`/announce -` 清空，仅群主/管理员） |
| `/groupqr` | 微信群 | 实时获取群邀请二维码（约 7 天有效，不落盘） |
| `/groupname 新群名` | 微信群 | 修改微信群名（所有人可见） |
| `/myname [昵称]` | 微信群 | 修改我在本群的群昵称（`/myname -` 清除） |
| `/invite` / `/kick [关键词]` | 微信群 | 勾选好友邀请进群 / 移出群成员（移出需群主/管理员） |
| `/mute` / `/unmute` | 通用 | 开关当前微信会话免打扰 |
| `/pin` / `/unpin` | 通用 | 置顶 / 取消置顶当前微信会话 |
| `/fold` / `/unfold` | 通用 | 折叠 / 取消折叠已免打扰的普通群聊、单聊或企微单聊到「折叠的群聊」 |
| `/leave` | 微信群 | 确认后退出微信群（聊天记录保留，可顺手解绑） |
| `/recall` | 通用 | 回复自己发出的消息撤回对应微信消息（普通消息 2 分钟、文件 3 小时内有效） |
| `/rename` | 通用 | 拉取最新微信备注/群名并同步为当前群/话题标题（别名 `/title`） |
| `/avatar` | 独立群 | 重新拉取微信头像并同步为当前 Telegram 群头像 |
| `/link [关键词]` | 通用 | 绑定或改绑当前群/话题；`topics` 模式下在未开话题的普通群发此命令可单独绑出独立群 |
| `/unlink` | 通用 | 解除当前群/话题的绑定（`topics` 模式独立群解绑后消息自动回到话题群） |
| `/forum` | `topics` | 将当前开启了话题的超级群设为桥接主群 |
| `/oaforum [off]` | 通用 | 将当前话题群设为**公众号/服务号专用话题群**（每个公众号一独立话题，`off` 取消） |
| `/help` | 通用 | 查看群内命令帮助 |

> **话题模式补充**：`General` 主话题内的普通消息不会转发到微信；子话题被删后收到新消息会自动重建；如需将某常用会话单独拎出，新建未开话题的普通群、拉 Bot 设为管理员后发 `/link` 即可。
</details>

---

<a id="config"></a>

## ⚙️ 配置说明

配置分为两层：**`.env` 环境变量**（优先级更高，涵盖绝大部分常用设置）与可选的 **`config/config.toml`**（精细行为微调）。

### 常用环境变量（`.env`）

| 分类 | 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| **核心 MTProto** | `TG_BOT_TOKEN` | 必填 | `@BotFather` 获取的机器人 Token |
| | `TG_API_ID` / `TG_API_HASH` | 推荐填写 | `my.telegram.org` 获取；留空则回退 HTTP Bot API 极简模式 |
| | `BRIDGE_MODE` | `groups` | `groups`（一会话一群）或 `topics`（单群多话题） |
| | `TG_TRANSFER_WORKERS` | `0` | 大文件（≥ 2 MB）并发 MTProto 连接数（`0` = 自动 4–8 连接，`1` = 单连接，`2`–`16` = 指定上限） |
| **Mini App 与隧道** | `WEB_APP_URL` | 空 | Mini App 服务的公网 HTTPS 地址（向下兼容旧名 `CALL_WEB_URL`） |
| | `WEB_APP_NAME` | 空 | `@BotFather` `/newapp` 注册的 Mini App 短名称（兼容 `CALL_WEB_APP`） |
| | `COMPOSE_PROFILES` / `CF_TUNNEL_TOKEN` | 空 | 设为 `cloudflare` 并填隧道 Token 即自动拉起内置 `cloudflared` |
| **增强选项** | `TG_OA_FORUM_CHAT` | `0` | 公众号/服务号专用话题群 ID（也可在话题群发 `/oaforum` 指定） |
| | `TYPING_INDICATOR` | `true` | MTProto 模式下将 Telegram「正在输入 / 录制语音」状态同步到微信 1:1 私聊（需 `agent-wechat >= 4.8.0`，隐私敏感可设为 `false`） |
| | `MOMENT_NOTIFICATIONS` | `true` | 将朋友圈实时互动通知（点赞、评论、回复、@提醒）推送到机器人私聊（需 `agent-wechat >= 4.4.0`） |
| | `EMOJI_TO_WECHAT` | `false` | 将 Telegram 常见 Emoji 反向转为微信自带小黄脸代码（如 `😁` → `[呲牙]`） |
| | `AUTO_RELOGIN` | `false` | 微信掉线后随机延迟自动重登一次（需手机开启「自动登录该设备」，内置防顶号与冷却保护） |

<details>
<summary><b>📑 展开查看完整环境变量清单与 <code>config/config.toml</code> 高级配置</b></summary>

#### 其余环境变量（`.env`）

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `TG_PROXY` | 空 | 连接 Telegram 的代理地址，如 `socks5://127.0.0.1:7890`（海外 VPS 留空） |
| `TG_BOT_API_URL` | `https://api.telegram.org` | 自建 Local Bot API Server 地址（仅未填 `TG_API_ID`/`TG_API_HASH` 时生效） |
| `TG_FORUM_CHAT` | `0` | `topics` 模式话题群 ID（`-100...`），留空可在群内发 `/forum` 指定 |
| `BRIDGE_OFFICIAL_ACCOUNTS` | `true` | 是否桥接微信公众号/服务号推送 |
| `WEB_APP_LISTEN` | `127.0.0.1:8780` | Mini App 网页服务本机监听地址（兼容 `CALL_WEB_LISTEN`） |
| `CALL_HEVC_RECEIVE` | `false` | 网页版/Mini App 微信视频通话中开放 H.265/HEVC 直通接收（仅作用于网页版 WebCodecs 硬件解码直通，不影响原生 VoIP） |
| `VOIP_CALLS` | `true` | 是否在已登录 `/voip` 话务小号时启用原生 Telegram P2P VoIP 呼叫 |
| `VOIP_VIDEO_CODEC` | `h264` | 原生 1v1 / 群视频编码（`h264` 无 `libx264` 时自动回退 `jpeg`；或 `jpeg` / `off`） |
| `VOIP_VIDEO_QUALITY` | `720p` | 1v1 原生 H.264 视频分辨率档位（`480p` @15fps / `720p` @20fps 默认 / `1080p` @24fps 高清，需 CPU 充裕且 `agent-wechat >= 4.12.1`；群视频遵循微信会议上限自动协商 `640×480` @15fps 并支持 1～4 人自适应宫格同屏） |
| `VOIP_DYNAMIC_NAME` | `true` | 呼叫前动态将话务小号显示名称设为当前微信来电人/群名（内置防 FloodWait 限流） |
| `VOIP_RESTORE_NAME` | `true` | 通话结束后自动将话务小号显示名称恢复为原昵称（若距上次改名不足 20 秒冷却期则空闲后延迟恢复） |
| `ARTICLE_PROXY` | 空 | 仅用于小红书抓取及抖音/B 站短链解析的独立代理（与 `TG_PROXY` 独立） |
| `LOCATION_COORD_SYSTEM` | `gcj02` | Telegram → 微信发送位置时的输入坐标系（`gcj02` 适配 iOS Apple Maps 与国内地图选点防二次偏移；`wgs84` 供纯裸 GPS 客户端开启偏移转换） |
| `LOCATION_REVERSE_GEOCODE` | `true` | Telegram 发送纯坐标位置时自动逆地理编码补全地点名称与详细地址（免 Key 默认使用 OpenStreetMap Nominatim） |
| `TENCENT_MAP_KEY` / `AMAP_KEY` | 空 | 可选腾讯位置服务 WebService Key 或高德 Web服务 Key；配置后国内位置优先返回微信级精细商户/写字楼 POI，海外自动回退 OpenStreetMap |
| `AGENT_WECHAT_VERSION` | `latest` | 上游 `agent-wechat` 镜像版本标签（如固定为 `v4.15.0`） |
| `AGENT_WECHAT_COMPUTER_NAME` | `ubuntu-desktop` | 自定义上报给微信的已登录设备名称（限 1–100 UTF-8 字节、不能含控制字符，用于登录与会话续期，需 `agent-wechat >= 4.14.0`；改完执行 `docker compose up -d agent-wechat` 生效） |

#### 高级配置（`config/config.toml`）

执行 `cp config.example.toml config/config.toml` 按需修改，随后 `docker compose restart telegram-bridge` 生效：

| 配置项 (`[bridge]`) | 默认值 | 说明 |
| :--- | :--- | :--- |
| `title_direct` / `title_group` | `"{name}"` / `"👥 {name}"` | 私聊 / 群聊对应的 Telegram 标题模板 |
| `bridge_groups` | `true` | 是否桥接微信群聊消息 |
| `bridge_official_accounts` | `true` | 是否桥接公众号/服务号推送 |
| `official_accounts_forum_chat` | `0` | 公众号专用话题群 ID（环境变量 `TG_OA_FORUM_CHAT`） |
| `forward_outgoing` / `outgoing_silent` | `true` / `true` | 是否将手机端自发消息同步至 Telegram / 是否静音发送 |
| `sync_avatar` | `true` | 自动建群时同步微信头像为群头像（仅 `groups` 模式） |
| `mark_read_on_reply` | `true` | 在 Telegram 回复后自动将对应微信会话标为已读 |
| `create_interval_seconds` | `20` | 两次自动建群最小间隔秒数，防触发限流 |
| `max_media_mb` | `512` | 单个媒体文件收发体积上限（MiB，默认对齐 `agent-wechat` 512 MiB 文件/视频上限） |
| `tg_transfer_workers` | `0` | 大文件并发 MTProto 连接数（`0` 自动，`1` 单连接，`2`–`16` 指定上限） |
| `call_notifications` | `true` | 是否推送微信音视频来电通知与一键拒接按钮 |
| `link_card_images` | `true` | 是否将分享链接渲染为微信风横向图文卡片 |
| `xhs_reader` / `douyin_reader` / `bilibili_reader` | `true` | 是否在 Mini App 内置阅读器 / 官方嵌入播放器中打开对应平台卡片 |
| `links_in_app` | `true` | 其余网页卡片（含公众号）在 Mini App 内原地打开并附「🔗 原链接」 |
| `article_proxy` | `""` | 小红书抓取与短链解析独立代理（支持 `http`/`https`/`socks5`/`socks5h`） |
| `friend_requests` | `true` | 是否将新的微信好友请求推送到机器人私聊 |
| `moment_notifications` | `true` | 是否将朋友圈实时互动通知推送到机器人私聊（环境变量 `MOMENT_NOTIFICATIONS`，需 `agent-wechat >= 4.4.0`） |
| `typing_indicator` | `true` | 是否在 MTProto 模式下将输入/录制语音状态同步到微信 1:1 私聊（环境变量 `TYPING_INDICATOR`，需 `agent-wechat >= 4.8.0`） |
| `auto_rename` | `true` | 微信备注/群名变化后是否自动更新 Telegram 标题 |
| `gif_as_sticker` | `true` | 是否将 Telegram 发送的 GIF 转为微信原生表情 |
| `emoji_to_wechat` | `false` | 是否将常见 Emoji 反向转为微信自带小黄脸代码 |
| `location_coord_system` | `"gcj02"` | Telegram → 微信位置输入坐标系（`"gcj02"` 或 `"wgs84"`，环境变量 `LOCATION_COORD_SYSTEM`） |
| `location_reverse_geocode` | `true` | 纯坐标位置自动逆地理编码开关（环境变量 `LOCATION_REVERSE_GEOCODE`） |
| `tencent_map_key` / `amap_key` | `""` / `""` | 可选腾讯位置服务 / 高德开放平台逆地理编码 Key（环境变量 `TENCENT_MAP_KEY` / `AMAP_KEY`） |
| `auto_relogin` | `false` | 掉线后自动重登开关（防顶号 `-100` 跳过，失败提醒手动登录） |
| `auto_relogin_delay_min` / `max` | `45` / `180` | 掉线后发起自动重登前的随机延迟区间（秒） |
| `auto_relogin_timeout_seconds` | `60` | 单次静默重登超时秒数 |
| `auto_relogin_cooldown_seconds` | `3600` | 两次自动重登之间的最小冷却秒数（持久化） |
| `skip_threads` | `["weixin"]` | 忽略不桥接的微信会话 ID 列表 |
</details>

---

## 🛠️ 运维更新与开发

### 无感更新 `telegram-bridge`（微信长连接不断线）

更新桥接容器时**务必加上 `--no-deps`**，不会重启 `agent-wechat`，微信登录态全程保持在线：

```bash
# 拉取最新预构建镜像更新
docker compose pull telegram-bridge
docker compose up -d --no-deps telegram-bridge

# 或拉取源码在本机构建更新
git pull
docker compose -f compose.yaml -f compose.build.yaml up -d --no-deps --build telegram-bridge
```

<details>
<summary><b>🧰 常用运维命令与数据持久化目录（<code>./data/</code>）</b></summary>

#### 常用运维命令

| 操作场景 | 执行命令 |
| :--- | :--- |
| 查看桥接实时日志 | `docker compose logs -f --tail 100 telegram-bridge` |
| 查看微信守护进程日志 | `docker compose logs -f --tail 100 agent-wechat` |
| 停止全部服务（数据保留） | `docker compose down` |
| 升级 `agent-wechat` | 修改 `.env` 中 `AGENT_WECHAT_VERSION` 后执行 `docker compose pull agent-wechat && docker compose up -d` |
| 诊断数据目录与空间预览（`>= 4.5.0`） | `docker compose exec agent-wechat wx daemon doctor --server-config /etc/agent-wechat/server/config.toml` |
| 离线清理并压缩 `control.sqlite`（`>= 4.5.0`） | `docker compose stop agent-wechat && docker compose run --rm --no-deps agent-wechat daemon doctor --fix --server-config /etc/agent-wechat/server/config.toml && docker compose start agent-wechat` |
| 更换绑定的 Telegram 账号 | `docker compose down && rm -rf data/bridge-data/ && docker compose up -d` 后重新配对 |
| 清理旧镜像 | `docker image prune -f` |

> [!NOTE]
> **关于 `wx daemon doctor --fix` 离线维护（`agent-wechat >= 4.5.0`）**：不带 `--fix` 的 `wx daemon doctor` 为纯只读诊断，停服状态下会预览各账号 `control.sqlite` 可回收的行数与磁盘空间；带 `--fix` 必须在 `agent-wechat` 停止时运行（镜像入口点已为 `wx`，因此 `docker compose run` 直接传 `daemon doctor --fix ...`），会一次性应用保留策略并执行 `VACUUM` 释放空间，同时清理残留死进程文件，**绝不会**删除 `.sqlite-recovery-*` 恢复备份、微信账号资料或损坏数据库。

#### 持久化目录与备份建议

| 路径 | 建议备份 | 说明 |
| :--- | :---: | :--- |
| `.env` 与 `config/` | **是** | 环境变量密钥与自定义高级配置 |
| `data/bridge-data/` | **是** | SQLite 数据库 `bridge.db`（会话映射、消息映射、事件游标）与 `user.session` |
| `data/wechat-data/` | **是** | `agent-wechat` 持久化的微信设备信息与登录态 |
| `data/wechat-token/` | **是** | 容器间通信的守护进程 API Token |
| `data/wechat-config/` | 否 | 启动时由 `token-init` 自动生成的配置 |
| `data/wechat-scratch/` | 否 | 媒体与表情处理的临时缓存 |
</details>

<details>
<summary><b>💻 本地运行、单元测试与项目结构</b></summary>

#### 本地运行要求与启动

需要 **Python 3.11+** 与运行中的 `agent-wechat`（默认 `http://127.0.0.1:6174`）；推荐系统安装 `ffmpeg`、`gifsicle` 及中文字体 / Emoji 字体（如 `fonts-noto-cjk`、`fonts-noto-color-emoji`）：

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

export TG_API_ID=123456
export TG_API_HASH="your_api_hash"
export TG_BOT_TOKEN="123456:ABC-DEF..."
export WECHAT_TOKEN="your_agent_wechat_token"

python -m bridge                 # 加 -v 输出 Debug 详细日志
python -m unittest discover -s tests -v   # 运行离线单元测试套件
```

#### 项目目录结构

```text
.
├── bridge/
│   ├── __main__.py        # CLI 入口（python -m bridge [config.toml] [-v]）
│   ├── core.py            # 双向桥接核心装配、生命周期、SSE 事件流与消息收发撤回
│   ├── tgtransfer.py      # Telegram 大文件 512 KiB 多连接并发收发引擎
│   ├── wechat.py          # agent-wechat HTTP/SSE/WS 客户端、流式下载与断点续传
│   ├── botapi.py          # 免 API_ID/API_HASH 的轻量 HTTP Bot API 客户端
│   ├── login.py           # 配对码引导、内联数字键盘零明文登录与微信重登
│   ├── commands.py        # 私聊/群管理命令、/forum /oaforum 与交互式绑定选择器
│   ├── calls.py           # 微信音视频来电与群通话信令状态机、/call 发起
│   ├── cards.py           # 微信风横向图文/名片/聊天记录卡片渲染（Pillow）
│   ├── forwards.py        # Telegram 原生转发/合并转发与聊天记录摘要渲染
│   ├── media_groups.py    # 双向媒体组合集（Telegram 相册 <-> 微信 media_batch / mediaGroup 与原组重试）
│   ├── typing.py          # Telegram MTProto 输入/录语音状态 -> 微信 1:1 typing 指示器同步
│   ├── contacts.py        # 好友请求卡片、/requests、/add、/contact 资料与权限
│   ├── groups.py          # 微信群资料、公告、二维码、备注、建群、成员管理与退群
│   ├── labels.py          # 微信联系人标签管理
│   ├── favorites.py       # 微信收藏夹 /fav 浏览、搜索、新增与标签编辑
│   ├── moments.py         # 微信朋友圈 /moments 入口与辅助
│   ├── transfers.py       # 待处理微信转账列表与二次确认收款/退还
│   ├── stickers.py        # 贴纸与微信原生表情（含 WXGF v0–v5 动图）双向转换
│   ├── emojis.py          # 微信小黄脸（简/繁/英/斜杠/PUA）与 Unicode Emoji 互转
│   ├── article.py         # Mini App 阅读器公共会话、缓存与跳转渲染
│   ├── xhs.py / douyin.py / bilibili.py / embed.py  # 各平台预抓与嵌入播放器
│   ├── formatting.py      # 正文格式化、帮助文案、命令菜单与 @提及解析
│   ├── store.py           # SQLite 状态存储（绑定、消息映射、游标与容量治理）
│   ├── config.py / tghtml.py / mem.py  # 配置解析、HTML 实体扩展与内存裁剪
│   ├── webapp/            # 统一 aiohttp Telegram Mini App 服务端
│   │   ├── server.py      # 路由注册、生命周期、startapp 分发与后台预热缓存
│   │   ├── auth.py        # initData 校验、handoff ticket 与 HMAC 签名
│   │   ├── calls.py       # CallSession、WXV1/WXCM 音视频帧 WebSocket 中转
│   │   ├── moments.py     # 朋友圈 Feed/相册、点赞评论、发/删动态与媒体代理
│   │   ├── directory.py   # 通讯录 Mini App 路由、拼音索引与单飞缓存
│   │   ├── contacts.py    # 好友资料卡、标签、星标/黑名单与聊天设置 RPC
│   │   ├── groups.py      # 群管理 Mini App、实时二维码与成员管理 RPC
│   │   ├── favorites.py   # 收藏夹列表、搜索、Markdown 笔记与批量操作 RPC
│   │   ├── history.py     # 合并聊天记录（49/19）解析、媒体代理与嵌套展开
│   │   └── reader.py / media.py  # 外链阅读器、头像代理与 Range 支持
│   └── web/               # 仿微信 WeUI Mini App 静态前端模板
│       ├── moments.html   # 朋友圈浏览、互动与发表页
│       ├── directory.html # 仿微信通讯录主页
│       ├── contact.html   # 好友资料与权限管理页
│       ├── group.html     # 微信群聊信息与管理页
│       ├── favorites.html # 微信收藏夹与批量标签管理页
│       ├── history.html   # 合并转发聊天记录详情页
│       ├── call.html / worklet.js  # 实时音视频通话与 PCM16 AudioWorklet
│       └── reader.html / player.html / redirect.html  # 阅读器与嵌入播放器
├── tests/                 # 按功能拆分的离线单元测试套件
├── docs/                  # GitHub Pages 展示页与 README 视觉素材
├── compose.yaml           # Docker Compose（token-init + agent-wechat + telegram-bridge + cloudflared）
├── compose.build.yaml     # 本机构建覆盖文件
├── Dockerfile             # 内置 ffmpeg、gifsicle 与 Noto CJK/Emoji 字体
└── setup.sh               # VPS 一键交互式部署脚本
```
</details>

---

<a id="faq"></a>

## ❓ 常见问题 (FAQ)

<details>
<summary><b>1. 微信账号有什么安全注意事项？</b></summary>

`agent-wechat` 属于非官方协议客户端，首次登录在微信设备管理中会显示为新设备。建议仅用于个人日常沟通，切勿用于高频群发、自动拉群或营销行为；初次使用可先用小号验证稳定性。
</details>

<details>
<summary><b>2. 为什么首次启动后没有同步之前的微信历史消息？</b></summary>

为避免首次启动把大量旧消息瞬间灌入 Telegram 触发建群限流，桥接初次连接仅记录最新事件游标，从启动时刻起转发新消息。若需主动联系尚未发来新消息的好友，私聊机器人发 `/contacts` 或 `/find` 即可。
</details>

<details>
<summary><b>3. 自动建群会触发 Telegram 频率限制或占满群上限吗？</b></summary>

- **频率限制**：内置自动等待重试与 `create_interval_seconds = 20` 限速保护。
- **数量上限**：`groups` 模式默认创建**普通群（Basic Group）**，不占用账号 500 个超级群/频道配额；手动升级为超级群时桥接也会自动跟踪迁移并更新群 ID。
- 若微信群非常多，可设为 `BRIDGE_MODE=topics` 使用话题模式。
</details>

<details>
<summary><b>4. 找不到配对码，或输错多次被锁定怎么办？</b></summary>

- 查看配对码：`docker compose logs telegram-bridge | grep "PAIRING CODE"`
- 为防暴力枚举，连续输错 10 次会自动锁定；执行 `docker compose restart telegram-bridge` 即可生成新配对码。
</details>

<details>
<summary><b>5. 发送消息后提示 <code>needs_review</code> 是什么意思？</b></summary>

表示 `agent-wechat` 已提交发送请求，但未在预期时间内收到微信服务器的明确回执。为避免盲目重试导致重复发消息，桥接会提示你打开手机微信核对该消息是否已发出。
</details>

<details>
<summary><b>6. 为什么个别表情显示为静态图，或提示无法获取？</b></summary>

- **WXGF 动图**：容器内置 `ffmpeg` 时会自动解码为透明 `.webm` 动态贴纸；仅在超体积上限或不支持编码布局时回退单帧 `.webp` 或给出明确提示。
- **无法获取的表情**：极少数商城加密表情在消息体中不携带可下载 CDN 链接，属上游协议限制。
- **企业微信媒体**：企业微信联系人（`@openim`）与外部群（`@im.chatroom`）的加密媒体需要 `agent-wechat >= 3.0`。
</details>

<details>
<summary><b>7. 如何开启 Debug 级别的详细日志？</b></summary>

在 `compose.yaml` 的 `telegram-bridge` 服务下添加 `command: ["-v"]` 后执行 `docker compose up -d --no-deps telegram-bridge`；本地运行直接执行 `python -m bridge -v`。
</details>
