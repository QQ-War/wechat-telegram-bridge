"""WeChat Pay transfer list (/transfers) and accept/refuse actions (agent-wechat >= 4.1.0)."""
from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import unquote

import httpx

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.transfers import _format_transfer_expiry
from tests.fakes import FakeBot, FakeDaemon, FakeUser, _CallbackEvent, tg_event

BOB = "wxid_bob"
ALICE = "wxid_alice"
ROOM = "room@chatroom"


class TransferDaemon(FakeDaemon):
    def __init__(self):
        super().__init__()
        self.pending_items: list[dict] = []
        self.list_queries: list[str | None] = []
        self.transfer_actions: list[tuple[str, str]] = []  # (action, message_id)
        self.action_result: dict | None = None
        self.action_error: tuple[int, str] | None = None
        self.list_error: tuple[int, str] | None = None

    def add_transfer_message(
        self,
        mid: str,
        thread_id: str,
        amount: str,
        *,
        status: str = "pending",
        direction: str = "incoming",
        memo: str = "",
        sender: str | None = None,
        payer_id: str | None = None,
        recipient_id: str | None = None,
        is_group: bool | None = None,
        expires_in: int | None = 3600 * 12,
        add_to_pending: bool = True,
    ) -> dict:
        grp = thread_id.endswith("@chatroom") if is_group is None else is_group
        msg_sender = sender or (BOB if direction == "incoming" else "wxid_me")
        summary = {
            "kind": "transfer",
            "status": status,
            "isGroup": grp,
            "amountText": amount,
            "memo": memo or None,
            "payerId": payer_id if payer_id is not None else (msg_sender if direction == "incoming" else "wxid_me"),
            "recipientId": recipient_id,
        }
        self.add_message(
            mid,
            thread_id,
            body="",
            type_=49,
            appMessageType=2000,
            direction=direction,
            sender=msg_sender,
            summary=summary,
        )
        msg = self.messages[mid]
        if add_to_pending and status in ("pending", "pending_delayed"):
            exp = (
                datetime.fromtimestamp(time.time() + expires_in, tz=timezone.utc).isoformat()
                if expires_in is not None else None
            )
            tx_dir = "sent" if direction == "outgoing" else "received"
            self.pending_items.insert(0, {"direction": tx_dir, "expiresAt": exp, "message": msg})
        return msg

    def _drop_pending(self, mid: str) -> None:
        self.pending_items = [it for it in self.pending_items if it.get("message", {}).get("id") != mid]

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/")
        rest = path.split("/")[2:]
        if not rest:
            return super().handler(request)
        m = request.method

        if rest == ["transfers"] and m == "GET":
            direction = request.url.params.get("direction")
            self.list_queries.append(direction)
            if self.list_error:
                st, code = self.list_error
                return httpx.Response(st, json={"error": {"code": code}})
            items = [it for it in self.pending_items if not direction or it["direction"] == direction]
            return httpx.Response(200, json={"items": items})

        if len(rest) == 4 and rest[0] == "messages" and rest[2] == "transfer" and rest[3] in ("accept", "refuse") and m == "POST":
            mid = unquote(rest[1])
            action = rest[3]
            self.transfer_actions.append((action, mid))
            if self.action_error:
                st, code = self.action_error
                return httpx.Response(st, json={"error": {"code": code}})
            if self.action_result is not None:
                res = {"messageId": mid, **self.action_result}
            else:
                new_status = "accepted" if action == "accept" else "rejected"
                res = {"messageId": mid, "outcome": "done", "sent": True, "transferStatus": new_status}
            if res.get("outcome") in ("done", "settled"):
                if msg := self.messages.get(mid):
                    st = res.get("transferStatus") or ("accepted" if action == "accept" else "rejected")
                    msg["summary"]["status"] = st
                self._drop_pending(mid)
            return httpx.Response(200, json=res)

        return super().handler(request)


class TransferTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="y"),
            BridgeConfig(),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = TransferDaemon()
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
        self.b._create_interval_seconds = 0.0
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.daemon.handler),
            base_url="http://mock/v1/",
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._read_retry_delays = ()
        self.b.wx._poll_initial_delay = 0.0
        self.b._bot_pair_wait = 0.0
        self.b.bot_input = object()
        self.b.bot_me = SimpleNamespace(id=777, username="mybot")
        self.b.owner_id = 999
        self.b.wx_ready = True
        self.b.tg_ready.set()
        self.b._self_wxid = "wxid_me"
        await self.b.wx.resolve_account()

        self.daemon.add_thread(BOB, "小王", kind="direct")
        self.daemon.add_contact(BOB, "小王", relation="friend")
        self.daemon.add_thread(ALICE, "老李", kind="direct")
        self.daemon.add_contact(ALICE, "老李", relation="friend")
        self.daemon.add_thread(ROOM, "读书群", kind="group")
        self.daemon.group_members[ROOM] = [
            {"id": "wxid_me", "displayName": "我"},
            {"id": BOB, "displayName": "小王"},
            {"id": ALICE, "displayName": "老李"},
        ]

        # Establish bridged chats for BOB and ROOM.
        self.daemon.add_message("init_bob", BOB, "你好", sender=BOB)
        await self.b.handle_event({"cursor": "1", "kind": "message.committed",
                                   "data": {"messageId": "init_bob", "threadId": BOB, "origin": "live"}})
        self.bob_chat = self.b.store.chat_for_thread(BOB)

        self.daemon.add_message("init_room", ROOM, "大家好", sender=BOB)
        await self.b.handle_event({"cursor": "2", "kind": "message.committed",
                                   "data": {"messageId": "init_room", "threadId": ROOM, "origin": "live"}})
        self.room_chat = self.b.store.chat_for_thread(ROOM)
        self.msg_id = 100

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    @staticmethod
    def labels(buttons) -> list[str]:
        return [b.text for row in (buttons or []) for b in row]

    async def send(self, text: str, chat: int):
        self.msg_id += 1
        await self.b.on_tg_message(tg_event(chat, self.msg_id, text))
        return self.b.bot.sent[-1]

    async def private(self, text: str) -> tuple[str, dict]:
        box: list[tuple[str, dict]] = []

        async def reply(msg, **kw):
            box.append((msg, kw))

        await self.b.on_bot_command(SimpleNamespace(sender_id=999, raw_text=text, reply=reply))
        return box[-1]

    async def click(self, buttons, label: str, *, chat_id: int | None = None, msg_id: int | None = None):
        btn = next(b for row in buttons for b in row if label in b.text)
        raw = btn.type.data if hasattr(btn, "type") else btn.data
        cb = _CallbackEvent(999, raw, chat_id=chat_id, msg_id=msg_id)
        await self.b.on_bot_callback(cb)
        return cb

    def _assert_transfer_card_or_text(
        self, msg, *, settled: bool, expected_text: str, forbidden_text: str = "",
    ) -> None:
        if msg.file is not None:
            import io
            from PIL import Image
            msg.file.seek(0)
            with Image.open(io.BytesIO(msg.file.read())) as im:
                self.assertEqual(im.getpixel((6, 6)), (175, 110, 42) if settled else (235, 147, 56))
        else:
            self.assertIn(expected_text, msg.text)
            if forbidden_text:
                self.assertNotIn(forbidden_text, msg.text)

    async def test_bridged_transfer_buttons_eligibility(self):
        # 1) Direct incoming pending -> attaches [收款, 退还]
        self.daemon.add_transfer_message("tx_direct", BOB, "￥88.00", memo="午饭钱")
        await self.b.handle_event({"cursor": "10", "kind": "message.committed",
                                   "data": {"messageId": "tx_direct", "threadId": BOB, "origin": "live"}})
        m1 = self.b.bot.sent[-1]
        self._assert_transfer_card_or_text(m1, settled=False, expected_text="待收款")
        self.assertEqual([[b.text for b in row] for row in m1.kwargs.get("buttons")], [["💰 收款"], ["↩️ 退还"]])

        # 2) Direct outgoing transfer -> NO buttons (sent right-aligned via user when cards are enabled)
        user_before = len(self.b.user.sent)
        self.daemon.add_transfer_message("tx_out", BOB, "￥50.00", direction="outgoing", recipient_id=BOB)
        await self.b.handle_event({"cursor": "11", "kind": "message.committed",
                                   "data": {"messageId": "tx_out", "threadId": BOB, "origin": "live"}})
        if len(self.b.user.sent) > user_before:
            self.assertIsNone(self.b.user.sent[-1].kwargs.get("buttons"))
        else:
            self.assertIsNone(self.b.bot.sent[-1].kwargs.get("buttons"))

        # 3) Already accepted transfer -> NO buttons
        self.daemon.add_transfer_message("tx_done", BOB, "￥10.00", status="accepted", add_to_pending=False)
        await self.b.handle_event({"cursor": "12", "kind": "message.committed",
                                   "data": {"messageId": "tx_done", "threadId": BOB, "origin": "live"}})
        self.assertIsNone(self.b.bot.sent[-1].kwargs.get("buttons"))

        # 4) Group transfer addressed to someone else -> NO buttons
        self.daemon.add_transfer_message("tx_grp_other", ROOM, "￥20.00", sender=BOB, recipient_id=ALICE)
        await self.b.handle_event({"cursor": "13", "kind": "message.committed",
                                   "data": {"messageId": "tx_grp_other", "threadId": ROOM, "origin": "live"}})
        self.assertIsNone(self.b.bot.sent[-1].kwargs.get("buttons"))

        # 5) Group transfer addressed to me -> attaches [收款, 退还]
        self.daemon.add_transfer_message("tx_grp_me", ROOM, "￥30.00", status="pending_delayed",
                                         sender=BOB, recipient_id="wxid_me")
        await self.b.handle_event({"cursor": "14", "kind": "message.committed",
                                   "data": {"messageId": "tx_grp_me", "threadId": ROOM, "origin": "live"}})
        m5 = self.b.bot.sent[-1]
        self._assert_transfer_card_or_text(m5, settled=False, expected_text="延迟到账 · 待确认收款")
        self.assertEqual(self.labels(m5.kwargs.get("buttons")), ["💰 收款", "↩️ 退还"])

    async def test_bridged_message_two_step_accept_cancel_and_long_id(self):
        long_mid = "msg_" + "x" * 70
        self.daemon.add_transfer_message(long_mid, BOB, "￥66.60", memo="咖啡")
        await self.b.handle_event({"cursor": "20", "kind": "message.committed",
                                   "data": {"messageId": long_mid, "threadId": BOB, "origin": "live"}})
        msg = self.b.bot.sent[-1]
        # Oversized messageId falls back to bare `txa:` / `txr:` and recovers via msgmap
        btn0 = msg.kwargs["buttons"][0][0]
        raw_cb = btn0.type.data if hasattr(btn0, "type") else btn0.data
        self.assertEqual(raw_cb, b"txa:")

        # Step 1: Click 收款 -> shows confirmation buttons, does NOT call API yet
        cb1 = await self.click(msg.kwargs["buttons"], "收款", chat_id=self.bob_chat, msg_id=msg.id)
        self.assertEqual(self.daemon.transfer_actions, [])
        self.assertIn("确认收款", cb1.answers[-1][0])
        self.assertEqual(self.labels(msg.kwargs["buttons"]), ["✅ 确认收款 ￥66.60", "↩️ 取消"])

        # Step 2: Click 取消 -> restores original buttons, still zero API calls
        cb_cancel = await self.click(msg.kwargs["buttons"], "取消", chat_id=self.bob_chat, msg_id=msg.id)
        self.assertEqual(self.daemon.transfer_actions, [])
        self.assertEqual(cb_cancel.answers[-1][0], "已取消")
        self.assertEqual(self.labels(msg.kwargs["buttons"]), ["💰 收款", "↩️ 退还"])

        # Step 3: Click 收款 -> click 确认收款 -> executes API, updates text, clears buttons
        await self.click(msg.kwargs["buttons"], "收款", chat_id=self.bob_chat, msg_id=msg.id)
        cb_go = await self.click(msg.kwargs["buttons"], "确认收款", chat_id=self.bob_chat, msg_id=msg.id)
        self.assertEqual(self.daemon.transfer_actions, [("accept", long_mid)])
        self.assertIn("已收款", cb_go.answers[-1][0])
        self._assert_transfer_card_or_text(msg, settled=True, expected_text="已收款", forbidden_text="待收款")
        self.assertIsNone(msg.kwargs["buttons"])

    async def test_bridged_message_refuse_real_name_unknown_and_settled_outcomes(self):
        # 1) Real-name refusal keeps buttons and replies with WeChat guidance
        self.daemon.add_transfer_message("tx_rn", BOB, "￥100.00")
        await self.b.handle_event({"cursor": "30", "kind": "message.committed",
                                   "data": {"messageId": "tx_rn", "threadId": BOB, "origin": "live"}})
        m_rn = self.b.bot.sent[-1]
        self.daemon.action_result = {
            "outcome": "refused",
            "sent": True,
            "refusal": "real_name_required",
            "retcode": "268475603",
            "errorMessage": "需完成实名认证",
            "transferStatus": "pending",
        }
        await self.click(m_rn.kwargs["buttons"], "收款", chat_id=self.bob_chat, msg_id=m_rn.id)
        await self.click(m_rn.kwargs["buttons"], "确认收款", chat_id=self.bob_chat, msg_id=m_rn.id)
        self.assertEqual(self.labels(m_rn.kwargs["buttons"]), ["💰 收款", "↩️ 退还"])
        self.assertIn("实名认证", self.b.bot.sent[-1].text)
        self.assertIn("身份信息", self.b.bot.sent[-1].text)

        # 2) Unknown outcome (lost reply) keeps buttons and warns user to verify on phone
        self.daemon.action_result = {"outcome": "unknown", "sent": True, "transferStatus": "pending"}
        await self.click(m_rn.kwargs["buttons"], "收款", chat_id=self.bob_chat, msg_id=m_rn.id)
        await self.click(m_rn.kwargs["buttons"], "确认收款", chat_id=self.bob_chat, msg_id=m_rn.id)
        self.assertEqual(self.labels(m_rn.kwargs["buttons"]), ["💰 收款", "↩️ 退还"])
        self.assertIn("未收到微信回执", self.b.bot.sent[-1].text)

        # 3) Refuse succeeds -> updates text to 已退还 and removes buttons
        self.daemon.action_result = None
        await self.click(m_rn.kwargs["buttons"], "退还", chat_id=self.bob_chat, msg_id=m_rn.id)
        self.assertEqual(self.labels(m_rn.kwargs["buttons"]), ["⚠️ 确认退还 ￥100.00", "↩️ 取消"])
        cb_ref = await self.click(m_rn.kwargs["buttons"], "确认退还", chat_id=self.bob_chat, msg_id=m_rn.id)
        self.assertEqual(self.daemon.transfer_actions[-1], ("refuse", "tx_rn"))
        self.assertIn("已退还", cb_ref.answers[-1][0])
        self._assert_transfer_card_or_text(m_rn, settled=True, expected_text="已退还")
        self.assertIsNone(m_rn.kwargs["buttons"])

        # 4) Already expired on phone (`outcome == "settled"`) -> updates status and clears buttons
        self.daemon.add_transfer_message("tx_exp", BOB, "￥12.00")
        await self.b.handle_event({"cursor": "31", "kind": "message.committed",
                                   "data": {"messageId": "tx_exp", "threadId": BOB, "origin": "live"}})
        m_exp = self.b.bot.sent[-1]
        self.daemon.action_result = {"outcome": "settled", "sent": False, "transferStatus": "expired"}
        await self.click(m_exp.kwargs["buttons"], "收款", chat_id=self.bob_chat, msg_id=m_exp.id)
        cb_set = await self.click(m_exp.kwargs["buttons"], "确认收款", chat_id=self.bob_chat, msg_id=m_exp.id)
        self.assertIn("已过期", cb_set.answers[-1][0])
        self._assert_transfer_card_or_text(m_exp, settled=True, expected_text="已过期")
        self.assertIsNone(m_exp.kwargs["buttons"])

    async def test_message_updated_event_clears_stale_transfer_buttons(self):
        self.daemon.add_transfer_message("tx_phone", BOB, "￥25.00")
        await self.b.handle_event({"cursor": "40", "kind": "message.committed",
                                   "data": {"messageId": "tx_phone", "threadId": BOB, "origin": "live"}})
        m = self.b.bot.sent[-1]
        self.assertEqual(self.labels(m.kwargs["buttons"]), ["💰 收款", "↩️ 退还"])

        # User accepts on phone -> daemon updates message summary & emits `message.updated` (v4.4.0 change hint)
        self.daemon.messages["tx_phone"]["summary"]["status"] = "accepted"
        await self.b.handle_event({
            "cursor": "41", "kind": "message.updated",
            "data": {
                "messageId": "tx_phone", "threadId": BOB,
                "origin": "transfer_action", "change": "payment_status_changed",
            },
        })
        self._assert_transfer_card_or_text(m, settled=True, expected_text="已收款", forbidden_text="待收款")
        self.assertIsNone(m.kwargs["buttons"])

        # Red packet (49/2001) also updates status in place on `payment_status_changed`
        self.daemon.add_message(
            "rp_phone", BOB, "[Red Packet]", type_=49, appMessageType=2001, server="6100",
            summary={"kind": "red_packet", "greeting": "恭喜发财", "status": "unopened"},
        )
        await self.b.handle_event({
            "cursor": "42", "kind": "message.committed",
            "data": {"messageId": "rp_phone", "threadId": BOB, "origin": "live"},
        })
        rp_msg = self.b.bot.sent[-1]
        if rp_msg.file is not None:
            import io
            from PIL import Image
            rp_msg.file.seek(0)
            with Image.open(io.BytesIO(rp_msg.file.read())) as im_before:
                self.assertEqual(im_before.getpixel((6, 6)), (235, 147, 56))
        else:
            self.assertIn("待领取", rp_msg.text)
        self.daemon.messages["rp_phone"]["summary"]["status"] = "opened"
        await self.b.handle_event({
            "cursor": "43", "kind": "message.updated",
            "data": {
                "messageId": "rp_phone", "threadId": BOB,
                "origin": "live", "change": "payment_status_changed",
            },
        })
        if rp_msg.file is not None:
            import io
            from PIL import Image
            rp_msg.file.seek(0)
            with Image.open(io.BytesIO(rp_msg.file.read())) as im_after:
                self.assertEqual(im_after.getpixel((6, 6)), (175, 110, 42))
        else:
            self.assertIn("已领取", rp_msg.text)
            self.assertNotIn("待领取", rp_msg.text)

    async def test_private_transfers_list_detail_accept_syncs_bridged_chat_and_status(self):
        # Empty state
        empty_txt, empty_kw = await self.private("/transfers")
        self.assertIn("没有待处理的微信转账", empty_txt)
        self.assertIn("🔄 刷新", self.labels(empty_kw.get("buttons")))

        # Add one received (bridged) + one sent transfer
        self.daemon.add_transfer_message("tx_r1", BOB, "￥88.00", memo="房租")
        await self.b.handle_event({"cursor": "50", "kind": "message.committed",
                                   "data": {"messageId": "tx_r1", "threadId": BOB, "origin": "live"}})
        bridged_msg = self.b.bot.sent[-1]
        self.assertEqual(self.labels(bridged_msg.kwargs["buttons"]), ["💰 收款", "↩️ 退还"])

        self.daemon.add_transfer_message("tx_s1", ALICE, "￥50.00", direction="outgoing", recipient_id=ALICE, memo="车费")

        # `/status` mentions pending received transfers
        status_txt, _ = await self.private("/status")
        self.assertIn("待收转账：1 笔待处理（发 /transfers 查看）", status_txt)

        # `/transfers` shows grouped list with received action button + sent info
        list_txt, list_kw = await self.private("/transfers")
        self.assertIn("待我收款（1 笔）", list_txt)
        self.assertIn("￥88.00", list_txt)
        self.assertIn("小王", list_txt)
        self.assertIn("房租", list_txt)
        self.assertIn("等待对方收款（1 笔）", list_txt)
        self.assertIn("老李", list_txt)

        # `/transfers out` passes direction=sent
        out_txt, _ = await self.private("/transfers out")
        self.assertEqual(self.daemon.list_queries[-1], "sent")
        self.assertIn("等待对方收款（1 笔）", out_txt)
        self.assertNotIn("待我收款", out_txt)

        # Open detail card -> click 收款 -> confirm -> accepts AND updates bridged message!
        cb_view = await self.click(list_kw["buttons"], "￥88.00")
        card_txt, card_kw = cb_view.edits[-1]
        self.assertIn("来自：小王", card_txt)
        self.assertIn("说明：房租", card_txt)
        self.assertEqual([[b.text for b in row] for row in card_kw["buttons"][:2]], [["💰 收款"], ["↩️ 退还"]])

        cb_ask = await self.click(card_kw["buttons"], "收款")
        ask_txt, ask_kw = cb_ask.edits[-1]
        self.assertIn("涉及真实资金", ask_txt)
        self.assertIn("✅ 确认收款 ￥88.00", self.labels(ask_kw["buttons"]))

        cb_do = await self.click(ask_kw["buttons"], "确认收款")
        done_txt, done_kw = cb_do.edits[-1]
        self.assertEqual(self.daemon.transfer_actions[-1], ("accept", "tx_r1"))
        self.assertIn("已收款", done_txt)
        self.assertNotIn("💰 收款", self.labels(done_kw["buttons"]))
        # Bridged chat message also synced and cleared its buttons
        self._assert_transfer_card_or_text(bridged_msg, settled=True, expected_text="已收款")
        self.assertIsNone(bridged_msg.kwargs["buttons"])

    async def test_single_received_transfer_opens_card_directly_and_chat_scope(self):
        self.daemon.add_transfer_message("tx_only", ROOM, "￥18.88", sender=BOB, recipient_id="wxid_me", memo="AA")

        # Private `/transfers` with single received transfer jumps straight to detail card
        card_txt, card_kw = await self.private("/transfers")
        self.assertIn("微信转账 · ￥18.88", card_txt)
        self.assertIn("来自：小王", card_txt)
        self.assertIn("所在群：读书群", card_txt)
        self.assertIn("💰 收款", self.labels(card_kw["buttons"]))

        # `/transfers` inside BOB's chat is scoped to BOB -> deletes cmd and auto-deletes after panel TTL
        self.b._panel_notice_ttl = 0.01
        bob_empty = await self.send("/transfers", self.bob_chat)
        empty_cmd = self.msg_id
        self.assertIn("当前会话没有待处理的微信转账", bob_empty.text)
        self.assertIn("/transfers all", bob_empty.text)
        self.assertIn(empty_cmd, self.b.user.deleted)

        # `/transfers all` inside BOB's chat expands to all chats -> finds ROOM's transfer and auto-cleans
        bob_all = await self.send("/transfers all", self.bob_chat)
        all_cmd = self.msg_id
        self.assertIn("￥18.88", bob_all.text)
        self.assertIn("读书群", bob_all.text)
        self.assertIn(all_cmd, self.b.user.deleted)

        # Invalid args usage hint stays visible
        bad_reply = await self.send("/transfers invalid_arg", self.bob_chat)
        bad_cmd = self.msg_id
        self.assertNotIn(bad_cmd, self.b.user.deleted)
        await asyncio.sleep(0.05)
        self.assertIn(bob_empty.id, self.b.bot.deleted)
        self.assertIn(bob_all.id, self.b.bot.deleted)
        self.assertNotIn(bad_reply.id, self.b.bot.deleted)

    async def test_http_errors_and_expiry_formatter(self):
        self.daemon.list_error = (404, "not_found")
        err_txt, _ = await self.private("/transfers")
        self.assertIn("获取待处理转账失败", err_txt)

        # `/status` silently ignores 404 on older agent-wechat daemons
        status_txt, _ = await self.private("/status")
        self.assertNotIn("待收转账", status_txt)
        self.assertIn("已转发", status_txt)

        # 403 forbidden on accept
        self.daemon.list_error = None
        self.daemon.add_transfer_message("tx_403", BOB, "￥5.00")
        await self.b.handle_event({"cursor": "60", "kind": "message.committed",
                                   "data": {"messageId": "tx_403", "threadId": BOB, "origin": "live"}})
        m403 = self.b.bot.sent[-1]
        self.daemon.action_error = (403, "forbidden")
        await self.click(m403.kwargs["buttons"], "收款", chat_id=self.bob_chat, msg_id=m403.id)
        await self.click(m403.kwargs["buttons"], "确认收款", chat_id=self.bob_chat, msg_id=m403.id)
        self.assertIn("admin 权限", self.b.bot.sent[-1].text)
        self.assertEqual(self.labels(m403.kwargs["buttons"]), ["💰 收款", "↩️ 退还"])

        # Expiry formatter edge cases
        now = 1_700_000_000.0
        self.assertEqual(_format_transfer_expiry(None, now=now), "")
        self.assertEqual(_format_transfer_expiry(datetime.fromtimestamp(now - 10, tz=timezone.utc).isoformat(), now=now), "已过期")
        self.assertEqual(_format_transfer_expiry(datetime.fromtimestamp(now + 900, tz=timezone.utc).isoformat(), now=now), "约 15 分钟后过期")
        self.assertEqual(_format_transfer_expiry(datetime.fromtimestamp(now + 7200, tz=timezone.utc).isoformat(), now=now), "约 2 小时后过期")

    async def test_transfer_card_mode_incoming_accept_in_place_outgoing_right_aligned_and_legacy_fallback(self):
        import io
        from PIL import Image
        from telethon import errors as tg_errors
        from bridge import cards
        from tests.fakes import tg_event

        if not cards._font_paths()[3]:
            self.skipTest("CJK font unavailable in environment")

        # Echo every user send back into on_tg_message to prove zero WeChat loops.
        async def echo_user_send(sent_obj):
            await self.b.on_tg_message(tg_event(
                sent_obj.chat, sent_obj.id, sent_obj.message,
                media=sent_obj.media, media_uid=sent_obj._media_uid,
                via_bot_id=sent_obj.via_bot_id,
            ))

        self.b.user.on_send = echo_user_send

        # 1) Incoming pending transfer -> bright-orange transfer-card.png on left with [收款, 退还] buttons;
        #    accepting updates card in place to dark ochre and clears buttons with zero extra reply message!
        self.daemon.add_transfer_message("tx_card_in", BOB, "￥168.00", memo="咖啡")
        await self.b.handle_event({"cursor": "70", "kind": "message.committed",
                                   "data": {"messageId": "tx_card_in", "threadId": BOB, "origin": "live"}})
        in_msg = self.b.bot.sent[-1]
        self.assertIsNotNone(in_msg.file)
        self.assertEqual(getattr(in_msg.file, "name", ""), "transfer-card.png")
        self.assertNotIn("微信转账", in_msg.kwargs.get("caption") or "")
        in_msg.file.seek(0)
        with Image.open(io.BytesIO(in_msg.file.read())) as im_before:
            self.assertEqual(im_before.getpixel((6, 6)), (235, 147, 56))
        self.assertEqual(self.labels(in_msg.kwargs["buttons"]), ["💰 收款", "↩️ 退还"])

        sent_before = len(self.b.bot.sent)
        await self.click(in_msg.kwargs["buttons"], "收款", chat_id=self.bob_chat, msg_id=in_msg.id)
        cb_acc = await self.click(in_msg.kwargs["buttons"], "确认收款", chat_id=self.bob_chat, msg_id=in_msg.id)
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertIn("已收款", cb_acc.answers[-1][0])
        self.assertIsNone(in_msg.kwargs["buttons"])
        in_msg.file.seek(0)
        with Image.open(io.BytesIO(in_msg.file.read())) as im_after:
            self.assertEqual(im_after.getpixel((6, 6)), (175, 110, 42))

        # 2) Outgoing transfer from phone -> sent directly by self.user on the RIGHT (no bot avatar, no header,
        #    zero WeChat echo), and message.updated (rejected) edits the right-aligned card in place to dark ochre!
        wx_sends_before = len(self.daemon.sends)
        self.daemon.add_transfer_message("tx_card_out", BOB, "￥168.00", direction="outgoing", status="pending")
        await self.b.handle_event({"cursor": "71", "kind": "message.committed",
                                   "data": {"messageId": "tx_card_out", "threadId": BOB, "origin": "live"}})
        self.assertEqual(len(self.daemon.sends), wx_sends_before)
        u_msg = self.b.user.sent[-1]
        self.assertEqual(u_msg.chat, self.bob_chat)
        self.assertEqual(getattr(u_msg.file, "name", ""), "transfer-card.png")
        self.assertIsNone(u_msg.kwargs.get("caption"))
        u_msg.file.seek(0)
        with Image.open(io.BytesIO(u_msg.file.read())) as im_u_before:
            self.assertEqual(im_u_before.getpixel((6, 6)), (235, 147, 56))

        self.daemon.messages["tx_card_out"]["summary"]["status"] = "rejected"
        await self.b.handle_event({
            "cursor": "72", "kind": "message.updated",
            "data": {"messageId": "tx_card_out", "threadId": BOB, "origin": "live", "change": "payment_status_changed"},
        })
        u_edit = next(e for e in reversed(self.b.user.edited) if e[1] == u_msg.id and e[3].get("file") is not None)
        u_edit[3]["file"].seek(0)
        with Image.open(io.BytesIO(u_edit[3]["file"].read())) as im_u_after:
            self.assertEqual(im_u_after.getpixel((6, 6)), (175, 110, 42))

        # 3) Legacy plain-text transfer message (Telegram rejects media edit) falls back cleanly to plain-text edit!
        self.daemon.add_transfer_message("tx_legacy", BOB, "￥12.00")
        with mock.patch("bridge.cards.render_transfer_card", return_value=None):
            await self.b.handle_event({"cursor": "73", "kind": "message.committed",
                                       "data": {"messageId": "tx_legacy", "threadId": BOB, "origin": "live"}})
        leg_msg = self.b.bot.sent[-1]
        self.assertIsNone(leg_msg.file)
        orig_edit = self.b.bot.edit_message

        async def reject_media_edit(chat, msg_id, text=None, **kw):
            if msg_id == leg_msg.id and kw.get("file") is not None:
                raise tg_errors.BadRequestError(request=None, message="There is no media in the message to edit")
            return await orig_edit(chat, msg_id, text, **kw)

        self.b.bot.edit_message = reject_media_edit
        try:
            await self.click(leg_msg.kwargs["buttons"], "收款", chat_id=self.bob_chat, msg_id=leg_msg.id)
            await self.click(leg_msg.kwargs["buttons"], "确认收款", chat_id=self.bob_chat, msg_id=leg_msg.id)
        finally:
            self.b.bot.edit_message = orig_edit
        self.assertIn("已收款", leg_msg.text)
        self.assertIsNone(leg_msg.kwargs["buttons"])


if __name__ == "__main__":
    unittest.main()
