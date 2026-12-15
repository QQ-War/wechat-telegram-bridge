"""Ordinary WeChat Red Packet Mini App routes, RPC (`inspect`/`detail`/`more`/`open`), and avatar proxy."""
from __future__ import annotations

import json
import logging
import secrets
from urllib.parse import quote

import httpx
from aiohttp import web

from ..red_packets import (
    SETTLED_RED_PACKET_STATUSES,
    _POST_SEND_TRANSPORT_ERRORS,
    _resolved_red_packet_status,
    is_pre_send_open_error,
    reconcile_red_packet_uncertain,
    red_packet_api_error,
)
from ..web import load_text
from ..wechat import WeChatError, is_group_id
from .auth import (
    RED_PACKET_PREFIX,
    _ARTICLE_ID_RE,
    make_handoff_ticket,
    make_red_packet_sig,
    verify_handoff_ticket,
    verify_init_data,
    verify_red_packet_sig,
)

log = logging.getLogger(__name__)

_ALLOWED_AVATAR_EIDS_MAX = 200
_ALLOWED_AVATARS_PER_EID_MAX = 400


class RedPacketsWebMixin:
    """Ordinary red packet inspection, opening, and paginated receipt Mini App routes mixed into `WebApp`."""

    def red_packet_link(self, rpid: str) -> str:
        """Mini App link (`?startapp=p_<rpid>`) or signed browser URL for an ordinary red packet."""
        eid = str(rpid or "").strip()
        me = getattr(self.bridge, "bot_me", None)
        if self.app_name and me and me.username:
            return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={RED_PACKET_PREFIX}{eid}"
        sig = make_red_packet_sig(eid, self.bridge.cfg.telegram.bot_token)
        return f"{self.base_url}/red-packet/{quote(eid)}?sig={sig}"

    def _resolve_red_packet_entry(self, eid: str) -> dict | None:
        if not eid or not _ARTICLE_ID_RE.fullmatch(eid):
            return None
        return self.bridge.store.get_red_packet(eid)

    def _red_packet_shell(self, eid: str, *, sig: str = "") -> web.Response:
        nonce = secrets.token_urlsafe(12)
        resolved = self._resolve_red_packet_entry(eid)
        safe_eid = eid if resolved is not None else ""
        cfg = json.dumps(
            {
                "base": self.prefix,
                "eid": safe_eid,
                "sig": sig,
            },
            ensure_ascii=False,
        ).replace("<", "\\u003c").replace(">", "\\u003e")
        body = RED_PACKET_HTML.replace("__NONCE__", nonce).replace("__CFG__", cfg)
        return web.Response(
            text=body,
            content_type="text/html",
            charset="utf-8",
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": (
                    "default-src 'none'; "
                    f"script-src 'nonce-{nonce}' 'self'; "
                    "style-src 'unsafe-inline'; "
                    "connect-src 'self'; "
                    "img-src 'self' data: blob:; "
                    "base-uri 'none'; "
                    "form-action 'none'"
                ),
            },
        )

    async def _red_packet_page(self, request: web.Request) -> web.Response:
        return self._red_packet_shell(request.match_info["eid"], sig=request.query.get("sig", ""))

    def _authorize_red_packet(
        self, eid: str, *, init_data: str = "", ticket: str = "", sig: str = "",
    ) -> str:
        if self._resolve_red_packet_entry(eid) is None:
            return "红包链接无效或已过期"
        bot_token = self.bridge.cfg.telegram.bot_token
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is not None:
                if self.bridge.owner_id and uid != self.bridge.owner_id:
                    return "只有桥接账号本人可以查看或拆开红包"
                return ""
            if not (ticket and verify_handoff_ticket(ticket, f"p:{eid}", bot_token)) and not (
                sig and verify_red_packet_sig(sig, eid, bot_token)
            ):
                return "Telegram 身份校验失败，请从机器人消息重新打开"
            return ""
        if ticket and verify_handoff_ticket(ticket, f"p:{eid}", bot_token):
            return ""
        if sig and verify_red_packet_sig(sig, eid, bot_token):
            return ""
        return "请从 Telegram 机器人消息中的按钮打开红包"

    def _remember_red_packet_avatars(self, eid: str, thread_id: str, obj: dict | None) -> None:
        if not eid or not isinstance(obj, dict):
            return
        entry = self._red_packet_allowed_avatars.get(eid)
        if entry is None:
            allowed: set[str] = set()
            tid = thread_id
        else:
            allowed, old_tid = entry
            tid = thread_id or old_tid
            self._red_packet_allowed_avatars.move_to_end(eid)
        su = str(obj.get("senderUsername") or "").strip()
        if su and len(allowed) < _ALLOWED_AVATARS_PER_EID_MAX:
            allowed.add(su)
        detail = obj.get("detail") if isinstance(obj.get("detail"), dict) else None
        if detail and isinstance(detail.get("records"), list):
            for rec in detail["records"]:
                if not isinstance(rec, dict):
                    continue
                ru = str(rec.get("recipientUsername") or "").strip()
                if ru and len(allowed) < _ALLOWED_AVATARS_PER_EID_MAX:
                    allowed.add(ru)
        self._red_packet_allowed_avatars[eid] = (allowed, tid)
        while len(self._red_packet_allowed_avatars) > _ALLOWED_AVATAR_EIDS_MAX:
            self._red_packet_allowed_avatars.popitem(last=False)

    async def _enrich_red_packet_meta(
        self, obj: dict, wx_msg: str, fallback_thread: str,
    ) -> tuple[dict, str, str]:
        """Fill missing `senderUsername` and read fallback greeting/threadId from local `wx.message`."""
        out = dict(obj)
        thread_id = fallback_thread
        fallback_greeting = ""
        need_sender = not str(out.get("senderUsername") or "").strip()
        need_greeting = not str(out.get("wishing") or "").strip()
        need_is_sender = out.get("isSender") is None
        if need_sender or need_greeting or need_is_sender or not thread_id:
            try:
                msg = await self.bridge.wx.message(wx_msg)
            except Exception:
                msg = None
            if isinstance(msg, dict):
                thread_id = str(msg.get("threadId") or thread_id).strip()
                summary = msg.get("summary") if isinstance(msg.get("summary"), dict) else {}
                fallback_greeting = str(summary.get("greeting") or "").strip()
                if need_is_sender:
                    out["isSender"] = msg.get("direction") == "outgoing"
                if need_sender:
                    sender = str(msg.get("senderId") or "").strip()
                    if not sender and msg.get("direction") == "outgoing":
                        sender = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
                    if sender:
                        out["senderUsername"] = sender
        return out, fallback_greeting, thread_id

    async def _red_packet_data(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        init_data = str(payload.get("initData") or "")
        ticket_in = str(payload.get("ticket") or "")
        sig_in = str(payload.get("sig") or "")
        err = self._authorize_red_packet(eid, init_data=init_data, ticket=ticket_in, sig=sig_in)
        if err:
            return web.json_response(
                {"error": err},
                status=404 if ("无效" in err or "过期" in err) else 403,
                headers={"Cache-Control": "no-store"},
            )
        if not self.bridge.wx_ready:
            return web.json_response(
                {"error": "微信尚未登录，请先在 Telegram 发送 /wxlogin 登录后重试", "code": "auth_required"},
                status=503,
                headers={"Cache-Control": "no-store"},
            )

        resolved = self._resolve_red_packet_entry(eid)
        assert resolved is not None
        wx_msg = str(resolved.get("wx_msg") or "").strip()
        thread_id = str(resolved.get("wx_thread") or "").strip()
        if not wx_msg:
            return web.json_response(
                {"error": "红包消息记录无效"},
                status=404,
                headers={"Cache-Control": "no-store"},
            )

        ticket = make_handoff_ticket(f"p:{eid}", self.bridge.cfg.telegram.bot_token)
        action = str(payload.get("action") or "inspect").strip()

        if action == "inspect":
            try:
                view = await self.bridge.wx.red_packet(wx_msg, detail=False)
            except WeChatError as e:
                return web.json_response(
                    {"error": red_packet_api_error(e), "code": e.code},
                    status=e.status if 400 <= e.status < 600 else 502,
                    headers={"Cache-Control": "no-store"},
                )
            except Exception as e:
                log.warning("Mini App red packet inspect failed for %s: %s", wx_msg, e)
                return web.json_response(
                    {"error": "暂时无法获取红包信息，请稍后重试"},
                    status=502,
                    headers={"Cache-Control": "no-store"},
                )
            view, fallback_greeting, thread_id = await self._enrich_red_packet_meta(view, wx_msg, thread_id)
            self._remember_red_packet_avatars(eid, thread_id, view)

            cleared_uncertain, is_settled = reconcile_red_packet_uncertain(
                self.bridge._red_packet_uncertain, wx_msg, view, from_cover_inspect=True,
            )
            status = str(view.get("redPacketStatus") or "").strip()
            if cleared_uncertain or is_settled:
                vd = view.get("detail") if isinstance(view.get("detail"), dict) else None
                va = int(vd.get("amountCents") or 0) if vd else 0
                self._spawn(self.bridge._sync_bridged_red_packet_msg(
                    wx_msg, None, red_packet_status=status,
                    claimed_cents=va if (status == "opened" and va > 0) else 0,
                ))
            return web.json_response(
                {
                    "ok": True,
                    "ticket": ticket,
                    "view": view,
                    "fallbackGreeting": fallback_greeting,
                    "isGroup": is_group_id(thread_id),
                },
                headers={"Cache-Control": "no-store"},
            )

        if action == "detail":
            try:
                view = await self.bridge.wx.red_packet(wx_msg, detail=True)
            except WeChatError as e:
                return web.json_response(
                    {"error": red_packet_api_error(e), "code": e.code},
                    status=e.status if 400 <= e.status < 600 else 502,
                    headers={"Cache-Control": "no-store"},
                )
            except Exception as e:
                log.warning("Mini App red packet detail failed for %s: %s", wx_msg, e)
                return web.json_response(
                    {"error": "暂时无法获取领取详情，请稍后重试"},
                    status=502,
                    headers={"Cache-Control": "no-store"},
                )
            view, fallback_greeting, thread_id = await self._enrich_red_packet_meta(view, wx_msg, thread_id)
            self._remember_red_packet_avatars(eid, thread_id, view)
            _, is_settled = reconcile_red_packet_uncertain(
                self.bridge._red_packet_uncertain, wx_msg, view, from_cover_inspect=False,
            )
            status = str(view.get("redPacketStatus") or "").strip()
            if is_settled:
                vd = view.get("detail") if isinstance(view.get("detail"), dict) else None
                va = int(vd.get("amountCents") or 0) if vd else 0
                self._spawn(self.bridge._sync_bridged_red_packet_msg(
                    wx_msg, None, red_packet_status=status,
                    claimed_cents=va if (status == "opened" and va > 0) else 0,
                ))
            return web.json_response(
                {
                    "ok": True,
                    "ticket": ticket,
                    "view": view,
                    "fallbackGreeting": fallback_greeting,
                    "isGroup": is_group_id(thread_id),
                },
                headers={"Cache-Control": "no-store"},
            )

        if action == "more":
            raw_offset = payload.get("offset")
            before_ts = str(payload.get("beforeTimestamp") or "").strip()
            raw_limit = payload.get("limit")
            if isinstance(raw_offset, bool) or not isinstance(raw_offset, int) or raw_offset <= 0 or not before_ts:
                return web.json_response(
                    {"error": "分页参数无效"},
                    status=400,
                    headers={"Cache-Control": "no-store"},
                )
            limit: int | None = None
            if raw_limit is not None:
                if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or not (1 <= raw_limit <= 50):
                    return web.json_response(
                        {"error": "分页条数无效"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                limit = raw_limit
            try:
                view = await self.bridge.wx.red_packet(
                    wx_msg, detail=True, offset=raw_offset, before_timestamp=before_ts, limit=limit,
                )
            except WeChatError as e:
                return web.json_response(
                    {"error": red_packet_api_error(e), "code": e.code},
                    status=e.status if 400 <= e.status < 600 else 502,
                    headers={"Cache-Control": "no-store"},
                )
            except Exception as e:
                log.warning("Mini App red packet more failed for %s: %s", wx_msg, e)
                return web.json_response(
                    {"error": "暂时无法加载更多记录，请稍后重试"},
                    status=502,
                    headers={"Cache-Control": "no-store"},
                )
            self._remember_red_packet_avatars(eid, thread_id, view)
            return web.json_response(
                {"ok": True, "ticket": ticket, "view": view},
                headers={"Cache-Control": "no-store"},
            )

        if action == "open":
            if wx_msg in self.bridge._red_packet_busy:
                return web.json_response(
                    {"error": "该红包正在拆开中，请稍候…", "code": "operation_in_progress"},
                    status=409,
                    headers={"Cache-Control": "no-store"},
                )
            if wx_msg in self.bridge._red_packet_uncertain:
                return web.json_response(
                    {
                        "ok": True,
                        "ticket": ticket,
                        "openResult": {"messageId": wx_msg, "outcome": "unknown", "sent": True},
                    },
                    headers={"Cache-Control": "no-store"},
                )
            open_res: dict | None = None
            pre_send_err: WeChatError | None = None
            outcome = "unknown"
            self.bridge._red_packet_busy.add(wx_msg)
            try:
                try:
                    open_res = await self.bridge.wx.open_red_packet(wx_msg)
                except Exception as e:
                    if is_pre_send_open_error(e):
                        assert isinstance(e, WeChatError)
                        pre_send_err = e
                    else:
                        if isinstance(e, (*_POST_SEND_TRANSPORT_ERRORS, WeChatError, httpx.HTTPError)):
                            log.warning(
                                "Mini App red packet open uncertain for %s (%s: %s); never retrying",
                                wx_msg, type(e).__name__, e,
                            )
                        else:
                            log.exception("Mini App red packet open failed unexpectedly for %s", wx_msg)
                        open_res = {"messageId": wx_msg, "outcome": "unknown", "sent": True}

                if pre_send_err is None:
                    outcome = str((open_res or {}).get("outcome") or "unknown").strip()
                    if outcome in ("done", "settled"):
                        self.bridge._red_packet_uncertain.discard(wx_msg)
                    elif outcome == "unknown":
                        self.bridge._red_packet_uncertain.add(wx_msg)
            finally:
                self.bridge._red_packet_busy.discard(wx_msg)

            if pre_send_err is not None:
                e = pre_send_err
                if e.code == "red_packet_target_unavailable":
                    try:
                        fresh = await self.bridge.wx.message(wx_msg)
                    except (WeChatError, httpx.HTTPError):
                        fresh = None
                    fsum = fresh.get("summary") if isinstance(fresh, dict) and isinstance(fresh.get("summary"), dict) else {}
                    fstatus = str(fsum.get("status") or "").strip()
                    if fresh is not None and fstatus in SETTLED_RED_PACKET_STATUSES:
                        self.bridge._red_packet_uncertain.discard(wx_msg)
                        await self.bridge._sync_bridged_red_packet_msg(wx_msg, fresh, red_packet_status=fstatus)
                return web.json_response(
                    {"error": red_packet_api_error(e), "code": e.code},
                    status=e.status if 400 <= e.status < 600 else 502,
                    headers={"Cache-Control": "no-store"},
                )

            assert open_res is not None
            open_res, _, thread_id = await self._enrich_red_packet_meta(open_res, wx_msg, thread_id)
            self._remember_red_packet_avatars(eid, thread_id, open_res)

            if outcome in ("done", "settled"):
                resolved_status = _resolved_red_packet_status(open_res)
                od = open_res.get("detail") if isinstance(open_res.get("detail"), dict) else None
                oa = int(od.get("amountCents") or 0) if od else 0
                await self.bridge._sync_bridged_red_packet_msg(
                    wx_msg, None, red_packet_status=resolved_status,
                    claimed_cents=oa if (resolved_status == "opened" and oa > 0) else 0,
                )
            elif outcome == "unknown":
                await self.bridge._sync_bridged_red_packet_msg(wx_msg, None)

            return web.json_response(
                {"ok": True, "ticket": ticket, "openResult": open_res},
                headers={"Cache-Control": "no-store"},
            )

        return web.json_response(
            {"error": f"不支持的操作：{action}"},
            status=400,
            headers={"Cache-Control": "no-store"},
        )

    async def _red_packet_avatar(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        uid = request.match_info["uid"]
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        if self._resolve_red_packet_entry(eid) is None:
            return web.Response(status=404, text="not found")
        if not verify_handoff_ticket(ticket, f"p:{eid}", bot_token):
            return web.Response(status=403, text="forbidden")
        entry = self._red_packet_allowed_avatars.get(eid)
        if entry is None or uid not in entry[0]:
            return web.Response(status=403, text="forbidden")
        thread_id = entry[1]
        got = await self._get_history_avatar(
            uid, room_ids=(thread_id,) if is_group_id(thread_id) else (),
        )
        if got is None:
            return web.Response(status=404, text="not found")
        raw, content_type = got
        return web.Response(
            body=raw,
            content_type=content_type,
            headers={
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
            },
        )


RED_PACKET_HTML = load_text("red_packet.html")
