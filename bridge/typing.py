"""Outbound WeChat typing & voice-recording indicators mirrored from Telegram MTProto (agent-wechat >= 4.8.0).

In MTProto mode (both `groups` and `topics` when `TG_API_ID` + `TG_API_HASH` are configured), the bot
client receives `UpdateChatUserTyping` / `UpdateChannelUserTyping` whenever the bridge owner types or
records voice in a bridged group/topic. We mirror those actions best-effort to 1:1 personal WeChat
chats via `PUT /v1/accounts/{a}/threads/{id}/typing`, with refresh throttling, 6s idle auto-clear,
clear-on-send, and silent downgrade on `agent-wechat < 4.8.0`.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from telethon import types

from .wechat import WeChatError, is_typing_supported_thread

log = logging.getLogger("typing")

TYPING_REFRESH_MIN_SECONDS = 4.0
TYPING_IDLE_CLEAR_SECONDS = 6.0

_RECORDING_ACTIONS = tuple(
    cls for cls in (
        getattr(types, "SendMessageRecordAudioAction", None),
        getattr(types, "SendMessageUploadAudioAction", None),
        getattr(types, "SendMessageRecordRoundAction", None),
        getattr(types, "SendMessageRecordVideoAction", None),
    )
    if cls is not None
)

_TYPING_ACTIONS = tuple(
    cls for cls in (
        getattr(types, "SendMessageTypingAction", None),
        getattr(types, "SendMessageUploadPhotoAction", None),
        getattr(types, "SendMessageUploadVideoAction", None),
        getattr(types, "SendMessageUploadDocumentAction", None),
        getattr(types, "SendMessageChooseStickerAction", None),
        getattr(types, "SendMessageEmojiInteraction", None),
    )
    if cls is not None
)


def _classify_tg_action(action: Any) -> tuple[bool, str] | None:
    """Map a Telethon `SendMessageAction` to `(active, mode)`, or None to ignore."""
    if isinstance(action, types.SendMessageCancelAction):
        return False, ""
    if _RECORDING_ACTIONS and isinstance(action, _RECORDING_ACTIONS):
        return True, "recording"
    if _TYPING_ACTIONS and isinstance(action, _TYPING_ACTIONS):
        return True, "typing"
    return None


class TypingMixin:
    """Mixin on `Bridge` mirroring Telegram MTProto typing/recording state to WeChat 1:1 chats."""

    def _init_typing(self) -> None:
        self._wx_typing_supported: bool | None = None
        self._typing_refresh_seconds: float = TYPING_REFRESH_MIN_SECONDS
        self._typing_idle_seconds: float = TYPING_IDLE_CLEAR_SECONDS
        # thread_id -> {"active": bool, "mode": str, "last_sent": float, "timer": Task | None}
        self._wx_typing_state: dict[str, dict[str, Any]] = {}

    def _resolve_typing_thread(self, update: Any) -> str | None:
        if isinstance(update, types.UpdateChatUserTyping):
            chat_id = -abs(int(update.chat_id))
            return self.store.thread_for_chat(chat_id) or self.store.thread_for_topic_group(chat_id)
        if isinstance(update, types.UpdateChannelUserTyping):
            chat_id = -1000000000000 - abs(int(update.channel_id))
            if self._is_forum_chat(chat_id):
                topic_id = getattr(update, "top_msg_id", None)
                if not topic_id:
                    return None
                return self.store.thread_for_topic(chat_id, int(topic_id))
            return self.store.thread_for_chat(chat_id) or self.store.thread_for_topic_group(chat_id)
        return None

    async def on_tg_typing(self, update: Any) -> None:
        """Handle Telegram MTProto typing/recording updates from the bridge owner."""
        if not self.cfg.bridge.typing_indicator or not self.wx_ready or not self.owner_id:
            return
        if self._wx_typing_supported is False:
            return
        from_id = getattr(update, "from_id", None)
        if not (isinstance(from_id, types.PeerUser) and from_id.user_id == self.owner_id):
            return
        classified = _classify_tg_action(getattr(update, "action", None))
        if classified is None:
            return
        thread_id = self._resolve_typing_thread(update)
        if not is_typing_supported_thread(thread_id, self._self_wxid):
            return

        active, mode = classified
        if active:
            await self._set_wx_typing_active(thread_id, mode)
        else:
            await self._clear_wx_typing(thread_id, send_stop=True)

    async def _set_wx_typing_active(self, thread_id: str, mode: str) -> None:
        now = time.monotonic()
        st = self._wx_typing_state.get(thread_id)
        if st is None:
            st = {"active": False, "mode": mode, "last_sent": 0.0, "timer": None}
            self._wx_typing_state[thread_id] = st

        self._arm_typing_idle_timer(thread_id, st)

        same_active = st["active"] and st["mode"] == mode
        if same_active and (now - st["last_sent"]) < max(0.0, float(self._typing_refresh_seconds)):
            return

        st["active"] = True
        st["mode"] = mode
        st["last_sent"] = now
        await self._send_wx_typing_best_effort(thread_id, active=True, mode=mode)

    def _arm_typing_idle_timer(self, thread_id: str, st: dict[str, Any]) -> None:
        old = st.get("timer")
        if old is not None and not old.done():
            old.cancel()
        idle = max(0.0, float(self._typing_idle_seconds))
        if idle <= 0:
            st["timer"] = None
            return

        async def _expire(tid: str = thread_id, state_ref: dict[str, Any] = st, delay: float = idle) -> None:
            try:
                await asyncio.sleep(delay)
                if self._wx_typing_state.get(tid) is state_ref and state_ref.get("active"):
                    state_ref["timer"] = None
                    await self._clear_wx_typing(tid, send_stop=True)
            except asyncio.CancelledError:
                return
            except Exception:
                log.debug("Typing idle clear failed for %s", tid, exc_info=True)

        st["timer"] = self._spawn_bg(_expire())

    async def _clear_wx_typing(self, thread_id: str, *, send_stop: bool) -> None:
        st = self._wx_typing_state.pop(thread_id, None)
        if st is None:
            return
        old = st.get("timer")
        if old is not None and not old.done():
            old.cancel()
        if send_stop and st.get("active"):
            last_mode = st.get("mode") if st.get("mode") in ("typing", "recording") else "typing"
            await self._send_wx_typing_best_effort(thread_id, active=False, mode=last_mode)

    def _clear_wx_typing_on_send(self, thread_id: str, *, is_text: bool) -> None:
        """Clear local typing state when sending a message; explicitly send stop for non-text/recording."""
        st = self._wx_typing_state.pop(thread_id, None)
        if st is None:
            return
        old = st.get("timer")
        if old is not None and not old.done():
            old.cancel()
        if not st.get("active") or self._wx_typing_supported is False:
            return
        last_mode = st.get("mode") if st.get("mode") in ("typing", "recording") else "typing"
        if not is_text or last_mode == "recording":
            self._spawn_bg(self._send_wx_typing_best_effort(thread_id, active=False, mode=last_mode))

    async def _send_wx_typing_best_effort(self, thread_id: str, *, active: bool, mode: str) -> None:
        if self._wx_typing_supported is False or not self.wx_ready:
            return
        try:
            await self.wx.set_thread_typing(thread_id, active=active, mode=mode)
            self._wx_typing_supported = True
        except WeChatError as e:
            if e.status in (404, 405, 501):
                self._wx_typing_supported = False
                log.info("agent-wechat does not support PUT /threads/{id}/typing (%s %s); disabling typing indicator",
                         e.status, e.code)
                self._cancel_all_typing_timers()
            else:
                log.debug("WeChat typing update failed for %s: %s", thread_id, e)
        except Exception as e:
            log.debug("WeChat typing update error for %s: %s", thread_id, e)

    def _cancel_all_typing_timers(self) -> None:
        for st in self._wx_typing_state.values():
            old = st.get("timer")
            if old is not None and not old.done():
                old.cancel()
        self._wx_typing_state.clear()
