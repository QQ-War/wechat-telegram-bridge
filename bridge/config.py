"""Settings: environment variables (.env) for credentials/endpoints plus optional config.toml for fine-grained options."""
from __future__ import annotations

import math
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class WeChatConfig:
    base_url: str = "http://127.0.0.1:6174"
    token: str = ""
    token_file: str = ""  # file holding the token (used by Docker Compose); `token` wins when both are set
    account: str = ""  # empty = use the only account; created automatically when there is none
    consumer: str = "telegram-bridge"

    def read_token(self) -> str:
        if self.token:
            return self.token
        if self.token_file:
            return Path(self.token_file).read_text(encoding="utf-8").strip()
        return ""


@dataclass
class TelegramConfig:
    api_id: int = 0
    api_hash: str = ""
    bot_token: str = ""
    proxy: str = ""  # e.g. socks5://127.0.0.1:7890 or http://127.0.0.1:7890
    api_url: str = "https://api.telegram.org"  # optional self-hosted Telegram Bot API server URL

    def __post_init__(self) -> None:
        if isinstance(self.api_id, bool):
            raise ValueError(f"[telegram] api_id must be an integer, not {self.api_id!r}")
        try:
            self.api_id = int(self.api_id or 0)
        except (TypeError, ValueError):
            raise ValueError(f"[telegram] api_id must be an integer, not {self.api_id!r}") from None
        if self.api_id < 0:
            raise ValueError(f"[telegram] api_id must be >= 0, not {self.api_id!r}")
        self.api_hash = str(self.api_hash or "").strip()
        self.bot_token = str(self.bot_token or "").strip()
        self.proxy = str(self.proxy or "").strip()
        self.api_url = str(self.api_url or "").strip().rstrip("/") or "https://api.telegram.org"
        if not self.api_url.lower().startswith(("https://", "http://")):
            raise ValueError(f"[telegram] api_url must start with https:// or http://, not {self.api_url!r}")

    @property
    def has_mtproto(self) -> bool:
        return bool(self.api_id and self.api_hash)


MODES = {"groups": "groups", "group": "groups", "topics": "topics", "topic": "topics", "forum": "topics"}
VOIP_VIDEO_CODECS = {"h264": "h264", "jpeg": "jpeg", "mjpeg": "jpeg", "off": "off"}
LOCATION_COORD_SYSTEMS = {"gcj02": "gcj02", "wgs84": "wgs84"}
VOIP_VIDEO_QUALITIES = {
    "480p": "480p",
    "480": "480p",
    "sd": "480p",
    "720p": "720p",
    "720": "720p",
    "hd": "720p",
    "1080p": "1080p",
    "1080": "1080p",
    "fhd": "1080p",
    "fullhd": "1080p",
}


