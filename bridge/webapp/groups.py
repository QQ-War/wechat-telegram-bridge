"""WeChat Group Info & Management Mini App routes, live QR/avatar proxy, and RPC."""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from urllib.parse import quote

from aiohttp import web

from ..emojis import replace_wx_emojis
from ..groups import (
    ANNOUNCEMENT_MAX_CHARS,
    GROUP_ERRORS,
    GROUP_REMARK_MAX_BYTES,
    NAME_MAX_BYTES,
    PICK_MAX,
    _SYSTEM_IDS,
    _api_error,
    _label,
    _member_id,
    _member_label,
    group_error,
    op_outcome,
)
from ..wechat import WeChatError, is_group_id, is_wecom_group_id
from .auth import (
    GROUP_PREFIX,
    make_group_sig,
    make_stable_handoff_ticket,
    read_json_payload,
    render_miniapp_shell,
    should_sign_inapp_nav,
    verify_group_sig,
    verify_handoff_ticket,
    verify_init_data,
)
from .media import cached_binary_response

log = logging.getLogger(__name__)

_GROUP_ENTRY_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")
_GROUP_STEM_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{1,52}$")
_GROUP_CACHE_MAX = 120
_GROUP_CACHE_TTL = 180.0
_GROUP_CACHE_SOFT_TTL = 45.0


def _plain_outcome_notes(op: dict, names: dict[str, str] | None = None) -> tuple[str, str]:
    """Plain-text version of `groups.op_outcome` (unescaped for JSON API responses)."""
    status, detail = op_outcome(op, names)
    if status != "ok" or not detail:
        return status, detail
    # Rebuild unescaped member warnings cleanly from op.result when present
    result = op.get("result") if isinstance(op.get("result"), dict) else {}
    names = names or {}
    notes: list[str] = []
    odd = [m for m in result.get("members") or [] if isinstance(m, dict) and m.get("status") not in (None, 0)]
    unconfirmed = [_member_id(m) for m in result.get("unconfirmedMembers") or [] if _member_id(m)]
    if odd:
        who = "、".join(names.get(_member_id(m)) or _member_id(m) for m in odd)
        notes.append(f"以下成员未直接加入（可能需要确认邀请或无法添加）：{who}")
    if unconfirmed:
        who = "、".join(names.get(u) or u for u in unconfirmed)
        notes.append(f"以下成员结果未确认，请在手机微信上查看：{who}")
    return status, "\n".join(notes)


