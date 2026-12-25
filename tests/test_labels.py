"""WeChat contact labels display, editing on /contact, and /labels management (agent-wechat >= 4.1.0)."""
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
from bridge.labels import validate_label_name
from tests.fakes import ACC, FakeBot, FakeDaemon, FakeUser, _CallbackEvent, tg_event

BOB = "wxid_bob"
ALICE = "wxid_alice"
ROOM = "room@chatroom"


class LabelDaemon(FakeDaemon):
    def __init__(self):
        super().__init__()
        self.label_items: list[dict] = []
        self.refresh_pending: bool = False
        self.calls: list[tuple[str, str, dict | None, str | None]] = []
        self.next_label_id: int = 10
        self.op_override: dict | None = None
        self.http_error: tuple[int, str] | None = None
        self.contact_sync_on_patch: bool = True
        self._ops: dict[str, dict] = {}
        self._op_seq: int = 0

    def add_label(self, lid: int, name: str, sort_order: int | None = None) -> dict:
        item = {"id": lid, "name": name, "sortOrder": len(self.label_items) if sort_order is None else sort_order}
        self.label_items.append(item)
        return item

    def _finish_op(self, op_body: dict) -> httpx.Response:
        self._op_seq += 1
        oid = f"lbop{self._op_seq}"
        op = {"id": oid, "accountId": ACC, **op_body}
        self._ops[oid] = op
        return httpx.Response(202, json={"id": oid, "state": "queued"})

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/")
        rest = path.split("/")[2:]
        if not rest:
            return super().handler(request)
        m = request.method
        key = request.headers.get("idempotency-key")
        body = json.loads(request.content) if request.content else None

        if rest[:1] == ["operations"] and len(rest) == 2 and rest[1] in self._ops and m == "GET":
            return httpx.Response(200, json=self._ops[rest[1]])

        if rest == ["contact-labels"] and m == "GET":
            self.calls.append((m, "contact-labels", None, key))
            return httpx.Response(200, json={"items": list(self.label_items), "refreshPending": self.refresh_pending})

        if rest == ["contact-labels", "refresh"] and m == "POST":
            self.calls.append((m, "contact-labels/refresh", body, key))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            return self._finish_op(self.op_override or {"state": "succeeded"})

        if rest == ["contact-labels"] and m == "POST":
            self.calls.append((m, "contact-labels", body, key))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            if self.op_override:
                return self._finish_op(self.op_override)
            name = (body or {}).get("name", "")
            for lb in self.label_items:
                if lb["name"] == name:
                    return self._finish_op({"state": "succeeded", "result": {"id": lb["id"], "name": lb["name"], "reused": True}})
            self.next_label_id += 1
            created = self.add_label(self.next_label_id, name)
            return self._finish_op({"state": "succeeded", "result": {"id": created["id"], "name": created["name"], "reused": False}})

        if len(rest) == 2 and rest[0] == "contact-labels" and m == "PATCH":
            lid = int(rest[1])
            self.calls.append((m, f"contact-labels/{lid}", body, key))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            if self.op_override:
                return self._finish_op(self.op_override)
            new_name = (body or {}).get("name", "")
            hit = next((lb for lb in self.label_items if lb["id"] == lid), None)
            if hit is None:
                return httpx.Response(404, json={"error": {"code": "contact_label_not_found"}})
            if any(lb["id"] != lid and lb["name"] == new_name for lb in self.label_items):
                return httpx.Response(409, json={"error": {"code": "contact_label_name_taken"}})
            hit["name"] = new_name
            for c in self.contacts.values():
                for lb in c.get("labels") or []:
                    if lb.get("id") == lid:
                        lb["name"] = new_name
            return self._finish_op({"state": "succeeded", "result": {"id": lid, "name": new_name}})

        if len(rest) == 2 and rest[0] == "contact-labels" and m == "DELETE":
            lid = int(rest[1])
            self.calls.append((m, f"contact-labels/{lid}", None, key))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            if self.op_override:
                return self._finish_op(self.op_override)
            before = len(self.label_items)
            self.label_items = [lb for lb in self.label_items if lb["id"] != lid]
            if len(self.label_items) == before:
                return httpx.Response(404, json={"error": {"code": "contact_label_not_found"}})
            for c in self.contacts.values():
                if isinstance(c.get("labels"), list):
                    c["labels"] = [lb for lb in c["labels"] if lb.get("id") != lid]
            return self._finish_op({"state": "succeeded"})

        if len(rest) == 2 and rest[0] == "contacts" and m == "PATCH" and isinstance(body, dict) and "labelIds" in body:
            assert key, "PATCH /contacts/{id} with labelIds requires Idempotency-Key"
            cid = rest[1]
            self.calls.append((m, f"contacts/{cid}", body, key))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            if self.op_override:
                return self._finish_op(self.op_override)
            c = self.contacts.get(cid)
            if c and body.get("expectedVersion") != c.get("privacyVersion"):
                return self._finish_op({"state": "failed", "result": {"code": "stale_contact_privacy"}})
            if c and self.contact_sync_on_patch:
                by_id = {lb["id"]: lb for lb in self.label_items}
                c["labels"] = [{"id": lid, "name": by_id[lid]["name"]} for lid in body["labelIds"] if lid in by_id]
            return self._finish_op({"state": "succeeded"})

        if rest == ["contacts"] and m == "GET":
            q = (request.url.params.get("search") or "").strip().lower()
            rel = request.url.params.get("relation")
            items = []
            for c in self.contacts.values():
                if rel and rel != "all" and c.get("relation") != rel:
                    continue
                label_names = " ".join(str(lb.get("name") or "") for lb in (c.get("labels") or []))
                hay = " ".join(str(c.get(k) or "") for k in ("id", "displayName", "nickname", "remark")) + " " + label_names
                if not q or q in hay.lower():
                    items.append(c)
            return httpx.Response(200, json={"items": items})

        return super().handler(request)


class LabelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="y"),
            BridgeConfig(),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = LabelDaemon()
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

        self.daemon.add_label(1, "同事", 0)
        self.daemon.add_label(2, "客户", 1)
        self.daemon.add_label(3, "VIP", 2)

        self.daemon.add_thread(BOB, "小王", kind="direct")
        self.daemon.add_contact(
            BOB, "小王", nickname="Wang", remark="小王", relation="friend",
            privacy={"chatsOnly": False, "hideMyPosts": False, "hideTheirPosts": False},
            privacyVersion="v1",
            labels=[{"id": 1, "name": "同事"}],
        )
        self.b.store.link(BOB, -600, "小王")

        self.daemon.add_thread(ALICE, "老李", kind="direct")
        self.daemon.add_contact(
            ALICE, "老李", nickname="同事小李", remark=None, relation="friend",
            privacy={"chatsOnly": False, "hideMyPosts": False, "hideTheirPosts": False},
            privacyVersion="v2",
            labels=[{"id": 2, "name": "客户"}],
        )
        self.b.store.link(ALICE, -601, "老李")

        self.daemon.add_thread(ROOM, "读书群", kind="group")
        self.b.store.link(ROOM, -602, "👥 读书群")
        self.msg_id = 50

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

    async def click(self, buttons, label: str):
        btn = next(b for row in buttons for b in row if label in b.text)
        raw = btn.type.data if hasattr(btn, "type") else btn.data
        cb = _CallbackEvent(999, raw)
        await self.b.on_bot_callback(cb)
        return cb

    async def test_contact_card_shows_labels_and_interactive_editor_saves(self):
        card = await self.send("/contact", -600)
        self.assertIn("标签：同事", card.text)
        self.assertIn("🏷 编辑标签", self.labels(card.kwargs["buttons"]))

        # Open editor from /contact card
        cb_open = await self.click(card.kwargs["buttons"], "编辑标签")
        pick_txt, pick_kw = cb_open.edits[-1]
        self.assertIn("已选（1）：同事", pick_txt)
        self.assertIn("✅ 同事", self.labels(pick_kw["buttons"]))
        self.assertIn("⬜ VIP", self.labels(pick_kw["buttons"]))

        # Saving with no changes is a no-op (no PATCH call)
        calls_before = len(self.daemon.calls)
        cb_noop = await self.click(pick_kw["buttons"], "保存标签")
        self.assertEqual(len(self.daemon.calls), calls_before)
        self.assertIn("标签没有变化", cb_noop.edits[-1][0])

        # Re-open, toggle VIP on and 同事 off, then save (simulate delayed contact sync!)
        self.daemon.contact_sync_on_patch = False
        cb_open2 = await self.click(cb_noop.edits[-1][1]["buttons"], "编辑标签")
        cb_t1 = await self.click(cb_open2.edits[-1][1]["buttons"], "VIP")
        cb_t2 = await self.click(cb_t1.edits[-1][1]["buttons"], "同事")
        self.assertIn("已选（1）：VIP", cb_t2.edits[-1][0])

        cb_save = await self.click(cb_t2.edits[-1][1]["buttons"], "保存标签")
        method, path, body, key = self.daemon.calls[-1]
        self.assertEqual((method, path, body), ("PATCH", f"contacts/{BOB}", {"expectedVersion": "v1", "labelIds": [3]}))
        self.assertTrue(key and key.startswith("ct-labels-"))
        saved_txt, saved_kw = cb_save.edits[-1]
        # Immediately renders the newly saved label with sync hint even before WeChat echoes it back
        self.assertIn("标签：VIP（同步中…）", saved_txt)
        self.assertIn("已更新好友标签：VIP", saved_txt)
        self.assertIn("🏷 编辑标签", self.labels(saved_kw["buttons"]))

    async def test_label_picker_clear_stale_version_pagination_and_chat_shortcut(self):
        # Group /labels is refused clearly
        grp_msg = await self.send("/labels", -602)
        self.assertIn("微信群不支持联系人标签", grp_msg.text)

        # Add enough labels to trigger pagination (> 10)
        for i in range(4, 14):
            self.daemon.add_label(i, f"分组{i}")

        # Direct chat /labels opens picker directly
        pick = await self.send("/labels", -600)
        self.assertIn("编辑好友标签 · 小王", pick.text)
        self.assertIn("下一页 ➡️", self.labels(pick.kwargs["buttons"]))
        cb_p2 = await self.click(pick.kwargs["buttons"], "下一页")
        self.assertIn("2/2", self.labels(cb_p2.edits[-1][1]["buttons"]))

        # Clear selection -> empty labelIds []
        cb_clr = await self.click(cb_p2.edits[-1][1]["buttons"], "清空已选")
        self.assertIn("将清空该好友的全部标签", cb_clr.edits[-1][0])

        # Stale version triggers automatic version refresh and keeps user in picker
        self.daemon.contacts[BOB]["privacyVersion"] = "v2"
        cb_stale = await self.click(cb_clr.edits[-1][1]["buttons"], "保存标签")
        self.assertIn("已自动刷新版本", cb_stale.edits[-1][0])
        self.assertIn("💾 保存标签", self.labels(cb_stale.edits[-1][1]["buttons"]))

        # Clicking Save again succeeds with the refreshed v2
        cb_ok = await self.click(cb_stale.edits[-1][1]["buttons"], "保存标签")
        self.assertEqual(self.daemon.calls[-1][2], {"expectedVersion": "v2", "labelIds": []})
        self.assertIn("已清空好友标签", cb_ok.edits[-1][0])

        # Refresh labels button inside picker calls POST /contact-labels/refresh
        pick2 = await self.send("/labels", -600)
        cb_ref = await self.click(pick2.kwargs["buttons"], "刷新标签")
        self.assertEqual(self.daemon.calls[-2][:2], ("POST", "contact-labels/refresh"))
        self.assertIn("已从微信刷新标签列表", cb_ref.edits[-1][0])

        # Direct /labels picker cancel deletes cmd + picker; save deletes cmd + auto-deletes concise reply.
        self.b._cmd_notice_ttl = 0.01

        def _bdata(buttons, label):
            btn = next(b for row in buttons for b in row if label in b.text)
            return btn.type.data if hasattr(btn, "type") else btn.data

        pick_cancel = await self.send("/labels", -600)
        cancel_cmd_id = self.msg_id
        cb_cancel = _CallbackEvent(999, _bdata(pick_cancel.kwargs["buttons"], "取消"), chat_id=-600, msg_id=pick_cancel.id)
        await self.b.on_bot_callback(cb_cancel)
        self.assertIn(cancel_cmd_id, self.b.user.deleted)
        self.assertIn(pick_cancel.id, self.b.bot.deleted)
        self.assertEqual(cb_cancel.edits, [])

        pick_save = await self.send("/labels", -600)
        save_cmd_id = self.msg_id
        cb_unch = _CallbackEvent(999, _bdata(pick_save.kwargs["buttons"], "保存标签"), chat_id=-600, msg_id=pick_save.id)
        await self.b.on_bot_callback(cb_unch)
        self.assertIn(save_cmd_id, self.b.user.deleted)
        self.assertIn("好友标签没有变化", cb_unch.edits[-1][0])
        await asyncio.sleep(0.05)
        self.assertIn(pick_save.id, self.b.bot.deleted)

    async def test_private_labels_management_crud_and_detail_filtering(self):
        # List all labels
        txt, kw = await self.private("/labels")
        self.assertIn("微信联系人标签", txt)
        self.assertIn("同事", txt)
        self.assertIn("VIP", txt)

        # Detail view for "同事" filters strictly by label id=1 (excludes ALICE whose nickname is "同事小李"!)
        cb_det = await self.click(kw["buttons"], "同事")
        det_txt, det_kw = cb_det.edits[-1]
        self.assertIn("小王", det_txt)
        self.assertNotIn("老李", det_txt)
        self.assertIn("🗑 删除标签", self.labels(det_kw["buttons"]))

        # Create label + validation + reused label
        bad_txt, _ = await self.private("/labels add 坏,标签")
        self.assertIn("不能包含顿号、逗号或分号", bad_txt)
        new_txt, _ = await self.private("/labels add 家人")
        self.assertIn("已新建联系人标签", new_txt)
        self.assertIn("家人", new_txt)
        dup_txt, _ = await self.private("/labels add 家人")
        self.assertIn("已存在", dup_txt)

        # Rename label (with pipe separator and conflict handling)
        taken_txt, _ = await self.private("/labels rename 家人 | 同事")
        self.assertIn("已存在同名联系人标签", taken_txt)
        ren_txt, _ = await self.private("/labels rename 家人 | 亲友团")
        self.assertIn("重命名为「<b>亲友团</b>」", ren_txt)

        # Delete via detail button (two-step confirmation)
        cb_del_ask = await self.click(det_kw["buttons"], "删除标签")
        self.assertIn("确定要删除联系人标签", cb_del_ask.edits[-1][0])
        cb_del = await self.click(cb_del_ask.edits[-1][1]["buttons"], "确认删除")
        self.assertEqual(self.daemon.calls[-2][:2], ("DELETE", "contact-labels/1"))
        self.assertIn("已删除联系人标签「<b>同事</b>」", cb_del.edits[-1][0])

        # Refresh command
        ref_txt, _ = await self.private("/labels refresh")
        self.assertIn("已从微信刷新标签列表", ref_txt)

    def test_validate_label_name_utf16_and_forbidden_chars(self):
        self.assertEqual(validate_label_name("  同事  "), ("同事", None))
        self.assertIsNotNone(validate_label_name("   ")[1])
        for ch in "、，；,;":
            self.assertIsNotNone(validate_label_name(f"a{ch}b")[1])
        # 18 emoji (2 UTF-16 units each = 36) passes; 19 emoji (38 UTF-16 units) fails
        self.assertIsNone(validate_label_name("😀" * 18)[1])
        self.assertIsNotNone(validate_label_name("😀" * 19)[1])


if __name__ == "__main__":
    unittest.main()