@dataclass
class BridgeConfig:
    data_dir: str = "data"
    # "groups": one Telegram group per WeChat chat, created by your Telegram account (needs account login).
    # "topics": one forum supergroup, one topic per WeChat chat, run by the bot alone.
    mode: str = "groups"
    forum_chat: int = 0  # topics mode: the forum supergroup id (-100...); 0 = set it with /forum in the group
    title_direct: str = "{name}"
    title_group: str = "👥 {name}"
    # Optional forum supergroup id (-100...) to route official/service accounts as individual topics
    # (0 = disabled, or set dynamically by sending /oaforum in a forum supergroup).
    official_accounts_forum_chat: int = 0
    tg_transfer_workers: int = 0  # 0 = auto (4-8 parallel 512 KiB MTProto connections), 1 = stock Telethon, 2-16 = cap
    # Native Telegram P2P VoIP bridge via a secondary Telegram user account (/voip) + ntgcalls:
    voip_calls: bool = True
    voip_video_codec: str = "h264"  # "h264" (falls back to jpeg if libx264 missing), "jpeg" (640x480@15), or "off"
    voip_video_quality: str = "720p"  # H.264 resolution tier: "480p" (15fps), "720p" (20fps), or "1080p" (24fps)
    voip_dynamic_name: bool = True  # dynamically set secondary VoIP account name to caller/group before ringing
    voip_restore_name: bool = True  # restore secondary VoIP account's original display name after the call ends
    # Optional opt-in HEVC (H.265) passthrough video receive in call Mini App (default false for broadest compatibility).
    call_hevc_receive: bool = False
    # Telegram Mini App / web server (calls, chat history, Moments, Favorites, link readers; empty URL = off):
    # web_app_url is the public HTTPS address your reverse proxy forwards to web_app_listen.
    web_app_url: str = ""
    web_app_listen: str = "127.0.0.1:8780"
    web_app_name: str = ""  # optional BotFather Mini App short name: buttons open t.me/<bot>/<app> instead
    # Optional proxy used only for reader fetches (Xiaohongshu notes, Douyin / Bilibili short links); independent of
    # telegram.proxy.
    article_proxy: str = ""
    emoji_to_wechat: bool = False  # convert common Telegram Unicode emojis to WeChat [emoji] codes when sending
    # Outgoing Telegram -> WeChat location coordinate system ("gcj02" avoids double-shifting iOS/China map pins)
    # and reverse geocoding for plain coordinate pins (zero-key OSM Nominatim + optional Tencent LBS / Amap keys):
    location_coord_system: str = "gcj02"
    location_reverse_geocode: bool = True
    tencent_map_key: str = ""
    amap_key: str = ""
    # Optional one-shot auto-relogin after WeChat signs out (requires "自动登录该设备" enabled on mobile WeChat).
    auto_relogin: bool = False
    auto_relogin_delay_min: float = 45.0       # minimum human-like wait (seconds) before attempting auto-relogin
    auto_relogin_delay_max: float = 180.0      # maximum human-like wait (seconds) before attempting auto-relogin
    auto_relogin_timeout_seconds: float = 60.0  # how long to wait for silent auto-login to complete before giving up
    auto_relogin_cooldown_seconds: float = 3600.0  # minimum interval (seconds) between auto-relogin attempts
    # Durable SQLite outbox for retrying WeChat -> Telegram events while Telegram is temporarily unreachable.
    tg_retry_max_age_hours: float = 72.0
    tg_retry_max_items: int = 2000  # 0 disables persistent queuing
    skip_threads: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        mode = MODES.get(str(self.mode).strip().lower())
        if mode is None:
            raise ValueError(f"[bridge] mode must be \"groups\" or \"topics\", not {self.mode!r}")
        self.mode = mode
        if isinstance(self.forum_chat, bool):
            raise ValueError(f"[bridge] forum_chat must be a number, not {self.forum_chat!r}")
        self.forum_chat = int(self.forum_chat or 0)
        if isinstance(self.official_accounts_forum_chat, bool):
            raise ValueError(
                f"[bridge] official_accounts_forum_chat must be a number, not {self.official_accounts_forum_chat!r}"
            )
        self.official_accounts_forum_chat = int(self.official_accounts_forum_chat or 0)
        for name in (
            "voip_calls",
            "voip_dynamic_name",
            "voip_restore_name",
            "call_hevc_receive",
            "emoji_to_wechat",
            "location_reverse_geocode",
            "auto_relogin",
        ):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"[bridge] {name} must be true or false, not {getattr(self, name)!r}")
        if not isinstance(self.location_coord_system, str):
            raise ValueError(
                f"[bridge] location_coord_system must be \"gcj02\" or \"wgs84\", not {self.location_coord_system!r}"
            )
        lcs = LOCATION_COORD_SYSTEMS.get(self.location_coord_system.strip().lower())
        if lcs is None:
            raise ValueError(
                f"[bridge] location_coord_system must be \"gcj02\" or \"wgs84\", not {self.location_coord_system!r}"
            )
        self.location_coord_system = lcs
        for kname in ("tencent_map_key", "amap_key"):
            kval = getattr(self, kname)
            if not isinstance(kval, str):
                raise ValueError(f"[bridge] {kname} must be a string, not {kval!r}")
            setattr(self, kname, kval.strip())
        if not isinstance(self.voip_video_codec, str):
            raise ValueError(
                f"[bridge] voip_video_codec must be \"h264\", \"jpeg\", or \"off\", not {self.voip_video_codec!r}"
            )
        vcodec = VOIP_VIDEO_CODECS.get(self.voip_video_codec.strip().lower())
        if vcodec is None:
            raise ValueError(
                f"[bridge] voip_video_codec must be \"h264\", \"jpeg\", or \"off\", not {self.voip_video_codec!r}"
            )
        self.voip_video_codec = vcodec
        if not isinstance(self.voip_video_quality, str):
            raise ValueError(
                f"[bridge] voip_video_quality must be \"480p\", \"720p\", or \"1080p\", not {self.voip_video_quality!r}"
            )
        vqual = VOIP_VIDEO_QUALITIES.get(self.voip_video_quality.strip().lower())
        if vqual is None:
            raise ValueError(
                f"[bridge] voip_video_quality must be \"480p\", \"720p\", or \"1080p\", not {self.voip_video_quality!r}"
            )
        self.voip_video_quality = vqual
        if not isinstance(self.skip_threads, list) or not all(isinstance(x, str) for x in self.skip_threads):
            raise ValueError(f"[bridge] skip_threads must be a list of strings, not {self.skip_threads!r}")
        self.web_app_url = str(self.web_app_url or "").strip().rstrip("/")
        if self.web_app_url and not self.web_app_url.lower().startswith(("https://", "http://")):
            raise ValueError(f"[bridge] web_app_url must start with https://, not {self.web_app_url!r}")
        self.web_app_name = str(self.web_app_name or "").strip().strip("/")
        listen = str(self.web_app_listen or "").strip()
        host, sep, port = listen.rpartition(":")
        if not sep or not port.isdigit() or not host or not (0 <= int(port) <= 65535):
            raise ValueError(f"[bridge] web_app_listen must look like \"127.0.0.1:8780\", not {self.web_app_listen!r}")
        self.web_app_listen = listen
        self.article_proxy = str(self.article_proxy or "").strip()
        if self.article_proxy and not self.article_proxy.lower().startswith(
                ("http://", "https://", "socks5://", "socks5h://")):
            raise ValueError(
                f"[bridge] article_proxy must start with http://, https://, socks5:// or socks5h://, "
                f"not {self.article_proxy!r}"
            )
        for name in (
            "auto_relogin_delay_min",
            "auto_relogin_delay_max",
            "auto_relogin_timeout_seconds",
            "auto_relogin_cooldown_seconds",
        ):
            raw_val = getattr(self, name)
            if isinstance(raw_val, bool):
                raise ValueError(f"[bridge] {name} must be a number, not {raw_val!r}")
            try:
                num = float(raw_val)
            except (TypeError, ValueError):
                raise ValueError(f"[bridge] {name} must be a number, not {raw_val!r}") from None
            if not math.isfinite(num):
                raise ValueError(f"[bridge] {name} must be finite, not {raw_val!r}")
            setattr(self, name, num)
        if self.auto_relogin_delay_min < 0 or self.auto_relogin_delay_max < self.auto_relogin_delay_min:
            raise ValueError(
                "[bridge] auto_relogin_delay_min/max must satisfy 0 <= min <= max, "
                f"not {self.auto_relogin_delay_min!r}..{self.auto_relogin_delay_max!r}"
            )
        if self.auto_relogin_timeout_seconds <= 0:
            raise ValueError(
                f"[bridge] auto_relogin_timeout_seconds must be > 0, not {self.auto_relogin_timeout_seconds!r}"
            )
        if self.auto_relogin_cooldown_seconds < 0:
            raise ValueError(
                f"[bridge] auto_relogin_cooldown_seconds must be >= 0, not {self.auto_relogin_cooldown_seconds!r}"
            )
        if isinstance(self.tg_transfer_workers, bool):
            raise ValueError(f"[bridge] tg_transfer_workers must be an integer, not {self.tg_transfer_workers!r}")
        try:
            workers = int(self.tg_transfer_workers)
        except (TypeError, ValueError):
            raise ValueError(
                f"[bridge] tg_transfer_workers must be an integer, not {self.tg_transfer_workers!r}"
            ) from None
        if workers < 0 or workers > 16:
            raise ValueError(f"[bridge] tg_transfer_workers must be between 0 and 16, not {workers!r}")
        self.tg_transfer_workers = workers
        if isinstance(self.tg_retry_max_age_hours, bool):
            raise ValueError(
                f"[bridge] tg_retry_max_age_hours must be a positive number, not {self.tg_retry_max_age_hours!r}"
            )
        try:
            retry_age = float(self.tg_retry_max_age_hours)
        except (TypeError, ValueError):
            raise ValueError(
                f"[bridge] tg_retry_max_age_hours must be a positive number, not {self.tg_retry_max_age_hours!r}"
            ) from None
        if not math.isfinite(retry_age) or retry_age <= 0:
            raise ValueError(
                f"[bridge] tg_retry_max_age_hours must be > 0 and finite, not {self.tg_retry_max_age_hours!r}"
            )
        self.tg_retry_max_age_hours = retry_age
        if isinstance(self.tg_retry_max_items, bool) or isinstance(self.tg_retry_max_items, float):
            raise ValueError(
                f"[bridge] tg_retry_max_items must be an integer >= 0, not {self.tg_retry_max_items!r}"
            )
        try:
            retry_items = int(self.tg_retry_max_items)
        except (TypeError, ValueError):
            raise ValueError(
                f"[bridge] tg_retry_max_items must be an integer >= 0, not {self.tg_retry_max_items!r}"
            ) from None
        if retry_items < 0:
            raise ValueError(f"[bridge] tg_retry_max_items must be >= 0, not {retry_items!r}")
        self.tg_retry_max_items = retry_items


