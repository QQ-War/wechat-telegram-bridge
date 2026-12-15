"""Tests for bidirectional WeChat media groups and Telegram albums (agent-wechat >= 4.8.0)."""
from __future__ import annotations

import unittest

import httpx

from bridge.wechat import Media, WeChatClient
from tests.fakes import ACC, FakeDaemon, _png


class WeChatMediaBatchClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.daemon = FakeDaemon()
        self.daemon.daemon_version = "4.8.0"
        self.http = httpx.AsyncClient(
            base_url="http://daemon/v1/",
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.wx = WeChatClient("http://daemon", "secret-token", account=ACC, poll_initial_delay=0.0)
        await self.wx.http.aclose()
        self.wx.http = self.http

    async def asyncTearDown(self):
        await self.http.aclose()

    async def test_send_media_batch_3_mixed_items_sets_as_set_and_per_kind_quality(self):
        items = [
            ("image", Media(_png(64, 64, (200, 10, 10)), "image/png", "1.png")),
            ("video", Media(b"\x00\x00\x00\x18ftypmp42", "video/mp4", "2.mp4")),
            ("image", Media(_png(64, 64, (10, 10, 200)), "image/png", "3.png")),
        ]
        res = await self.wx.send_media_batch("wxid_alice", items, "batch-key-1")
        self.assertEqual(res["state"], "succeeded")
        self.assertEqual(res["kind"], "send_batch")
        self.assertEqual(res["result"]["mediaGroup"], {"id": "grp-1", "count": 3})
        self.assertEqual(len(res["result"]["items"]), 3)

        body, key = self.daemon.sends[-1]
        self.assertEqual(key, "batch-key-1")
        self.assertEqual(body["kind"], "media_batch")
        self.assertEqual(body["threadId"], "wxid_alice")
        self.assertTrue(body["asSet"])
        self.assertEqual(len(body["items"]), 3)
        self.assertEqual(body["items"][0], {"kind": "image", "sourceId": "src1", "imageQuality": "original"})
        self.assertEqual(body["items"][1], {"kind": "video", "sourceId": "src2", "videoQuality": "original"})
        self.assertEqual(body["items"][2], {"kind": "image", "sourceId": "src3", "imageQuality": "original"})

    async def test_send_media_batch_2_items_omits_or_falsifies_as_set(self):
        items = [
            ("image", Media(_png(32, 32, (1, 2, 3)), "image/png", "1.png")),
            ("image", Media(_png(32, 32, (4, 5, 6)), "image/png", "2.png")),
        ]
        res = await self.wx.send_media_batch("wxid_alice", items, "batch-key-2", as_set=True)
        self.assertEqual(res["state"], "succeeded")
        body, _ = self.daemon.sends[-1]
        self.assertFalse(body.get("asSet"))
        self.assertIsNone(res["result"]["mediaGroup"])

    async def test_send_media_batch_rejects_invalid_count_or_kind(self):
        one = [("image", Media(_png(), "image/png", "1.png"))]
        with self.assertRaises(ValueError):
            await self.wx.send_media_batch("wxid_alice", one, "k1")
        bad_kind = [
            ("image", Media(_png(), "image/png", "1.png")),
            ("file", Media(b"pdf", "application/pdf", "a.pdf")),
        ]
        with self.assertRaises(ValueError):
            await self.wx.send_media_batch("wxid_alice", bad_kind, "k2")

    async def test_retry_media_job_posts_retry_and_polls_to_done(self):
        self.daemon.media_batch_override = {
            "state": "partial",
            "result": {
                "messageIds": ["local-ok-0", "local-ok-2"],
                "mediaGroup": {"id": "grp-p", "count": 3},
                "items": [
                    {"index": 0, "kind": "image", "sourceId": "src1", "jobId": "s0",
                     "state": "accepted", "serverMessageId": "701", "messageId": "local-ok-0",
                     "reason": None, "retryable": False},
                    {"index": 1, "kind": "image", "sourceId": "src2", "jobId": "s1",
                     "state": "failed", "serverMessageId": None, "messageId": None,
                     "reason": "cdn_download_failed", "retryable": True},
                    {"index": 2, "kind": "image", "sourceId": "src3", "jobId": "s2",
                     "state": "accepted", "serverMessageId": "703", "messageId": "local-ok-2",
                     "reason": None, "retryable": False},
                ],
            },
        }
        items = [
            ("image", Media(_png(), "image/png", f"{i}.png"))
            for i in range(3)
        ]
        partial = await self.wx.send_media_batch("wxid_alice", items, "batch-retry-k")
        self.assertEqual(partial["state"], "partial")
        retried = await self.wx.retry_media_job(partial["id"])
        self.assertEqual(retried["state"], "succeeded")
        self.assertEqual(self.daemon.media_batch_retries, [(partial["id"], {})])
        self.assertEqual(retried["result"]["items"][1]["state"], "accepted")


def _tg_media_event(
    chat_id: int,
    msg_id: int,
    *,
    kind: str = "photo",
    data: bytes | None = None,
    filename: str | None = None,
    mime: str | None = None,
    caption: str = "",
    grouped_id: int | str | None = None,
    reply_to: int | None = None,
):
    from types import SimpleNamespace

    raw = data if data is not None else (_png(64, 64, (msg_id % 255, 80, 140)) if kind == "photo" else b"\x00\x00\x00\x18ftypmp42")
    if filename is None:
        filename = "photo.jpg" if kind == "photo" else ("clip.mp4" if kind == "video" else "doc.pdf")
    if mime is None:
        mime = "image/jpeg" if kind == "photo" else ("video/mp4" if kind == "video" else "application/pdf")

    async def download_media(file=bytes):
        if file is bytes:
            return raw
        if isinstance(file, str):
            with open(file, "wb") as fp:
                fp.write(raw)
            return file
        return raw

    msg = SimpleNamespace(
        id=msg_id,
        message=caption,
        date=1700000000 + msg_id,
        fwd_from=None,
        action=None,
        via_bot_id=None,
        media=SimpleNamespace(_kind=kind),
        photo=(kind == "photo"),
        video=(kind == "video"),
        video_note=False,
        voice=False,
        sticker=False,
        gif=False,
        grouped_id=grouped_id,
        entities=[],
        _media_uid=f"uid-{msg_id}",
        reply_to=SimpleNamespace(reply_to_msg_id=reply_to) if reply_to else None,
        file=SimpleNamespace(size=len(raw), mime_type=mime, name=filename, ext="." + filename.rsplit(".", 1)[-1]),
        client=None,
        download_media=download_media,
    )
    return SimpleNamespace(message=msg, chat_id=chat_id, sender_id=4242)


class _FakeCallbackEvent:
    def __init__(self, chat_id: int, msg_id: int, data: bytes, sender_id: int = 4242):
        self.chat_id = chat_id
        self.message_id = msg_id
        self.data = data
        self.sender_id = sender_id
        self.answers: list[tuple[str, bool]] = []
        self.edits: list[tuple[str, dict]] = []

    async def answer(self, text: str = "", *, alert: bool = False):
        self.answers.append((text, alert))

    async def edit(self, text: str, **kw):
        self.edits.append((text, kw))


class BidirectionalMediaGroupsBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace

        from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
        from bridge.core import Bridge
        from tests.fakes import FakeBot, FakeUser

        self.tmp = tempfile.TemporaryDirectory()
        self.daemon = FakeDaemon()
        self.daemon.daemon_version = "4.8.0"
        self.daemon.add_thread("wxid_alice", "Alice", kind="direct")
        self.daemon.add_thread("12345@chatroom", "周末群", kind="group")
        self.daemon.add_contact("wxid_bob", "Bob")
        self.daemon.group_members["12345@chatroom"] = [
            {"id": "wxid_bob", "displayName": "Bob", "roomDisplayName": "Bob"},
        ]

        cfg = Config(
            wechat=WeChatConfig(base_url="http://daemon", token="secret-token", account=ACC),
            telegram=TelegramConfig(api_id=12345, api_hash="hash", bot_token="123:tok"),
            bridge=BridgeConfig(data_dir=self.tmp.name, mode="groups", sync_avatar=False),
            path=Path(self.tmp.name) / "config.toml",
        )
        self.bot = FakeBot()
        self.bot.album_returns_list = True
        self.user = FakeUser()
        self.b = Bridge(cfg, bot_client=self.bot, user_client=self.user)
        self.b.bot_me = SimpleNamespace(id=777, username="mybot")
        self.b.me = SimpleNamespace(id=4242)
        self.b.owner_id = 4242
        self.b._bot_pair_wait = 0.0
        self.b.tg_ready.set()
        self.b.wx_ready = True
        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            base_url="http://daemon/v1/",
            transport=httpx.MockTransport(self.daemon.handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        self.b.wx._poll_initial_delay = 0.0
        self.b.wx._read_retry_delays = ()
        await self.b.wx.resolve_account()
        self.b._tg_album_debounce = 0.03
        self.b._tg_album_max_wait = 0.2
        self.b._wx_group_idle = 0.04
        self.b._wx_group_max_wait = 0.25
        self.b.store.link("wxid_alice", -1001, "Alice")
        self.b.store.link("12345@chatroom", -1002, "👥 周末群")

    async def asyncTearDown(self):
        await self._drain_bg()
        await self.b.wx.http.aclose()
        self.b.store.close()
        self.tmp.cleanup()

    async def _drain_bg(self) -> None:
        import asyncio

        while True:
            pending = [t for t in list(self.b._bg_tasks) if not t.done()]
            if not pending:
                await asyncio.sleep(0)
                pending = [t for t in list(self.b._bg_tasks) if not t.done()]
                if not pending:
                    break
            await asyncio.gather(*pending, return_exceptions=True)

    # ------------------------------------------------------------------
    # Direction A: Telegram -> WeChat (media_batch)
    # ------------------------------------------------------------------
    async def test_tg_3_item_mixed_album_sends_media_batch_as_set_then_caption_with_quote(self):
        import asyncio

        # Existing bridged message to quote
        self.b.store.map_message(-1001, "user", 50, "wxid_alice", "wx-orig-50", "5001")
        ev1 = _tg_media_event(-1001, 101, kind="photo", caption="三张合集", grouped_id=9001, reply_to=50)
        ev2 = _tg_media_event(-1001, 102, kind="video", grouped_id=9001)
        ev3 = _tg_media_event(-1001, 103, kind="photo", grouped_id=9001)

        await self.b.on_tg_message(ev1)
        await self.b.on_tg_message(ev2)
        await self.b.on_tg_message(ev3)
        await self._drain_bg()

        # Should send ONE media_batch (asSet=True) followed by ONE text caption with quoteRef
        self.assertEqual(len(self.daemon.sends), 2)
        batch_body, _ = self.daemon.sends[0]
        self.assertEqual(batch_body["kind"], "media_batch")
        self.assertEqual(batch_body["threadId"], "wxid_alice")
        self.assertTrue(batch_body["asSet"])
        self.assertEqual([it["kind"] for it in batch_body["items"]], ["image", "video", "image"])

        cap_body, _ = self.daemon.sends[1]
        self.assertEqual(cap_body["text"], "三张合集")
        self.assertEqual(cap_body["quote"], {"messageId": "wx-orig-50", "serverId": "5001"})

        # Every TG message in the album is mapped individually to its own WeChat message & echo-tracked
        self.assertEqual(self.b.store.wx_for_tg(-1001, 101, side="user"), ("local-batch-1-0", "88100"))
        self.assertEqual(self.b.store.wx_for_tg(-1001, 102, side="user"), ("local-batch-1-1", "88101"))
        self.assertEqual(self.b.store.wx_for_tg(-1001, 103, side="user"), ("local-batch-1-2", "88102"))
        self.assertTrue(self.b.store.claim_echo("wxid_alice", "88101", "local-batch-1-1"))

    async def test_tg_2_item_album_sends_media_batch_without_as_set(self):
        import asyncio

        await self.b.on_tg_message(_tg_media_event(-1001, 111, kind="photo", grouped_id=9002))
        await self.b.on_tg_message(_tg_media_event(-1001, 112, kind="photo", grouped_id=9002))
        await self._drain_bg()

        self.assertEqual(len(self.daemon.sends), 1)
        body, _ = self.daemon.sends[0]
        self.assertEqual(body["kind"], "media_batch")
        self.assertFalse(body["asSet"])
        self.assertEqual(len(body["items"]), 2)

    async def test_tg_album_flushes_before_following_text_message(self):
        from tests.fakes import tg_event

        await self.b.on_tg_message(_tg_media_event(-1001, 121, kind="photo", grouped_id=9003))
        await self.b.on_tg_message(_tg_media_event(-1001, 122, kind="photo", grouped_id=9003))
        await self.b.on_tg_message(tg_event(-1001, 123, "紧跟着的文字"))

        self.assertEqual(len(self.daemon.sends), 2)
        self.assertEqual(self.daemon.sends[0][0]["kind"], "media_batch")
        self.assertEqual(self.daemon.sends[1][0]["text"], "紧跟着的文字")

    async def test_tg_document_album_falls_back_to_individual_file_sends(self):
        import asyncio

        await self.b.on_tg_message(_tg_media_event(-1001, 131, kind="file", filename="a.pdf", grouped_id=9004))
        await self.b.on_tg_message(_tg_media_event(-1001, 132, kind="file", filename="b.pdf", grouped_id=9004))
        await self._drain_bg()

        self.assertEqual(len(self.daemon.sends), 2)
        self.assertEqual([b["kind"] for b, _ in self.daemon.sends], ["file", "file"])

    async def test_tg_album_old_daemon_fallback_and_caches_unsupported(self):
        import asyncio

        self.daemon.media_batch_error = (400, "invalid_request")
        await self.b.on_tg_message(_tg_media_event(-1001, 141, kind="photo", grouped_id=9005))
        await self.b.on_tg_message(_tg_media_event(-1001, 142, kind="photo", grouped_id=9005))
        await self._drain_bg()

        # Fallback sent 2 individual image sends and cached unsupported=False
        self.assertEqual([b["kind"] for b, _ in self.daemon.sends], ["image", "image"])
        self.assertFalse(self.b._wx_media_batch_supported)

        # Second album goes straight to individual sends without hitting media_batch again
        self.daemon.media_batch_error = (500, "should_not_be_called")
        await self.b.on_tg_message(_tg_media_event(-1001, 143, kind="photo", grouped_id=9006))
        await self.b.on_tg_message(_tg_media_event(-1001, 144, kind="photo", grouped_id=9006))
        await self._drain_bg()
        self.assertEqual([b["kind"] for b, _ in self.daemon.sends], ["image", "image", "image", "image"])

    async def test_tg_album_partial_failure_shows_retry_button_and_retries_in_place(self):
        import asyncio

        self.daemon.media_batch_override = {
            "state": "partial",
            "result": {
                "messageIds": ["local-p-0"],
                "mediaGroup": {"id": "grp-partial", "count": 3},
                "items": [
                    {"index": 0, "kind": "image", "sourceId": "src1", "jobId": "j0",
                     "state": "accepted", "serverMessageId": "710", "messageId": "local-p-0",
                     "reason": None, "retryable": False},
                    {"index": 1, "kind": "image", "sourceId": "src2", "jobId": "j1",
                     "state": "failed", "serverMessageId": None, "messageId": None,
                     "reason": "cdn_download_failed", "retryable": True},
                    {"index": 2, "kind": "image", "sourceId": "src3", "jobId": "j2",
                     "state": "needs_review", "serverMessageId": None, "messageId": None,
                     "reason": "send_timeout", "retryable": False},
                ],
            },
        }
        for mid in (151, 152, 153):
            await self.b.on_tg_message(_tg_media_event(-1001, mid, kind="photo", grouped_id=9007))
        await self._drain_bg()

        # Item 0 mapped, items 1 & 2 not yet mapped
        self.assertEqual(self.b.store.wx_for_tg(-1001, 151, side="user"), ("local-p-0", "710"))
        self.assertIsNone(self.b.store.wx_for_tg(-1001, 152, side="user"))

        # Summary card sent with retry button for the 1 retryable item + needs_review warning
        self.assertTrue(self.bot.sent)
        card = self.bot.sent[-1]
        self.assertIn("成功 1 项", card.text)
        self.assertIn("失败 1 项", card.text)
        self.assertIn("手机", card.text)
        buttons = card.kwargs.get("buttons")
        self.assertIsNotNone(buttons)
        btn = buttons[0][0]
        self.assertIn("重试失败项", btn.text)
        self.assertIn("1", btn.text)

        # Non-owner click rejected
        cb_data = btn.type.data if hasattr(btn, "type") and hasattr(btn.type, "data") else (
            btn.button.data if hasattr(btn, "button") else btn.data
        )
        bad_cb = _FakeCallbackEvent(-1001, card.id, cb_data, sender_id=9999)
        await self.b.on_bot_callback(bad_cb)
        self.assertEqual(len(self.daemon.media_batch_retries), 0)
        self.assertTrue(bad_cb.answers and bad_cb.answers[0][1])

        # Owner click retries via POST /media-jobs/{id}/retry and updates mapping + card
        ok_cb = _FakeCallbackEvent(-1001, card.id, cb_data, sender_id=4242)
        await self.b.on_bot_callback(ok_cb)
        self.assertEqual(len(self.daemon.media_batch_retries), 1)
        self.assertEqual(self.b.store.wx_for_tg(-1001, 152, side="user"), ("local-retry-batchjob1-1", "89101"))
        self.assertTrue(ok_cb.edits)
        final_text, final_kw = ok_cb.edits[-1]
        self.assertIn("成功 2 项", final_text)
        self.assertIn("手机", final_text)
        self.assertIsNone(final_kw.get("buttons"))

    # ------------------------------------------------------------------
    # Direction B: WeChat -> Telegram (mediaGroup)
    # ------------------------------------------------------------------
    async def test_wx_3_item_mixed_media_group_merges_into_one_album_sorted_by_server_id(self):
        import asyncio

        # Out-of-order SSE delivery: serverId 202, 201, 203
        self.daemon.add_message(
            "m2", "12345@chatroom", "", type_=43, sender="wxid_bob", server="202",
            mediaGroup={"id": "wxgrp-1", "count": 3, "type": 1},
        )
        self.daemon.add_message(
            "m1", "12345@chatroom", "", type_=3, sender="wxid_bob", server="201",
            mediaGroup={"id": "wxgrp-1", "count": 3, "type": 1},
        )
        self.daemon.add_message(
            "m3", "12345@chatroom", "", type_=3, sender="wxid_bob", server="203",
            mediaGroup={"id": "wxgrp-1", "count": 3, "type": 1},
        )
        self.daemon.media["m1"] = [{"id": "a1", "kind": "image", "variant": "original", "state": "available", "sizeBytes": 100}]
        self.daemon.media["m2"] = [{"id": "a2", "kind": "video", "variant": "normal", "state": "available", "sizeBytes": 200}]
        self.daemon.media["m3"] = [{"id": "a3", "kind": "image", "variant": "original", "state": "available", "sizeBytes": 100}]
        self.daemon.media_bytes["a1"] = (_png(64, 64, (200, 0, 0)), "image/png")
        self.daemon.media_bytes["a2"] = (b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom", "video/mp4")
        self.daemon.media_bytes["a3"] = (_png(64, 64, (0, 0, 200)), "image/png")

        await self.b.on_wx_message("m2", "live")
        await self.b.on_wx_message("m1", "live")
        await self.b.on_wx_message("m3", "live")
        await self._drain_bg()

        # Delivered as ONE 3-item album in numeric serverId order: m1 (photo), m2 (video), m3 (photo)
        self.assertEqual(len(self.bot.sent), 3)
        self.assertEqual([s.kwargs.get("_album_len") for s in self.bot.sent], [3, 3, 3])
        self.assertIn("Bob", self.bot.sent[0].kwargs.get("caption") or "")
        self.assertEqual(self.bot.sent[1].kwargs.get("caption") or "", "")
        self.assertEqual(self.bot.sent[2].kwargs.get("caption") or "", "")

        # Each Telegram message ID maps individually to its WeChat message in sorted order (m1, m2, m3)
        self.assertEqual(self.b.store.tg_for_wx("12345@chatroom", "m1", "201"), (-1002, self.bot.sent[0].id))
        self.assertEqual(self.b.store.tg_for_wx("12345@chatroom", "m2", "202"), (-1002, self.bot.sent[1].id))
        self.assertEqual(self.b.store.tg_for_wx("12345@chatroom", "m3", "203"), (-1002, self.bot.sent[2].id))

    async def test_wx_12_item_media_group_splits_into_10_plus_2_albums(self):
        import asyncio

        for i in range(12):
            mid = f"mg12-{i}"
            aid = f"a12-{i}"
            self.daemon.add_message(
                mid, "wxid_alice", "", type_=3, sender="wxid_alice", server=str(300 + i),
                mediaGroup={"id": "wxgrp-12", "count": 12, "type": 1},
            )
            self.daemon.media[mid] = [{"id": aid, "kind": "image", "variant": "original", "state": "available", "sizeBytes": 100}]
            self.daemon.media_bytes[aid] = (_png(32, 32, (i * 20, 40, 80)), "image/png")
            await self.b.on_wx_message(mid, "live")
        await self._drain_bg()

        self.assertEqual(len(self.bot.sent), 12)
        self.assertEqual([s.kwargs.get("_album_len") for s in self.bot.sent[:10]], [10] * 10)
        self.assertEqual([s.kwargs.get("_album_len") for s in self.bot.sent[10:]], [2, 2])
        for i in range(12):
            self.assertEqual(self.b.store.tg_for_wx("wxid_alice", f"mg12-{i}", str(300 + i)), (-1001, self.bot.sent[i].id))

    async def test_wx_incomplete_media_group_flushes_on_idle_timeout_and_non_group_order(self):
        import asyncio

        for i in range(2):
            mid = f"mgi-{i}"
            aid = f"ai-{i}"
            self.daemon.add_message(
                mid, "wxid_alice", "", type_=3, sender="wxid_alice", server=str(400 + i),
                mediaGroup={"id": "wxgrp-inc", "count": 4, "type": 1},
            )
            self.daemon.media[mid] = [{"id": aid, "kind": "image", "variant": "original", "state": "available", "sizeBytes": 100}]
            self.daemon.media_bytes[aid] = (_png(32, 32, (10, 200, i * 50)), "image/png")
            await self.b.on_wx_message(mid, "live")

        # Text message arrives before idle timeout: must flush the 2 buffered photos first!
        self.daemon.add_message("mgi-txt", "wxid_alice", "后发文字", type_=1, sender="wxid_alice", server="402")
        await self.b.on_wx_message("mgi-txt", "live")
        await self._drain_bg()

        self.assertEqual(len(self.bot.sent), 3)
        self.assertEqual([s.kwargs.get("_album_len") for s in self.bot.sent[:2]], [2, 2])
        self.assertIn("后发文字", self.bot.sent[2].text)

    async def test_wx_media_group_partial_download_failure_sends_valid_album_plus_notice(self):
        import asyncio

        for i in range(3):
            mid = f"mgf-{i}"
            self.daemon.add_message(
                mid, "wxid_alice", "", type_=3, sender="wxid_alice", server=str(500 + i),
                mediaGroup={"id": "wxgrp-fail", "count": 3, "type": 1},
            )
            if i == 1:
                self.daemon.media_errors[mid] = "media_expired"
            else:
                aid = f"af-{i}"
                self.daemon.media[mid] = [{"id": aid, "kind": "image", "variant": "original", "state": "available", "sizeBytes": 100}]
                self.daemon.media_bytes[aid] = (_png(32, 32, (50, 50, i * 80)), "image/png")
            await self.b.on_wx_message(mid, "live")
        await self._drain_bg()

        # 2 valid items sent as album + 1 failure notice message
        self.assertEqual(len(self.bot.sent), 3)
        self.assertEqual([s.kwargs.get("_album_len") for s in self.bot.sent[:2]], [2, 2])
        self.assertIn("无法获取", self.bot.sent[2].text)
        self.assertIn("已过期", self.bot.sent[2].text)

    async def test_wx_media_group_album_rpc_error_falls_back_to_individual_forwards(self):
        import asyncio
        from telethon import errors

        self.bot.album_send_errors.append(errors.BadRequestError(request=None, message="PHOTO_INVALID_DIMENSIONS"))
        for i in range(2):
            mid = f"mgfb-{i}"
            aid = f"afb-{i}"
            self.daemon.add_message(
                mid, "wxid_alice", "", type_=3, sender="wxid_alice", server=str(600 + i),
                mediaGroup={"id": "wxgrp-fb", "count": 2, "type": 1},
            )
            self.daemon.media[mid] = [{"id": aid, "kind": "image", "variant": "original", "state": "available", "sizeBytes": 100}]
            self.daemon.media_bytes[aid] = (_png(32, 32, (120, 60, i * 80)), "image/png")
            await self.b.on_wx_message(mid, "live")
        await self._drain_bg()

        # Fallback attempted album send (consuming album_send_errors) then forwarded each item individually
        self.assertEqual(self.bot.album_send_errors, [])
        self.assertEqual(len(self.bot.sent), 2)
        self.assertIsNone(self.bot.sent[0].kwargs.get("_album_len"))
        self.assertEqual(self.b.store.tg_for_wx("wxid_alice", "mgfb-0", "600"), (-1001, self.bot.sent[0].id))
        self.assertEqual(self.b.store.tg_for_wx("wxid_alice", "mgfb-1", "601"), (-1001, self.bot.sent[1].id))

    async def test_wx_recall_flushes_buffered_media_group_and_targets_exact_member(self):
        import asyncio

        for i in range(2):
            mid = f"mgrc-{i}"
            aid = f"arc-{i}"
            self.daemon.add_message(
                mid, "wxid_alice", "", type_=3, sender="wxid_alice", server=str(700 + i),
                mediaGroup={"id": "wxgrp-rc", "count": 4, "type": 1},
            )
            self.daemon.media[mid] = [{"id": aid, "kind": "image", "variant": "original", "state": "available", "sizeBytes": 100}]
            self.daemon.media_bytes[aid] = (_png(32, 32, (20, 120, i * 60)), "image/png")
            await self.b.on_wx_message(mid, "live")

        # Recall arrives before idle timeout flushes the incomplete group
        await self.b.on_wx_recall({"threadId": "wxid_alice", "messageId": "mgrc-1", "serverId": "701"})
        await self._drain_bg()

        # Group flushed (2 album items) + recall notice replied specifically to the 2nd photo!
        self.assertEqual(len(self.bot.sent), 3)
        self.assertEqual([s.kwargs.get("_album_len") for s in self.bot.sent[:2]], [2, 2])
        recall_msg = self.bot.sent[2]
        self.assertIn("撤回", recall_msg.text)
        self.assertEqual(recall_msg.kwargs.get("reply_to"), self.bot.sent[1].id)

    async def test_tg_album_pure_retryable_partial_succeeds_cleanly_on_retry(self):
        import asyncio

        self.daemon.media_batch_override = {
            "state": "partial",
            "result": {
                "messageIds": ["local-r-0", "local-r-2"],
                "mediaGroup": {"id": "grp-r", "count": 3},
                "items": [
                    {"index": 0, "kind": "image", "sourceId": "src1", "jobId": "j0",
                     "state": "accepted", "serverMessageId": "720", "messageId": "local-r-0",
                     "reason": None, "retryable": False},
                    {"index": 1, "kind": "image", "sourceId": "src2", "jobId": "j1",
                     "state": "failed", "serverMessageId": None, "messageId": None,
                     "reason": "cdn_download_failed", "retryable": True},
                    {"index": 2, "kind": "image", "sourceId": "src3", "jobId": "j2",
                     "state": "accepted", "serverMessageId": "722", "messageId": "local-r-2",
                     "reason": None, "retryable": False},
                ],
            },
        }
        for mid in (201, 202, 203):
            await self.b.on_tg_message(_tg_media_event(-1001, mid, kind="photo", grouped_id=9099))
        await self._drain_bg()

        card = self.bot.sent[-1]
        btn = card.kwargs["buttons"][0][0]
        cb_data = btn.type.data if hasattr(btn, "type") and hasattr(btn.type, "data") else btn.data
        ok_cb = _FakeCallbackEvent(-1001, card.id, cb_data, sender_id=4242)
        await self.b.on_bot_callback(ok_cb)
        final_text, final_kw = ok_cb.edits[-1]
        self.assertIn("全部发送成功", final_text)
        self.assertIn("共 3 项", final_text)
        self.assertIsNone(final_kw.get("buttons"))


if __name__ == "__main__":
    unittest.main()
