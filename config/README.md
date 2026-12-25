可选：把 `config.example.toml` 复制到这里，命名为 `config.toml`，用来精细化调整行为参数（群名模板、话题群 ID、VoIP 档位、位置坐标系、自动重登、待补发队列等）。

部署凭证与基础接入项（`TG_*`、`BRIDGE_MODE`、`WEB_APP_URL/NAME`、`TENCENT_MAP_KEY`、`AMAP_KEY` 等）统一写在项目根目录的 `.env` 里，不要写在这里。
改完后执行 `docker compose restart telegram-bridge` 生效。