@dataclass
class Config:
    wechat: WeChatConfig
    telegram: TelegramConfig
    bridge: BridgeConfig
    path: Path

    @property
    def data_dir(self) -> Path:
        p = Path(self.bridge.data_dir)
        if not p.is_absolute():
            p = self.path.parent / p
        p.mkdir(parents=True, exist_ok=True)
        return p


# environment variable -> (section, key)
# Only deployment credentials, network/container wiring, mode, Mini App endpoints, and optional map API keys
# live in environment variables; all fine-grained behavior is configured via config.toml.
ENV = {
    "TG_API_ID": ("telegram", "api_id"),
    "TG_API_HASH": ("telegram", "api_hash"),
    "TG_BOT_TOKEN": ("telegram", "bot_token"),
    "TG_PROXY": ("telegram", "proxy"),
    "TG_BOT_API_URL": ("telegram", "api_url"),
    "WECHAT_URL": ("wechat", "base_url"),
    "WECHAT_TOKEN": ("wechat", "token"),
    "WECHAT_TOKEN_FILE": ("wechat", "token_file"),
    "BRIDGE_DATA_DIR": ("bridge", "data_dir"),
    "BRIDGE_MODE": ("bridge", "mode"),
    "WEB_APP_URL": ("bridge", "web_app_url"),
    "WEB_APP_NAME": ("bridge", "web_app_name"),
    "TENCENT_MAP_KEY": ("bridge", "tencent_map_key"),
    "AMAP_KEY": ("bridge", "amap_key"),
}
ENV_ONLY_KEYS = {(section, key): var for var, (section, key) in ENV.items()}
INT_KEYS = {"api_id"}


