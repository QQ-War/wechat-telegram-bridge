"""WeChat (agent-wechat) <-> Telegram bridge: one Telegram group (or forum topic) per WeChat chat."""
from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import io
import logging
import os
import random
import secrets
import shutil
import tempfile
import time
from collections import OrderedDict, defaultdict
from contextvars import ContextVar
from datetime import datetime
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import httpx
from telethon import Button, TelegramClient, errors, events, functions, types, utils

from . import cards, stickers, tghtml, tgtransfer, wechat
from .botapi import BotApiClient, BotApiFileTooBigError, RequestChatButton
from .calls import CallsMixin, _webapp
from .commands import CommandsMixin, _callback_msg_id, _split_command
from .config import Config
from .contacts import ContactsMixin
from .emojis import WX_EMOJIS, replace_wx_emojis  # noqa: F401
from .favorites import FavoritesMixin
from .formatting import (
    APP_TYPE_NAMES,  # noqa: F401
    CALL_INVITEES_SHOWN,  # noqa: F401
    DEAD_CHAT_ERRORS,  # noqa: F401
    DIAL_PICK_PAGE,  # noqa: F401
    DIAL_PICK_SHOWN,  # noqa: F401
    GROUP_BOT_COMMANDS,
    GROUP_HELP,
    HELP,  # noqa: F401
    MEDIA_REASONS,
    PRIVATE_BOT_COMMANDS,
    TG_CAPTION_LIMIT,
    TG_TEXT_LIMIT,  # noqa: F401
    TOPIC_GROUP_BOT_COMMANDS,
    TOPIC_GROUP_HELP,
    TOPIC_HELP,  # noqa: F401
    TOPIC_PRIVATE_BOT_COMMANDS,
    WEBAPP_GROUP_BOT_COMMANDS,
    WEBAPP_PRIVATE_BOT_COMMANDS,
    WEBAPP_TOPIC_GROUP_BOT_COMMANDS,
    WEBAPP_TOPIC_PRIVATE_BOT_COMMANDS,
    WX_TYPE_NAMES,  # noqa: F401
    _avatar_photo,
    _call_time_line,  # noqa: F401
    _card,  # noqa: F401
    _channels_body,  # noqa: F401
    _chunks,
    _clip_text,
    _dead_chat,
    _describe_tg_msg,
    _dice_text,
    _esc,
    _filename_ext,
    _fingerprint,
    _fmt_wx_text,
    _format_duration,  # noqa: F401
    _guess_image_media,
    _image_from_file,
    _is_link_card,  # noqa: F401
    _is_mention_boundary,
    _is_official_account,
    _is_openim,  # noqa: F401
    _link_body,
    _link_buttons,
    _link_url,
    _extract_tg_location,
    _location_venue,
    _match_mentions,  # noqa: F401
    _match_mentions_with_spans,
    _media_failure_text,
    _member_label,  # noqa: F401
    _member_name,  # noqa: F401
    _msg_link,
    _msg_topic,
    _music_summary_desc,
    _normalize_wx_text,
    _plain_sender,
    _prepare_wx_mentions,
    _reply_quote_info,
    _reply_target,
    _sanitize_location_line,
    _short,  # noqa: F401
    _tg_msg_fingerprint,
    _tg_text_to_wx,
    _topic_gone,
    _unsupported_label,  # noqa: F401
    contact_card_caption_tail,
    enrich_history_items_from_sources,
    extract_channels_meta,
    format_chat_history_chunks,
    format_chat_history_compact,
    format_help,
    format_start,  # noqa: F401
    format_translation_language_label,
    format_wx_body,
    format_xhs_caption,
    forum_setup_text,
    history_items_from_sources,
    is_non_chinese_translatable,
    parse_chat_history,
    quote_has_embedded_content,
    quote_inline_text,
    quote_msg_summary,
    quote_partial_text,
    resolve_partial_quote_selection,
    wav_to_ogg,
    wav_voice_meta,
)
from .forwards import (
    ForwardsMixin,
    _extract_tg_fwd_info,
    _extract_tg_media_uid,
    _extract_tg_msg_date,
    _normalize_fwd_text_hash,
)
from .groups import GROUP_COMMANDS, GroupsMixin
from .labels import LabelsMixin
from .login import LoginMixin
from .media_groups import MediaGroupsMixin
from .mem import schedule_trim_memory
from .moments import MomentsMixin
from .outbox import OutboxMixin, SessionDeferredError, is_event_queueable, is_transient_tg_error
from .red_packets import SETTLED_RED_PACKET_STATUSES, RedPacketsMixin
from .store import Store
from .transfers import TransfersMixin
from .typing import TypingMixin
from .voip import VoipMixin
from .wechat import (
    APP,
    APP_BIG_XML,
    APP_CHANNELS,
    APP_CHANNELS_CARD,
    APP_FILE_TYPES,
    APP_FORWARDED,
    APP_QUOTE,
    APP_SHARED_STICKER,
    APP_UPLOAD_NOTICE_TYPES,
    CONTACT_CARD_TYPES,
    IMAGE,
    LOCATION,
    PARTIAL_QUOTE_ERROR_CODES,
    PARTIAL_QUOTE_SEND_KINDS,
    QUOTE_ERROR_CODES,
    QUOTED_MEDIA_SEND_KINDS,
    SEND_OK,
    SYSMSG,
    SYSTEM,
    SYSTEM_TYPES,
    TEXT,
    VIDEO,
    VOICE,
    CursorExpired,
    Media,
    WeChatClient,
    WeChatError,
    is_call_record_message,
    is_group_id,
    is_group_note_message,
    is_ordinary_red_packet,
    is_pat_message,
    is_red_packet_message,
    is_sticker_message,
    is_transfer_message,
)

if TYPE_CHECKING:  # pragma: no cover
    from .webapp import WebApp

log = logging.getLogger("bridge")

TG_ENTITY_CACHE_LIMIT = 500
TG_TEXT_MAX = 4096
TG_VOICE_CAPTION_MAX = 1024
NAMES_CACHE_MAX = 4000
CARD_CACHE_IDLE_SECONDS = 600.0
TRIM_MEDIA_BYTES = 1 * 1024 * 1024
EVENT_CONCURRENCY = 8
WX_MEDIA_DOWNLOAD_CONCURRENCY = 3
WX_MEDIA_UPLOAD_CONCURRENCY = 4
CONTACT_NAME_TTL = 600.0  # seconds a contact's remark/nickname is reused before reading it again
_UNSET = object()


class _EventSlot:
    __slots__ = ("sem", "held", "yield_depth")

    def __init__(self, sem: asyncio.Semaphore, *, held: bool = True) -> None:
        self.sem = sem
        self.held = held
        self.yield_depth = 0


_CURRENT_EVENT_SLOT: ContextVar[_EventSlot | None] = ContextVar("bridge_event_slot", default=None)


@contextlib.asynccontextmanager
async def _yield_event_slot():
    """Temporarily release the current event_loop global concurrency slot while doing slow I/O."""
    slot = _CURRENT_EVENT_SLOT.get()
    if slot is None:
        yield
        return
    if slot.yield_depth == 0 and slot.held:
        slot.held = False
        slot.sem.release()
    slot.yield_depth += 1
    cancelled = False
    try:
        yield
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        slot.yield_depth -= 1
        if slot.yield_depth == 0 and not slot.held and not cancelled:
            await slot.sem.acquire()
            slot.held = True


class _YieldingSemaphore:
    """Async semaphore that yields the event_loop slot while waiting or held so media never starves text."""

    def __init__(self, value: int) -> None:
        self._sem = asyncio.Semaphore(value)

    def locked(self) -> bool:
        return self._sem.locked()

    async def __aenter__(self) -> _YieldingSemaphore:
        slot = _CURRENT_EVENT_SLOT.get()
        entered_yield = False
        if slot is not None:
            if slot.yield_depth == 0 and slot.held:
                slot.held = False
                slot.sem.release()
            slot.yield_depth += 1
            entered_yield = True
        try:
            await self._sem.acquire()
        except BaseException as exc:
            if entered_yield and slot is not None:
                slot.yield_depth -= 1
                if slot.yield_depth == 0 and not slot.held and not isinstance(exc, asyncio.CancelledError):
                    await slot.sem.acquire()
                    slot.held = True
            raise
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self._sem.release()
        slot = _CURRENT_EVENT_SLOT.get()
        if slot is not None and slot.yield_depth > 0:
            slot.yield_depth -= 1
            if slot.yield_depth == 0 and not slot.held and exc_type is not asyncio.CancelledError:
                await slot.sem.acquire()
                slot.held = True