class GroupsWebMixin:
    """WeChat Group Management Mini App routes mixed into `WebApp`."""

    def group_link(self, room: str, *, tab: str = "", signed: bool = False) -> str:
        """Mini App link (`?startapp=g_<eid>`) or signed HTTPS URL for a WeChat group."""
        rid = str(room or "").strip()
        tab_norm = tab if tab in ("members", "qr", "announcement", "invite", "kick", "admins", "pins") else ""
        if not tab_norm and rid.endswith("@im.chatroom"):
            stem = rid[:-len("@im.chatroom")]
            eid = f"i_{stem}" if _GROUP_STEM_SAFE_RE.fullmatch(stem) else ""
        elif not tab_norm and rid.endswith("@chatroom"):
            stem = rid[:-len("@chatroom")]
            eid = f"r_{stem}" if _GROUP_STEM_SAFE_RE.fullmatch(stem) else ""
        else:
            eid = ""
        if not eid:
            eid = f"x_{secrets.token_hex(8)}"
            while len(self._group_entries) >= 500:
                self._group_entries.popitem(last=False)
            self._group_entries[eid] = (rid, tab_norm)
        me = getattr(self.bridge, "bot_me", None)
        if not signed and self.app_name and me and me.username:
            return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={GROUP_PREFIX}{eid}"
        sig = make_group_sig(eid, self.bridge.cfg.telegram.bot_token)
        return f"{self.base_url}/group/{quote(eid)}?sig={sig}"

    def _resolve_group_entry(self, eid: str) -> tuple[str, str] | None:
        if not eid or not _GROUP_ENTRY_RE.fullmatch(eid):
            return None
        if eid.startswith("r_") and _GROUP_STEM_SAFE_RE.fullmatch(eid[2:]):
            return f"{eid[2:]}@chatroom", ""
        if eid.startswith("i_") and _GROUP_STEM_SAFE_RE.fullmatch(eid[2:]):
            return f"{eid[2:]}@im.chatroom", ""
        if eid in self._group_entries:
            self._group_entries.move_to_end(eid)
            rid, tab = self._group_entries[eid]
            return None if (not rid or not is_group_id(rid)) else (rid, tab)
        return None

    def _group_shell(self, eid: str, *, sig: str = "") -> web.Response:
        resolved = self._resolve_group_entry(eid)
        safe_eid = eid if resolved is not None else ""
        init_tab = resolved[1] if resolved is not None else ""
        return render_miniapp_shell(
            "group.html",
            {
                "base": self.prefix,
                "eid": safe_eid,
                "sig": sig,
                "initialTab": init_tab,
            },
        )

    async def _group_page(self, request: web.Request) -> web.Response:
        return self._group_shell(request.match_info["eid"], sig=request.query.get("sig", ""))

    def _authorize_group(
        self, eid: str, *, init_data: str = "", ticket: str = "", sig: str = "",
    ) -> str:
        if self._resolve_group_entry(eid) is None:
            return "群聊管理链接无效或已过期"
        bot_token = self.bridge.cfg.telegram.bot_token
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is not None:
                if not self.bridge.owner_id or uid != self.bridge.owner_id:
                    return "只有桥接账号本人可以查看或管理群聊"
                return ""
            if not (ticket and verify_handoff_ticket(ticket, f"g:{eid}", bot_token)) and not (
                sig and verify_group_sig(sig, eid, bot_token)
            ):
                return "Telegram 身份校验失败，请从机器人消息重新打开"
            return ""
        if ticket and verify_handoff_ticket(ticket, f"g:{eid}", bot_token):
            return ""
        if sig and verify_group_sig(sig, eid, bot_token):
            return ""
        return "请从 Telegram 机器人消息中的按钮打开群聊管理"

    def _note_group_allowed_avatars(self, eid: str, uids: set[str], room: str) -> None:
        av = self._group_allowed_avatars.get(eid)
        if av is None:
            while len(self._group_allowed_avatars) >= 80:
                self._group_allowed_avatars.popitem(last=False)
            av = set()
            self._group_allowed_avatars[eid] = av
        else:
            self._group_allowed_avatars.move_to_end(eid)
        for u in uids:
            if u:
                av.add(u)
                if u.endswith("@openim"):
                    self._remember_openim_room(u, room)
        if len(av) > 3000:
            self._group_allowed_avatars[eid] = set(list(av)[-1500:])

    def _build_contact_inapp_url(self, uid: str, *, signed: bool = False) -> str:
        """Build a same-origin URL to open a member's Contact Profile Mini App with `?back=1`."""
        url = self.contact_link(uid, signed=signed)
        if "?startapp=" in url:
            start_param = url.split("?startapp=", 1)[1]
            return f"{self.prefix}/?tgWebAppStartParam={start_param}&back=1"
        if url.startswith(self.base_url):
            rel = url[len(self.base_url):]
            sep = "&" if "?" in rel else "?"
            return f"{self.prefix}{rel}{sep}back=1"
        return ""

    async def _refresh_group_bg(self, room: str) -> None:
        try:
            await self._get_group_cached(room, force=True)
        except Exception:
            log.debug("Background group refresh failed for %s", room, exc_info=True)

    async def _get_group_cached(self, room: str, *, force: bool = False) -> tuple[dict, list[dict], bool]:
        """Read `(group_dict, members_raw, members_unavailable)` concurrently with TTL cache & singleflight."""
        now = time.monotonic()
        if not force:
            cached = self._group_cache.get(room)
            if cached is not None:
                val, ts = cached
                age = now - ts
                if age < _GROUP_CACHE_TTL:
                    self._group_cache.move_to_end(room)
                    if age >= _GROUP_CACHE_SOFT_TTL and room not in self._group_inflight:
                        self._spawn(self._refresh_group_bg(room))
                    g_c, m_c, unavail_c = val
                    return dict(g_c), [dict(m) if isinstance(m, dict) else m for m in m_c], unavail_c

        task = None if force else self._group_inflight.get(room)
        if task is None:
            async def _fetch() -> tuple[dict, list[dict], bool]:
                async def _safe_members() -> tuple[list[dict], bool]:
                    try:
                        return await self.bridge.wx.group_members(room), False
                    except WeChatError as e:
                        log.info("Group Mini App could not list members of %s: %s", room, e.code)
                        return [], True

                async def _safe_thread() -> dict:
                    try:
                        return await self.bridge.wx.thread(room)
                    except WeChatError:
                        return {}

                g_obj, (m_raw, unavail), th = await asyncio.gather(
                    self.bridge.wx.group(room),
                    _safe_members(),
                    _safe_thread(),
                )
                g_copy = dict(g_obj)
                self_id_g = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
                if not unavail and m_raw and self_id_g and g_copy.get("isInGroup") is not False:
                    member_ids = {
                        str(m.get("id") or m.get("username") or "").strip()
                        for m in m_raw
                        if isinstance(m, dict)
                    }
                    member_ids.discard("")
                    if member_ids and self_id_g not in member_ids:
                        g_copy["isInGroup"] = False
                if isinstance(th, dict):
                    if isinstance(th.get("pinned"), bool):
                        g_copy["pinned"] = th["pinned"]
                    if not isinstance(g_copy.get("muted"), bool) and isinstance(th.get("muted"), bool):
                        g_copy["muted"] = th["muted"]
                    if "folded" in th:
                        g_copy["folded"] = bool(th.get("folded"))
                entry = (g_copy, list(m_raw), unavail)
                now_g = time.monotonic()
                self._group_cache[room] = (entry, now_g)
                self._group_cache.move_to_end(room)
                while len(self._group_cache) > _GROUP_CACHE_MAX:
                    self._group_cache.popitem(last=False)
                # Backfill lightweight directory group metadata so large-directory summary entries stay up to date
                if hasattr(self, "_seed_group_meta_from_detail"):
                    self._seed_group_meta_from_detail(room, g_copy, now_g)
                if not unavail and m_raw and hasattr(self.bridge, "_record_group_snapshot_if_missing"):
                    self.bridge._record_group_snapshot_if_missing(room, g_copy, m_raw)
                return entry

            task = asyncio.create_task(_fetch())
            self._group_inflight[room] = task

            def _cleanup(t: asyncio.Task, k: str = room) -> None:
                if self._group_inflight.get(k) is t:
                    self._group_inflight.pop(k, None)
                if not t.cancelled():
                    t.exception()

            task.add_done_callback(_cleanup)
        g_r, m_r, unavail_r = await asyncio.shield(task)
        return dict(g_r), [dict(m) if isinstance(m, dict) else m for m in m_r], unavail_r

    async def prewarm_group(self, room: str) -> None:
        """Warm group info and member list into RAM without blocking callers."""
        rid = str(room or "").strip()
        if not rid or not is_group_id(rid) or not getattr(self.bridge, "wx_ready", False):
            return
        try:
            await self._get_group_cached(rid)
        except Exception:
            log.debug("Group prewarm failed for %s", rid, exc_info=True)

    def maybe_prewarm_group(self, room: str) -> None:
        """Trigger background group prewarm when live background caching is enabled."""
        if self._bg_prewarm_enabled and getattr(self.bridge, "wx_ready", False) and room and is_group_id(room):
            self._spawn(self.prewarm_group(room))

    async def _build_group_state(
        self,
        room: str,
        eid: str,
        ticket: str,
        *,
        fresh_names: bool = False,
        force: bool = False,
    ) -> dict:
        g, members_raw, members_unavailable = await self._get_group_cached(room, force=force)

        self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
        owner_id = str(g.get("ownerId") or "").strip()
        admin_ids = {
            str(a).strip() for a in (g.get("administratorIds") or [])
            if a and str(a).strip() != owner_id
        }

        seen_uids: set[str] = set()
        members_out: list[dict] = []
        members_by_id: dict[str, dict] = {}
        t_q = quote(ticket, safe="")

        for m in members_raw:
            if not isinstance(m, dict):
                continue
            uid = str(m.get("id") or m.get("username") or "").strip()
            if not uid or uid in members_by_id:
                continue
            members_by_id[uid] = m
            seen_uids.add(uid)
            known_remark = "" if fresh_names else (self.bridge._known_remark(uid) or "")
            label = known_remark or _member_label(m, uid) or uid
            role = "owner" if (owner_id and uid == owner_id) else ("admin" if uid in admin_ids else "")
            is_self = bool(self_id and uid == self_id)
            members_out.append({
                "id": uid,
                "name": label,
                "nameRendered": replace_wx_emojis(label),
                "groupNickname": str(m.get("roomDisplayName") or "").strip(),
                "nickname": str(m.get("nickname") or "").strip(),
                "role": role,
                "isSelf": is_self,
                "avatarUrl": self._append_avatar_ver(
                    f"{self.prefix}/group/{quote(eid)}/avatar/{quote(uid, safe='')}?ticket={t_q}",
                    uid,
                ),
            })

        # Sort owner first, then admins, keeping WeChat's original order for regular members
        role_rank = {"owner": 0, "admin": 1, "": 2}
        members_out.sort(key=lambda item: role_rank.get(item["role"], 2))

        if seen_uids:
            self._note_group_allowed_avatars(eid, seen_uids, room)
            for u in seen_uids:
                self._remember_member_room(u, room)

        owner_name = ""
        if owner_id:
            owner_name = await self.bridge._group_member_name(
                room, owner_id, members_by_id.get(owner_id), fresh=fresh_names,
            )

        raw_name = str(g.get("name") or "").strip()
        raw_remark = str(g.get("remark") or "").strip()
        display_name = raw_name or str(g.get("displayName") or "").strip() or room
        raw_my_name = str(g.get("myDisplayName") or "").strip()
        raw_ann = str(g.get("announcement") or "").strip()
        is_in_group = g.get("isInGroup") is not False
        is_wecom = is_wecom_group_id(room)
        is_owner = bool(self_id and owner_id and self_id == owner_id)
        not_mgr = self.bridge._not_manager(g)
        is_manager = not bool(not_mgr)
        muted = g.get("muted")
        pinned = g.get("pinned")
        saved = g.get("savedToContacts")
        join_approval = g.get("joinApproval")
        can_fold = bool(is_in_group and not is_wecom)

        return {
            "group": {
                "id": room,
                "name": raw_name,
                "nameRendered": replace_wx_emojis(raw_name),
                "displayName": display_name,
                "displayNameRendered": replace_wx_emojis(display_name),
                "remark": raw_remark,
                "myDisplayName": raw_my_name,
                "announcement": raw_ann,
                "announcementRendered": replace_wx_emojis(raw_ann),
                "muted": muted if isinstance(muted, bool) else None,
                "pinned": (pinned if isinstance(pinned, bool) else False) if is_in_group else None,
                "folded": bool(g.get("folded")) if can_fold else None,
                "savedToContacts": saved if isinstance(saved, bool) else None,
                "joinApproval": join_approval if isinstance(join_approval, bool) else None,
                "isInGroup": is_in_group,
                "isWecom": is_wecom,
                "isOwner": is_owner,
                "isManager": is_manager,
                "managerHint": not_mgr,
                "ownerId": owner_id,
                "ownerName": replace_wx_emojis(owner_name),
                "adminCount": len(admin_ids),
                "memberCount": len(members_out),
                "membersUnavailable": members_unavailable,
                "canRename": bool(is_in_group),
                "canEditRemark": bool(is_in_group and not is_wecom),
                "canEditMyName": bool(is_in_group),
                "canEditAnnouncement": bool(is_in_group and is_manager),
                "canShowQr": bool(is_in_group),
                "canFold": can_fold,
                "canInvite": bool(is_in_group),
                "canKick": bool(is_in_group and is_manager and any(not m["isSelf"] for m in members_out)),
                "canManageAdmins": bool(is_in_group and not is_wecom and is_owner),
                "canManageJoinApproval": bool(is_in_group and not is_wecom and is_owner),
                "canViewPins": bool(is_in_group and not is_wecom),
                "canManagePins": bool(is_in_group and not is_wecom and is_manager),
                "canLeave": bool(is_in_group),
                "qrUrl": f"{self.prefix}/group/{quote(eid)}/qr?ticket={t_q}" if is_in_group else "",
                "autoRename": bool(self.bridge.cfg.bridge.auto_rename),
            },
            "members": members_out,
        }

    async def _enrich_group_pins(self, room: str, items: list[dict]) -> list[dict]:
        """Normalize `GroupPin` dicts with resolved sender/pinner display names."""
        cached = self._group_cache.get(room)
        members_by_id: dict[str, dict] = {}
        if cached is not None:
            _, m_raw, _ = cached[0]
            for m in m_raw:
                if isinstance(m, dict):
                    uid = str(m.get("id") or m.get("username") or "").strip()
                    if uid:
                        members_by_id[uid] = m

        names_cache: dict[str, str] = {}

        async def _who(uid: str) -> str:
            if not uid:
                return ""
            if uid not in names_cache:
                names_cache[uid] = await self.bridge._group_member_name(
                    room, uid, members_by_id.get(uid),
                )
            return names_cache[uid]

        out: list[dict] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            sender_id = str(item.get("senderId") or "").strip()
            pinned_by_id = str(item.get("pinnedById") or "").strip()
            sender_name = await _who(sender_id)
            pinned_by_name = await _who(pinned_by_id)
            out.append({
                "id": item.get("id"),
                "messageId": str(item.get("messageId") or "").strip(),
                "messageType": item.get("messageType"),
                "serverId": str(item.get("serverId") or "").strip(),
                "summary": replace_wx_emojis(str(item.get("summary") or "").strip()),
                "senderId": sender_id,
                "senderName": replace_wx_emojis(sender_name),
                "pinnedById": pinned_by_id,
                "pinnedByName": replace_wx_emojis(pinned_by_name),
            })
        return out

    async def _follow_group_title_change(self, room: str) -> None:
        try:
            await self.bridge.on_wx_profile_changed(room, asked=True)
        except Exception:
            log.debug("Background group title follow failed for %s", room, exc_info=True)

    async def _group_data(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        payload, err_resp = await read_json_payload(request)
        if err_resp is not None:
            return err_resp
        init_data = str(payload.get("initData") or "")
        ticket_in = str(payload.get("ticket") or "")
        sig_in = str(payload.get("sig") or "")
        err = self._authorize_group(
            eid,
            init_data=init_data,
            ticket=ticket_in,
            sig=sig_in,
        )
        if err:
            return web.json_response(
                {"error": err},
                status=404 if "无效" in err or "过期" in err else 403,
                headers={"Cache-Control": "no-store"},
            )
        if not self.bridge.wx_ready:
            return web.json_response(
                {"error": "微信尚未登录，请先在 Telegram 发送 /wxlogin 登录后重试"},
                status=503,
                headers={"Cache-Control": "no-store"},
            )

        resolved = self._resolve_group_entry(eid)
        if resolved is None:
            raise RuntimeError("Group entry unexpectedly unresolved after authorization")
        room, _ = resolved
        ticket = make_stable_handoff_ticket(f"g:{eid}", self.bridge.cfg.telegram.bot_token, ticket_in)
        action = str(payload.get("action") or "get").strip()

        try:
            if action == "rename":
                name = " ".join(str(payload.get("name") or "").split())
                if not name:
                    return web.json_response({"error": "群聊名称不能为空"}, status=400, headers={"Cache-Control": "no-store"})
                if len(name.encode()) > NAME_MAX_BYTES:
                    return web.json_response(
                        {"error": f"群聊名称太长了（最多 {NAME_MAX_BYTES} 字节）"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                op = await self.bridge.wx.rename_group(room, name, f"grp-rename-{secrets.token_hex(8)}")
                status, detail = _plain_outcome_notes(op)
                if status != "ok":
                    return web.json_response(
                        {"error": detail or "修改群聊名称失败"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.bridge._forget_names(room)
                self.invalidate_group(room)
                self._spawn(self._follow_group_title_change(room))
                state = await self._build_group_state(room, eid, ticket, force=True)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": "已修改群聊名称", **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_remark":
                if is_wecom_group_id(room):
                    return web.json_response(
                        {"error": GROUP_ERRORS["ordinary_group_required"]},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                target = str(payload.get("remark") or "").strip()
                if len(target.encode()) > GROUP_REMARK_MAX_BYTES:
                    return web.json_response(
                        {"error": f"群备注太长了（最多 {GROUP_REMARK_MAX_BYTES} 字节）"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                op = await self.bridge.wx.set_group_remark(room, target)
                status, detail = _plain_outcome_notes(op)
                if status != "ok":
                    return web.json_response(
                        {"error": detail or "修改群备注失败"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.bridge._forget_names(room)
                self.invalidate_group(room)
                self._spawn(self._follow_group_title_change(room))
                state = await self._build_group_state(room, eid, ticket, force=True)
                msg = "已保存群备注" if target else "已清除群备注"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_my_name":
                target = " ".join(str(payload.get("name") or "").split())
                if len(target.encode()) > NAME_MAX_BYTES:
                    return web.json_response(
                        {"error": f"群昵称太长了（最多 {NAME_MAX_BYTES} 字节）"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                op = await self.bridge.wx.set_my_group_name(room, target, f"grp-myname-{secrets.token_hex(8)}")
                status, detail = _plain_outcome_notes(op)
                if status != "ok":
                    return web.json_response(
                        {"error": detail or "修改群昵称失败"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.bridge._forget_names(room)
                self.invalidate_group(room)
                state = await self._build_group_state(room, eid, ticket, force=True)
                msg = "已更新我在本群的昵称" if target else "已清除我在本群的昵称"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_mute":
                muted = bool(payload.get("muted"))
                prev_entry = self._group_cache.get(room)
                was_folded = bool(prev_entry[0][0].get("folded")) if prev_entry is not None else False
                op = await self.bridge.wx.set_thread_muted(room, muted, f"grp-mute-{secrets.token_hex(8)}")
                status, detail = _plain_outcome_notes(op)
                if status != "ok":
                    return web.json_response(
                        {"error": detail or "设置免打扰失败"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_group(room)
                state = await self._build_group_state(room, eid, ticket, force=True)
                if muted:
                    msg = "已开启消息免打扰"
                elif was_folded and state["group"].get("folded") is False:
                    msg = "已关闭消息免打扰，已自动取消折叠"
                else:
                    msg = "已关闭消息免打扰"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_pin":
                pinned = bool(payload.get("pinned"))
                op = await self.bridge.wx.set_thread_pinned(room, pinned, f"grp-pin-{secrets.token_hex(8)}")
                status, detail = _plain_outcome_notes(op)
                if status != "ok":
                    return web.json_response(
                        {"error": detail or "设置置顶聊天失败"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_group(room)
                state = await self._build_group_state(room, eid, ticket, force=True)
                msg = "已置顶该群聊" if pinned else "已取消置顶"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_fold":
                if is_wecom_group_id(room):
                    return web.json_response(
                        {"error": group_error("ordinary_group_required")},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                folded = bool(payload.get("folded"))
                prev_entry = self._group_cache.get(room)
                was_pinned = bool(prev_entry[0][0].get("pinned")) if prev_entry is not None else False
                op = await self.bridge.wx.set_thread_folded(room, folded)
                status, detail = _plain_outcome_notes(op)
                if status != "ok":
                    return web.json_response(
                        {"error": detail or ("折叠群聊失败" if folded else "取消折叠失败")},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_group(room)
                state = await self._build_group_state(room, eid, ticket, force=True)
                if folded:
                    if was_pinned and state["group"].get("pinned") is False:
                        msg = "已折叠到「折叠的群聊」，已自动取消置顶"
                    else:
                        msg = "已折叠到「折叠的群聊」"
                else:
                    msg = "已取消折叠"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_saved":
                saved = bool(payload.get("saved"))
                op = await self.bridge.wx.set_group_saved_to_contacts(room, saved)
                status, detail = _plain_outcome_notes(op)
                if status != "ok":
                    return web.json_response(
                        {"error": detail or "设置保存到通讯录失败"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_group(room)
                state = await self._build_group_state(room, eid, ticket, force=True)
                msg = "已保存到通讯录" if saved else "已从通讯录移除"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_announcement":
                g = await self.bridge.wx.group(room)
                if why := self.bridge._not_manager(g):
                    return web.json_response({"error": why}, status=403, headers={"Cache-Control": "no-store"})
                text = str(payload.get("text") or "").strip()
                if not text:
                    return web.json_response({"error": "群公告内容不能为空"}, status=400, headers={"Cache-Control": "no-store"})
                if len(text) > ANNOUNCEMENT_MAX_CHARS:
                    return web.json_response(
                        {"error": f"群公告太长了（最多 {ANNOUNCEMENT_MAX_CHARS} 字）"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                op = await self.bridge.wx.set_group_announcement(room, text, f"grp-announce-{secrets.token_hex(8)}")
                status, detail = _plain_outcome_notes(op)
                if status != "ok":
                    return web.json_response(
                        {"error": detail or "发布群公告失败"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_group(room)
                state = await self._build_group_state(room, eid, ticket, force=True)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": "已发布群公告", **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "clear_announcement":
                g = await self.bridge.wx.group(room)
                if why := self.bridge._not_manager(g):
                    return web.json_response({"error": why}, status=403, headers={"Cache-Control": "no-store"})
                op = await self.bridge.wx.clear_group_announcement(room, f"grp-clear-{secrets.token_hex(8)}")
                status, detail = _plain_outcome_notes(op)
                if status != "ok":
                    return web.json_response(
                        {"error": detail or "清空群公告失败"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_group(room)
                state = await self._build_group_state(room, eid, ticket, force=True)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": "已清空群公告", **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "invite_candidates":
                query = str(payload.get("query") or "").strip()
                exclude: set[str] = set()
                try:
                    exclude = {
                        str(m.get("id") or m.get("username") or "").strip()
                        for m in await self.bridge.wx.group_members(room)
                        if isinstance(m, dict)
                    }
                except WeChatError:
                    pass
                self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
                seen: set[str] = set(exclude)
                candidates: list[dict] = []
                cand_uids: set[str] = set()
                t_q = quote(ticket, safe="")

                def _ok(c: dict) -> bool:
                    cid = str(c.get("id") or "").strip()
                    cat = (c.get("classification") or {}).get("category")
                    return (
                        bool(cid)
                        and cid not in seen
                        and not is_group_id(cid)
                        and not cid.startswith("gh_")
                        and cid not in _SYSTEM_IDS
                        and cid != self_id
                        and cat not in ("business", "system")
                        and c.get("blocked") is not True
                    )

                def _add(c: dict) -> None:
                    cid = str(c["id"]).strip()
                    seen.add(cid)
                    cand_uids.add(cid)
                    lbl = _label(c)
                    candidates.append({
                        "id": cid,
                        "name": lbl,
                        "nameRendered": replace_wx_emojis(lbl),
                        "alias": str(c.get("alias") or "").strip(),
                        "avatarUrl": self._append_avatar_ver(
                            f"{self.prefix}/group/{quote(eid)}/avatar/{quote(cid, safe='')}?ticket={t_q}",
                            cid,
                        ),
                    })

                if not query:
                    for t in await self.bridge.wx.list_threads(limit=50):
                        if isinstance(t, dict) and t.get("kind") != "group" and _ok(t):
                            _add(t)
                    if len(candidates) < 30:
                        try:
                            for c in await self.bridge.wx.search_contacts("", limit=50, relation="friend"):
                                if isinstance(c, dict) and c.get("relation", "friend") == "friend" and _ok(c):
                                    _add(c)
                                    if len(candidates) >= 50:
                                        break
                        except WeChatError:
                            pass
                else:
                    found = await self.bridge.wx.search_contacts(query, limit=40, relation="friend")
                    for c in found:
                        if isinstance(c, dict) and c.get("relation", "friend") == "friend" and _ok(c):
                            _add(c)

                if cand_uids:
                    self._note_group_allowed_avatars(eid, cand_uids, room)
                return web.json_response(
                    {"ticket": ticket, "candidates": candidates[:60]},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "invite":
                raw_members = payload.get("members")
                if not isinstance(raw_members, list):
                    return web.json_response({"error": "邀请成员参数无效"}, status=400, headers={"Cache-Control": "no-store"})
                chosen: list[str] = []
                seen_m: set[str] = set()
                for x in raw_members:
                    uid = str(x or "").strip()
                    if uid and uid not in seen_m and not is_group_id(uid):
                        seen_m.add(uid)
                        chosen.append(uid)
                if not chosen:
                    return web.json_response({"error": "请先选择要邀请的好友"}, status=400, headers={"Cache-Control": "no-store"})
                if len(chosen) > PICK_MAX:
                    return web.json_response(
                        {"error": f"一次最多邀请 {PICK_MAX} 人"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                names = {
                    uid: (self.bridge._known_remark(uid) or uid) for uid in chosen
                }
                op = await self.bridge.wx.add_group_members(room, chosen, f"grp-invite-{secrets.token_hex(8)}")
                status, detail = _plain_outcome_notes(op, names)
                if status != "ok":
                    return web.json_response(
                        {"error": detail or "邀请成员失败"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.invalidate_group(room)
                state = await self._build_group_state(room, eid, ticket, force=True)
                resp: dict = {"ticket": ticket, "ok": True, "message": f"已邀请 {len(chosen)} 位好友", **state}
                if detail:
                    resp["notice"] = detail
                return web.json_response(resp, headers={"Cache-Control": "no-store"})

            if action == "kick":
                g = await self.bridge.wx.group(room)
                if why := self.bridge._not_manager(g):
                    return web.json_response({"error": why}, status=403, headers={"Cache-Control": "no-store"})
                raw_members = payload.get("members")
                if not isinstance(raw_members, list):
                    return web.json_response({"error": "移出成员参数无效"}, status=400, headers={"Cache-Control": "no-store"})
                self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
                chosen = []
                seen_m = set()
                for x in raw_members:
                    uid = str(x or "").strip()
                    if uid and uid != self_id and uid not in seen_m and not is_group_id(uid):
                        seen_m.add(uid)
                        chosen.append(uid)
                if not chosen:
                    return web.json_response({"error": "请先选择要移出的成员"}, status=400, headers={"Cache-Control": "no-store"})
                if len(chosen) > PICK_MAX:
                    return web.json_response(
                        {"error": f"一次最多移出 {PICK_MAX} 人"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                op = await self.bridge.wx.remove_group_members(room, chosen, f"grp-kick-{secrets.token_hex(8)}")
                status, detail = _plain_outcome_notes(op)
                if status != "ok":
                    return web.json_response(
                        {"error": detail or "移出成员失败"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.bridge._forget_names(room)
                self.invalidate_group(room)
                state = await self._build_group_state(room, eid, ticket, force=True)
                resp = {"ticket": ticket, "ok": True, "message": f"已移出 {len(chosen)} 位成员", **state}
                if detail:
                    resp["notice"] = detail
                return web.json_response(resp, headers={"Cache-Control": "no-store"})

            if action == "set_admin":
                if is_wecom_group_id(room):
                    return web.json_response(
                        {"error": GROUP_ERRORS["ordinary_group_required"]},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                g = await self.bridge.wx.group(room)
                self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
                owner_id = str(g.get("ownerId") or "").strip()
                if self_id and owner_id and self_id != owner_id:
                    return web.json_response(
                        {"error": "只有群主可以设置群管理员"},
                        status=403,
                        headers={"Cache-Control": "no-store"},
                    )
                member_id = str(payload.get("memberId") or "").strip()
                is_admin = payload.get("isAdmin")
                if (
                    not member_id
                    or member_id == self_id
                    or member_id == owner_id
                    or is_group_id(member_id)
                ):
                    return web.json_response(
                        {"error": "无效的群成员"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                if not isinstance(is_admin, bool):
                    return web.json_response(
                        {"error": "参数无效"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                try:
                    if is_admin:
                        await self.bridge.wx.add_group_administrator(room, member_id)
                    else:
                        await self.bridge.wx.remove_group_administrator(room, member_id)
                except WeChatError as e:
                    if e.status == 405 or (
                        e.status == 404 and e.code in ("request_failed", "route_not_found")
                    ):
                        return web.json_response(
                            {"error": "当前 agent-wechat 版本暂不支持管理群管理员，请升级到 v4.15.0 或更高版本"},
                            status=400,
                            headers={"Cache-Control": "no-store"},
                        )
                    raise
                self.invalidate_group(room)
                state = await self._build_group_state(room, eid, ticket, force=True)
                msg = "已设为群管理员" if is_admin else "已取消群管理员"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "set_join_approval":
                if is_wecom_group_id(room):
                    return web.json_response(
                        {"error": GROUP_ERRORS["ordinary_group_required"]},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                g = await self.bridge.wx.group(room)
                self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
                owner_id = str(g.get("ownerId") or "").strip()
                if self_id and owner_id and self_id != owner_id:
                    return web.json_response(
                        {"error": "只有群主可以修改群聊邀请确认"},
                        status=403,
                        headers={"Cache-Control": "no-store"},
                    )
                required = payload.get("required")
                if not isinstance(required, bool):
                    return web.json_response(
                        {"error": "参数无效"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                try:
                    await self.bridge.wx.set_group_join_approval(room, required)
                except WeChatError as e:
                    if e.status == 405 or (
                        e.status == 404 and e.code in ("request_failed", "route_not_found")
                    ):
                        return web.json_response(
                            {"error": "当前 agent-wechat 版本暂不支持设置群聊邀请确认，请升级到 v4.15.0 或更高版本"},
                            status=400,
                            headers={"Cache-Control": "no-store"},
                        )
                    raise
                self.invalidate_group(room)
                state = await self._build_group_state(room, eid, ticket, force=True)
                msg = "已开启群聊邀请确认" if required else "已关闭群聊邀请确认"
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": msg, **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "list_pins":
                if is_wecom_group_id(room):
                    return web.json_response(
                        {"error": GROUP_ERRORS["ordinary_group_required"]},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                try:
                    raw_pins = await self.bridge.wx.group_pins(room)
                except WeChatError as e:
                    if e.status == 405 or (
                        e.status == 404 and e.code in ("request_failed", "route_not_found")
                    ):
                        return web.json_response(
                            {"ticket": ticket, "ok": True, "items": [], "unsupported": True},
                            headers={"Cache-Control": "no-store"},
                        )
                    raise
                items = await self._enrich_group_pins(room, raw_pins)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "items": items},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "unpin_message":
                if is_wecom_group_id(room):
                    return web.json_response(
                        {"error": GROUP_ERRORS["ordinary_group_required"]},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                g = await self.bridge.wx.group(room)
                if why := self.bridge._not_manager(g):
                    return web.json_response({"error": why}, status=403, headers={"Cache-Control": "no-store"})
                pin_id = payload.get("pinId")
                if not isinstance(pin_id, int) or isinstance(pin_id, bool) or pin_id < 0:
                    return web.json_response(
                        {"error": GROUP_ERRORS["group_pin_id_invalid"]},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                try:
                    await self.bridge.wx.unpin_group_message(room, pin_id)
                except WeChatError as e:
                    if e.status == 405 or (
                        e.status == 404 and e.code in ("request_failed", "route_not_found")
                    ):
                        return web.json_response(
                            {"error": "当前 agent-wechat 版本暂不支持群置顶消息，请升级到 v4.15.0 或更高版本"},
                            status=400,
                            headers={"Cache-Control": "no-store"},
                        )
                    raise
                try:
                    raw_pins = await self.bridge.wx.group_pins(room)
                except WeChatError:
                    raw_pins = []
                items = await self._enrich_group_pins(room, raw_pins)
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": "已移除群置顶", "items": items},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "leave":
                op = await self.bridge.wx.leave_group(room, f"grp-leave-{secrets.token_hex(8)}")
                status, detail = _plain_outcome_notes(op)
                if status != "ok":
                    return web.json_response(
                        {"error": detail or "退出群聊失败"},
                        status=400,
                        headers={"Cache-Control": "no-store"},
                    )
                self.bridge._forget_names(room)
                self.mark_group_left(room)
                state = await self._build_group_state(room, eid, ticket, force=True)
                # Keep the left-group tombstone even if the daemon lags in flipping isInGroup
                self.mark_group_left(room)
                await self._save_group_meta_snapshot(self._directory_identity())
                return web.json_response(
                    {"ticket": ticket, "ok": True, "message": "已退出群聊", **state},
                    headers={"Cache-Control": "no-store"},
                )

            if action == "open_contact":
                uid = str(payload.get("uid") or "").strip()
                self_id = str(getattr(self.bridge, "_self_wxid", "") or "").strip()
                if not uid or uid == self_id or is_group_id(uid):
                    return web.json_response({"error": "无法查看该成员资料"}, status=400, headers={"Cache-Control": "no-store"})
                allowed = self._group_allowed_avatars.get(eid)
                if allowed is None or uid not in allowed:
                    return web.json_response({"error": "该用户不在当前群成员列表中"}, status=403, headers={"Cache-Control": "no-store"})
                self._remember_member_room(uid, room)
                if uid.endswith("@openim"):
                    self._remember_openim_room(uid, room)
                page_url = self._build_contact_inapp_url(
                    uid,
                    signed=should_sign_inapp_nav(init_data, sig_in, self.bridge.cfg.telegram.bot_token),
                )
                self._spawn(self.prewarm_contact(uid, with_avatar=True))
                return web.json_response(
                    {"ticket": ticket, "pageUrl": page_url},
                    headers={"Cache-Control": "no-store"},
                )

            # Default: "get" (with optional live refresh from WeChat)
            notes: list[str] = []
            want_refresh = bool(payload.get("refresh"))
            if want_refresh:
                for do_members, what in ((False, "群资料"), (True, "成员名单")):
                    try:
                        status, detail = _plain_outcome_notes(
                            await self.bridge.wx.refresh_group(room, members=do_members)
                        )
                    except WeChatError as e:
                        status, detail = "failed", _api_error(e)
                    if status != "ok":
                        notes.append(f"刷新{what}未完成：{detail}")
                self.bridge._forget_names(room)
                self.invalidate_group(room)
            state = await self._build_group_state(room, eid, ticket, fresh_names=want_refresh, force=want_refresh)
            resp = {"ticket": ticket, **state}
            if notes:
                resp["notice"] = "；".join(notes)
            elif want_refresh:
                resp["message"] = "已从微信刷新群资料"
            return web.json_response(resp, headers={"Cache-Control": "no-store"})
        except WeChatError as e:
            return web.json_response(
                {"error": _api_error(e)},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )

    async def _group_avatar(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        uid = request.match_info["uid"]
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        resolved = self._resolve_group_entry(eid)
        if resolved is None:
            return web.Response(status=404, text="not found")
        if not verify_handoff_ticket(ticket, f"g:{eid}", bot_token):
            return web.Response(status=403, text="forbidden")
        allowed = self._group_allowed_avatars.get(eid)
        if allowed is None or uid not in allowed:
            return web.Response(status=403, text="forbidden")
        got = await self._get_history_avatar(uid, room_ids=(resolved[0],))
        if got is None:
            return web.Response(status=404, text="not found")
        raw, content_type = got
        return cached_binary_response(request, raw, content_type, cache_control="private, max-age=300")

    async def _group_qr(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        ticket = request.query.get("ticket", "")
        bot_token = self.bridge.cfg.telegram.bot_token
        resolved = self._resolve_group_entry(eid)
        if resolved is None:
            return web.Response(status=404, text="not found")
        if not verify_handoff_ticket(ticket, f"g:{eid}", bot_token):
            return web.Response(status=403, text="forbidden")
        if not self.bridge.wx_ready:
            return web.json_response(
                {"error": "微信尚未登录，请先在 Telegram 发送 /wxlogin"},
                status=503,
                headers={"Cache-Control": "no-store"},
            )
        try:
            raw, mime, _ = await self.bridge.wx.group_qr_code(resolved[0])
        except WeChatError as e:
            return web.json_response(
                {"error": _api_error(e)},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )
        return web.Response(
            body=raw,
            content_type=mime,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