def _section(cls, raw: dict | None):
    raw = raw or {}
    known = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
    unknown = set(raw) - set(known)
    if unknown:
        raise ValueError(f"[{cls.__name__}] unknown keys: {', '.join(sorted(unknown))}")
    return cls(**known)


def load_config(path: str | Path, environ: dict | None = None) -> Config:
    environ = os.environ if environ is None else environ
    path = Path(path).resolve()
    raw: dict = {}
    if path.is_file():
        with path.open("rb") as f:
            raw = tomllib.load(f)
        if "telegram" in raw:
            raise ValueError(
                f"[telegram] must be configured via environment variables (.env), not {path.name}"
            )
        unknown_sections = set(raw) - {"wechat", "bridge"}
        if unknown_sections:
            raise ValueError(f"Unknown sections in {path.name}: {', '.join(sorted(unknown_sections))}")
        for (section, key), var in ENV_ONLY_KEYS.items():
            sec_raw = raw.get(section)
            if isinstance(sec_raw, dict) and key in sec_raw:
                raise ValueError(
                    f"[{section}] {key} must be configured via environment variable {var} (.env), not {path.name}"
                )
    for var, (section, key) in ENV.items():
        value = environ.get(var, "").strip()
        if value:
            if key in INT_KEYS:
                try:
                    parsed: object = int(value)
                except ValueError:
                    raise ValueError(f"{var} must be a number, not {value!r}") from None
            else:
                parsed = value
            raw.setdefault(section, {})[key] = parsed
    cfg = Config(
        wechat=_section(WeChatConfig, raw.get("wechat")),
        telegram=_section(TelegramConfig, raw.get("telegram")),
        bridge=_section(BridgeConfig, raw.get("bridge")),
        path=path,
    )
    missing = [name for name, value in (
        ("TG_BOT_TOKEN", cfg.telegram.bot_token),
        ("WECHAT_TOKEN or WECHAT_TOKEN_FILE", cfg.wechat.token or cfg.wechat.token_file),
    ) if not value]
    if missing:
        raise ValueError(f"Missing settings: {', '.join(missing)} "
                         "(set them as environment variables / in .env)")
    if bool(cfg.telegram.api_id) != bool(cfg.telegram.api_hash):
        which = "TG_API_HASH" if cfg.telegram.api_id else "TG_API_ID"
        raise ValueError(
            f"Missing settings: {which} (set both TG_API_ID and TG_API_HASH for MTProto, "
            "or leave both empty to run with TG_BOT_TOKEN alone)"
        )
    return cfg