class _PendingSends(dict[str, int]):
    """Per-thread in-flight Telegram->WeChat send counter with immediate zero-count wakeup events."""

    def __init__(self) -> None:
        super().__init__()
        self._events: dict[str, list] = {}  # key -> [asyncio.Event, waiter_count]

    def __missing__(self, key: str) -> int:
        return 0

    def _wake(self, key: str) -> None:
        entry = self._events.pop(key, None)
        if entry is not None:
            entry[0].set()

    def __setitem__(self, key: str, value: int) -> None:
        if value <= 0:
            super().pop(key, None)
            self._wake(key)
            return
        super().__setitem__(key, value)

    def __delitem__(self, key: str) -> None:
        super().__delitem__(key)
        self._wake(key)

    def pop(self, key: str, *args):
        res = super().pop(key, *args)
        self._wake(key)
        return res

    def clear(self) -> None:
        keys = list(self._events)
        super().clear()
        for k in keys:
            self._wake(k)

    async def wait_clear(self, key: str, *, timeout: float = 300.0) -> bool:
        """Wait until `key` has no in-flight sends; wakes immediately when its count hits 0."""
        deadline = time.monotonic() + timeout
        while self.get(key, 0) > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            entry = self._events.get(key)
            if entry is None:
                entry = [asyncio.Event(), 0]
                self._events[key] = entry
            ev = entry[0]
            entry[1] += 1
            try:
                await asyncio.wait_for(ev.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return self.get(key, 0) <= 0
            finally:
                entry[1] -= 1
                if entry[1] <= 0 and self._events.get(key) is entry:
                    self._events.pop(key, None)
        return True


def _read_file_bytes(path: str) -> bytes:
    with open(path, "rb") as fp:
        return fp.read()


async def _read_media_bytes(media: Media) -> bytes:
    if media.path is not None:
        return await asyncio.to_thread(media.read)
    return media.read()

# agent-wechat v4.4.0 (#1160): only missed incoming calls count as unread in WeChat;
# already-handled call records (answered/declined elsewhere, ended with duration, etc.) stay silent.
_MISSED_CALL_OUTCOMES = frozenset({
    "canceled_by_peer",
    "not_answered",
    "busy",
    "not_connected",
})

# Telegram only accepts these topic icon colours; one for contacts, one for WeChat groups, one for official accounts.
TOPIC_COLOR_DIRECT = 0x6FB9F0
TOPIC_COLOR_GROUP = 0x8EEE98
TOPIC_COLOR_OFFICIAL = 0xFFD67E

# Persistent bottom reply-keyboard buttons in the bot's private chat console.
_PRIVATE_NAV_ITEMS: tuple[tuple[str, str], ...] = (
    ("朋友圈", "moments"),
    ("通讯录", "directory"),
    ("我", "me"),
)


_WHOLE_QUOTE_FATAL_CODES = frozenset({
    "invalid_quote_reference",
    "unsupported_quote_send_kind",
    "unsupported_quote_type",
    "quote_content_unavailable",
    "quote_sender_unavailable",
    "quote_target_ambiguous",
    "quote_target_mismatch",
    "quote_target_unavailable",
    "message_recalled",
})


def _strip_quote_partial(quote_ref: dict | None) -> dict | None:
    if not isinstance(quote_ref, dict) or "partial" not in quote_ref:
        return quote_ref
    return {k: v for k, v in quote_ref.items() if k != "partial"}


def _is_partial_quote_fallback_error(err: WeChatError, quote_ref: dict | None) -> bool:
    """True when a 4xx send error on a partial quote should downgrade to a whole-message quote first."""
    if not (isinstance(quote_ref, dict) and "partial" in quote_ref):
        return False
    if err.status >= 500:
        return False
    if err.code in PARTIAL_QUOTE_ERROR_CODES:
        return True
    # Older agent-wechat (< 4.14.0) rejects unknown `partial` field on QuoteSendReference with HTTP 400.
    return err.status == 400 and err.code not in _WHOLE_QUOTE_FATAL_CODES


def _is_quote_fallback_error(err: WeChatError) -> bool:
    """True when a 4xx send error indicates the quote target was refused (e.g. recalled or unavailable)."""
    return err.status < 500 and err.code in QUOTE_ERROR_CODES


def _result_error_code(res: dict | None) -> str:
    if not isinstance(res, dict):
        return ""
    err = res.get("error") if isinstance(res.get("error"), dict) else {}
    return str(res.get("errorCode") or res.get("reason") or err.get("code") or "").strip()


def _proxy(url: str):
    if not url:
        return None
    u = urlparse(url)
    return {"proxy_type": u.scheme, "addr": u.hostname, "port": u.port,
            "username": u.username, "password": u.password, "rdns": True}


def _event_session_key(event: dict) -> str:
    data = event.get("data") or {}
    kind = str(event.get("kind") or "")
    if kind in ("moment_feed.updated", "moment_feed.read", "moment.published"):
        return "moment_feed"
    if mid := data.get("momentId"):
        return f"moment:{mid}"
    key = data.get("threadId") or data.get("groupId") or data.get("contactId") or kind
    return str(key)


def _tune_tg_session(client: TelegramClient | None) -> None:
    """Bound Telethon's SQLiteSession page cache and keep temp B-trees off the heap."""
    conn = getattr(getattr(client, "session", None), "_conn", None)
    if conn is not None:
        try:
            conn.execute("PRAGMA cache_size=-512")
            conn.execute("PRAGMA temp_store=FILE")
        except Exception:
            pass


def _shrink_tg_session(client: object | None) -> None:
    """Release unused SQLite page-cache memory from a Telethon SQLiteSession outside transactions."""
    conn = getattr(getattr(client, "session", None), "_conn", None)
    if conn is None or getattr(conn, "in_transaction", False):
        return
    try:
        conn.execute("PRAGMA shrink_memory")
    except Exception:
        pass


def _extract_action_service_msg_ids(
    result: object,
    action_types: tuple[type, ...],
    *,
    chat_id: int | None = None,
) -> list[int]:
    """Extract Telegram service message IDs created by a chat/topic edit RPC (`Updates`)."""
    if result is None or isinstance(result, bool):
        return []
    raw_updates = getattr(result, "updates", None)
    if raw_updates is None:
        single = getattr(result, "update", None)
        raw_updates = [single] if single is not None else []
    ids: list[int] = []
    fallback_ids: list[int] = []
    saw_service = False
    for u in raw_updates:
        msg = getattr(u, "message", None)
        if isinstance(msg, types.MessageService):
            saw_service = True
            if not isinstance(msg.action, action_types):
                continue
            peer = getattr(msg, "peer_id", None)
            if chat_id is not None and peer is not None:
                try:
                    if utils.get_peer_id(peer) != chat_id:
                        continue
                except Exception:
                    pass
            mid = getattr(msg, "id", None)
            if isinstance(mid, int) and mid not in ids:
                ids.append(mid)
        elif isinstance(u, types.UpdateMessageID):
            mid = getattr(u, "id", None)
            if isinstance(mid, int) and mid not in fallback_ids:
                fallback_ids.append(mid)
    return ids if ids else ([] if saw_service else fallback_ids)


class Bridge(ContactsMixin, LabelsMixin, FavoritesMixin, MomentsMixin, GroupsMixin, TransfersMixin, RedPacketsMixin, ForwardsMixin, MediaGroupsMixin, TypingMixin, CallsMixin, VoipMixin, CommandsMixin, LoginMixin, OutboxMixin):
    def __init__(
        self,
        cfg: Config,
        *,
        user_client: object = _UNSET,
        bot_client: object = _UNSET,
        voip_client: object = _UNSET,
        ntg_module: object = _UNSET,
    ):
        self.cfg = cfg
        self._init_login()
        data = cfg.data_dir
        self.store = Store(data / "bridge.db")
        self._init_outbox()
        self.sticker_cache = stickers.StickerDiskCache(data / "sticker_cache")
        self.wx = WeChatClient(cfg.wechat.base_url, cfg.wechat.read_token(), cfg.wechat.account)
        # Topics mode: everything happens in one forum supergroup and only the bot is used.
        self.topics = cfg.bridge.mode == "topics"
        tg = cfg.telegram
        proxy = _proxy(tg.proxy)
        if user_client is _UNSET:
            self.user = TelegramClient(
                str(data / "user"), tg.api_id, tg.api_hash, proxy=proxy,
                flood_sleep_threshold=120, entity_cache_limit=TG_ENTITY_CACHE_LIMIT,
                connection_retries=None, retry_delay=5, auto_reconnect=True,
                raise_last_call_error=True,
            ) if (not self.topics and tg.has_mtproto) else None
            _tune_tg_session(self.user)
        else:
            self.user = user_client
        # True when running with the bot alone (topics mode, or groups mode without TG_API_ID/TG_API_HASH).
        self.bot_only: bool = self.topics or not tg.has_mtproto
        if bot_client is _UNSET:
            if tg.has_mtproto:
                self.bot = TelegramClient(
                    str(data / "bot"), tg.api_id, tg.api_hash, proxy=proxy,
                    flood_sleep_threshold=60, entity_cache_limit=TG_ENTITY_CACHE_LIMIT,
                    connection_retries=None, retry_delay=5, auto_reconnect=True,
                    raise_last_call_error=True,
                )
                _tune_tg_session(self.bot)
            else:
                self.bot = BotApiClient(
                    tg.bot_token,
                    proxy=tg.proxy,
                    base_url=tg.api_url,
                    state_dir=data,
                    flood_sleep_threshold=60,
                    resolve_reply=self._resolve_bot_api_reply,
                )
        else:
            self.bot = bot_client
        self.max_media = cfg.bridge.max_media_mb * 1024 * 1024
        self.pending_sends: _PendingSends = _PendingSends()  # wx thread -> in-flight sends from Telegram
        self._deferred_outgoing_timeout: float = 300.0
        self.create_lock = asyncio.Lock()
        self.last_create = 0.0
        self.names: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._names_syncing = False  # a /syncnames is running
        self._remark_poll = 1.5  # seconds between checks that a /remark change was saved
        self._names_quiet_until = 0.0  # until then (monotonic) contact updates don't rename: after /syncnames
        self._tg_time_ok = True  # Telegram accepted <tg-time> date entities (False after a refusal)
        self._contact_name_cache: OrderedDict[str, tuple[str, str, float]] = OrderedDict()  # wx id -> (remark, nick, at)
        self._contact_name_inflight: dict[str, asyncio.Future[tuple[str, str]]] = {}
        self.started = time.time()
        self.forwarded = 0
        # Pairing bot-side and user-side ids of the same bridged message (see store.msgmap):
        # chat -> [(fingerprint, payload, time)] not matched yet.
        self.unpaired_bot: dict[int, list] = defaultdict(list)   # payload: (wx_thread, wx_msg, wx_server)
        self.unpaired_user: dict[int, list] = defaultdict(list)  # payload: user-side message id
        self._unpaired_tg_user: dict[int, list] = defaultdict(list)
        self._unpaired_tg_bot: dict[int, list] = defaultdict(list)
        self._last_unpaired_sweep: float = 0.0
        self._user_to_bot_msg: dict[tuple[int, int], int] = {}
        self._bot_pair_events: dict[tuple[int, int], asyncio.Event] = {}
        self._bot_pair_wait: float = 0.5
        self.tg_recalls: set[tuple[str, str]] = set()            # (wx_thread, wx_server) recalled from Telegram
        self._calls_sock = None
        self._calls_audio_format: dict = {"sampleRate": 16000, "channels": 1, "frameMs": 20}
        self._active_calls: dict[str, dict] = {}
        self._call_tokens: dict[str, str] = {}
        self._conf_invites: dict[str, dict] = {}
        self._dial_requests: dict[str, dict] = {}  # dial_id -> a /call card (kept after cancel/expiry for its page)
        self._orphan_invite_results: dict[str, list[dict]] = {}  # call_id -> invitation results seen before the call
        self._self_wxid: str = self.store.get("self_wxid") or ""
        self._group_picks: dict[str, dict] = {}  # pick id -> /invite, /kick or /newgroup member picker
        self._label_picks: dict[str, dict] = {}  # pick id -> /contact or /labels contact label editor
        self._fav_sessions: dict[str, dict] = {}  # sid -> /fav cursor pagination state
        self._fav_tag_picks: dict[str, dict] = {}  # pid -> /fav item tag editor
        self._moment_notices_read_up_to: int = 0  # latest Unix cutoff from `moment_notice.read` (v4.5.0+)
        self._moment_feed_wakeup: dict | None = None  # latest unread friend post hint from `moment_feed.updated` (v4.11.0+)
        self._moment_feed_read_up_to: int = 0  # latest Unix cutoff from `moment_feed.read` (v4.11.0+)
        self._moment_self_published: dict | None = None  # latest self-authored post hint from `moment.published` (v4.14.0+)
        self._moment_self_seen_ids: OrderedDict[str, None] = OrderedDict()  # self-authored post IDs already shown/posted
        self._moment_self_seen_up_to: int = 0  # latest Unix cutoff cleared by feed/own-album refresh
        self._calls_retry_sleep: float = 300.0
        self._calls_client_id: str = ""
        self._calls_caps: dict = {}
        self._calls_video_caps: dict = {}
        self._orphan_call_states: dict[str, dict] = {}
        self._reject_ready_holds: int = 0
        b = cfg.bridge
        self.web_app: WebApp | None = (
            _webapp().WebApp(self, b.web_app_url, b.web_app_listen, b.web_app_name)
            if b.web_app_url else None)
        self._xhs_fetcher = None
        from .geocoding import ReverseGeocoder
        self._geocoder: ReverseGeocoder | None = ReverseGeocoder(
            tencent_map_key=b.tencent_map_key,
            amap_key=b.amap_key,
            proxy=tg.proxy,
        )
        self._transcribing_voices: set[tuple[int, int]] = set()
        self._translating_msgs: set[tuple[int, int]] = set()
        self._transfer_busy: set[str] = set()
        self._red_packet_busy: set[str] = set()
        self._red_packet_uncertain: set[str] = set()
        self._ui_tokens: dict[str, dict] = {}
        self._delivering_wx_msgs: set[str] = set()
        self._self_sent_user_msgs: OrderedDict[tuple[int, int], float] = OrderedDict()
        self._pending_self_user_sends: dict[int, list[dict]] = defaultdict(list)
        self._native_fwd_batches: dict[tuple[int, str], dict] = {}
        self._native_fwd_inflight: dict[tuple[int, str], asyncio.Task] = {}
        self._chat_invite_links: OrderedDict[int, tuple[str, float]] = OrderedDict()
        self._native_fwd_debounce: float = 0.4
        self._native_fwd_max_wait: float = 3.5
        self._card_add_tokens: OrderedDict[str, tuple[str, str, str]] = OrderedDict()
        self._link_wait: dict | None = None
        self._jielong_wait: dict[tuple[int, int], dict] = {}
        self._pending_group_msgs: OrderedDict[str, list[dict]] = OrderedDict()
        self._pending_group_cards: dict[str, int] = {}
        self._chat_share_reqs: OrderedDict[int, dict] = OrderedDict()
        self._next_chat_req_id: int = (int(time.time() * 1000) & 0x3FFFFFFF) or 1
        self._recall_notice_ttl: float = 5.0
        self._cmd_notice_ttl: float = 5.0
        self._panel_notice_ttl: float = 60.0
        self._moment_notice_ttl: float = 3600.0
        self._sent_card_echoes: dict[tuple[str, str], tuple[dict, float]] = {}
        self._sent_card_waiters: dict[tuple[str, str], list[asyncio.Event]] = {}
        self._contact_card_regions: OrderedDict[str, str] = OrderedDict()
        self._card_commit_wait: float = 2.0
        self._card_commit_poll: float = 0.25
        self._inline_cards: dict[str, dict] = {}
        self._inline_card_targets: dict[str, tuple[str, str, str, float]] = {}
        self._inline_disabled_logged: bool = False
        self._notice_tasks: set[asyncio.Task] = set()
        self._bg_tasks: set[asyncio.Task] = set()
        self._event_concurrency: int = EVENT_CONCURRENCY
        self._media_dl_sem: _YieldingSemaphore | asyncio.Semaphore = _YieldingSemaphore(WX_MEDIA_DOWNLOAD_CONCURRENCY)
        self._media_ul_sem: _YieldingSemaphore | asyncio.Semaphore = _YieldingSemaphore(WX_MEDIA_UPLOAD_CONCURRENCY)
        self._failed_voice_msgs: dict[str, str] = {}  # wx_msg_id -> last failure reason (bounded)
        self._card_cache_handle: asyncio.TimerHandle | None = None
        self._card_cache_idle_seconds: float = CARD_CACHE_IDLE_SECONDS
        self._init_media_groups()
        self._init_typing()
        voip_init_kw: dict[str, object] = {
            "proxy": proxy,
            "tune_session": _tune_tg_session,
        }
        if voip_client is not _UNSET:
            voip_init_kw["voip_client"] = voip_client
        if ntg_module is not _UNSET:
            voip_init_kw["ntg_module"] = ntg_module
        self._init_voip(**voip_init_kw)
        self.forum_chat: int | None = (
            cfg.bridge.forum_chat or int(self.store.get("forum_chat") or 0) or None) if self.topics else None
        # Optional dedicated forum supergroup for official/service accounts (works in both modes).
        self.oa_forum_chat: int | None = (
            cfg.bridge.official_accounts_forum_chat or int(self.store.get("oa_forum_chat") or 0) or None)
        self._forum_warned_at: float | None = None

    # ======================================================================
    # startup
    # ======================================================================
    async def sync_bot_commands(self) -> None:
        """Register private and group `/` menus with Telegram."""
        if self.web_app is not None:
            private, group = (
                (WEBAPP_TOPIC_PRIVATE_BOT_COMMANDS, WEBAPP_TOPIC_GROUP_BOT_COMMANDS)
                if self.topics else (WEBAPP_PRIVATE_BOT_COMMANDS, WEBAPP_GROUP_BOT_COMMANDS)
            )
        else:
            private, group = (
                (TOPIC_PRIVATE_BOT_COMMANDS, TOPIC_GROUP_BOT_COMMANDS)
                if self.topics else (PRIVATE_BOT_COMMANDS, GROUP_BOT_COMMANDS)
            )
            private = [item for item in private if item[0] not in ("moments", "contacts")]
            group = [item for item in group if item[0] != "moments"]
        scopes = [
            (types.BotCommandScopeDefault(), private),
            (types.BotCommandScopeUsers(), private),
            (types.BotCommandScopeChats(), group),
        ]
        for scope, items in scopes:
            cmds = [types.BotCommand(command=cmd, description=desc) for cmd, desc in items]
            try:
                await self.bot(functions.bots.SetBotCommandsRequest(scope=scope, lang_code="", commands=cmds))
            except Exception as e:
                log.warning("Could not set bot commands for %s: %s", type(scope).__name__, e)

    async def run(self) -> None:
        await self.bot.start(bot_token=self.cfg.telegram.bot_token)
        self.bot_me = await self.bot.get_me()
        if not self.bot_me.username:
            raise SystemExit("The bot has no username; check TG_BOT_TOKEN")
        await self.sync_bot_commands()
        if not self.bot_only:  # bot-only modes never log into your personal Telegram account
            await self.user.connect()
        self.bot.add_event_handler(self.on_bot_private, events.NewMessage(incoming=True, func=lambda e: e.is_private))
        self.bot.add_event_handler(self.on_bot_callback, events.CallbackQuery())
        if not self.bot_only:
            self.bot.add_event_handler(self.on_bot_inline_query, events.InlineQuery())
            self.bot.add_event_handler(self.on_bot_inline_send, events.Raw(types.UpdateBotInlineSend))
        # The user client's update loop may only start once that account is logged in
        # (before that Telegram answers AUTH_KEY_UNREGISTERED), so main() starts it after login.
        await asyncio.gather(self.main(), self.bot.run_until_disconnected())

    async def main(self) -> None:
        if self.bot_only:
            await self._main_topics()
            return
        if await self.user.is_user_authorized():
            self.tg_ready.set()
        else:
            self.start_pairing()
            await self.tg_ready.wait()
        self.me = await self.user.get_me()
        self.owner_id = self.me.id
        log.info("Telegram user: %s, bot: @%s", utils.get_display_name(self.me), self.bot_me.username)
        self.bot_input = await self.user.get_input_entity(self.bot_me.username)
        if self.store.get("greeted") != str(self.me.id):
            # A bot can only message people who have talked to it first.
            if self.login_owner != self.me.id:
                await self.user.send_message(self.bot_me.username, "/start")
            self.store.set("greeted", str(self.me.id))

        self.user.add_event_handler(self.on_tg_message, events.NewMessage(
            outgoing=True, func=lambda e: self.store.thread_for_chat(e.chat_id) is not None))
        self.user.add_event_handler(self.on_tg_unlinked_command, events.NewMessage(
            outgoing=True, func=lambda e: not e.is_private and not self._is_forum_chat(e.chat_id)
            and self.store.thread_for_chat(e.chat_id) is None
            and (e.raw_text or "").lstrip().startswith("/")))
        self.user.add_event_handler(self.on_tg_delete, events.MessageDeleted())
        self.user.add_event_handler(self.on_raw_update, events.Raw(types.UpdateNewMessage))
        self.user.add_event_handler(self.on_user_sees_bot_message, events.NewMessage(
            incoming=True, func=lambda e: e.sender_id == self.bot_me.id
            and self.store.thread_for_chat(e.chat_id) is not None))
        self.bot.add_event_handler(self.on_bot_sees_user_message, events.NewMessage(
            incoming=True, func=lambda e: not e.is_private and e.sender_id == self.owner_id
            and self.store.thread_for_chat(e.chat_id) is not None))
        self.bot.add_event_handler(self.on_forum_message, events.NewMessage(
            incoming=True, func=lambda e: not e.is_private and e.sender_id == self.owner_id
            and (self._is_forum_chat(e.chat_id)
                 or (e.raw_text or "").lstrip().lower().startswith("/oaforum"))))
        if isinstance(self.bot, TelegramClient):
            self.bot.add_event_handler(
                self.on_tg_typing,
                events.Raw((types.UpdateChatUserTyping, types.UpdateChannelUserTyping)),
            )
        self._resume_moment_notice_cleanups()
        await self.start_voip_if_authorized()
        await asyncio.gather(self.wechat_side(), self.user.run_until_disconnected())

    async def _main_topics(self) -> None:
        """Topics mode: the bot alone. Whoever enters the pairing code once becomes the owner."""
        # "greeted" holds the account id from groups mode, so switching modes needs no new pairing.
        owner = self.store.get("owner") or self.store.get("greeted")
        if owner:
            self.owner_id = int(owner)
            self.tg_ready.set()
        else:
            self.start_pairing()
            await self.tg_ready.wait()
        self.store.set("owner", str(self.owner_id))
        transport = "MTProto" if self.cfg.telegram.has_mtproto else "Bot API"
        if self.topics:
            log.info("Topics mode: bot @%s (%s), owner %s, forum group %s", self.bot_me.username, transport,
                     self.owner_id, self.forum_chat or "not set yet (send /forum in the group)")
        else:
            log.info("Groups mode (bot-only, %s): bot @%s, owner %s", transport, self.bot_me.username, self.owner_id)
        self.bot.add_event_handler(self.on_forum_message, events.NewMessage(
            incoming=True, func=lambda e: not e.is_private and e.sender_id == self.owner_id))
        self.bot.add_event_handler(self.on_tg_delete, events.MessageDeleted())
        self.bot.add_event_handler(self.on_raw_update, events.Raw(types.UpdateNewMessage))
        if isinstance(self.bot, TelegramClient):
            self.bot.add_event_handler(
                self.on_tg_typing,
                events.Raw((types.UpdateChatUserTyping, types.UpdateChannelUserTyping)),
            )
        if self.topics and not self.forum_chat:
            await self.notify(forum_setup_text(self.bot_me.username), parse_mode="html")
        self._resume_moment_notice_cleanups()
        await self.start_voip_if_authorized()
        await self.wechat_side()

    async def _pair_topics_owner(self, event) -> None:
        """Bot-only mode (topics, or groups without TG_API_ID/TG_API_HASH): pairing sets the owner."""
        self.owner_id = event.sender_id
        self.store.set("owner", str(self.owner_id))
        self.pairing_code = None
        self.login_step = None
        if self.topics:
            text = "✅ <b>配对成功</b>（话题模式：只使用机器人，无需登录 Telegram 账号）。"
            if not self.forum_chat:
                text += "\n\n" + forum_setup_text(self.bot_me.username)
        else:
            text = (
                "✅ <b>配对成功</b>（群组模式 · 仅机器人：无需申请 API ID，也无需登录 Telegram 账号）。\n\n"
                "💡 收到未绑群联系人的新消息或发送 <code>/open</code> 时，我会推送<b>一键新建/选群卡片</b>；"
                "选定群组后会自动修改群名、同步微信头像并补发暂存消息。"
            )
        text += "\n\n接下来会自动发起微信登录（支持手机确认或扫码）。"
        await event.reply(text, parse_mode="html", buttons=self._private_keyboard())
        self.tg_ready.set()

    def _private_keyboard(self) -> types.ReplyKeyboardMarkup:
        """Persistent bottom keyboard for the bot's private chat: 朋友圈 / 通讯录 / 我."""
        wa = getattr(self, "web_app", None)
        use_webapp = bool(
            wa is not None and str(getattr(wa, "base_url", "") or "").lower().startswith("https://")
        )
        btns: list[types.KeyboardButton] = []
        for label, kind in _PRIVATE_NAV_ITEMS:
            if use_webapp:
                if kind == "moments":
                    url = wa.moments_link(signed=True)
                elif kind == "me":
                    url = wa.me_link(signed=True)
                else:
                    url = wa.directory_link(tab="main", signed=True)
                btns.append(types.KeyboardButton(text=label, type=types.ButtonTypeSimpleWebView(url=url)))
            else:
                btns.append(types.KeyboardButton(text=label, type=types.ButtonTypeDefault()))
        return types.ReplyKeyboardMarkup(
            rows=[types.KeyboardButtonRow(buttons=btns)],
            resize=True,
            persistent=True,
        )

    def _reader_link(self, link: dict | None) -> str | None:
        """t.me Mini App link that opens a link card in the Mini App (None = plain URL)."""
        if self.web_app is None or not (url := _link_url(link)):
            return None
        try:
            return self.web_app.article_link(url)
        except Exception:
            log.exception("Could not create a reader link for %s", url)
            return None

    def _card_buttons(self, link: dict | None, app_type: int | None) -> list | None:
        open_url = self._reader_link(link)
        in_place = bool(open_url) and self.web_app.reader_kind(_link_url(link)) == "link"
        return _link_buttons(link, app_type, open_url, original=in_place)

    def _history_link(self, msg: dict) -> str | None:
        """Mini App / web viewer URL for a `49/19` or `49/40` combined chat-history message."""
        if self.web_app is None or msg.get("type") != APP:
            return None
        if msg.get("appMessageType") not in (APP_FORWARDED, APP_BIG_XML):
            return None
        msg_id = str(msg.get("id") or "").strip()
        if not msg_id:
            return None
        try:
            hid = self.store.history_id(msg_id, str(msg.get("threadId") or ""), msg.get("serverId"))
            return self.web_app.history_link(hid)
        except Exception:
            log.exception("Could not create a chat-history link for %s", msg_id)
            return None

    def _parse_chat_history(self, msg: dict):
        parsed = parse_chat_history(msg)
        needs_channels_enrich = bool(parsed.items) and any(it.kind == "channels" for it in parsed.items)
        if (parsed.items and not needs_channels_enrich) or (not parsed.items and parsed.description):
            return parsed
        msg_id = str(msg.get("id") or "").strip()
        thread_id = str(msg.get("threadId") or "").strip()
        if not msg_id or not thread_id:
            return parsed
        hid = self.store.find_history_id(msg_id, thread_id, msg.get("serverId"))
        row = self.store.get_history(hid) if hid else None
        sources = row.get("sources") if isinstance(row, dict) and isinstance(row.get("sources"), list) else []
        if sources:
            if not parsed.items:
                parsed.unavailable = False
                parsed.items = history_items_from_sources(sources)
            else:
                enrich_history_items_from_sources(parsed.items, sources)
        return parsed

    def _history_buttons(self, msg: dict, parsed=None, *, url: str | None | object = _UNSET) -> list | None:
        resolved_url = self._history_link(msg) if url is _UNSET else url
        if not resolved_url:
            return None
        p = parsed if parsed is not None else self._parse_chat_history(msg)
        label = f"📜 查看聊天记录（{len(p.items)} 条）" if p.items else "📜 查看聊天记录"
        return [[Button.url(label, resolved_url)]]

    async def wechat_side(self) -> None:
        await self.ensure_wechat()
        log.info("WeChat is logged in; bridging messages")
        tasks = [self.event_loop(), self.wechat_monitor()]
        if self._outbox_enabled:
            tasks.append(self.outbox_loop())
        if self.cfg.bridge.call_notifications:
            tasks.append(self.calls_loop())
        if self.web_app is not None:
            try:
                await self.web_app.start()
            except OSError as e:
                log.error("Could not start the Web App server on %s: %s", self.cfg.bridge.web_app_listen, e)
            else:
                self.web_app.start_background_cache()
        if self.cfg.bridge.group_system_notices:
            self._spawn_bg(self.seed_group_snapshots())
        self._trim_idle_memory(min_interval=0.0)
        await asyncio.gather(*tasks)

    async def on_bot_private(self, event) -> None:
        if not self.tg_ready.is_set() or self.owner_id is None:
            if not self.tg_ready.is_set():
                await self.on_login_message(event)
            return
        if event.sender_id != self.owner_id:
            return
        if chat_shared := getattr(getattr(event, "message", None), "chat_shared", None):
            await self._on_bot_chat_shared(event, chat_shared)
            return
        raw = event.raw_text or ""
        raw_s = raw.strip()
        if raw_s == "❌ 取消选群":
            await self.bot.send_message(event.chat_id, "已取消选群。", buttons=self._private_keyboard())
            return
        if raw_s == "朋友圈":
            self._link_wait = None
            await self.cmd_moments(event, "")
            return
        if raw_s == "通讯录":
            self._link_wait = None
            await self.cmd_contacts(event, "")
            return
        if raw_s == "我":
            self._link_wait = None
            await self.cmd_me(event, "")
            return
        if (
            self._voip_login_step == "password"
            and raw
            and raw_s.split("@")[0].lower() not in ("/cancel", "/voip", "/voiplogin")
        ):
            if await self.on_voip_login_input(event, raw):
                return
        if raw.startswith("/"):
            self._link_wait = None
            await self.on_bot_command(event)
            return
        if self._voip_login_step and raw_s:
            if await self.on_voip_login_input(event, raw_s):
                return
        if self._link_wait and raw_s:
            await self._on_link_search_input(event, raw_s)

    async def on_bot_callback(self, event) -> None:
        if not self.tg_ready.is_set():
            await self.on_login_callback(event)
            return
        data = event.data or b""
        if data.startswith(b"callrej:"):
            await self._on_call_reject_callback(event, data[8:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"callhup:"):
            await self._on_call_hangup_callback(event, data[8:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"callinv:"):
            await self._on_call_invite_callback(event, data[8:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"dialx:"):
            await self._on_dial_cancel_callback(event, data[6:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"dialp:"):
            await self._on_dial_pick_callback(event, data[6:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"ccadd:"):
            await self._on_card_add_callback(event, data[6:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"gnjoin:"):
            await self._on_group_note_join_callback(event, data[7:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"vtt:"):
            await self._on_voice_transcribe_callback(event, data[4:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"tr:"):
            await self._on_msg_translate_callback(event, data[3:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"mbretry:"):
            await self._on_media_batch_retry_callback(event, data[8:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"txa:"):
            await self._on_transfer_msg_callback(event, "accept", data[4:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"txr:"):
            await self._on_transfer_msg_callback(event, "refuse", data[4:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"txnoop:"):
            await event.answer("正在处理中，请稍候…")
            return
        if data.startswith(b"rpo:"):
            await self._on_red_packet_open_callback(event, data[4:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"rpv:"):
            await self._on_red_packet_view_callback(event, data[4:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"rpr:"):
            await self._on_red_packet_refresh_callback(event, data[4:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"rpnoop:"):
            await event.answer("正在拆开中，请稍候…")
            return
        if data.startswith(b"ui:"):
            await self._on_ui_callback(event, data[3:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"wxlogin:"):
            await self._on_wx_login_callback(event, data[8:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"voip:"):
            await self.on_voip_callback(event, data[5:].decode("utf-8", errors="ignore"))
            return
        if data.startswith(b"voipd:"):
            await self.on_voip_dial_callback(event, data[6:].decode("utf-8", errors="ignore"))
            return
        await event.answer()

    def _spawn_bg(self, coro) -> asyncio.Task:
        """Create and track a background task so it is cancelled and awaited in close()."""
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.warning("Background task failed: %s", exc, exc_info=exc)

        task.add_done_callback(_done)
        return task

    async def close(self) -> None:
        self._cancel_auto_relogin()
        if self._outbox_enabled and (self._wx_media_groups or self._wx_group_active_bufs):
            self._persist_buffered_wx_media_groups()
        if self._card_cache_handle is not None:
            self._card_cache_handle.cancel()
            self._card_cache_handle = None
        seen_tasks: set[asyncio.Task] = set()
        tasks: list[asyncio.Task] = []
        current = asyncio.current_task()

        def _collect(t: asyncio.Task | None) -> None:
            if t is not None and t is not current and not t.done() and t not in seen_tasks:
                seen_tasks.add(t)
                tasks.append(t)

        for t in list(self._notice_tasks):
            _collect(t)
        for t in list(self._bg_tasks):
            _collect(t)
        _collect(self._wx_auto_relogin_task)
        _collect(self.qr_task)
        _collect(self._wx_login_task)
        for req in list(self._dial_requests.values()):
            _collect(req.get("expire_task"))
        for batch in list(self._native_fwd_batches.values()):
            _collect(batch.get("timer"))
        self._native_fwd_batches.clear()
        for t in list(self._native_fwd_inflight.values()):
            _collect(t)
        self._native_fwd_inflight.clear()
        self._pending_self_user_sends.clear()
        self._self_sent_user_msgs.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.web_app is not None:
            await self.web_app.stop()
        if self._xhs_fetcher is not None:
            await self._xhs_fetcher.close()
            self._xhs_fetcher = None
        if self._geocoder is not None:
            await self._geocoder.close()
            self._geocoder = None
        if self._calls_sock is not None:
            await self._calls_sock.close()
            self._calls_sock = None
        await self.close_voip()
        await self.wx.close()
        self.store.close()
        for client in (self.user, self.bot, getattr(self, "voip_user", None)):
            if client is None:
                continue
            session = getattr(client, "session", None)
            if session is not None and hasattr(session, "close"):
                is_conn = getattr(client, "is_connected", None)
                if not (callable(is_conn) and is_conn()):
                    try:
                        session.close()
                    except Exception:
                        pass

    # ======================================================================
    # WeChat -> Telegram
    # ======================================================================
    @contextlib.asynccontextmanager
    async def _media_dl_slot(self):
        async with _yield_event_slot():
            async with self._media_dl_sem:
                yield

    @contextlib.asynccontextmanager
    async def _media_ul_slot(self):
        async with _yield_event_slot():
            async with self._media_ul_sem:
                yield

    async def _run_event_stream_session(self, cursor: str | None, backoff: float) -> tuple[str | None, bool]:
        """Run one SSE event-stream session; returns (latest_cursor, saw_event)."""
        concurrency = max(1, int(self._event_concurrency))
        global_sem = asyncio.Semaphore(concurrency)
        in_flight_sem = asyncio.Semaphore(concurrency * 4)
        key_tail: dict[str, asyncio.Task] = {}
        in_flight: set[asyncio.Task] = set()
        cursors_by_seq: dict[int, str | None] = {}
        done_seqs: set[int] = set()
        next_seq = 0
        next_commit_seq = 1
        saw_event = False

        def _commit_completed(seq: int) -> None:
            nonlocal cursor, next_commit_seq
            done_seqs.add(seq)
            advanced: str | None = None
            while next_commit_seq in done_seqs:
                done_seqs.remove(next_commit_seq)
                ev_cur = cursors_by_seq.pop(next_commit_seq, None)
                if ev_cur:
                    advanced = ev_cur
                next_commit_seq += 1
            if advanced:
                cursor = advanced
                self.store.set("cursor", cursor)
                self._spawn_bg(self._ack(cursor))

        async def _run_event(seq: int, key: str, ev: dict, prev: asyncio.Task | None) -> None:
            completed = False
            try:
                if prev is not None:
                    await prev
                await global_sem.acquire()
                slot = _EventSlot(global_sem, held=True)
                token = _CURRENT_EVENT_SLOT.set(slot)
                try:
                    await self.handle_event(ev)
                finally:
                    _CURRENT_EVENT_SLOT.reset(token)
                    if slot.held:
                        slot.held = False
                        global_sem.release()
                completed = True
            finally:
                if key_tail.get(key) is asyncio.current_task():
                    key_tail.pop(key, None)
                in_flight_sem.release()
                if completed:
                    _commit_completed(seq)

        async def _drain_in_flight() -> None:
            if in_flight:
                await asyncio.gather(*list(in_flight), return_exceptions=True)

        async def _cancel_in_flight() -> None:
            pending = [t for t in list(in_flight) if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        try:
            if cursor is None:
                cursor = await self.wx.latest_cursor()
                self.store.set("cursor", cursor)
                log.info("First start: skipping old history, listening from event cursor %s", cursor)
            async for event in self.wx.stream(cursor):
                saw_event = True
                await in_flight_sem.acquire()
                next_seq += 1
                seq = next_seq
                ev_cursor = str(event["cursor"]) if event.get("cursor") else None
                cursors_by_seq[seq] = ev_cursor
                key = _event_session_key(event)
                prev = key_tail.get(key)
                task = asyncio.create_task(_run_event(seq, key, event, prev))
                key_tail[key] = task
                in_flight.add(task)
                task.add_done_callback(in_flight.discard)
            await _drain_in_flight()
            log.warning("Event stream ended; reconnecting")
        except asyncio.CancelledError:
            await _cancel_in_flight()
            raise
        except CursorExpired:
            await _drain_in_flight()
            try:
                cursor = await self.wx.latest_cursor()
                self.store.set("cursor", cursor)
                log.warning("Event cursor expired on the daemon; some events were skipped. Resuming at %s", cursor)
            except (httpx.HTTPError, WeChatError, ValueError, OSError) as e:
                cursor = None
                log.warning("Event cursor expired and newest cursor lookup failed (%s); retrying in %.0fs",
                            e, backoff)
        except (httpx.HTTPError, WeChatError, ValueError, OSError) as e:
            await _drain_in_flight()
            log.warning("Event stream error: %s; retrying in %.0fs", e, backoff)
        return cursor, saw_event

    async def event_loop(self) -> None:
        cursor = self.store.get("cursor")
        if self.store.get("since") is None:
            # Messages created before this moment are history and never forwarded, even when the
            # daemon syncs them in later ("catchup"), e.g. right after the first WeChat login.
            self.store.set("since", str(time.time()))
        self.since = float(self.store.get("since"))
        backoff = 1.0
        while True:
            cursor, saw_event = await self._run_event_stream_session(cursor, backoff)
            if saw_event:
                backoff = 1.0
            delay = backoff + random.uniform(0.0, min(1.0, backoff * 0.25))
            await asyncio.sleep(delay)
            backoff = min(backoff * 2, 60.0)

    async def _ack(self, cursor: str) -> None:
        try:
            await self.wx.ack(self.cfg.wechat.consumer, cursor)
        except Exception as e:  # ack is advisory only
            log.debug("ack failed: %s", e)

    async def _dispatch_event(self, event: dict, *, is_replay: bool = False) -> None:
        kind, data = event.get("kind"), event.get("data") or {}
        # origin: "live" (pushed now), "catchup" (synced in after login/reconnect), "local_send"
        # (sent through the daemon API, i.e. by us), "profile_import" (old data). Outgoing ones of
        # any origin are still checked so our Telegram sends get linked to their WeChat message.
        if kind == "message.committed":
            origin = data.get("origin")
            if origin in ("live", "catchup") or data.get("direction") == "outgoing":
                await self.on_wx_message(data["messageId"], origin, event_created_at=event.get("createdAt"))
            else:
                log.info("Skipped WeChat message %s in %s: origin %s", data.get("messageId"),
                         data.get("threadId"), origin)
        elif kind == "message.updated":
            await self.on_wx_message_updated(data, event_created_at=event.get("createdAt"))
        elif kind == "message.recalled":
            await self.on_wx_recall(data)
        elif kind == "friend_request.updated":
            if self.web_app is not None:
                self.web_app.invalidate_directory()
            await self.on_friend_request_event(data)
        elif kind == "moment_notice.committed":
            await self.on_moment_notice_committed(data)
        elif kind == "moment_notice.read":
            await self.on_moment_notice_read(data)
        elif kind == "moment_notice.removed":
            await self.on_moment_notice_removed(data)
        elif kind == "moment_feed.updated":
            await self.on_moment_feed_updated(data)
        elif kind == "moment_feed.read":
            await self.on_moment_feed_read(data)
        elif kind == "moment.published":
            await self.on_moment_published(data)
        elif kind == "contact.updated":
            cid = data.get("contactId")
            if not cid and self.web_app is not None:
                self.web_app.invalidate_contact(None)
            await self.on_wx_profile_changed(cid, raise_transient=True)
        elif kind == "group.updated":
            await self.on_wx_group_updated(data, event_created_at=event.get("createdAt"))
        elif kind == "thread.updated":
            if self.web_app is not None:
                tid = data.get("threadId")
                if tid and is_group_id(tid):
                    self.web_app.invalidate_group(tid, keep_meta=True)
                elif tid:
                    self.web_app.invalidate_contact(tid)
                else:
                    self.web_app.invalidate_directory()
        elif kind == "account.connection":
            if self.web_app is not None and data.get("state") == "connected":
                self.web_app.maybe_prewarm_directory(only_if_active=True)
            await self.on_wx_connection_event(data, is_replay=is_replay)

    async def handle_event(self, event: dict) -> None:
        kind = event.get("kind")
        if not self._outbox_enabled or not is_event_queueable(event):
            try:
                await self._dispatch_event(event, is_replay=False)
            except Exception:
                log.exception("Failed to handle %s event %s", kind, event.get("cursor"))
            return
        skey = _event_session_key(event)
        async with self._session_lock(skey):
            if skey in self._dirty_outbox_sessions or self._tg_outage_streak > 0:
                self._enqueue_outbox_event(event, session_key=skey)
                return
            if not self._tg_transport_live():
                self._enqueue_outbox_event(
                    event,
                    session_key=skey,
                    exc=ConnectionError("Telegram MTProto transport is reconnecting"),
                )
                return
            try:
                await self._dispatch_event(event, is_replay=False)
            except asyncio.CancelledError:
                raise
            except SessionDeferredError:
                self._enqueue_outbox_event(event, session_key=skey)
                return
            except Exception as e:
                if is_transient_tg_error(e):
                    self._enqueue_outbox_event(event, session_key=skey, exc=e)
                    return
                log.exception("Failed to handle %s event %s", kind, event.get("cursor"))

    def _allowed(self, thread: dict) -> bool:
        tid = thread["id"]
        b = self.cfg.bridge
        if tid in b.skip_threads:
            return False
        if thread.get("kind") == "group" and not b.bridge_groups:
            return False
        if _is_official_account(thread) and not b.bridge_official_accounts:
            return False
        return True

    def _is_new(self, msg: dict, origin: str | None, *, event_created_at: str | None = None) -> bool:
        """Forward live messages, and caught-up ones created after the bridge started listening."""
        if origin == "live":
            return True
        if origin != "catchup":
            return False
        raw_ts = event_created_at or msg.get("createdAt")
        try:
            created = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00")).timestamp()
        except (KeyError, TypeError, ValueError):
            return False
        return created >= getattr(self, "since", 0) - 60  # small allowance for clock differences

    def _set_self_wxid(self, wxid: str | None) -> str:
        """Store our own WeChat ID (`wxid_...`), invalidating WebApp caches if the signed-in account changed."""
        uid = (wxid or "").strip()
        if not uid or is_group_id(uid):
            return ""
        prev = self._self_wxid
        if uid != prev:
            self._self_wxid = uid
            self.store.set("self_wxid", uid)
            if prev and self.web_app is not None:
                self.web_app.invalidate_all_caches()
        return self._self_wxid

    async def _sync_self_wxid(self, *, refresh: bool = False) -> str:
        """Fetch our exact WeChat ID from `GET /profile`."""
        try:
            profile = await self.wx.own_profile(refresh=refresh)
        except (WeChatError, httpx.HTTPError) as e:
            log.debug("Could not fetch own profile for self_wxid (%s)", e)
            return ""
        except Exception:
            log.debug("Unexpected error fetching own profile for self_wxid", exc_info=True)
            return ""
        username = profile.get("username") if isinstance(profile, dict) else None
        return self._set_self_wxid(username if isinstance(username, str) else None)

    async def _resolve_self_wxid(self, *, refresh: bool = False) -> str:
        """Return our own WeChat ID (`wxid_...`), fetching `GET /profile` when unset or `refresh=True`."""
        if self._self_wxid and not refresh:
            return self._self_wxid
        return await self._sync_self_wxid(refresh=refresh) or self._self_wxid

    @staticmethod
    def _is_user_outgoing(msg: dict) -> bool:
        """True for messages sent by our own account (never WeChat type-10000/10002 system notices)."""
        return msg.get("direction") == "outgoing" and msg.get("type") not in SYSTEM_TYPES

    async def on_wx_message(
        self, message_id: str, origin: str | None, *, event_created_at: str | None = None,
    ) -> None:
        if (
            self.store.seen_wx_msg(message_id)
            or message_id in self._delivering_wx_msgs
            or message_id in self._buffered_wx_group_msgs
        ):
            return
        try:
            msg = await self.wx.message(message_id)
        except WeChatError as e:
            if e.status == 404:
                log.debug("WeChat message %s vanished before fetch (likely recalled): %s", message_id, e)
                return
            raise
        thread_id = msg["threadId"]
        outgoing = self._is_user_outgoing(msg)
        if outgoing:
            self._note_sent_card_echo(thread_id, msg)
            # Our own sends from Telegram come back as outgoing messages: drop the echo.
            if self.pending_sends.get(thread_id):
                self._spawn_bg(self._deferred_outgoing(msg, origin, event_created_at=event_created_at))
                return
            if msg.get("serverId") and self.store.claim_echo(thread_id, msg["serverId"], msg["id"]):
                return
        await self._maybe_forward(msg, origin, event_created_at=event_created_at)

    async def _maybe_forward(
        self, msg: dict, origin: str | None, *, event_created_at: str | None = None,
    ) -> bool:
        mid = str(msg.get("id") or "")
        if mid:
            if (
                self.store.seen_wx_msg(mid)
                or mid in self._delivering_wx_msgs
                or mid in self._buffered_wx_group_msgs
            ):
                return False
            self._delivering_wx_msgs.add(mid)
        try:
            thread_id = msg["threadId"]
            if (
                origin == "live"
                and not msg.get("recall")
                and is_call_record_message(msg)
                and await self._try_merge_call_record(msg)
            ):
                log.info("Merged WeChat call record %s in %s into recent call card", msg["id"], thread_id)
                return True
            skip = None
            if self._is_user_outgoing(msg) and not self.cfg.bridge.forward_outgoing:
                skip = "outgoing (forward_outgoing = false)"
            elif not self._is_new(msg, origin, event_created_at=event_created_at):
                skip = f"history (origin {origin}, created {event_created_at or msg.get('createdAt')})"
            elif msg.get("recall"):
                skip = "recalled"
            elif msg.get("type") == APP and msg.get("appMessageType") in APP_UPLOAD_NOTICE_TYPES:
                skip = "file upload notice"
            thread = None
            if skip is None:
                thread = await self.wx.thread(thread_id)
                if not self._allowed(thread):
                    skip = f"filtered (kind {thread.get('kind')}, {(thread.get('classification') or {}).get('category')})"
            if skip is not None:
                log.info("Skipped WeChat message %s in %s: %s", msg["id"], thread_id, skip)
                return False
            chat = await self.ensure_chat(thread)
            if chat is None:
                if self._needs_manual_group_bind(thread):
                    await self._queue_pending_group_msg(thread, msg)
                return False
            if await self._maybe_buffer_wx_media_group(chat, thread, msg):
                return True
            if await self.forward_to_tg(chat, thread, msg):
                log.info("Forwarded WeChat message %s from %s to Telegram %s", msg["id"], thread_id, chat)
                return True
            return False
        finally:
            if mid:
                self._delivering_wx_msgs.discard(mid)

    async def _deferred_outgoing(
        self, msg: dict, origin: str | None, *, event_created_at: str | None = None,
    ) -> None:
        """Wait until in-flight Telegram sends for this chat settle, then decide whether msg is an echo."""
        tid = msg["threadId"]
        await self.pending_sends.wait_clear(tid, timeout=self._deferred_outgoing_timeout)
        if msg.get("serverId") and self.store.claim_echo(tid, msg["serverId"], msg["id"]):
            return
        if (
            not self.store.seen_wx_msg(msg["id"])
            and msg["id"] not in self._delivering_wx_msgs
            and msg["id"] not in self._buffered_wx_group_msgs
        ):
            try:
                await self._maybe_forward(msg, origin, event_created_at=event_created_at)
            except Exception as e:
                if self._outbox_enabled and is_transient_tg_error(e):
                    self._enqueue_outbox_event(
                        {
                            "kind": "message.committed",
                            "createdAt": event_created_at,
                            "data": {
                                "messageId": msg["id"],
                                "threadId": tid,
                                "origin": origin or "live",
                                "direction": "outgoing",
                            },
                        },
                        session_key=tid,
                        exc=e,
                    )
                    return
                raise

    # --- group creation ---------------------------------------------------
    def _title(self, thread: dict) -> str:
        name = thread.get("displayName") or thread["id"]
        tpl = self.cfg.bridge.title_group if thread.get("kind") == "group" else self.cfg.bridge.title_direct
        return tpl.format(name=name)[:128]

    # --- bindings, whichever the mode ---------------------------------------
    def _active_forums(self) -> tuple[int, ...]:
        """Forum supergroup IDs active in this run (main forum in topics mode, plus OA forum if set)."""
        forums: list[int] = []
        if self.topics and self.forum_chat:
            forums.append(self.forum_chat)
        if self.oa_forum_chat and self.oa_forum_chat not in forums:
            forums.append(self.oa_forum_chat)
        return tuple(forums)

    def _is_forum_chat(self, chat_id: int | None) -> bool:
        return chat_id is not None and chat_id in self._active_forums()

    def _target_forum(self, thread: dict | str | None) -> int | None:
        """Forum supergroup ID this WeChat thread should live in, or None for a standalone Telegram group."""
        if _is_official_account(thread) and self.oa_forum_chat:
            return self.oa_forum_chat
        if self.topics:
            return self.forum_chat
        return None

    def _uses_topic_for_thread(self, thread: dict | str | None) -> bool:
        """True when this WeChat thread should be created/resolved as a forum topic."""
        return self.topics or (_is_official_account(thread) and bool(self.oa_forum_chat))

    def _needs_manual_group_bind(self, thread: dict | str | None) -> bool:
        """True in bot-only groups mode: bots cannot call CreateChatRequest without a user tap."""
        return not self.topics and self.bot_only and not self._uses_topic_for_thread(thread)

    def _startgroup_url(self, tid: str) -> str:
        tok = self.store.get(f"sg_for:{tid}")
        if not tok:
            tok = secrets.token_hex(8)
            self.store.set(f"sg:{tok}", tid)
            self.store.set(f"sg_for:{tid}", tok)
        return f"https://t.me/{self.bot_me.username}?startgroup=wx_{tok}"

    def _bind_group_buttons(self, tid: str, name: str, *, include_dismiss: bool = False) -> list[list]:
        short_name = name[:18]
        rows: list[list] = [[
            Button.inline(
                f"📂 新建 / 选择群组绑定「{short_name}」",
                self._make_ui_token({"action": "bind_req_chat", "wx_id": tid, "wx_name": name}),
            )
        ]]
        second = [Button.url("🔗 拉入已有群绑定", self._startgroup_url(tid))]
        if include_dismiss:
            second.append(Button.inline("🔕 暂不提醒", self._make_ui_token({"action": "bind_dismiss", "wx_id": tid})))
        rows.append(second)
        return rows

    async def _prompt_request_chat(self, chat_id: int, tid: str, name: str,
                                   thread: dict | None = None) -> None:
        req_id = (self._next_chat_req_id % 0x70000000) + 1
        self._next_chat_req_id = req_id
        self._chat_share_reqs[req_id] = {"wx_id": tid, "wx_name": name, "thread": thread}
        while len(self._chat_share_reqs) > 100:
            self._chat_share_reqs.popitem(last=False)
        await self.bot.send_message(
            chat_id,
            f"👇 请点击屏幕底部的「<b>📂 点此新建或选择群组</b>」为 <b>{_esc(name)}</b> 指定群组：\n"
            "• 新建群组时<b>群名随便填 1 个字即可</b>，选定后我会自动进群并把群名改为对应微信名称、同步微信头像。",
            parse_mode="html",
            buttons=[
                [RequestChatButton(f"📂 点此新建或选择群组 → {name[:18]}", req_id)],
                [Button.text("❌ 取消选群", resize=True, single_use=True)],
            ],
        )

    async def _render_pending_group_card(self, thread: dict, q: list[dict]) -> tuple[str, list[list]]:
        tid = thread["id"]
        named = await self._named_thread(thread)
        title = self._title(named)
        previews: list[str] = []
        for m in q[-4:]:
            if m.get("recall"):
                continue
            await self._warm_summary_names(m)
            sender_prefix = ""
            if thread.get("kind") == "group" and m.get("senderId") and not self._is_user_outgoing(m):
                sender_prefix = f"{_esc(await self._sender_name(m))}："
            plain_body, _ = tghtml.HTML.parse(self._body(m))
            snippet = _esc(_clip_text(plain_body.replace("\n", " "), 80))
            previews.append(f"{sender_prefix}{snippet}")
        quote_block = "\n<blockquote>" + "\n".join(previews) + "</blockquote>" if previews else ""
        card_text = (
            f"💬 <b>新微信会话待绑群：{_esc(title)}</b>（已暂存 {len(q)} 条消息）\n"
            f"<code>{_esc(tid)}</code>{quote_block}\n"
            "点下方按钮新建或选择一个 Telegram 群，绑定后会自动改群名、同步微信头像并补发暂存消息："
        )
        return card_text, self._bind_group_buttons(tid, title, include_dismiss=True)

    async def _queue_pending_group_msg(self, thread: dict, msg: dict) -> None:
        tid = thread["id"]
        q = self._pending_group_msgs.get(tid)
        if q is None:
            q = []
            self._pending_group_msgs[tid] = q
            while len(self._pending_group_msgs) > 100:
                dropped_tid, _ = self._pending_group_msgs.popitem(last=False)
                self._pending_group_cards.pop(dropped_tid, None)
        else:
            self._pending_group_msgs.move_to_end(tid)
        if all(m.get("id") != msg.get("id") for m in q):
            q.append(msg)
            if len(q) > 50:
                del q[0]
        if not self.owner_id:
            return
        card_text, btns = await self._render_pending_group_card(thread, q)
        if card_id := self._pending_group_cards.get(tid):
            try:
                await self.bot.edit_message(
                    self.owner_id, card_id, card_text, parse_mode="html", buttons=btns, link_preview=False
                )
                return
            except errors.MessageNotModifiedError:
                return
            except Exception as e:
                if is_transient_tg_error(e):
                    raise
                self._pending_group_cards.pop(tid, None)
        sent = await self.notify(
            card_text, parse_mode="html", buttons=btns, link_preview=False, raise_transient=True,
        )
        if sent is not None and getattr(sent, "id", None) is not None:
            self._pending_group_cards[tid] = sent.id

    async def _refresh_pending_group_msg(self, thread_id: str, msg: dict) -> bool:
        """Replace a buffered unbound-group message in place on `message.updated` and edit its pending bind card."""
        q = self._pending_group_msgs.get(thread_id)
        if not q:
            return False
        mid = Store._norm_id(msg.get("id"))
        sid = Store._norm_id(msg.get("serverId"))
        matched = False
        for i, qm in enumerate(q):
            if (mid and Store._norm_id(qm.get("id")) == mid) or (sid and Store._norm_id(qm.get("serverId")) == sid):
                if qm.get("recall"):
                    msg = {**msg, "recall": True}
                q[i] = msg
                matched = True
        if not matched:
            return False
        card_id = self._pending_group_cards.get(thread_id)
        if not (card_id and self.owner_id):
            return True
        try:
            thread = await self.wx.thread(thread_id)
        except WeChatError:
            thread = {"id": thread_id, "kind": "group" if is_group_id(thread_id) else "direct"}
        card_text, btns = await self._render_pending_group_card(thread, q)
        try:
            await self.bot.edit_message(
                self.owner_id, card_id, card_text, parse_mode="html", buttons=btns, link_preview=False
            )
        except errors.MessageNotModifiedError:
            pass
        except Exception as e:
            if is_transient_tg_error(e):
                raise
            self._pending_group_cards.pop(thread_id, None)
        return True

    async def _remove_pending_group_msg(
        self, thread_id: str, message_id: str | None, *, server_id: str | None = None,
    ) -> bool:
        """Drop a deleted message (e.g. `file_upload_removed` or recalled pat) from the unbound-group queue."""
        q = self._pending_group_msgs.get(thread_id)
        if not q:
            return False
        mid = Store._norm_id(message_id)
        sid = Store._norm_id(server_id)
        if not (mid or sid):
            return False
        before = len(q)
        q[:] = [
            qm for qm in q
            if not (
                (mid and Store._norm_id(qm.get("id")) == mid)
                or (sid and Store._norm_id(qm.get("serverId")) == sid)
            )
        ]
        if len(q) == before:
            return False
        if not q:
            self._pending_group_msgs.pop(thread_id, None)
            self._pending_group_cards.pop(thread_id, None)
            return True
        card_id = self._pending_group_cards.get(thread_id)
        if not (card_id and self.owner_id):
            return True
        try:
            thread = await self.wx.thread(thread_id)
        except WeChatError:
            thread = {"id": thread_id, "kind": "group" if is_group_id(thread_id) else "direct"}
        card_text, btns = await self._render_pending_group_card(thread, q)
        try:
            await self.bot.edit_message(
                self.owner_id, card_id, card_text, parse_mode="html", buttons=btns, link_preview=False
            )
        except errors.MessageNotModifiedError:
            pass
        except Exception as e:
            if is_transient_tg_error(e):
                raise
            self._pending_group_cards.pop(thread_id, None)
        return True

    async def _finish_bot_group_bind(
        self,
        tid: str,
        chat_id: int,
        *,
        wx_name: str = "",
        thread: dict | None = None,
        init_chat: bool = True,
    ) -> tuple[str, int]:
        if thread is None:
            if self.wx_ready:
                try:
                    thread = await self.wx.thread(tid)
                except WeChatError:
                    thread = None
            if thread is None:
                thread = {
                    "id": tid,
                    "kind": "group" if is_group_id(tid) else "direct",
                    "displayName": wx_name or tid,
                }
        named = await self._named_thread(thread)
        title = self._title(named)
        self.store.link(tid, chat_id, title)
        await self.sync_title(chat_id, tid)
        if init_chat:
            try:
                await self._init_chat(chat_id, None, named)
            except Exception as e:
                log.info("Could not initialize bound group %s for %s: %s", chat_id, tid, e)
        if (card_id := self._pending_group_cards.pop(tid, None)) and self.owner_id:
            try:
                await self.bot.edit_message(
                    self.owner_id,
                    card_id,
                    f"✅ 已将 <b>{_esc(title)}</b>（<code>{_esc(tid)}</code>）绑定到群组 <code>{chat_id}</code>。",
                    parse_mode="html",
                    buttons=None,
                )
            except Exception:
                pass
        queued = [m for m in self._pending_group_msgs.pop(tid, []) if not m.get("recall")]
        flushed = 0
        for m in queued:
            if self.store.seen_wx_msg(m["id"]):
                continue
            try:
                await self.forward_to_tg(chat_id, named, m)
                flushed += 1
            except Exception:
                log.exception("Failed to flush buffered WeChat message %s into %s", m.get("id"), chat_id)
        return title, flushed

    async def _on_bot_chat_shared(self, event, chat_shared) -> None:
        info = self._chat_share_reqs.pop(chat_shared.request_id, None)
        chat_id = int(chat_shared.chat_id)
        kb = self._private_keyboard()
        if not info:
            await self.bot.send_message(event.chat_id, "这个选群请求已过期，请重新操作。", buttons=kb)
            return
        if self._is_forum_chat(chat_id):
            await self.bot.send_message(
                event.chat_id,
                f"⚠️ <code>{chat_id}</code> 是当前话题群，请选择或新建一个未开启话题的普通群。",
                parse_mode="html",
                buttons=kb,
            )
            return
        get_entity = getattr(self.bot, "get_entity", None)
        if callable(get_entity):
            try:
                ent = await get_entity(chat_id)
            except Exception:
                ent = None
            if getattr(ent, "forum", False):
                await self.bot.send_message(
                    event.chat_id,
                    f"⚠️ 群组 <code>{chat_id}</code> 开启了「话题」，群组模式请选择未开启话题的普通群。",
                    parse_mode="html",
                    buttons=kb,
                )
                return
        tid = info["wx_id"]
        title, flushed = await self._finish_bot_group_bind(
            tid, chat_id, wx_name=info.get("wx_name") or "", thread=info.get("thread")
        )
        extra = f"\n📨 已补发暂存的 {flushed} 条消息。" if flushed else ""
        extra += await self._bot_group_read_warning(chat_id)
        await self.bot.send_message(
            event.chat_id,
            f"✅ 已绑定群组：<b>{_esc(title)}</b>\n<code>{_esc(tid)}</code> ↔ <code>{chat_id}</code>{extra}",
            parse_mode="html",
            buttons=kb,
        )

    def _thread_noun(self, tid: str, thread: dict | str | None = None) -> str:
        """'话题' or '群' for this WeChat thread (follows its active binding if linked, else default)."""
        if (dest := self._dest_for_thread(tid)) is not None:
            return "话题" if dest[1] is not None else "群"
        return "话题" if self._uses_topic_for_thread(thread if thread is not None else tid) else "群"

    def _dest_for_thread(self, tid: str) -> tuple[int, int | None] | None:
        """(chat, topic) a WeChat thread is bridged to; topic is None for standalone Telegram groups."""
        dest = self.store.topic_for_thread(tid)
        if self.topics:
            if not dest:
                return None
            if dest[1] == 0:
                return None if self._is_forum_chat(dest[0]) else (dest[0], None)
            if _is_official_account(tid) and self.oa_forum_chat:
                return dest if dest[0] == self.oa_forum_chat else None
            if self.oa_forum_chat and dest[0] == self.oa_forum_chat:
                return dest
            return dest if self.forum_chat and dest[0] == self.forum_chat else None
        if self.oa_forum_chat and dest and dest[0] == self.oa_forum_chat and dest[1] > 0:
            return dest
        if self.oa_forum_chat and _is_official_account(tid):
            return None
        chat = self.store.chat_for_thread(tid)
        return None if chat is None else (chat, None)

    async def _chat_invite_link(self, chat_id: int) -> str | None:
        """Primary invite link (`https://t.me/+...`) for a private Telegram group, reused & cached."""
        now = time.monotonic()
        if (cached := self._chat_invite_links.get(chat_id)) is not None:
            link, ts = cached
            if now - ts < 3600.0:
                self._chat_invite_links.move_to_end(chat_id)
                return link
            self._chat_invite_links.pop(chat_id, None)

        client = self.bot if self.bot_only else self.user
        if client is None:
            return None

        is_super = chat_id < -1000000000000
        link = ""
        try:
            if is_super:
                peer = await client.get_input_entity(chat_id)
                full = await client(functions.channels.GetFullChannelRequest(channel=peer))
            else:
                full = await client(functions.messages.GetFullChatRequest(chat_id=utils.resolve_id(chat_id)[0]))
            inv = getattr(getattr(full, "full_chat", None), "exported_invite", None)
            cand = getattr(inv, "link", None)
            if (
                isinstance(cand, str)
                and cand.startswith(("https://t.me/", "http://t.me/"))
                and not getattr(inv, "revoked", False)
            ):
                link = cand
        except (errors.ChatAdminRequiredError, errors.ChatWriteForbiddenError,
                errors.ChatIdInvalidError, errors.ChannelPrivateError):
            return None
        except Exception as e:
            log.debug("Could not inspect existing invite link for chat %s: %s", chat_id, e)

        if not link:
            try:
                peer = (
                    await client.get_input_entity(chat_id)
                    if is_super
                    else types.InputPeerChat(chat_id=utils.resolve_id(chat_id)[0])
                )
                inv = await client(functions.messages.ExportChatInviteRequest(peer=peer))
                cand = getattr(inv, "link", None)
                if isinstance(cand, str) and cand.startswith(("https://t.me/", "http://t.me/")):
                    link = cand
            except Exception as e:
                log.debug("Could not export invite link for chat %s: %s", chat_id, e)
                return None

        if not link:
            return None
        self._chat_invite_links[chat_id] = (link, now)
        self._chat_invite_links.move_to_end(chat_id)
        while len(self._chat_invite_links) > 512:
            self._chat_invite_links.popitem(last=False)
        return link

    async def _chat_jump_url(self, tid: str) -> str | None:
        """Direct Telegram deep link to open the bridged group/topic for `tid`, or None if unavailable."""
        dest = self._dest_for_thread(tid)
        if dest is None:
            return None
        chat_id, topic_id = dest
        if chat_id < -1000000000000:
            bare_id = utils.resolve_id(chat_id)[0]
            if topic_id is not None and topic_id > 0:
                last_msg = self.store.latest_tg_msg(chat_id, tid)
                if last_msg is not None and last_msg > topic_id:
                    return f"https://t.me/c/{bare_id}/{topic_id}/{last_msg}"
                return f"https://t.me/c/{bare_id}/{topic_id}"
            last_msg = self.store.latest_tg_msg(chat_id)
            if last_msg is not None and last_msg > 0:
                return f"https://t.me/c/{bare_id}/{last_msg}"
            if inv := await self._chat_invite_link(chat_id):
                return inv
            return f"https://t.me/c/{bare_id}/1"
        if chat_id < 0:
            return await self._chat_invite_link(chat_id)
        return None

    def _topic_for(self, chat: int, tid: str) -> int | None:
        """Topic to post into for a thread in `chat` (None: standalone group, or not an active forum)."""
        if not self._is_forum_chat(chat):
            return None
        dest = self.store.topic_for_thread(tid)
        return dest[1] if dest and dest[0] == chat and dest[1] > 0 else None

    def _resolve_bot_api_reply(self, chat_id: int, reply_to: int) -> tuple[int | None, int | None]:
        """Translate Telethon-style `reply_to` into Bot API `(message_thread_id, reply_to_message_id)`."""
        if not self._is_forum_chat(chat_id):
            return None, reply_to
        if self.store.thread_for_topic(chat_id, reply_to) is not None:
            return reply_to, None
        msg_threads = getattr(self.bot, "_msg_threads", None)
        if isinstance(msg_threads, dict) and (top := msg_threads.get((chat_id, reply_to))):
            return top, reply_to
        if entry := self.store.wx_entry_for_tg(chat_id, reply_to, side="bot"):
            if top := self._topic_for(chat_id, entry[0]):
                return top, reply_to
        return None, reply_to

    @property
    def _wx_to_tg_max_media(self) -> int:
        bot_up = getattr(getattr(self, "bot", None), "max_upload_bytes", None)
        return min(self.max_media, bot_up) if bot_up else self.max_media

    def _format_dl_too_big(self, reason: str, cap: int) -> str:
        if reason == "文件太大" and cap < self.max_media:
            return (f"超过 Telegram Bot API {cap // 1048576} MB 上传上限"
                    f"（配置 TG_API_ID 和 TG_API_HASH 可提升至 {self.cfg.bridge.max_media_mb} MB）")
        return reason

    def _thread_for_event(self, event) -> str | None:
        if self._is_forum_chat(event.chat_id):
            topic = _msg_topic(event.message)
            if topic is None:
                return None
            return self.store.thread_for_topic(event.chat_id, topic)
        if self.topics:
            return self.store.thread_for_topic_group(event.chat_id)
        return self.store.thread_for_chat(event.chat_id)

    def _unlink_thread(self, tid: str, chat_id: int | None = None) -> None:
        if chat_id is not None:
            self._chat_invite_links.pop(chat_id, None)
            if self.topics or self._is_forum_chat(chat_id):
                self.store.unlink_topic(tid)
            else:
                self.store.unlink(tid)
            return
        dest = self._dest_for_thread(tid)
        if dest is not None:
            self._chat_invite_links.pop(dest[0], None)
        if self.topics or (dest is not None and dest[1] is not None):
            self.store.unlink_topic(tid)
        else:
            self.store.unlink(tid)

    def _link_rows(self) -> list[tuple[str, str, str]]:
        """(wx_thread, title, where) for every active binding of the current mode."""
        rows: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        for forum in self._active_forums():
            for wx, topic, title, _ in self.store.list_topics(forum):
                if wx not in seen:
                    seen.add(wx)
                    rows.append((wx, title, f"{forum}#{topic}"))
        if self.topics:
            for wx, chat, title, _ in self.store.list_topic_groups():
                if wx not in seen and not self._is_forum_chat(chat):
                    seen.add(wx)
                    rows.append((wx, title, str(chat)))
        else:
            for wx, chat, title, _ in self.store.list_threads():
                if wx not in seen and not (self.oa_forum_chat and _is_official_account(wx)):
                    seen.add(wx)
                    rows.append((wx, title, str(chat)))
        return rows

    def _link_title(self, tid: str) -> str:
        return self.store.link_title(
            tid,
            topics=self.topics,
            forum_chat=self.forum_chat,
            oa_forum_chat=self.oa_forum_chat,
            is_official_account=_is_official_account(tid),
        )

    async def _drop_dead_dest(self, chat: int, thread: dict, e: Exception) -> bool:
        """After a failed send: forget a destination that is gone. True = create a new one and retry."""
        if self._is_forum_chat(chat):
            if _topic_gone(e):
                log.warning("Topic for %s in %s is gone (%s); creating a new one", thread["id"], chat, e)
                self.store.unlink_topic(thread["id"])
                self.store.forget_messages(chat, thread["id"])
                return True
            if _dead_chat(e):
                cmd_hint = "/oaforum" if (chat == self.oa_forum_chat and not self.topics) else "/forum"
                await self._forum_problem(
                    f"无法在话题群 {chat} 里发消息（{type(e).__name__}: {e}）。"
                    f"请确认我还在群里、是管理员，或在新的话题群里发送 {cmd_hint}。")
            return False
        if not _dead_chat(e):
            return False
        self._chat_invite_links.pop(chat, None)
        if self.topics:
            log.warning("Standalone Telegram group %s for %s is gone (%s); falling back to topic",
                        chat, thread["id"], e)
            self.store.unlink_topic(thread["id"])
            self.store.forget_messages(chat, thread["id"])
            name = thread.get("displayName") or thread["id"]
            await self.notify(
                f"⚠️ 独立群 <code>{chat}</code>（{_esc(name)}）无法发送消息（{_esc(type(e).__name__)}），"
                "已解除独立群绑定并退回话题群。如需继续使用独立群，请确认我在群里后再发 <code>/link</code>。",
                parse_mode="html",
            )
            return True
        log.warning("Telegram group %s for %s is gone (%s); creating a new one", chat, thread["id"], e)
        self.store.unlink(thread["id"])
        return True

    async def _forum_problem(self, text: str) -> None:
        """Tell the owner the forum group can't be used; at most every 10 minutes."""
        log.warning("%s", text)
        now = time.monotonic()
        if self._forum_warned_at is not None and now - self._forum_warned_at < 600:
            return
        self._forum_warned_at = now
        await self.notify("⚠️ " + text + "\n（期间收到的微信消息不会转发到 Telegram）")

    # --- forum topics -----------------------------------------------------
    async def _forum_call(self, name: str, chat: int, **kw):
        """Run a forum-topic request. Newer Telegram layers have it under messages., older under channels."""
        peer = await self.bot.get_input_entity(chat)
        if cls := getattr(functions.messages, name, None):
            return await self.bot(cls(peer=peer, **kw))
        return await self.bot(getattr(functions.channels, name)(channel=peer, **kw))

    async def _create_topic(self, chat: int, title: str, *, group: bool, official: bool = False) -> int:
        color = TOPIC_COLOR_OFFICIAL if official else (TOPIC_COLOR_GROUP if group else TOPIC_COLOR_DIRECT)
        while True:
            try:
                result = await self._forum_call("CreateForumTopicRequest", chat, title=title, icon_color=color)
                break
            except errors.FloodWaitError as e:
                log.warning("Telegram asks to wait %ss before creating another topic", e.seconds)
                await asyncio.sleep(e.seconds + 1)
        updates = getattr(result, "updates", None) or []
        for u in updates:
            m = getattr(u, "message", None)
            if isinstance(m, types.MessageService) and isinstance(m.action, types.MessageActionTopicCreate):
                return m.id
        for u in updates:
            if isinstance(u, types.UpdateMessageID):
                return u.id
        raise RuntimeError("Telegram did not return the id of the new topic")

    async def _ensure_topic(self, thread: dict) -> int | None:
        tid = thread["id"]
        if (dest := self._dest_for_thread(tid)) is not None:
            return dest[0]
        async with self.create_lock:
            if (dest := self._dest_for_thread(tid)) is not None:
                return dest[0]
            forum = self._target_forum(thread)
            if not forum:
                await self._forum_problem("还没有设置话题群：请在开启了「话题」的群里把我设为管理员，然后在群里发送 /forum。")
                return None
            title = self._title(await self._named_thread(thread))
            try:
                topic = await self._create_topic(
                    forum, title, group=thread.get("kind") == "group", official=_is_official_account(thread))
            except Exception as e:
                if is_transient_tg_error(e):
                    raise
                await self._forum_problem(
                    f"无法在话题群 {forum} 里创建话题「{title}」（{type(e).__name__}: {e}）。"
                    "请确认群已开启「话题」，我是管理员且有「管理话题」权限。")
                return None
            self.store.link_topic(tid, forum, topic, title)
            log.info("Created topic %r (%s) in %s for WeChat chat %s", title, topic, forum, tid)
        await self._init_chat(forum, None, thread)
        return forum

    async def ensure_chat(self, thread: dict) -> int | None:
        tid = thread["id"]
        if self.topics:
            if (dest := self._dest_for_thread(tid)) is not None:
                return dest[0]
            return await self._ensure_topic(thread)
        if self._uses_topic_for_thread(thread):
            return await self._ensure_topic(thread)
        if (chat := self.store.chat_for_thread(tid)) is not None:
            return chat
        if self.bot_only:
            return None
        async with self.create_lock:
            if (chat := self.store.chat_for_thread(tid)) is not None:
                return chat
            wait = self.cfg.bridge.create_interval_seconds - (time.monotonic() - self.last_create)
            if wait > 0:
                await asyncio.sleep(wait)
            title = self._title(await self._named_thread(thread))
            while True:
                try:
                    result = await self.user(functions.messages.CreateChatRequest(users=[self.bot_input], title=title))
                    break
                except errors.FloodWaitError as e:
                    log.warning("Telegram asks to wait %ss before creating another group", e.seconds)
                    await asyncio.sleep(e.seconds + 1)
            self.last_create = time.monotonic()
            updates = getattr(result, "updates", result)
            tg_chat = next(c for c in updates.chats if isinstance(c, types.Chat))
            chat_id = utils.get_peer_id(types.PeerChat(tg_chat.id))
            self.store.link(tid, chat_id, title)
            log.info("Created Telegram group %r (%s) for WeChat chat %s", title, chat_id, tid)
        await self._delete_edit_service_msgs(
            self.user,
            chat_id,
            updates,
            (types.MessageActionChatCreate, types.MessageActionChatAddUser),
            label="chat create",
        )
        await self._init_chat(chat_id, tg_chat.id, thread)
        return chat_id

    async def _delete_edit_service_msgs(
        self,
        client,
        chat_id: int,
        result: object,
        action_types: tuple[type, ...],
        *,
        label: str,
    ) -> bool:
        """Best-effort delete of Telegram service messages created by a title/photo/topic edit."""
        msg_ids = _extract_action_service_msg_ids(result, action_types, chat_id=chat_id)
        if not msg_ids:
            return False
        is_super = chat_id < -1000000000000
        if client is not None and hasattr(client, "delete_messages"):
            try:
                await client.delete_messages(chat_id, msg_ids)
                return True
            except errors.MessageDeleteForbiddenError as e:
                if isinstance(client, TelegramClient) and not is_super:
                    try:
                        await client.delete_messages(chat_id, msg_ids, revoke=False)
                        return True
                    except Exception as e2:
                        log.debug("Could not delete %s service message %s locally in %s: %s",
                                  label, msg_ids, chat_id, e2)
                log.debug("Could not delete %s service message %s in %s via %s: %s",
                          label, msg_ids, chat_id, "bot" if client is self.bot else "user", e)
            except Exception as e:
                log.debug("Could not delete %s service message %s in %s via %s: %s",
                          label, msg_ids, chat_id, "bot" if client is self.bot else "user", e)
        # Only supergroups/channels share message IDs across user and bot views.
        if is_super:
            user_client = getattr(self, "user", None)
            alt = self.bot if client is user_client else (user_client if not self.bot_only else None)
            if alt is not None and alt is not client and hasattr(alt, "delete_messages"):
                try:
                    await alt.delete_messages(chat_id, msg_ids)
                    return True
                except Exception as e:
                    log.debug("Could not delete %s service message %s in %s via fallback client: %s",
                              label, msg_ids, chat_id, e)
        return False

    async def _fetch_avatar_bytes(self, uid: str) -> bytes | None:
        """Fetch avatar bytes for `uid`, using `GET /profile/avatar` directly for our own account."""
        if self._self_wxid and uid == self._self_wxid:
            try:
                got = await self.wx.own_avatar()
            except (WeChatError, httpx.HTTPError):
                return None
            return got[0] if got is not None else None
        return await self.wx.avatar(uid)

    async def sync_avatar(self, chat_id: int, thread_id: str) -> str:
        """Set the Telegram group photo to the WeChat avatar. "" when it was set, otherwise why not."""
        try:
            if self._self_wxid and thread_id == self._self_wxid:
                got = await self.wx.own_avatar()
                data, why = (got[0], "") if got is not None else (None, "own_avatar_not_set")
            else:
                data, why = await self.wx.fetch_avatar(thread_id)
            if not data:
                log.info("No WeChat avatar for %s: %s", thread_id, why)
                return why
            data = await asyncio.to_thread(_avatar_photo, data)
            client = self.bot if self.bot_only else self.user
            f = await client.upload_file(io.BytesIO(data), file_name="avatar.jpg")
            peer = utils.resolve_id(chat_id)[0]
            if chat_id < -1000000000000:  # upgraded to a supergroup
                res = await client(functions.channels.EditPhotoRequest(
                    channel=await client.get_input_entity(chat_id), photo=types.InputChatUploadedPhoto(file=f)))
            else:
                res = await client(functions.messages.EditChatPhotoRequest(
                    chat_id=peer, photo=types.InputChatUploadedPhoto(file=f)))
            await self._delete_edit_service_msgs(
                client, chat_id, res, (types.MessageActionChatEditPhoto,), label="chat photo",
            )
            return ""
        except Exception as e:
            log.info("Could not set group avatar for %s: %s", thread_id, e)
            return f"{type(e).__name__}: {e}"

    async def sync_title(self, chat_id: int, thread_id: str, *, raise_transient: bool = False) -> tuple[str | None, str]:
        """Update Telegram group (or topic) title from WeChat display name. Returns (new_title, error_or_status)."""
        try:
            try:
                thread = await self.wx.thread(thread_id)
            except WeChatError:
                if is_group_id(thread_id):
                    raise
                contact = await self.wx.contact(thread_id)
                thread = {"id": thread_id, "kind": "direct", "displayName": contact.get("displayName") or thread_id}
            title = self._title(await self._named_thread(thread, fresh=True))
            if self._is_forum_chat(chat_id):
                topic = self._topic_for(chat_id, thread_id)
                if topic is None:
                    return None, "这个会话没有对应的话题"
                try:
                    res = await self._forum_call("EditForumTopicRequest", chat_id, topic_id=topic, title=title)
                except errors.RPCError as e:
                    if getattr(e, "message", "") != "TOPIC_NOT_MODIFIED":
                        raise
                    self.store.update_topic_title(thread_id, title)
                    return title, "unchanged"
                self.store.update_topic_title(thread_id, title)
                await self._delete_edit_service_msgs(
                    self.bot, chat_id, res, (types.MessageActionTopicEdit,), label="topic title",
                )
                return title, ""
            client = self.bot if self.bot_only else self.user
            save_title = self.store.update_topic_title if self.topics else self.store.update_title
            try:
                if chat_id < -1000000000000:
                    res = await client(functions.channels.EditTitleRequest(
                        channel=await client.get_input_entity(chat_id), title=title))
                else:
                    res = await client(functions.messages.EditChatTitleRequest(
                        chat_id=utils.resolve_id(chat_id)[0], title=title))
            except errors.ChatNotModifiedError:
                save_title(thread_id, title)
                return title, "unchanged"
            save_title(thread_id, title)
            await self._delete_edit_service_msgs(
                client, chat_id, res, (types.MessageActionChatEditTitle,), label="chat title",
            )
            return title, ""
        except Exception as e:
            if raise_transient and is_transient_tg_error(e):
                raise
            log.info("Could not sync group title for %s: %s", thread_id, e)
            return None, f"{type(e).__name__}: {e}"

    async def _init_chat(self, chat_id: int, raw_chat_id: int | None, thread: dict) -> None:
        if self.cfg.bridge.sync_avatar and not self._is_forum_chat(chat_id):  # topics have no photo
            # Fetching an avatar from WeChat can take a while; don't hold up the first message.
            self._spawn_bg(self.sync_avatar(chat_id, thread["id"]))

    # --- names ------------------------------------------------------------
    async def _contact_names(self, wx_id: str, *, fresh: bool = False) -> tuple[str, str]:
        """(remark, nickname) from the contact record itself, "" when unknown; cached with LRU + singleflight."""
        if not wx_id or is_group_id(wx_id):
            return "", ""
        while True:
            now = time.monotonic()
            hit = self._contact_name_cache.get(wx_id)
            if hit and not fresh and now - hit[2] < CONTACT_NAME_TTL:
                self._contact_name_cache.move_to_end(wx_id)
                return hit[0], hit[1]
            if not fresh and (inflight := self._contact_name_inflight.get(wx_id)) is not None:
                try:
                    return await asyncio.shield(inflight)
                except asyncio.CancelledError:
                    if inflight.cancelled():
                        continue
                    raise
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[tuple[str, str]] = loop.create_future()
            self._contact_name_inflight[wx_id] = fut
            try:
                try:
                    c = await self.wx.contact(wx_id)
                    remark, nick = str(c.get("remark") or "").strip(), str(c.get("nickname") or "").strip()
                except WeChatError:
                    remark, nick = (hit[0], hit[1]) if hit else ("", "")
                self._contact_name_cache[wx_id] = (remark, nick, time.monotonic())
                self._contact_name_cache.move_to_end(wx_id)
                while len(self._contact_name_cache) > 2000:
                    self._contact_name_cache.popitem(last=False)
                if not fut.done():
                    fut.set_result((remark, nick))
                return remark, nick
            except asyncio.CancelledError:
                if not fut.done():
                    fut.cancel()
                raise
            except BaseException as exc:
                if not fut.done():
                    fut.set_exception(exc)
                    fut.exception()
                raise
            finally:
                if self._contact_name_inflight.get(wx_id) is fut:
                    self._contact_name_inflight.pop(wx_id, None)

    def _known_remark(self, wx_id: str) -> str:
        """A remark already read for this contact, without asking agent-wechat (for long member lists)."""
        hit = self._contact_name_cache.get(wx_id)
        if hit:
            self._contact_name_cache.move_to_end(wx_id)
            return hit[0]
        return ""

    def _forget_names(self, wx_id: str) -> None:
        """A contact's or group's names changed: drop what is cached about them."""
        self._contact_name_cache.pop(wx_id, None)
        for key in [k for k in self.names if k[0] == wx_id or k[1] == wx_id]:
            self.names.pop(key, None)

    async def _named_thread(self, thread: dict, *, fresh: bool = False) -> dict:
        """The thread with my remark as its name when it is a direct chat with one; the contact's
        own nickname is kept as `nickname`."""
        tid = thread.get("id") or ""
        if thread.get("kind") not in (None, "direct") or is_group_id(tid):
            return thread
        remark, nick = await self._contact_names(tid, fresh=fresh)
        out = dict(thread)
        if remark:
            out["displayName"] = remark
        if nick:
            out["nickname"] = nick
        return out

    async def _thread_name(self, thread_id: str) -> str:
        """Name to show for a chat: my remark first, then its own name."""
        try:
            thread = await self.wx.thread(thread_id)
        except WeChatError:
            thread = {"id": thread_id, "displayName": self._link_title(thread_id) or thread_id}
        return (await self._named_thread(thread)).get("displayName") or thread_id

    # --- rendering --------------------------------------------------------
    async def _sender_name(self, msg: dict) -> str:
        sid = msg.get("senderId")
        if not sid:
            return ""
        key = (msg["threadId"], sid)
        if key in self.names:
            self.names.move_to_end(key)
            return self.names[key]
        name = sid
        remark, nick = await self._contact_names(sid)
        try:
            if remark:
                name = remark
            elif is_group_id(msg["threadId"]):
                member = await self.wx.group_member(msg["threadId"], sid)
                if member:
                    for field in ("displayName", "roomDisplayName", "nickname"):
                        val = str(member.get(field) or "").strip()
                        if val and val != sid:
                            name = val
                            break
        except WeChatError:
            pass
        if name == sid:
            name = nick or sid
        self.names[key] = name
        self.names.move_to_end(key)
        while len(self.names) > NAMES_CACHE_MAX:
            self.names.popitem(last=False)
        return name


    def _cached_display_name(self, thread_id: str, wx_id: str) -> str:
        if not wx_id:
            return ""
        if self._self_wxid and wx_id == self._self_wxid:
            return "我"
        if thread_id and (cached := self.names.get((thread_id, wx_id))) and cached != wx_id:
            self.names.move_to_end((thread_id, wx_id))
            return cached
        if remark := self._known_remark(wx_id):
            return remark
        hit = self._contact_name_cache.get(wx_id)
        if hit:
            self._contact_name_cache.move_to_end(wx_id)
            return hit[1] if hit[1] != wx_id else ""
        return ""

    async def _warm_summary_names(self, msg: dict) -> None:
        summary = msg.get("summary")
        if not isinstance(summary, dict):
            return
        rid = summary.get("recipientId")
        tid = msg.get("threadId") or ""
        if isinstance(rid, str) and rid.strip() and tid and rid.strip() != self._self_wxid:
            await self._sender_name({"threadId": tid, "senderId": rid.strip()})
        cid = summary.get("contactId")
        if (
            summary.get("kind") == "contact_card"
            and isinstance(cid, str)
            and cid.strip()
            and not summary.get("isSelf")
            and cid.strip() != self._self_wxid
        ):
            await self._contact_names(cid.strip())
        if summary.get("kind") == "pat" and not (msg.get("body") or "").strip() and tid:
            for field in ("fromId", "pattedId"):
                uid = summary.get(field)
                if isinstance(uid, str) and uid.strip() and uid.strip() != self._self_wxid:
                    await self._sender_name({"threadId": tid, "senderId": uid.strip()})

    def _body(self, msg: dict, *, has_video: bool = False) -> str:
        tid = msg.get("threadId") or ""
        return format_wx_body(
            msg, resolve_name=lambda uid: self._cached_display_name(tid, uid), has_video=has_video,
        )

    @staticmethod
    def _quote_inline_text(q: dict) -> str:
        return quote_inline_text(q)

    @staticmethod
    def _quote_msg_summary(orig: dict) -> str:
        return quote_msg_summary(orig)

    async def _lookup_wx_message(self, thread_id: str, wx_msg: str | None, wx_server: str | None) -> dict | None:
        wx_msg = Store._norm_id(wx_msg)
        wx_server = Store._norm_id(wx_server)
        if wx_msg:
            try:
                if m := await self.wx.message(wx_msg):
                    return m
            except Exception as e:
                log.debug("Could not fetch quoted WeChat message %s: %s", wx_msg, e)
        if wx_msg or wx_server:
            try:
                for m in await self.wx.thread_messages(thread_id, limit=30):
                    if (wx_msg and Store._norm_id(m.get("id")) == wx_msg) or (
                        wx_server and Store._norm_id(m.get("serverId")) == wx_server
                    ):
                        return m
            except Exception as e:
                log.debug("Could not scan thread %s for message (%s/%s): %s", thread_id, wx_msg, wx_server, e)
        return None

    def _quote_prefix(self, msg: dict, orig: dict | None = None, *, sender_name: str | None = None) -> str:
        q = msg.get("quote") or {}
        if q.get("state") == "recalled" or (orig and orig.get("recall")):
            return "<blockquote>引用内容已撤回</blockquote>"
        if quote_has_embedded_content(q):
            text = self._quote_inline_text(q)
        else:
            text = (self._quote_msg_summary(orig) if orig else "") or self._quote_inline_text(q) or "…"
        who = (sender_name if sender_name is not None else (q.get("senderName") or "")).strip()
        if not who:
            direction = q.get("direction") or (orig.get("direction") if orig else None)
            sender_id = str(q.get("senderId") or (orig.get("senderId") if orig else "") or "").strip()
            if direction == "outgoing" or (self._self_wxid and sender_id == self._self_wxid):
                who = "我"
            elif sender_id:
                who = self._cached_display_name(msg.get("threadId") or "", sender_id) or sender_id
        return f"<blockquote>{_esc(who + '：' if who else '')}{_esc(_clip_text(_normalize_wx_text(text), 200))}</blockquote>"

    async def _msg_header(self, thread: dict, msg: dict) -> str:
        if msg.get("type") in SYSTEM_TYPES or is_pat_message(msg):
            return ""
        if msg.get("direction") == "outgoing":
            return "<b>我</b>（手机端）：\n"
        if thread.get("kind") == "group" and msg.get("senderId"):
            mentions = msg.get("mentions") if isinstance(msg.get("mentions"), dict) else {}
            tag = " 🔔<b>@我</b>" if mentions.get("self") else " 📢<b>@所有人</b>" if mentions.get("all") else ""
            return f"<b>{_esc(await self._sender_name(msg))}</b>{tag}：\n"
        return ""

    @staticmethod
    def _partial_quote_prefix(q: dict) -> str:
        """Compact HTML blockquote for a verified partial excerpt when Telegram already links the original message."""
        excerpt = quote_partial_text(q)
        if not excerpt:
            return ""
        return f"<blockquote>{_esc(_clip_text(_normalize_wx_text(excerpt), 200))}</blockquote>"

    async def _resolve_quote(self, chat: int, msg: dict) -> tuple[int | None, str]:
        """Resolve a WeChat quote (49/57 text quote, v4.9.0+ #1286 media/voice/sticker reply,
        or v4.14.0+ #1368 partial-text quote) to a Telegram reply_to id and/or HTML quote prefix."""
        q = msg.get("quote")
        if msg.get("recall") or not isinstance(q, dict) or not q:
            return None, ""
        q_msg_id = Store._norm_id(q.get("messageId") or q.get("referencedMessageId") or q.get("targetMessageId"))
        q_server = Store._norm_id(q.get("serverId") or q.get("serverMessageId"))
        hit = self.store.tg_for_wx(msg["threadId"], q_msg_id, q_server, tg_chat=chat)
        orig = None
        if not (hit and hit[0] == chat) and (q_msg_id or q_server):
            if q.get("state") != "recalled" and not quote_has_embedded_content(q):
                orig = await self._lookup_wx_message(msg["threadId"], q_msg_id, q_server)
                if orig:
                    hit2 = self.store.tg_for_wx(msg["threadId"], orig.get("id"), orig.get("serverId"),
                                                tg_chat=chat)
                    if hit2 and hit2[0] == chat:
                        hit = hit2
        if hit and hit[0] == chat:
            return hit[1], self._partial_quote_prefix(q)
        sender_name: str | None = None
        if q.get("state") != "recalled" and not (orig and orig.get("recall")):
            raw_name = str(q.get("senderName") or "").strip()
            if raw_name:
                sender_name = raw_name
            else:
                direction = q.get("direction") or (orig.get("direction") if orig else None)
                sender_id = str(q.get("senderId") or (orig.get("senderId") if orig else "") or "").strip()
                if direction == "outgoing" or (self._self_wxid and sender_id == self._self_wxid):
                    sender_name = "我"
                elif sender_id:
                    sender_name = await self._sender_name({"threadId": msg["threadId"], "senderId": sender_id})
        return None, self._quote_prefix(msg, orig, sender_name=sender_name)

    @staticmethod
    async def _convert_voice_media(media: Media) -> tuple[Media, tuple[int, bytes] | None]:
        if media.mime != "audio/wav":
            return media, None
        voice_meta = (
            await asyncio.to_thread(wav_voice_meta, media.data, path=media.path)
            if media.path is not None
            else wav_voice_meta(media.data)
        )
        ogg = await (wav_to_ogg(path=media.path) if media.path is not None else wav_to_ogg(media.data))
        if ogg:
            media.close()
            return Media(ogg, "audio/ogg", "voice.ogg"), voice_meta
        return media, voice_meta

    def _note_failed_voice(self, message_id: str, reason: str) -> None:
        if reason in ("voice_cancelled", "media_cancelled"):
            self._failed_voice_msgs.pop(message_id, None)
            return
        self._failed_voice_msgs[message_id] = reason
        while len(self._failed_voice_msgs) > 500:
            self._failed_voice_msgs.pop(next(iter(self._failed_voice_msgs)))

    @staticmethod
    def _saved_voice_transcript(msg: dict) -> str:
        tr = msg.get("transcript")
        if not isinstance(tr, dict):
            return ""
        if str(tr.get("status") or "").strip().lower() != "done":
            return ""
        return str(tr.get("text") or "").strip()

    def _voice_stt_buttons(self) -> list:
        return [[Button.inline("📝 转文字", b"vtt:run")]]

    async def _edit_voice_buttons(self, chat_id: int, msg_id: int, buttons) -> None:
        try:
            await self.bot.edit_message(chat_id, msg_id, None, buttons=buttons)
        except errors.MessageNotModifiedError:
            pass
        except Exception as e:
            log.debug("Could not update voice transcribe buttons %s/%s: %s", chat_id, msg_id, e)

    async def _edit_voice_caption(self, chat_id: int, msg_id: int, caption_html: str, *, buttons=None):
        if hasattr(self.bot, "edit_caption"):
            return await self.bot.edit_caption(chat_id, msg_id, caption_html, parse_mode="html", buttons=buttons)
        return await self.bot.edit_message(chat_id, msg_id, caption_html, parse_mode="html", buttons=buttons)

    async def _send_voice_transcript_reply(self, chat_id: int, msg_id: int, transcript: str) -> list:
        reply_html = f"📝 <b>语音转文字：</b>\n{_esc(transcript)}"
        sent: list = []
        for part in _chunks(reply_html):
            sent.append(await self.bot.send_message(
                chat_id, part, parse_mode="html", reply_to=msg_id, silent=True, link_preview=False,
            ))
        return sent

    async def _on_voice_transcribe_callback(self, event, action: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        if action == "busy":
            await event.answer("正在转写中，请稍候…")
            return
        chat_id = event.chat_id
        msg_id = _callback_msg_id(event)
        if chat_id is None or msg_id is None:
            await event.answer("无法定位该语音消息", alert=True)
            return
        key = (int(chat_id), int(msg_id))
        if key in self._transcribing_voices:
            await event.answer("正在转写中，请稍候…")
            return
        entry = self.store.wx_entry_for_tg(chat_id, msg_id, side="bot")
        if not entry:
            entry = self.store.wx_entry_for_tg(chat_id, msg_id, side="user")
        wx_msg_id: str | None = None
        if entry:
            wx_thread, wx_msg, wx_server = entry
            wx_msg_id = await self._resolve_wx_msg_id(chat_id, msg_id, wx_thread, wx_msg, wx_server)
        if not wx_msg_id:
            await event.answer("找不到该语音对应的微信消息，无法转文字", alert=True)
            return
        self._transcribing_voices.add(key)
        started = time.monotonic()
        busy_btn = [[Button.inline("⏳ 转写中…", b"vtt:busy")]]
        ready_btn = self._voice_stt_buttons()

        async def _notify(text: str | None = None, *, alert: bool = False, fallback_chat: bool = False) -> None:
            answered = True
            try:
                await event.answer(text, alert=alert)
            except Exception:
                answered = False
            if fallback_chat and text and (not answered or time.monotonic() - started >= 15.0):
                try:
                    notice = await self.bot.send_message(chat_id, text, reply_to=msg_id, silent=True)
                except Exception as e:
                    log.debug("Could not send voice stt fallback notice %s/%s: %s", chat_id, msg_id, e)
                else:
                    if notice is not None and getattr(notice, "id", None) is not None:
                        self._schedule_delete_notice(chat_id, notice.id, 8.0, label="voice stt notice")

        try:
            await self._edit_voice_buttons(chat_id, msg_id, busy_btn)
            try:
                res = await self.wx.transcribe_voice(wx_msg_id)
            except WeChatError as e:
                await self._edit_voice_buttons(chat_id, msg_id, ready_btn)
                if e.status == 404 and e.code in ("request_failed", "route_not_found"):
                    err_text = "当前 agent-wechat 版本不支持原生语音转文字，请升级至 v4.15.0 及以上"
                else:
                    err_text = MEDIA_REASONS.get(e.code, f"微信语音转文字失败（{e.code}）")
                await _notify(f"⚠️ {err_text}", alert=True, fallback_chat=True)
                return
            except httpx.TimeoutException:
                await self._edit_voice_buttons(chat_id, msg_id, ready_btn)
                await _notify("⚠️ 微信语音转文字超时，请稍后重试", alert=True, fallback_chat=True)
                return
            except Exception:
                log.exception("Unexpected error during voice transcription for %s/%s", chat_id, msg_id)
                await self._edit_voice_buttons(chat_id, msg_id, ready_btn)
                await _notify("⚠️ 语音转文字失败，请稍后重试", alert=True, fallback_chat=True)
                return

            status = str((res or {}).get("status") or "").strip().lower()
            transcript = str((res or {}).get("text") or "").strip()
            if status == "failed" or not transcript:
                await self._edit_voice_buttons(chat_id, msg_id, ready_btn)
                await _notify("未识别到有效语音内容")
                return

            msg = await event.get_message() if hasattr(event, "get_message") else None
            orig_plain = getattr(msg, "message", "") or ""
            orig_entities = getattr(msg, "entities", None)
            orig_html = tghtml.HTML.unparse(orig_plain, orig_entities).rstrip("\n") if orig_plain else ""
            transcript_block = f"<blockquote>📝 {_esc(transcript)}</blockquote>"
            candidate_html = f"{orig_html}\n{transcript_block}" if orig_html else transcript_block
            plain_candidate, _ = tghtml.HTML.parse(candidate_html)
            fits_caption = tghtml.utf16_len(plain_candidate) <= TG_VOICE_CAPTION_MAX
            next_buttons = self._msg_translate_buttons() if self._should_offer_translate_text(transcript) else None

            if fits_caption:
                try:
                    await self._edit_voice_caption(chat_id, msg_id, candidate_html, buttons=next_buttons)
                except errors.MessageNotModifiedError:
                    pass
                except errors.MediaCaptionTooLongError:
                    fits_caption = False
                except errors.BadRequestError as e:
                    log.info("Could not edit voice caption %s/%s (%s); falling back to reply", chat_id, msg_id, e)
                    fits_caption = False
            if not fits_caption:
                await self._edit_voice_buttons(chat_id, msg_id, next_buttons)
                await self._send_voice_transcript_reply(chat_id, msg_id, transcript)
            await _notify()
        finally:
            self._transcribing_voices.discard(key)

    @staticmethod
    def _saved_msg_translation(msg: dict) -> tuple[str, str]:
        tr = msg.get("translation")
        if not isinstance(tr, dict):
            return "", ""
        text = str(tr.get("text") or "").strip()
        if not text:
            return "", ""
        to = str(tr.get("to") or "").strip()
        return text, to

    def _msg_translate_buttons(self) -> list:
        return [[Button.inline("🌐 翻译", b"tr:run")]]

    @staticmethod
    def _should_offer_translate_text(text: str | None) -> bool:
        return is_non_chinese_translatable(text)

    @staticmethod
    def _format_translation_block(translated: str, to: str = "") -> str:
        label = format_translation_language_label(to) if (to and to != "zh_CN") else ""
        if label:
            return f"<blockquote>🌐 <b>{_esc(label)}</b>\n{_esc(translated)}</blockquote>"
        return f"<blockquote>🌐 {_esc(translated)}</blockquote>"

    async def _send_msg_translation_reply(self, chat_id: int, msg_id: int | None, translated: str, *, to: str = "") -> list:
        label = format_translation_language_label(to) if (to and to != "zh_CN") else ""
        prefix = f"🌐 <b>翻译（{_esc(label)}）：</b>\n" if label else "🌐 <b>翻译：</b>\n"
        reply_html = f"{prefix}{_esc(translated)}"
        sent: list = []
        kw: dict = {"parse_mode": "html", "silent": True, "link_preview": False}
        if msg_id is not None:
            kw["reply_to"] = msg_id
        for part in _chunks(reply_html):
            sent.append(await self.bot.send_message(chat_id, part, **kw))
        return sent

    async def _on_msg_translate_callback(self, event, action: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        if action == "busy":
            await event.answer("正在翻译中，请稍候…")
            return
        chat_id = event.chat_id
        msg_id = _callback_msg_id(event)
        if chat_id is None or msg_id is None:
            await event.answer("无法定位该消息", alert=True)
            return
        key = (int(chat_id), int(msg_id))
        if key in self._translating_msgs:
            await event.answer("正在翻译中，请稍候…")
            return
        entry = self.store.wx_entry_for_tg(chat_id, msg_id, side="bot")
        if not entry:
            entry = self.store.wx_entry_for_tg(chat_id, msg_id, side="user")
        wx_msg_id: str | None = None
        if entry:
            wx_thread, wx_msg, wx_server = entry
            wx_msg_id = await self._resolve_wx_msg_id(chat_id, msg_id, wx_thread, wx_msg, wx_server)
        if not wx_msg_id:
            await event.answer("找不到该消息对应的微信记录，无法翻译", alert=True)
            return
        self._translating_msgs.add(key)
        started = time.monotonic()
        busy_btn = [[Button.inline("⏳ 翻译中…", b"tr:busy")]]
        ready_btn = self._msg_translate_buttons()

        async def _notify(text: str | None = None, *, alert: bool = False, fallback_chat: bool = False) -> None:
            answered = True
            try:
                await event.answer(text, alert=alert)
            except Exception:
                answered = False
            if fallback_chat and text and (not answered or time.monotonic() - started >= 15.0):
                try:
                    notice = await self.bot.send_message(chat_id, text, reply_to=msg_id, silent=True)
                except Exception as e:
                    log.debug("Could not send translate fallback notice %s/%s: %s", chat_id, msg_id, e)
                else:
                    if notice is not None and getattr(notice, "id", None) is not None:
                        self._schedule_delete_notice(chat_id, notice.id, 8.0, label="translate notice")

        try:
            await self._edit_voice_buttons(chat_id, msg_id, busy_btn)
            try:
                res = await self.wx.translate_message(wx_msg_id, to="zh_CN")
            except WeChatError as e:
                if e.code == "translation_not_needed":
                    await self._edit_voice_buttons(chat_id, msg_id, None)
                    await _notify("该消息已是中文，无需翻译")
                    return
                await self._edit_voice_buttons(chat_id, msg_id, ready_btn)
                if e.status == 404 and e.code in ("request_failed", "route_not_found"):
                    err_text = "当前 agent-wechat 版本不支持原生消息翻译，请升级至 v4.15.0 及以上"
                else:
                    err_text = MEDIA_REASONS.get(e.code, f"微信消息翻译失败（{e.code}）")
                await _notify(f"⚠️ {err_text}", alert=True, fallback_chat=True)
                return
            except httpx.TimeoutException:
                await self._edit_voice_buttons(chat_id, msg_id, ready_btn)
                await _notify("⚠️ 微信消息翻译超时，请稍后重试", alert=True, fallback_chat=True)
                return
            except Exception:
                log.exception("Unexpected error during message translation for %s/%s", chat_id, msg_id)
                await self._edit_voice_buttons(chat_id, msg_id, ready_btn)
                await _notify("⚠️ 消息翻译失败，请稍后重试", alert=True, fallback_chat=True)
                return

            translated = str((res or {}).get("text") or "").strip()
            if not translated:
                await self._edit_voice_buttons(chat_id, msg_id, ready_btn)
                await _notify("未获取到有效译文")
                return

            msg = await event.get_message() if hasattr(event, "get_message") else None
            is_media_msg = bool(getattr(msg, "media", None) or getattr(msg, "voice", False))
            limit = TG_VOICE_CAPTION_MAX if is_media_msg else TG_TEXT_MAX
            orig_plain = getattr(msg, "message", "") or ""
            orig_entities = getattr(msg, "entities", None)
            orig_html = tghtml.HTML.unparse(orig_plain, orig_entities).rstrip("\n") if orig_plain else ""
            tr_block = self._format_translation_block(translated)
            candidate_html = f"{orig_html}\n{tr_block}" if orig_html else tr_block
            plain_candidate, _ = tghtml.HTML.parse(candidate_html)
            fits = (bool(orig_plain) or is_media_msg) and tghtml.utf16_len(plain_candidate) <= limit

            if fits:
                try:
                    if is_media_msg:
                        await self._edit_voice_caption(chat_id, msg_id, candidate_html, buttons=None)
                    else:
                        await self.bot.edit_message(
                            chat_id, msg_id, candidate_html, parse_mode="html", buttons=None, link_preview=False,
                        )
                except errors.MessageNotModifiedError:
                    pass
                except (errors.MediaCaptionTooLongError, errors.MessageTooLongError):
                    fits = False
                except errors.BadRequestError as e:
                    log.info("Could not edit translated message %s/%s (%s); falling back to reply", chat_id, msg_id, e)
                    fits = False
            if not fits:
                await self._edit_voice_buttons(chat_id, msg_id, None)
                await self._send_msg_translation_reply(chat_id, msg_id, translated)
            await _notify()
        finally:
            self._translating_msgs.discard(key)

    def _get_article_fetcher(self):
        if self.web_app is not None:
            return self.web_app.article_fetcher
        if self._xhs_fetcher is None:
            from . import article as articles

            self._xhs_fetcher = articles.ArticleFetcher(proxy=self.cfg.bridge.article_proxy)
        return self._xhs_fetcher

    async def _prepare_xhs_direct_media(self, url: str, dl_cap: int) -> dict | None:
        """Fetch a Xiaohongshu note and download its video or first 10 images for direct native Telegram delivery.

        Returns `None` on any block, timeout, oversize video, or download error so the caller seamlessly falls back
        to the existing Xiaohongshu link card.
        """
        from . import article as articles, xhs

        if not xhs.is_note_url(url):
            return None
        norm = xhs.normalize_url(url)
        art: articles.Article | None = None
        if self.web_app is not None:
            cached = self.web_app.article_cache.get(norm)
            if isinstance(cached, articles.Article) and cached.media_kind:
                art = cached
        if art is None:
            try:
                with articles.use_fetcher(self._get_article_fetcher()):
                    fetched = await articles.fetch_article(norm)
            except articles.ArticleError as e:
                log.info("Xiaohongshu direct extract skipped for %s ([%s] %s); falling back to card", url, e.code, e)
                return None
            except Exception as e:
                log.info("Xiaohongshu direct extract failed for %s (%s); falling back to card", url, e)
                return None
            if not isinstance(fetched, articles.Article):
                return None
            art = fetched
            if self.web_app is not None:
                self.web_app.article_cache.put(norm, art)
                try:
                    self.store.save_cached_article(norm, {
                        "url": art.url, "title": art.title, "account": art.account,
                        "author": art.author, "published": art.published, "cover": art.cover,
                        "description": art.description, "content": art.content,
                    })
                except Exception:
                    pass

        proxy = self.cfg.bridge.article_proxy
        if art.media_kind == "video" and art.video_urls:
            async with self._media_dl_slot():
                vid = await xhs.download_video(art.video_urls, dl_cap, proxy=proxy)
            if vid is None:
                log.info("Xiaohongshu video download failed or exceeded limit for %s; falling back to card", url)
                return None
            cov = await xhs.download_image(art.cover, proxy=proxy) if art.cover else None
            return {
                "kind": "video",
                "article": art,
                "orig_url": url,
                "media": vid,
                "cover": cov.data if cov is not None else None,
            }

        if art.media_kind == "images" and art.image_urls:
            img_cap = min(dl_cap, xhs.MAX_IMAGE_BYTES) if dl_cap > 0 else xhs.MAX_IMAGE_BYTES
            async with self._media_dl_slot():
                imgs = await xhs.download_images(
                    art.image_urls, limit=xhs.MAX_DIRECT_IMAGES, max_bytes=img_cap, proxy=proxy,
                )
            if not imgs:
                log.info("Xiaohongshu image download failed for %s; falling back to card", url)
                return None
            return {
                "kind": "images",
                "article": art,
                "orig_url": url,
                "images": imgs,
            }
        return None

    # --- sending to Telegram ----------------------------------------------
    async def forward_to_tg(self, chat: int, thread: dict, msg: dict) -> bool:
        outgoing = self._is_user_outgoing(msg)
        header = await self._msg_header(thread, msg)
        await self._warm_summary_names(msg)
        reply_to, prefix = await self._resolve_quote(chat, msg)

        media: Media | str | None = None
        voice_meta: tuple[int, bytes] | None = None
        voice_failed_reason = ""
        channels_video_err = ""
        channels_cover: bytes | None = None
        xhs_direct: dict | None = None
        parsed_hist = None
        history_url: str | None | object = _UNSET
        wx_dl_s = 0.0
        t = msg.get("type")
        is_sticker = is_sticker_message(msg)
        summary = msg.get("summary") if isinstance(msg.get("summary"), dict) else {}
        is_contact_card = summary.get("kind") == "contact_card"
        is_channels = t == APP and msg.get("appMessageType") == APP_CHANNELS
        dl_cap = self._wx_to_tg_max_media
        if t in (IMAGE, VIDEO, VOICE) or is_sticker or (t == APP and msg.get("appMessageType") in APP_FILE_TYPES):
            t_dl0 = time.monotonic()
            try:
                # Animated wxgf stickers keep their frames only in the original bytes (decoding needs ffmpeg).
                has_ffmpeg = stickers.find_ffmpeg() is not None
                raw_wxgf = is_sticker and has_ffmpeg
                eff_cap = self.max_media if is_sticker else dl_cap
                async with self._media_dl_slot():
                    media = await self.wx.download_media(
                        msg, eff_cap, raw_wxgf=raw_wxgf,
                        preview_only=((is_sticker or t == IMAGE) and not has_ffmpeg),
                    )
            except WeChatError as e:
                media = e.code
            wx_dl_s = time.monotonic() - t_dl0
            if isinstance(media, str):
                media = self._format_dl_too_big(media, dl_cap)
                log.info("Could not download the attachment of WeChat message %s (type %s): %s", msg["id"], t, media)
                if t == VOICE:
                    voice_failed_reason = media
            if isinstance(media, Media) and t == VOICE:
                media, voice_meta = await self._convert_voice_media(media)
        elif is_channels:
            t_dl0 = time.monotonic()
            try:
                async with self._media_dl_slot():
                    media = await self.wx.download_channels_video(msg, dl_cap)
            except WeChatError as e:
                media = e.code
            wx_dl_s = time.monotonic() - t_dl0
            if isinstance(media, str):
                channels_video_err = self._format_dl_too_big(media, dl_cap)
                log.info("Could not download Channels video of WeChat message %s: %s", msg["id"], channels_video_err)
                media = None
            channels_cover = await self.wx.download_link_thumbnail(msg)
            if media is None and channels_cover:
                media = _guess_image_media(channels_cover, "channels-cover")
                channels_cover = None
        elif (link_info := _msg_link(msg))[0]:
            link, link_app_type, is_native_link = link_info
            raw_link_url = _link_url(link)
            raw_low = raw_link_url.lower()
            if (
                self.cfg.bridge.xhs_direct_media
                and any(h in raw_low for h in ("xiaohongshu.com", "rednote.com", "xhslink.com", "xhslink.cn"))
            ):
                t_dl0 = time.monotonic()
                xhs_direct = await self._prepare_xhs_direct_media(raw_link_url, dl_cap)
                wx_dl_s = time.monotonic() - t_dl0
                if xhs_direct is not None and xhs_direct["kind"] == "video":
                    media = xhs_direct["media"]
                    channels_cover = xhs_direct["cover"]
            if xhs_direct is None and self.cfg.bridge.link_card_images:
                music = link.get("music") if isinstance(link.get("music"), dict) else None
                card_app_type = link_app_type or (music.get("subtype") if music else None)
                card_source = link.get("sourceName") or (music.get("appName") if music else None)
                card_desc = _music_summary_desc(link)
                thumb_bytes = await self.wx.download_link_thumbnail(msg) if is_native_link else None
                card_png = await asyncio.to_thread(
                    cards.render_link_card,
                    title=_normalize_wx_text(link.get("title")),
                    description=_normalize_wx_text(card_desc),
                    url=raw_link_url or link.get("url"),
                    source_name=_normalize_wx_text(card_source),
                    app_type=card_app_type,
                    thumbnail_bytes=thumb_bytes,
                )
                self._schedule_card_cache_clear()
                if card_png:
                    media = Media(card_png, "image/png", "link-card.png")
        elif is_contact_card:
            avatar_bytes: bytes | None = None
            if summary.get("avatarAvailable") is True:
                t_dl0 = time.monotonic()
                async with self._media_dl_slot():
                    avatar_bytes = await self.wx.card_avatar(msg["id"])
                wx_dl_s = time.monotonic() - t_dl0
            card_cid = str(
                summary.get("contactId") or (self._self_wxid if summary.get("isSelf") is True else "")
            ).strip()
            if not avatar_bytes and card_cid and not is_group_id(card_cid):
                avatar_bytes = await self._fetch_avatar_bytes(card_cid)
            if self.cfg.bridge.link_card_images:
                is_self_card = summary.get("isSelf") is True
                raw_nick = _normalize_wx_text(summary.get("nickname"))
                raw_alias = str(summary.get("alias") or "").strip()
                raw_user = str(summary.get("username") or "").strip()
                remark_val = ""
                if not is_self_card and card_cid:
                    r_cand = self._cached_display_name(msg.get("threadId") or "", card_cid).strip()
                    if r_cand and r_cand not in (
                        raw_nick, str(summary.get("nickname") or "").strip(), raw_alias, raw_user, card_cid, "我",
                    ):
                        remark_val = r_cand
                card_region = _normalize_wx_text(summary.get("region"))
                if card_cid and card_region:
                    self._remember_contact_region(card_cid, card_region)
                card_png = await asyncio.to_thread(
                    cards.render_contact_card,
                    card_kind=str(summary.get("cardKind") or ""),
                    nickname=raw_nick,
                    remark=remark_val,
                    alias=raw_alias,
                    username=raw_user,
                    region=card_region,
                    organization=_normalize_wx_text(summary.get("organization")),
                    cert_info=_normalize_wx_text(summary.get("certInfo")),
                    verified=summary.get("verified") is True,
                    is_self=is_self_card,
                    avatar_bytes=avatar_bytes,
                )
                self._schedule_card_cache_clear()
                if card_png:
                    media = Media(card_png, "image/png", "contact-card.png")
        elif (
            t == APP
            and msg.get("appMessageType") in (APP_FORWARDED, APP_BIG_XML)
            and self.cfg.bridge.link_card_images
        ):
            history_url = self._history_link(msg)
            if history_url:
                parsed_hist = self._parse_chat_history(msg)
                if not parsed_hist.unavailable:
                    card_png = await asyncio.to_thread(
                        cards.render_chat_history_card,
                        title=replace_wx_emojis(parsed_hist.title),
                        preview_lines=parsed_hist.preview_lines(max_items=4),
                        item_count=len(parsed_hist.items),
                    )
                    self._schedule_card_cache_clear()
                    if card_png:
                        media = Media(card_png, "image/png", "chat-history-card.png")
        elif is_red_packet_message(msg) and self.cfg.bridge.link_card_images:
            media = await self._render_red_packet_card_media(msg)
        elif is_transfer_message(msg) and self.cfg.bridge.link_card_images:
            media = await self._render_transfer_card_media(msg)

        if t == SYSMSG:
            silent = True
        elif is_pat_message(msg):
            # Pats never count as unread in WeChat; stay silent unless another user explicitly patted us.
            silent = outgoing or summary.get("targetsSelf") is not True
        elif is_call_record_message(msg):
            # agent-wechat v4.4.0 (#1160): only missed incoming calls count as unread.
            if outgoing:
                silent = self.cfg.bridge.outgoing_silent
            else:
                outcome = str(summary.get("outcome") or "").strip() if isinstance(summary, dict) else ""
                silent = bool(outcome) and outcome not in _MISSED_CALL_OUTCOMES
        else:
            silent = outgoing and self.cfg.bridge.outgoing_silent
        xhs_imgs_size = (
            sum(m.size for m in xhs_direct.get("images", ()))
            if xhs_direct and xhs_direct.get("kind") == "images" else 0
        )
        media_size = media.size if isinstance(media, Media) else xhs_imgs_size
        media_name = media.filename if isinstance(media, Media) else ("xhs-album" if xhs_imgs_size else "")
        heavy_media = (
            (isinstance(media, Media) and (media.path is not None or media_size >= TRIM_MEDIA_BYTES))
            or xhs_imgs_size >= TRIM_MEDIA_BYTES
        )
        should_trim = heavy_media or (isinstance(media, Media) and is_sticker)
        t_tg0 = time.monotonic()
        sent_as_user = False
        try:
            if (
                outgoing
                and is_red_packet_message(msg)
                and isinstance(media, Media)
                and media.filename == "red-packet-card.png"
                and not self.bot_only
            ):
                sent_as_user, sent = await self._send_outgoing_red_packet_card_as_user(
                    chat, thread, prefix, msg, media, reply_to, silent,
                )
            elif (
                outgoing
                and is_transfer_message(msg)
                and isinstance(media, Media)
                and media.filename == "transfer-card.png"
                and not self.bot_only
            ):
                sent_as_user, sent = await self._send_outgoing_transfer_card_as_user(
                    chat, thread, prefix, msg, media, reply_to, silent,
                )
            elif (
                outgoing
                and is_call_record_message(msg)
                and not is_group_id(thread["id"])
                and not self.bot_only
            ):
                sent_as_user, sent = await self._send_outgoing_call_record_as_user(
                    chat, thread, prefix, msg, reply_to, silent,
                )
            else:
                sent = []
            if not sent_as_user:
                if heavy_media:
                    async with self._media_ul_slot():
                        sent = await self._send_tg(
                            chat, thread, header, prefix, msg, media, reply_to, silent,
                            channels_video_err=channels_video_err,
                            channels_cover=channels_cover,
                            xhs_direct=xhs_direct,
                            voice_meta=voice_meta,
                            parsed_hist=parsed_hist,
                            history_url=history_url,
                        )
                else:
                    sent = await self._send_tg(
                        chat, thread, header, prefix, msg, media, reply_to, silent,
                        channels_video_err=channels_video_err,
                        channels_cover=channels_cover,
                        xhs_direct=xhs_direct,
                        voice_meta=voice_meta,
                        parsed_hist=parsed_hist,
                        history_url=history_url,
                    )
        finally:
            if isinstance(media, Media):
                media.close()  # large downloads were streamed to a temp file
            if xhs_direct and xhs_direct.get("kind") == "images":
                for im in xhs_direct.get("images") or ():
                    im.close()
            media = None
            xhs_direct = None
            if should_trim:
                self._trim_idle_memory()
        tg_send_s = time.monotonic() - t_tg0
        if media_size >= tgtransfer.LOG_MEDIA_MIN_BYTES:
            log.info(
                "WeChat -> Telegram media %s (%s): total=%.2fs (wx_dl=%.2fs %s, tg_send=%.2fs)",
                media_name, tgtransfer.format_mib(media_size), wx_dl_s + tg_send_s,
                wx_dl_s, tgtransfer.format_rate(media_size, wx_dl_s), tg_send_s,
            )
        self._record_bridged_tg_msgs(
            chat, sent, msg["threadId"], msg["id"], msg.get("serverId"), sent_as_user=sent_as_user,
        )
        if t == VOICE:
            if voice_failed_reason and sent:
                self._note_failed_voice(msg["id"], voice_failed_reason)
            else:
                self._failed_voice_msgs.pop(msg["id"], None)
        if sent:
            self.forwarded += 1
        return bool(sent)

    def _record_bridged_tg_msgs(
        self,
        chat_id: int,
        sent: list,
        thread_id: str,
        wx_msg: str | None,
        wx_server: str | None,
        *,
        sent_as_user: bool = False,
        pair: bool = True,
    ) -> None:
        """Persist msgmap + native-forward index + user/bot pairing for Telegram messages in one transaction."""
        if not sent:
            return
        with self.store._tx():
            for m in sent:
                if sent_as_user:
                    self.store.map_message(chat_id, "user", m.id, thread_id, wx_msg, wx_server)
                    self._index_tg_fwd_msg(
                        chat_id, "user", m, thread_id, wx_msg, wx_server, sender_kind="user",
                    )
                else:
                    self.store.map_message(chat_id, "bot", m.id, thread_id, wx_msg, wx_server)
                    if chat_id < -1000000000000:
                        self.store.map_message(chat_id, "user", m.id, thread_id, wx_msg, wx_server)
                    self._index_tg_fwd_msg(
                        chat_id, "bot", m, thread_id, wx_msg, wx_server, sender_kind="bot",
                    )
                    if pair and not self.bot_only:
                        self._pair(chat_id, _fingerprint(m), bot=(thread_id, wx_msg, wx_server))

    def _schedule_card_cache_clear(self) -> None:
        if self._card_cache_handle is not None:
            self._card_cache_handle.cancel()
            self._card_cache_handle = None
        if self._card_cache_idle_seconds <= 0:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def _clear() -> None:
            self._card_cache_handle = None
            cards.clear_caches()
            self._trim_idle_memory(min_interval=0.0)

        self._card_cache_handle = loop.call_later(self._card_cache_idle_seconds, _clear)

    def _sweep_unpaired(self, now: float | None = None, *, max_age: float = 300.0) -> int:
        """Sweep stale fingerprints across all chats in every pairing queue and drop empty keys."""
        if now is None:
            now = time.monotonic()
        self._last_unpaired_sweep = now
        removed = 0
        for mapping in (
            self.unpaired_bot,
            self.unpaired_user,
            self._unpaired_tg_user,
            self._unpaired_tg_bot,
        ):
            for chat_id in list(mapping):
                q = mapping.get(chat_id)
                if not q:
                    mapping.pop(chat_id, None)
                    continue
                before = len(q)
                kept = [e for e in q if now - e[2] < max_age][-50:]
                removed += before - len(kept)
                if kept:
                    q[:] = kept
                else:
                    mapping.pop(chat_id, None)
        return removed

    def _trim_idle_memory(self, *, min_interval: float = 15.0) -> None:
        """Sweep expired TTL caches, shrink SQLite page caches, and schedule allocator trim."""
        now = time.monotonic()
        self._sweep_unpaired(now)
        for uid in [k for k, (_, _, ts) in self._contact_name_cache.items() if now - ts >= CONTACT_NAME_TTL]:
            self._contact_name_cache.pop(uid, None)
        for key in [k for k, (_, ts) in self._sent_card_echoes.items() if now - ts > 60.0]:
            self._sent_card_echoes.pop(key, None)
        for key in [k for k, exp in self._self_sent_user_msgs.items() if exp <= now]:
            self._self_sent_user_msgs.pop(key, None)
        self.store.shrink_memory()
        _shrink_tg_session(self.user)
        _shrink_tg_session(self.bot)
        schedule_trim_memory(min_interval=min_interval)

    # --- pairing the two views of a bridged message ----------------------
    async def on_user_sees_bot_message(self, event) -> None:
        """Your account received a message the bot posted; it has a different id there."""
        m = event.message
        snap = (
            _extract_tg_msg_date(m),
            _extract_tg_media_uid(m),
            _normalize_fwd_text_hash(getattr(m, "message", None)),
        )
        self._pair(event.chat_id, _fingerprint(m), user=m.id, user_fwd=snap)

    def _pair(
        self,
        chat: int,
        fp: tuple,
        bot: tuple | None = None,
        user: int | None = None,
        *,
        user_fwd: tuple[int, str, str] | None = None,
    ) -> None:
        now = time.monotonic()
        if now - self._last_unpaired_sweep >= 60.0:
            self._sweep_unpaired(now)
        mine, other = (self.unpaired_bot, self.unpaired_user) if bot else (self.unpaired_user, self.unpaired_bot)
        for d in (mine, other):
            if q := d.get(chat):
                q[:] = [e for e in q if now - e[2] < 300][-50:]
                if not q:
                    d.pop(chat, None)
        oq = other.get(chat)
        if oq:
            for i, (ofp, payload, _) in enumerate(oq):
                if ofp == fp:
                    del oq[i]
                    if not oq:
                        other.pop(chat, None)
                    if bot:
                        user_id, fwd_snap = payload if isinstance(payload, tuple) else (payload, None)
                        wx = bot
                    else:
                        user_id, fwd_snap = user, user_fwd
                        wx = payload
                    with self.store._tx():
                        self.store.map_message(chat, "user", user_id, *wx)
                        if fwd_snap is not None:
                            u_date, u_media, u_text = fwd_snap
                            if u_date > 0 and (u_media or u_text):
                                self.store.index_tg_forward(
                                    chat, "user", int(user_id),
                                    tg_date=u_date,
                                    sender_kind="bot",
                                    media_uid=u_media,
                                    text_hash=u_text,
                                    wx_thread=wx[0],
                                    wx_msg=wx[1],
                                    wx_server=wx[2],
                                )
                    return
        entry_payload = bot if bot else ((user, user_fwd) if user_fwd is not None else user)
        mine[chat].append((fp, entry_payload, now))

    async def on_bot_sees_user_message(self, event) -> None:
        """The bot received a message you posted in a group; record its bot-side id for replies."""
        self._pair_tg_user_msg(event.chat_id, _tg_msg_fingerprint(event.message), bot_id=event.message.id)

    def _record_user_bot_pair(self, chat_id: int, user_id: int, bot_id: int) -> None:
        key = (chat_id, user_id)
        if len(self._user_to_bot_msg) >= 2000:
            for k in list(self._user_to_bot_msg)[:1000]:
                self._user_to_bot_msg.pop(k, None)
        self._user_to_bot_msg[key] = bot_id
        # If this user message was recorded before the bot update arrived, persist its bot-side id too.
        if self.store.wx_for_tg(chat_id, bot_id, side="bot") is None:
            if entry := self.store.wx_entry_for_tg(chat_id, user_id, side="user"):
                self.store.map_message(chat_id, "bot", bot_id, *entry)
        if ev := self._bot_pair_events.get(key):
            ev.set()

    def _pair_tg_user_msg(self, chat_id: int, fp: tuple, *, user_id: int | None = None,
                          bot_id: int | None = None) -> None:
        if chat_id < -1000000000000:
            return
        now = time.monotonic()
        if now - self._last_unpaired_sweep >= 60.0:
            self._sweep_unpaired(now)
        mine, other = (self._unpaired_tg_user, self._unpaired_tg_bot) if user_id is not None else (
            self._unpaired_tg_bot, self._unpaired_tg_user)
        for d in (mine, other):
            if q := d.get(chat_id):
                q[:] = [e for e in q if now - e[2] < 300][-50:]
                if not q:
                    d.pop(chat_id, None)
        oq = other.get(chat_id)
        if oq:
            for i, (ofp, payload, _) in enumerate(oq):
                if ofp == fp:
                    del oq[i]
                    if not oq:
                        other.pop(chat_id, None)
                    uid, bid = (user_id, payload) if user_id is not None else (payload, bot_id)
                    self._record_user_bot_pair(chat_id, uid, bid)
                    return
        mine[chat_id].append((fp, user_id if user_id is not None else bot_id, now))

    async def _bot_reply_id(self, chat_id: int, user_msg_id: int | None, *, wait: bool = True) -> int | None:
        if user_msg_id is None:
            return None
        if self.bot_only or chat_id < -1000000000000:
            return user_msg_id
        key = (chat_id, user_msg_id)
        if (bid := self._user_to_bot_msg.get(key)) is not None:
            return bid
        if not wait or self._bot_pair_wait <= 0:
            return None
        ev = self._bot_pair_events.setdefault(key, asyncio.Event())
        try:
            await asyncio.wait_for(ev.wait(), timeout=self._bot_pair_wait)
        except asyncio.TimeoutError:
            pass
        finally:
            self._bot_pair_events.pop(key, None)
        return self._user_to_bot_msg.get(key)

    async def _build_mtproto_video_media(
        self,
        chat_id: int,
        file_obj,
        *,
        filename: str,
        mime_type: str,
        video_attrs: list,
        thumb_bytes: bytes | None,
        cover_bytes: bytes,
    ) -> types.InputMediaUploadedDocument | None:
        """Build an MTProto video document with HD `video_cover` (`InputPhoto`) for real `TelegramClient`."""
        if not isinstance(self.bot, TelegramClient):
            return None
        try:
            peer = await self.bot.get_input_entity(chat_id)
            cov_up = await self.bot.upload_file(cover_bytes, file_name="cover.jpg")
            up_res = await self.bot(
                functions.messages.UploadMediaRequest(
                    peer=peer,
                    media=types.InputMediaUploadedPhoto(file=cov_up),
                )
            )
            photo = getattr(up_res, "photo", None)
            if not isinstance(photo, types.Photo):
                return None
            input_cover = types.InputPhoto(
                id=photo.id, access_hash=photo.access_hash, file_reference=photo.file_reference,
            )
            if isinstance(file_obj, (types.InputFile, types.InputFileBig)):
                vid_up = file_obj
            else:
                vid_up = await self.bot.upload_file(file_obj, file_name=filename)
            thumb_up = (
                await self.bot.upload_file(thumb_bytes, file_name="thumb.jpg")
                if thumb_bytes else None
            )
            attrs = list(video_attrs)
            if not any(isinstance(a, types.DocumentAttributeFilename) for a in attrs):
                attrs.append(types.DocumentAttributeFilename(file_name=filename or "video.mp4"))
            return types.InputMediaUploadedDocument(
                file=vid_up,
                mime_type=mime_type or "video/mp4",
                attributes=attrs,
                thumb=thumb_up,
                nosound_video=True,
                video_cover=input_cover,
            )
        except Exception as e:
            log.info("Could not attach MTProto video_cover (%s); falling back to standard video thumb", e)
            return None

    async def _send_tg(self, chat, thread, header, prefix, msg, media, reply_to, silent,
                       *, channels_video_err: str = "",
                       channels_cover: bytes | None = None,
                       xhs_direct: dict | None = None,
                       voice_meta: tuple[int, bytes] | None = None,
                       parsed_hist=None,
                       history_url: str | None | object = _UNSET) -> list:
        async def go(chat_id: int) -> list:
            out = []
            extra_media: list[Media] = []
            try:
                # Topics mode: anything that is not a reply goes to the thread's topic.
                top = self._topic_for(chat_id, thread["id"])
                reply = reply_to if reply_to is not None else top
                t = msg.get("type")
                is_sticker = is_sticker_message(msg)
                summary = msg.get("summary") if isinstance(msg.get("summary"), dict) else {}
                is_contact_card = summary.get("kind") == "contact_card"
                card_buttons = await self._contact_card_buttons(msg) if is_contact_card else None
                is_group_note = is_group_note_message(msg)
                gn_buttons = self._group_note_buttons(msg) if is_group_note else None
                is_transfer = is_transfer_message(msg)
                tx_buttons = await self._transfer_buttons(msg) if is_transfer else None
                is_red_packet = is_ordinary_red_packet(msg)
                rp_buttons = await self._red_packet_buttons(msg) if is_red_packet else None
                is_channels = t == APP and msg.get("appMessageType") == APP_CHANNELS
                is_chat_history = t == APP and msg.get("appMessageType") in (APP_FORWARDED, APP_BIG_XML)
                hist_url = (
                    (self._history_link(msg) if history_url is _UNSET else history_url)
                    if is_chat_history else None
                )
                hist_parsed = (
                    (parsed_hist if parsed_hist is not None else self._parse_chat_history(msg))
                    if is_chat_history else None
                )
                hist_buttons = self._history_buttons(msg, hist_parsed, url=hist_url) if is_chat_history else None
                link, link_app_type, _ = _msg_link(msg)
                is_link = link is not None
                link_note = f"{_fmt_wx_text(link['note'])}\n" if (link and link.get("note")) else ""
                send_media = media
                channels_err_note = (
                    f"\n<i>（视频无法获取：{_esc(MEDIA_REASONS.get(channels_video_err, channels_video_err))}）</i>"
                    if is_channels and channels_video_err else ""
                )
                is_xhs_video = xhs_direct is not None and xhs_direct.get("kind") == "video"
                is_xhs_images = xhs_direct is not None and xhs_direct.get("kind") == "images"
                xhs_buttons = (
                    [[Button.url("🔗 原链接", xhs_direct["orig_url"])]]
                    if (xhs_direct and xhs_direct.get("orig_url")) else None
                )
                if is_xhs_images:
                    xhs_art = xhs_direct["article"]
                    xhs_imgs = xhs_direct["images"]
                    xhs_orig = xhs_direct["orig_url"]
                    is_album = len(xhs_imgs) >= 2
                    xhs_cap = (
                        header + prefix + link_note
                        + format_xhs_caption(
                            account=xhs_art.account,
                            title=xhs_art.title,
                            has_explicit_title=xhs_art.has_explicit_title,
                            description=xhs_art.description,
                            orig_url=xhs_orig,
                            is_album=is_album,
                            sent_images=len(xhs_imgs),
                            total_images=len(xhs_art.image_urls),
                        )
                    )
                    xhs_parts = _chunks(xhs_cap, TG_CAPTION_LIMIT, rest_size=TG_TEXT_LIMIT) if xhs_cap else [""]
                    sent_xhs: list = []
                    try:
                        if is_album:
                            res_album = await self.bot.send_file(
                                chat_id,
                                [im.tg_file() for im in xhs_imgs],
                                caption=xhs_parts[0] or None,
                                parse_mode="html",
                                reply_to=reply,
                                silent=silent,
                                force_document=False,
                            )
                            sent_xhs = list(res_album) if isinstance(res_album, list) else [res_album]
                        else:
                            one_btn = xhs_buttons if len(xhs_parts) == 1 else None
                            try:
                                res_one = await self.bot.send_file(
                                    chat_id,
                                    xhs_imgs[0].tg_file(),
                                    caption=xhs_parts[0] or None,
                                    parse_mode="html",
                                    reply_to=reply,
                                    silent=silent,
                                    force_document=False,
                                    buttons=one_btn,
                                )
                                sent_xhs = [res_one]
                            except errors.RPCError as e:
                                if _dead_chat(e) or _topic_gone(e) or is_transient_tg_error(e) or not one_btn:
                                    raise
                                link_tail = f'\n<a href="{_esc(xhs_orig)}">🔗 原链接</a>' if xhs_orig else ""
                                fb_parts = _chunks(
                                    (xhs_cap + link_tail).strip("\n"), TG_CAPTION_LIMIT, rest_size=TG_TEXT_LIMIT,
                                )
                                res_one = await self.bot.send_file(
                                    chat_id,
                                    xhs_imgs[0].tg_file(),
                                    caption=fb_parts[0] or None,
                                    parse_mode="html",
                                    reply_to=reply,
                                    silent=silent,
                                    force_document=False,
                                )
                                sent_xhs = [res_one]
                                xhs_parts = fb_parts
                                xhs_buttons = None
                    except BotApiFileTooBigError:
                        log.info("Xiaohongshu photo/album exceeded Bot API size limit; falling back to link")
                    except errors.RPCError as e:
                        if _dead_chat(e) or _topic_gone(e) or is_transient_tg_error(e):
                            raise
                        log.info("Telegram refused Xiaohongshu photo/album (%s); falling back to link", e)
                    if sent_xhs:
                        out.extend(sent_xhs)
                        cont_reply = getattr(sent_xhs[0], "id", None) or top
                        rest_xhs = xhs_parts[1:]
                        for idx, extra in enumerate(rest_xhs):
                            out.append(await self.bot.send_message(
                                chat_id, extra, parse_mode="html", reply_to=cont_reply,
                                silent=silent, link_preview=False,
                                buttons=(
                                    xhs_buttons
                                    if (not is_album and xhs_buttons and idx == len(rest_xhs) - 1) else None
                                ),
                            ))
                        return out
                    send_media = None

                is_rendered_contact_card = (
                    is_contact_card and isinstance(send_media, Media) and send_media.filename == "contact-card.png"
                )
                is_rendered_red_packet_card = (
                    is_red_packet_message(msg)
                    and isinstance(send_media, Media)
                    and send_media.filename == "red-packet-card.png"
                )
                is_rendered_transfer_card = (
                    is_transfer_message(msg)
                    and isinstance(send_media, Media)
                    and send_media.filename == "transfer-card.png"
                )
                if isinstance(send_media, Media) and not is_xhs_video and (
                    is_link
                    or is_chat_history
                    or is_rendered_contact_card
                    or is_rendered_red_packet_card
                    or is_rendered_transfer_card
                ):
                    f = send_media.tg_file()
                    card_tail = contact_card_caption_tail(summary) if is_rendered_contact_card else ""
                    extra_cap = link_note if is_link else card_tail
                    caption = (header + prefix + extra_cap).rstrip("\n")
                    cap_parts = _chunks(caption, TG_CAPTION_LIMIT, rest_size=TG_TEXT_LIMIT) if caption else [""]
                    buttons = (
                        self._card_buttons(link, link_app_type)
                        if is_link
                        else (
                            hist_buttons
                            if is_chat_history
                            else (
                                rp_buttons
                                if is_rendered_red_packet_card
                                else (tx_buttons if is_rendered_transfer_card else card_buttons)
                            )
                        )
                    )
                    kw = dict(caption=cap_parts[0] or None, parse_mode="html", reply_to=reply,
                              silent=silent, force_document=False, buttons=buttons)
                    first_card = None
                    cont_parts: list[str] = []
                    try:
                        first_card = await self.bot.send_file(chat_id, f, **kw)
                        cont_parts = cap_parts[1:]
                    except BotApiFileTooBigError:
                        log.info("Card photo exceeded Bot API size limit; falling back to text")
                    except errors.RPCError as e:
                        if _dead_chat(e) or _topic_gone(e) or is_transient_tg_error(e):
                            raise
                        if buttons:
                            if is_link:
                                url = _link_url(link)
                                src = cards.identify_link_source(link, link_app_type)
                                btn_label = src.button_label
                            elif is_chat_history:
                                url = hist_url or ""
                                btn_label = buttons[0][0].text if buttons and buttons[0] else "📜 查看聊天记录"
                            elif is_contact_card and buttons and buttons[0]:
                                b0 = buttons[0][0]
                                url = getattr(getattr(b0, "type", None), "url", None) or getattr(b0, "url", None) or ""
                                btn_label = getattr(b0, "text", "") or "💬 打开聊天"
                            else:
                                url = ""
                                btn_label = ""
                            link_line = f'<a href="{_esc(url)}"><b>{_esc(btn_label)}</b></a>' if url else ""
                            fallback_cap = f"{caption}\n{link_line}".strip("\n") if link_line else caption
                            fb_parts = _chunks(fallback_cap, TG_CAPTION_LIMIT, rest_size=TG_TEXT_LIMIT) if fallback_cap else [""]
                            f = send_media.tg_file()
                            kw["buttons"] = None
                            kw["caption"] = fb_parts[0] or None
                            try:
                                first_card = await self.bot.send_file(chat_id, f, **kw)
                                cont_parts = fb_parts[1:]
                            except errors.RPCError as e2:
                                if _dead_chat(e2) or _topic_gone(e2) or is_transient_tg_error(e2):
                                    raise
                                log.info("Telegram refused card photo (%s); falling back to text", e2)
                        else:
                            log.info("Telegram refused card photo (%s); falling back to text", e)
                    if first_card is not None:
                        out.append(first_card)
                        cont_reply = getattr(first_card, "id", None) or top
                        for extra in cont_parts:
                            out.append(await self.bot.send_message(
                                chat_id, extra, parse_mode="html", reply_to=cont_reply,
                                silent=silent, link_preview=False,
                            ))
                        return out
                    send_media = None

                sticker = None
                wxgf_still_err: str | None = None
                if is_sticker and isinstance(send_media, Media):
                    sticker_cache = getattr(self, "sticker_cache", None)
                    raw_sticker = await _read_media_bytes(send_media)
                    sticker = await stickers.run_in_media_executor(
                        functools.partial(stickers.from_wechat_sticker, cache=sticker_cache),
                        raw_sticker, send_media.mime,
                    )
                    if sticker is None and send_media.mime == "image/x-wxgf":
                        # The original wxgf could not be decoded: use agent-wechat's still preview instead.
                        still = await self._wxgf_still(msg)
                        if isinstance(still, Media) and still.mime != "image/x-wxgf":
                            extra_media.append(still)
                            send_media = still
                            still_bytes = await _read_media_bytes(send_media)
                            sticker = await stickers.run_in_media_executor(
                                functools.partial(stickers.from_wechat_sticker, cache=sticker_cache),
                                still_bytes, send_media.mime,
                            )
                        else:
                            if isinstance(still, Media):
                                still.close()
                                wxgf_still_err = "wxgf_decoder_unavailable"
                            else:
                                wxgf_still_err = still
                            if (
                                wxgf_still_err == "wxgf_decoder_unavailable"
                                and stickers.is_unsupported_wxgf(raw_sticker)
                            ):
                                wxgf_still_err = "wxgf_unsupported"
                            send_media = wxgf_still_err
                elif not is_sticker and isinstance(send_media, Media) and send_media.mime == "image/x-wxgf":
                    ffmpeg = stickers.find_ffmpeg()
                    if not ffmpeg:
                        send_media = "wxgf_decoder_unavailable"
                    else:
                        raw_wxgf = await _read_media_bytes(send_media)
                        stem = (
                            send_media.filename.rsplit(".", 1)[0]
                            if "." in send_media.filename
                            else send_media.filename
                        )

                        def _decode_wxgf_jpg(data: bytes = raw_wxgf, ff: str = ffmpeg) -> bytes:
                            im = stickers.wxgf_to_image(data, ff)
                            buf = io.BytesIO()
                            stickers.on_white(im).save(buf, "JPEG", quality=92)
                            return buf.getvalue()

                        try:
                            jpg_bytes = await stickers.run_in_media_executor(_decode_wxgf_jpg)
                            decoded = Media(jpg_bytes, "image/jpeg", f"{stem}.jpg")
                            extra_media.append(decoded)
                            send_media = decoded
                        except stickers.WxgfUnsupportedError:
                            log.info("Unsupported wxgf layout of WeChat message %s", msg["id"])
                            send_media = "wxgf_unsupported"
                        except Exception as e:
                            log.info("Could not decode wxgf media of WeChat message %s: %s", msg["id"], e)
                            send_media = "wxgf_decode_failed"
                    if is_contact_card and isinstance(send_media, str):
                        send_media = None
                if isinstance(send_media, Media):
                    is_video = (
                        t == VIDEO
                        or ((is_channels or is_xhs_video) and send_media.mime.startswith("video/"))
                    )
                    if is_xhs_video:
                        xhs_art = xhs_direct["article"]
                        caption = (
                            header + prefix + link_note
                            + format_xhs_caption(
                                account=xhs_art.account,
                                title=xhs_art.title,
                                has_explicit_title=xhs_art.has_explicit_title,
                                description=xhs_art.description,
                                orig_url=xhs_direct["orig_url"],
                                is_album=False,
                            )
                        )
                    else:
                        caption = (
                            header + prefix
                            + (self._body(msg, has_video=is_video)
                               if (t == APP and msg.get("appMessageType") not in (*APP_FILE_TYPES, APP_SHARED_STICKER)) or is_contact_card else "")
                            + channels_err_note
                        )
                    if is_sticker:
                        if sticker is not None:
                            sk_kind, sk_bytes, sk_meta = sticker
                            sf = io.BytesIO(sk_bytes)
                            if sk_kind == "static":
                                sf.name = "sticker.webp"
                                attrs = [
                                    types.DocumentAttributeSticker(alt="😊", stickerset=types.InputStickerSetEmpty()),
                                    types.DocumentAttributeImageSize(w=sk_meta["w"], h=sk_meta["h"]),
                                ]
                                sk_kwargs = dict(reply_to=reply, silent=silent, force_document=False,
                                                 mime_type="image/webp", attributes=attrs)
                            else:
                                sf.name = "sticker.webm"
                                attrs = [
                                    types.DocumentAttributeSticker(alt="😊", stickerset=types.InputStickerSetEmpty()),
                                    types.DocumentAttributeVideo(duration=sk_meta["duration"],
                                                                 w=sk_meta["w"], h=sk_meta["h"], nosound=True),
                                ]
                                sk_kwargs = dict(reply_to=reply, silent=silent, force_document=False,
                                                 mime_type="video/webm", nosound_video=True, attributes=attrs)
                            if caption:
                                cap_clean = caption.rstrip("\n")
                                for ci, cpart in enumerate(_chunks(cap_clean)):
                                    out.append(await self.bot.send_message(
                                        chat_id, cpart, parse_mode="html",
                                        reply_to=reply if ci == 0 else top, silent=silent, link_preview=False))
                                sk_kwargs["reply_to"] = top
                            try:
                                out.append(await self.bot.send_file(chat_id, sf, **sk_kwargs))
                                return out
                            except errors.RPCError as e:
                                if _dead_chat(e) or _topic_gone(e) or is_transient_tg_error(e):
                                    raise
                                log.info("Telegram refused sticker as-is (%s); falling back to original media", e)
                                if out:
                                    caption = ""
                                    reply = top
                        if send_media.mime == "image/x-wxgf":  # Telegram can't show wxgf itself
                            still = wxgf_still_err if wxgf_still_err is not None else await self._wxgf_still(msg)
                            if isinstance(still, Media) and still.mime == "image/x-wxgf":
                                still.close()
                                still = "wxgf_decoder_unavailable"
                            if not isinstance(still, Media):
                                text = ("" if out else header + prefix) + _media_failure_text(msg, still)
                                out.append(await self.bot.send_message(chat_id, text, parse_mode="html", reply_to=reply,
                                                                       silent=silent, link_preview=False))
                                return out
                            extra_media.append(still)
                            send_media = still
                    f = send_media.tg_file()
                    send_size = send_media.size
                    is_voice = t == VOICE and send_media.mime in ("audio/ogg", "audio/opus")
                    saved_voice_transcript = (
                        self._saved_voice_transcript(msg)
                        if (t == VOICE and send_media.mime.startswith("audio/")) else ""
                    )
                    saved_voice_tr_text, saved_voice_tr_to = (
                        self._saved_msg_translation(msg)
                        if (t == VOICE and saved_voice_transcript) else ("", "")
                    )
                    deferred_voice_transcript = ""
                    deferred_voice_translation: tuple[str, str] | None = None
                    if saved_voice_transcript:
                        transcript_block = f"<blockquote>📝 {_esc(saved_voice_transcript)}</blockquote>"
                        base_cap = caption.rstrip("\n")
                        cand_cap = f"{base_cap}\n{transcript_block}" if base_cap else transcript_block
                        plain_cand, _ = tghtml.HTML.parse(cand_cap)
                        if tghtml.utf16_len(plain_cand) <= TG_VOICE_CAPTION_MAX:
                            caption = cand_cap
                        else:
                            deferred_voice_transcript = saved_voice_transcript
                        if saved_voice_tr_text:
                            tr_block = self._format_translation_block(
                                saved_voice_tr_text,
                                saved_voice_tr_to if saved_voice_tr_to != "zh_CN" else "",
                            )
                            if not deferred_voice_transcript:
                                base_cap2 = caption.rstrip("\n")
                                cand_cap2 = f"{base_cap2}\n{tr_block}" if base_cap2 else tr_block
                                plain_cand2, _ = tghtml.HTML.parse(cand_cap2)
                                if tghtml.utf16_len(plain_cand2) <= TG_VOICE_CAPTION_MAX:
                                    caption = cand_cap2
                                else:
                                    deferred_voice_translation = (saved_voice_tr_text, saved_voice_tr_to)
                            else:
                                deferred_voice_translation = (saved_voice_tr_text, saved_voice_tr_to)
                    if t == VOICE and send_media.mime.startswith("audio/"):
                        if not saved_voice_transcript:
                            voice_buttons = self._voice_stt_buttons()
                        elif not saved_voice_tr_text and self._should_offer_translate_text(saved_voice_transcript):
                            voice_buttons = self._msg_translate_buttons()
                        else:
                            voice_buttons = None
                    else:
                        voice_buttons = None
                    is_video = (
                        t == VIDEO
                        or ((is_channels or is_xhs_video) and send_media.mime.startswith("video/"))
                    )
                    cap_parts = _chunks(caption, TG_CAPTION_LIMIT, rest_size=TG_TEXT_LIMIT) if caption else [""]
                    media_buttons = (
                        card_buttons if (is_contact_card and len(cap_parts) == 1 and card_buttons)
                        else (
                            xhs_buttons if (is_xhs_video and len(cap_parts) == 1 and xhs_buttons)
                            else (voice_buttons if (len(cap_parts) == 1 and voice_buttons) else None)
                        )
                    )
                    kwargs = dict(
                        caption=cap_parts[0] or None, parse_mode="html", reply_to=reply,
                        silent=silent, voice_note=is_voice, supports_streaming=is_video,
                        force_document=(t == APP and msg.get("appMessageType") in APP_FILE_TYPES) or (
                            t == VOICE and not send_media.mime.startswith("audio/")),
                        buttons=media_buttons,
                    )
                    if is_voice and voice_meta is not None:
                        vdur, vwave = voice_meta
                        kwargs["attributes"] = [
                            types.DocumentAttributeAudio(duration=vdur, voice=True, waveform=vwave)
                        ]
                    video_thumb_bytes: bytes | None = None
                    video_cover_bytes: bytes | None = None
                    if is_video:
                        if send_media.mime.startswith("video/"):
                            kwargs["mime_type"] = send_media.mime
                        kwargs["nosound_video"] = True
                        vmeta = await stickers.run_in_media_executor(
                            lambda: stickers.extract_video_meta_and_thumb(
                                send_media.data, send_media.filename, path=send_media.path,
                            )
                        )
                        cmeta = (
                            await stickers.run_in_media_executor(
                                lambda raw=channels_cover: stickers.prepare_video_cover_and_thumb(raw)
                            )
                            if ((is_channels or is_xhs_video) and channels_cover) else None
                        )
                        if vmeta is not None:
                            vw, vh, vdur, vthumb = vmeta
                            kwargs["attributes"] = [
                                types.DocumentAttributeVideo(
                                    duration=round(vdur, 2), w=vw, h=vh, supports_streaming=True
                                )
                            ]
                            video_thumb_bytes = vthumb
                        elif is_xhs_video and (xhs_direct["article"].video_size[0] > 0 or cmeta is not None):
                            xw, xh = xhs_direct["article"].video_size
                            if (xw <= 0 or xh <= 0) and cmeta is not None:
                                xw, xh = cmeta[0], cmeta[1]
                            kwargs["attributes"] = [
                                types.DocumentAttributeVideo(
                                    duration=0.0, w=xw, h=xh, supports_streaming=True
                                )
                            ]
                        elif cmeta is not None:
                            cw, ch, _, _ = cmeta
                            link_dur = extract_channels_meta(msg).get("durationSeconds") or 0
                            kwargs["attributes"] = [
                                types.DocumentAttributeVideo(
                                    duration=float(link_dur), w=cw, h=ch, supports_streaming=True
                                )
                            ]
                        if cmeta is not None:
                            _, _, official_thumb, official_cover = cmeta
                            video_thumb_bytes = official_thumb
                            video_cover_bytes = official_cover
                        if video_thumb_bytes:
                            tf = io.BytesIO(video_thumb_bytes)
                            tf.name = "thumb.jpg"
                            kwargs["thumb"] = tf
                        if video_cover_bytes and not isinstance(self.bot, TelegramClient):
                            cf = io.BytesIO(video_cover_bytes)
                            cf.name = "cover.jpg"
                            kwargs["cover"] = cf
                    uploaded_handle = None
                    upload_workers = 0
                    t_up0 = time.monotonic()
                    as_photo = not kwargs["force_document"] and utils.is_image(f)
                    if send_media.path is not None and not as_photo:
                        uploaded_handle, upload_workers = await tgtransfer.upload_file_parallel(
                            self.bot,
                            send_media.path,
                            send_media.filename,
                            send_size,
                            max_workers=self.cfg.bridge.tg_transfer_workers,
                        )
                        if uploaded_handle is not None:
                            f = uploaded_handle
                            if send_media.mime and send_media.mime != "application/octet-stream":
                                kwargs.setdefault("mime_type", send_media.mime)
                    send_file_obj = f
                    send_kwargs = kwargs
                    used_mtproto_cover = False
                    if is_video and video_cover_bytes and isinstance(self.bot, TelegramClient):
                        mt_media = await self._build_mtproto_video_media(
                            chat_id,
                            f,
                            filename=send_media.filename,
                            mime_type=kwargs.get("mime_type") or send_media.mime or "video/mp4",
                            video_attrs=kwargs.get("attributes") or [],
                            thumb_bytes=video_thumb_bytes,
                            cover_bytes=video_cover_bytes,
                        )
                        if mt_media is not None:
                            send_file_obj = mt_media
                            send_kwargs = {
                                k: v for k, v in kwargs.items()
                                if k not in ("attributes", "thumb", "mime_type", "nosound_video", "supports_streaming", "force_document")
                            }
                            used_mtproto_cover = True
                        elif uploaded_handle is None:
                            f = send_media.tg_file()
                            send_file_obj = f
                    first_media = None
                    try:
                        first_media = await self.bot.send_file(chat_id, send_file_obj, **send_kwargs)
                    except BotApiFileTooBigError:
                        if is_contact_card or is_xhs_video:
                            send_media = None
                        else:
                            send_media = (
                                f"超过 Telegram Bot API 上传大小限制"
                                f"（配置 TG_API_ID 和 TG_API_HASH 可提升至 {self.cfg.bridge.max_media_mb} MB）"
                            )
                    except errors.RPCError as e:
                        if _dead_chat(e) or _topic_gone(e) or is_transient_tg_error(e) or kwargs["force_document"]:
                            raise
                        if used_mtproto_cover:
                            log.info("Telegram refused MTProto video_cover (%s); retrying with standard thumb", e)
                            f_plain = uploaded_handle if uploaded_handle is not None else send_media.tg_file()
                            if video_thumb_bytes:
                                tf_retry = io.BytesIO(video_thumb_bytes)
                                tf_retry.name = "thumb.jpg"
                                kwargs["thumb"] = tf_retry
                            try:
                                first_media = await self.bot.send_file(chat_id, f_plain, **kwargs)
                            except errors.RPCError as e_plain:
                                if _dead_chat(e_plain) or _topic_gone(e_plain) or is_transient_tg_error(e_plain):
                                    raise
                                e = e_plain
                        if first_media is not None:
                            pass
                        elif is_contact_card or is_xhs_video:
                            log.info("Telegram refused %s media (%s); falling back to link/text",
                                     "Xiaohongshu video" if is_xhs_video else "contact card avatar", e)
                            send_media = None
                        else:
                            # e.g. a photo too large/odd-sized for Telegram's photo type: send it as a file instead
                            log.info("Telegram refused media as-is (%s); sending as a file", e)
                            f = uploaded_handle if uploaded_handle is not None else send_media.tg_file()
                            kwargs.update(
                                force_document=True, voice_note=False, supports_streaming=False, nosound_video=None,
                            )
                            kwargs.pop("attributes", None)
                            kwargs.pop("thumb", None)
                            kwargs.pop("cover", None)
                            try:
                                first_media = await self.bot.send_file(chat_id, f, **kwargs)
                            except BotApiFileTooBigError:
                                send_media = (
                                    f"超过 Telegram Bot API 上传大小限制"
                                    f"（配置 TG_API_ID 和 TG_API_HASH 可提升至 {self.cfg.bridge.max_media_mb} MB）"
                                )
                    if first_media is not None:
                        out.append(first_media)
                        cont_reply = getattr(first_media, "id", None) or top
                        if deferred_voice_transcript and getattr(first_media, "id", None) is not None:
                            out.extend(await self._send_voice_transcript_reply(
                                chat_id, first_media.id, deferred_voice_transcript,
                            ))
                        if deferred_voice_translation and getattr(first_media, "id", None) is not None:
                            out.extend(await self._send_msg_translation_reply(
                                chat_id, first_media.id, deferred_voice_translation[0],
                                to=deferred_voice_translation[1] if deferred_voice_translation[1] != "zh_CN" else "",
                            ))
                        rest_caps = cap_parts[1:]
                        for idx, extra in enumerate(rest_caps):
                            extra_btns = (
                                card_buttons if (is_contact_card and idx == len(rest_caps) - 1)
                                else (xhs_buttons if (is_xhs_video and xhs_buttons and idx == len(rest_caps) - 1) else None)
                            )
                            out.append(await self.bot.send_message(
                                chat_id, extra, parse_mode="html", reply_to=cont_reply,
                                silent=silent, link_preview=False,
                                buttons=extra_btns,
                            ))
                        if send_size >= tgtransfer.LOG_MEDIA_MIN_BYTES:
                            t_up = time.monotonic() - t_up0
                            mode = f"{upload_workers}x512KiB" if upload_workers else "stock"
                            log.info(
                                "Telegram media upload %s (%s, %s): %.2fs (%s)",
                                send_media.filename, tgtransfer.format_mib(send_size), mode,
                                t_up, tgtransfer.format_rate(send_size, t_up),
                            )
                        return out
                if (
                    t == LOCATION
                    and not prefix
                    and (loc := msg.get("location"))
                    and loc.get("latitude") is not None
                    and loc.get("longitude") is not None
                ):
                    title, address = _location_venue(loc, msg.get("body") or "", _plain_sender(header))
                    venue = types.InputMediaVenue(
                        geo_point=types.InputGeoPoint(lat=loc["latitude"], long=loc["longitude"]),
                        title=title,
                        address=address,
                        provider="",
                        venue_id="",
                        venue_type="",
                    )
                    try:
                        out.append(await self.bot.send_file(chat_id, venue, reply_to=reply, silent=silent))
                        return out
                    except errors.RPCError as e:
                        if _dead_chat(e) or _topic_gone(e) or is_transient_tg_error(e):
                            raise
                        log.info("Telegram refused venue (%s); falling back to text + geo point", e)
                deferred_text_translation: tuple[str, str] | None = None
                has_translate_btn = False
                if isinstance(send_media, str):
                    text = header + prefix + _media_failure_text(msg, send_media)
                    buttons = None
                    parts = _chunks(text)
                elif is_link:
                    buttons = self._card_buttons(link, link_app_type)
                    text = header + prefix + link_note + _link_body(link, link_app_type, inline_url=not buttons)
                    parts = _chunks(text)
                elif is_chat_history and hist_parsed is not None:
                    buttons = hist_buttons
                    if buttons:
                        text = header + prefix + format_chat_history_compact(hist_parsed)
                        parts = _chunks(text)
                    else:
                        parts = format_chat_history_chunks(hist_parsed, header=header, prefix=prefix)
                else:
                    buttons = card_buttons or gn_buttons or tx_buttons or rp_buttons
                    text = header + prefix + self._body(msg) + channels_err_note
                    is_translatable_text = t == TEXT or (t == APP and msg.get("appMessageType") == APP_QUOTE)
                    if is_translatable_text and not buttons:
                        saved_tr_text, saved_tr_to = self._saved_msg_translation(msg)
                        if saved_tr_text:
                            tr_block = self._format_translation_block(
                                saved_tr_text, saved_tr_to if saved_tr_to != "zh_CN" else "",
                            )
                            cand_text = f"{text.rstrip(chr(10))}\n{tr_block}" if text else tr_block
                            plain_cand, _ = tghtml.HTML.parse(cand_text)
                            if tghtml.utf16_len(plain_cand) <= TG_TEXT_LIMIT:
                                text = cand_text
                            else:
                                deferred_text_translation = (saved_tr_text, saved_tr_to)
                        elif self._should_offer_translate_text(msg.get("body") or ""):
                            buttons = self._msg_translate_buttons()
                            has_translate_btn = True
                    parts = _chunks(text)
                parts = [p for p in parts if tghtml.has_renderable_text(p)]
                if not parts:
                    log.info(
                        "Skipped WeChat message %s (type=%s/%s): no renderable text",
                        msg.get("id"), t, msg.get("appMessageType"),
                    )
                    return out
                try:
                    for i, part in enumerate(parts):
                        out.append(await self.bot.send_message(
                            chat_id, part, parse_mode="html", silent=silent,
                            reply_to=reply if i == 0 else top,
                            buttons=buttons if i == len(parts) - 1 else None,
                            link_preview=False,
                        ))
                except errors.RPCError as e:
                    if _dead_chat(e) or _topic_gone(e) or is_transient_tg_error(e) or not ((is_link or is_contact_card or is_chat_history or is_group_note or is_transfer or is_red_packet or has_translate_btn) and buttons):
                        raise
                    out.clear()
                    if is_link:
                        fallback_parts = _chunks(header + prefix + link_note + _link_body(link, link_app_type, inline_url=True))
                    elif is_chat_history and hist_parsed is not None:
                        fallback_parts = format_chat_history_chunks(hist_parsed, header=header, prefix=prefix)
                    else:
                        fallback_parts = parts
                    fallback_parts = [p for p in fallback_parts if tghtml.has_renderable_text(p)]
                    for i, part in enumerate(fallback_parts):
                        out.append(await self.bot.send_message(
                            chat_id, part, parse_mode="html", silent=silent,
                            reply_to=reply if i == 0 else top,
                            link_preview=False,
                        ))
                if deferred_text_translation and out and getattr(out[-1], "id", None) is not None:
                    out.extend(await self._send_msg_translation_reply(
                        chat_id, out[-1].id, deferred_text_translation[0],
                        to=deferred_text_translation[1] if deferred_text_translation[1] != "zh_CN" else "",
                    ))
                if (
                    t == LOCATION
                    and (loc := msg.get("location"))
                    and loc.get("latitude") is not None
                    and loc.get("longitude") is not None
                ):
                    geo = types.InputMediaGeoPoint(types.InputGeoPoint(lat=loc["latitude"], long=loc["longitude"]))
                    out.append(await self.bot.send_file(chat_id, geo, silent=silent,
                                                        **({"reply_to": top} if top else {})))
                return out
            finally:
                for m in extra_media:
                    m.close()

        try:
            return await go(chat)
        except Exception as e:
            if not await self._drop_dead_dest(chat, thread, e):
                raise
            new_chat = await self.ensure_chat(thread)
            if not new_chat:
                if self._needs_manual_group_bind(thread):
                    await self._queue_pending_group_msg(thread, msg)
                return []
            reply_to = None  # the message it replied to went away with the old group/topic
            return await go(new_chat)

    async def on_wx_message_updated(self, data: dict, *, event_created_at: str | None = None) -> None:
        """Handle in-place message updates:
        - v4.0.0 `file_upload_completed`: an upload notice (49/74 or 49/131) became its real file (49/6 or 49/130)
          under the same messageId; deliver it as a newly arrived file.
        - v4.0.0 `file_upload_removed`: an upload notice was deleted because its file was already saved or recalled.
        - v4.4.0 (#1164) explicit `change` hints (all handled in place alongside unspecified updates):
          `payment_status_changed` (transfers & red packets), `voice_note_finished` (streaming voice finalization),
          and `chat_history_expanded` (49/40 -> 49/19 big XML expansion).
        """
        message_id = data.get("messageId")
        if not message_id:
            return
        change = data.get("change")
        if change == "file_upload_removed":
            tid = str(data.get("threadId") or "")
            if tid and tid in self._pending_group_msgs:
                await self._remove_pending_group_msg(tid, str(message_id))
            return
        if change == "file_upload_completed":
            origin = data.get("origin")
            if origin is None:
                origin = "live"
            if origin in ("live", "catchup") or data.get("direction") == "outgoing":
                try:
                    await self.on_wx_message(str(message_id), origin, event_created_at=event_created_at)
                except WeChatError as e:
                    if e.status == 404:
                        log.debug("Completed file upload message %s vanished before fetch: %s", message_id, e)
                        return
                    raise
            else:
                log.info(
                    "Skipped completed WeChat file %s in %s: origin %s",
                    message_id, data.get("threadId"), origin,
                )
            return
        try:
            msg = await self.wx.message(message_id)
        except WeChatError as e:
            log.debug("Could not fetch updated WeChat message %s: %s", message_id, e)
            return
        if msg.get("recall"):
            self._failed_voice_msgs.pop(message_id, None)
            return
        thread_id = msg.get("threadId") or data.get("threadId") or ""
        if thread_id and thread_id in self._pending_group_msgs:
            await self._refresh_pending_group_msg(thread_id, msg)
        t = msg.get("type")
        if t == VOICE:
            await self._on_wx_voice_updated(msg, data)
            return
        if t in (IMAGE, VIDEO, *CONTACT_CARD_TYPES) or is_sticker_message(msg) or (
            t == APP and msg.get("appMessageType") in (*APP_FILE_TYPES, APP_CHANNELS_CARD)
        ):
            return
        if not thread_id:
            return
        if self._is_user_outgoing(msg) and msg.get("serverId") and self.store.is_sent(thread_id, msg["serverId"]):
            return
        if is_red_packet_message(msg):
            rp_summary = msg.get("summary") if isinstance(msg.get("summary"), dict) else {}
            if str(rp_summary.get("status") or "").strip() in SETTLED_RED_PACKET_STATUSES:
                self._red_packet_uncertain.discard(str(message_id))
            await self._sync_bridged_red_packet_msg(str(message_id), msg, raise_transient=True)
            return
        if is_transfer_message(msg):
            await self._sync_bridged_transfer_msg(str(message_id), msg, raise_transient=True)
            return
        dest = self._dest_for_thread(thread_id)
        hit = self.store.tg_msgs_for_wx(thread_id, message_id, msg.get("serverId"), tg_chat=dest[0] if dest else None)
        if not hit:
            return
        chat_id, msg_ids = hit
        try:
            thread = await self.wx.thread(thread_id)
        except WeChatError:
            thread = {"id": thread_id, "kind": "group" if is_group_id(thread_id) else "direct"}
        header = await self._msg_header(thread, msg)
        await self._warm_summary_names(msg)
        reply_to, prefix = await self._resolve_quote(chat_id, msg)
        is_chat_history = t == APP and msg.get("appMessageType") in (APP_FORWARDED, APP_BIG_XML)
        if is_chat_history:
            parsed_hist = self._parse_chat_history(msg)
            history_url = self._history_link(msg)
            hist_buttons = self._history_buttons(msg, parsed_hist, url=history_url)
            if hist_buttons and not parsed_hist.unavailable and self.cfg.bridge.link_card_images:
                card_png = await asyncio.to_thread(
                    cards.render_chat_history_card,
                    title=replace_wx_emojis(parsed_hist.title),
                    preview_lines=parsed_hist.preview_lines(max_items=4),
                    item_count=len(parsed_hist.items),
                )
                self._schedule_card_cache_clear()
                if card_png:
                    card_media = Media(card_png, "image/png", "chat-history-card.png")
                    try:
                        sent_cards = await self._send_tg(
                            chat_id, thread, header, prefix, msg, card_media, reply_to, True,
                            parsed_hist=parsed_hist,
                            history_url=history_url,
                        )
                    finally:
                        card_media.close()
                    if sent_cards:
                        try:
                            await self.bot.delete_messages(chat_id, msg_ids)
                        except Exception as e:
                            log.info("Could not delete stale chat-history stub %s/%s: %s", chat_id, msg_ids, e)
                        else:
                            self.store.unmap_messages(chat_id, msg_ids)
                        self._record_bridged_tg_msgs(chat_id, sent_cards, thread_id, msg["id"], msg.get("serverId"))
                        return
            parts = (
                _chunks(header + prefix + format_chat_history_compact(parsed_hist))
                if hist_buttons
                else format_chat_history_chunks(parsed_hist, header=header, prefix=prefix)
            )
            edit_buttons = hist_buttons
            update_buttons = edit_buttons is not None
        else:
            parts = _chunks(header + prefix + self._body(msg))
            if is_group_note_message(msg):
                edit_buttons = self._group_note_buttons(msg)
                update_buttons = edit_buttons is not None
            else:
                edit_buttons = None
                update_buttons = False
        parts = [p for p in parts if tghtml.has_renderable_text(p)]
        if not parts:
            log.info(
                "Skipped Telegram update for WeChat message %s (type=%s/%s): no renderable text",
                message_id, msg.get("type"), msg.get("appMessageType"),
            )
            return
        for idx, (msg_id, part) in enumerate(zip(msg_ids, parts, strict=False)):
            is_last_existing = idx == min(len(msg_ids), len(parts)) - 1 and len(parts) <= len(msg_ids)
            kw_edit = {"parse_mode": "html", "link_preview": False}
            if update_buttons and is_last_existing:
                kw_edit["buttons"] = edit_buttons
            try:
                edited = await self.bot.edit_message(chat_id, msg_id, part, **kw_edit)
            except errors.MessageNotModifiedError:
                if update_buttons and is_last_existing:
                    try:
                        await self.bot.edit_message(chat_id, msg_id, None, buttons=edit_buttons)
                    except errors.MessageNotModifiedError:
                        pass
                    except Exception as e:
                        if is_transient_tg_error(e):
                            raise
                        log.debug("Could not update buttons on %s/%s: %s", chat_id, msg_id, e)
                continue
            except Exception as e:
                if is_transient_tg_error(e):
                    raise
                log.info("Could not update Telegram message %s/%s for WeChat %s: %s", chat_id, msg_id, message_id, e)
                return
            if edited is not None:
                self._index_tg_fwd_msg(
                    chat_id, "bot", edited, thread_id, msg["id"], msg.get("serverId"), sender_kind="bot",
                )
        extra_parts = parts[len(msg_ids):]
        for idx, extra in enumerate(extra_parts):
            try:
                sent = await self.bot.send_message(
                    chat_id, extra, parse_mode="html", reply_to=msg_ids[0], silent=True, link_preview=False,
                    buttons=edit_buttons if (edit_buttons is not None and idx == len(extra_parts) - 1) else None,
                )
            except Exception as e:
                if is_transient_tg_error(e):
                    raise
                log.info("Could not send overflow chunk for updated WeChat %s: %s", message_id, e)
                break
            self._record_bridged_tg_msgs(chat_id, [sent], thread_id, msg["id"], msg.get("serverId"), pair=False)

    async def _on_wx_voice_updated(self, msg: dict, data: dict) -> None:
        """Retry a voice message that failed on message.committed when agent-wechat later finalizes it."""
        message_id = msg["id"]
        prev_reason = self._failed_voice_msgs.get(message_id)
        if prev_reason is None:
            return
        thread_id = msg.get("threadId") or data.get("threadId") or ""
        if not thread_id:
            self._failed_voice_msgs.pop(message_id, None)
            return
        dest = self._dest_for_thread(thread_id)
        hit = self.store.tg_msgs_for_wx(thread_id, message_id, msg.get("serverId"), tg_chat=dest[0] if dest else None)
        if not hit:
            self._failed_voice_msgs.pop(message_id, None)
            return
        chat_id, msg_ids = hit
        try:
            async with self._media_dl_slot():
                media: Media | str = await self.wx.download_media(msg, self._wx_to_tg_max_media)
        except WeChatError as e:
            media = e.code
        try:
            thread = await self.wx.thread(thread_id)
        except WeChatError:
            thread = {"id": thread_id, "kind": "group" if is_group_id(thread_id) else "direct"}
        header = await self._msg_header(thread, msg)
        reply_to, prefix = await self._resolve_quote(chat_id, msg)
        if isinstance(media, str):
            log.info("Updated WeChat voice %s still could not be downloaded: %s", message_id, media)
            if media in ("voice_cancelled", "media_cancelled"):
                if media != prev_reason:
                    text = header + prefix + _media_failure_text(msg, media)
                    try:
                        await self.bot.edit_message(chat_id, msg_ids[0], text, parse_mode="html", link_preview=False)
                    except errors.MessageNotModifiedError:
                        pass
                    except Exception as e:
                        if is_transient_tg_error(e):
                            raise
                        log.info("Could not update cancelled voice placeholder %s/%s: %s", chat_id, msg_ids[0], e)
                self._failed_voice_msgs.pop(message_id, None)
            return
        voice_meta: tuple[int, bytes] | None = None
        should_trim = media.path is not None or media.size >= TRIM_MEDIA_BYTES
        silent = msg.get("direction") == "outgoing" and self.cfg.bridge.outgoing_silent
        sent: list = []
        try:
            media, voice_meta = await self._convert_voice_media(media)
            if should_trim:
                async with self._media_ul_slot():
                    sent = await self._send_tg(
                        chat_id, thread, header, prefix, msg, media, reply_to, silent,
                        voice_meta=voice_meta,
                    )
            else:
                sent = await self._send_tg(
                    chat_id, thread, header, prefix, msg, media, reply_to, silent,
                    voice_meta=voice_meta,
                )
        finally:
            media.close()
            if should_trim:
                self._trim_idle_memory()
        self._failed_voice_msgs.pop(message_id, None)
        if not sent:
            return
        try:
            await self.bot.delete_messages(chat_id, msg_ids)
        except Exception as e:
            log.info("Could not delete stale voice placeholder %s/%s: %s", chat_id, msg_ids, e)
        else:
            self.store.unmap_messages(chat_id, msg_ids)
        self._record_bridged_tg_msgs(chat_id, sent, thread_id, msg["id"], msg.get("serverId"))

    async def on_wx_recall(self, data: dict) -> None:
        tid = data.get("threadId") or ""
        sid = data.get("serverId")
        mid = data.get("messageId")
        if sid and (tid, str(sid)) in self.tg_recalls:
            self.tg_recalls.discard((tid, str(sid)))
            return
        if tid:
            await self._flush_wx_media_groups_for_thread(tid, propagate_deferred=True)
        removed = data.get("removed") is True
        if queued := self._pending_group_msgs.get(tid):
            if removed:
                await self._remove_pending_group_msg(tid, mid, server_id=sid)
            else:
                for qm in queued:
                    if (mid and qm.get("id") == mid) or (sid and str(qm.get("serverId")) == str(sid)):
                        qm["recall"] = True
        dest = self._dest_for_thread(tid)
        if removed:
            # v4.0.0 #1000: recalling a pat deletes the row without leaving a recall notice.
            hit_msgs = self.store.tg_msgs_for_wx(tid, mid, sid, tg_chat=dest[0] if dest else None)
            if not hit_msgs:
                return
            chat_id, msg_ids = hit_msgs
            try:
                await self.bot.delete_messages(chat_id, msg_ids)
            except Exception as e:
                if is_transient_tg_error(e):
                    raise
                log.info("Could not delete removed recalled message %s/%s: %s", chat_id, msg_ids, e)
            else:
                self.store.unmap_messages(chat_id, msg_ids)
            return
        hit = self.store.tg_for_wx(tid, mid, sid, tg_chat=dest[0] if dest else None)
        if not hit:
            return
        text = "↩️ 这条消息已在微信中撤回"
        if data.get("replacementText"):
            text += f"\n<i>{_esc(replace_wx_emojis(data['replacementText']))}</i>"
        try:
            await self.bot.send_message(hit[0], text, reply_to=hit[1], parse_mode="html", silent=True)
        except Exception as e:
            if is_transient_tg_error(e):
                raise
            log.info("Could not mark recall: %s", e)


    # ======================================================================
    # Telegram -> WeChat
    # ======================================================================
    async def _resolve_tg_location_labels(
        self,
        lat: float,
        lon: float,
        loc_name: str,
        loc_addr: str | None,
    ) -> tuple[str, str | None]:
        """Fill in `(name, address)` for plain Telegram Geo pins via reverse geocoding, or fall back to `"位置"` + coords."""
        if loc_name:
            return loc_name, loc_addr
        coord_text = f"{lat:.6f}, {lon:.6f}"
        if self.cfg.bridge.location_reverse_geocode and self._geocoder is not None:
            resolved = await self._geocoder.resolve(
                lat, lon, coord_system=self.cfg.bridge.location_coord_system,
            )
            if resolved is not None:
                r_name = _sanitize_location_line(resolved[0])
                r_addr = _sanitize_location_line(resolved[1])
                if r_name:
                    return r_name, (r_addr if (r_addr and r_addr != r_name) else coord_text)
        return "位置", coord_text

    async def on_tg_message(self, event: events.NewMessage.Event) -> None:
        msg = event.message
        is_native_fwd = _extract_tg_fwd_info(msg) is not None
        own_bot_id = getattr(getattr(self, "bot_me", None), "id", None)
        if msg.action or (msg.via_bot_id and not (is_native_fwd and own_bot_id is not None and msg.via_bot_id == own_bot_id)):
            return
        chat_id = event.chat_id
        if not self.bot_only and self._consume_self_sent_user_msg(chat_id, msg):
            return
        thread_id = self._thread_for_event(event)
        if not thread_id:
            return
        is_topic = self._is_forum_chat(chat_id)
        noun = "话题" if is_topic else "群"
        tg_side = "bot" if self.bot_only else "user"
        text = msg.message or ""
        if not is_native_fwd and text.startswith("//"):
            return
        if not self.bot_only:
            self._pair_tg_user_msg(chat_id, _tg_msg_fingerprint(msg), user_id=msg.id)
        if is_native_fwd:
            await self._flush_pending_tg_albums(chat_id, thread_id)
            if await self._maybe_intercept_native_forward(
                event, chat_id, thread_id, msg, is_topic=is_topic, noun=noun, tg_side=tg_side,
            ):
                return
            await self._flush_pending_native_fwd(chat_id, thread_id)
            await self._send_tg_to_wx(chat_id, thread_id, msg, tg_side=tg_side)
            return
        cmd, arg = _split_command(text)
        cmd_name, _, at_bot = cmd.partition("@")
        cmd_for_us = not at_bot or at_bot.lower() == self.bot_me.username.lower()
        cmd_name_eff = cmd_name.lower() if cmd_for_us else ""
        if await self._maybe_consume_jielong_reply(
            chat_id, thread_id, msg, cmd_name_eff, raw_is_cmd=bool(cmd),
        ):
            return
        if cmd_for_us:
            cmd_name = cmd_name_eff
            if cmd_name == "/wx":
                title = self._link_title(thread_id)
                if self.wx_ready:
                    try:
                        thread = await self.wx.thread(thread_id)
                        title = thread.get("displayName") or title
                    except Exception:
                        pass
                head = f"对应微信会话：<b>{_esc(title)}</b>\n" if title else "对应微信会话："
                await self._reply_and_cleanup_cmd(
                    chat_id, thread_id, msg.id, f"{head}<code>{_esc(thread_id)}</code>",
                    parse_mode="html", delay=self._panel_notice_ttl, label="/wx reply",
                )
                return
            if cmd_name == "/info":
                reply_id = await self._bot_reply_id(chat_id, msg.id)
                if self.web_app is not None and is_group_id(thread_id):
                    await self.on_group_command(chat_id, reply_id, thread_id, "/group", "", cmd_msg_id=msg.id)
                else:
                    await self.cmd_contact(chat_id, reply_id, thread_id, cmd_msg_id=msg.id)
                return
            if cmd_name == "/contact":
                await self.cmd_contact(chat_id, await self._bot_reply_id(chat_id, msg.id), thread_id, cmd_msg_id=msg.id)
                return
            if cmd_name in ("/card", "/sharecard"):
                await self.cmd_card(
                    chat_id, await self._bot_reply_id(chat_id, msg.id), msg.id, thread_id, arg,
                )
                return
            if cmd_name == "/pat":
                await self.cmd_pat(
                    chat_id, await self._bot_reply_id(chat_id, msg.id), msg, thread_id, arg, tg_side=tg_side,
                )
                return
            if cmd_name == "/jielong":
                await self.cmd_jielong(
                    chat_id, await self._bot_reply_id(chat_id, msg.id), msg, thread_id, arg, tg_side=tg_side,
                )
                return
            if cmd_name == "/call":
                await self._start_dial(
                    chat_id, await self._bot_reply_id(chat_id, msg.id), thread_id, arg.strip(),
                    cmd_msg_id=msg.id,
                )
                return
            if cmd_name == "/remark":
                await self.cmd_remark(
                    chat_id, await self._bot_reply_id(chat_id, msg.id), thread_id, arg, cmd_msg_id=msg.id,
                )
                return
            if cmd_name == "/labels":
                await self.cmd_chat_labels(
                    chat_id, await self._bot_reply_id(chat_id, msg.id), thread_id, cmd_msg_id=msg.id,
                )
                return
            if cmd_name in ("/moments", "/pyq"):
                await self.cmd_chat_moments(
                    chat_id, await self._bot_reply_id(chat_id, msg.id), thread_id,
                    msg=msg, arg=arg, tg_side=tg_side,
                )
                return
            if cmd_name == "/transfers":
                await self.cmd_chat_transfers(
                    chat_id, await self._bot_reply_id(chat_id, msg.id), thread_id, arg.strip(), cmd_msg_id=msg.id,
                )
                return
            if cmd_name in ("/fav", "/favorite", "/collect"):
                await self.cmd_chat_fav(
                    chat_id, await self._bot_reply_id(chat_id, msg.id), msg, thread_id, arg, tg_side=tg_side,
                )
                return
            if cmd_name == "/avatar" and is_topic:
                await self.bot.send_message(chat_id, "Telegram 话题不支持设置头像",
                                            reply_to=await self._bot_reply_id(chat_id, msg.id))
                return
            if cmd_name == "/avatar":
                why = await self.sync_avatar(chat_id, thread_id)
                if why:
                    await self.bot.send_message(chat_id, f"没有拿到这个会话的微信头像（{why}）",
                                                reply_to=await self._bot_reply_id(chat_id, msg.id))
                else:
                    await self._reply_and_cleanup_cmd(
                        chat_id, thread_id, msg.id, "已更新群头像", label="/avatar reply",
                    )
                return
            if cmd_name in ("/rename", "/title"):
                title, status = await self.sync_title(chat_id, thread_id)
                if status == "unchanged":
                    await self._reply_and_cleanup_cmd(
                        chat_id, thread_id, msg.id, f"{noun}标题已是最新：{_esc(title)}",
                        parse_mode="html", label="/rename reply",
                    )
                elif status:
                    await self.bot.send_message(chat_id, f"无法同步{noun}标题（{_esc(status)}）", parse_mode="html",
                                                reply_to=await self._bot_reply_id(chat_id, msg.id))
                else:
                    await self._reply_and_cleanup_cmd(
                        chat_id, thread_id, msg.id, f"已更新{noun}标题：{_esc(title)}",
                        parse_mode="html", label="/rename reply",
                    )
                return
            if cmd_name == "/unlink":
                self._unlink_thread(thread_id, chat_id)
                extra = "之后新消息将自动回到话题群。" if (self.topics and not is_topic) else ""
                await self.bot.send_message(
                    chat_id,
                    f"已解除当前{noun}与微信会话 <code>{_esc(thread_id)}</code> 的绑定。{extra}",
                    parse_mode="html", reply_to=await self._bot_reply_id(chat_id, msg.id))
                return
            if cmd_name == "/link":
                await self._handle_group_link(event, arg.strip())
                return
            if cmd_name == "/help":
                help_body = format_help(
                    TOPIC_GROUP_HELP if is_topic else GROUP_HELP,
                    web_app=self.web_app is not None,
                )
                await self._reply_and_cleanup_cmd(
                    chat_id, thread_id, msg.id, help_body,
                    parse_mode="html", delay=self._panel_notice_ttl, label="/help reply",
                )
                return
            if cmd_name in GROUP_COMMANDS:
                await self.on_group_command(
                    chat_id, await self._bot_reply_id(chat_id, msg.id), thread_id,
                    cmd_name, arg.strip(), cmd_msg_id=msg.id,
                    reply_msg_id=_reply_target(msg), tg_side=tg_side,
                )
                return
            if cmd_name in ("/members", "/at"):
                await self._send_members(
                    chat_id, await self._bot_reply_id(chat_id, msg.id), thread_id, arg.strip(), cmd_msg_id=msg.id,
                )
                return
            if cmd_name == "/recall":
                reply_id = _reply_target(msg)
                if not reply_id:
                    await self.bot.send_message(chat_id, "请回复你要撤回的那条消息再发送 /recall",
                                                reply_to=await self._bot_reply_id(chat_id, msg.id))
                    return
                hit = self.store.wx_for_tg(chat_id, reply_id, side=tg_side)
                if not hit:
                    await self._report(chat_id, await self._bot_reply_id(chat_id, msg.id),
                                       "找不到这条消息对应的微信记录")
                    return
                ok, info = await self._recall_tg_msg(chat_id, reply_id, thread_id, hit[0], hit[1], "recall-cmd")
                if ok:
                    deleted, fallback_reply = await self._delete_recalled_tg_msgs(
                        chat_id, reply_id, msg.id, thread_id, hit[0], hit[1], tg_side=tg_side,
                    )
                    await self._send_recall_notice(
                        chat_id, thread_id, info, reply_to=None if deleted else fallback_reply,
                    )
                else:
                    await self._report(chat_id, await self._bot_reply_id(chat_id, msg.id), info)
                return
        if text.startswith("/") and not msg.media:
            return  # other commands are not forwarded

        await self._flush_pending_native_fwd(chat_id, thread_id)
        if await self._maybe_buffer_tg_album(chat_id, thread_id, msg, tg_side=tg_side):
            return
        await self._flush_pending_tg_albums(chat_id, thread_id)
        await self._send_tg_to_wx(chat_id, thread_id, msg, tg_side=tg_side)

    async def _resolve_tg_reply_quote_ref(
        self, chat_id: int, thread_id: str, msg, *, tg_side: str,
    ) -> dict | None:
        """Build an agent-wechat quote reference (`messageId`, `serverId`, optional `partial`) from a Telegram reply."""
        reply_id = _reply_target(msg)
        if not reply_id:
            return None
        entry = self.store.wx_entry_for_tg(chat_id, reply_id, side=tg_side)
        if not entry:
            return None
        r_thread, r_wx_msg, r_server = entry
        if r_thread != thread_id:
            return None
        if r_server and not r_wx_msg:
            r_wx_msg = await self._resolve_wx_msg_id(chat_id, reply_id, r_thread, r_wx_msg, r_server)
        ref: dict = {}
        if r_wx_msg:
            ref["messageId"] = r_wx_msg
        if r_server:
            ref["serverId"] = r_server
        if not ref:
            return None

        tg_quote_text, tg_quote_offset = _reply_quote_info(msg)
        if tg_quote_text:
            orig = await self._lookup_wx_message(thread_id, r_wx_msg, r_server)
            tg_reply_text = getattr(msg, "_reply_to_text", None)
            if tg_reply_text is not None:
                partial = resolve_partial_quote_selection(
                    orig, tg_quote_text, tg_quote_offset=tg_quote_offset, tg_reply_text=tg_reply_text,
                )
            else:
                # Try unique match first to avoid an extra Telegram RPC when unambiguous.
                partial = resolve_partial_quote_selection(orig, tg_quote_text, tg_quote_offset=None)
                if partial is None and tg_quote_offset is not None:
                    get_reply = getattr(msg, "get_reply_message", None)
                    if callable(get_reply):
                        try:
                            replied = await get_reply()
                            if replied is not None:
                                tg_reply_text = (
                                    getattr(replied, "raw_text", None) or getattr(replied, "message", None) or ""
                                )
                        except Exception as e:
                            log.debug("Could not fetch replied Telegram message for partial quote offset: %s", e)
                    partial = resolve_partial_quote_selection(
                        orig, tg_quote_text, tg_quote_offset=tg_quote_offset, tg_reply_text=tg_reply_text,
                    )
            if partial is not None:
                ref["partial"] = partial
        return ref

    async def _send_wx_text_with_optional_quote(
        self, thread_id: str, wx_text: str, key: str, quote_ref: dict | None, mentions: dict | None,
    ) -> dict:
        if not quote_ref:
            return await self.wx.send_text(thread_id, wx_text, key, mentions=mentions)
        attempts: list[tuple[dict | None, str]] = [(quote_ref, key)]
        if "partial" in quote_ref:
            attempts.append((_strip_quote_partial(quote_ref), key + "-whole"))
        attempts.append((None, key + "-plain"))
        idx = 0
        while idx < len(attempts):
            cur_quote, cur_key = attempts[idx]
            if cur_quote is None:
                return await self.wx.send_text(thread_id, wx_text, cur_key, mentions=mentions)
            try:
                result = await self.wx.send_text(thread_id, wx_text, cur_key, cur_quote, mentions)
            except WeChatError as e:
                if e.status >= 500:
                    raise
                if _is_partial_quote_fallback_error(e, cur_quote):
                    log.info("WeChat refused partial text quote (%s); retrying as whole-message quote", e.code)
                    idx += 1
                    continue
                log.info("WeChat refused the quote (%s); sending without it", e.code)
                idx = len(attempts) - 1
                continue
            if result.get("state") == "failed":
                err_code = _result_error_code(result) or "failed"
                if "partial" in cur_quote and err_code in PARTIAL_QUOTE_ERROR_CODES:
                    log.info("Partial text quote send failed (%s); retrying as whole-message quote", err_code)
                    idx += 1
                    continue
                log.info("Quote send failed (%s); sending without it", err_code)
                idx = len(attempts) - 1
                continue
            return result
        return await self.wx.send_text(thread_id, wx_text, key + "-plain", mentions=mentions)

    async def _send_wx_media_with_optional_quote(
        self,
        thread_id: str,
        kind: str,
        media: Media,
        key: str,
        quote_ref: dict | None,
    ) -> tuple[dict, bool]:
        """Send one media/sticker item, attaching `quote_ref` on supported kinds (`agent-wechat >= 4.9.0`).

        Returns `(result, quote_handled)` where `quote_handled` is True when the media send attempted
        the quote (so any accompanying caption should not re-quote the same target).
        """
        if not (quote_ref and kind in QUOTED_MEDIA_SEND_KINDS):
            if kind == "sticker":
                return await self.wx.send_sticker(thread_id, media, key), False
            return await self.wx.send_media(thread_id, kind, media, key), False

        # Voice replies reject `quote.partial` (`quote_partial_text_unsupported`); downgrade to whole quote up front.
        effective_quote = _strip_quote_partial(quote_ref) if kind not in PARTIAL_QUOTE_SEND_KINDS else quote_ref
        attempts: list[tuple[dict | None, str]] = [(effective_quote, key)]
        if isinstance(effective_quote, dict) and "partial" in effective_quote:
            attempts.append((_strip_quote_partial(effective_quote), key + "-whole"))
        attempts.append((None, key + "-plain"))

        if kind == "sticker":
            idx = 0
            while idx < len(attempts):
                cur_quote, cur_key = attempts[idx]
                if cur_quote is None:
                    return await self.wx.send_sticker(thread_id, media, cur_key), True
                try:
                    res = await self.wx.send_sticker(thread_id, media, cur_key, quote_ref=cur_quote)
                except WeChatError as e:
                    if _is_partial_quote_fallback_error(e, cur_quote):
                        log.info("WeChat refused partial sticker quote (%s); retrying as whole-message quote", e.code)
                        idx += 1
                        continue
                    if not _is_quote_fallback_error(e):
                        raise
                    log.info("WeChat refused sticker quote (%s); sending without it", e.code)
                    idx = len(attempts) - 1
                    continue
                if res.get("state") == "failed":
                    err_code = _result_error_code(res)
                    if "partial" in cur_quote and err_code in PARTIAL_QUOTE_ERROR_CODES:
                        log.info("Partial sticker quote failed (%s); retrying as whole-message quote", err_code)
                        idx += 1
                        continue
                    if err_code in QUOTE_ERROR_CODES:
                        log.info("Quoted sticker send failed (%s); sending without it", err_code)
                        idx = len(attempts) - 1
                        continue
                return res, True
            return await self.wx.send_sticker(thread_id, media, key + "-plain"), True

        src_id = (await self.wx.upload_media(media))["id"]
        consumed = False
        try:
            idx = 0
            while idx < len(attempts):
                cur_quote, cur_key = attempts[idx]
                reuse_src = None if consumed else src_id
                if cur_quote is None:
                    res = await self.wx.send_media(thread_id, kind, media, cur_key, source_id=reuse_src)
                    if reuse_src is not None:
                        consumed = True
                    return res, True
                try:
                    res = await self.wx.send_media(
                        thread_id, kind, media, cur_key, quote_ref=cur_quote, source_id=reuse_src,
                    )
                    if reuse_src is not None:
                        consumed = True
                except WeChatError as e:
                    if _is_partial_quote_fallback_error(e, cur_quote):
                        log.info("WeChat refused partial %s quote (%s); retrying as whole-message quote", kind, e.code)
                        idx += 1
                        continue
                    if not _is_quote_fallback_error(e):
                        raise
                    log.info("WeChat refused %s quote (%s); sending without it", kind, e.code)
                    idx = len(attempts) - 1
                    continue
                if res.get("state") == "failed":
                    err_code = _result_error_code(res)
                    if "partial" in cur_quote and err_code in PARTIAL_QUOTE_ERROR_CODES:
                        log.info("Partial %s quote failed (%s); retrying as whole-message quote", kind, err_code)
                        idx += 1
                        continue
                    if err_code in QUOTE_ERROR_CODES:
                        log.info("Quoted %s send failed (%s); sending without it", kind, err_code)
                        idx = len(attempts) - 1
                        continue
                return res, True
            res = await self.wx.send_media(
                thread_id, kind, media, key + "-plain", source_id=None if consumed else src_id,
            )
            consumed = True
            return res, True
        finally:
            if not consumed:
                await self.wx.release_upload(src_id)

    async def _send_tg_to_wx(self, chat_id: int, thread_id: str, msg, *, tg_side: str) -> None:
        text = msg.message or ""
        quote_ref = await self._resolve_tg_reply_quote_ref(chat_id, thread_id, msg, tg_side=tg_side)

        dice_text = _dice_text(msg.media)
        if dice_text and not text:
            text = dice_text

        wx_text, mentions = await self._prepare_text_for_wx(thread_id, text) if text else (text, None)

        label = _describe_tg_msg(msg)
        fail_prefix = f"发送{label}到微信失败：" if label.startswith("「") else f"发送[{label}]到微信失败："
        key = f"tg-{chat_id}-{msg.id}"
        self.pending_sends[thread_id] += 1
        has_send_media = bool(
            msg.media and not isinstance(msg.media, (types.MessageMediaWebPage, types.MessageMediaDice,
                                                     types.MessageMediaEmpty))
        )
        self._clear_wx_typing_on_send(thread_id, is_text=not has_send_media)
        try:
            result = None
            tg_loc = _extract_tg_location(msg.media) if has_send_media else None
            if tg_loc is not None:
                if isinstance(tg_loc, str):
                    await self._report(chat_id, await self._bot_reply_id(chat_id, msg.id), f"{fail_prefix}{tg_loc}")
                else:
                    lat, lon, loc_name, loc_addr = tg_loc
                    loc_name, loc_addr = await self._resolve_tg_location_labels(lat, lon, loc_name, loc_addr)
                    try:
                        result = await self.wx.send_location(
                            thread_id,
                            lat,
                            lon,
                            loc_name,
                            key,
                            address=loc_addr,
                            coordinate_system=self.cfg.bridge.location_coord_system,
                        )
                    except WeChatError as e:
                        if e.status == 400 and e.code == "invalid_request":
                            await self._report(
                                chat_id, await self._bot_reply_id(chat_id, msg.id),
                                f"{fail_prefix}当前 agent-wechat 版本不支持发送位置消息，请升级至 v4.15.0 及以上",
                            )
                            return
                        raise
                    self._record_send(chat_id, msg.id, thread_id, result, tg_msg_obj=msg)
            elif has_send_media:
                t_m0 = time.monotonic()
                kind, media = await self._tg_media(msg)
                t_dl = time.monotonic() - t_m0
                if kind is None:
                    await self._report(chat_id, await self._bot_reply_id(chat_id, msg.id), f"{fail_prefix}{media}")
                else:
                    media_size = media.size if isinstance(media, Media) else 0
                    media_name = media.filename if isinstance(media, Media) else ""
                    should_trim = isinstance(media, Media) and (
                        media.path is not None or media_size >= TRIM_MEDIA_BYTES or kind == "sticker"
                    )
                    t_wx0 = time.monotonic()
                    quote_handled = False
                    try:
                        result, quote_handled = await self._send_wx_media_with_optional_quote(
                            thread_id, kind, media, key, quote_ref,
                        )
                    finally:
                        if isinstance(media, Media):
                            media.close()
                        media = None
                        if should_trim:
                            schedule_trim_memory()
                    t_wx = time.monotonic() - t_wx0
                    if media_size >= tgtransfer.LOG_MEDIA_MIN_BYTES:
                        log.info(
                            "Telegram -> WeChat media %s (%s): total=%.2fs (tg_dl=%.2fs, wx=%.2fs, state=%s)",
                            media_name, tgtransfer.format_mib(media_size), t_dl + t_wx,
                            t_dl, t_wx, result.get("state") if isinstance(result, dict) else None,
                        )
                    self._record_send(chat_id, msg.id, thread_id, result, media=True, tg_msg_obj=msg)
                    if wx_text:  # caption goes as a separate text message
                        cap_quote = None if quote_handled else quote_ref
                        result = await self._send_wx_text_with_optional_quote(
                            thread_id, wx_text, key + "-caption", cap_quote, mentions,
                        )
                        self._record_send(chat_id, msg.id, thread_id, result, tg_msg_obj=msg)
            elif wx_text:
                result = await self._send_wx_text_with_optional_quote(
                    thread_id, wx_text, key, quote_ref, mentions,
                )
                self._record_send(chat_id, msg.id, thread_id, result, tg_msg_obj=msg)
            if result is not None:
                state = result.get("state")
                if state not in SEND_OK:
                    err_obj = result.get("error") if isinstance(result.get("error"), dict) else {}
                    raw_reason = str(result.get("errorCode") or result.get("reason") or err_obj.get("code") or state)
                    reason_text = MEDIA_REASONS.get(raw_reason, raw_reason)
                    reason_display = f"{reason_text}（{raw_reason}）" if reason_text != raw_reason else raw_reason
                    hint = "（结果未知，请在手机上确认，不要重复发送）" if state == "needs_review" else ""
                    await self._report(chat_id, await self._bot_reply_id(chat_id, msg.id),
                                       f"{fail_prefix}{reason_display}{hint}")
                elif self.cfg.bridge.mark_read_on_reply:
                    try:
                        await self.wx.mark_read(thread_id)
                    except Exception:
                        pass
        except WeChatError as e:
            log.warning("Telegram -> WeChat failed (%s, key=%s): %s", label, key, e)
            reason_text = MEDIA_REASONS.get(e.code, e.code)
            reason_display = f"{reason_text}（{e.code}）" if reason_text != e.code else e.code
            await self._report(chat_id, await self._bot_reply_id(chat_id, msg.id), f"{fail_prefix}{reason_display}")
        except Exception as e:
            log.exception("Telegram -> WeChat failed")
            err_detail = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
            await self._report(chat_id, await self._bot_reply_id(chat_id, msg.id), f"{fail_prefix}{err_detail}")
        finally:
            self.pending_sends[thread_id] -= 1

    async def _prepare_text_for_wx(self, thread_id: str, text: str) -> tuple[str, dict | None]:
        emoji = self.cfg.bridge.emoji_to_wechat
        if not text:
            return text, None
        if not is_group_id(thread_id) or "@" not in text:
            return (_tg_text_to_wx(text, []) if emoji else text), None
        wx_text, mentions = _prepare_wx_mentions(text, [], emoji_to_wechat=emoji)
        if mentions and not any(
            (pos := i) >= 0 and (pos == 0 or not text[pos - 1].isalnum())
            and not (text[pos + 1:].startswith("所有人") and _is_mention_boundary("所有人", text[pos + 4:]))
            and not (text[pos + 1:pos + 4].lower() == "all" and _is_mention_boundary("all", text[pos + 4:]))
            for i, ch in enumerate(text) if ch == "@"
        ):
            return wx_text, mentions
        try:
            members = await self.wx.group_members(thread_id)
        except WeChatError as e:
            log.info("Could not load group members for %s (%s); sending without mentions", thread_id, e.code)
            return wx_text, mentions
        return _prepare_wx_mentions(text, members, emoji_to_wechat=emoji)

    async def _resolve_mentions_with_spans(self, thread_id: str, text: str) -> tuple[dict | None, list[tuple[int, int]]]:
        if not is_group_id(thread_id) or "@" not in text:
            return None, []
        m, spans = _match_mentions_with_spans(text, [])
        if m and not any(
            (pos := i) >= 0 and (pos == 0 or not text[pos - 1].isalnum())
            and not (text[pos + 1:].startswith("所有人") and _is_mention_boundary("所有人", text[pos + 4:]))
            and not (text[pos + 1:pos + 4].lower() == "all" and _is_mention_boundary("all", text[pos + 4:]))
            for i, ch in enumerate(text) if ch == "@"
        ):
            return m, spans
        try:
            members = await self.wx.group_members(thread_id)
        except WeChatError as e:
            log.info("Could not load group members for %s (%s); sending without mentions", thread_id, e.code)
            return m, spans
        return _match_mentions_with_spans(text, members)

    async def _resolve_mentions(self, thread_id: str, text: str) -> dict | None:
        return (await self._resolve_mentions_with_spans(thread_id, text))[0]

    def _map_tg_wx(self, chat_id: int, tg_msg: int, thread_id: str, wx_msg: str | None,
                   wx_server: str | None) -> None:
        if self.bot_only:
            self.store.map_message(chat_id, "bot", tg_msg, thread_id, wx_msg, wx_server)
            if chat_id < -1000000000000:
                self.store.map_message(chat_id, "user", tg_msg, thread_id, wx_msg, wx_server)
            return
        self.store.map_message(chat_id, "user", tg_msg, thread_id, wx_msg, wx_server)
        bot_msg = tg_msg if chat_id < -1000000000000 else self._user_to_bot_msg.get((chat_id, tg_msg))
        if bot_msg is not None:
            self.store.map_message(chat_id, "bot", bot_msg, thread_id, wx_msg, wx_server)

    def _record_send(self, chat_id: int, tg_msg: int, thread_id: str, result: dict,
                     media: bool = False, *, tg_msg_obj=None) -> None:
        res = result.get("result") if isinstance(result.get("result"), dict) else {}
        server = Store._norm_id(
            result.get("serverMessageId") or res.get("serverMessageId")
            or result.get("serverId") or res.get("serverId")
        )
        local = result.get("localMessageId")
        if media and res:
            ids = res.get("messageIds") or []
            local = ids[0] if ids else res.get("messageId") or local
        local = Store._norm_id(local)
        if server or local:
            with self.store._tx():
                if server:
                    self.store.add_sent(thread_id, server)
                # One Telegram message may become two WeChat sends (media + caption); quotes point at the first.
                if self.bot_only:
                    first_map = self.store.wx_for_tg(chat_id, tg_msg, side="bot") is None
                    if first_map:
                        self.store.map_message(chat_id, "bot", tg_msg, thread_id, local, server)
                    if chat_id < -1000000000000 and self.store.wx_for_tg(chat_id, tg_msg, side="user") is None:
                        self.store.map_message(chat_id, "user", tg_msg, thread_id, local, server)
                    if first_map and tg_msg_obj is not None:
                        self._index_tg_fwd_msg(
                            chat_id, "bot", tg_msg_obj, thread_id, local, server, sender_kind="user",
                        )
                    return
                first_map = self.store.wx_for_tg(chat_id, tg_msg) is None
                if first_map:
                    self.store.map_message(chat_id, "user", tg_msg, thread_id, local, server)
                bot_msg = tg_msg if chat_id < -1000000000000 else self._user_to_bot_msg.get((chat_id, tg_msg))
                if bot_msg is not None and self.store.wx_for_tg(chat_id, bot_msg, side="bot") is None:
                    self.store.map_message(chat_id, "bot", bot_msg, thread_id, local, server)
                if first_map and tg_msg_obj is not None:
                    self._index_tg_fwd_msg(
                        chat_id, "user", tg_msg_obj, thread_id, local, server, sender_kind="user",
                    )

    async def _wxgf_still(self, msg: dict) -> Media | str:
        """agent-wechat's still JPEG/PNG preview of a wxgf attachment, or why it could not be fetched."""
        try:
            still = await self.wx.download_media(msg, self.max_media, preview_only=True)
        except WeChatError as e:
            still = e.code
        if isinstance(still, Media) and still.mime == "image/x-wxgf":
            still.close()
            still = "wxgf_decoder_unavailable"
        if isinstance(still, str):
            log.info("Could not fetch the preview of wxgf sticker %s: %s", msg["id"], still)
        return still

    async def _tg_media(self, msg) -> tuple[str | None, Media | str]:
        f = msg.file
        size = f.size if f else 0
        if size and size > self.max_media:
            return None, f"文件太大（{size // 1048576} MB），超过 max_media_mb 限制"
        bot_dl_limit = getattr(getattr(self, "bot", None), "max_download_bytes", None)
        if size and bot_dl_limit and size > bot_dl_limit:
            return None, (
                f"文件太大（{size / 1048576:.1f} MB），超过 Telegram Bot API 的 {bot_dl_limit // 1048576} MB 下载上限"
                "（如需收发大文件可补充配置 TG_API_ID 和 TG_API_HASH）"
            )
        mime = (f.mime_type if f and f.mime_type else "application/octet-stream").lower()
        raw_name = f.name if f and f.name else None
        raw_ext = (getattr(f, "ext", None) or "").lower()
        ext = _filename_ext(raw_name) or raw_ext
        name = raw_name or f"telegram{ext}"
        needs_bytes = bool(msg.sticker)
        spill_to_disk = bool(size and size > wechat.MEDIA_SPILL_BYTES and not needs_bytes)
        media_path: str | None = None
        dl_workers = 0
        t_dl0 = time.monotonic()
        if spill_to_disk:
            tmp_dir = tempfile.mkdtemp(prefix="tg-media-")
            dst = os.path.join(tmp_dir, wechat._safe_filename(name))
            try:
                saved = None
                msg_client = getattr(msg, "client", None)
                if msg_client is not None:
                    used_parallel, dl_workers = await tgtransfer.download_document_parallel(
                        msg_client, msg, dst, max_workers=self.cfg.bridge.tg_transfer_workers,
                    )
                    if used_parallel:
                        saved = dst
                if not saved:
                    saved = await msg.download_media(file=dst)
            except BotApiFileTooBigError:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                return None, "文件超过 Telegram Bot API 的 20 MB 下载上限（配置 TG_API_ID 和 TG_API_HASH 可突破限制）"
            except BaseException:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise
            if not saved:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                return None, "无法下载这条 Telegram 媒体"
            if isinstance(saved, (bytes, bytearray)):
                shutil.rmtree(tmp_dir, ignore_errors=True)
                data = bytes(saved)
            else:
                saved_path = os.fspath(saved)
                if not os.path.isfile(saved_path):
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    return None, "无法下载这条 Telegram 媒体"
                data = b""
                media_path = saved_path
        else:
            try:
                raw = await msg.download_media(file=bytes)
            except BotApiFileTooBigError:
                return None, "文件超过 Telegram Bot API 的 20 MB 下载上限（配置 TG_API_ID 和 TG_API_HASH 可突破限制）"
            if not raw:
                return None, "无法下载这条 Telegram 媒体"
            data = bytes(raw)
        actual_size = os.path.getsize(media_path) if media_path is not None else len(data)
        if actual_size >= tgtransfer.LOG_MEDIA_MIN_BYTES:
            t_dl = time.monotonic() - t_dl0
            mode = f"{dl_workers}x512KiB" if dl_workers else "stock"
            log.info(
                "Telegram media download %s (%s, %s): %.2fs (%s)",
                name, tgtransfer.format_mib(actual_size), mode,
                t_dl, tgtransfer.format_rate(actual_size, t_dl),
            )
        if msg.photo:
            return "image", Media(data, "image/jpeg", "photo.jpg", path=media_path)
        cache = getattr(self, "sticker_cache", None)
        if msg.sticker:
            if mime in ("application/octet-stream", "") or not mime.startswith(("image/", "video/", "application/x-tgsticker")):
                mime = {".webp": "image/webp", ".tgs": "application/x-tgsticker", ".webm": "video/webm"}.get(ext, mime)
            converted = await stickers.to_wechat_sticker(data, mime, cache=cache)
            if isinstance(converted, str):
                return None, converted
            _, out = converted
            out_mime, out_name = stickers.wechat_sticker_media_info(out)
            return "sticker", Media(out, out_mime, out_name)
        if msg.voice:
            return "voice", Media(data, "audio/ogg", "voice.ogg", path=media_path)
        if msg.gif and self.cfg.bridge.gif_as_sticker:
            if mime in ("application/octet-stream", "") or not mime.startswith(("image/", "video/")):
                mime = {".gif": "image/gif", ".mp4": "video/mp4", ".webm": "video/webm"}.get(ext, mime)
            try:
                if media_path is not None:
                    if "path" in inspect.signature(stickers.gif_to_wechat_sticker).parameters:
                        converted = await stickers.gif_to_wechat_sticker(b"", mime, cache=cache, path=media_path)
                    else:
                        gif_bytes = await asyncio.to_thread(_read_file_bytes, media_path)
                        converted = await stickers.gif_to_wechat_sticker(gif_bytes, mime, cache=cache)
                else:
                    converted = await stickers.gif_to_wechat_sticker(data, mime, cache=cache)
            except BaseException:
                if media_path is not None:
                    shutil.rmtree(os.path.dirname(media_path), ignore_errors=True)
                raise
            if not isinstance(converted, str):
                if media_path is not None:
                    shutil.rmtree(os.path.dirname(media_path), ignore_errors=True)
                _, out = converted
                out_mime, out_name = stickers.wechat_sticker_media_info(out)
                return "sticker", Media(out, out_mime, out_name)
            log.info("Telegram GIF -> WeChat sticker failed (%s); falling back to %s",
                     converted, "file" if mime == "image/gif" else "video")
            if mime == "image/gif":
                return "file", Media(
                    data, mime, name if name.endswith(".gif") else "animation.gif", path=media_path,
                )
        if msg.video or msg.video_note or msg.gif:
            return "video", Media(data, "video/mp4", name if name.endswith(".mp4") else "video.mp4", path=media_path)
        try:
            if img := await asyncio.to_thread(_image_from_file, data, mime, name, ext, path=media_path):
                if media_path is not None and img.path != media_path:
                    shutil.rmtree(os.path.dirname(media_path), ignore_errors=True)
                return "image", img
        except BaseException:
            if media_path is not None:
                shutil.rmtree(os.path.dirname(media_path), ignore_errors=True)
            raise
        return "file", Media(data, mime, name, path=media_path)

    @staticmethod
    def _recall_expired_msg(key_prefix: str) -> str:
        if key_prefix == "recall-del":
            return "已超过微信撤回时限（普通消息 2 分钟、文件 3 小时），微信端未撤回（仅从 Telegram 删除）"
        return "已超过微信撤回时限（普通消息 2 分钟、文件 3 小时），无法从微信撤回"

    @staticmethod
    def _recall_not_eligible_msg(key_prefix: str) -> str:
        if key_prefix == "recall-del":
            return "该类消息或会话不支持微信撤回，微信端未撤回（仅从 Telegram 删除）"
        return "该类消息或会话不支持微信撤回"

    async def _resolve_wx_msg_id(self, chat_id: int, tg_msg: int, thread_id: str, wx_msg: str | None,
                                   wx_server: str | None) -> str | None:
        if wx_msg or not wx_server:
            return wx_msg
        if m := await self._lookup_wx_message(thread_id, None, wx_server):
            resolved = Store._norm_id(m.get("id"))
            if resolved:
                self._map_tg_wx(chat_id, tg_msg, thread_id, resolved, wx_server)
                return resolved
        return None

    async def _resolve_replied_wx_msg_id(
        self, chat_id: int, reply_id: int, thread_id: str, tg_side: str,
    ) -> str | None:
        hit = self.store.wx_for_tg(chat_id, reply_id, side=tg_side)
        if not hit:
            return None
        wx_msg, wx_server = hit
        if wx_msg:
            return str(wx_msg)
        if wx_server:
            try:
                recent = await self.wx.thread_messages(thread_id, limit=50)
                for m in recent:
                    if str(m.get("serverId") or "") == str(wx_server) and m.get("id"):
                        return str(m["id"])
            except WeChatError:
                pass
        return None

    async def _recall_tg_msg(self, chat_id: int, tg_msg: int, thread_id: str, wx_msg: str | None,
                               wx_server: str | None, key_prefix: str) -> tuple[bool, str]:
        wx_msg = await self._resolve_wx_msg_id(chat_id, tg_msg, thread_id, wx_msg, wx_server)
        if not wx_msg or not wx_server:
            return False, "这条消息还没有可用的微信消息 ID，暂时无法撤回"
        tag = (thread_id, str(wx_server))
        if len(self.tg_recalls) > 500:
            self.tg_recalls.clear()
        self.tg_recalls.add(tag)
        try:
            op = await self.wx.recall_message(wx_msg, str(wx_server), f"{key_prefix}-{chat_id}-{tg_msg}")
        except WeChatError as e:
            self.tg_recalls.discard(tag)
            if e.code == "recall_window_expired":
                return False, self._recall_expired_msg(key_prefix)
            if e.code == "not_eligible":
                return False, self._recall_not_eligible_msg(key_prefix)
            return False, f"微信拒绝撤回（{e.code}）"
        state = op.get("state")
        if state in ("succeeded", "completed"):
            return True, "已从微信撤回"
        if state in ("failed", "expired", "rejected", "cancelled"):
            self.tg_recalls.discard(tag)
            err = op.get("error") or op.get("result") or {}
            code = err.get("code") if isinstance(err, dict) else None
            if code == "recall_window_expired":
                return False, self._recall_expired_msg(key_prefix)
            if code == "not_eligible":
                return False, self._recall_not_eligible_msg(key_prefix)
            return False, f"微信撤回失败（{code or state}）"
        if state == "needs_review":
            return False, "撤回结果未确认（needs_review），请在手机微信确认"
        return False, f"撤回状态未确认（{state or 'unknown'}），请在手机微信确认"

    async def _delete_recalled_tg_msgs(
        self,
        chat_id: int,
        reply_id: int,
        cmd_msg_id: int | None,
        thread_id: str,
        wx_msg: str | None,
        wx_server: str | None,
        *,
        tg_side: str,
    ) -> tuple[bool, int | None]:
        """Unmap and remove the recalled Telegram message(s) and triggering `/recall` command."""
        resolved = self.store.wx_for_tg(chat_id, reply_id, side=tg_side)
        if resolved:
            wx_msg = resolved[0] or wx_msg
            wx_server = resolved[1] or wx_server

        is_super = chat_id < -1000000000000

        def _dedup(seq) -> list[int]:
            out: list[int] = []
            seen: set[int] = set()
            for item in seq:
                if item is None:
                    continue
                val = int(item)
                if val not in seen:
                    seen.add(val)
                    out.append(val)
            return out

        user_hit = self.store.tg_msgs_for_wx(thread_id, wx_msg, wx_server, side="user", tg_chat=chat_id)
        bot_hit = self.store.tg_msgs_for_wx(thread_id, wx_msg, wx_server, side="bot", tg_chat=chat_id)

        if self.bot_only:
            user_targets: list[int] = []
            bot_targets = _dedup([
                reply_id,
                *(bot_hit[1] if bot_hit else ()),
                *(user_hit[1] if (is_super and user_hit) else ()),
            ])
        else:
            user_targets = _dedup([
                reply_id,
                *(user_hit[1] if user_hit else ()),
                *(bot_hit[1] if (is_super and bot_hit) else ()),
            ])
            bot_targets = _dedup([
                *(bot_hit[1] if bot_hit else ()),
                *(
                    user_targets
                    if is_super
                    else [await self._bot_reply_id(chat_id, uid, wait=False) for uid in user_targets]
                ),
            ])

        # Unmap before deleting so Telegram's MessageDeleted echo cannot trigger a duplicate WeChat recall.
        if is_super:
            self.store.unmap_messages(chat_id, _dedup([*user_targets, *bot_targets]))
        else:
            if user_targets:
                self.store.unmap_messages(chat_id, user_targets, side="user")
            if bot_targets:
                self.store.unmap_messages(chat_id, bot_targets, side="bot")

        user_ids = _dedup([*user_targets, cmd_msg_id]) if not self.bot_only else []
        fallback_reply: int | None = bot_targets[0] if bot_targets else None
        deleted = False
        try:
            user_client = getattr(self, "user", None)
            if not self.bot_only and user_ids and user_client is not None and hasattr(user_client, "delete_messages"):
                try:
                    await user_client.delete_messages(chat_id, user_ids)
                    return True, None
                except Exception as e:
                    log.debug("Could not delete recalled TG messages %s via user client in %s: %s", user_ids, chat_id, e)

            if not self.bot_only and not is_super and not bot_targets:
                bot_targets = _dedup([await self._bot_reply_id(chat_id, uid, wait=False) for uid in user_targets])
            bot_cmd_id = (
                cmd_msg_id if (self.bot_only or is_super)
                else (await self._bot_reply_id(chat_id, cmd_msg_id) if cmd_msg_id is not None else None)
            )
            if fallback_reply is None:
                fallback_reply = bot_targets[0] if bot_targets else bot_cmd_id
            bot_ids = _dedup([*bot_targets, bot_cmd_id])
            bot_batch_ok = False
            if bot_ids:
                try:
                    await self.bot.delete_messages(chat_id, bot_ids)
                    bot_batch_ok = True
                    if bot_targets:
                        return True, None
                except Exception as e:
                    log.info("Could not delete recalled TG messages %s via bot in %s: %s", bot_ids, chat_id, e)

            target_user_set = set(user_targets)
            target_bot_set = set(bot_targets)
            deleted_user_ids: set[int] = set()
            if not self.bot_only and user_client is not None and hasattr(user_client, "delete_messages") and len(user_ids) > 1:
                retry_user_ids = user_targets if (bot_batch_ok and bot_cmd_id is not None) else user_ids
                for uid in retry_user_ids:
                    try:
                        await user_client.delete_messages(chat_id, [uid])
                        deleted_user_ids.add(uid)
                        if uid in target_user_set:
                            deleted = True
                    except Exception as e:
                        log.debug("Could not delete recalled TG message %s via user client in %s: %s", uid, chat_id, e)

            if not bot_batch_ok:
                deleted_bot_pairs = {
                    uid if is_super else self._user_to_bot_msg.get((chat_id, uid))
                    for uid in deleted_user_ids
                }
                remaining_bot_ids = [bid for bid in bot_ids if bid not in deleted_bot_pairs]
                if remaining_bot_ids and (len(bot_ids) > 1 or remaining_bot_ids != bot_ids):
                    for bid in remaining_bot_ids:
                        try:
                            await self.bot.delete_messages(chat_id, [bid])
                            if bid in target_bot_set:
                                deleted = True
                        except Exception as e:
                            log.debug("Could not delete recalled TG message %s via bot in %s: %s", bid, chat_id, e)
            return deleted, fallback_reply
        finally:
            if not self.bot_only and not is_super:
                for uid in user_ids:
                    self._user_to_bot_msg.pop((chat_id, uid), None)

    async def _delete_cmd_msg(self, chat_id: int, cmd_msg_id: int | None) -> bool:
        """Delete a triggering command message (user client first in MTProto groups mode, bot fallback)."""
        if not isinstance(cmd_msg_id, int):
            return False
        is_super = chat_id < -1000000000000
        user_client = getattr(self, "user", None)
        deleted = False
        if not self.bot_only and user_client is not None and hasattr(user_client, "delete_messages"):
            try:
                await user_client.delete_messages(chat_id, [cmd_msg_id])
                deleted = True
            except Exception as e:
                log.debug("Could not delete command message %s via user client in %s: %s",
                          cmd_msg_id, chat_id, e)
                fallback_id = cmd_msg_id if is_super else await self._bot_reply_id(chat_id, cmd_msg_id, wait=False)
                if isinstance(fallback_id, int):
                    try:
                        await self.bot.delete_messages(chat_id, [fallback_id])
                        deleted = True
                    except Exception as e2:
                        log.debug("Could not delete command message %s via bot in %s: %s",
                                  fallback_id, chat_id, e2)
        else:
            try:
                await self.bot.delete_messages(chat_id, [cmd_msg_id])
                deleted = True
            except Exception as e:
                log.debug("Could not delete command message %s via bot in %s: %s", cmd_msg_id, chat_id, e)
        if deleted and not self.bot_only and not is_super:
            self._user_to_bot_msg.pop((chat_id, cmd_msg_id), None)
        return deleted

    async def _reply_and_cleanup_cmd(
        self,
        chat_id: int,
        thread_id: str | None,
        cmd_msg_id: int | None,
        text: str,
        *,
        parse_mode: str | None = None,
        buttons=None,
        link_preview: bool = True,
        delay: float | None = None,
        topic: int | None = None,
        label: str,
    ):
        """Delete a succeeded command message, post a silent confirmation, and auto-delete that reply."""
        deleted = await self._delete_cmd_msg(chat_id, cmd_msg_id)
        if topic is None and thread_id:
            topic = self._topic_for(chat_id, thread_id)
        reply_to = None if deleted else await self._bot_reply_id(chat_id, cmd_msg_id)
        if topic is not None and reply_to is not None and reply_to != topic:
            remember = getattr(self.bot, "_remember_msg_thread", None)
            if callable(remember):
                remember(chat_id, reply_to, topic)
        target = reply_to if reply_to is not None else topic
        kw: dict = {"silent": True}
        if parse_mode is not None:
            kw["parse_mode"] = parse_mode
        if buttons is not None:
            kw["buttons"] = buttons
        if link_preview is False:
            kw["link_preview"] = False
        if target is not None:
            kw["reply_to"] = target
        notice = await self.bot.send_message(chat_id, text, **kw)
        if notice is not None and getattr(notice, "id", None) is not None:
            ttl = self._cmd_notice_ttl if delay is None else delay
            self._schedule_delete_notice(chat_id, notice.id, ttl, label=label)
        return notice

    def _schedule_delete_notice(self, chat_id: int, msg_id: int, delay: float, *, label: str = "recall notice") -> None:
        async def _drop() -> None:
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                await self.bot.delete_messages(chat_id, [msg_id])
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.info("Could not auto-delete %s %s in chat %s: %s", label, msg_id, chat_id, e)

        task = asyncio.create_task(_drop())
        self._notice_tasks.add(task)
        task.add_done_callback(self._notice_tasks.discard)

    async def _send_recall_notice(
        self, chat_id: int, thread_id: str, info: str, *, reply_to: int | None = None,
    ) -> None:
        topic = self._topic_for(chat_id, thread_id)
        if topic is not None and reply_to is not None and reply_to != topic:
            remember = getattr(self.bot, "_remember_msg_thread", None)
            if callable(remember):
                remember(chat_id, reply_to, topic)
        target = reply_to if reply_to is not None else topic
        try:
            notice = await self.bot.send_message(
                chat_id, "↩️ " + info, silent=True,
                **({"reply_to": target} if target is not None else {}),
            )
        except Exception as e:
            log.info("Could not notify recall in chat %s: %s", chat_id, e)
            return
        if notice is not None and getattr(notice, "id", None) is not None:
            self._schedule_delete_notice(chat_id, notice.id, self._recall_notice_ttl)

    async def on_tg_delete(self, event) -> None:
        deleted = getattr(event, "deleted_ids", None) or []
        # Bulk deletions (including Telegram "Clear History" in basic groups) emit all
        # deleted IDs together; only recall when the user explicitly deletes a single message.
        if len(deleted) != 1:
            return
        tg_msg = deleted[0]
        row = self.store.lookup_tg_delete(getattr(event, "chat_id", None), tg_msg,
                                          side="bot" if self.bot_only else "user")
        if not row:
            return
        chat_id, thread_id, wx_msg, wx_server = row
        if not (wx_server and self.store.is_sent(thread_id, wx_server)):
            return
        ok, info = await self._recall_tg_msg(chat_id, tg_msg, thread_id, wx_msg, wx_server, "recall-del")
        if ok:
            await self._send_recall_notice(chat_id, thread_id, info)
        else:
            await self._report(chat_id, None, info, topic=self._topic_for(chat_id, thread_id))

    async def _report(self, chat_id: int, reply_to: int | None, text: str, *, topic: int | None = None) -> None:
        try:
            await self.bot.send_message(chat_id, "⚠️ " + text, reply_to=reply_to if reply_to is not None else topic)
        except Exception:
            if reply_to is not None:
                try:
                    await self.bot.send_message(chat_id, "⚠️ " + text, **({"reply_to": topic} if topic else {}))
                    return
                except Exception:
                    pass
            log.warning("%s (chat %s)", text, chat_id)

    async def on_raw_update(self, update: types.UpdateNewMessage) -> None:
        """Telegram may upgrade a basic group to a supergroup; follow the new chat id."""
        m = update.message
        if isinstance(m, types.MessageService) and isinstance(m.action, types.MessageActionChatMigrateTo):
            old = utils.get_peer_id(m.peer_id)
            new = utils.get_peer_id(types.PeerChannel(m.action.channel_id))
            if self.store.thread_for_chat(old) or self.store.thread_for_topic_group(old):
                self._chat_invite_links.pop(old, None)
                self.store.migrate_chat(old, new)
                log.info("Telegram group %s was upgraded to supergroup %s", old, new)
