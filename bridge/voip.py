"""Native Telegram P2P VoIP bridge via a secondary Telegram user account (`voip_user`) and `ntgcalls` v3."""
from __future__ import annotations

import asyncio
from collections import deque
import contextlib
import html
import json
import logging
import os
import random
import re
import time
from types import SimpleNamespace
from typing import Any

from telethon import Button, TelegramClient, errors, events, functions, types, utils

from .formatting import _esc
from .login import _describe_code_delivery, build_code_keypad_buttons, qr_png
from .voip_media import (
    NTG_AUDIO_FRAME_MS,
    RingbackToneGenerator,
    VoipCallSession,
    ffmpeg_supports_libx264,
    make_ntg_frame_data,
    make_ntg_media_description,
    ntg_audio_frame_samples,
)
from .wechat import WeChatError

log = logging.getLogger("bridge.voip")

_UNSET = object()
_PROFILE_MIN_INTERVAL_SECONDS = 20.0
_PROFILE_RPC_TIMEOUT_SECONDS = 2.5
_TEST_RING_TIMEOUT_SECONDS = 15.0
_TEST_TONE_PLAY_SECONDS = 6.0
VOIP_MAX_INVITEES = 100
_VOIP_H264_QUALITY_TIERS: dict[str, tuple[int, int, int, str]] = {
    "480p": (640, 480, 15, "流畅 H.264（最高 480p@15fps）"),
    "720p": (1280, 720, 20, "高清 H.264（最高 720p@20fps）"),
    "1080p": (1920, 1080, 24, "全高清 H.264（最高 1080p@24fps）"),
}

VOIP_CALL_ERRORS = {
    "offer_expired": "来电已结束或已过期",
    "stale": "来电状态已变化，请重试",
    "already_claimed": "来电已被其他设备接听",
    "not_owner": "通话已被其他设备接管",
    "busy": "当前有其他未结束的通话",
    "forbidden": "API Token 缺少 calls 权限",
    "unsupported": "当前 agent-wechat 不支持该操作",
    "media_not_ready": "通话音频尚未就绪",
    "capacity": "agent-wechat 通话容量已满",
    "outcome_unknown": "操作结果未确认，请在手机上查看",
    "invalid_request": "请求无效",
    "closed": "通话连接已关闭",
}


class VoipCallError(Exception):
    """User-facing error raised when a VoIP call signaling action fails."""


def _voip_err_text(code: str | None, default: str) -> str:
    return VOIP_CALL_ERRORS.get(code or "", f"{default}（{code or 'error'}）")


def _retain_voip_tl_requests_for_slim_telethon() -> tuple[Any, ...]:
    """Static AST references so `bridge/_slim_telethon.py` keeps every required MTProto VoIP request class."""
    return (
        functions.messages.GetDhConfigRequest,
        functions.phone.GetCallConfigRequest,
        functions.phone.RequestCallRequest,
        functions.phone.AcceptCallRequest,
        functions.phone.ConfirmCallRequest,
        functions.phone.ReceivedCallRequest,
        functions.phone.DiscardCallRequest,
        functions.phone.SendSignalingDataRequest,
        functions.phone.SaveCallDebugRequest,
        functions.account.UpdateProfileRequest,
        functions.contacts.ImportContactsRequest,
        functions.contacts.AddContactRequest,
    )


def _try_import_ntgcalls() -> Any | None:
    try:
        import ntgcalls  # type: ignore[import-not-found]
        return ntgcalls
    except ImportError:
        return None


def _schedule_from_ntg(loop: asyncio.AbstractEventLoop, fn: Any, *args: Any) -> None:
    """Safely hop from an `ntgcalls` C++ worker thread onto `loop`, ignoring late callbacks on a closed loop."""
    if loop.is_closed():
        return
    with contextlib.suppress(RuntimeError):
        loop.call_soon_threadsafe(fn, *args)


def _extract_custom_params(pcall: Any) -> str | None:
    cp = getattr(pcall, "custom_parameters", None)
    data = getattr(cp, "data", None) if cp is not None else None
    return str(data) if isinstance(data, str) and data else None


def _rtc_servers_from_connections(ntg_mod: Any, connections: list[Any] | None) -> list[Any]:
    servers: list[Any] = []
    for c in connections or ():
        cname = type(c).__name__
        if cname == "PhoneConnectionWebrtc":
            servers.append(
                ntg_mod.RTCServer(
                    int(c.id),
                    str(getattr(c, "ip", "") or ""),
                    str(getattr(c, "ipv6", "") or ""),
                    int(c.port),
                    getattr(c, "username", None),
                    getattr(c, "password", None),
                    bool(getattr(c, "turn", False)),
                    bool(getattr(c, "stun", False)),
                    False,
                    None,
                )
            )
        elif cname == "PhoneConnection":
            ptag = getattr(c, "peer_tag", None)
            servers.append(
                ntg_mod.RTCServer(
                    int(c.id),
                    str(getattr(c, "ip", "") or ""),
                    str(getattr(c, "ipv6", "") or ""),
                    int(c.port),
                    None,
                    None,
                    True,
                    False,
                    bool(getattr(c, "tcp", False)),
                    bytes(ptag) if ptag is not None else None,
                )
            )
    return servers


