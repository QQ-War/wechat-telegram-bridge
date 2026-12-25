"""Managing WeChat groups from Telegram: /group, /groupname, /myname, /invite, /kick, /mute, /leave, /newgroup."""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from tests.fakes import ACC, FakeBot, FakeDaemon, FakeUser, _CallbackEvent, tg_event

ROOM = "room@chatroom"


class GroupDaemon(FakeDaemon):
    def __init__(self):
        super().__init__()
        self.groups: dict[str, dict] = {}
        self.mutations: list[tuple[str, str, dict | None, str | None]] = []  # (method, path, body, key)
        self.op: dict = {"state": "succeeded", "result": {"remoteOutcome": "accepted"}}
        self.ops_by_id: dict[str, dict | None] = {}
        self.op_lookups: list[str] = []
        self.refreshed: list[str] = []
        self.mutation_error: tuple[int, str] | None = None
        self.members_error: tuple[int, str] | None = None
        self.qr_error: tuple[int, str] | None = None
        self.qr_bytes: bytes = b"\x89PNG\r\n\x1a\nFAKE_GROUP_QR"
        self.qr_url: str = "https://weixin.qq.com/g/demo123"
        self.qr_fetches: list[str] = []
        self.member_lookup: dict[tuple[str, str], dict | None] = {}
        self.group_pins: dict[str, list[dict]] = {}
        self.pin_seq: int = 100
        self.admin_error: tuple[int, str] | None = None
        self.join_approval_error: tuple[int, str] | None = None
        self.pin_error: tuple[int, str] | None = None

    def add_group(self, gid, name, **extra):
        self.add_thread(gid, name, kind="group")
        self.groups[gid] = {"id": gid, "roomId": gid, "name": name, "displayName": name, "remark": None,
                            "ownerId": "wxid_owner", "administratorIds": [], "muted": False,
                            "savedToContacts": False, "myDisplayName": None, "announcement": None,
                            "joinApproval": False, "isInGroup": True, **extra}

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/")
        rest = path.split("/")[2:]
        if not rest:
            return super().handler(request)
        m = request.method
        key = request.headers.get("idempotency-key")
        # Synchronous v4.15.0 group admin / join-approval / pins endpoints (no Idempotency-Key)
        if rest[0] == "groups" and len(rest) == 4 and rest[2] == "administrators" and m in ("PUT", "DELETE"):
            assert key is None, "group administrators must not send Idempotency-Key"
            if self.admin_error:
                st, code = self.admin_error
                return httpx.Response(st, json={"error": {"code": code}})
            gid, uid = rest[1], rest[3]
            g = self.groups.get(gid)
            if g is None:
                return httpx.Response(404, json={"error": {"code": "not_found"}})
            admins = list(g.get("administratorIds") or [])
            if m == "PUT":
                if uid not in admins:
                    admins.append(uid)
            else:
                admins = [a for a in admins if a != uid]
            g["administratorIds"] = admins
            self.mutations.append((m, "/".join(rest), None, key))
            return httpx.Response(200, json={"administratorIds": admins})
        if rest[0] == "groups" and len(rest) == 3 and rest[2] == "join-approval" and m == "PUT":
            assert key is None, "join-approval must not send Idempotency-Key"
            if self.join_approval_error:
                st, code = self.join_approval_error
                return httpx.Response(st, json={"error": {"code": code}})
            gid = rest[1]
            g = self.groups.get(gid)
            if g is None:
                return httpx.Response(404, json={"error": {"code": "not_found"}})
            body = json.loads(request.content) if request.content else {}
            req = bool(body.get("required"))
            g["joinApproval"] = req
            self.mutations.append((m, "/".join(rest), body, key))
            return httpx.Response(200, json={"required": req})
        if rest[0] == "groups" and len(rest) >= 3 and rest[2] == "pins":
            gid = rest[1]
            if self.pin_error:
                st, code = self.pin_error
                return httpx.Response(st, json={"error": {"code": code}})
            pins = self.group_pins.setdefault(gid, [])
            if len(rest) == 3 and m == "GET":
                return httpx.Response(200, json={"items": list(pins)})
            if len(rest) == 3 and m == "POST":
                assert key is None, "pin message must not send Idempotency-Key"
                body = json.loads(request.content) if request.content else {}
                replace = bool(body.get("replaceEarliest"))
                if len(pins) >= 5 and not replace:
                    return httpx.Response(409, json={"error": {"code": "group_pin_limit_reached"}})
                if len(pins) >= 5 and replace:
                    pins.pop(0)
                self.pin_seq += 1
                mid = str(body.get("messageId") or "")
                msg_obj = next((x for x in self.messages.values() if str(x.get("id")) == mid), None)
                msg_text = ""
                if isinstance(msg_obj, dict):
                    content = msg_obj.get("content")
                    msg_text = (
                        msg_obj.get("body")
                        or (content.get("text") if isinstance(content, dict) else "")
                        or msg_obj.get("text")
                        or ""
                    )
                pin = {
                    "id": self.pin_seq,
                    "messageId": mid,
                    "messageType": 1,
                    "pinnedById": "wxid_me",
                    "senderId": (msg_obj or {}).get("senderId") or (msg_obj or {}).get("sender") or "wxid_bob",
                    "serverId": str((msg_obj or {}).get("serverId") or self.pin_seq),
                    "summary": str(msg_text or f"置顶消息 {mid}"),
                }
                pins.append(pin)
                self.mutations.append((m, "/".join(rest), body, key))
                return httpx.Response(200, json=pin)
            if len(rest) == 4 and m == "DELETE":
                assert key is None, "unpin message must not send Idempotency-Key"
                pid = int(rest[3])
                hit = next((x for x in pins if x.get("id") == pid), None)
                if hit is None:
                    return httpx.Response(404, json={"error": {"code": "group_pin_not_found"}})
                pins[:] = [x for x in pins if x.get("id") != pid]
                self.mutations.append((m, "/".join(rest), None, key))
                return httpx.Response(200, json=hit)
        mutation = (
            (rest[0] == "groups" and m in ("POST", "PATCH", "PUT", "DELETE") and not rest[-1] == "refresh")
            or (rest[0] == "threads" and len(rest) == 3 and rest[2] in ("notifications", "pin", "fold"))
        )
        if mutation:
            if self.mutation_error:
                st, code = self.mutation_error
                return httpx.Response(st, json={"error": {"code": code}})
            body = json.loads(request.content) if request.content else None
            if rest[0] == "threads" and len(rest) == 3 and rest[2] == "fold":
                assert key is None, "thread fold must not send Idempotency-Key"
                tid = rest[1]
                if tid.endswith("@im.chatroom"):
                    return httpx.Response(409, json={"error": {"code": "ordinary_group_required"}})
                want_fold = bool((body or {}).get("folded"))
                cur_muted = bool(
                    self.threads.get(tid, {}).get("muted")
                    or self.groups.get(tid, {}).get("muted")
                )
                if want_fold and not cur_muted:
                    return httpx.Response(409, json={"error": {"code": "fold_requires_mute"}})
            repeatable = (
                (rest[0] == "threads" and len(rest) == 3 and rest[2] in ("notifications", "pin", "fold"))
                or (rest[0] == "groups" and len(rest) == 3 and rest[2] == "my-name" and m == "PUT")
                or (rest[0] == "groups" and len(rest) == 3 and rest[2] == "announcement" and m == "DELETE")
                or (rest[0] == "groups" and len(rest) == 2 and m == "PATCH"
                    and isinstance(body, dict) and "name" not in body)
            )
            if not repeatable:
                assert key, "visible group changes need an Idempotency-Key"
            self.mutations.append((m, "/".join(rest), body, key))
            op = {"id": "gmop", "accountId": ACC, "kind": "group_mutation", **self.op}
            self.ops_by_id["gmop"] = op
            if op["state"] == "succeeded" and rest[0] == "threads":
                if rest[2] == "notifications":
                    if rest[1] in self.groups:
                        self.groups[rest[1]]["muted"] = body["muted"]
                    if rest[1] in self.threads:
                        self.threads[rest[1]]["muted"] = body["muted"]
                        if not body["muted"] and not rest[1].endswith("@openim") and "folded" in self.threads[rest[1]]:
                            self.threads[rest[1]]["folded"] = False
                elif rest[2] == "pin":
                    if rest[1] in self.threads:
                        self.threads[rest[1]]["pinned"] = body["pinned"]
                elif rest[2] == "fold":
                    if rest[1] in self.threads:
                        self.threads[rest[1]]["folded"] = bool(body["folded"])
                        if body["folded"]:
                            self.threads[rest[1]]["pinned"] = False
            if op["state"] == "succeeded" and rest[:3:2] == ["groups", "my-name"] and rest[1] in self.groups:
                self.groups[rest[1]]["myDisplayName"] = body["displayName"] or None
            if op["state"] == "succeeded" and rest[0] == "groups" and len(rest) == 2 and m == "PATCH" and rest[1] in self.groups:
                g = self.groups[rest[1]]
                if "remark" in body:
                    g["remark"] = body["remark"] or None
                    g["displayName"] = g["remark"] or g["name"] or rest[1]
                    if rest[1] in self.threads:
                        self.threads[rest[1]]["displayName"] = g["displayName"]
                if "savedToContacts" in body:
                    g["savedToContacts"] = bool(body["savedToContacts"])
            if op["state"] == "succeeded" and rest[:3:2] == ["groups", "announcement"] and rest[1] in self.groups:
                self.groups[rest[1]]["announcement"] = body["text"] if m == "PUT" else None
            return httpx.Response(202, json={"id": "gmop", "state": "queued"})
        if rest[:1] == ["operations"] and len(rest) == 2 and m == "GET":
            oid = rest[1]
            if oid == "avop" or oid.startswith("avop-"):
                return super().handler(request)
            self.op_lookups.append(oid)
            if oid in self.ops_by_id:
                op = self.ops_by_id[oid]
                return httpx.Response(200, json=op) if op else httpx.Response(404, json={"error": {"code": "not_found"}})
            if oid == "gmop":
                return httpx.Response(200, json={"id": "gmop", **self.op})
            return httpx.Response(404, json={"error": {"code": "not_found"}})
        if rest[0] == "groups" and rest[-1] == "refresh" and m == "POST":
            self.refreshed.append("/".join(rest))
            self.ops_by_id["gmop"] = {"id": "gmop", **self.op}
            return httpx.Response(202, json={"id": "gmop", "state": "queued"})
        if rest[0] == "group-mutations":
            raise AssertionError("removed in agent-wechat v4.1.0 (#1057): must not call /group-mutations/by-idempotency-key")
        if rest[0] == "groups" and len(rest) == 3 and rest[2] == "qr-code" and m == "GET":
            self.qr_fetches.append(rest[1])
            if self.qr_error:
                st, code = self.qr_error
                return httpx.Response(st, json={"error": {"code": code}})
            hdrs = {"content-type": "image/png"}
            if self.qr_url:
                hdrs["x-qr-code-url"] = self.qr_url
            return httpx.Response(200, content=self.qr_bytes, headers=hdrs)
        if rest[0] == "groups" and len(rest) == 2 and m == "GET":
            g = self.groups.get(rest[1])
            return httpx.Response(200, json=g) if g else httpx.Response(404, json={"error": {"code": "not_found"}})
        if rest[0] == "groups" and len(rest) == 3 and rest[2] == "members" and m == "GET" and self.members_error:
            st, code = self.members_error
            return httpx.Response(st, json={"error": {"code": code}})
        if rest[0] == "groups" and len(rest) == 4 and rest[2] == "members" and m == "GET":
            key_m = (rest[1], rest[3])
            if key_m in self.member_lookup:
                mem = self.member_lookup[key_m]
            else:
                mem = next((x for x in self.group_members.get(rest[1], [])
                            if not x.get("deleted") and (x.get("id") == rest[3] or x.get("username") == rest[3])), None)
            return httpx.Response(200, json={"state": "present" if mem else "unconfirmed", "member": mem})
        return super().handler(request)


class GroupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(WeChatConfig(token="secret-token"), TelegramConfig(api_id=1, api_hash="x", bot_token="y"),
                     BridgeConfig(),
                     Path(self.tmp.name) / "config.toml")
        self.daemon = GroupDaemon()
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        self.b._create_interval_seconds = 0.0
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(transport=httpx.MockTransport(self.daemon.handler),
                                           headers={"Authorization": "Bearer secret-token"})
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._avatar_poll_interval = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(username="mybot")
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.b.tg_ready.set()
        self.b._self_wxid = "wxid_me"
        await self.b.wx.resolve_account()

        self.daemon.add_group(ROOM, "Book Club", announcement="周五读书会", administratorIds=["wxid_admin"])
        self.daemon.group_members[ROOM] = [
            {"id": "wxid_me", "displayName": "Me"},
            {"id": "wxid_owner", "displayName": "Olivia"},
            {"id": "wxid_admin", "displayName": "Adam"},
            {"id": "wxid_bob", "displayName": "Bob", "roomDisplayName": "Bobby"},
        ]
        for cid, name in (("wxid_bob", "Bob"), ("wxid_carol", "Carol"), ("wxid_cara", "Cara"),
                          ("wxid_dave", "Dave")):
            self.daemon.add_contact(cid, name, relation="friend")
        self.daemon.add_message("g1", ROOM, "hi", sender="wxid_bob")
        await self.b.handle_event({"cursor": "1", "kind": "message.committed",
                                   "data": {"messageId": "g1", "threadId": ROOM, "origin": "live"}})
        self.chat = self.b.store.chat_for_thread(ROOM)
        self.msg_id = 50

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def send(self, text, chat=None):
        self.msg_id += 1
        await self.b.on_tg_message(tg_event(chat or self.chat, self.msg_id, text))
        return self.b.bot.sent[-1]

    async def private(self, text):
        box = []

        async def reply(msg, **kw):
            box.append((msg, kw))

        await self.b.on_bot_command(SimpleNamespace(sender_id=999, raw_text=text, reply=reply))
        return box[-1]

    async def click(self, buttons, label):
        btn = next(b for row in buttons for b in row if label in b.text)
        cb = _CallbackEvent(999, btn.type.data if hasattr(btn, "type") else btn.data)
        await self.b.on_bot_callback(cb)
        return cb

    @staticmethod
    def labels(buttons):
        return [b.text for row in buttons or [] for b in row]

    async def test_group_card_and_mute_toggle(self):
        card = await self.send("/group")
        self.assertIn("<b>Book Club</b>", card.text)
        self.assertIn("成员：4 人", card.text)
        self.assertIn("群主：Olivia", card.text)
        self.assertIn("管理员：Adam", card.text)
        self.assertIn("周五读书会", card.text)
        self.assertIn("🔔 未开启", card.text)
        self.assertIn("通讯录：未保存", card.text)
        self.assertEqual(self.labels(card.kwargs["buttons"]),
                         ["🔕 开启免打扰", "🔄 从微信刷新", "⭐ 保存到通讯录", "📱 群二维码",
                          "➕ 邀请成员", "➖ 移出成员", "🧹 清空群公告", "📌 群置顶", "🚪 退出群聊"])

        cb = await self.click(card.kwargs["buttons"], "开启免打扰")
        self.assertEqual(self.daemon.mutations[-1][:3], ("PUT", f"threads/{ROOM}/notifications", {"muted": True}))
        self.assertIn("已开启消息免打扰", cb.edits[-1][0])
        self.assertIn("🔕 已开启", cb.edits[-1][0])
        self.assertIn("🔔 关闭免打扰", self.labels(cb.edits[-1][1]["buttons"]))

        cb = await self.click(cb.edits[-1][1]["buttons"], "从微信刷新")
        self.assertEqual(self.daemon.refreshed, [f"groups/{ROOM}/refresh", f"groups/{ROOM}/members/refresh"])
        self.assertIn("已从微信刷新", cb.edits[-1][0])

    async def test_mute_commands_work_in_direct_chats_too(self):
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.add_message("d1", "wxid_bob", "hey")
        await self.b.handle_event({"cursor": "2", "kind": "message.committed",
                                   "data": {"messageId": "d1", "threadId": "wxid_bob", "origin": "live"}})
        dm = self.b.store.chat_for_thread("wxid_bob")
        reply = await self.send("/mute", chat=dm)
        self.assertIn("已开启微信消息免打扰", reply.text)
        self.assertEqual(self.daemon.mutations[-1][:3], ("PUT", "threads/wxid_bob/notifications", {"muted": True}))
        reply = await self.send("/unmute", chat=dm)
        self.assertEqual(self.daemon.mutations[-1][2], {"muted": False})
        reply = await self.send("/group", chat=dm)
        self.assertIn("这是单聊", reply.text)
        self.assertEqual(len(self.daemon.mutations), 2)

    async def test_rename_and_my_name(self):
        usage = await self.send("/groupname")
        self.assertIn("/groupname 新群名", usage.text)
        self.assertIn("当前群名：Book Club", usage.text)
        self.assertEqual(self.daemon.mutations, [])

        done = await self.send("/groupname  Reading   Circle ")
        method, path, body, key = self.daemon.mutations[-1]
        self.assertEqual((method, path, body), ("PATCH", f"groups/{ROOM}", {"name": "Reading Circle"}))
        self.assertTrue(key.startswith("grp-rename-"))
        self.assertIn("已把微信群名改为「Reading Circle」", done.text)

        done = await self.send("/myname 小王")
        self.assertEqual(self.daemon.mutations[-1][:3], ("PUT", f"groups/{ROOM}/my-name", {"displayName": "小王"}))
        self.assertIn("我在本群的昵称改为「小王」", done.text)

        my_usage = await self.send("/myname")
        self.assertIn("当前：小王", my_usage.text)
        self.assertIn("/myname -", my_usage.text)

        cleared = await self.send("/myname -")
        self.assertEqual(self.daemon.mutations[-1][:3], ("PUT", f"groups/{ROOM}/my-name", {"displayName": ""}))
        self.assertIn("已清除我在本群的昵称", cleared.text)
        self.assertIsNone(self.daemon.groups[ROOM]["myDisplayName"])

        self.daemon.op = {"state": "failed", "result": {"code": "rejected"}}
        failed = await self.send("/groupname X")
        self.assertIn("修改群名", failed.text)
        self.assertIn("微信拒绝了这个操作", failed.text)

    async def test_admin_scope_missing(self):
        self.daemon.mutation_error = (403, "forbidden")
        reply = await self.send("/groupname X")
        self.assertIn("admin 权限", reply.text)

    async def test_invite_picker_preselects_and_reuses_its_key(self):
        picker = await self.send("/invite carol car bob")
        # Bob is already in the group; "carol" names exactly one friend, so it is ticked.
        self.assertEqual(self.labels(picker.kwargs["buttons"]), ["✅ Carol", "⬜ Cara", "➕ 邀请（1 人）", "❌ 取消"])
        cb = await self.click(picker.kwargs["buttons"], "Cara")
        buttons = cb.edits[-1][1]["buttons"]
        self.assertIn("✅ Cara", self.labels(buttons))
        self.daemon.op = {"state": "succeeded",
                          "result": {"remoteOutcome": "accepted",
                                     "members": [{"username": "wxid_carol", "status": 0},
                                                 {"username": "wxid_cara", "status": 4}]}}
        cb = await self.click(buttons, "邀请（2 人）")
        method, path, body, key = self.daemon.mutations[-1]
        self.assertEqual((method, path, body), ("POST", f"groups/{ROOM}/members",
                                                {"members": ["wxid_carol", "wxid_cara"]}))
        self.assertIn("已邀请 Carol、Cara 进群", cb.edits[-1][0])
        self.assertIn("没有直接加入", cb.edits[-1][0])
        self.assertIn("Cara", cb.edits[-1][0].split("没有直接加入")[1])

        # The picker is done; pressing confirm again does nothing new.
        again = await self.click(buttons, "邀请（2 人）")
        self.assertEqual(len(self.daemon.mutations), 1)
        self.assertTrue(again.answers[-1][1])

    async def test_kick_needs_owner_or_admin(self):
        refused = await self.send("/kick")
        self.assertIn("只有群主或群管理员", refused.text)
        self.assertEqual(self.daemon.mutations, [])

        self.daemon.groups[ROOM]["ownerId"] = "wxid_me"
        picker = await self.send("/kick")
        # displayName is my remark when I set one, so it wins over their own name in the group ("Bobby").
        self.assertEqual(self.labels(picker.kwargs["buttons"])[:3], ["⬜ Olivia", "⬜ Adam", "⬜ Bob"])
        self.assertNotIn("Me", " ".join(self.labels(picker.kwargs["buttons"])))
        cb = await self.click(picker.kwargs["buttons"], "Bob")
        cb = await self.click(cb.edits[-1][1]["buttons"], "移出（1 人）")
        self.assertEqual(self.daemon.mutations[-1][:3], ("DELETE", f"groups/{ROOM}/members",
                                                         {"members": ["wxid_bob"]}))
        self.assertIn("已把 Bob 移出群聊", cb.edits[-1][0])

    async def test_leave_then_unlink(self):
        prompt = await self.send("/leave")
        self.assertIn("确定要退出微信群 <b>Book Club</b>", prompt.text)
        cb = await self.click(prompt.kwargs["buttons"], "确认退出")
        self.assertEqual(self.daemon.mutations[-1][:2], ("POST", f"groups/{ROOM}/leave"))
        self.assertIn("已退出微信群", cb.edits[-1][0])
        cb = await self.click(cb.edits[-1][1]["buttons"], "解除 Telegram")
        self.assertIsNone(self.b.store.chat_for_thread(ROOM))
        self.assertIn("解除了 Telegram 群绑定", cb.edits[-1][0])

    async def test_unknown_outcome_checked_via_operation_id(self):
        self.assertFalse(hasattr(self.b.wx, "group_mutation_by_key"))
        prompt = await self.send("/leave")
        self.daemon.op = {"state": "needs_review", "result": {"remoteOutcome": "unknown"}}
        cb = await self.click(prompt.kwargs["buttons"], "确认退出")
        self.assertEqual(self.daemon.mutations[-1][:2], ("POST", f"groups/{ROOM}/leave"))
        self.assertIn("不要重复操作", cb.edits[-1][0])

        self.daemon.ops_by_id["gmop"] = {"id": "gmop", "state": "succeeded", "result": {"remoteOutcome": "accepted"}}
        check = await self.click(cb.edits[-1][1]["buttons"], "查看结果")
        self.assertIn("退出群聊已完成", check.edits[-1][0])
        self.assertEqual(len(self.daemon.mutations), 1)
        self.assertIn("gmop", self.daemon.op_lookups)

    async def test_check_operation_404_never_claims_unreceived(self):
        self.daemon.op = {"state": "needs_review", "result": {"remoteOutcome": "unknown"}}
        reply = await self.send("/groupname NewName")
        self.assertIn("不要重复操作", reply.text)

        self.daemon.ops_by_id["gmop"] = None
        check = await self.click(reply.kwargs["buttons"], "查看结果")
        self.assertIn("操作记录已过期或已清理", check.edits[-1][0])
        self.assertNotIn("没有收到这个请求", check.edits[-1][0])
        self.assertNotIn("可以重新操作", check.edits[-1][0])

    async def test_repeatable_settings_lost_reply_reports_retryable_failure(self):
        # agent-wechat >= 4.1.0 (#1057): lost reply on repeatable settings changes ends as
        # failed + retryable: true + remoteOutcome: "unknown" instead of needs_review.
        self.daemon.groups[ROOM]["ownerId"] = "wxid_me"
        self.daemon.op = {
            "state": "failed",
            "result": {"remoteOutcome": "unknown", "retryable": True, "code": "operation_interrupted"},
        }
        card = await self.send("/group")
        ask = await self.click(card.kwargs["buttons"], "清空群公告")
        cb = await self.click(ask.edits[-1][1]["buttons"], "确认清空")
        self.assertEqual(self.daemon.mutations[-1][:2], ("DELETE", f"groups/{ROOM}/announcement"))
        self.assertIn("没有收到微信回执", cb.edits[-1][0])
        self.assertIn("请稍后重试", cb.edits[-1][0])
        self.assertNotIn("不要重复操作", cb.edits[-1][0])
        # Card is re-rendered so the user can retry immediately.
        self.assertIn("🧹 清空群公告", self.labels(cb.edits[-1][1]["buttons"]))

        mute_reply = await self.send("/mute")
        self.assertIn("没有收到微信回执", mute_reply.text)
        self.assertIn("请稍后重试", mute_reply.text)
        self.assertIsNone(mute_reply.kwargs.get("buttons"))

    async def test_settings_methods_allow_omitting_idempotency_key(self):
        await self.b.wx.set_thread_muted(ROOM, True)
        await self.b.wx.set_my_group_name(ROOM, "小王")
        await self.b.wx.clear_group_announcement(ROOM)
        self.assertEqual([m[:3] for m in self.daemon.mutations], [
            ("PUT", f"threads/{ROOM}/notifications", {"muted": True}),
            ("PUT", f"groups/{ROOM}/my-name", {"displayName": "小王"}),
            ("DELETE", f"groups/{ROOM}/announcement", None),
        ])
        self.assertEqual([m[3] for m in self.daemon.mutations], [None, None, None])

    async def test_myname_check_invalidates_cached_names_when_completed(self):
        self.b.names[(ROOM, "wxid_me")] = "OldMe"
        self.daemon.op = {"state": "needs_review", "result": {"remoteOutcome": "unknown"}}
        reply = await self.send("/myname NewMe")
        self.assertIn((ROOM, "wxid_me"), self.b.names)

        self.daemon.ops_by_id["gmop"] = {"id": "gmop", "state": "succeeded", "result": {"remoteOutcome": "accepted"}}
        check = await self.click(reply.kwargs["buttons"], "查看结果")
        self.assertIn("修改群昵称已完成", check.edits[-1][0])
        self.assertNotIn((ROOM, "wxid_me"), self.b.names)

    async def test_new_group_from_private_chat(self):
        text, kw = await self.private("/newgroup carol car dave | 读书会")
        self.assertIn("新建微信群</b>：读书会", text)
        self.assertEqual(self.labels(kw["buttons"]), ["✅ Carol", "⬜ Cara", "✅ Dave", "👥 建群（2 人）", "❌ 取消"])
        self.daemon.op = {"state": "succeeded", "result": {"remoteOutcome": "accepted", "groupId": "new@chatroom"}}
        cb = await self.click(kw["buttons"], "建群（2 人）")
        self.assertEqual(self.daemon.mutations[-1][:3], ("POST", "groups",
                                                         {"members": ["wxid_carol", "wxid_dave"], "name": "读书会"}))
        self.assertIn("已创建微信群 <b>读书会</b>", cb.edits[-1][0])
        self.assertIn("new@chatroom", cb.edits[-1][0])
        self.assertIn("发起聊天", self.labels(cb.edits[-1][1]["buttons"])[0])

        text, kw = await self.private("/newgroup carol")
        cb = await self.click(kw["buttons"], "建群（1 人）")
        self.assertIn("至少要选 2 位好友", cb.answers[-1][0])
        self.assertEqual(len(self.daemon.mutations), 1)

    async def test_group_card_resolves_owner_and_admins_by_remark_and_nickname(self):
        self.daemon.groups[ROOM]["administratorIds"] = ["demo_u01", "wxid_nonfriend"]
        self.daemon.add_contact("wxid_owner", "Olivia", remark="老板", nickname="Olivia")
        self.daemon.add_contact("demo_u01", "LinMei", remark=None, nickname="LinMei")
        self.daemon.group_members[ROOM] = [
            {"id": "wxid_me", "displayName": "Me"},
            # Older profile where group roster missed my remark, and another row that only echoed its ID.
            {"id": "wxid_owner", "displayName": "Olivia", "roomDisplayName": "Olivia"},
            {"id": "demo_u01", "displayName": "demo_u01", "roomDisplayName": None, "nickname": None},
            {"id": "wxid_nonfriend", "displayName": "财务小王", "roomDisplayName": "财务小王"},
            {"id": "wxid_gone", "deleted": True, "version": "v2"},
        ]
        card = await self.send("/group")
        self.assertIn("成员：4 人", card.text)
        self.assertIn("群主：老板", card.text)
        self.assertIn("管理员：LinMei、财务小王", card.text)

    async def test_group_card_resolves_roles_when_member_list_unavailable(self):
        self.b.wx._read_retry_delays = ()
        self.daemon.members_error = (500, "profile_unavailable")
        self.daemon.groups[ROOM]["administratorIds"] = ["wxid_nick", "wxid_ext", "wxid_unknown"]
        self.daemon.add_contact("wxid_owner", "李总", remark="李总", nickname="老李")
        self.daemon.add_contact("wxid_nick", "小陈", remark=None, nickname="小陈")
        self.daemon.member_lookup[(ROOM, "wxid_ext")] = {"id": "wxid_ext", "displayName": "外部顾问"}

        card = await self.send("/group")
        self.assertNotIn("成员：", card.text)
        self.assertIn("群主：李总", card.text)
        self.assertIn("管理员：小陈、外部顾问、wxid_unknown", card.text)

        # Updating a contact's remark and clicking "从微信刷新" bypasses the cached contact name.
        self.daemon.add_contact("wxid_owner", "李董事长", remark="李董事长", nickname="老李")
        self.daemon.members_error = None
        cb = await self.click(card.kwargs["buttons"], "从微信刷新")
        self.assertIn("群主：李董事长", cb.edits[-1][0])
        self.assertIn("成员：4 人", cb.edits[-1][0])

    async def test_incoming_mentions_are_tagged(self):
        self.daemon.add_message("g2", ROOM, "看下", sender="wxid_bob",
                                mentions={"state": "known", "userIds": ["wxid_me"], "self": True, "all": False})
        self.daemon.add_message("g3", ROOM, "开会", sender="wxid_bob",
                                mentions={"state": "known", "userIds": [], "self": False, "all": True})
        for mid in ("g2", "g3"):
            await self.b.handle_event({"cursor": "3", "kind": "message.committed",
                                       "data": {"messageId": mid, "threadId": ROOM, "origin": "live"}})
        self.assertIn("🔔<b>@我</b>", self.b.bot.sent[-2].text)
        self.assertIn("📢<b>@所有人</b>", self.b.bot.sent[-1].text)
        self.assertNotIn("@我", self.b.bot.sent[0].text)

    async def test_group_announcement_renders_wechat_emojis(self):
        self.daemon.groups[ROOM]["announcement"] = "欢迎新朋友[社会社会][玫瑰]"
        card = await self.send("/group")
        self.assertIn("欢迎新朋友🫡🌹", card.text)
        self.assertNotIn("[社会社会]", card.text)

    async def test_group_updated_and_manual_refresh_invalidate_cached_sender_names(self):
        # 1) New profile before agent-wechat's background roster batch refresh (#737):
        #    member is not in contacts or roster yet, so the first message falls back to raw wxid.
        self.daemon.contacts["wxid_stranger"] = {"id": "wxid_stranger", "remark": None, "nickname": None}
        self.daemon.add_message("g_pre", ROOM, "大家好", sender="wxid_stranger")
        await self.b.handle_event({"cursor": "10", "kind": "message.committed",
                                   "data": {"messageId": "g_pre", "threadId": ROOM, "origin": "live"}})
        self.assertIn("<b>wxid_stranger</b>：", self.b.bot.sent[-1].text)
        self.assertEqual(self.b.names.get((ROOM, "wxid_stranger")), "wxid_stranger")

        # Background roster refresh finishes and emits group.updated -> cached sender name is dropped.
        self.daemon.group_members[ROOM].append(
            {"id": "wxid_stranger", "displayName": "新群友阿哲", "roomDisplayName": "新群友阿哲", "nickname": "阿哲"}
        )
        await self.b.handle_event({"cursor": "11", "kind": "group.updated", "data": {"groupId": ROOM}})
        self.assertNotIn((ROOM, "wxid_stranger"), self.b.names)

        self.daemon.add_message("g_post", ROOM, "名片刷新好了", sender="wxid_stranger")
        await self.b.handle_event({"cursor": "12", "kind": "message.committed",
                                   "data": {"messageId": "g_post", "threadId": ROOM, "origin": "live"}})
        self.assertIn("<b>新群友阿哲</b>：", self.b.bot.sent[-1].text)

        # 2) Member clears their roomDisplayName in WeChat (#732): roster refresh clears roomDisplayName
        #    and falls back to nickname; manual "从微信刷新" also evicts the room's sender-name cache.
        self.daemon.group_members[ROOM][-1] = {
            "id": "wxid_stranger", "displayName": "wxid_stranger", "roomDisplayName": None, "nickname": "阿哲本名",
        }
        card = await self.send("/group")
        await self.click(card.kwargs["buttons"], "从微信刷新")
        self.assertNotIn((ROOM, "wxid_stranger"), self.b.names)

        self.daemon.add_message("g_cleared", ROOM, "群昵称已清空", sender="wxid_stranger")
        await self.b.handle_event({"cursor": "13", "kind": "message.committed",
                                   "data": {"messageId": "g_cleared", "threadId": ROOM, "origin": "live"}})
        self.assertIn("<b>阿哲本名</b>：", self.b.bot.sent[-1].text)

    async def test_group_remark_command_sets_clears_and_updates_title(self):
        usage = await self.send("/remark")
        self.assertIn("当前没有群备注", usage.text)
        self.assertEqual(self.daemon.mutations, [])

        # Set private group remark (repeatable: no idempotency key needed)
        done = await self.send("/remark 读书小分队")
        self.assertEqual(self.daemon.mutations[-1], ("PATCH", f"groups/{ROOM}", {"remark": "读书小分队"}, None))
        self.assertIn("已把群备注改为 <b>读书小分队</b>", done.text)
        self.assertEqual(self.b._link_title(ROOM), "👥 读书小分队")

        # Same remark -> no-op
        same = await self.send("/remark 读书小分队")
        self.assertIn("群备注没有变化", same.text)
        self.assertEqual(len(self.daemon.mutations), 1)

        # Too long (> 256 bytes) -> rejected locally
        too_long = await self.send("/remark " + "字" * 90)
        self.assertIn("256 字节", too_long.text)
        self.assertEqual(len(self.daemon.mutations), 1)

        # Clear remark -> sends {"remark": ""} and restores shared name
        cleared = await self.send("/remark -")
        self.assertEqual(self.daemon.mutations[-1], ("PATCH", f"groups/{ROOM}", {"remark": ""}, None))
        self.assertIn("已清除群备注", cleared.text)
        self.assertEqual(self.b._link_title(ROOM), "👥 Book Club")

    async def test_group_save_to_contacts_toggle(self):
        card = await self.send("/group")
        cb = await self.click(card.kwargs["buttons"], "保存到通讯录")
        self.assertEqual(self.daemon.mutations[-1], ("PATCH", f"groups/{ROOM}", {"savedToContacts": True}, None))
        self.assertIn("⭐ 已保存到通讯录", cb.edits[-1][0])
        self.assertIn("✖️ 移出通讯录", self.labels(cb.edits[-1][1]["buttons"]))

        cb2 = await self.click(cb.edits[-1][1]["buttons"], "移出通讯录")
        self.assertEqual(self.daemon.mutations[-1], ("PATCH", f"groups/{ROOM}", {"savedToContacts": False}, None))
        self.assertIn("已从通讯录移除", cb2.edits[-1][0])
        self.assertIn("通讯录：未保存", cb2.edits[-1][0])
        self.assertIn("⭐ 保存到通讯录", self.labels(cb2.edits[-1][1]["buttons"]))

    async def test_group_qr_code_button_and_command(self):
        card = await self.send("/group")
        await self.click(card.kwargs["buttons"], "群二维码")
        self.assertEqual(self.daemon.qr_fetches, [ROOM])
        qr_msg = self.b.bot.sent[-1]
        self.assertEqual(qr_msg.chat, self.chat)
        self.assertIsNotNone(qr_msg.file)
        self.assertEqual(qr_msg.file.name, "group-qr.png")
        self.assertEqual(qr_msg.file.read(), self.daemon.qr_bytes)
        self.assertIn("Book Club", qr_msg.kwargs["caption"])
        self.assertIn("7 天", qr_msg.kwargs["caption"])

        # Direct /groupqr command
        qr_cmd = await self.send("/groupqr")
        self.assertEqual(len(self.daemon.qr_fetches), 2)
        self.assertIsNotNone(qr_cmd.file)
        self.assertEqual(qr_cmd.file.name, "group-qr.png")

        # Error handling for both card button and command
        self.b.wx._read_retry_delays = ()
        self.daemon.qr_error = (502, "group_qr_code_unavailable")
        cb_err = await self.click(card.kwargs["buttons"], "群二维码")
        self.assertIn("暂时无法获取该群二维码", cb_err.edits[-1][0])
        cmd_err = await self.send("/groupqr")
        self.assertIn("暂时无法获取该群二维码", cmd_err.text)

    async def test_group_announce_command_publish_clear_permissions_and_review(self):
        # Usage shows current announcement
        usage = await self.send("/announce")
        self.assertIn("/announce 公告内容", usage.text)
        self.assertIn("周五读书会", usage.text)
        self.assertEqual(self.daemon.mutations, [])

        # Non-manager refused before calling API
        refused = await self.send("/announce 明晚八点开会")
        self.assertIn("只有群主或群管理员", refused.text)
        self.assertEqual(self.daemon.mutations, [])

        # Promote self to owner -> publish multiline announcement (keyed!)
        self.daemon.groups[ROOM]["ownerId"] = "wxid_me"
        too_long = await self.send("/announce " + "a" * 2001)
        self.assertIn("2000 字", too_long.text)
        self.assertEqual(self.daemon.mutations, [])

        pub = await self.send("/announce 第一行通知\n第二行详情")
        method, path, body, key = self.daemon.mutations[-1]
        self.assertEqual((method, path, body), ("PUT", f"groups/{ROOM}/announcement", {"text": "第一行通知\n第二行详情"}))
        self.assertTrue(key and key.startswith("grp-announce-"))
        self.assertIn("已发布群公告", pub.text)
        self.assertEqual(self.daemon.groups[ROOM]["announcement"], "第一行通知\n第二行详情")

        # Clear via `/announce -`
        clr = await self.send("/announce -")
        self.assertEqual(self.daemon.mutations[-1][:2], ("DELETE", f"groups/{ROOM}/announcement"))
        self.assertIn("已清空群公告", clr.text)
        self.assertIsNone(self.daemon.groups[ROOM]["announcement"])

        # Lost reply on publish -> needs_review with op_id check button
        self.daemon.op = {"state": "needs_review", "result": {"remoteOutcome": "unknown"}}
        rev = await self.send("/announce 重要提醒")
        self.assertIn("不要重复操作", rev.text)
        self.daemon.ops_by_id["gmop"] = {"id": "gmop", "state": "succeeded", "result": {"remoteOutcome": "accepted"}}
        chk = await self.click(rev.kwargs["buttons"], "查看结果")
        self.assertIn("发布群公告已完成", chk.edits[-1][0])

    async def test_v42_pin_and_unpin_in_group_and_wecom_direct_chat(self):
        pin_msg = await self.send("/pin")
        self.assertEqual(self.daemon.mutations[-1][:3], ("PUT", f"threads/{ROOM}/pin", {"pinned": True}))
        self.assertIn("已置顶该微信会话", pin_msg.text)
        self.assertTrue(self.daemon.threads[ROOM]["pinned"])

        unpin_msg = await self.send("/unpin")
        self.assertEqual(self.daemon.mutations[-1][:3], ("PUT", f"threads/{ROOM}/pin", {"pinned": False}))
        self.assertIn("已取消置顶该微信会话", unpin_msg.text)
        self.assertFalse(self.daemon.threads[ROOM]["pinned"])

        # Works for WeCom (@openim) direct chat too
        wecom_id = "25984000012@openim"
        self.daemon.add_thread(wecom_id, "企微联系人")
        self.b.store.link(wecom_id, -605, "企微联系人")
        self.daemon.op = {"state": "succeeded", "result": {"profileProjection": "superseded"}}
        await self.b.on_tg_message(tg_event(-605, 991, "/pin"))
        self.assertEqual(self.daemon.mutations[-1][:3], ("PUT", f"threads/{wecom_id}/pin", {"pinned": True}))
        self.assertTrue(self.daemon.threads[wecom_id]["pinned"])
        self.assertIn("已置顶该微信会话", self.b.bot.sent[-1].text)

    async def test_v43_fold_unfold_commands_card_and_thread_list_filter(self):
        # 1) list_threads() without folded arg omits ?folded=
        all_rows = await self.b.wx.list_threads(limit=20)
        self.assertTrue(any(r["id"] == ROOM for r in all_rows))
        self.assertNotIn("folded", self.daemon.thread_list_queries[-1])

        # 2) Folding unmuted group returns friendly fold_requires_mute error
        self.daemon.threads[ROOM]["folded"] = False
        err = await self.send("/fold")
        self.assertIn("消息免打扰", err.text)

        # 3) Mute + pin, then /fold succeeds with no Idempotency-Key and auto-unpins
        await self.send("/mute")
        await self.send("/pin")
        self.assertTrue(self.daemon.threads[ROOM]["pinned"])

        folded_msg = await self.send("/fold")
        self.assertIn("已折叠该微信会话到「折叠的群聊」", folded_msg.text)
        self.assertEqual(self.daemon.mutations[-1], ("PUT", f"threads/{ROOM}/fold", {"folded": True}, None))
        self.assertTrue(self.daemon.threads[ROOM]["folded"])
        self.assertFalse(self.daemon.threads[ROOM]["pinned"])

        # 4) list_threads(folded=True|False) filters accurately (None counts as unfolded)
        self.daemon.add_thread("wxid_bob", "Bob")
        self.daemon.threads["wxid_bob"]["folded"] = None
        folded_only = await self.b.wx.list_threads(limit=20, folded=True)
        unfolded_only = await self.b.wx.list_threads(limit=20, folded=False)
        self.assertEqual([t["id"] for t in folded_only], [ROOM])
        self.assertEqual([t["id"] for t in unfolded_only], ["wxid_bob"])

        # 5) Group card displays fold state and inline unfold/fold button when muted or folded
        card = await self.send("/group")
        self.assertIn("折叠群聊：📂 已折叠到「折叠的群聊」", card.text)
        self.assertIn("📂 取消折叠", self.labels(card.kwargs["buttons"]))
        cb = await self.click(card.kwargs["buttons"], "取消折叠")
        self.assertIn("已取消折叠", cb.edits[-1][0])
        self.assertFalse(self.daemon.threads[ROOM]["folded"])
        self.assertIn("📂 折叠该群聊", self.labels(cb.edits[-1][1]["buttons"]))

        # Re-fold then /unmute auto-unfolds ordinary group
        await self.send("/fold")
        self.assertTrue(self.daemon.threads[ROOM]["folded"])
        await self.send("/unmute")
        self.assertFalse(self.daemon.threads[ROOM]["folded"])

        # 6) WeCom (@openim) direct chat supports /fold & reports partial wecom_unpin_rejected clearly
        wecom_id = "25984000012@openim"
        self.daemon.add_thread(wecom_id, "企微联系人")
        self.daemon.threads[wecom_id].update({"muted": True, "pinned": True, "folded": False})
        self.b.store.link(wecom_id, -606, "企微联系人")
        self.daemon.op = {
            "state": "failed",
            "result": {"partial": True, "remoteOutcome": "partial", "code": "wecom_unpin_rejected"},
        }
        await self.b.on_tg_message(tg_event(-606, 992, "/fold"))
        self.assertIn("取消置顶被拒绝", self.b.bot.sent[-1].text)
        self.daemon.op = {"state": "succeeded", "result": {"remoteOutcome": "accepted"}}
        await self.b.on_tg_message(tg_event(-606, 993, "/fold"))
        self.assertIn("已折叠该微信会话到「折叠的群聊」", self.b.bot.sent[-1].text)
        # WeCom direct chat stays folded when unmuted
        await self.b.on_tg_message(tg_event(-606, 994, "/unmute"))
        self.assertTrue(self.daemon.threads[wecom_id]["folded"])
        await self.b.on_tg_message(tg_event(-606, 995, "/unfold"))
        self.assertFalse(self.daemon.threads[wecom_id]["folded"])

        # 7) WeCom group (@im.chatroom) is refused before calling daemon
        wecom_room = "99@im.chatroom"
        self.daemon.add_group(wecom_room, "外部群")
        self.b.store.link(wecom_room, -607, "外部群")
        mut_before = len(self.daemon.mutations)
        await self.b.on_tg_message(tg_event(-607, 996, "/fold"))
        self.assertIn("只支持普通微信群", self.b.bot.sent[-1].text)
        self.assertEqual(len(self.daemon.mutations), mut_before)

    async def test_group_setting_commands_auto_cleanup_on_success_and_keep_errors(self):
        self.b._cmd_notice_ttl = 0.01
        self.daemon.groups[ROOM]["ownerId"] = "wxid_me"

        # 1) All toggle & mutation commands delete triggering cmd immediately and auto-delete silent reply after TTL.
        for cmd_text in (
            "/mute",
            "/fold",
            "/unfold",
            "/unmute",
            "/pin",
            "/unpin",
            "/groupname 新群名",
            "/myname 群昵称",
            "/myname -",
            "/announce 重要通知",
            "/announce -",
            "/remark 私有群备注",
            "/remark 私有群备注",
            "/remark -",
        ):
            reply = await self.send(cmd_text)
            cmd_id = self.msg_id
            self.assertIn(cmd_id, self.b.user.deleted, f"command should be deleted for {cmd_text}")
            self.assertTrue(reply.kwargs.get("silent"), f"reply should be silent for {cmd_text}")
            await asyncio.sleep(0.05)
            self.assertIn(reply.id, self.b.bot.deleted, f"reply should auto-delete for {cmd_text}")

        # 2) Bare inspection commands (no args) must NOT delete command or reply.
        for inspect_cmd in ("/groupname", "/myname", "/announce", "/remark"):
            reply = await self.send(inspect_cmd)
            cmd_id = self.msg_id
            self.assertNotIn(cmd_id, self.b.user.deleted, f"inspect cmd should stay for {inspect_cmd}")
            await asyncio.sleep(0.05)
            self.assertNotIn(reply.id, self.b.bot.deleted, f"inspect reply should stay for {inspect_cmd}")

        # 3) Failures / needs_review / permission refusals must keep BOTH command and reply visible.
        self.daemon.op = {"state": "needs_review", "result": {"remoteOutcome": "unknown"}}
        rev_reply = await self.send("/mute")
        rev_cmd = self.msg_id
        self.assertNotIn(rev_cmd, self.b.user.deleted)
        await asyncio.sleep(0.05)
        self.assertNotIn(rev_reply.id, self.b.bot.deleted)

        self.daemon.op = {"state": "succeeded", "result": {"remoteOutcome": "accepted"}}
        self.daemon.groups[ROOM]["ownerId"] = "wxid_owner"
        denied_reply = await self.send("/announce 非管理员发公告")
        denied_cmd = self.msg_id
        self.assertNotIn(denied_cmd, self.b.user.deleted)
        await asyncio.sleep(0.05)
        self.assertNotIn(denied_reply.id, self.b.bot.deleted)

    async def test_group_pickers_leave_and_qr_auto_cleanup(self):
        self.b._cmd_notice_ttl = 0.01
        self.b._panel_notice_ttl = 0.01
        self.daemon.groups[ROOM]["ownerId"] = "wxid_me"

        def _bdata(buttons, label):
            btn = next(b for row in buttons for b in row if label in b.text)
            return btn.type.data if hasattr(btn, "type") else btn.data

        # 1) /invite cancel deletes BOTH command and picker card directly.
        picker_c = await self.send("/invite carol")
        cmd_c = self.msg_id
        cb_c = _CallbackEvent(999, _bdata(picker_c.kwargs["buttons"], "取消"), chat_id=self.chat, msg_id=picker_c.id)
        await self.b.on_bot_callback(cb_c)
        self.assertIn(cmd_c, self.b.user.deleted)
        self.assertIn(picker_c.id, self.b.bot.deleted)
        self.assertEqual(cb_c.edits, [])

        # 2) /invite clean confirm deletes command immediately and auto-deletes confirmation after TTL.
        picker_ok = await self.send("/invite carol")
        cmd_ok = self.msg_id
        cb_ok = _CallbackEvent(999, _bdata(picker_ok.kwargs["buttons"], "邀请"), chat_id=self.chat, msg_id=picker_ok.id)
        await self.b.on_bot_callback(cb_ok)
        self.assertIn(cmd_ok, self.b.user.deleted)
        self.assertIn("已邀请 Carol 进群", cb_ok.edits[-1][0])
        await asyncio.sleep(0.05)
        self.assertIn(picker_ok.id, self.b.bot.deleted)

        # 3) /invite with partial member warning keeps warning visible (only cmd is deleted).
        picker_warn = await self.send("/invite cara")
        cmd_warn = self.msg_id
        self.daemon.op = {
            "state": "succeeded",
            "result": {"remoteOutcome": "accepted", "members": [{"username": "wxid_cara", "status": 4}]},
        }
        cb_warn = _CallbackEvent(999, _bdata(picker_warn.kwargs["buttons"], "邀请"), chat_id=self.chat, msg_id=picker_warn.id)
        await self.b.on_bot_callback(cb_warn)
        self.daemon.op = {"state": "succeeded", "result": {"remoteOutcome": "accepted"}}
        self.assertIn(cmd_warn, self.b.user.deleted)
        await asyncio.sleep(0.05)
        self.assertNotIn(picker_warn.id, self.b.bot.deleted)

        # 4) /leave cancel deletes BOTH command and prompt card directly; confirm + unlink auto-cleans.
        leave_p1 = await self.send("/leave")
        leave_cmd1 = self.msg_id
        cb_lc = _CallbackEvent(999, _bdata(leave_p1.kwargs["buttons"], "取消"), chat_id=self.chat, msg_id=leave_p1.id)
        await self.b.on_bot_callback(cb_lc)
        self.assertIn(leave_cmd1, self.b.user.deleted)
        self.assertIn(leave_p1.id, self.b.bot.deleted)

        leave_p2 = await self.send("/leave")
        leave_cmd2 = self.msg_id
        cb_lgo = _CallbackEvent(999, _bdata(leave_p2.kwargs["buttons"], "确认退出"), chat_id=self.chat, msg_id=leave_p2.id)
        await self.b.on_bot_callback(cb_lgo)
        self.assertIn(leave_cmd2, self.b.user.deleted)
        await asyncio.sleep(0.05)
        self.assertIn(leave_p2.id, self.b.bot.deleted)

        # 5) Non-WebApp /groupqr deletes command immediately and auto-deletes QR photo after panel TTL.
        self.b.store.link(ROOM, self.chat, "Book Club")
        qr_msg = await self.send("/groupqr")
        qr_cmd = self.msg_id
        self.assertIn(qr_cmd, self.b.user.deleted)
        await asyncio.sleep(0.05)
        self.assertIn(qr_msg.id, self.b.bot.deleted)

    async def test_group_pinmsg_and_pins_commands(self):
        self.daemon.groups[ROOM]["ownerId"] = "wxid_me"
        # Non-reply /pinmsg prompts user to reply
        r0 = await self.send("/pinmsg")
        self.assertIn("回复", r0.text)

        # Reply to a bridged message with /pinmsg pins it
        self.b.store.map_message(self.chat, "user", 301, ROOM, "g1", "1001")
        self.msg_id += 1
        await self.b.on_tg_message(tg_event(self.chat, self.msg_id, "/pinmsg", reply_to=301))
        r1 = self.b.bot.sent[-1]
        self.assertIn("已置顶该消息到群顶部", r1.text)
        self.assertEqual(len(self.daemon.group_pins[ROOM]), 1)

        # /pins lists pinned messages and allows unpinning
        r_pins = await self.send("/pins")
        self.assertIn("群置顶消息", r_pins.text)
        self.assertIn("hi", r_pins.text)
        cb_unpin = await self.click(r_pins.kwargs["buttons"], "移除第 1 条")
        self.assertIn("已移除该条群置顶", cb_unpin.edits[-1][0])
        self.assertEqual(self.daemon.group_pins[ROOM], [])

        # At 5 pins limit, /pinmsg offers inline confirm to replace earliest
        self.daemon.group_pins[ROOM] = [
            {"id": i, "messageId": f"m{i}", "messageType": 1, "pinnedById": "wxid_me",
             "senderId": "wxid_bob", "serverId": str(i), "summary": f"旧置顶 {i}"}
            for i in range(1, 6)
        ]
        self.msg_id += 1
        await self.b.on_tg_message(tg_event(self.chat, self.msg_id, "/pinmsg", reply_to=301))
        r_lim = self.b.bot.sent[-1]
        self.assertIn("5 条上限", r_lim.text)
        cb_rep = await self.click(r_lim.kwargs["buttons"], "替换最早置顶")
        self.assertIn("已替换最早置顶", cb_rep.edits[-1][0])
        self.assertEqual(len(self.daemon.group_pins[ROOM]), 5)
        self.assertEqual(self.daemon.group_pins[ROOM][-1]["messageId"], "g1")


if __name__ == "__main__":
    unittest.main()