class VoipMixin:
    """Mixin on Bridge managing `self.voip_user` (`/voip`), `NTgCalls`, dynamic caller name, and P2P calls."""

    def _init_voip(
        self,
        *,
        voip_client: object = _UNSET,
        ntg_module: object = _UNSET,
        proxy: dict | None = None,
        tune_session=None,
    ) -> None:
        self._ntg_module_override = ntg_module
        self._ntg_module_cached: Any = None
        self._ntg_checked = False
        self._ntg: Any = None
        self._voip_proxy = proxy
        self._voip_tune_session = tune_session
        self._voip_client_injected = voip_client is not _UNSET
        if voip_client is not _UNSET:
            self.voip_user: Any = voip_client
        else:
            self.voip_user = None
        self.voip_me: Any = None
        self._voip_authorized = False
        self._voip_handlers_attached = False
        self._voip_run_task: asyncio.Task | None = None
        self._voip_owner_peer: Any = None
        self._voip_dh_cache: tuple[int, bytes, int] | None = None  # (g, p, version)
        self._voip_closing = False

        # Dynamic profile rename & post-call restore rate-limiter (20s cooldown / FloodWait backoff)
        self._voip_orig_profile: tuple[str, str] | None = None
        self._voip_profile_dirty: bool = False
        self._voip_restore_task: asyncio.Task | None = None
        self._last_voip_profile: tuple[str, str] | None = None
        self._last_voip_profile_at: float = -1e9
        self._voip_profile_flood_until: float = 0.0

        # Interactive /voip login wizard state (isolated from initial main-account login_step)
        self._voip_login_step: str | None = None  # None / "phone" / "code" / "password" / "qr"
        self._voip_login_phone: str = ""
        self._voip_login_code_hash: str | None = None
        self._voip_login_delivery: str = "小号的 Telegram 客户端（或短信）"
        self._voip_login_code_buf: str = ""
        self._voip_login_code_msg_id: int | None = None
        self._voip_qr_msgs: list[int] = []
        self._voip_password_msgs: list[int] = []
        self._voip_qr_task: asyncio.Task | None = None

        # Active single-line P2P call context between voip_user and owner_id
        self._active_voip_call: dict[str, Any] | None = None
        self._seen_tg_call_ids: deque[int] = deque(maxlen=64)
        self._voip_ready_holds: int = 0
        self._voip_sessions: dict[str, VoipCallSession] = {}

    # ------------------------------------------------------------------ capability & readiness
    def _get_ntg_module(self) -> Any | None:
        if self._ntg_module_override is not _UNSET:
            return self._ntg_module_override
        if not self._ntg_checked:
            self._ntg_module_cached = _try_import_ntgcalls()
            self._ntg_checked = True
        return self._ntg_module_cached

    def _voip_ntg_available(self) -> bool:
        return self._get_ntg_module() is not None

    @property
    def voip_enabled(self) -> bool:
        if not self.cfg.telegram.has_mtproto or not self.cfg.bridge.voip_calls:
            return False
        saved = self.store.get("voip_enabled")
        if saved == "0":
            return False
        if saved == "1":
            return True
        return True

    @property
    def voip_ready(self) -> bool:
        return bool(
            self.voip_enabled
            and self._voip_authorized
            and self.voip_user is not None
            and self._voip_ntg_available()
            and self._voip_owner_peer is not None
        )

    def _effective_voip_video_codec(self) -> str:
        want = self.cfg.bridge.voip_video_codec
        if want == "off":
            return "off"
        if want == "h264" and ffmpeg_supports_libx264():
            return "h264"
        return "jpeg"

    def _voip_session_base(self) -> str:
        return str(self.cfg.data_dir / "voip")

    def _voip_session_exists(self) -> bool:
        if self._voip_client_injected:
            return self.voip_user is not None
        return (self.cfg.data_dir / "voip.session").is_file()

    def _ensure_voip_client(self) -> Any:
        if self.voip_user is not None:
            return self.voip_user
        tg = self.cfg.telegram
        if not tg.has_mtproto:
            return None
        client = TelegramClient(
            self._voip_session_base(),
            tg.api_id,
            tg.api_hash,
            proxy=self._voip_proxy,
            device_model="WeChat VoIP Bridge",
            system_version="Linux",
            app_version="1.22",
            flood_sleep_threshold=60,
            entity_cache_limit=128,
            connection_retries=None,
            retry_delay=5,
            auto_reconnect=True,
            raise_last_call_error=True,
        )
        if callable(self._voip_tune_session):
            self._voip_tune_session(client)
        self.voip_user = client
        self._voip_handlers_attached = False
        return client

    def _ensure_ntg(self) -> tuple[Any, Any]:
        ntg_mod = self._get_ntg_module()
        if ntg_mod is None:
            raise RuntimeError("ntgcalls is not installed")
        if self._ntg is None:
            loop = asyncio.get_running_loop()
            playback_mode = int(ntg_mod.StreamMode.PLAYBACK)
            inst = ntg_mod.NTgCalls()
            inst.on_signaling_data(
                lambda uid, data: _schedule_from_ntg(
                    loop, self._on_ntg_signaling_threadsafe, int(uid), bytes(data)
                )
            )

            def _on_frames_cb(uid: int, mode: int, dev: int, frames: Any) -> None:
                if int(mode) != playback_mode or not frames:
                    return
                copied: list[tuple[bytes, int, int, int]] = []
                for f in frames:
                    raw = getattr(f, "data", None)
                    if not raw:
                        continue
                    fd = getattr(f, "frame_data", None)
                    copied.append(
                        (
                            bytes(raw),
                            int(getattr(fd, "width", 0) or 0),
                            int(getattr(fd, "height", 0) or 0),
                            int(getattr(fd, "rotation", 0) or 0),
                        )
                    )
                if copied:
                    ctx = self._active_voip_call
                    sess = (
                        ctx.get("media_session")
                        if (not self._voip_closing and ctx is not None and ctx.get("user_id") == int(uid))
                        else None
                    )
                    mloop = getattr(sess, "media_loop", None) if sess is not None else None
                    if sess is not None and mloop is not None and mloop is not loop:
                        _schedule_from_ntg(mloop, sess.enqueue_ntg_frames, int(dev), copied)
                    else:
                        _schedule_from_ntg(loop, self._on_ntg_frames_threadsafe, int(uid), int(dev), copied)

            inst.on_frames(_on_frames_cb)
            def _on_remote_src_cb(uid: int, src: Any) -> None:
                snap = SimpleNamespace(
                    ssrc=int(getattr(src, "ssrc", 0) or 0),
                    state=int(getattr(src, "state", -1)),
                    device=int(getattr(src, "device", -1)),
                )
                _schedule_from_ntg(loop, self._on_ntg_remote_source_threadsafe, int(uid), snap)

            inst.on_remote_source_change(_on_remote_src_cb)
            if hasattr(inst, "on_connection_change"):
                def _on_conn_cb(uid: int, info: Any) -> None:
                    st = getattr(info, "state", info)
                    sname = str(getattr(st, "name", "") or "").upper()
                    _schedule_from_ntg(loop, self._on_ntg_conn_change_threadsafe, int(uid), sname)

                inst.on_connection_change(_on_conn_cb)
            self._ntg = inst
        return ntg_mod, self._ntg

    # ------------------------------------------------------------------ startup & teardown
    async def start_voip_if_authorized(self) -> None:
        if (
            not self.cfg.telegram.has_mtproto
            or not self._voip_ntg_available()
            or not self._voip_session_exists()
        ):
            return
        client = self._ensure_voip_client()
        if client is None:
            return
        try:
            if not client.is_connected():
                await client.connect()
            if not await client.is_user_authorized():
                await client.disconnect()
                return
            await self._activate_authorized_voip(notify_chat=None)
        except Exception as e:
            log.warning("Could not initialize secondary VoIP account session: %s", e)

    async def close_voip(self) -> None:
        self._voip_closing = True
        self._cancel_voip_qr_task()
        await self._cancel_and_wait_voip_restore_task()
        if self._active_voip_call is not None:
            await self._teardown_active_voip_call(discard_tg=True, reason="shutdown")
        for sess in list(self._voip_sessions.values()):
            with contextlib.suppress(Exception):
                await sess.close()
        self._voip_sessions.clear()
        if self._voip_run_task is not None and not self._voip_run_task.done():
            if self._voip_run_task is not asyncio.current_task():
                self._voip_run_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._voip_run_task
        self._voip_run_task = None
        if self.voip_user is not None and hasattr(self.voip_user, "is_connected") and self.voip_user.is_connected():
            with contextlib.suppress(Exception):
                await self.voip_user.disconnect()

    async def _voip_run_loop(self) -> None:
        client = self.voip_user
        if client is None or not hasattr(client, "run_until_disconnected"):
            return
        try:
            await client.run_until_disconnected()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("Secondary VoIP client disconnected unexpectedly: %s", e)

    def _attach_voip_handlers(self) -> None:
        if self._voip_handlers_attached or self.voip_user is None:
            return
        self.voip_user.add_event_handler(
            self._on_voip_private_message,
            events.NewMessage(incoming=True, func=lambda e: e.is_private),
        )
        self.voip_user.add_event_handler(
            self._on_voip_raw_update,
            events.Raw((types.UpdatePhoneCall, types.UpdatePhoneCallSignalingData)),
        )
        self._voip_handlers_attached = True

    async def _activate_authorized_voip(self, *, notify_chat: int | None) -> bool:
        """Validate `voip_user` != `owner_id`, attach handlers, pair mutual contacts, and cache owner peer."""
        client = self.voip_user
        if client is None:
            return False
        me = await client.get_me()
        if self.owner_id and getattr(me, "id", None) == self.owner_id:
            with contextlib.suppress(Exception):
                await client.log_out()
            if hasattr(client, "is_connected") and client.is_connected():
                with contextlib.suppress(Exception):
                    await client.disconnect()
            self._remove_voip_session_files()
            self._voip_authorized = False
            self.voip_me = None
            self._voip_owner_peer = None
            self._voip_orig_profile = None
            self._set_voip_profile_dirty(False)
            self.store.set("voip_orig_profile", "")
            if not self._voip_client_injected:
                self.voip_user = None
                self._voip_handlers_attached = False
            if notify_chat is not None:
                await self.bot.send_message(
                    notify_chat,
                    "⚠️ <b>登录被拒绝</b>：你登录的是当前桥接<b>主号自己</b>。\n"
                    "Telegram 协议禁止自己给自己打电话，请使用<b>第二个 Telegram 用户账号</b>作为话务小号重新登录：",
                    parse_mode="html",
                    buttons=self._voip_unauth_buttons(),
                )
            return False

        self.voip_me = me
        self._voip_authorized = True
        cur_prof = self._extract_voip_profile(me)
        self._last_voip_profile = cur_prof
        was_dirty = self.store.get("voip_profile_dirty") == "1"
        saved_orig = self._load_saved_voip_orig_profile()
        if was_dirty and saved_orig is not None:
            self._voip_orig_profile = saved_orig
            if cur_prof != saved_orig:
                self._voip_profile_dirty = True
            else:
                self._set_voip_profile_dirty(False)
        else:
            if cur_prof[0]:
                self._save_voip_orig_profile(cur_prof)
            self._set_voip_profile_dirty(False)

        self._attach_voip_handlers()
        if self._voip_run_task is None or self._voip_run_task.done():
            self._voip_run_task = self._spawn_bg(self._voip_run_loop())

        await self._resolve_or_pair_voip_owner_peer()
        if self._voip_profile_dirty:
            self._schedule_voip_profile_restore()
        log.info(
            "Secondary VoIP account ready: %s (id=%s, owner_peer=%s)",
            utils.get_display_name(me),
            getattr(me, "id", None),
            self._voip_owner_peer is not None,
        )
        return True

    def _remove_voip_session_files(self) -> None:
        if self._voip_client_injected:
            return
        base = self._voip_session_base()
        for suffix in (".session", ".session-journal", ".session-wal", ".session-shm"):
            with contextlib.suppress(OSError):
                os.remove(base + suffix)

    async def _resolve_or_pair_voip_owner_peer(self) -> None:
        if not self.owner_id or self.voip_user is None:
            return
        # 1) Direct entity cache on voip_user
        try:
            ent = await self.voip_user.get_input_entity(self.owner_id)
            ah = getattr(ent, "access_hash", None)
            if ah is not None:
                self._set_voip_owner_access_hash(int(ah))
                return
        except Exception:
            pass

        # 2) Stored access_hash from previous pairing / DM
        saved_ah = self.store.get("voip_owner_access_hash")
        if saved_ah and saved_ah.lstrip("-").isdigit():
            self._voip_owner_peer = types.InputUser(user_id=self.owner_id, access_hash=int(saved_ah))

        # 3) Groups mode (`self.user` online): mutual contact import/addition between main account & voip account
        if not self.bot_only and self.user is not None:
            await self._pair_voip_mutual_contacts()

    def _set_voip_owner_access_hash(self, access_hash: int) -> None:
        if not self.owner_id:
            return
        self._voip_owner_peer = types.InputUser(user_id=self.owner_id, access_hash=int(access_hash))
        self.store.set("voip_owner_access_hash", str(int(access_hash)))

    async def _pair_voip_mutual_contacts(self) -> None:
        if self.user is None or self.voip_user is None or not self.owner_id:
            return
        try:
            owner_me = getattr(self, "me", None) or await self.user.get_me()
        except Exception:
            owner_me = None
        voip_me = self.voip_me

        # A) voip_user adds owner
        if owner_me is not None:
            owner_phone = str(getattr(owner_me, "phone", "") or "").strip().lstrip("+")
            owner_name = utils.get_display_name(owner_me) or "Owner"
            if owner_phone:
                try:
                    res = await self.voip_user(
                        functions.contacts.ImportContactsRequest(
                            contacts=[
                                types.InputPhoneContact(
                                    client_id=1,
                                    phone=f"+{owner_phone}",
                                    first_name=owner_name[:64],
                                    last_name="",
                                )
                            ]
                        )
                    )
                    for u in getattr(res, "users", None) or ():
                        if getattr(u, "id", None) == self.owner_id and getattr(u, "access_hash", None) is not None:
                            self._set_voip_owner_access_hash(int(u.access_hash))
                            break
                except Exception as e:
                    log.debug("voip_user ImportContactsRequest for owner failed: %s", e)
            if self._voip_owner_peer is None and getattr(owner_me, "username", None):
                try:
                    ent = await self.voip_user.get_input_entity(owner_me.username)
                    ah = getattr(ent, "access_hash", None)
                    if ah is not None:
                        self._set_voip_owner_access_hash(int(ah))
                        await self.voip_user(
                            functions.contacts.AddContactRequest(
                                id=types.InputUser(user_id=self.owner_id, access_hash=int(ah)),
                                first_name=owner_name[:64],
                                last_name="",
                                phone="",
                            )
                        )
                except Exception as e:
                    log.debug("voip_user AddContactRequest by username failed: %s", e)

        # B) self.user adds voip_user so owner's "My Contacts" call privacy immediately trusts voip_user
        if voip_me is not None and callable(self.user):
            voip_phone = str(getattr(voip_me, "phone", "") or "").strip().lstrip("+")
            orig_disp = " ".join(p for p in (self._voip_orig_profile or ()) if p).strip()
            voip_name = orig_disp or utils.get_display_name(voip_me) or "WeChat VoIP"
            if voip_phone:
                try:
                    await self.user(
                        functions.contacts.ImportContactsRequest(
                            contacts=[
                                types.InputPhoneContact(
                                    client_id=2,
                                    phone=f"+{voip_phone}",
                                    first_name=voip_name[:64],
                                    last_name="",
                                )
                            ]
                        )
                    )
                except Exception as e:
                    log.debug("user ImportContactsRequest for voip_user failed: %s", e)
            elif getattr(voip_me, "username", None) and hasattr(self.user, "get_input_entity"):
                try:
                    vent = await self.user.get_input_entity(voip_me.username)
                    await self.user(
                        functions.contacts.AddContactRequest(
                            id=vent,
                            first_name=voip_name[:64],
                            last_name="",
                            phone="",
                        )
                    )
                except Exception as e:
                    log.debug("user AddContactRequest for voip_user failed: %s", e)

    async def _on_voip_private_message(self, event) -> None:
        if not self.owner_id or getattr(event, "sender_id", None) != self.owner_id:
            return
        was_missing = self._voip_owner_peer is None
        ah = getattr(getattr(event, "sender", None), "access_hash", None)
        if ah is None and hasattr(event, "get_input_sender"):
            with contextlib.suppress(Exception):
                inp = await event.get_input_sender()
                ah = getattr(inp, "access_hash", None)
        if ah is None and self.voip_user is not None:
            with contextlib.suppress(Exception):
                inp = await self.voip_user.get_input_entity(self.owner_id)
                ah = getattr(inp, "access_hash", None)
        if ah is not None:
            self._set_voip_owner_access_hash(int(ah))
            if was_missing:
                await self.notify(
                    "✅ <b>话务呼叫通道已激活</b>\n已获取主号呼叫凭证，现在微信来电和 <code>/call</code> 均可使用原生 Telegram VoIP 通话。",
                    parse_mode="html",
                )

    # ------------------------------------------------------------------ dynamic caller profile update & restore
    @staticmethod
    def _extract_voip_profile(user: Any) -> tuple[str, str]:
        fn = str(getattr(user, "first_name", "") or "").strip()[:64]
        ln = str(getattr(user, "last_name", "") or "").strip()[:64]
        return (fn, ln)

    def _save_voip_orig_profile(self, profile: tuple[str, str]) -> None:
        self._voip_orig_profile = profile
        self.store.set("voip_orig_profile", json.dumps([profile[0], profile[1]], ensure_ascii=False))

    def _load_saved_voip_orig_profile(self) -> tuple[str, str] | None:
        raw = self.store.get("voip_orig_profile")
        if not raw:
            return None
        try:
            arr = json.loads(raw)
        except Exception:
            return None
        if (
            isinstance(arr, list)
            and len(arr) == 2
            and isinstance(arr[0], str)
            and isinstance(arr[1], str)
            and arr[0].strip()
        ):
            return (arr[0].strip()[:64], arr[1].strip()[:64])
        return None

    def _set_voip_profile_dirty(self, dirty: bool) -> None:
        self._voip_profile_dirty = dirty
        self.store.set("voip_profile_dirty", "1" if dirty else "")

    def _cancel_voip_restore_task(self) -> asyncio.Task | None:
        t = self._voip_restore_task
        self._voip_restore_task = None
        if t is not None and not t.done() and t is not asyncio.current_task():
            t.cancel()
        return t

    async def _cancel_and_wait_voip_restore_task(self) -> None:
        t = self._cancel_voip_restore_task()
        if t is not None and t is not asyncio.current_task():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

    async def _apply_voip_profile_rpc(self, target: tuple[str, str]) -> bool:
        if not self._voip_authorized or self.voip_user is None:
            return False
        fn, ln = target
        try:
            res = await asyncio.wait_for(
                self.voip_user(functions.account.UpdateProfileRequest(first_name=fn, last_name=ln)),
                timeout=_PROFILE_RPC_TIMEOUT_SECONDS,
            )
            if isinstance(res, types.User):
                self.voip_me = res
            self._last_voip_profile = target
            self._last_voip_profile_at = time.monotonic()
            return True
        except errors.FloodWaitError as e:
            wait_s = max(1, int(getattr(e, "seconds", 60) or 60))
            self._voip_profile_flood_until = time.monotonic() + wait_s
            log.info("VoIP dynamic profile rename rate-limited for %ds; keeping current profile name", wait_s)
            return False
        except Exception as e:
            log.debug("VoIP dynamic profile rename skipped (%s)", e)
            return False

    async def update_voip_profile(self, first_name: str, last_name: str = "") -> bool:
        """Best-effort rate-limited rename of `voip_user` before placing a call; never raises or blocks >2.5s."""
        self._cancel_voip_restore_task()
        if (
            not self.cfg.bridge.voip_dynamic_name
            or not self._voip_authorized
            or self.voip_user is None
        ):
            return False
        if self._voip_orig_profile is None and self.voip_me is not None:
            cur = self._extract_voip_profile(self.voip_me)
            if cur[0]:
                self._save_voip_orig_profile(cur)
        fn = (first_name or "📞 微信语音").strip()[:64]
        ln = (last_name or "").strip()[:64]
        target = (fn, ln)
        if self._last_voip_profile == target:
            return True
        now = time.monotonic()
        if now < self._voip_profile_flood_until:
            return False
        if (now - self._last_voip_profile_at) < _PROFILE_MIN_INTERVAL_SECONDS:
            return False
        ok = await self._apply_voip_profile_rpc(target)
        if ok:
            self._set_voip_profile_dirty(self._voip_orig_profile is not None and target != self._voip_orig_profile)
        return ok

    def _schedule_voip_profile_restore(self) -> None:
        if (
            self._voip_closing
            or not self._voip_authorized
            or self.voip_user is None
            or not self.cfg.bridge.voip_dynamic_name
            or not self.cfg.bridge.voip_restore_name
            or not self._voip_profile_dirty
        ):
            return
        orig = self._voip_orig_profile
        if not orig or not orig[0]:
            return
        if self._last_voip_profile == orig:
            self._set_voip_profile_dirty(False)
            return
        if self._voip_restore_task is not None and not self._voip_restore_task.done():
            return
        self._voip_restore_task = self._spawn_bg(self._run_voip_profile_restore())

    async def _run_voip_profile_restore(self) -> None:
        try:
            for _ in range(3):
                now = time.monotonic()
                ready_at = max(
                    self._voip_profile_flood_until,
                    self._last_voip_profile_at + _PROFILE_MIN_INTERVAL_SECONDS,
                )
                if ready_at > now:
                    await asyncio.sleep(ready_at - now)
                if (
                    self._voip_closing
                    or not self._voip_authorized
                    or self.voip_user is None
                    or not self.cfg.bridge.voip_dynamic_name
                    or not self.cfg.bridge.voip_restore_name
                    or self._active_voip_call is not None
                ):
                    return
                orig = self._voip_orig_profile
                if not orig or not orig[0]:
                    return
                if self._last_voip_profile == orig:
                    self._set_voip_profile_dirty(False)
                    return
                flood_before = self._voip_profile_flood_until
                if await self._apply_voip_profile_rpc(orig):
                    self._set_voip_profile_dirty(False)
                    return
                if self._voip_profile_flood_until <= flood_before:
                    return
        except asyncio.CancelledError:
            raise
        finally:
            if self._voip_restore_task is asyncio.current_task():
                self._voip_restore_task = None

    # ------------------------------------------------------------------ /voip bot command & login wizard
    @staticmethod
    def _voip_unauth_buttons() -> list[list]:
        return [[
            Button.inline("💬 验证码登录（推荐）", b"voip:phone"),
            Button.inline("📷 扫码登录", b"voip:qr"),
        ]]

    def _voip_panel_view(self) -> tuple[str, list[list] | None]:
        if not self.cfg.telegram.has_mtproto:
            return (
                "📞 <b>原生 Telegram VoIP 话务桥接</b>\n\n"
                "⚠️ 当前运行在纯 Bot API 模式（未配置 <code>TG_API_ID</code> 与 <code>TG_API_HASH</code>）。\n"
                "原生 VoIP 需要登录第二个 Telegram 用户账号作为话务小号，请先在 <code>.env</code> 中填写 "
                "<code>TG_API_ID</code> 与 <code>TG_API_HASH</code> 后重启。",
                None,
            )
        if not self._voip_ntg_available():
            return (
                "📞 <b>原生 Telegram VoIP 话务桥接</b>\n\n"
                "⚠️ 当前运行环境未安装 <code>ntgcalls</code> C++ WebRTC 引擎。\n"
                "请执行 <code>pip install &quot;ntgcalls&gt;=3.0,&lt;4&quot;</code>（官方 Docker 镜像已内置）后重启。",
                None,
            )
        if not self._voip_authorized or self.voip_me is None:
            return (
                "📞 <b>原生 Telegram VoIP 话务桥接（未绑定小号）</b>\n\n"
                "登录<b>第二个 Telegram 用户账号</b>作为「话务桥接小号」后，微信 1v1 语音、群语音、1v1 视频与群视频来电将直接发起系统级 "
                "Telegram 原生呼叫（支持 <b>iOS CallKit / Android 锁屏全屏响铃、蓝牙耳机接听、贴耳息屏与原生画中画悬浮窗</b>）。\n\n"
                "• <b>💬 验证码登录（单台手机推荐）</b>：点按数字按钮输入小号收到的验证码，不发聊天文字防泄露作废。\n"
                "• <b>📷 扫码登录</b>：直接用已登录小号的手机 Telegram 扫码。",
                self._voip_unauth_buttons(),
            )

        me = self.voip_me
        name = _esc(utils.get_display_name(me) or str(getattr(me, "id", "")))
        uname = getattr(me, "username", None)
        handle = f" (@{_esc(uname)})" if uname else ""
        uid = getattr(me, "id", "-")
        vcodec = self._effective_voip_video_codec()
        h264_label = _VOIP_H264_QUALITY_TIERS.get(
            getattr(self.cfg.bridge, "voip_video_quality", "720p"),
            _VOIP_H264_QUALITY_TIERS["720p"],
        )[3]
        vcodec_label = {
            "h264": f"{h264_label}；群视频 640×480@15fps 宫格",
            "jpeg": "标清 MJPEG（640×480@15fps，含群视频宫格）",
            "off": "已关闭（视频走 Mini App）",
        }[vcodec]
        enabled = self.voip_enabled
        if self._voip_owner_peer is None:
            state_line = "🟡 <b>待激活呼叫通道</b>（请用你的主号给该小号发任意一条私聊消息）"
        elif enabled:
            state_line = "🟢 <b>已就绪</b>（1v1 语音 / 群语音混音 / 1v1 与群视频）"
        else:
            state_line = "⏸ <b>已暂停</b>（来电仅推送聊天卡片）"

        lines = [
            "📞 <b>原生 Telegram VoIP 话务桥接</b>\n",
            f"话务小号：<b>{name}</b>{handle} · <code>{uid}</code>",
            f"当前状态：{state_line}",
            f"原生视频：{vcodec_label}",
            "\n💡 <i>提醒：建议在主号「设置 → 隐私与安全 → 通话」中将话务小号加入「总是允许 (Always Allow)」。</i>",
        ]
        rows: list[list] = []
        if self._voip_owner_peer is None and uname:
            rows.append([Button.url(f"💬 打开 @{uname} 发送一条消息激活", f"https://t.me/{uname}")])
        if self._voip_owner_peer is not None:
            rows.append([Button.inline("🔔 测试响铃（15 秒）", b"voip:test")])
        toggle_label = "⏸ 暂停原生呼叫" if enabled else "▶️ 开启原生呼叫"
        rows.append([
            Button.inline(toggle_label, b"voip:toggle"),
            Button.inline("🚪 退出并解绑小号", b"voip:logout"),
        ])
        return "\n".join(lines), rows

    async def cmd_voip(self, event, arg: str = "") -> None:
        self._cancel_voip_qr_task()
        self._voip_login_step = None
        self._voip_login_code_buf = ""
        chat_id = getattr(event, "chat_id", None) or self.owner_id
        if chat_id:
            await self._clear_voip_password_msgs(chat_id)
        sub = (arg or "").strip().lower()
        if sub in ("on", "enable") and self._voip_authorized:
            self.store.set("voip_enabled", "1")
        elif sub in ("off", "disable", "pause") and self._voip_authorized:
            self.store.set("voip_enabled", "0")
        elif sub == "test" and self.voip_ready:
            await event.reply("🔔 正在通过话务小号向你的主号发起测试呼叫…")
            await self.start_voip_test_ring()
            return
        elif sub in ("logout", "unbind") and self._voip_authorized:
            await self._logout_voip_account()
            text, btns = self._voip_panel_view()
            await event.reply("✅ 已退出并解绑话务小号。\n\n" + text, parse_mode="html", buttons=btns)
            return
        elif (
            not sub
            and self._voip_authorized
            and self.voip_user is not None
            and self._active_voip_call is None
            and not self._voip_profile_dirty
        ):
            with contextlib.suppress(Exception):
                me = await asyncio.wait_for(self.voip_user.get_me(), timeout=_PROFILE_RPC_TIMEOUT_SECONDS)
                if me is not None:
                    self.voip_me = me
                    cur_prof = self._extract_voip_profile(me)
                    self._last_voip_profile = cur_prof
                    if cur_prof[0]:
                        self._save_voip_orig_profile(cur_prof)
        text, btns = self._voip_panel_view()
        await event.reply(text, parse_mode="html", buttons=btns)

    async def _edit_or_send_voip(self, event, text: str, buttons=None) -> Any:
        if hasattr(event, "edit"):
            try:
                return await event.edit(text, parse_mode="html", buttons=buttons)
            except errors.MessageNotModifiedError:
                return None
            except Exception:
                pass
        chat_id = getattr(event, "chat_id", None) or self.owner_id
        return await self.bot.send_message(chat_id, text, parse_mode="html", buttons=buttons)

    async def on_voip_callback(self, event, action: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        if action == "panel" or action == "cancel":
            self._cancel_voip_qr_task()
            self._voip_login_step = None
            self._voip_login_code_buf = ""
            await event.answer()
            await self._clear_voip_qr_msgs(event.chat_id)
            await self._clear_voip_password_msgs(event.chat_id, keep_msg_id=getattr(event, "message_id", None))
            text, btns = self._voip_panel_view()
            await self._edit_or_send_voip(event, text, buttons=btns)
            return
        if action == "toggle":
            if not self._voip_authorized:
                await event.answer("请先登录话务小号", alert=True)
                return
            new_val = "0" if self.voip_enabled else "1"
            self.store.set("voip_enabled", new_val)
            await event.answer("已开启原生 VoIP 呼叫" if new_val == "1" else "已暂停原生 VoIP 呼叫")
            text, btns = self._voip_panel_view()
            await self._edit_or_send_voip(event, text, buttons=btns)
            return
        if action == "logout":
            await event.answer("正在解绑话务小号…")
            await self._logout_voip_account()
            text, btns = self._voip_panel_view()
            await self._edit_or_send_voip(event, "✅ 已退出并解绑话务小号。\n\n" + text, buttons=btns)
            return
        if action == "test":
            if not self._voip_authorized or self._voip_owner_peer is None:
                await event.answer("话务通道尚未就绪，请先完成登录与激活", alert=True)
                return
            if self._active_voip_call is not None:
                await event.answer("当前已有正在进行的通话", alert=True)
                return
            await event.answer("正在呼叫你的主号…")
            await self.start_voip_test_ring()
            return
        if action == "phone":
            if not self.cfg.telegram.has_mtproto or not self._voip_ntg_available():
                await event.answer("当前环境未满足原生 VoIP 依赖", alert=True)
                return
            self._cancel_voip_qr_task()
            await self._clear_voip_qr_msgs(event.chat_id)
            await self._clear_voip_password_msgs(event.chat_id, keep_msg_id=getattr(event, "message_id", None))
            self._voip_login_code_buf = ""
            self._voip_login_step = "phone"
            await event.answer()
            await self._edit_or_send_voip(
                event,
                "📱 <b>话务小号登录 · 第 1 步：输入小号手机号</b>\n\n"
                "请直接回复<b>第二个 Telegram 账号（话务小号）</b>带国家码的手机号（例如 <code>+15550001111</code> 或 <code>+8613800000000</code>）。\n\n"
                "⚠️ <i>请勿填写你当前正在使用的主号手机号。</i>",
                buttons=[[
                    Button.inline("📷 改用扫码登录", b"voip:qr"),
                    Button.inline("✖️ 取消", b"voip:cancel"),
                ]],
            )
            return
        if action == "qr":
            if not self.cfg.telegram.has_mtproto or not self._voip_ntg_available():
                await event.answer("当前环境未满足原生 VoIP 依赖", alert=True)
                return
            await event.answer("正在生成话务小号登录二维码…")
            self._cancel_voip_qr_task()
            await self._clear_voip_password_msgs(event.chat_id)
            self._voip_login_step = "qr"
            self._voip_qr_task = self._spawn_bg(self._run_voip_qr_login(event.chat_id))
            return
        if action == "resend":
            if not self._voip_login_phone:
                await event.answer("请先输入小号手机号", alert=True)
                return
            await event.answer("正在重新发送验证码…")
            await self._send_voip_code(event.chat_id, self._voip_login_phone)
            return
        if action.startswith("k:"):
            await self._on_voip_code_key(event, action[2:])
            return
        await event.answer()

    async def on_voip_login_input(self, event, text: str) -> bool:
        """Handle owner private text replies while `_voip_login_step` is active. Returns True if consumed."""
        step = self._voip_login_step
        if step is None:
            return False
        if step == "phone":
            phone = re.sub(r"[^\d+]", "", text)
            if not re.fullmatch(r"\+?\d{6,16}", phone):
                await event.reply(
                    "手机号格式不对，请带上国家码，例如 <code>+15550001111</code>",
                    parse_mode="html",
                )
                return True
            if not phone.startswith("+"):
                phone = "+" + phone
            await self._send_voip_code(event.chat_id, phone)
            return True
        if step == "code":
            code = re.sub(r"\D", "", text)
            await self._delete_quietly(event)
            if not 4 <= len(code) <= 8:
                await self._send_voip_code_keypad(event.chat_id, notice="⚠️ 请输入 4-8 位数字验证码：")
                return True
            await self._submit_voip_code(event.chat_id, code)
            return True
        if step == "password":
            await self._delete_quietly(event)
            client = self._ensure_voip_client()
            if client is None:
                self._voip_login_step = None
                await self._clear_voip_password_msgs(event.chat_id)
                return True
            try:
                await client.sign_in(password=text)
            except errors.PasswordHashInvalidError:
                msg = await self.bot.send_message(
                    event.chat_id,
                    "⚠️ 两步验证密码不正确，请重新发送密码：",
                    buttons=[[Button.inline("✖️ 取消登录", b"voip:cancel")]],
                )
                self._remember_voip_password_msg(msg)
                return True
            await self._finish_voip_interactive_login(event.chat_id)
            return True
        return False

    async def _send_voip_code(self, chat_id: int, phone: str) -> None:
        client = self._ensure_voip_client()
        if client is None:
            return
        if not client.is_connected():
            await client.connect()
        try:
            sent = await client.send_code_request(phone)
        except errors.FloodWaitError as e:
            await self.bot.send_message(
                chat_id,
                f"⏳ 请求太频繁，Telegram 要求等待 {e.seconds} 秒后再试。",
                buttons=[[Button.inline("🔄 重试手机号", b"voip:phone"), Button.inline("📷 改用扫码", b"voip:qr")]],
            )
            return
        except (errors.PhoneNumberInvalidError, errors.PhoneNumberBannedError) as e:
            await self.bot.send_message(
                chat_id,
                f"⚠️ 这个手机号无法登录（{type(e).__name__}），请检查后重试。",
                buttons=[[Button.inline("📱 重新输入手机号", b"voip:phone"), Button.inline("📷 改用扫码", b"voip:qr")]],
            )
            return
        self._voip_login_phone = phone
        self._voip_login_code_hash = getattr(sent, "phone_code_hash", None)
        self._voip_login_delivery = _describe_code_delivery(sent)
        self._voip_login_code_buf = ""
        self._voip_login_step = "code"
        await self._send_voip_code_keypad(chat_id)

    def _voip_code_prompt_text(self, notice: str = "") -> str:
        slots = " ".join(list(self._voip_login_code_buf) + ["_"] * max(0, 5 - len(self._voip_login_code_buf)))
        head = f"{notice}\n\n" if notice else ""
        return (
            f"{head}"
            "📩 <b>话务小号登录 · 第 2 步：输入验证码</b>\n"
            f"已发送至：{html.escape(self._voip_login_delivery)}（<code>{html.escape(self._voip_login_phone)}</code>）\n\n"
            "请点按下方<b>数字键盘</b>输入小号收到的验证码（不发聊天消息，防泄露作废）：\n"
            f"当前输入：<code>{slots}</code>"
        )

    def _voip_keypad_buttons(self) -> list[list]:
        return build_code_keypad_buttons(b"voip", self._voip_login_code_buf, cancel_data=b"voip:cancel")

    async def _send_voip_code_keypad(self, chat_id: int, notice: str = "") -> None:
        msg = await self.bot.send_message(
            chat_id,
            self._voip_code_prompt_text(notice),
            parse_mode="html",
            buttons=self._voip_keypad_buttons(),
        )
        self._voip_login_code_msg_id = getattr(msg, "id", None)

    async def _refresh_voip_code_keypad(self, event, notice: str = "") -> None:
        text = self._voip_code_prompt_text(notice)
        btns = self._voip_keypad_buttons()
        if hasattr(event, "edit"):
            try:
                await event.edit(text, parse_mode="html", buttons=btns)
                return
            except errors.MessageNotModifiedError:
                return
            except Exception:
                pass
        if self._voip_login_code_msg_id:
            try:
                await self.bot.edit_message(
                    event.chat_id, self._voip_login_code_msg_id, text, parse_mode="html", buttons=btns
                )
                return
            except Exception:
                pass
        await self._send_voip_code_keypad(event.chat_id, notice)

    async def _on_voip_code_key(self, event, key: str) -> None:
        if self._voip_login_step != "code":
            await event.answer("当前不在验证码输入阶段", alert=True)
            return
        if key == "noop":
            await event.answer("请先在键盘上输入至少 4 位验证码")
            return
        if key == "submit":
            if not 4 <= len(self._voip_login_code_buf) <= 8:
                await event.answer("请先输入 4-8 位验证码", alert=True)
                return
            await event.answer("正在验证登录…")
            code = self._voip_login_code_buf
            self._voip_login_code_buf = ""
            await self._submit_voip_code(event.chat_id, code, keypad_event=event)
            return
        if key == "back":
            if not self._voip_login_code_buf:
                await event.answer("当前没有已输入的数字")
                return
            self._voip_login_code_buf = self._voip_login_code_buf[:-1]
        elif key == "clear":
            if not self._voip_login_code_buf:
                await event.answer("输入框已是空的")
                return
            self._voip_login_code_buf = ""
        elif len(key) == 1 and key.isdigit():
            if len(self._voip_login_code_buf) >= 8:
                await event.answer("验证码最多 8 位")
                return
            self._voip_login_code_buf += key
        else:
            await event.answer()
            return
        await event.answer()
        await self._refresh_voip_code_keypad(event)

    async def _clear_voip_keypad(self, chat_id: int, status_text: str, keypad_event=None) -> None:
        if keypad_event is not None and hasattr(keypad_event, "edit"):
            try:
                await keypad_event.edit(status_text, buttons=None)
                self._voip_login_code_msg_id = None
                return
            except Exception:
                pass
        if self._voip_login_code_msg_id:
            with contextlib.suppress(Exception):
                await self.bot.edit_message(chat_id, self._voip_login_code_msg_id, status_text, buttons=None)
            self._voip_login_code_msg_id = None

    async def _submit_voip_code(self, chat_id: int, code: str, keypad_event=None) -> None:
        client = self._ensure_voip_client()
        if client is None:
            return
        sign_kw: dict[str, Any] = {"phone": self._voip_login_phone, "code": code}
        if self._voip_login_code_hash:
            sign_kw["phone_code_hash"] = self._voip_login_code_hash
        try:
            await client.sign_in(**sign_kw)
        except errors.SessionPasswordNeededError:
            self._voip_login_step = "password"
            self._voip_login_code_buf = ""
            await self._clear_voip_keypad(chat_id, "✅ 验证码校验通过。", keypad_event=keypad_event)
            msg = await self.bot.send_message(
                chat_id,
                "🔐 <b>话务小号登录 · 第 3 步：输入两步验证密码</b>\n请直接发送该小号的两步验证密码（读取后会立即删除消息）：",
                parse_mode="html",
                buttons=[[Button.inline("✖️ 取消登录", b"voip:cancel")]],
            )
            self._remember_voip_password_msg(msg)
            return
        except errors.PhoneCodeInvalidError:
            self._voip_login_code_buf = ""
            notice = "⚠️ 验证码不正确，请重新输入："
            if keypad_event is not None:
                await self._refresh_voip_code_keypad(keypad_event, notice=notice)
            else:
                await self._send_voip_code_keypad(chat_id, notice=notice)
            return
        except (errors.PhoneCodeExpiredError, errors.SendCodeUnavailableError):
            self._voip_login_step = "phone"
            self._voip_login_code_buf = ""
            msg = "⏱ 验证码已失效，请重新获取或更换手机号。"
            btns = [
                [Button.inline("🔄 重发验证码", b"voip:resend"), Button.inline("📱 换手机号", b"voip:phone")],
                [Button.inline("📷 改用扫码登录", b"voip:qr")],
            ]
            await self._edit_or_send_voip(keypad_event or SimpleNamespace(chat_id=chat_id), msg, buttons=btns)
            return
        await self._clear_voip_keypad(chat_id, "✅ 验证码校验通过，正在校验话务小号…", keypad_event=keypad_event)
        await self._finish_voip_interactive_login(chat_id)

    def _cancel_voip_qr_task(self) -> None:
        if self._voip_qr_task and not self._voip_qr_task.done() and self._voip_qr_task is not asyncio.current_task():
            self._voip_qr_task.cancel()
        self._voip_qr_task = None

    async def _clear_voip_qr_msgs(self, chat_id: int) -> None:
        if self._voip_qr_msgs:
            with contextlib.suppress(Exception):
                await self.bot.delete_messages(chat_id, list(self._voip_qr_msgs))
            self._voip_qr_msgs.clear()

    def _remember_voip_password_msg(self, msg: Any) -> None:
        mid = getattr(msg, "id", None)
        if mid is not None and mid not in self._voip_password_msgs:
            self._voip_password_msgs.append(mid)

    async def _clear_voip_password_msgs(self, chat_id: int, *, keep_msg_id: int | None = None) -> None:
        if not self._voip_password_msgs:
            return
        ids = [mid for mid in self._voip_password_msgs if mid != keep_msg_id]
        self._voip_password_msgs.clear()
        if ids:
            with contextlib.suppress(Exception):
                await self.bot.delete_messages(chat_id, ids)

    async def _run_voip_qr_login(self, chat_id: int) -> None:
        client = self._ensure_voip_client()
        if client is None:
            return
        try:
            if not client.is_connected():
                await client.connect()
            qr = await client.qr_login()
            qr_btns = [[
                Button.inline("💬 改用验证码登录", b"voip:phone"),
                Button.inline("✖️ 取消", b"voip:cancel"),
            ]]
            for _ in range(6):
                await self._clear_voip_qr_msgs(chat_id)
                qr_img = await asyncio.to_thread(qr_png, qr.url)
                msg = await self.bot.send_file(
                    chat_id,
                    qr_img,
                    caption="📱 请用<b>已登录话务小号</b>的手机 Telegram「设置 → 设备 → 关联桌面设备」扫描此二维码（请勿用主号扫描）。",
                    parse_mode="html",
                    buttons=qr_btns,
                )
                if getattr(msg, "id", None) is not None:
                    self._voip_qr_msgs.append(msg.id)
                timeout = max(5.0, qr.expires.timestamp() - time.time())
                try:
                    await qr.wait(timeout=timeout)
                    await self._clear_voip_qr_msgs(chat_id)
                    await self._finish_voip_interactive_login(chat_id)
                    return
                except asyncio.TimeoutError:
                    await qr.recreate()
            await self._clear_voip_qr_msgs(chat_id)
            self._voip_login_step = None
            await self.bot.send_message(
                chat_id, "⏱ 二维码已过期，请重新选择登录方式：", buttons=self._voip_unauth_buttons()
            )
        except errors.SessionPasswordNeededError:
            await self._clear_voip_qr_msgs(chat_id)
            self._voip_login_step = "password"
            msg = await self.bot.send_message(
                chat_id,
                "🔐 <b>已扫码确认，请输入话务小号的两步验证密码</b>\n我读取后会立即删除你的消息：",
                parse_mode="html",
                buttons=[[Button.inline("✖️ 取消登录", b"voip:cancel")]],
            )
            self._remember_voip_password_msg(msg)
        except asyncio.CancelledError:
            await self._clear_voip_qr_msgs(chat_id)
            raise
        except Exception as e:
            log.exception("VoIP QR login failed")
            await self._clear_voip_qr_msgs(chat_id)
            self._voip_login_step = None
            await self.bot.send_message(
                chat_id,
                f"⚠️ 话务小号扫码登录出错：{html.escape(str(e))}",
                parse_mode="html",
                buttons=self._voip_unauth_buttons(),
            )

    async def _finish_voip_interactive_login(self, chat_id: int) -> None:
        self._voip_login_step = None
        self._voip_login_code_buf = ""
        self._voip_login_code_msg_id = None
        await self._clear_voip_qr_msgs(chat_id)
        await self._clear_voip_password_msgs(chat_id)
        ok = await self._activate_authorized_voip(notify_chat=chat_id)
        if not ok:
            return
        text, btns = self._voip_panel_view()
        await self.bot.send_message(
            chat_id,
            "✅ <b>话务桥接小号登录成功！</b>\n\n" + text,
            parse_mode="html",
            buttons=btns,
        )

    async def _logout_voip_account(self) -> None:
        self._cancel_voip_qr_task()
        await self._cancel_and_wait_voip_restore_task()
        if self._active_voip_call is not None:
            await self._teardown_active_voip_call(discard_tg=True, reason="logout")
        for sess in list(self._voip_sessions.values()):
            with contextlib.suppress(Exception):
                await sess.close()
        self._voip_sessions.clear()
        if (
            self._voip_authorized
            and self.voip_user is not None
            and self.cfg.bridge.voip_dynamic_name
            and self.cfg.bridge.voip_restore_name
            and self._voip_profile_dirty
            and self._voip_orig_profile
            and self._voip_orig_profile[0]
        ):
            now = time.monotonic()
            ready_at = max(
                self._voip_profile_flood_until,
                self._last_voip_profile_at + _PROFILE_MIN_INTERVAL_SECONDS,
            )
            if now >= ready_at:
                await self._apply_voip_profile_rpc(self._voip_orig_profile)
        if self._voip_run_task is not None and not self._voip_run_task.done():
            self._voip_run_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._voip_run_task
        self._voip_run_task = None
        if self.voip_user is not None:
            with contextlib.suppress(Exception):
                await self.voip_user.log_out()
            if hasattr(self.voip_user, "is_connected") and self.voip_user.is_connected():
                with contextlib.suppress(Exception):
                    await self.voip_user.disconnect()
        self._remove_voip_session_files()
        self._voip_authorized = False
        self.voip_me = None
        self._voip_owner_peer = None
        self._voip_orig_profile = None
        self._last_voip_profile = None
        self._set_voip_profile_dirty(False)
        self.store.set("voip_orig_profile", "")
        self.store.set("voip_owner_access_hash", "")
        if not self._voip_client_injected:
            self.voip_user = None
            self._voip_handlers_attached = False

    # ------------------------------------------------------------------ MTProto DH & Test Ring
    async def _get_voip_dh_config(self, ntg_mod: Any) -> Any:
        assert self.voip_user is not None
        ver = self._voip_dh_cache[2] if self._voip_dh_cache is not None else 0
        res = await self.voip_user(functions.messages.GetDhConfigRequest(version=ver, random_length=256))
        if isinstance(res, types.messages.DhConfig) or hasattr(res, "p"):
            g = int(res.g)
            p = bytes(res.p)
            ver = int(getattr(res, "version", ver))
            self._voip_dh_cache = (g, p, ver)
        elif self._voip_dh_cache is None:
            raise RuntimeError("Telegram returned DhConfigNotModified without cached DH parameters")
        g, p, _ = self._voip_dh_cache
        rnd = bytes(getattr(res, "random", b"") or os.urandom(256))
        return ntg_mod.DhConfig(g, p, rnd)

    def _build_phone_protocol(self, ntg_inst: Any) -> types.PhoneCallProtocol:
        proto = ntg_inst.get_protocol()
        return types.PhoneCallProtocol(
            min_layer=int(getattr(proto, "min_layer", 92)),
            max_layer=int(getattr(proto, "max_layer", 92)),
            udp_p2p=bool(getattr(proto, "udp_p2p", True)),
            udp_reflector=bool(getattr(proto, "udp_reflector", True)),
            library_versions=list(getattr(proto, "library_versions", None) or ["8.0.0"]),
        )

    async def start_voip_test_ring(self) -> bool:
        """Place a 15-second diagnostic voice call from `voip_user` to `owner_id` playing a soft chime on answer."""
        if (
            not self._voip_authorized
            or self.voip_user is None
            or not self._voip_ntg_available()
            or self._voip_owner_peer is None
            or self._active_voip_call is not None
            or not self.owner_id
        ):
            return False
        self._cancel_voip_restore_task()
        uid = int(self.owner_id)
        ctx: dict[str, Any] = {
            "mode": "test",
            "user_id": uid,
            "tg_call_id": None,
            "tg_access_hash": None,
            "protocol": None,
            "video": False,
            "accepted": False,
            "started_at": time.monotonic(),
            "tasks": set(),
        }
        self._active_voip_call = ctx
        created_ntg = False
        try:
            ntg_mod, ntg = self._ensure_ntg()
            await self.update_voip_profile("🔔 VoIP 测试响铃", "微信话务桥接")
            if self._active_voip_call is not ctx:
                return False
            audio_desc = ntg_mod.AudioDescription(ntg_mod.MediaSource.EXTERNAL, 16000, 1, "external", True)
            await ntg.create_p2p_call(uid)
            created_ntg = True
            await ntg.set_stream_sources(
                uid,
                ntg_mod.StreamMode.CAPTURE,
                make_ntg_media_description(ntg_mod, microphone=audio_desc),
            )
            dh_cfg = await self._get_voip_dh_config(ntg_mod)
            g_a_hash = await ntg.init_exchange(uid, dh_cfg, None)
            protocol = self._build_phone_protocol(ntg)
            ctx["protocol"] = protocol
            res = await self.voip_user(
                functions.phone.RequestCallRequest(
                    user_id=self._voip_owner_peer,
                    random_id=random.randint(-2**31, 2**31 - 1),
                    g_a_hash=g_a_hash,
                    protocol=protocol,
                    video=False,
                )
            )
        except Exception as e:
            if created_ntg and self._ntg is not None:
                with contextlib.suppress(Exception):
                    await self._ntg.stop(uid)
            if self._active_voip_call is ctx:
                self._active_voip_call = None
            await self.notify(f"⚠️ 测试响铃发起失败：<code>{_esc(str(e))}</code>", parse_mode="html")
            return False

        pcall = getattr(res, "phone_call", res)
        cid = getattr(pcall, "id", None)
        chash = getattr(pcall, "access_hash", None)
        self._note_tg_call_id(cid)
        if self._active_voip_call is not ctx:
            if created_ntg and self._ntg is not None:
                with contextlib.suppress(Exception):
                    await self._ntg.stop(uid)
            if cid is not None and chash is not None and self.voip_user is not None:
                with contextlib.suppress(Exception):
                    await self.voip_user(
                        functions.phone.DiscardCallRequest(
                            peer=types.InputPhoneCall(id=int(cid), access_hash=int(chash)),
                            duration=0,
                            reason=types.PhoneCallDiscardReasonHangup(),
                            connection_id=0,
                        )
                    )
            return False
        ctx["tg_call_id"] = cid
        ctx["tg_access_hash"] = chash
        t = self._spawn_bg(self._test_ring_watchdog(ctx))
        ctx["tasks"].add(t)
        return True

    async def _test_ring_watchdog(self, ctx: dict[str, Any]) -> None:
        await asyncio.sleep(_TEST_RING_TIMEOUT_SECONDS)
        if self._active_voip_call is ctx and not ctx.get("accepted"):
            await self._teardown_active_voip_call(discard_tg=True, reason="missed")
            await self.notify("⚪ 测试响铃超时未接听（如果手机没有弹出响铃，请检查主号「隐私与安全 → 通话」是否已放行话务小号）。")

    async def _play_test_tone_and_hangup(self, ctx: dict[str, Any]) -> None:
        ntg_mod, ntg = self._ensure_ntg()
        uid = ctx["user_id"]
        rate = 16000
        ntg_samples = ntg_audio_frame_samples(rate)
        frame_sec = ntg_samples / rate
        gen = RingbackToneGenerator(
            sample_rate=rate,
            frame_samples=ntg_samples,
            freq1=523.25,
            freq2=659.25,
            on_seconds=0.35,
            off_seconds=0.25,
        )
        loop = asyncio.get_running_loop()
        next_tick = loop.time()
        end_at = next_tick + _TEST_TONE_PLAY_SECONDS
        ts_ms = int(time.monotonic() * 1000)
        while self._active_voip_call is ctx:
            now = loop.time()
            if now >= end_at:
                break
            if now < next_tick:
                await asyncio.sleep(min(end_at - now, next_tick - now))
                continue
            if now - next_tick > 0.08:
                next_tick = now
                ts_ms = int(time.monotonic() * 1000)
            while now >= next_tick and now < end_at and self._active_voip_call is ctx:
                frame = gen.next_frame()
                ts_ms += NTG_AUDIO_FRAME_MS
                with contextlib.suppress(Exception):
                    await ntg.send_external_frame(
                        uid, ntg_mod.StreamDevice.MICROPHONE, frame, make_ntg_frame_data(ntg_mod, ts_ms)
                    )
                next_tick += frame_sec
                now = loop.time()
        if self._active_voip_call is ctx:
            await self._teardown_active_voip_call(discard_tg=True, reason="hangup")
            await self.notify("✅ 原生 VoIP 测试通话已接通并完成！")

    # ------------------------------------------------------------------ signaling & ntgcalls callbacks
    def _on_ntg_signaling_threadsafe(self, user_id: int, data: bytes) -> None:
        if self._voip_closing or not data:
            return
        ctx = self._active_voip_call
        if ctx is None or ctx.get("user_id") != user_id or self.voip_user is None:
            return
        sig_q: asyncio.Queue[bytes] | None = ctx.get("sig_queue")
        if sig_q is None:
            sig_q = asyncio.Queue()
            ctx["sig_queue"] = sig_q
            t = self._spawn_bg(self._sig_sender_loop(ctx, sig_q))
            ctx.setdefault("tasks", set()).add(t)
        sig_q.put_nowait(data)

    async def _sig_sender_loop(self, ctx: dict[str, Any], sig_q: asyncio.Queue[bytes]) -> None:
        while not self._voip_closing and self._active_voip_call is ctx:
            payload = await sig_q.get()
            for _ in range(25):
                if ctx.get("tg_call_id") is not None and ctx.get("tg_access_hash") is not None:
                    break
                if self._active_voip_call is not ctx or self._voip_closing:
                    return
                await asyncio.sleep(0.02)
            cid, chash = ctx.get("tg_call_id"), ctx.get("tg_access_hash")
            if cid is None or chash is None or self.voip_user is None or self._active_voip_call is not ctx:
                continue
            with contextlib.suppress(Exception):
                await self.voip_user(
                    functions.phone.SendSignalingDataRequest(
                        peer=types.InputPhoneCall(id=int(cid), access_hash=int(chash)),
                        data=payload,
                    )
                )

    def _on_ntg_frames_threadsafe(
        self, user_id: int, device: int, copied_frames: list[tuple[bytes, int, int, int]]
    ) -> None:
        if self._voip_closing or not copied_frames:
            return
        ctx = self._active_voip_call
        if ctx is None or ctx.get("user_id") != user_id:
            return
        session = ctx.get("media_session")
        if session is not None:
            session.enqueue_ntg_frames(device, copied_frames)

    def _on_ntg_remote_source_threadsafe(self, user_id: int, remote_src: Any) -> None:
        if self._voip_closing:
            return
        ctx = self._active_voip_call
        if ctx is None or ctx.get("user_id") != user_id:
            return
        session = ctx.get("media_session")
        if session is not None and session.note_remote_source_change(remote_src):
            self._spawn_bg(session.sync_remote_controls())

    def _note_tg_call_id(self, call_id: Any) -> None:
        if call_id is None:
            return
        cid = int(call_id)
        if cid not in self._seen_tg_call_ids:
            self._seen_tg_call_ids.append(cid)

    def _on_ntg_conn_change_threadsafe(self, user_id: int, info: Any) -> None:
        if self._voip_closing:
            return
        ctx = self._active_voip_call
        if ctx is None or ctx.get("user_id") != user_id:
            return
        if isinstance(info, str):
            sname = info.upper()
        else:
            state = getattr(info, "state", info)
            sname = str(getattr(state, "name", "") or "").upper()
        if sname in ("FAILED", "TIMEOUT", "CLOSED"):
            self._spawn_bg(self._handle_ntg_conn_failed(ctx, sname))

    async def _handle_ntg_conn_failed(self, ctx: dict[str, Any], state_name: str) -> None:
        if self._active_voip_call is not ctx:
            return
        log.warning("NTgCalls WebRTC connection ended with state %s; tearing down VoIP call", state_name)
        entry = ctx.get("entry")
        was_accepted = bool(ctx.get("accepted"))
        await self._teardown_active_voip_call(discard_tg=True, reason="hangup")
        if was_accepted and isinstance(entry, dict) and not entry.get("terminal"):
            await self.voip_hangup(entry, quiet=True)

    async def _on_voip_raw_update(self, update: Any) -> None:
        if self._voip_closing:
            return
        if isinstance(update, types.UpdatePhoneCallSignalingData):
            ctx = self._active_voip_call
            if ctx is not None and ctx.get("tg_call_id") == getattr(update, "phone_call_id", None) and self._ntg is not None:
                with contextlib.suppress(Exception):
                    await self._ntg.send_signaling_data(ctx["user_id"], bytes(update.data))
            return
        if not isinstance(update, types.UpdatePhoneCall):
            return
        pcall = getattr(update, "phone_call", None)
        if pcall is None:
            return
        await self._handle_tg_phone_call_state(pcall)

    async def _handle_tg_phone_call_state(self, pcall: Any) -> None:
        cname = type(pcall).__name__
        ctx = self._active_voip_call

        if cname == "PhoneCallRequested":
            self._note_tg_call_id(getattr(pcall, "id", None))
            await self._handle_incoming_tg_call_requested(pcall)
            return

        if ctx is None:
            return
        call_id = getattr(pcall, "id", None)
        cur_tg_id = ctx.get("tg_call_id")
        if cur_tg_id is not None:
            if call_id is not None and int(cur_tg_id) != int(call_id):
                return
        else:
            if call_id is not None and int(call_id) in self._seen_tg_call_ids:
                return
            if call_id is None and cname in ("PhoneCallDiscarded", "PhoneCallEmpty"):
                return
        if call_id is not None:
            ctx["tg_call_id"] = call_id
            self._note_tg_call_id(call_id)
        if getattr(pcall, "access_hash", None) is not None:
            ctx["tg_access_hash"] = pcall.access_hash

        if cname == "PhoneCallAccepted" and not ctx.get("accepted"):
            ctx["accepted"] = True
            ctx["connected_at"] = time.monotonic()
            await self._on_tg_call_accepted(ctx, pcall)
        elif cname == "PhoneCall" and ctx.get("reverse_incoming") and not ctx.get("p2p_connected"):
            ctx["accepted"] = True
            ctx["connected_at"] = time.monotonic()
            ctx["p2p_connected"] = True
            await self._on_reverse_tg_call_confirmed(ctx, pcall)
        elif cname in ("PhoneCallDiscarded", "PhoneCallEmpty"):
            await self._on_tg_call_discarded(ctx, pcall)

    async def _handle_incoming_tg_call_requested(self, pcall: Any) -> None:
        """Handle a call initiated from Telegram towards `voip_user` (strangers rejected; Task 4 bridges pending)."""
        caller_id = getattr(pcall, "admin_id", None)
        peer = types.InputPhoneCall(id=pcall.id, access_hash=pcall.access_hash)
        if not self.owner_id or caller_id != self.owner_id or self._active_voip_call is not None:
            with contextlib.suppress(Exception):
                await self.voip_user(
                    functions.phone.DiscardCallRequest(
                        peer=peer, duration=0, reason=types.PhoneCallDiscardReasonBusy(), connection_id=0
                    )
                )
            return
        hook = getattr(self, "_bridge_reverse_tg_call", None)
        if callable(hook) and await hook(pcall):
            return
        with contextlib.suppress(Exception):
            await self.voip_user(
                functions.phone.DiscardCallRequest(
                    peer=peer, duration=0, reason=types.PhoneCallDiscardReasonHangup(), connection_id=0
                )
            )
        await self.notify(
            "📞 当前没有待接听的微信来电；如需主动拨打微信电话，请在对应微信联系人群组/话题中发送 <code>/call</code>。",
            parse_mode="html",
        )

    async def _on_tg_call_accepted(self, ctx: dict[str, Any], pcall: Any) -> None:
        ntg_mod, ntg = self._ensure_ntg()
        uid = ctx["user_id"]
        peer = types.InputPhoneCall(id=ctx["tg_call_id"], access_hash=ctx["tg_access_hash"])
        if ctx.get("mode") == "test":
            try:
                auth = await ntg.exchange_keys(uid, bytes(pcall.g_b), 0)
                g_a = bytes(getattr(auth, "g_a_or_b", None) or getattr(auth, "ga_or_b", b""))
                confirmed = await self.voip_user(
                    functions.phone.ConfirmCallRequest(
                        peer=peer,
                        g_a=g_a,
                        key_fingerprint=int(auth.key_fingerprint),
                        protocol=ctx["protocol"],
                    )
                )
                inner = getattr(confirmed, "phone_call", confirmed)
                servers = _rtc_servers_from_connections(ntg_mod, getattr(inner, "connections", None))
                versions = list(getattr(getattr(inner, "protocol", None), "library_versions", None) or ["8.0.0"])
                p2p_ok = bool(getattr(inner, "p2p_allowed", True))
                await ntg.connect_p2p(uid, servers, versions, p2p_ok, _extract_custom_params(inner))
                ctx["p2p_connected"] = True
                t = self._spawn_bg(self._play_test_tone_and_hangup(ctx))
                ctx["tasks"].add(t)
            except Exception as e:
                log.warning("VoIP test ring confirm failed: %s", e)
                await self._teardown_active_voip_call(discard_tg=True, reason="hangup")
            return
        hook = getattr(self, "_on_wx_voip_accepted", None)
        if callable(hook):
            await hook(ctx, pcall)

    async def _on_reverse_tg_call_confirmed(self, ctx: dict[str, Any], pcall: Any) -> None:
        hook = getattr(self, "_complete_reverse_tg_call", None)
        if callable(hook):
            await hook(ctx, pcall)

    async def _on_tg_call_discarded(self, ctx: dict[str, Any], pcall: Any) -> None:
        if self._active_voip_call is not ctx:
            return
        was_accepted = bool(ctx.get("accepted"))
        reason_obj = getattr(pcall, "reason", None)
        await self._teardown_active_voip_call(discard_tg=False, reason="remote_discard")
        hook = getattr(self, "_on_wx_voip_discarded", None)
        if ctx.get("mode") != "test" and callable(hook):
            await hook(ctx, was_accepted=was_accepted, reason_obj=reason_obj)

    async def _teardown_active_voip_call(self, *, discard_tg: bool, reason: str = "hangup") -> None:
        ctx = self._active_voip_call
        if ctx is None:
            return
        self._active_voip_call = None
        self._note_tg_call_id(ctx.get("tg_call_id"))
        current = asyncio.current_task()
        for t in list(ctx.get("tasks") or ()):
            if t is not None and t is not current and not t.done():
                t.cancel()
        sess = ctx.get("media_session")
        if sess is None:
            # Release ONLY pre-claim / pre-confirm flags acquired by THIS VoIP ctx,
            # never clobbering an in-flight WebApp answer/join/dial lock.
            entry = ctx.get("entry")
            if ctx.get("owns_entry_claim") and isinstance(entry, dict) and not entry.get("answered_by_voip"):
                entry["answering"] = False
                if entry.get("claimed_by") == "voip":
                    entry["claimed_by"] = None
            inv = ctx.get("invite")
            if ctx.get("owns_inv_claim") and isinstance(inv, dict) and not inv.get("joined_call"):
                inv["joining"] = False
                if inv.get("claimed_by") == "voip":
                    inv["claimed_by"] = None
            req = ctx.get("dial_req")
            if ctx.get("owns_dial_claim") and isinstance(req, dict) and not req.get("call_id"):
                req["dialing"] = False
                req["voip_callback_ringing"] = False
                if req.get("claimed_by") == "voip":
                    req["claimed_by"] = None
        else:
            with contextlib.suppress(Exception):
                await sess.close()
        uid = ctx.get("user_id")
        if self._ntg is not None and uid is not None:
            with contextlib.suppress(Exception):
                await self._ntg.stop(int(uid))
        if discard_tg and self.voip_user is not None and ctx.get("tg_call_id") and ctx.get("tg_access_hash"):
            dur = max(0, int(time.monotonic() - ctx["connected_at"])) if ctx.get("connected_at") else 0
            disc_reason = (
                types.PhoneCallDiscardReasonMissed()
                if reason == "missed"
                else types.PhoneCallDiscardReasonBusy()
                if reason == "busy"
                else types.PhoneCallDiscardReasonHangup()
            )
            with contextlib.suppress(Exception):
                await self.voip_user(
                    functions.phone.DiscardCallRequest(
                        peer=types.InputPhoneCall(id=int(ctx["tg_call_id"]), access_hash=int(ctx["tg_access_hash"])),
                        duration=dur,
                        reason=disc_reason,
                        connection_id=0,
                    )
                )
        if reason not in ("shutdown", "logout") and not self._voip_closing:
            self._schedule_voip_profile_restore()

    # ------------------------------------------------------------------ WeChat <-> VoIP Call Signaling & Media Bridge
    def has_voip_session(self, call_id: str) -> bool:
        sess = self._voip_sessions.get(call_id)
        return sess is not None and not sess.closed

    def _has_call_readiness_hold(self) -> bool:
        if getattr(self, "_reject_ready_holds", 0) > 0 or self._voip_ready_holds > 0:
            return True
        if any(s.readied and not s.closed for s in self._voip_sessions.values()):
            return True
        web = getattr(self, "web_app", None)
        if web is not None:
            if getattr(web, "_ready_holds", 0) > 0:
                return True
            if any(s.readied and not s.closed for s in web.sessions.values()):
                return True
        return False

    async def _withdraw_call_readiness(self) -> None:
        if self._has_call_readiness_hold():
            return
        sock = getattr(self, "_calls_sock", None)
        if sock is None or sock.closed:
            return
        with contextlib.suppress(Exception):
            await sock.command({"type": "call.ready", "ready": False, "format": self._calls_audio_format})

    def voip_can_video_1v1(self) -> bool:
        return self._effective_voip_video_codec() != "off" and bool(self._calls_caps.get("directVideo"))

    def voip_can_video_conf(self) -> bool:
        return self._effective_voip_video_codec() != "off" and bool(self._calls_caps.get("conferenceVideo"))

    def voip_can_answer(self, entry: dict) -> bool:
        if entry.get("kind") != "direct" or not self._calls_caps.get("directAudio"):
            return False
        if entry.get("call_type", "voice") == "video":
            if self.cfg.bridge.voip_video_codec == "off":
                return False
            return bool(self._calls_caps.get("directVideo"))
        return True

    def voip_can_join(self, inv: dict) -> bool:
        if not (self._calls_caps.get("conferenceJoin") and self._calls_caps.get("conferenceAudio")):
            return False
        if inv.get("call_type") == "video":
            if self.cfg.bridge.voip_video_codec == "off":
                return False
            return bool(self._calls_caps.get("conferenceVideo"))
        return True

    def voip_can_dial(self, conference: bool = False, *, video: bool = False) -> bool:
        if conference:
            ok = bool(self._calls_caps.get("conferenceCreate") and self._calls_caps.get("conferenceAudio"))
            return ok and (not video or self.voip_can_video_conf())
        ok = bool(self._calls_caps.get("directAudio"))
        return ok and (not video or self.voip_can_video_1v1())

    def voip_can_invite(self, entry: dict) -> bool:
        return (
            entry.get("kind") == "conference"
            and entry.get("direction") == "outgoing"
            and entry.get("stage") == "connected"
            and not entry.get("terminal")
            and self.has_voip_session(entry["call_id"])
            and bool(self._calls_caps.get("conferenceInvite"))
        )

    def _voip_ready_video_caps(self, *, conference: bool = False) -> dict:
        eff = self._effective_voip_video_codec()
        hc = self._calls_video_caps or {}

        def _clamp(val: Any, lo: int, hi: int, default: int) -> int:
            try:
                return max(lo, min(hi, int(val)))
            except (TypeError, ValueError):
                return default

        if eff == "h264":
            if conference:
                long_cap, short_cap, fps_cap = 640, 480, 15
            else:
                long_cap, short_cap, fps_cap, _ = _VOIP_H264_QUALITY_TIERS.get(
                    getattr(self.cfg.bridge, "voip_video_quality", "720p"),
                    _VOIP_H264_QUALITY_TIERS["720p"],
                )
            send_codecs = ["h264", "jpeg"]
            # Native VoIP always software-decodes incoming frames into raw I420 for ntgcalls, so keep
            # CALL_HEVC_RECEIVE isolated to Mini App WebCodecs passthrough and avoid triggering a
            # lossy H.264 -> libx265(ultrafast) server re-encode when the WeChat peer sends H.264.
            rx_codecs = ["h264", "jpeg"]
            raw_w = _clamp(hc.get("maxWidth"), 64, 1920, long_cap)
            raw_h = _clamp(hc.get("maxHeight"), 64, 1920, short_cap)
            if raw_w >= raw_h:
                max_w, max_h = min(raw_w, long_cap), min(raw_h, short_cap)
            else:
                max_w, max_h = min(raw_w, short_cap), min(raw_h, long_cap)
            max_fps = _clamp(hc.get("maxFps"), 5, fps_cap, fps_cap)
        else:
            send_codecs = ["jpeg"]
            rx_codecs = ["jpeg"]
            raw_w = _clamp(hc.get("maxWidth"), 64, 1920, 640)
            raw_h = _clamp(hc.get("maxHeight"), 64, 1920, 480)
            if raw_w >= raw_h:
                max_w, max_h = min(raw_w, 640), min(raw_h, 480)
            else:
                max_w, max_h = min(raw_w, 480), min(raw_h, 640)
            max_fps = _clamp(hc.get("maxFps"), 5, 15, 15)
        return {
            "sendCodecs": send_codecs,
            "receiveCodecs": rx_codecs,
            "maxWidth": max_w,
            "maxHeight": max_h,
            "maxFps": max_fps,
        }

    def _voip_ntg_video_dims(self) -> tuple[int, int, int]:
        if self._effective_voip_video_codec() == "h264":
            long_cap, short_cap, fps_cap, _ = _VOIP_H264_QUALITY_TIERS.get(
                getattr(self.cfg.bridge, "voip_video_quality", "720p"),
                _VOIP_H264_QUALITY_TIERS["720p"],
            )
            return short_cap, long_cap, fps_cap
        return 480, 640, 15

    async def _configure_ntg_call_streams(
        self,
        ntg_mod: Any,
        ntg: Any,
        uid: int,
        *,
        is_video: bool,
        allow_video_upgrade: bool = False,
    ) -> tuple[int, int, int]:
        afmt = getattr(self, "_calls_audio_format", None) or {}
        rate = int(afmt.get("sampleRate") or 16000)
        mic_cap = ntg_mod.AudioDescription(ntg_mod.MediaSource.EXTERNAL, rate, 1, "external", True)
        mic_play = ntg_mod.AudioDescription(ntg_mod.MediaSource.EXTERNAL, rate, 1, "external", True)
        vw, vh, vfps = self._voip_ntg_video_dims()
        cam_cap = (
            ntg_mod.VideoDescription(ntg_mod.MediaSource.EXTERNAL, vw, vh, vfps, "external", True)
            if is_video
            else None
        )
        # Use 0x0 auto-resolution on PLAYBACK.camera so ntgcalls VideoReceiver preserves the remote WebRTC
        # frame's native (width, height) instead of squashing landscape mobile buffers into portrait vw x vh.
        cam_play = (
            ntg_mod.VideoDescription(ntg_mod.MediaSource.EXTERNAL, 0, 0, 0, "external", True)
            if (is_video or allow_video_upgrade)
            else None
        )
        await ntg.set_stream_sources(
            uid,
            ntg_mod.StreamMode.CAPTURE,
            make_ntg_media_description(ntg_mod, microphone=mic_cap, camera=cam_cap),
        )
        # In ntgcalls v3 P2PCall, incoming remote audio is attached on PLAYBACK.microphone (never speaker).
        await ntg.set_stream_sources(
            uid,
            ntg_mod.StreamMode.PLAYBACK,
            make_ntg_media_description(ntg_mod, microphone=mic_play, camera=cam_play),
        )
        return vw, vh, vfps

    async def _voip_wx_command(self, payload: dict) -> dict:
        sock = getattr(self, "_calls_sock", None)
        if sock is None or sock.closed:
            raise VoipCallError("通话信令未连接，请稍后重试")
        try:
            return await sock.command(payload)
        except (OSError, WeChatError, asyncio.TimeoutError) as e:
            raise VoipCallError(f"通话指令发送失败：{e}") from None

    async def _voip_wx_ready(self, scope: dict, *, video: dict | None = None) -> dict:
        cmd: dict[str, Any] = {
            "type": "call.ready",
            "ready": True,
            "format": self._calls_audio_format,
            "scope": scope,
        }
        if video is not None:
            cmd["video"] = video
        return await self._voip_wx_command(cmd)

    def maybe_start_voip_for_offer(self, entry: dict) -> None:
        if (
            not self.voip_ready
            or not self.owner_id
            or self._active_voip_call is not None
            or entry.get("terminal")
            or entry.get("stage") not in ("pending", "offered")
            or entry.get("claimed_by") is not None
            or not self.voip_can_answer(entry)
        ):
            return
        is_video = entry.get("call_type") == "video" and self.voip_can_video_1v1()
        ctx: dict[str, Any] = {
            "mode": "incoming_offer",
            "user_id": int(self.owner_id),
            "wx_call_id": entry["call_id"],
            "entry": entry,
            "video": is_video,
            "accepted": False,
            "started_at": time.monotonic(),
            "tasks": set(),
        }
        self._active_voip_call = ctx
        first = f"📹 {entry['caller_name']}" if is_video else f"📞 {entry['caller_name']}"
        last = "微信视频来电" if is_video else "微信来电"
        t = self._spawn_bg(self._ring_owner_for_ctx(ctx, first_name=first, last_name=last))
        ctx["tasks"].add(t)

    def maybe_start_voip_for_conf_invite(self, inv: dict) -> None:
        if (
            not self.voip_ready
            or not self.owner_id
            or self._active_voip_call is not None
            or not inv.get("live")
            or inv.get("joined_call")
            or inv.get("claimed_by") is not None
            or not self.voip_can_join(inv)
        ):
            return
        video_capable = self.voip_can_video_conf()
        is_video = inv.get("call_type") == "video" and video_capable
        ctx: dict[str, Any] = {
            "mode": "incoming_invite",
            "user_id": int(self.owner_id),
            "invitation_id": inv["invitation_id"],
            "invite": inv,
            "video": is_video,
            "video_capable": video_capable,
            "accepted": False,
            "started_at": time.monotonic(),
            "tasks": set(),
        }
        self._active_voip_call = ctx
        icon = "📹" if is_video else "📞"
        default_gname = "微信群视频" if is_video else "微信群通话"
        last_suffix = "发起视频" if is_video else "发起"
        t = self._spawn_bg(
            self._ring_owner_for_ctx(
                ctx,
                first_name=f"{icon} {inv.get('group_name') or default_gname}",
                last_name=f"{inv.get('caller_name') or '群成员'} {last_suffix}",
            )
        )
        ctx["tasks"].add(t)

    async def start_voip_dial(self, req: dict, *, video: bool = False) -> None:
        """Start a native Telegram P2P VoIP callback ring for an outgoing dial request."""
        if not self.voip_ready or not self.owner_id:
            raise VoipCallError("原生 VoIP 话务小号尚未就绪，请先在机器人私聊发送 /voip 检查")
        if self._active_voip_call is not None:
            raise VoipCallError("当前已有正在进行的原生通话，请挂断后再试")
        conf = req.get("kind") == "conference"
        is_video = bool(video)
        if not self.voip_can_dial(conf, video=is_video):
            raise VoipCallError("当前 agent-wechat 或编码环境不支持该呼叫类型")
        if conf:
            selected = list(req.get("selected") or ())
            if not selected:
                raise VoipCallError("请先勾选要邀请的群成员")
            if len(selected) > VOIP_MAX_INVITEES:
                raise VoipCallError(f"一次最多邀请 {VOIP_MAX_INVITEES} 人")

        video_capable = is_video or (conf and self.voip_can_video_conf())
        ctx: dict[str, Any] = {
            "mode": "outgoing_dial",
            "user_id": int(self.owner_id),
            "dial_id": req["dial_id"],
            "dial_req": req,
            "video": is_video,
            "video_capable": video_capable,
            "accepted": False,
            "started_at": time.monotonic(),
            "tasks": set(),
        }
        self._active_voip_call = ctx
        ctx["owns_dial_claim"] = True
        req["dialing"] = True
        req["voip_callback_ringing"] = True
        req["call_type"] = "video" if is_video else "voice"
        req["status_text"] = "🔔 正在回拨你的 Telegram，接听后立即拨出…"
        icon = "📹" if is_video else "📞"
        t = self._spawn_bg(
            self._ring_owner_for_ctx(
                ctx,
                first_name=f"{icon} 呼叫 {req.get('name') or req.get('contact_id') or ''}",
                last_name="微信群视频呼出" if (conf and is_video) else "微信呼出",
            )
        )
        ctx["tasks"].add(t)
        await self._sync_dial_msg(req)

    async def on_voip_dial_callback(self, event, payload: str) -> None:
        if event.sender_id != self.owner_id:
            await event.answer("只有桥接账号本人可以操作", alert=True)
            return
        dial_id, _, mode_s = payload.partition(":")
        req = self._dial_requests.get(dial_id)
        if req is None or not req.get("live") or req.get("call_id"):
            await event.answer("呼叫已开始或已结束")
            return
        if req.get("dialing"):
            await event.answer("正在发起呼叫…")
            return
        try:
            await self.start_voip_dial(req, video=(mode_s == "video"))
        except VoipCallError as e:
            await event.answer(str(e), alert=True)
            return
        await event.answer("正在回拨你的 Telegram，请接听…")

    async def _ring_owner_for_ctx(self, ctx: dict[str, Any], *, first_name: str, last_name: str) -> None:
        uid = int(ctx["user_id"])
        is_video = bool(ctx.get("video"))
        allow_video_upgrade = bool(ctx.get("video_capable"))
        created_ntg = False
        self._cancel_voip_restore_task()
        try:
            await self.update_voip_profile(first_name, last_name)
            if self._active_voip_call is not ctx:
                return
            if self._voip_owner_peer is None:
                self._active_voip_call = None
                return
            ntg_mod, ntg = self._ensure_ntg()
            await ntg.create_p2p_call(uid)
            created_ntg = True
            vw, vh, vfps = await self._configure_ntg_call_streams(
                ntg_mod, ntg, uid, is_video=is_video, allow_video_upgrade=allow_video_upgrade
            )
            ctx["tg_video_dims"] = (vw, vh, vfps)
            dh_cfg = await self._get_voip_dh_config(ntg_mod)
            g_a_hash = await ntg.init_exchange(uid, dh_cfg, None)
            protocol = self._build_phone_protocol(ntg)
            ctx["protocol"] = protocol
            if self._active_voip_call is not ctx:
                with contextlib.suppress(Exception):
                    await ntg.stop(uid)
                return
            res = await self.voip_user(
                functions.phone.RequestCallRequest(
                    user_id=self._voip_owner_peer,
                    random_id=random.randint(-2**31, 2**31 - 1),
                    g_a_hash=g_a_hash,
                    protocol=protocol,
                    video=is_video,
                )
            )
            pcall = getattr(res, "phone_call", res)
            cid = getattr(pcall, "id", None)
            chash = getattr(pcall, "access_hash", None)
            self._note_tg_call_id(cid)
            if self._active_voip_call is not ctx:
                with contextlib.suppress(Exception):
                    await ntg.stop(uid)
                if cid is not None and chash is not None:
                    with contextlib.suppress(Exception):
                        await self.voip_user(
                            functions.phone.DiscardCallRequest(
                                peer=types.InputPhoneCall(id=int(cid), access_hash=int(chash)),
                                duration=0,
                                reason=types.PhoneCallDiscardReasonHangup(),
                                connection_id=0,
                            )
                        )
                return
            ctx["tg_call_id"] = cid
            ctx["tg_access_hash"] = chash
        except asyncio.CancelledError:
            if created_ntg and self._ntg is not None:
                with contextlib.suppress(Exception):
                    await self._ntg.stop(uid)
            raise
        except Exception as e:
            log.warning("Could not start Telegram P2P VoIP ring (%s): %s", ctx.get("mode"), e)
            if created_ntg and self._ntg is not None:
                with contextlib.suppress(Exception):
                    await self._ntg.stop(uid)
            if self._active_voip_call is ctx:
                self._active_voip_call = None
            if ctx.get("mode") == "outgoing_dial":
                req = ctx.get("dial_req")
                if isinstance(req, dict):
                    req["dialing"] = False
                    req["voip_callback_ringing"] = False
                    if req.get("live"):
                        req["status_text"] = f"⚠️ 原生回拨失败：{_esc(str(e))}"
                        await self._sync_dial_msg(req)
                        if not req.get("chat_id"):
                            await self.notify(
                                f"⚠️ 原生回拨失败（{_esc(req.get('name') or req.get('contact_id') or '')}）：{_esc(str(e))}",
                                parse_mode="html",
                            )

    async def _confirm_and_connect_tg_p2p(self, ctx: dict[str, Any], pcall: Any) -> None:
        ntg_mod, ntg = self._ensure_ntg()
        uid = int(ctx["user_id"])
        peer = types.InputPhoneCall(id=int(ctx["tg_call_id"]), access_hash=int(ctx["tg_access_hash"]))
        auth = await ntg.exchange_keys(uid, bytes(pcall.g_b), 0)
        g_a = bytes(getattr(auth, "g_a_or_b", None) or getattr(auth, "ga_or_b", b""))
        confirmed = await self.voip_user(
            functions.phone.ConfirmCallRequest(
                peer=peer,
                g_a=g_a,
                key_fingerprint=int(auth.key_fingerprint),
                protocol=ctx["protocol"],
            )
        )
        inner = getattr(confirmed, "phone_call", confirmed)
        servers = _rtc_servers_from_connections(ntg_mod, getattr(inner, "connections", None))
        versions = list(getattr(getattr(inner, "protocol", None), "library_versions", None) or ["8.0.0"])
        p2p_ok = bool(getattr(inner, "p2p_allowed", True))
        await ntg.connect_p2p(uid, servers, versions, p2p_ok, _extract_custom_params(inner))
        ctx["p2p_connected"] = True

    async def _exchange_and_connect_reverse_tg_p2p(self, ctx: dict[str, Any], pcall: Any) -> None:
        ntg_mod, ntg = self._ensure_ntg()
        uid = int(ctx["user_id"])
        await ntg.exchange_keys(uid, bytes(pcall.g_a_or_b), int(pcall.key_fingerprint))
        servers = _rtc_servers_from_connections(ntg_mod, getattr(pcall, "connections", None))
        versions = list(getattr(getattr(pcall, "protocol", None), "library_versions", None) or ["8.0.0"])
        p2p_ok = bool(getattr(pcall, "p2p_allowed", True))
        await ntg.connect_p2p(uid, servers, versions, p2p_ok, _extract_custom_params(pcall))
        ctx["p2p_connected"] = True

    async def _claim_wechat_for_voip_ctx(self, ctx: dict[str, Any]) -> tuple[dict, str, bool]:
        mode = ctx.get("mode")
        is_video = bool(ctx.get("video"))
        is_conf = mode == "incoming_invite" or (
            mode == "outgoing_dial" and (ctx.get("dial_req") or {}).get("kind") == "conference"
        )
        video_capable = bool(is_video or (is_conf and ctx.get("video_capable")))
        ready_video = self._voip_ready_video_caps(conference=is_conf) if video_capable else None

        if mode == "incoming_offer":
            entry: dict = ctx["entry"]
            readied = False
            try:
                call_id = entry["call_id"]
                if entry["stage"] == "pending":
                    entry["offered_event"].clear()
                    readied = True
                    ctx["wx_readied"] = True
                    res = await self._voip_wx_ready(
                        {"kind": "offer", "callId": call_id, "expectedRevision": entry["revision"]},
                        video=ready_video,
                    )
                    if res.get("status") == "error":
                        readied = False
                        ctx["wx_readied"] = False
                        code = res.get("code")
                        if code == "offer_expired" and entry["stage"] == "pending" and not entry["terminal"]:
                            with contextlib.suppress(asyncio.TimeoutError):
                                await asyncio.wait_for(entry["offered_event"].wait(), timeout=2.0)
                        if not (entry["stage"] == "offered" or entry["terminal"]):
                            raise VoipCallError(_voip_err_text(code, "接听失败"))
                    if entry["stage"] == "pending" and not entry["terminal"]:
                        try:
                            await asyncio.wait_for(entry["offered_event"].wait(), timeout=10.0)
                        except asyncio.TimeoutError:
                            raise VoipCallError("等待来电就绪超时") from None
                    if not readied and ready_video is not None and entry["stage"] == "offered" and not entry["terminal"]:
                        readied = True
                        ctx["wx_readied"] = True
                        res = await self._voip_wx_ready({"kind": "all"}, video=ready_video)
                        if res.get("status") == "error":
                            readied = False
                            ctx["wx_readied"] = False
                elif ready_video is not None:
                    readied = True
                    ctx["wx_readied"] = True
                    res = await self._voip_wx_ready({"kind": "all"}, video=ready_video)
                    if res.get("status") == "error":
                        readied = False
                        ctx["wx_readied"] = False

                if entry["terminal"] or entry["stage"] != "offered":
                    raise VoipCallError("来电已结束或已在其他设备处理")

                def _ans_cmd() -> dict[str, Any]:
                    cmd: dict[str, Any] = {
                        "type": "call.answer",
                        "callId": call_id,
                        "expectedRevision": entry["revision"],
                    }
                    if entry.get("call_type") == "video":
                        cmd["cameraEnabled"] = is_video
                    return cmd

                res = await self._voip_wx_command(_ans_cmd())
                if res.get("status") == "error" and res.get("code") == "media_not_ready" and not readied:
                    readied = True
                    ctx["wx_readied"] = True
                    await self._voip_wx_ready({"kind": "all"}, video=ready_video)
                    res = await self._voip_wx_command(_ans_cmd())
                if res.get("status") == "error" and res.get("code") == "stale" and entry["stage"] == "offered":
                    res = await self._voip_wx_command(_ans_cmd())
                if res.get("status") not in ("accepted", "replayed"):
                    code = res.get("code")
                    if code in ("offer_expired", "already_claimed", "not_owner") and not entry["terminal"]:
                        entry["terminal"] = True
                        entry["stage"] = "ended"
                        entry["status_text"] = f"⚪ {_voip_err_text(code, '接听失败')}"
                        await self._sync_call_msg(entry)
                    raise VoipCallError(_voip_err_text(code, "接听失败"))
                owner_token = res.get("ownerToken")
                if not owner_token:
                    raise VoipCallError("agent-wechat 未返回通话凭证")
                entry["claimed_by"] = "voip"
                entry["answered_by_tg"] = True
                entry["answered_by_voip"] = True
                entry["status_text"] = "🟡 正在接通…"
                if entry["stage"] == "offered":
                    entry["stage"] = "connecting"
                ctx["wx_readied"] = readied
                return entry, owner_token, readied
            except BaseException:
                if entry.get("claimed_by") == "voip" and not entry.get("answered_by_voip"):
                    entry["claimed_by"] = None
                ctx["wx_readied"] = readied
                raise
            finally:
                entry["answering"] = False

        if mode == "incoming_invite":
            inv: dict = ctx["invite"]
            readied = False
            try:
                readied = True
                ctx["wx_readied"] = True
                res = await self._voip_wx_ready({"kind": "outgoing"}, video=ready_video)
                if res.get("status") == "error":
                    readied = False
                    ctx["wx_readied"] = False
                    raise VoipCallError(_voip_err_text(res.get("code"), "加入失败"))
                res = await self._voip_wx_command(
                    {
                        "type": "call.join",
                        "invitationId": inv["invitation_id"],
                        "invitationRevision": inv.get("revision", 0),
                        "cameraEnabled": is_video,
                    }
                )
                if res.get("status") not in ("accepted", "replayed") or not res.get("callId"):
                    raise VoipCallError(_voip_err_text(res.get("code"), "加入失败"))
                owner_token = res.get("ownerToken")
                if not owner_token:
                    raise VoipCallError("agent-wechat 未返回通话凭证")
                call_id = res["callId"]
                entry = self._new_call_entry(
                    call_id,
                    kind="conference",
                    call_type="video" if (is_video or inv.get("call_type") == "video") else "voice",
                    caller_id=inv.get("caller_id") or "",
                    caller_name=inv.get("caller_name") or "",
                    thread_id=inv.get("group_id") or "",
                    stage="connecting",
                    revision=0,
                )
                entry.update(
                    chat_id=inv.get("chat_id"),
                    msg_id=inv.get("msg_id"),
                    claimed_by="voip",
                    answered_by_tg=True,
                    answered_by_voip=True,
                    status_text="🟡 正在加入…",
                )
                if self.web_app is not None and inv.get("web_token"):
                    tok = inv["web_token"]
                    entry["web_token"] = tok
                    self.web_app.tokens[tok] = ("call", call_id)
                inv["claimed_by"] = "voip"
                inv["joined_call"] = call_id
                ctx["wx_call_id"] = call_id
                ctx["entry"] = entry
                ctx["wx_readied"] = readied
                return entry, owner_token, readied
            except BaseException:
                if inv.get("claimed_by") == "voip" and not inv.get("joined_call"):
                    inv["claimed_by"] = None
                ctx["wx_readied"] = readied
                raise
            finally:
                inv["joining"] = False

        if mode == "outgoing_dial":
            req: dict = ctx["dial_req"]
            conf = req.get("kind") == "conference"
            ctype = "video" if is_video else "voice"
            invitees = list(req.get("selected") or ()) if conf else []
            target = (
                {"kind": "conference", "groupId": req["thread_id"], "invitees": invitees}
                if conf
                else {"kind": "direct", "contactId": req["contact_id"]}
            )
            readied = False
            try:
                readied = True
                ctx["wx_readied"] = True
                res = await self._voip_wx_ready({"kind": "outgoing"}, video=ready_video)
                if res.get("status") == "error":
                    readied = False
                    ctx["wx_readied"] = False
                    raise VoipCallError(_voip_err_text(res.get("code"), "呼叫失败"))
                dial_cmd: dict[str, Any] = {"type": "call.dial", "callType": ctype, "target": target}
                if is_video:
                    dial_cmd["cameraEnabled"] = True
                res = await self._voip_wx_command(dial_cmd)
                if res.get("status") not in ("accepted", "replayed") or not res.get("callId"):
                    raise VoipCallError(_voip_err_text(res.get("code"), "呼叫失败"))
                owner_token = res.get("ownerToken")
                if not owner_token:
                    raise VoipCallError("agent-wechat 未返回通话凭证")
                call_id = res["callId"]
                entry = self._new_call_entry(
                    call_id,
                    kind="conference" if conf else "direct",
                    call_type=ctype,
                    caller_id=req["contact_id"],
                    caller_name=req.get("name") or req["contact_id"],
                    thread_id=req["thread_id"],
                    stage="dialing",
                    revision=0,
                )
                entry.update(
                    direction="outgoing",
                    chat_id=req.get("chat_id"),
                    msg_id=req.get("msg_id"),
                    cmd_msg_id=req.get("cmd_msg_id"),
                    bot_cmd_msg_id=req.get("bot_cmd_msg_id"),
                    claimed_by="voip",
                    answered_by_tg=True,
                    answered_by_voip=True,
                    status_text="📞 正在发起群通话…" if conf else "📞 正在呼叫…",
                )
                if conf:
                    names = req.get("names") or {}
                    entry["invitees"] = {cid: names.get(cid) or cid for cid in invitees}
                    entry["dial_request_id"] = res.get("requestId") or ""
                if self.web_app is not None:
                    for key in ("web_token", "video_web_token"):
                        if tok := req.get(key):
                            entry.setdefault("web_token", tok)
                            self.web_app.tokens[tok] = ("call", call_id)
                req["claimed_by"] = "voip"
                req["call_id"] = call_id
                self._finish_dial_request(req)
                ctx["wx_call_id"] = call_id
                ctx["entry"] = entry
                ctx["wx_readied"] = readied
                return entry, owner_token, readied
            except BaseException:
                ctx["wx_readied"] = readied
                raise
            finally:
                req["dialing"] = False
                req["voip_callback_ringing"] = False

        raise VoipCallError(f"Unknown VoIP call mode: {mode}")

    def _start_voip_media_session(
        self, ctx: dict[str, Any], entry: dict, owner_token: str, readied: bool
    ) -> VoipCallSession:
        ntg_mod, ntg = self._ensure_ntg()
        vw, vh, vfps = ctx.get("tg_video_dims") or self._voip_ntg_video_dims()
        sess = VoipCallSession(
            self,
            entry,
            owner_token,
            readied,
            user_id=int(ctx["user_id"]),
            ntg_mod=ntg_mod,
            ntg=ntg,
            is_video=bool(ctx.get("video")),
            video_capable=bool(ctx.get("video_capable")),
            video_codec=self._effective_voip_video_codec(),
            tg_video_width=vw,
            tg_video_height=vh,
            tg_video_fps=vfps,
        )
        self._voip_sessions[entry["call_id"]] = sess
        ctx["media_session"] = sess
        ctx["wx_call_id"] = entry["call_id"]
        sess.task = self._spawn_bg(sess.run())
        return sess

    async def _abort_claimed_wx_entry(self, entry: dict, status_text: str) -> None:
        with contextlib.suppress(Exception):
            await self._voip_send_end_call(entry)
        entry["claimed_by"] = None
        entry["answered_by_voip"] = False
        entry["answered_by_tg"] = False
        if not entry.get("terminal"):
            entry["terminal"] = True
            entry["stage"] = "ended"
            entry["status_text"] = status_text
        await self._sync_call_msg(entry)

    async def _finalize_parallel_voip_handshake(
        self, ctx: dict[str, Any], tg_coro, wx_coro
    ) -> None:
        self._voip_ready_holds += 1
        session_started = False
        wx_ok = False
        entry: dict | None = None
        try:
            tg_res, wx_res = await asyncio.gather(tg_coro, wx_coro, return_exceptions=True)
            wx_ok = not isinstance(wx_res, BaseException)
            tg_ok = not isinstance(tg_res, BaseException)
            cancelled_err = (
                tg_res
                if isinstance(tg_res, asyncio.CancelledError)
                else wx_res
                if isinstance(wx_res, asyncio.CancelledError)
                else None
            )
            if wx_ok:
                entry, owner_token, readied = wx_res
            if not (tg_ok and wx_ok) or self._active_voip_call is not ctx:
                if wx_ok and entry is not None:
                    await self._abort_claimed_wx_entry(entry, "⚠️ Telegram 原生通话连接失败，已挂断")
                elif isinstance(wx_res, Exception):
                    log.warning("WeChat call claim for VoIP failed: %s", wx_res)
                    mode = ctx.get("mode")
                    if mode == "outgoing_dial" and isinstance(ctx.get("dial_req"), dict):
                        req = ctx["dial_req"]
                        if req.get("live"):
                            await self._close_dial_request(req, f"⚠️ {_esc(str(wx_res))}")
                    else:
                        if mode == "incoming_offer" and isinstance(ctx.get("entry"), dict):
                            await self._sync_call_msg(ctx["entry"])
                        await self.notify(f"⚠️ 原生通话接听失败：{_esc(str(wx_res))}", parse_mode="html")
                if isinstance(tg_res, Exception):
                    log.warning("Telegram P2P VoIP confirm failed: %s", tg_res)
                await self._teardown_active_voip_call(discard_tg=True, reason="hangup")
                if cancelled_err is not None:
                    raise cancelled_err
                return
            assert entry is not None
            try:
                self._start_voip_media_session(ctx, entry, owner_token, readied)
                session_started = True
            except Exception as e:
                log.warning("Could not start VoIP media session for %s: %s", entry["call_id"], e)
                await self._abort_claimed_wx_entry(entry, "⚠️ Telegram 原生通话媒体初始化失败，已挂断")
                await self._teardown_active_voip_call(discard_tg=True, reason="hangup")
                return
        finally:
            self._voip_ready_holds = max(0, self._voip_ready_holds - 1)
            if ctx.get("wx_readied") and not session_started:
                await self._withdraw_call_readiness()

        await self._replay_orphan_call_state(entry["call_id"])
        await self._sync_call_msg(entry)

    async def _on_wx_voip_accepted(self, ctx: dict[str, Any], pcall: Any) -> None:
        mode = ctx.get("mode")
        if mode == "incoming_offer":
            entry = ctx["entry"]
            if (
                entry.get("terminal")
                or entry.get("stage") not in ("pending", "offered")
                or entry.get("claimed_by") not in (None, "voip")
                or entry.get("answering")
                or entry.get("rejecting")
            ):
                await self._teardown_active_voip_call(discard_tg=True, reason="hangup")
                return
            ctx["owns_entry_claim"] = True
            entry["claimed_by"] = "voip"
            entry["answering"] = True
        elif mode == "incoming_invite":
            inv = ctx["invite"]
            if (
                not inv.get("live")
                or inv.get("joined_call")
                or inv.get("claimed_by") not in (None, "voip")
                or inv.get("joining")
            ):
                await self._teardown_active_voip_call(discard_tg=True, reason="hangup")
                return
            ctx["owns_inv_claim"] = True
            inv["claimed_by"] = "voip"
            inv["joining"] = True
        elif mode == "outgoing_dial":
            req = ctx["dial_req"]
            if not req.get("live") or req.get("call_id"):
                await self._teardown_active_voip_call(discard_tg=True, reason="hangup")
                return
            ctx["owns_dial_claim"] = True
            req["voip_callback_ringing"] = False
            req["claimed_by"] = "voip"
        else:
            await self._teardown_active_voip_call(discard_tg=True, reason="hangup")
            return

        await self._finalize_parallel_voip_handshake(
            ctx,
            self._confirm_and_connect_tg_p2p(ctx, pcall),
            self._claim_wechat_for_voip_ctx(ctx),
        )

    async def _on_wx_voip_discarded(
        self, ctx: dict[str, Any], *, was_accepted: bool, reason_obj: Any
    ) -> None:
        mode = ctx.get("mode")
        if not was_accepted:
            # Only an explicit user decline (Busy / Hangup) rejects an incoming 1v1 WeChat call;
            # network drops (Disconnect), timeouts (Missed), or PhoneCallEmpty leave mobile WeChat ringing.
            is_user_decline = isinstance(
                reason_obj, (types.PhoneCallDiscardReasonBusy, types.PhoneCallDiscardReasonHangup)
            ) and not ctx.get("reverse_incoming")
            if mode == "incoming_offer":
                entry = ctx.get("entry")
                if (
                    isinstance(entry, dict)
                    and is_user_decline
                    and not entry.get("terminal")
                    and entry.get("stage") in ("pending", "offered")
                    and entry.get("claimed_by") is None
                    and not entry.get("rejecting")
                    and not entry.get("answering")
                ):
                    await self._reject_call(entry)
            elif mode == "outgoing_dial":
                req = ctx.get("dial_req")
                if isinstance(req, dict):
                    req["dialing"] = False
                    req["voip_callback_ringing"] = False
                    if req.get("live") and not req.get("call_id"):
                        if is_user_decline:
                            await self._close_dial_request(req, "⚪ 已在 Telegram 取消呼叫")
                        else:
                            req["status_text"] = "⚪ 原生回拨未接听，可重新点击下方按钮发起呼叫"
                            await self._sync_dial_msg(req)
            return

        entry = ctx.get("entry")
        if isinstance(entry, dict) and not entry.get("terminal"):
            await self.voip_hangup(entry, quiet=True)

    @staticmethod
    def _voip_ringing_out(entry: dict) -> bool:
        return entry.get("direction") == "outgoing" and entry.get("stage") in ("dialing", "ringing")

    async def _voip_send_end_call(self, entry: dict) -> dict:
        cmd = "call.cancel" if self._voip_ringing_out(entry) else "call.hangup"
        return await self._voip_wx_command(
            {"type": cmd, "callId": entry["call_id"], "expectedRevision": entry["revision"]}
        )

    async def voip_hangup(self, entry: dict, *, quiet: bool = False, status: str | None = None) -> None:
        cid = entry["call_id"]
        active = self._active_voip_call
        if active is not None and active.get("wx_call_id") == cid:
            await self._teardown_active_voip_call(discard_tg=True, reason="hangup")
        if sess := self._voip_sessions.get(cid):
            await sess.close()
        if entry.get("terminal"):
            return
        if status is None:
            status = "📴 已在 Telegram 取消呼叫" if self._voip_ringing_out(entry) else "📴 已在 Telegram 挂断"
        try:
            res = await self._voip_send_end_call(entry)
            if res.get("status") == "error" and res.get("code") == "stale" and not entry["terminal"]:
                res = await self._voip_send_end_call(entry)
        except VoipCallError:
            if quiet:
                return
            raise
        if res.get("status") in ("accepted", "replayed"):
            if not entry["terminal"]:
                entry["hungup_by_tg"] = True
                entry["status_text"] = status
            await self._sync_call_msg(entry)
            return
        if quiet:
            log.info("VoIP hangup of %s failed: %s", cid, res.get("code"))
            return
        raise VoipCallError(_voip_err_text(res.get("code"), "挂断失败"))

    async def voip_invite(self, entry: dict, contact_ids: list[str], names: dict[str, str]) -> None:
        if not self.voip_can_invite(entry):
            raise VoipCallError("群通话已结束，或当前 agent-wechat 不支持追加邀请")
        if not contact_ids:
            raise VoipCallError("还没有选择要邀请的群成员")
        if len(contact_ids) > VOIP_MAX_INVITEES:
            raise VoipCallError(f"一次最多邀请 {VOIP_MAX_INVITEES} 人")
        res = await self._voip_wx_command(
            {"type": "call.invite", "callId": entry["call_id"], "contactIds": contact_ids}
        )
        if res.get("status") not in ("accepted", "replayed"):
            raise VoipCallError(_voip_err_text(res.get("code"), "agent-wechat 拒绝了邀请"))
        invitees = entry.setdefault("invitees", {})
        failed = entry.setdefault("invite_failed", {})
        for cid in contact_ids:
            invitees[cid] = names.get(cid) or invitees.get(cid) or cid
            failed.pop(cid, None)
        await self._sync_call_msg(entry)

    async def on_wx_call_entry_changed_voip(self, entry: dict) -> None:
        cid = entry["call_id"]
        sess = self._voip_sessions.get(cid)
        if sess is not None:
            sess.changed.set()
            if entry.get("terminal") and not sess.closed:
                if entry.get("stage") == "ending":
                    sess.schedule_ending_close()
                    return
                await sess.close()
        ctx = self._active_voip_call
        if ctx is not None and ctx.get("wx_call_id") == cid:
            should_stop = (
                (bool(entry.get("terminal")) and entry.get("stage") != "ending")
                or entry.get("claimed_by") == "webapp"
                or (not ctx.get("accepted") and entry.get("stage") not in ("pending", "offered"))
            )
            if should_stop:
                await self._teardown_active_voip_call(discard_tg=True, reason="hangup")

    async def on_wx_conf_invite_changed_voip(self, inv: dict) -> None:
        ctx = self._active_voip_call
        if (
            ctx is not None
            and ctx.get("mode") == "incoming_invite"
            and ctx.get("invitation_id") == inv.get("invitation_id")
        ):
            if (
                (not inv.get("live") and not inv.get("joined_call"))
                or inv.get("claimed_by") == "webapp"
                or (not inv.get("joined_call") and not self.voip_can_join(inv))
            ):
                await self._teardown_active_voip_call(discard_tg=True, reason="hangup")

    async def on_wx_track_event_voip(self, event: dict) -> None:
        sess = self._voip_sessions.get(event.get("callId") or "")
        if sess is not None and not sess.closed:
            await sess.on_track_event(event)

    async def on_wx_remote_camera_changed_voip(self, entry: dict) -> None:
        sess = self._voip_sessions.get(entry["call_id"])
        if sess is not None and not sess.closed:
            await sess.on_remote_camera_or_participants_changed()

    # ------------------------------------------------------------------ Reverse incoming Telegram -> VoIP call
    def _find_reverse_tg_target(self) -> tuple[str, dict] | None:
        for entry in reversed(list(self._active_calls.values())):
            if (
                not entry.get("terminal")
                and entry.get("kind") == "direct"
                and entry.get("stage") in ("pending", "offered")
                and entry.get("claimed_by") is None
                and not entry.get("answering")
                and not entry.get("rejecting")
                and self.voip_can_answer(entry)
            ):
                return "incoming_offer", entry
        for inv in reversed(list(self._conf_invites.values())):
            if (
                inv.get("live")
                and not inv.get("joined_call")
                and inv.get("claimed_by") is None
                and not inv.get("joining")
                and self.voip_can_join(inv)
            ):
                return "incoming_invite", inv
        for req in reversed(list(self._dial_requests.values())):
            if (
                req.get("live")
                and not req.get("dialing")
                and not req.get("call_id")
                and not req.get("invite_call")
            ):
                conf = req.get("kind") == "conference"
                if conf and not req.get("selected"):
                    continue
                if self.voip_can_dial(conf, video=False) or self.voip_can_dial(conf, video=True):
                    return "outgoing_dial", req
        return None

    async def _bridge_reverse_tg_call(self, pcall: Any) -> bool:
        if (
            not self.voip_enabled
            or not self._voip_ntg_available()
            or self._calls_sock is None
            or self._calls_sock.closed
            or not self.owner_id
        ):
            return False
        found = self._find_reverse_tg_target()
        if found is None:
            return False
        tmode, target_obj = found
        pcall_video = bool(getattr(pcall, "video", False))
        if tmode == "incoming_offer":
            is_video = pcall_video and target_obj.get("call_type") == "video" and self.voip_can_video_1v1()
            video_capable = is_video
            target_obj["claimed_by"] = "voip"
            target_obj["answering"] = True
        elif tmode == "incoming_invite":
            video_capable = self.voip_can_video_conf()
            is_video = pcall_video and video_capable
            target_obj["claimed_by"] = "voip"
            target_obj["joining"] = True
        else:
            conf = target_obj.get("kind") == "conference"
            is_video = pcall_video and self.voip_can_dial(conf, video=True)
            video_capable = is_video or (conf and self.voip_can_video_conf())
            target_obj["claimed_by"] = "voip"
            target_obj["dialing"] = True
            target_obj["call_type"] = "video" if is_video else "voice"

        uid = int(self.owner_id)
        peer = types.InputPhoneCall(id=pcall.id, access_hash=pcall.access_hash)
        ctx: dict[str, Any] = {
            "mode": tmode,
            "reverse_incoming": True,
            "user_id": uid,
            "tg_call_id": pcall.id,
            "tg_access_hash": pcall.access_hash,
            "video": is_video,
            "video_capable": video_capable,
            "accepted": False,
            "p2p_connected": False,
            "started_at": time.monotonic(),
            "tasks": set(),
        }
        if tmode == "incoming_offer":
            ctx["entry"] = target_obj
            ctx["wx_call_id"] = target_obj["call_id"]
            ctx["owns_entry_claim"] = True
        elif tmode == "incoming_invite":
            ctx["invite"] = target_obj
            ctx["invitation_id"] = target_obj["invitation_id"]
            ctx["owns_inv_claim"] = True
        else:
            ctx["dial_req"] = target_obj
            ctx["dial_id"] = target_obj["dial_id"]
            ctx["owns_dial_claim"] = True
        self._note_tg_call_id(pcall.id)
        self._active_voip_call = ctx

        try:
            ntg_mod, ntg = self._ensure_ntg()
            await self.voip_user(functions.phone.ReceivedCallRequest(peer=peer))
            await ntg.create_p2p_call(uid)
            vw, vh, vfps = await self._configure_ntg_call_streams(
                ntg_mod, ntg, uid, is_video=is_video, allow_video_upgrade=video_capable
            )
            ctx["tg_video_dims"] = (vw, vh, vfps)
            dh_cfg = await self._get_voip_dh_config(ntg_mod)
            g_b = await ntg.init_exchange(uid, dh_cfg, bytes(pcall.g_a_hash))
            protocol = self._build_phone_protocol(ntg)
            ctx["protocol"] = protocol
            await self.voip_user(functions.phone.AcceptCallRequest(peer=peer, g_b=g_b, protocol=protocol))
            return True
        except Exception as e:
            log.warning("Could not accept reverse Telegram VoIP call: %s", e)
            if tmode == "incoming_offer":
                target_obj["answering"] = False
                target_obj["claimed_by"] = None
            elif tmode == "incoming_invite":
                target_obj["joining"] = False
                target_obj["claimed_by"] = None
            else:
                target_obj["dialing"] = False
                target_obj["claimed_by"] = None
            await self._teardown_active_voip_call(discard_tg=True, reason="hangup")
            return True

    async def _complete_reverse_tg_call(self, ctx: dict[str, Any], pcall: Any) -> None:
        await self._finalize_parallel_voip_handshake(
            ctx,
            self._exchange_and_connect_reverse_tg_p2p(ctx, pcall),
            self._claim_wechat_for_voip_ctx(ctx),
        )
