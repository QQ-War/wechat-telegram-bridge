"""WeChat Moments Mini App entry commands, hiding without WEB_APP_URL, and Mini App server (agent-wechat >= 4.1.0)."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

import aiohttp
import httpx
from telethon import types

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.moments import _format_location
from bridge.webapp import WebApp
from tests.fakes import AVATAR, FakeBot, FakeDaemon, FakeUser, _AiohttpDrainResetProbe, forum_event, tg_event

BOB = "wxid_bob"
ALICE = "wxid_alice"
ALICE2 = "wxid_alice2"
DUP1 = "wxid_dup1"
DUP2 = "wxid_dup2"
ROOM = "room@chatroom"


def _btn_url(btn) -> str | None:
    return getattr(btn, "url", None) or getattr(getattr(btn, "type", None), "url", None)


class MomentsDaemon(FakeDaemon):
    def __init__(self):
        super().__init__()
        self.posts: list[dict] = []
        self.posts_by_id: dict[str, dict] = {}
        self.album_notices: dict[str, str] = {}
        self.media_blobs: dict[tuple[str, int], tuple[bytes, str]] = {}
        self.thumb_missing: set[tuple[str, int]] = set()
        self.calls: list[tuple[str, str, dict]] = []
        self.http_error: tuple[int, str] | None = None
        self.media_error: tuple[int, str] | None = None
        self.notices: list[dict] = []
        self.notices_read_override: dict | None = None
        self.feed_indicator: dict | None = None
        self.moments_status_error: tuple[int, str] | None = None
        self.moments_read_error: tuple[int, str] | None = None
        self.native_range: bool = True
        self.media_etag: dict[tuple[str, int], str] = {}
        self.moment_ops: dict[str, dict] = {}
        self.comment_op_override: dict | None = None
        self.post_op_override: dict | None = None
        self.labels: list[dict] = []
        self._next_cid = 100
        self._next_pid = 20000000000000
        self._next_up = 0

    def add_post(
        self,
        pid: str,
        author: str,
        *,
        author_name: str | None = None,
        text: str = "",
        kind: str = "text",
        created_at: int | None = None,
        media: list[dict] | None = None,
        share: dict | None = None,
        location: dict | None = None,
        likes: list[dict] | None = None,
        comments: list[dict] | None = None,
        liked_by_me: bool = False,
        pinned: bool = False,
    ) -> dict:
        post = {
            "id": pid,
            "author": author,
            "authorName": author_name,
            "createdAt": int(time.time()) - 600 if created_at is None else created_at,
            "text": text,
            "kind": kind,
            "media": media or [],
            "share": share,
            "location": location,
            "likes": likes or [],
            "comments": comments or [],
            "likedByMe": liked_by_me,
            "pinned": pinned,
        }
        self.posts.append(post)
        self.posts_by_id[pid] = post
        return post

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/")
        rest = path.split("/")[2:]
        if not rest:
            return super().handler(request)
        m = request.method
        params = dict(request.url.params)

        if rest == ["moments"] and m == "GET":
            self.calls.append((m, "moments", params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            items = list(self.posts)
            author = params.get("author")
            if author:
                items = [p for p in items if p["author"] == author]
            if params.get("pinned") == "true":
                if not author:
                    return httpx.Response(400, json={"error": {"code": "invalid_moments_request"}})
                items = [p for p in items if p.get("pinned") is True]
            before = params.get("before")
            if before:
                ids = [p["id"] for p in items]
                items = items[ids.index(before) + 1:] if before in ids else []
            limit = int(params.get("limit") or 20)
            page = items[:limit]
            nxt = page[-1]["id"] if len(items) > limit and page else None
            notice = self.album_notices.get(author) if (author and nxt is None) else None
            return httpx.Response(200, json={"items": page, "next": nxt, "notice": notice})

        if rest == ["moments"] and m == "POST":
            body = json.loads(request.content) if request.content else {}
            self.calls.append((m, "moments", {**body, "_key": request.headers.get("idempotency-key")}))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            if self.post_op_override is not None:
                op = dict(self.post_op_override)
                self.moment_ops[op["id"]] = op
                return httpx.Response(202, json={"id": op["id"], "kind": "moment_post", "state": "queued"})
            self._next_pid += 1
            new_pid = str(self._next_pid)
            content = body.get("content") or {}
            ckind = content.get("kind") or "text"
            media_items = []
            share_obj = None
            if ckind == "images":
                for i, _ in enumerate(content.get("sources") or []):
                    media_items.append({"index": i, "kind": "image", "width": 800, "height": 600, "durationSeconds": None})
            elif ckind == "video":
                media_items.append({"index": 0, "kind": "video", "width": 720, "height": 1280, "durationSeconds": 8.0})
            elif ckind in ("link", "article"):
                share_obj = {
                    "kind": ckind,
                    "title": content.get("title") or "",
                    "url": content.get("url") or "",
                    "source": content.get("accountName") or "",
                }
                if content.get("cover"):
                    media_items.append({"index": 0, "kind": "image", "full": False, "width": 200, "height": 200, "durationSeconds": None})
            post = {
                "id": new_pid,
                "author": "wxid_me",
                "authorName": "我",
                "createdAt": int(time.time()),
                "text": content.get("text") or "",
                "kind": "share" if ckind in ("link", "article") else ckind,
                "media": media_items,
                "share": share_obj,
                "location": None,
                "likes": [],
                "comments": [],
                "likedByMe": False,
                "deleted": False,
            }
            self.posts.insert(0, post)
            self.posts_by_id[new_pid] = post
            op_id = f"mpost_{new_pid}"
            self.moment_ops[op_id] = {
                "id": op_id, "kind": "moment_post", "state": "succeeded",
                "result": {"phase": "done", "momentId": new_pid, "uploaded": len(media_items),
                           "media": len(media_items), "remoteOutcome": "accepted", "code": None},
            }
            return httpx.Response(202, json={"id": op_id, "kind": "moment_post", "state": "queued"})

        if len(rest) == 2 and rest[0] == "moments" and m == "PATCH":
            pid = rest[1]
            assert request.headers.get("idempotency-key") is None, "PATCH moment must not send Idempotency-Key"
            body = json.loads(request.content) if request.content else {}
            self.calls.append((m, f"moments/{pid}", body))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            unknown = set(body) - {"pinned"}
            if unknown or not isinstance(body.get("pinned"), bool):
                return httpx.Response(400, json={"error": {"code": "invalid_moments_request"}})
            post = self.posts_by_id.get(pid)
            if post is None:
                return httpx.Response(404, json={"error": {"code": "moment_not_found"}})
            if post.get("author") != "wxid_me":
                return httpx.Response(403, json={"error": {"code": "moment_not_own"}})
            post["pinned"] = body["pinned"]
            return httpx.Response(200, json=dict(post))

        if len(rest) == 2 and rest[0] == "moments" and m == "DELETE":
            pid = rest[1]
            assert request.headers.get("idempotency-key") is None, "DELETE moment must not send Idempotency-Key"
            self.calls.append((m, f"moments/{pid}", {}))
            post = self.posts_by_id.get(pid)
            if post is None:
                return httpx.Response(404, json={"error": {"code": "moment_not_found"}})
            if post.get("author") != "wxid_me":
                return httpx.Response(403, json={"error": {"code": "moment_not_own"}})
            post["deleted"] = True
            self.posts = [p for p in self.posts if p["id"] != pid]
            return httpx.Response(200, json={"id": pid, "profileError": None})

        if rest == ["contact-labels"] and m == "GET":
            return httpx.Response(200, json={"items": list(self.labels)})

        if rest == ["uploads"] and m == "POST":
            self._next_up += 1
            uid = f"up_{self._next_up}"
            self.uploads.append((request.headers.get("content-type", ""), request.content))
            return httpx.Response(200, json={"id": uid})

        if rest == ["moments", "status"] and m == "GET":
            self.calls.append((m, "moments/status", params))
            if self.moments_status_error:
                st, code = self.moments_status_error
                return httpx.Response(st, json={"error": {"code": code}})
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            unread_cnt = sum(1 for n in self.notices if n.get("unread"))
            return httpx.Response(
                200,
                json={
                    "feed": dict(self.feed_indicator) if self.feed_indicator is not None else None,
                    "unreadNoticeCount": unread_cnt,
                },
            )

        if rest == ["moments", "read"] and m == "POST":
            assert request.headers.get("idempotency-key") is None, "POST moments/read must not send Idempotency-Key"
            body = json.loads(request.content) if request.content else {}
            self.calls.append((m, "moments/read", body))
            if self.moments_read_error:
                st, code = self.moments_read_error
                return httpx.Response(st, json={"error": {"code": code}})
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            unknown = set(body) - {"upTo"}
            up_to = body.get("upTo")
            if unknown or (up_to is not None and (not isinstance(up_to, int) or isinstance(up_to, bool) or up_to <= 0 or up_to > 0x7FFF_FFFE)):
                return httpx.Response(400, json={"error": {"code": "invalid_moments_request"}})
            if self.feed_indicator is None:
                return httpx.Response(200, json={"cleared": False, "upTo": None, "remoteSync": "not_needed"})
            created_at = int(self.feed_indicator.get("createdAt") or 0)
            target_ts = min(up_to, created_at) if up_to is not None else created_at
            prev_read = self.feed_indicator.get("lastReadAt")
            new_read = max(int(prev_read or 0), target_ts)
            was_unread = bool(self.feed_indicator.get("hasUnread"))
            self.feed_indicator["lastReadAt"] = new_read
            if new_read >= created_at:
                self.feed_indicator["hasUnread"] = False
            cleared = was_unread and not self.feed_indicator["hasUnread"]
            return httpx.Response(
                200,
                json={"cleared": cleared, "upTo": new_read, "remoteSync": "not_supported"},
            )

        if len(rest) == 2 and rest[0] == "moments" and m == "GET":
            pid = rest[1]
            self.calls.append((m, f"moments/{pid}", params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            post = self.posts_by_id.get(pid)
            if post is None:
                return httpx.Response(404, json={"error": {"code": "moment_not_found"}})
            return httpx.Response(200, json=post)

        if len(rest) == 3 and rest[0] == "moments" and rest[2] == "like" and m in ("PUT", "DELETE"):
            pid = rest[1]
            self.calls.append((m, f"moments/{pid}/like", {}))
            post = self.posts_by_id.get(pid)
            if post is None:
                return httpx.Response(404, json={"error": {"code": "moment_not_found"}})
            if m == "PUT":
                if not any(lk.get("user") == "wxid_me" for lk in post["likes"]):
                    post["likes"].append({"user": "wxid_me", "name": "我", "at": int(time.time())})
                post["likedByMe"] = True
            else:
                post["likes"] = [lk for lk in post["likes"] if lk.get("user") != "wxid_me"]
                post["likedByMe"] = False
            return httpx.Response(200, json=post)

        if len(rest) == 3 and rest[0] == "moments" and rest[2] == "comments" and m == "POST":
            pid = rest[1]
            body = json.loads(request.content) if request.content else {}
            self.calls.append((m, f"moments/{pid}/comments", {**body, "_key": request.headers.get("idempotency-key")}))
            post = self.posts_by_id.get(pid)
            if post is None:
                return httpx.Response(404, json={"error": {"code": "moment_not_found"}})
            if self.comment_op_override is not None:
                op = dict(self.comment_op_override)
                self.moment_ops[op["id"]] = op
                return httpx.Response(202, json={"id": op["id"], "kind": "moment_comment", "state": "queued"})
            self._next_cid += 1
            cid = str(self._next_cid)
            rt_id = body.get("replyTo")
            rt_obj = None
            if rt_id:
                target = next((c for c in post["comments"] if str(c.get("id")) == str(rt_id)), None)
                if target is None:
                    return httpx.Response(404, json={"error": {"code": "moment_comment_not_found"}})
                rt_obj = {"id": str(target["id"]), "user": target["user"]}
            post["comments"].append({
                "id": cid, "user": "wxid_me", "name": "我", "text": body["text"],
                "replyTo": rt_obj, "at": int(time.time()), "imageCount": 0, "stickers": [],
            })
            op_id = f"mcmop_{cid}"
            self.moment_ops[op_id] = {
                "id": op_id, "kind": "moment_comment", "state": "succeeded",
                "result": {"momentId": pid, "replyTo": rt_id, "commentId": cid, "comment": None,
                           "remoteOutcome": "accepted", "code": None},
            }
            return httpx.Response(202, json={"id": op_id, "kind": "moment_comment", "state": "queued"})

        if len(rest) == 4 and rest[0] == "moments" and rest[2] == "comments" and m == "DELETE":
            pid, cid = rest[1], rest[3]
            self.calls.append((m, f"moments/{pid}/comments/{cid}", {}))
            post = self.posts_by_id.get(pid)
            if post is None:
                return httpx.Response(404, json={"error": {"code": "moment_not_found"}})
            target = next((c for c in post["comments"] if str(c.get("id")) == cid), None)
            if target is None:
                return httpx.Response(404, json={"error": {"code": "moment_comment_not_found"}})
            if target.get("user") != "wxid_me":
                return httpx.Response(403, json={"error": {"code": "moment_comment_not_own"}})
            post["comments"] = [c for c in post["comments"] if str(c.get("id")) != cid]
            return httpx.Response(200, json=post)

        if rest == ["moment-notices"] and m == "GET":
            self.calls.append((m, "moment-notices", params))
            items = list(self.notices)
            if params.get("unread") == "true":
                items = [n for n in items if n.get("unread")]
            before = params.get("before")
            if before:
                ids = [str(n["id"]) for n in items]
                items = items[ids.index(before) + 1:] if before in ids else []
            limit = int(params.get("limit") or 20)
            page = items[:limit]
            nxt = str(page[-1]["id"]) if len(items) > limit and page else None
            return httpx.Response(200, json={"items": page, "next": nxt})

        if rest == ["moment-notices", "read"] and m == "POST":
            assert request.headers.get("idempotency-key") is None, "POST moment-notices/read must not send Idempotency-Key"
            self.calls.append((m, "moment-notices/read", {}))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            if self.notices_read_override is not None:
                return httpx.Response(200, json=dict(self.notices_read_override))
            updated = 0
            up_to = 0
            for n in self.notices:
                at_val = int(n.get("at") or 0)
                if at_val > up_to:
                    up_to = at_val
                if n.get("unread"):
                    n["unread"] = False
                    updated += 1
            return httpx.Response(
                200,
                json={
                    "updated": updated,
                    "upTo": up_to or None,
                    "remoteSync": "accepted" if up_to else "not_needed",
                    "serviceCode": 0 if up_to else None,
                },
            )

        if len(rest) == 2 and rest[0] == "operations" and rest[1] in self.moment_ops and m == "GET":
            return httpx.Response(200, json=self.moment_ops[rest[1]])

        if len(rest) == 5 and rest[0] == "moments" and rest[2] == "media" and rest[4] == "content" and m in ("GET", "HEAD"):
            pid, idx = rest[1], int(rest[3])
            self.calls.append((m, f"moments/{pid}/media/{idx}/content", params))
            if self.media_error:
                st, code = self.media_error
                return httpx.Response(st, json={"error": {"code": code}})
            post = self.posts_by_id.get(pid)
            if post is not None and post.get("deleted"):
                return httpx.Response(404, json={"error": {"code": "moment_media_unavailable"}})
            if post is not None and params.get("variant") != "thumb":
                m_item = next(
                    (it for pos, it in enumerate(post.get("media") or []) if int(it.get("index", pos)) == idx),
                    None,
                )
                if m_item is not None and m_item.get("full") is False:
                    return httpx.Response(404, json={"error": {"code": "moment_media_full_not_offered"}})
            if params.get("variant") == "thumb" and (pid, idx) in self.thumb_missing:
                return httpx.Response(404, json={"error": {"code": "moment_media_unavailable"}})
            blob = self.media_blobs.get((pid, idx))
            if blob is None:
                return httpx.Response(404, json={"error": {"code": "moment_media_unavailable"}})
            raw_bytes, ct = blob
            if self.native_range:
                from bridge.webapp.media import _parse_single_range

                etag = self.media_etag.get((pid, idx)) or f'"{hashlib.sha256(raw_bytes).hexdigest()[:16]}"'
                hdrs = {
                    "content-type": ct,
                    "accept-ranges": "bytes",
                    "etag": etag,
                }
                range_hdr = request.headers.get("range")
                if_range = request.headers.get("if-range")
                inm = request.headers.get("if-none-match")
                if not range_hdr and inm and (inm.strip() == etag or inm.strip() == "*"):
                    return httpx.Response(304, headers={"accept-ranges": "bytes", "etag": etag})
                if range_hdr and (not if_range or if_range.strip() == etag):
                    total = len(raw_bytes)
                    rng = _parse_single_range(range_hdr, total)
                    if rng == "invalid":
                        return httpx.Response(
                            416,
                            headers={"accept-ranges": "bytes", "content-range": f"bytes */{total}", "etag": etag},
                        )
                    if rng is not None:
                        s_i, e_i = rng
                        piece = raw_bytes[s_i:e_i + 1]
                        hdrs["content-range"] = f"bytes {s_i}-{e_i}/{total}"
                        hdrs["content-length"] = str(len(piece))
                        return httpx.Response(206, content=b"" if m == "HEAD" else piece, headers=hdrs)
                hdrs["content-length"] = str(len(raw_bytes))
                return httpx.Response(200, content=b"" if m == "HEAD" else raw_bytes, headers=hdrs)
            return httpx.Response(
                200,
                content=b"" if m == "HEAD" else raw_bytes,
                headers={"content-type": ct, "content-length": str(len(raw_bytes))},
            )

        if rest == ["contacts"] and m == "GET":
            q = (params.get("search") or "").strip().lower()
            items = [
                c for c in self.contacts.values()
                if not q or q in " ".join(str(c.get(k) or "") for k in ("id", "displayName", "nickname", "remark")).lower()
            ]
            return httpx.Response(200, json={"items": items})

        return super().handler(request)


class MomentsHiddenWithoutWebAppTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="y"),
            BridgeConfig(create_interval_seconds=0, sync_avatar=False),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = MomentsDaemon()
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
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
        self.daemon.self_wxid = "wxid_me"
        await self.b.wx.resolve_account()

        self.daemon.add_thread(BOB, "小王", kind="direct")
        self.daemon.add_contact(
            BOB, "小王", nickname="Wang", remark="小王", relation="friend",
            privacy={"chatsOnly": False, "hideMyPosts": False, "hideTheirPosts": False},
            privacyVersion="v1",
        )
        self.b.store.link(BOB, -600, "小王")
        self.msg_id = 80

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def private(self, text: str) -> tuple[str, dict]:
        box: list[tuple[str, dict]] = []

        async def reply(msg, **kw):
            box.append((msg, kw))

        await self.b.on_bot_command(SimpleNamespace(sender_id=999, raw_text=text, reply=reply))
        return box[-1]

    async def test_moments_hidden_from_menus_help_and_contact_card_without_web_app(self):
        await self.b.sync_bot_commands()
        scopes = {s: [c for c, _ in cmds] for s, cmds in self.b.bot.commands}
        self.assertNotIn("moments", scopes[types.BotCommandScopeDefault])
        self.assertNotIn("moments", scopes[types.BotCommandScopeUsers])
        self.assertNotIn("moments", scopes[types.BotCommandScopeChats])

        help_txt, _ = await self.private("/help")
        self.assertNotIn("/moments", help_txt)

        await self.b.on_tg_message(tg_event(-600, 81, "/help"))
        self.assertNotIn("/moments", self.b.bot.sent[-1].text)

        # /contact card hides the Moments button when WEB_APP_URL is unset
        await self.b.on_tg_message(tg_event(-600, 82, "/contact"))
        card = self.b.bot.sent[-1]
        labels = [b.text for row in card.kwargs["buttons"] for b in row]
        self.assertNotIn("📸 朋友圈", labels)

        # Manual /moments or /pyq tells user WEB_APP_URL is required (and never fetches feed)
        txt, kw = await self.private("/moments")
        self.assertIn("WEB_APP_URL", txt)
        self.assertNotIn("buttons", kw)

        await self.b.on_tg_message(tg_event(-600, 83, "/pyq"))
        self.assertIn("WEB_APP_URL", self.b.bot.sent[-1].text)
        self.assertEqual(self.daemon.calls, [])

    async def test_moments_hidden_in_topics_mode_and_unbound_topic(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        try:
            cfg = Config(
                WeChatConfig(token="secret-token"),
                TelegramConfig(api_id=1, api_hash="x", bot_token="y"),
                BridgeConfig(mode="topics", forum_chat=-1009000000001, create_interval_seconds=0, sync_avatar=False),
                Path(tmp.name) / "config.toml",
            )
            b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
            b.bot_me = SimpleNamespace(id=777, username="mybot")
            b.owner_id = 999
            b.tg_ready.set()
            await b.sync_bot_commands()
            scopes = {s: [c for c, _ in cmds] for s, cmds in b.bot.commands}
            self.assertNotIn("moments", scopes[types.BotCommandScopeUsers])
            self.assertNotIn("moments", scopes[types.BotCommandScopeChats])

            # Unbound topic ignores /moments silently instead of asking to /link
            sent_before = len(b.bot.sent)
            await b.on_forum_message(forum_event(-1009000000001, 10, "/moments", topic=42))
            self.assertEqual(len(b.bot.sent), sent_before)

            await b.on_forum_message(forum_event(-1009000000001, 11, "/help", topic=42))
            self.assertNotIn("/moments", b.bot.sent[-1].text)
            await b.close()
            b.store.db.close()
        finally:
            tmp.cleanup()

    def test_location_dedup(self):
        self.assertEqual(_format_location({"city": "上海", "name": "上海外滩", "address": "上海"}), "上海 · 上海外滩")
        self.assertEqual(
            _format_location({
                "city": "包头市",
                "name": "包头市 · 包头大剧院 · 包头国际会展中心附近",
                "address": "",
            }),
            "包头市 · 包头大剧院 · 包头国际会展中心附近",
        )
        self.assertEqual(
            _format_location({
                "city": "包头市",
                "name": "包头市·包头大剧院",
                "address": "包头国际会展中心附近",
            }),
            "包头市 · 包头大剧院 · 包头国际会展中心附近",
        )
        self.assertEqual(
            _format_location({
                "city": "包头市",
                "name": "包头大剧院",
                "address": "包头市·包头大剧院·包头国际会展中心附近",
            }),
            "包头市 · 包头大剧院 · 包头国际会展中心附近",
        )
        self.assertEqual(_format_location(None), "")

    async def test_v44_moment_notice_pushed_without_web_app_no_button(self):
        self.daemon.add_post(
            "10000000000099", "wxid_me", text="今天天气真好", kind="text",
        )
        sent_before = len(self.b.bot.sent)
        await self.b.handle_event({
            "cursor": "501", "kind": "moment_notice.committed",
            "data": {
                "id": "8101", "momentId": "10000000000099", "kind": "like",
                "from": BOB, "fromName": "Wang", "text": "",
                "commentId": None, "replyTo": None,
                "at": int(time.time()), "unread": True, "relatedToMe": True,
            },
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)
        m = self.b.bot.sent[-1]
        self.assertEqual(m.chat, 999)
        self.assertIn("朋友圈点赞", m.text)
        self.assertIn("<b>小王</b> 赞了你的朋友圈", m.text)
        self.assertIn("今天天气真好", m.text)
        self.assertNotIn("点击下方按钮在 Mini App 中打开", m.text)
        self.assertIsNone(m.kwargs.get("buttons"))


def _make_init_data(bot_token: str, user_id: int) -> str:
    pairs = {
        "auth_date": str(int(time.time())),
        "user": json.dumps({"id": user_id, "first_name": "Owner"}, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


class MomentsMiniAppTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.bot_token = "123456:TEST_BOT_TOKEN"
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token=self.bot_token),
            BridgeConfig(
                create_interval_seconds=0,
                sync_avatar=False,
                web_app_url="https://example.com/wxcall",
                web_app_listen="127.0.0.1:0",
                web_app_name="app",
            ),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = MomentsDaemon()
        self.daemon.avatar_refreshed.extend([BOB, "wxid_me"])
        self.b = Bridge(cfg, user_client=FakeUser(), bot_client=FakeBot())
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
        self.daemon.self_wxid = "wxid_me"
        await self.b.wx.resolve_account()

        self.daemon.add_thread(BOB, "小王", kind="direct")
        self.daemon.add_contact(
            BOB, "小王", nickname="Wang", remark="小王", relation="friend",
            privacy={"chatsOnly": False, "hideMyPosts": False, "hideTheirPosts": False},
            privacyVersion="v1",
        )
        self.daemon.add_contact(ALICE, "陈明", remark="陈明", relation="friend")
        self.daemon.add_contact(ALICE2, "陈小敏", remark="陈小敏", relation="friend")
        self.daemon.add_contact(DUP1, "张伟", remark="张伟", relation="friend")
        self.daemon.add_contact(DUP2, "张伟", remark="张伟", relation="friend")
        self.daemon.add_contact("wxid_me", "淡淡定定有钱剩", nickname="淡淡定定有钱剩", relation="friend")
        self.b.store.link(BOB, -600, "小王")

        self.daemon.add_thread(ROOM, "读书群", kind="group")
        self.b.store.link(ROOM, -602, "👥 读书群")

        self.daemon.add_post(
            "10000000000001", BOB,
            text="九宫格测试[呲牙]",
            kind="images",
            media=[{"index": 0, "kind": "image", "width": 800, "height": 600, "durationSeconds": None}],
            likes=[{"user": "wxid_me", "name": "Me", "at": 1700000100}],
            comments=[{"id": "1", "user": "wxid_me", "name": "Me", "text": "好看[玫瑰]", "replyTo": None,
                       "at": 1700000200, "imageCount": 0, "stickers": []}],
        )
        self.daemon.media_blobs[("10000000000001", 0)] = (b"\xff\xd8\xff\xe0FAKE_JPEG_DATA", "image/jpeg")

        self.daemon.add_post(
            "10000000000003", BOB,
            text="短视频",
            kind="video",
            media=[{"index": 0, "kind": "video", "width": 720, "height": 1280, "durationSeconds": 12.0}],
        )
        self.daemon.media_blobs[("10000000000003", 0)] = (b"0123456789ABCDEFVIDEO", "video/mp4")

        await self.b.web_app.start()
        self.base = f"http://127.0.0.1:{self.b.web_app.bound_port}/wxcall"
        self.http = aiohttp.ClientSession()

    async def asyncTearDown(self):
        await self.http.close()
        await self.b.web_app.stop()
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    async def private(self, text: str) -> tuple[str, dict]:
        box: list[tuple[str, dict]] = []

        async def reply(msg, **kw):
            box.append((msg, kw))

        await self.b.on_bot_command(SimpleNamespace(sender_id=999, raw_text=text, reply=reply))
        return box[-1]

    async def test_moments_commands_only_show_mini_app_buttons_and_register_menus(self):
        # Menus and /help include /moments when WEB_APP_URL is configured
        await self.b.sync_bot_commands()
        scopes = {s: [c for c, _ in cmds] for s, cmds in self.b.bot.commands}
        self.assertIn("moments", scopes[types.BotCommandScopeUsers])
        self.assertIn("moments", scopes[types.BotCommandScopeChats])

        help_txt, _ = await self.private("/help")
        self.assertIn("/moments", help_txt)

        # Bare /moments & /pyq: single "朋友圈" button, no text feed fetched
        for cmd in ("/moments", "/pyq"):
            txt, kw = await self.private(cmd)
            self.assertNotIn("九宫格测试", txt)
            self.assertEqual(len(kw["buttons"]), 1)
            self.assertEqual(len(kw["buttons"][0]), 1)
            btn = kw["buttons"][0][0]
            self.assertEqual(btn.text, "朋友圈")
            self.assertEqual(_btn_url(btn), "https://t.me/mybot/app?startapp=m_feed")
        self.assertEqual(self.daemon.calls, [])

        # /moments <friend>: single "<friend>的朋友圈" button with consistent prompt width
        bob_txt, bob_kw = await self.private("/moments 小王")
        self.assertEqual(bob_txt, txt)
        self.assertEqual(len(bob_kw["buttons"]), 1)
        self.assertEqual(len(bob_kw["buttons"][0]), 1)
        bob_btn = bob_kw["buttons"][0][0]
        self.assertEqual(bob_btn.text, "小王的朋友圈")
        self.assertEqual(_btn_url(bob_btn), f"https://t.me/mybot/app?startapp=m_a_{BOB}")

        # /moments <wxid>: direct Mini App button
        _, wxid_kw = await self.private(f"/moments {BOB}")
        self.assertEqual(wxid_kw["buttons"][0][0].text, "小王的朋友圈")
        self.assertEqual(_btn_url(wxid_kw["buttons"][0][0]), f"https://t.me/mybot/app?startapp=m_a_{BOB}")

        # /moments <ambiguous>: direct Mini App URL buttons for each match
        amb_txt, amb_kw = await self.private("/moments 陈")
        self.assertIn("找到 2 位", amb_txt)
        self.assertEqual([row[0].text for row in amb_kw["buttons"]], ["陈明的朋友圈", "陈小敏的朋友圈"])
        self.assertEqual(
            [_btn_url(row[0]) for row in amb_kw["buttons"]],
            [f"https://t.me/mybot/app?startapp=m_a_{ALICE}", f"https://t.me/mybot/app?startapp=m_a_{ALICE2}"],
        )

        # Duplicate display names include wxid disambiguation in button labels
        _, dup_kw = await self.private("/moments 张伟")
        self.assertEqual(
            [row[0].text for row in dup_kw["buttons"]],
            [f"张伟 ({DUP1})的朋友圈", f"张伟 ({DUP2})的朋友圈"],
        )

        # /moments me -> own album button
        _, me_kw = await self.private("/moments me")
        self.assertEqual(me_kw["buttons"][0][0].text, "我的朋友圈")
        self.assertEqual(_btn_url(me_kw["buttons"][0][0]), "https://t.me/mybot/app?startapp=m_a_wxid_me")

        # /moments <post_id> -> single post Mini App button
        _, post_kw = await self.private("/moments 10000000000001")
        self.assertEqual(post_kw["buttons"][0][0].text, "查看朋友圈动态")
        self.assertEqual(_btn_url(post_kw["buttons"][0][0]), "https://t.me/mybot/app?startapp=m_p_10000000000001")

        # /moments not found
        miss_txt, miss_kw = await self.private("/moments 不存在的好友")
        self.assertIn("没有找到匹配", miss_txt)
        self.assertNotIn("buttons", miss_kw)

        # Direct bridged chat /moments -> single friend Mini App button; group chat refused
        await self.b.on_tg_message(tg_event(-600, 11, "/moments"))
        direct_msg = self.b.bot.sent[-1]
        self.assertEqual(len(direct_msg.kwargs["buttons"]), 1)
        self.assertEqual(direct_msg.kwargs["buttons"][0][0].text, "小王的朋友圈")
        self.assertEqual(_btn_url(direct_msg.kwargs["buttons"][0][0]), f"https://t.me/mybot/app?startapp=m_a_{BOB}")

        await self.b.on_tg_message(tg_event(-602, 12, "/moments"))
        self.assertIn("微信群聊", self.b.bot.sent[-1].text)
        self.assertEqual(self.daemon.calls, [])

    async def test_moments_mini_app_links_auth_data_avatar_and_range_media(self):
        # 1) /moments and /contact attach Mini App URL buttons
        _, kw = await self.private("/moments")
        btn0 = kw["buttons"][0][0]
        self.assertEqual(btn0.text, "朋友圈")
        self.assertEqual(_btn_url(btn0), "https://t.me/mybot/app?startapp=m_feed")

        await self.b.on_tg_message(tg_event(-600, 10, "/contact"))
        contact_msg = self.b.bot.sent[-1]
        self.assertEqual(contact_msg.text, "点击下方按钮在 Mini App 中打开")
        ct_btn = contact_msg.kwargs["buttons"][0][0]
        self.assertEqual(ct_btn.text, "好友资料")
        self.assertEqual(_btn_url(ct_btn), f"https://t.me/mybot/app?startapp=c_u_{BOB}")
        # Contact Mini App payload exposes this friend's Moments Mini App link
        async with self.http.post(
            f"{self.base}/contact/u_{BOB}/data",
            json={"initData": _make_init_data(self.bot_token, 999)},
        ) as r:
            self.assertEqual(r.status, 200)
            ct_data = await r.json()
        self.assertEqual(ct_data["contact"]["momentsUrl"], f"https://t.me/mybot/app?startapp=m_a_{BOB}")
        self.assertEqual(
            ct_data["contact"]["momentsPageUrl"],
            f"/wxcall/?tgWebAppStartParam=m_a_{BOB}&back=1",
        )

        # 2) Shell page served via tgWebAppStartParam=m_feed & m_a_<wxid>
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=m_feed") as r:
            self.assertEqual(r.status, 200)
            html_page = await r.text()
            self.assertIn("朋友圈", html_page)
            self.assertIn('"eid": "feed"', html_page)
            self.assertNotIn('id="refreshBtn"', html_page)
            self.assertIn('id="ptrIndicator"', html_page)
            self.assertIn('id="navSentinel"', html_page)
            self.assertIn("web_app_setup_swipe_behavior", html_page)
            self.assertNotIn("backdrop-filter", html_page)
            self.assertIn("decoding = 'async'", html_page)
            self.assertNotIn('id="videoModal"', html_page)
            self.assertIn("startInlineVideo", html_page)
            self.assertIn("webkit-playsinline", html_page)
            self.assertNotIn("刷新动态", html_page)
            self.assertNotIn("查看相册", html_page)
            self.assertIn("onMomentLike", html_page)
            self.assertIn("onMomentComment", html_page)

        async with self.http.get(f"{self.base}/?tgWebAppStartParam=m_a_{BOB}") as r:
            self.assertEqual(r.status, 200)
            album_html = await r.text()
            self.assertIn(f'"initialAuthor": "{BOB}"', album_html)

        # 3) Missing or foreign initData rejected with 403
        async with self.http.post(f"{self.base}/moments/feed/data", json={}) as r:
            self.assertEqual(r.status, 403)
        async with self.http.post(
            f"{self.base}/moments/feed/data", json={"initData": _make_init_data(self.bot_token, 111)},
        ) as r:
            self.assertEqual(r.status, 403)

        # 4) Owner initData returns enriched posts, profile, emoji conversion, and ticket
        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": good_init}) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()
        self.assertEqual(data["mode"], "feed")
        self.assertEqual(data["profile"]["name"], "淡淡定定有钱剩")
        self.assertEqual(len(data["items"]), 2)
        p0 = data["items"][0]
        self.assertEqual(p0["authorName"], "小王")
        self.assertEqual(p0["text"], "九宫格测试😁")
        self.assertEqual(p0["comments"][0]["text"], "好看🌹")
        ticket = data["ticket"]

        # 5) Avatar proxy serves BOB's avatar and rejects unauthorized uid
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{p0['authorAvatarUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), AVATAR)
        async with self.http.get(f"{self.base}/moments/feed/avatar/wxid_stranger?ticket={ticket}") as r:
            self.assertEqual(r.status, 403)

        # 6) Media proxy serves full JPEG image and supports Range 206 for video streaming
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{p0['media'][0]['fullUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.content_type, "image/jpeg")
            self.assertEqual(await r.read(), b"\xff\xd8\xff\xe0FAKE_JPEG_DATA")

        vid_url = data["items"][1]["media"][0]["fullUrl"]
        async with self.http.get(
            f"http://127.0.0.1:{self.b.web_app.bound_port}{vid_url}",
            headers={"Range": "bytes=0-9"},
        ) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.headers["Content-Range"], "bytes 0-9/21")
            self.assertEqual(await r.read(), b"0123456789")

        # Video thumb falling back to video/mp4 extracts a JPEG poster frame when ffmpeg succeeds
        vid_thumb_url = data["items"][1]["media"][0]["thumbUrl"]
        with patch(
            "bridge.webapp.moments.stickers.extract_video_meta_and_thumb",
            return_value=(720, 1280, 12.0, b"\xff\xd8\xff\xe0POSTER"),
        ):
            async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{vid_thumb_url}") as r:
                self.assertEqual(r.status, 200)
                self.assertEqual(r.content_type, "image/jpeg")
                self.assertEqual(await r.read(), b"\xff\xd8\xff\xe0POSTER")

        # 7) Unauthorized post ID rejected with 403
        async with self.http.get(f"{self.base}/moments/feed/media/99999999999999/0?ticket={ticket}") as r:
            self.assertEqual(r.status, 403)

        # 8) Plain HTTPS signed URL mode when web_app_name is empty
        plain_wa = WebApp(self.b, "https://example.com/wxcall", "127.0.0.1:0", "")
        signed_url = plain_wa.moments_link()
        self.assertIn("https://example.com/wxcall/moments/feed?sig=", signed_url)
        sig = signed_url.split("sig=", 1)[1]
        self.b.web_app.app_name = ""
        async with self.http.post(f"{self.base}/moments/feed/data", json={"sig": sig}) as r:
            self.assertEqual(r.status, 200)

    async def test_v42_moments_like_comment_delete_notices_and_new_share_cards(self):
        from bridge.web import load_text

        # Add a music-share post (no URL, with subtitle/album/audioUrl) & a live-stream share post
        self.daemon.add_post(
            "10000000000009", ALICE,
            text="深夜听歌",
            kind="music",
            share={
                "kind": "music",
                "title": "晴天",
                "subtitle": "周杰伦",
                "album": "叶惠美",
                "source": "QQ音乐",
                "url": None,
                "audioUrl": "https://music.example/qingtian.mp3",
                "coverUrl": "https://music.example/cover.jpg",
                "appId": "wx_qqmusic",
                "itemId": None,
            },
            comments=[
                {"id": "55", "user": BOB, "name": "Wang", "text": "经典老歌", "replyTo": None,
                 "at": 1700000500, "imageCount": 0, "stickers": []},
            ],
        )
        self.daemon.notices = [
            {
                "id": "9002", "kind": "reply", "momentId": "10000000000009",
                "from": BOB, "fromName": "Wang", "text": "我也喜欢这首",
                "commentId": "55", "replyTo": {"id": "1", "user": "wxid_me"},
                "at": int(time.time()) - 120, "unread": True, "relatedToMe": True,
            },
            {
                "id": "9001", "kind": "like", "momentId": "10000000000001",
                "from": ALICE, "fromName": "Alice", "text": "",
                "commentId": None, "replyTo": None,
                "at": int(time.time()) - 3600, "unread": False, "relatedToMe": True,
            },
        ]

        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": good_init}) as r:
            self.assertEqual(r.status, 200)
            feed = await r.json()
        ticket = feed["ticket"]
        self.assertEqual(feed["unreadNotices"], 1)
        self.assertIn(BOB, feed["latestNoticeAvatarUrl"])
        music_post = next(p for p in feed["items"] if p["id"] == "10000000000009")
        self.assertEqual(music_post["share"]["kind"], "music")
        self.assertEqual(music_post["share"]["icon"], "🎵")
        self.assertEqual(music_post["share"]["kindLabel"], "音乐")
        self.assertEqual(music_post["share"]["subtitle"], "周杰伦")
        self.assertEqual(music_post["share"]["album"], "叶惠美")
        self.assertEqual(music_post["share"]["audioUrl"], "https://music.example/qingtian.mp3")
        self.assertFalse(music_post["comments"][0]["isOwn"])
        self.assertFalse(music_post["comments"][0]["canDelete"])

        # 1) Like & Unlike
        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": ticket, "action": "like", "momentId": "10000000000009"},
        ) as r:
            self.assertEqual(r.status, 200)
            liked = await r.json()
        self.assertTrue(liked["post"]["likedByMe"])
        self.assertTrue(any(lk["user"] == "wxid_me" for lk in liked["post"]["likes"]))

        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": ticket, "action": "unlike", "momentId": "10000000000009"},
        ) as r:
            self.assertEqual(r.status, 200)
            unliked = await r.json()
        self.assertFalse(unliked["post"]["likedByMe"])

        # 2) Comment (reply to BOB's comment #55) with Idempotency-Key -> polls op & returns refreshed post
        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={
                "ticket": ticket, "action": "comment", "momentId": "10000000000009",
                "text": "确实好听", "replyTo": "55", "idempotencyKey": "k-cm-1",
            },
        ) as r:
            self.assertEqual(r.status, 200)
            cm_res = await r.json()
        new_cid = cm_res["commentId"]
        self.assertTrue(new_cid.isdigit())
        my_cm = next(c for c in cm_res["post"]["comments"] if c["id"] == new_cid)
        self.assertTrue(my_cm["isOwn"])
        self.assertTrue(my_cm["canDelete"])
        self.assertEqual(my_cm["replyToUser"], BOB)
        self.assertEqual(my_cm["replyToName"], "小王")

        # 3) Delete own comment succeeds; deleting BOB's comment returns 403 with Chinese message
        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": ticket, "action": "delete_comment", "momentId": "10000000000009", "commentId": new_cid},
        ) as r:
            self.assertEqual(r.status, 200)
            del_res = await r.json()
        self.assertFalse(any(c["id"] == new_cid for c in del_res["post"]["comments"]))

        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": ticket, "action": "delete_comment", "momentId": "10000000000009", "commentId": "55"},
        ) as r:
            self.assertEqual(r.status, 403)
            err_own = await r.json()
        self.assertIn("只能删除自己发表的评论", err_own["error"])

        # 4) Comment returning needs_review surfaces 409 without retrying
        self.daemon.comment_op_override = {
            "id": "mcm_nr", "kind": "moment_comment", "state": "needs_review",
            "result": {"momentId": "10000000000009", "replyTo": None, "commentId": None, "comment": None,
                       "remoteOutcome": "unknown", "code": None},
        }
        try:
            async with self.http.post(
                f"{self.base}/moments/feed/data",
                json={"ticket": ticket, "action": "comment", "momentId": "10000000000009", "text": "试试"},
            ) as r:
                self.assertEqual(r.status, 409)
                nr = await r.json()
            self.assertIn("不会自动重试", nr["error"])
        finally:
            self.daemon.comment_op_override = None

        # 5) Notices RPC (unread & all)
        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": ticket, "action": "notices", "unread": True},
        ) as r:
            self.assertEqual(r.status, 200)
            n_unread = await r.json()
        self.assertEqual(len(n_unread["items"]), 1)
        self.assertEqual(n_unread["items"][0]["fromName"], "小王")
        self.assertEqual(n_unread["items"][0]["replyToName"], "我")

        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": ticket, "action": "notices", "unread": False},
        ) as r:
            self.assertEqual(r.status, 200)
            n_all = await r.json()
        self.assertEqual(len(n_all["items"]), 2)

        # 6) moments.html constraints remain intact (including refined custom video player & collapse controls)
        html_src = load_text("moments.html")
        self.assertNotIn("backdrop-filter", html_src)
        self.assertNotIn(".src !== ", html_src)
        self.assertIn("delete_comment", html_src)
        self.assertIn("channels_live", html_src)
        self.assertIn("ting_listen", html_src)
        self.assertIn("fitPlayingVideoBox", html_src)
        self.assertIn("video.controls = false", html_src)
        self.assertIn("收起视频", html_src)
        self.assertIn("vp-progress-wrap", html_src)
        self.assertIn("audio-only", html_src)
        self.assertIn("--cm-muted", html_src)
        self.assertIn("replyLabel.className = 'cm-reply'", html_src)
        self.assertIn("colon.className = 'cm-colon'", html_src)

    async def test_v43_moments_post_upload_audience_delete_deleted_flag_and_cert_error(self):
        import io as _io
        from PIL import Image
        from bridge.web import load_text

        owner_init = _make_init_data(self.bot_token, 999)

        # 1) Own posts expose canDelete=True while other users' posts expose canDelete=False
        self.daemon.add_post("10000000000050", "wxid_me", text="我的动态", kind="text")
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            v43 = await r.json()
        ticket = v43["ticket"]
        own_v43 = next(p for p in v43["items"] if p["id"] == "10000000000050")
        bob_v43 = next(p for p in v43["items"] if p["id"] == "10000000000001")
        self.assertTrue(own_v43["isOwn"])
        self.assertTrue(own_v43["canDelete"])
        self.assertFalse(bob_v43["canDelete"])

        # 3) composer_audience returns ordinary non-blocked friends + labels (excludes @openim & blocked)
        self.daemon.labels = [{"id": 1, "name": "同事", "sortOrder": 0}, {"id": 2, "name": "家人", "sortOrder": 1}]
        self.daemon.contacts[BOB]["relation"] = "friend"
        self.daemon.contacts[BOB]["labels"] = [{"id": 1, "name": "同事"}]
        self.daemon.add_contact("wxid_blocked_m", "拉黑人", relation="friend", blocked=True)
        self.daemon.add_contact("25984000011@openim", "企微同事", relation="friend")
        self.b.web_app.invalidate_directory()
        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": ticket, "action": "composer_audience"},
        ) as r:
            self.assertEqual(r.status, 200)
            aud = await r.json()
        aud_ids = {f["id"] for f in aud["friends"]}
        self.assertIn(BOB, aud_ids)
        self.assertNotIn("wxid_blocked_m", aud_ids)
        self.assertNotIn("25984000011@openim", aud_ids)
        self.assertNotIn("wxid_me", aud_ids)
        self.assertEqual([lb["id"] for lb in aud["labels"]], [1, 2])

        # 4) Upload endpoint: auth check, PNG pass-through, WebP->JPEG conversion, MP4 pass-through, invalid rejected
        async with self.http.post(f"{self.base}/moments/feed/upload?kind=image", data=AVATAR) as r:
            self.assertEqual(r.status, 403)

        hdrs = {"X-Moments-Ticket": ticket, "Content-Type": "image/png"}
        async with self.http.post(f"{self.base}/moments/feed/upload?kind=image&filename=a.png", data=AVATAR, headers=hdrs) as r:
            self.assertEqual(r.status, 200)
            up_png = await r.json()
        self.assertTrue(up_png["ok"])
        src_png = up_png["sourceId"]

        # WebP image converted to JPEG automatically
        webp_buf = _io.BytesIO()
        Image.new("RGBA", (16, 16), (10, 180, 90, 255)).save(webp_buf, "WEBP")
        async with self.http.post(
            f"{self.base}/moments/feed/upload?kind=image&filename=pic.webp",
            data=webp_buf.getvalue(),
            headers={"X-Moments-Ticket": ticket, "Content-Type": "image/webp"},
        ) as r:
            self.assertEqual(r.status, 200)
            up_webp = await r.json()
        src_webp = up_webp["sourceId"]
        self.assertIn(b"\xff\xd8\xff", self.daemon.uploads[-1][1])  # transcoded to JPEG

        # Valid MP4 signature (`ftyp`) accepted; garbage rejected
        fake_mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp41" + b"\x00" * 64
        async with self.http.post(
            f"{self.base}/moments/feed/upload?kind=video&filename=clip.mp4",
            data=fake_mp4,
            headers={"X-Moments-Ticket": ticket, "Content-Type": "video/mp4"},
        ) as r:
            self.assertEqual(r.status, 200)
            up_vid = await r.json()
        src_vid = up_vid["sourceId"]

        async with self.http.post(
            f"{self.base}/moments/feed/upload?kind=video&filename=bad.txt",
            data=b"not a video",
            headers={"X-Moments-Ticket": ticket, "Content-Type": "text/plain"},
        ) as r:
            self.assertEqual(r.status, 400)
            self.assertIn("不支持该媒体格式", (await r.json())["error"])

        # 5) create_post validation guards
        for bad_payload, expected_sub in (
            ({"content": {"kind": "text", "text": "   "}}, "不能为空"),
            ({"content": {"kind": "text", "text": "私密"}, "visibility": {"kind": "only_me"}, "mentions": [BOB]}, "不能提醒他人"),
            ({"content": {"kind": "text", "text": "范围"}, "visibility": {"kind": "visible_to", "users": [], "labelIds": []}}, "至少选择"),
            ({"content": {"kind": "images", "text": "", "sources": ["unowned_up"]}}, "上传已失效"),
        ):
            async with self.http.post(
                f"{self.base}/moments/feed/data",
                json={"ticket": ticket, "action": "create_post", **bad_payload},
            ) as r:
                self.assertEqual(r.status, 400)
                self.assertIn(expected_sub, (await r.json())["error"])

        # 6) Publish text post with mentions + visible_to (users + labelIds)
        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={
                "ticket": ticket,
                "action": "create_post",
                "content": {"kind": "text", "text": "周末快乐[微笑]"},
                "visibility": {"kind": "visible_to", "users": [BOB], "labelIds": [1]},
                "mentions": [BOB],
                "idempotencyKey": "k-post-1",
            },
        ) as r:
            self.assertEqual(r.status, 200)
            p_txt = await r.json()
        self.assertTrue(p_txt["ok"])
        new_txt_id = p_txt["momentId"]
        self.assertTrue(p_txt["post"]["canDelete"])
        self.assertEqual(p_txt["post"]["id"], new_txt_id)
        last_post_call = next(c for c in reversed(self.daemon.calls) if c[0] == "POST" and c[1] == "moments")
        self.assertEqual(last_post_call[2]["visibility"], {"kind": "visible_to", "users": [BOB], "labelIds": [1]})
        self.assertEqual(last_post_call[2]["mentions"], [BOB])
        self.assertEqual(last_post_call[2]["_key"], "k-post-1")

        # 7) Publish images post & video post using uploaded sourceIds
        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={
                "ticket": ticket,
                "action": "create_post",
                "content": {"kind": "images", "text": "两张图", "sources": [src_png, src_webp]},
            },
        ) as r:
            self.assertEqual(r.status, 200)
            p_img = await r.json()
        self.assertEqual(len(p_img["post"]["media"]), 2)

        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={
                "ticket": ticket,
                "action": "create_post",
                "content": {"kind": "video", "text": "小视频", "source": src_vid},
            },
        ) as r:
            self.assertEqual(r.status, 200)
            p_vid = await r.json()
        self.assertEqual(p_vid["post"]["kind"], "video")

        # 8) Post returning needs_review returns 409 without retrying
        self.daemon.post_op_override = {
            "id": "mpost_nr", "kind": "moment_post", "state": "needs_review",
            "result": {"phase": "needs_review", "uploaded": 0, "media": 0, "remoteOutcome": "unknown", "code": None},
        }
        try:
            async with self.http.post(
                f"{self.base}/moments/feed/data",
                json={"ticket": ticket, "action": "create_post", "content": {"kind": "text", "text": "测试"}},
            ) as r:
                self.assertEqual(r.status, 409)
                self.assertIn("不会自动重试", (await r.json())["error"])
        finally:
            self.daemon.post_op_override = None

        # 9) Delete own post succeeds (no Idempotency-Key); single read returns deleted=True & empty media
        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": ticket, "action": "delete_post", "momentId": p_img["momentId"]},
        ) as r:
            self.assertEqual(r.status, 200)
            d_res = await r.json()
        self.assertTrue(d_res["ok"])
        self.assertEqual(d_res["id"], p_img["momentId"])

        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": ticket, "momentId": p_img["momentId"]},
        ) as r:
            self.assertEqual(r.status, 200)
            s_del = await r.json()
        self.assertTrue(s_del["post"]["deleted"])
        self.assertFalse(s_del["post"]["canDelete"])
        self.assertEqual(s_del["post"]["media"], [])

        # Deleting friend's post returns 403 with Chinese error
        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": ticket, "action": "delete_post", "momentId": "10000000000001"},
        ) as r:
            self.assertEqual(r.status, 403)
            self.assertIn("只能删除自己发表的朋友圈动态", (await r.json())["error"])

        # 10) HTTPS certificate mismatch error on media download surfaces friendly Chinese message
        self.daemon.media_error = (502, "moments_media_certificate_mismatch")
        try:
            async with self.http.get(
                f"{self.base}/moments/feed/media/10000000000001/0?variant=full&ticket={ticket}"
            ) as r:
                self.assertEqual(r.status, 502)
                self.assertIn("HTTPS 证书校验失败", (await r.json())["error"])
        finally:
            self.daemon.media_error = None

        # 11) moments.html exposes official composer, drag-to-reorder & delete UI hooks without backdrop-filter
        html_src = load_text("moments.html")
        for needle in (
            "postBtn", "cameraSheetMask", "postOverlay", "audOverlay",
            "发表文字", "提醒谁看", "谁可以看", "create_post", "delete_post", "该朋友圈动态已被删除",
            "body.content = opts.content", "body.visibility = opts.visibility", "body.mentions = opts.mentions",
            "bindPhotoTileReorder", "movePhotoTileInGrid", "post-photo-ghost", "长按或拖动图片可调整顺序",
        ):
            self.assertIn(needle, html_src)
        self.assertNotIn("backdrop-filter", html_src)
        self.assertNotIn(".src !== ", html_src)

    async def test_moments_media_cache_singleflight_etag_stable_ticket_prewarm_and_progressive_ui(self):
        import asyncio
        from PIL import Image
        from bridge.web import load_text

        owner_init = _make_init_data(self.bot_token, 999)

        # 1) Stable ticket across reloads & actions keeps media URLs browser-cacheable
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            d1 = await r.json()
        t1 = d1["ticket"]
        p0_media = d1["items"][0]["media"][0]

        async with self.http.post(f"{self.base}/moments/feed/data", json={"ticket": t1}) as r:
            self.assertEqual(r.status, 200)
            d2 = await r.json()
        self.assertEqual(d2["ticket"], t1)
        self.assertEqual(d2["items"][0]["media"][0]["thumbUrl"], p0_media["thumbUrl"])
        self.assertEqual(d2["items"][0]["media"][0]["fullUrl"], p0_media["fullUrl"])

        # 2) Server RAM LRU cache + ETag + 304 Not Modified + immutable Cache-Control
        self.daemon.calls.clear()
        full_url = f"http://127.0.0.1:{self.b.web_app.bound_port}{p0_media['fullUrl']}"
        async with self.http.get(full_url) as r:
            self.assertEqual(r.status, 200)
            self.assertIn("immutable", r.headers.get("Cache-Control", ""))
            etag = r.headers.get("ETag", "")
            self.assertTrue(etag.startswith('"') and etag.endswith('"'))
            body1 = await r.read()
        self.assertEqual(body1, b"\xff\xd8\xff\xe0FAKE_JPEG_DATA")

        # Second fetch serves from RAM cache (0 extra daemon calls)
        async with self.http.get(full_url) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), body1)

        # Conditional GET with matching ETag returns 304 without body
        async with self.http.get(full_url, headers={"If-None-Match": etag}) as r:
            self.assertEqual(r.status, 304)
            self.assertEqual(await r.read(), b"")

        p0_media_calls = [c for c in self.daemon.calls if c[1] == "moments/10000000000001/media/0/content"]
        self.assertEqual(len(p0_media_calls), 1)

        # 3) Singleflight dedup + off-loop progressive JPEG WXGF transcode runs only ONCE
        self.daemon.add_post(
            "10000000000077", BOB, text="WXGF 原图", kind="images",
            media=[{"index": 0, "kind": "image", "width": 1080, "height": 1440, "durationSeconds": None}],
        )
        self.daemon.media_blobs[("10000000000077", 0)] = (b"FAKE_WXGF_PAYLOAD", "image/x-wxgf")
        async with self.http.post(f"{self.base}/moments/feed/data", json={"ticket": t1}) as r:
            self.assertEqual(r.status, 200)
            d3 = await r.json()
        wxgf_post = next(p for p in d3["items"] if p["id"] == "10000000000077")
        wxgf_url = f"http://127.0.0.1:{self.b.web_app.bound_port}{wxgf_post['media'][0]['fullUrl']}"
        self.daemon.calls.clear()

        decode_calls = 0

        def fake_wxgf_decode(raw: bytes, _ff: str):
            nonlocal decode_calls
            decode_calls += 1
            time.sleep(0.03)
            return Image.new("RGB", (12, 12), (10, 180, 90))

        async def _get_bytes(url: str) -> tuple[int, str, bytes]:
            async with self.http.get(url) as resp:
                return resp.status, resp.content_type, await resp.read()

        with (
            patch("bridge.webapp.moments.stickers.find_ffmpeg", return_value="/usr/bin/ffmpeg"),
            patch("bridge.webapp.moments.stickers.wxgf_to_image", side_effect=fake_wxgf_decode),
        ):
            results = await asyncio.gather(_get_bytes(wxgf_url), _get_bytes(wxgf_url), _get_bytes(wxgf_url))
        for st, ct, raw in results:
            self.assertEqual(st, 200)
            self.assertEqual(ct, "image/jpeg")
            self.assertTrue(raw.startswith(b"\xff\xd8\xff"))
        self.assertEqual(decode_calls, 1)
        wxgf_calls = [c for c in self.daemon.calls if c[1] == "moments/10000000000077/media/0/content"]
        self.assertEqual(len(wxgf_calls), 1)

        # 4) Thumb falling back to full caches BOTH thumb and full variants (0 extra calls on full open)
        self.daemon.add_post(
            "10000000000078", BOB, text="无缩略图回退", kind="images",
            media=[{"index": 0, "kind": "image", "width": 800, "height": 600, "durationSeconds": None}],
        )
        self.daemon.media_blobs[("10000000000078", 0)] = (b"\xff\xd8\xff\xe0FALLBACK_FULL", "image/jpeg")
        self.daemon.thumb_missing.add(("10000000000078", 0))
        async with self.http.post(f"{self.base}/moments/feed/data", json={"ticket": t1}) as r:
            self.assertEqual(r.status, 200)
            d4 = await r.json()
        fb_post = next(p for p in d4["items"] if p["id"] == "10000000000078")
        self.daemon.calls.clear()

        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{fb_post['media'][0]['thumbUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), b"\xff\xd8\xff\xe0FALLBACK_FULL")
        calls_after_thumb = [c for c in self.daemon.calls if c[1] == "moments/10000000000078/media/0/content"]
        self.assertEqual(len(calls_after_thumb), 2)  # thumb (404) + full (200)

        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{fb_post['media'][0]['fullUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), b"\xff\xd8\xff\xe0FALLBACK_FULL")
        calls_after_full = [c for c in self.daemon.calls if c[1] == "moments/10000000000078/media/0/content"]
        self.assertEqual(len(calls_after_full), 2)  # served straight from RAM cache!

        # 5) Deleting own post evicts its cached media immediately
        self.daemon.add_post(
            "10000000000079", "wxid_me", text="待删除带图动态", kind="images",
            media=[{"index": 0, "kind": "image", "width": 600, "height": 600, "durationSeconds": None}],
        )
        self.daemon.media_blobs[("10000000000079", 0)] = (b"\xff\xd8\xff\xe0OWN_IMG", "image/jpeg")
        async with self.http.post(f"{self.base}/moments/feed/data", json={"ticket": t1}) as r:
            self.assertEqual(r.status, 200)
            d5 = await r.json()
        own_post = next(p for p in d5["items"] if p["id"] == "10000000000079")
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{own_post['media'][0]['fullUrl']}") as r:
            self.assertEqual(r.status, 200)
        self.assertIn(("10000000000079", 0, "full"), self.b.web_app._moments_media_cache)

        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": t1, "action": "delete_post", "momentId": "10000000000079"},
        ) as r:
            self.assertEqual(r.status, 200)
        self.assertNotIn(("10000000000079", 0, "full"), self.b.web_app._moments_media_cache)

        # 6) Background prewarm populates thumbs + top single-photo full image into RAM cache
        self.b.web_app.invalidate_all_caches()
        self.assertEqual(len(self.b.web_app._moments_media_cache), 0)
        await self.b.web_app.prewarm_moments_media([d1["items"][0]])
        self.assertIn(("10000000000001", 0, "thumb"), self.b.web_app._moments_media_cache)
        self.assertIn(("10000000000001", 0, "full"), self.b.web_app._moments_media_cache)

        # 7) moments.html has progressive instant lightbox, prefetch, and eager priority hooks without backdrop-filter
        html_src = load_text("moments.html")
        for needle in (
            "lbLoadSeq", "prefetchImage", "prefetchAdjacentLb", "applyLbPreviewBox",
            "pointerdown", "fetchPriority", "loadAudienceIntoPicker", "decoding = 'async'",
        ):
            self.assertIn(needle, html_src)
        self.assertNotIn("backdrop-filter", html_src)
        self.assertNotIn(".src !== ", html_src)

    async def test_moments_share_cards_emit_mini_app_reader_urls(self):
        from bridge.web import load_text

        oa_url = "http://mp.weixin.qq.com/s?__biz=MzA1&mid=200&idx=1&sn=xyz"
        bili_url = "https://b23.tv/vid1"
        dy_url = "https://v.douyin.com/AbCd123/"
        xhs_url = "https://www.xiaohongshu.com/explore/66112233445566778899aabb"
        tg_url = "https://t.me/somechannel/9"
        self.daemon.add_post(
            "10000000000088", BOB, text="转发一篇公众号文章", kind="share",
            share={"kind": "article", "title": "欧代避坑指南", "source": "欧代易检测服务", "url": oa_url},
        )
        self.daemon.add_post(
            "10000000000089", BOB, text="Telegram 频道", kind="share",
            share={"kind": "link", "title": "TG 频道", "url": tg_url},
        )
        self.daemon.add_post(
            "10000000000090", BOB, text="B 站视频", kind="share",
            share={"kind": "link", "title": "B 站分享", "url": bili_url},
        )
        self.daemon.add_post(
            "10000000000095", BOB, text="抖音视频", kind="share",
            share={"kind": "link", "title": "抖音分享", "url": dy_url},
        )
        self.daemon.add_post(
            "10000000000096", BOB, text="小红书笔记", kind="share",
            share={"kind": "link", "title": "小红书种草", "url": xhs_url},
        )
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()
        by_id = {p["id"]: p for p in data["items"]}

        # Cross-origin redirecting targets (OA, Bilibili, Douyin) emit `t.me/<bot>/<app>?startapp=r_<aid>`
        # so moments.html launches them in a separate Mini App sheet via `web_app_open_tg_link` (staying inside
        # Telegram without jumping to an external browser or closing Moments); t.me links stay native (`""`).
        oa_reader_url = by_id["10000000000088"]["share"]["readerUrl"]
        bili_reader_url = by_id["10000000000090"]["share"]["readerUrl"]
        dy_reader_url = by_id["10000000000095"]["share"]["readerUrl"]
        self.assertTrue(oa_reader_url.startswith("https://t.me/mybot/app?startapp=r_"), oa_reader_url)
        self.assertTrue(bili_reader_url.startswith("https://t.me/mybot/app?startapp=r_"), bili_reader_url)
        self.assertTrue(dy_reader_url.startswith("https://t.me/mybot/app?startapp=r_"), dy_reader_url)
        self.assertEqual(by_id["10000000000089"]["share"]["readerUrl"], "")

        # Opening the OA startapp deep link serves redirect.html that upgrades mp.weixin.qq.com to https
        oa_start = oa_reader_url.rsplit("startapp=", 1)[1]
        async with self.http.get(f"{self.base}/?tgWebAppStartParam={oa_start}") as r:
            self.assertEqual(r.status, 200)
            oa_page = await r.text()
        self.assertIn("location.replace", oa_page)
        self.assertIn(oa_url, oa_page)

        # Same-origin Xiaohongshu reader still emits /read/{aid}?back=1 (native BackButton returns to Moments)
        xhs_reader_url = by_id["10000000000096"]["share"]["readerUrl"]
        self.assertTrue(
            xhs_reader_url.startswith("/wxcall/read/") and xhs_reader_url.endswith("?back=1"),
            xhs_reader_url,
        )

        # Disabling links_in_app stops emitting readerUrl for OA cards while keeping Bilibili & Xiaohongshu
        self.b.cfg.bridge.links_in_app = False
        try:
            async with self.http.post(f"{self.base}/moments/feed/data", json={"ticket": data["ticket"]}) as r:
                self.assertEqual(r.status, 200)
                data_links_off = await r.json()
            off_by_id = {p["id"]: p for p in data_links_off["items"]}
            self.assertEqual(off_by_id["10000000000088"]["share"]["readerUrl"], "")
            self.assertTrue(off_by_id["10000000000090"]["share"]["readerUrl"].startswith("https://t.me/mybot/app?startapp=r_"))
            self.assertTrue(off_by_id["10000000000096"]["share"]["readerUrl"].endswith("?back=1"))

            # Disabling both xhs_reader and links_in_app clears Xiaohongshu readerUrl too
            self.b.cfg.bridge.xhs_reader = False
            async with self.http.post(f"{self.base}/moments/feed/data", json={"ticket": data["ticket"]}) as r:
                self.assertEqual(r.status, 200)
                data_all_off = await r.json()
            p_xhs_off = next(p for p in data_all_off["items"] if p["id"] == "10000000000096")
            self.assertEqual(p_xhs_off["share"]["readerUrl"], "")
        finally:
            self.b.cfg.bridge.links_in_app = True
            self.b.cfg.bridge.xhs_reader = True

        html_src = load_text("moments.html")
        self.assertIn("openShareUrl(openTarget, share.readerUrl || '')", html_src)
        self.assertIn("if (/^https:\\/\\/t\\.me(\\/|$)/i.test(readerUrl))", html_src)
        self.assertIn("postTg('web_app_open_tg_link', {path_full: rp})", html_src)
        self.assertIn("window.addEventListener('pageshow'", html_src)
        self.assertIn("mp\\.weixin\\.qq\\.com", html_src)

    async def test_v44_moments_share_card_thumbnail_only_media_and_errors(self):
        from bridge.web import load_text

        # Share-card link (image, full=False) & video-link share card (video, full=False)
        self.daemon.add_post(
            "10000000000091", BOB, text="分享文章", kind="share",
            media=[{"index": 0, "kind": "image", "full": False, "width": 300, "height": 300, "durationSeconds": None}],
            share={"kind": "article", "title": "封面缩略图文章", "url": "https://example.com/a"},
        )
        self.daemon.media_blobs[("10000000000091", 0)] = (b"\xff\xd8\xff\xe0SHARE_THUMB", "image/jpeg")

        self.daemon.add_post(
            "10000000000092", BOB, text="视频外链", kind="share",
            media=[{"index": 0, "kind": "video", "full": False, "width": 640, "height": 360, "durationSeconds": None}],
            share={"kind": "link", "title": "外部视频页", "url": "https://example.com/v"},
        )
        self.daemon.media_blobs[("10000000000092", 0)] = (b"\xff\xd8\xff\xe0VIDEO_LINK_THUMB", "image/jpeg")

        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()
        ticket = data["ticket"]

        # Ordinary post (legacy omitted `full`) defaults to full=True with fullUrl populated
        p_norm = next(p for p in data["items"] if p["id"] == "10000000000001")
        self.assertTrue(p_norm["media"][0]["full"])
        self.assertIn("variant=full", p_norm["media"][0]["fullUrl"])

        # Share cards with full=False expose full=False, thumbUrl, and empty fullUrl
        p_art = next(p for p in data["items"] if p["id"] == "10000000000091")
        p_vlink = next(p for p in data["items"] if p["id"] == "10000000000092")
        for p in (p_art, p_vlink):
            m0 = p["media"][0]
            self.assertFalse(m0["full"])
            self.assertIn("variant=thumb", m0["thumbUrl"])
            self.assertEqual(m0["fullUrl"], "")

        # Background prewarm (both feed and single-post) warms ONLY thumb for full=False items
        self.b.web_app.invalidate_all_caches()
        self.daemon.calls.clear()
        await self.b.web_app.prewarm_moments_media([p_art, p_vlink], single_post=False)
        await self.b.web_app.prewarm_moments_media([p_art], single_post=True)
        media_calls = [c for c in self.daemon.calls if "/media/" in c[1]]
        self.assertTrue(media_calls)
        self.assertTrue(all(c[2].get("variant") == "thumb" for c in media_calls), media_calls)
        self.assertIn(("10000000000091", 0, "thumb"), self.b.web_app._moments_media_cache)
        self.assertNotIn(("10000000000091", 0, "full"), self.b.web_app._moments_media_cache)

        # Direct variant=full request against a full=False post surfaces 404 friendly Chinese error
        async with self.http.get(
            f"{self.base}/moments/feed/media/10000000000091/0?variant=full&ticket={ticket}",
        ) as r:
            self.assertEqual(r.status, 404)
            err = await r.json()
        self.assertIn("仅提供缩略图", err["error"])

        # When thumb download fails on a full=False item, fallback 404 moment_media_full_not_offered
        # must not mask the original thumb error
        self.b.web_app.invalidate_all_caches()
        self.daemon.thumb_missing.add(("10000000000091", 0))
        try:
            async with self.http.get(
                f"{self.base}/moments/feed/media/10000000000091/0?variant=thumb&ticket={ticket}",
            ) as r:
                self.assertEqual(r.status, 404)
                err_thumb = await r.json()
            self.assertIn("不可用或尚未缓存", err_thumb["error"])
        finally:
            self.daemon.thumb_missing.discard(("10000000000091", 0))

        # moments.html guards thumbnail-only video share cards from entering inline video player
        html_src = load_text("moments.html")
        self.assertIn("m.full !== false && !!m.fullUrl", html_src)
        self.assertIn("vm.full === false", html_src)
        self.assertNotIn("backdrop-filter", html_src)
        self.assertNotIn(".src !== ", html_src)

    async def test_v44_realtime_moment_notice_committed_removed_dedup_and_filters(self):
        from bridge.config import load_config
        from bridge.core import _event_session_key

        now_ts = int(time.time())
        self.b.since = float(now_ts - 120)

        # 1) Event session key serializes committed & removed for the same momentId
        self.assertEqual(
            _event_session_key({"kind": "moment_notice.committed", "data": {"momentId": "10000000000001"}}),
            "moment:10000000000001",
        )
        self.assertEqual(
            _event_session_key({"kind": "moment_notice.removed", "data": {"momentId": "10000000000001"}}),
            "moment:10000000000001",
        )

        # 2) Like notice -> owner bot chat message with post snippet + Mini App single-post button
        sent_before = len(self.b.bot.sent)
        await self.b.handle_event({
            "cursor": "601", "kind": "moment_notice.committed",
            "data": {
                "id": "9501", "momentId": "10000000000001", "kind": "like",
                "from": BOB, "fromName": "Wang", "text": "",
                "commentId": None, "replyTo": None,
                "at": now_ts, "unread": True, "relatedToMe": True,
            },
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)
        m_like = self.b.bot.sent[-1]
        self.assertEqual(m_like.chat, 999)
        self.assertIn("朋友圈点赞", m_like.text)
        self.assertIn("<b>小王</b> 赞了你的朋友圈", m_like.text)
        self.assertIn("九宫格测试😁", m_like.text)
        self.assertTrue(m_like.text.endswith("\n点击下方按钮在 Mini App 中打开"))
        self.assertEqual(_btn_url(m_like.kwargs["buttons"][0][0]), "https://t.me/mybot/app?startapp=m_p_10000000000001")

        # 3) Comment notice -> emoji converted + comment blockquote + post snippet, then removed edits in place
        await self.b.handle_event({
            "cursor": "602", "kind": "moment_notice.committed",
            "data": {
                "id": "9502", "momentId": "10000000000001", "kind": "comment",
                "from": ALICE, "fromName": "Alice", "text": "拍得真好看[玫瑰]",
                "commentId": "301", "replyTo": None,
                "at": now_ts, "unread": True, "relatedToMe": True,
            },
        })
        m_cm = self.b.bot.sent[-1]
        self.assertIn("朋友圈评论", m_cm.text)
        self.assertIn("<b>陈明</b> 评论了你的朋友圈", m_cm.text)
        self.assertIn("拍得真好看🌹", m_cm.text)
        self.assertIn("动态：九宫格测试😁", m_cm.text)
        self.assertTrue(m_cm.text.endswith("\n\n点击下方按钮在 Mini App 中打开"))

        # Replay of same notice id is deduplicated
        count_after_cm = len(self.b.bot.sent)
        await self.b.handle_event({
            "cursor": "602", "kind": "moment_notice.committed",
            "data": {
                "id": "9502", "momentId": "10000000000001", "kind": "comment",
                "from": ALICE, "fromName": "Alice", "text": "拍得真好看[玫瑰]",
                "commentId": "301", "replyTo": None,
                "at": now_ts, "unread": True, "relatedToMe": True,
            },
        })
        self.assertEqual(len(self.b.bot.sent), count_after_cm)

        # moment_notice.removed edits the pushed notification in place and stays idempotent
        await self.b.handle_event({
            "cursor": "603", "kind": "moment_notice.removed",
            "data": {"id": "9502", "momentId": "10000000000001", "commentId": "301"},
        })
        self.assertIn("该评论已被删除", m_cm.text)
        self.assertTrue(m_cm.text.endswith("\n\n点击下方按钮在 Mini App 中打开"))
        self.assertLess(m_cm.text.index("该评论已被删除"), m_cm.text.index("点击下方按钮在 Mini App 中打开"))
        self.assertEqual(_btn_url(m_cm.kwargs["buttons"][0][0]), "https://t.me/mybot/app?startapp=m_p_10000000000001")
        edits_after = len(self.b.bot.edited)
        await self.b.handle_event({
            "cursor": "603", "kind": "moment_notice.removed",
            "data": {"id": "9502", "momentId": "10000000000001", "commentId": "301"},
        })
        self.assertEqual(len(self.b.bot.edited), edits_after)

        # 4) Reply to self vs reply to friend + mention on share-card post
        await self.b.handle_event({
            "cursor": "604", "kind": "moment_notice.committed",
            "data": {
                "id": "9503", "momentId": "10000000000001", "kind": "reply",
                "from": BOB, "fromName": "Wang", "text": "周末一起去",
                "commentId": "302", "replyTo": {"id": "1", "user": "wxid_me"},
                "at": now_ts, "unread": True, "relatedToMe": True,
            },
        })
        self.assertIn("<b>小王</b> 回复了你", self.b.bot.sent[-1].text)
        self.assertIn("周末一起去", self.b.bot.sent[-1].text)

        await self.b.handle_event({
            "cursor": "605", "kind": "moment_notice.committed",
            "data": {
                "id": "9504", "momentId": "10000000000001", "kind": "reply",
                "from": BOB, "fromName": "Wang", "text": "同意",
                "commentId": "303", "replyTo": {"id": "301", "user": ALICE},
                "at": now_ts, "unread": True, "relatedToMe": False,
            },
        })
        self.assertIn("<b>小王</b> 回复了<b>陈明</b>", self.b.bot.sent[-1].text)

        self.daemon.add_post(
            "10000000000095", ALICE, text="", kind="share",
            share={"kind": "article", "title": "实用指南", "url": "https://example.com/guide"},
        )
        await self.b.handle_event({
            "cursor": "606", "kind": "moment_notice.committed",
            "data": {
                "id": "9505", "momentId": "10000000000095", "kind": "mention",
                "from": ALICE, "fromName": "Alice", "text": "",
                "commentId": None, "replyTo": None,
                "at": now_ts, "unread": True, "relatedToMe": True,
            },
        })
        self.assertIn("朋友圈提醒", self.b.bot.sent[-1].text)
        self.assertIn("📄 实用指南", self.b.bot.sent[-1].text)

        # 5) Filters: muted (unread=False), self-action, stale pre-since notice, and config toggle off
        before_filters = len(self.b.bot.sent)
        for ev_data in (
            {"id": "9601", "momentId": "10000000000001", "kind": "like", "from": BOB, "text": "",
             "commentId": None, "replyTo": None, "at": now_ts, "unread": False, "relatedToMe": True},
            {"id": "9602", "momentId": "10000000000001", "kind": "like", "from": "wxid_me", "text": "",
             "commentId": None, "replyTo": None, "at": now_ts, "unread": True, "relatedToMe": True},
            {"id": "9603", "momentId": "10000000000001", "kind": "like", "from": BOB, "text": "",
             "commentId": None, "replyTo": None, "at": now_ts - 600, "unread": True, "relatedToMe": True},
        ):
            await self.b.handle_event({"cursor": "610", "kind": "moment_notice.committed", "data": ev_data})
        self.assertEqual(len(self.b.bot.sent), before_filters)

        self.b.cfg.bridge.moment_notifications = False
        try:
            await self.b.handle_event({
                "cursor": "611", "kind": "moment_notice.committed",
                "data": {
                    "id": "9604", "momentId": "10000000000001", "kind": "like",
                    "from": BOB, "text": "", "commentId": None, "replyTo": None,
                    "at": now_ts, "unread": True, "relatedToMe": True,
                },
            })
            self.assertEqual(len(self.b.bot.sent), before_filters)
        finally:
            self.b.cfg.bridge.moment_notifications = True

        # 6) Store pruning trims moment_notices down to configured limit
        pruned = self.b.store.prune(max_moment_notices=2)
        self.assertGreaterEqual(pruned["moment_notices"], 3)
        self.assertIsNone(self.b.store.get_moment_notice("9501"))
        self.assertIsNotNone(self.b.store.get_moment_notice("9505"))

        # 7) Config env var MOMENT_NOTIFICATIONS parses boolean cleanly
        cfg_off = load_config(
            Path(self.tmp.name) / "missing.toml",
            {"TG_BOT_TOKEN": "1:tok", "WECHAT_TOKEN": "wx", "MOMENT_NOTIFICATIONS": "false"},
        )
        self.assertFalse(cfg_off.bridge.moment_notifications)
        cfg_def = load_config(
            Path(self.tmp.name) / "missing.toml",
            {"TG_BOT_TOKEN": "1:tok", "WECHAT_TOKEN": "wx"},
        )
        self.assertTrue(cfg_def.bridge.moment_notifications)

    async def test_v44_rich_share_entries_chat_reply_resolve_link_favorites_and_ssrf_guard(self):
        from bridge.web import load_text

        owner_init = _make_init_data(self.bot_token, 999)

        # 1) Feed loads with a valid ticket for share-draft tests
        self.b.web_app.invalidate_all_caches()
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            v44 = await r.json()
        ticket = v44["ticket"]

        # 2) Entry 1A: private `/pyq https://... 配文` creates a share draft Mini App button
        txt_url, kw_url = await self.private("/pyq https://example.com/post 好文推荐")
        self.assertIn("https://example.com/post", txt_url)
        share_btn_url = _btn_url(kw_url["buttons"][0][0])
        self.assertIsNotNone(share_btn_url)
        self.assertIn("?startapp=m_s_", share_btn_url)
        did1 = share_btn_url.split("?startapp=m_s_", 1)[1]

        async with self.http.get(f"{self.base}/?tgWebAppStartParam=m_s_{did1}") as r:
            self.assertEqual(r.status, 200)
            self.assertIn(f'"initialShareDraftId": "{did1}"', await r.text())

        async with self.http.post(f"{self.base}/moments/s_{did1}/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            d_draft1 = await r.json()
        self.assertEqual(d_draft1["shareDraft"]["url"], "https://example.com/post")
        self.assertEqual(d_draft1["shareDraft"]["text"], "好文推荐")
        self.assertTrue(d_draft1["shareDraft"]["autoResolve"])

        # 3) Entry 1B: replying `/pyq` to a WeChat OA article message in a GROUP chat
        self.daemon.add_message(
            "wx_art_1", ROOM, "[Link] 深度好文", type_=49, appMessageType=5, server="8801",
            link={"title": "深度好文", "url": "https://mp.weixin.qq.com/s/abc123", "sourceName": "技术周刊"},
        )
        self.b.store.map_message(-602, "user", 501, ROOM, "wx_art_1", "8801")
        with patch.object(self.b.wx, "download_link_thumbnail", return_value=AVATAR):
            await self.b.on_tg_message(tg_event(-602, 502, "/pyq 强烈推荐", reply_to=501))
        reply_msg = self.b.bot.sent[-1]
        self.assertIn("深度好文", reply_msg.text)
        btn_art_url = _btn_url(reply_msg.kwargs["buttons"][0][0])
        self.assertIn("?startapp=m_s_", btn_art_url)
        did_art = btn_art_url.split("?startapp=m_s_", 1)[1]

        async with self.http.post(f"{self.base}/moments/s_{did_art}/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            d_art = await r.json()
        sd_art = d_art["shareDraft"]
        self.assertEqual(sd_art["kind"], "article")
        self.assertEqual(sd_art["title"], "深度好文")
        self.assertEqual(sd_art["accountName"], "技术周刊")
        self.assertEqual(sd_art["text"], "强烈推荐")
        self.assertTrue(sd_art["coverPreviewUrl"])
        art_ticket = d_art["ticket"]

        # Draft cover preview is served under same-origin ticket auth (and rejects bad tickets)
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{sd_art['coverPreviewUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertTrue(r.content_type.startswith("image/"))
            self.assertTrue(len(await r.read()) > 0)
        async with self.http.get(f"{self.base}/moments/s_{did_art}/draft-cover/{did_art}?ticket=bad") as r:
            self.assertEqual(r.status, 403)

        # Submitting the article draft uploads draft cover bytes to POST /uploads and sends kind="article"
        uploads_before = len(self.daemon.uploads)
        async with self.http.post(
            f"{self.base}/moments/s_{did_art}/data",
            json={
                "ticket": art_ticket,
                "action": "create_post",
                "content": {
                    "kind": "article",
                    "text": "强烈推荐",
                    "title": "深度好文",
                    "url": "https://mp.weixin.qq.com/s/abc123",
                    "accountName": "技术周刊",
                    "coverDraftId": sd_art["coverDraftId"],
                },
                "visibility": {"kind": "everyone"},
                "idempotencyKey": "k-share-art-1",
            },
        ) as r:
            self.assertEqual(r.status, 200)
            posted_art = await r.json()
        self.assertTrue(posted_art["ok"])
        self.assertEqual(len(self.daemon.uploads), uploads_before + 1)
        last_post = next(c for c in reversed(self.daemon.calls) if c[0] == "POST" and c[1] == "moments")
        self.assertEqual(last_post[2]["content"]["kind"], "article")
        self.assertEqual(last_post[2]["content"]["title"], "深度好文")
        self.assertEqual(last_post[2]["content"]["accountName"], "技术周刊")
        self.assertTrue(last_post[2]["content"]["cover"]["source"].startswith("up_"))

        # Replying `/pyq` to a plain message without a URL returns a clear guidance message
        self.daemon.add_message("wx_plain_1", ROOM, "今天吃什么", type_=1, server="8802")
        self.b.store.map_message(-602, "user", 503, ROOM, "wx_plain_1", "8802")
        await self.b.on_tg_message(tg_event(-602, 504, "/pyq", reply_to=503))
        self.assertIn("不包含可分享的网页或公众号文章链接", self.b.bot.sent[-1].text)

        # 4) Entry 2: resolve_link SSRF guard rejects private/loopback/metadata hosts
        for bad_url in (
            "http://127.0.0.1:6174/v1/status",
            "http://localhost/secret",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/admin",
            "ftp://example.com/file",
        ):
            async with self.http.post(
                f"{self.base}/moments/feed/data",
                json={"ticket": ticket, "action": "resolve_link", "url": bad_url},
            ) as r:
                self.assertEqual(r.status, 400, bad_url)

        # resolve_link parses HTML metadata + fetches cover thumbnail for public pages
        fake_html = (
            '<html><head><meta property="og:title" content="Agent WeChat v4.4.0"/>'
            '<meta property="og:image" content="https://cdn.example.com/cover.png"/>'
            '</head><body><script>var nickname = htmlDecode("开源前沿");</script></body></html>'
        ).encode("utf-8")

        async def fake_fetch(url, **kw):
            if "cover.png" in url:
                return AVATAR, "image/png", url
            return fake_html, "text/html", url

        with (
            patch("bridge.webapp.moments._validate_public_url", return_value=("https://mp.weixin.qq.com/s/v44", "")),
            patch("bridge.webapp.moments._fetch_public_bytes", side_effect=fake_fetch),
        ):
            async with self.http.post(
                f"{self.base}/moments/feed/data",
                json={"ticket": ticket, "action": "resolve_link", "url": "https://mp.weixin.qq.com/s/v44"},
            ) as r:
                self.assertEqual(r.status, 200)
                resolved = await r.json()
        link_info = resolved["link"]
        self.assertEqual(link_info["kind"], "article")
        self.assertEqual(link_info["title"], "Agent WeChat v4.4.0")
        self.assertEqual(link_info["accountName"], "开源前沿")
        self.assertTrue(link_info["coverDraftId"])
        self.assertTrue(link_info["coverPreviewUrl"])

        # Publishing a link post with a locally uploaded coverSource succeeds
        async with self.http.post(
            f"{self.base}/moments/feed/upload?kind=image&filename=c.png",
            data=AVATAR,
            headers={"X-Moments-Ticket": ticket, "Content-Type": "image/png"},
        ) as r:
            self.assertEqual(r.status, 200)
            up_cov = (await r.json())["sourceId"]
        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={
                "ticket": ticket,
                "action": "create_post",
                "content": {
                    "kind": "link",
                    "text": "分享一个工具",
                    "title": "GitHub Repo",
                    "url": "https://github.com/example/repo",
                    "coverSource": up_cov,
                },
            },
        ) as r:
            self.assertEqual(r.status, 200)
            posted_link = await r.json()
        self.assertTrue(posted_link["ok"])
        last_link_post = next(c for c in reversed(self.daemon.calls) if c[0] == "POST" and c[1] == "moments")
        self.assertEqual(last_link_post[2]["content"]["kind"], "link")
        self.assertEqual(last_link_post[2]["content"]["cover"], {"source": up_cov})

        # 5) Frontend constraints & hooks in moments.html
        html_src = load_text("moments.html")
        for needle in ("camSheetLink", "resolve_link", "fileShareCoverInput", "shareDraft", "分享链接"):
            self.assertIn(needle, html_src)
        self.assertNotIn("backdrop-filter", html_src)
        self.assertNotIn(".src !== ", html_src)

    async def test_v45_moment_notices_read_sync_and_sse_event(self):
        from bridge.web import load_text

        now_ts = int(time.time())
        self.b.since = float(now_ts - 300)
        self.daemon.notices = [
            {
                "id": "9902", "kind": "comment", "momentId": "10000000000001",
                "from": BOB, "fromName": "Wang", "text": "赞一个",
                "commentId": "502", "replyTo": None,
                "at": now_ts - 10, "unread": True, "relatedToMe": True,
            },
            {
                "id": "9901", "kind": "like", "momentId": "10000000000001",
                "from": ALICE, "fromName": "Alice", "text": "",
                "commentId": None, "replyTo": None,
                "at": now_ts - 60, "unread": True, "relatedToMe": True,
            },
        ]
        owner_init = _make_init_data(self.bot_token, 999)

        # 1) Feed & notices expose unread count and mark_notices_read clears unread
        self.b.web_app.invalidate_all_caches()
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            f45 = await r.json()
        self.assertEqual(f45["unreadNotices"], 2)
        ticket = f45["ticket"]

        async with self.http.post(
            f"{self.base}/moments/feed/data", json={"ticket": ticket, "action": "notices", "unread": True},
        ) as r:
            self.assertEqual(r.status, 200)
            n45 = await r.json()
        self.assertEqual(len(n45["items"]), 2)

        async with self.http.post(
            f"{self.base}/moments/feed/data", json={"ticket": ticket, "action": "mark_notices_read"},
        ) as r:
            self.assertEqual(r.status, 200)
            mres = await r.json()
        self.assertTrue(mres["ok"])
        self.assertEqual(mres["updated"], 2)
        self.assertEqual(mres["upTo"], now_ts - 10)
        self.assertEqual(mres["remoteSync"], "accepted")
        self.assertTrue(all(not n["unread"] for n in self.daemon.notices))

        # Feed now reflects 0 unread notices
        async with self.http.post(f"{self.base}/moments/feed/data", json={"ticket": ticket}) as r:
            self.assertEqual(r.status, 200)
            f_after = await r.json()
        self.assertEqual(f_after["unreadNotices"], 0)

        # 3) `moment_notice.read` SSE event records cutoff and suppresses strictly older stale notices
        cutoff = now_ts + 50
        await self.b.handle_event({
            "cursor": "701",
            "kind": "moment_notice.read",
            "data": {"origin": "remote", "upTo": cutoff, "updated": 2},
        })
        self.assertEqual(self.b._moment_notices_read_up_to, cutoff)

        sent_before = len(self.b.bot.sent)
        # Strictly older than remote read cutoff -> suppressed
        await self.b.handle_event({
            "cursor": "702",
            "kind": "moment_notice.committed",
            "data": {
                "id": "9910", "momentId": "10000000000001", "kind": "like",
                "from": BOB, "fromName": "Wang", "text": "",
                "commentId": None, "replyTo": None,
                "at": cutoff - 5, "unread": True, "relatedToMe": True,
            },
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)

        # Newer than remote read cutoff -> pushed normally
        await self.b.handle_event({
            "cursor": "703",
            "kind": "moment_notice.committed",
            "data": {
                "id": "9911", "momentId": "10000000000001", "kind": "like",
                "from": BOB, "fromName": "Wang", "text": "",
                "commentId": None, "replyTo": None,
                "at": cutoff + 5, "unread": True, "relatedToMe": True,
            },
        })
        self.assertEqual(len(self.b.bot.sent), sent_before + 1)

        # 4) moments.html exposes read-sync hooks without violating template invariants
        html_src = load_text("moments.html")
        for needle in ("mark_notices_read", "markNoticesRead", "notices-read-btn", "全部已读"):
            self.assertIn(needle, html_src)
        self.assertNotIn("backdrop-filter", html_src)
        self.assertNotIn(".src !== ", html_src)

    async def test_v45_moments_channels_streaming_range_proxy_and_live_status(self):
        from bridge.moments import _moment_api_error
        from bridge.web import load_text
        from bridge.wechat import WeChatError

        # 1) Add Channels video post + live/ended Channels Live posts
        video_bytes = b"CHVIDEO-" + (b"0123456789ABCDEF" * 64)  # 1032 bytes
        self.daemon.add_post(
            "10000000000101", BOB,
            text="分享一个视频号",
            kind="channels",
            media=[{"index": 0, "kind": "video", "full": True, "width": 1080, "height": 1920, "durationSeconds": 45.0}],
            share={"kind": "channels", "title": "雪山延时摄影", "source": "风光日记", "url": None},
        )
        self.daemon.media_blobs[("10000000000101", 0)] = (video_bytes, "video/mp4")
        self.daemon.media_etag[("10000000000101", 0)] = '"ch-etag-1"'

        self.daemon.add_post(
            "10000000000102", ALICE,
            text="来看直播",
            kind="channels_live",
            share={
                "kind": "channels_live",
                "title": "晚间音乐会",
                "source": "城市电台",
                "url": None,
                "itemId": "live_999",
                "liveStatus": "live",
            },
        )
        self.daemon.add_post(
            "10000000000103", ALICE,
            text="回放",
            kind="channels_live",
            share={
                "kind": "channels_live",
                "title": "昨日复盘",
                "source": "城市电台",
                "url": None,
                "itemId": "live_998",
                "liveStatus": "ended",
            },
        )

        self.b.web_app.invalidate_all_caches()
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            feed = await r.json()

        p_ch = next(p for p in feed["items"] if p["id"] == "10000000000101")
        p_live = next(p for p in feed["items"] if p["id"] == "10000000000102")
        p_ended = next(p for p in feed["items"] if p["id"] == "10000000000103")
        self.assertEqual(p_ch["media"][0]["kind"], "video")
        self.assertIn("variant=full", p_ch["media"][0]["fullUrl"])
        self.assertEqual(p_live["share"]["liveStatus"], "live")
        self.assertEqual(p_ended["share"]["liveStatus"], "ended")

        ch_full_url = f"http://127.0.0.1:{self.b.web_app.bound_port}{p_ch['media'][0]['fullUrl']}"

        # 2) Native 206 Range streaming passes straight through without buffering into RAM LRU cache
        async with self.http.get(ch_full_url, headers={"Range": "bytes=0-15"}) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.headers.get("Content-Range"), f"bytes 0-15/{len(video_bytes)}")
            self.assertEqual(r.headers.get("ETag"), '"ch-etag-1"')
            self.assertEqual(r.headers.get("Accept-Ranges"), "bytes")
            self.assertEqual(await r.read(), video_bytes[:16])
        self.assertNotIn(("10000000000101", 0, "full"), self.b.web_app._moments_media_cache)

        # 3) Out-of-range request forwards 416 Range Not Satisfiable
        async with self.http.get(ch_full_url, headers={"Range": "bytes=99999-100000"}) as r:
            self.assertEqual(r.status, 416)
            self.assertEqual(r.headers.get("Content-Range"), f"bytes */{len(video_bytes)}")

        # 4) Stale If-Range returns full 200 stream (not incorrectly sliced to 206)
        async with self.http.get(
            ch_full_url, headers={"Range": "bytes=0-15", "If-Range": '"stale-etag"'},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), video_bytes)
        self.assertNotIn(("10000000000101", 0, "full"), self.b.web_app._moments_media_cache)

        # 5) Conditional GET (If-None-Match without Range) forwards 304 Not Modified
        async with self.http.get(ch_full_url, headers={"If-None-Match": '"ch-etag-1"'}) as r:
            self.assertEqual(r.status, 304)
            self.assertEqual(await r.read(), b"")

        # 6) Missing thumb on a large Channels video never buffers full video past the thumb fallback cap
        self.daemon.thumb_missing.add(("10000000000101", 0))
        ch_thumb_url = f"http://127.0.0.1:{self.b.web_app.bound_port}{p_ch['media'][0]['thumbUrl']}"
        try:
            with patch("bridge.webapp.moments._MOMENTS_VIDEO_THUMB_FALLBACK_MAX_BYTES", 64):
                async with self.http.get(ch_thumb_url) as r:
                    self.assertEqual(r.status, 404)
                    self.assertIn("不可用", (await r.json())["error"])
        finally:
            self.daemon.thumb_missing.discard(("10000000000101", 0))

        # 7) v4.5.0 Channels error codes & moments.html liveStatus hooks
        self.assertIn("视频号视频下载失败", _moment_api_error(WeChatError(500, "channels_download_failed", True)))
        self.assertIn("视频号媒体超出大小限制", _moment_api_error(WeChatError(413, "channels_media_too_large", False)))
        self.assertIn("read-state", _moment_api_error(WeChatError(403, "forbidden", False)))

        html_src = load_text("moments.html")
        for needle in ("live-badge", "makeLiveBadge", "直播中", "直播已结束", "share.liveStatus"):
            self.assertIn(needle, html_src)
        self.assertNotIn("backdrop-filter", html_src)
        self.assertNotIn(".src !== ", html_src)

    async def test_v415_moment_pinning_album_and_rpc(self):
        from bridge.web import load_text

        self.daemon.add_post("20001", author="wxid_me", author_name="我", text="最新普通动态", created_at=3000)
        self.daemon.add_post("20002", author="wxid_me", author_name="我", text="旧的置顶动态", created_at=1000, pinned=True)
        self.daemon.add_post("20003", author="wxid_alice", author_name="Alice", text="好友置顶", created_at=1500, pinned=True)
        self.daemon.add_post("20004", author="wxid_alice", author_name="Alice", text="好友最新", created_at=2500)

        init_data = _make_init_data(self.bot_token, 999)
        data_url = f"{self.base}/moments/feed/data"

        # 1) Album first page places pinned posts first (deduplicated) and sets canPin only on own posts
        async with self.http.post(data_url, json={"initData": init_data, "author": "wxid_me", "limit": 10}) as r:
            self.assertEqual(r.status, 200)
            album_me = await r.json()
        self.assertEqual([p["id"] for p in album_me["items"]], ["20002", "20001"])
        self.assertTrue(album_me["items"][0]["pinned"])
        self.assertTrue(album_me["items"][0]["canPin"])
        self.assertFalse(album_me["items"][1]["pinned"])
        self.assertTrue(album_me["items"][1]["canPin"])

        async with self.http.post(data_url, json={"initData": init_data, "author": "wxid_alice", "limit": 10}) as r:
            self.assertEqual(r.status, 200)
            album_alice = await r.json()
        self.assertEqual([p["id"] for p in album_alice["items"]], ["20003", "20004"])
        self.assertTrue(album_alice["items"][0]["pinned"])
        self.assertFalse(album_alice["items"][0]["canPin"])

        # 2) RPC set_pin pins & unpins own post via PATCH /moments/{id} (no Idempotency-Key)
        async with self.http.post(
            data_url, json={"initData": init_data, "action": "set_pin", "momentId": "20001", "pinned": True},
        ) as r:
            self.assertEqual(r.status, 200)
            pinned_res = await r.json()
        self.assertTrue(pinned_res["ok"])
        self.assertTrue(pinned_res["pinned"])
        self.assertTrue(pinned_res["post"]["pinned"])

        async with self.http.post(
            data_url, json={"initData": init_data, "action": "set_pin", "momentId": "20001", "pinned": False},
        ) as r:
            self.assertEqual(r.status, 200)
            unpinned_res = await r.json()
        self.assertTrue(unpinned_res["ok"])
        self.assertFalse(unpinned_res["pinned"])
        self.assertFalse(unpinned_res["post"]["pinned"])

        # 3) Invalid boolean rejected with 400
        async with self.http.post(
            data_url, json={"initData": init_data, "action": "set_pin", "momentId": "20001", "pinned": "yes"},
        ) as r:
            self.assertEqual(r.status, 400)

        # 4) moments.html exposes official-style compact pinned group, apiFetch pinned forwarding, & toggle hooks
        html_src = load_text("moments.html")
        for needle in (
            "album-pinned-group",
            "album-pin-mosaic",
            "album-pin-fold-btn",
            "post-pin-badge",
            "post-pin-btn",
            "set_pin",
            "body.pinned = opts.pinned",
            "取消置顶",
        ):
            self.assertIn(needle, html_src)
        self.assertNotIn("backdrop-filter", html_src)
        self.assertNotIn(".src !== ", html_src)

    def test_moments_lightbox_double_tap_and_pinch_zoom_math_and_syntax(self):
        import re
        import shutil
        import subprocess
        from bridge.web import load_text

        html_src = load_text("moments.html")
        for needle in (
            "toggleLbDoubleTapZoom",
            "zoomLbAroundPoint",
            "clampLbPan",
            "rubberBandLbScale",
            "resetLbZoom",
            "lb-zoomed",
            "lb-anim",
            "gesturestart",
            "touch-action: none",
        ):
            self.assertIn(needle, html_src)
        self.assertNotIn("backdrop-filter", html_src)
        self.assertNotIn(".src !== ", html_src)

        scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html_src)
        self.assertGreaterEqual(len(scripts), 1)
        full_js = scripts[-1].replace("__CFG__", "{}")

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        # 1) Full moments.html JS syntax check via stdin
        syn = subprocess.run(
            [node, "-e", "new Function(require('fs').readFileSync(0, 'utf8'));"],
            input=full_js,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(syn.returncode, 0, syn.stderr)

        # 2) Exercise zoom/pan math: double-tap zoom & restore, focal-point anchoring, pan clamping, rubber-band bounds
        m_zoom = re.search(
            r"(var LB_MIN_SCALE = 1;.*?function isLbControlTarget\(target\) \{.*?\n  \})",
            full_js,
            re.S,
        )
        self.assertIsNotNone(m_zoom)
        harness = (
            """
            var lb = {
              clientWidth: 400, clientHeight: 800,
              classList: { _s: new Set(), toggle(c, on) { if (on) this._s.add(c); else this._s.delete(c); }, remove(c) { this._s.delete(c); }, has(c) { return this._s.has(c); } }
            };
            var lbImg = {
              offsetWidth: 400, offsetHeight: 300, style: { transform: '' },
              classList: { _s: new Set(), toggle(c, on) { if (on) this._s.add(c); else this._s.delete(c); } }
            };
            var window = { innerWidth: 400, innerHeight: 800 };
            """
            + m_zoom.group(1)
            + """
            // Double-tap zooms in around tap point and clamps to viewport
            toggleLbDoubleTapZoom(350, 400);
            if (!(lbScale >= 2.5 && lbScale <= 3.2)) throw new Error('bad double tap scale: ' + lbScale);
            if (!(lbTx < 0)) throw new Error('expected negative tx when tapping right side: ' + lbTx);
            if (lbTy !== 0) throw new Error('expected ty=0 on landscape photo fitting vertically: ' + lbTy);
            if (!lb.classList.has('lb-zoomed')) throw new Error('missing lb-zoomed class');

            // Double-tap again restores smoothly to 1x
            toggleLbDoubleTapZoom(350, 400);
            if (lbScale !== 1 || lbTx !== 0 || lbTy !== 0) throw new Error('failed restore to 1x');
            if (lb.classList.has('lb-zoomed')) throw new Error('lb-zoomed not cleared');

            // Pan clamping keeps edges tight inside viewport
            var c = clampLbPan(3, 9999, 9999);
            if (Math.abs(c.tx - 400) > 0.1 || Math.abs(c.ty - 50) > 0.1) throw new Error('bad clamp ' + JSON.stringify(c));

            // Rubber-band scale limits stay within [0.65, 5.0]
            if (rubberBandLbScale(0.1) < 0.65 || rubberBandLbScale(99) > 5.0) throw new Error('bad rubber band');
            """
        )
        res = subprocess.run([node, "-e", harness], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(res.returncode, 0, res.stderr)

    async def test_v46_moments_media_head_and_expired_error(self):
        from bridge.moments import _moment_api_error
        from bridge.wechat import WeChatError

        video_bytes = b"\x00\x00\x00\x18ftypmp42" + (b"MOMENTS_STREAM_BYTES_" * 8)
        self.daemon.add_post(
            "10000000000201",
            "wxid_alice",
            author_name="Alice",
            text="朋友圈普通视频流",
            kind="video",
            media=[{"index": 0, "kind": "video", "width": 720, "height": 1280, "durationSeconds": 6.0}],
        )
        self.daemon.media_blobs[("10000000000201", 0)] = (video_bytes, "video/mp4")
        self.daemon.media_etag[("10000000000201", 0)] = '"mvid-etag-46"'
        self.b.web_app.invalidate_all_caches()

        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            feed = await r.json()
        p_vid = next(p for p in feed["items"] if p["id"] == "10000000000201")
        full_url = f"http://127.0.0.1:{self.b.web_app.bound_port}{p_vid['media'][0]['fullUrl']}"
        self.daemon.calls.clear()

        # Full HEAD forwards HEAD upstream with authoritative Content-Length and empty body
        async with self.http.head(full_url) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Content-Length"), str(len(video_bytes)))
            self.assertEqual(r.headers.get("Content-Type"), "video/mp4")
            self.assertEqual(r.headers.get("ETag"), '"mvid-etag-46"')
            self.assertEqual(r.headers.get("Accept-Ranges"), "bytes")
            self.assertEqual(await r.read(), b"")

        # Range HEAD forwards HEAD upstream and replies 206 with Content-Range and empty body
        async with self.http.head(full_url, headers={"Range": "bytes=0-15"}) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.headers.get("Content-Range"), f"bytes 0-15/{len(video_bytes)}")
            self.assertEqual(r.headers.get("Content-Length"), "16")
            self.assertEqual(await r.read(), b"")

        media_calls = [c for c in self.daemon.calls if c[1] == "moments/10000000000201/media/0/content"]
        self.assertEqual([c[0] for c in media_calls], ["HEAD", "HEAD"])
        self.assertNotIn(("10000000000201", 0, "full"), self.b.web_app._moments_media_cache)

        # v4.6.0 expired CDN error maps to friendly Moments message
        self.assertIn("已过期", _moment_api_error(WeChatError(410, "media_expired", False)))

    async def test_moment_notice_auto_cleanup_after_one_hour_and_restart_resume(self):
        import asyncio
        import sqlite3
        from bridge.store import Store

        # 1) Default TTL is 1 hour (3600s)
        self.assertEqual(self.b._moment_notice_ttl, 3600.0)

        now_ts = int(time.time())
        self.b.since = float(now_ts - 60)
        self.b._moment_notice_ttl = 0.02

        await self.b.handle_event({
            "cursor": "701", "kind": "moment_notice.committed",
            "data": {
                "id": "9901", "momentId": "10000000000001", "kind": "comment",
                "from": BOB, "fromName": "Wang", "text": "一小时后自动删除",
                "commentId": "901", "replyTo": None,
                "at": now_ts, "unread": True, "relatedToMe": True,
            },
        })
        sent_msg = self.b.bot.sent[-1]
        self.assertTrue(sent_msg.text.endswith("\n\n点击下方按钮在 Mini App 中打开"))
        self.assertFalse(self.b.store.get_moment_notice("9901")["deleted"])

        # Wait past TTL -> bot deletes the notification and records deleted=True while keeping dedup row
        await asyncio.wait_for(asyncio.gather(*list(self.b._notice_tasks)), timeout=2.0)
        self.assertIn(sent_msg.id, self.b.bot.deleted)
        rec = self.b.store.get_moment_notice("9901")
        self.assertIsNotNone(rec)
        self.assertTrue(rec["deleted"])

        # Replay of the same notice is still deduplicated (does not re-send)
        sent_count = len(self.b.bot.sent)
        await self.b.handle_event({
            "cursor": "701", "kind": "moment_notice.committed",
            "data": {
                "id": "9901", "momentId": "10000000000001", "kind": "comment",
                "from": BOB, "fromName": "Wang", "text": "一小时后自动删除",
                "commentId": "901", "replyTo": None,
                "at": now_ts, "unread": True, "relatedToMe": True,
            },
        })
        self.assertEqual(len(self.b.bot.sent), sent_count)

        # Subsequent moment_notice.removed does NOT try to edit an already-deleted message
        edits_before = len(self.b.bot.edited)
        await self.b.handle_event({
            "cursor": "702", "kind": "moment_notice.removed",
            "data": {"id": "9901", "momentId": "10000000000001", "commentId": "901"},
        })
        self.assertEqual(len(self.b.bot.edited), edits_before)
        self.assertTrue(self.b.store.get_moment_notice("9901")["removed"])

        # 2) Restart recovery (`_resume_moment_notice_cleanups`) deletes expired uncleaned notices and skips deleted ones
        self.b._moment_notice_ttl = 3600.0
        self.b.store.save_moment_notice("9902", "10000000000001", "", 999, 88002, "expired-pending")
        self.b.store.db.execute("UPDATE moment_notices SET created_at=? WHERE notice_id='9902'", (now_ts - 3700,))
        self.b.store.save_moment_notice("9903", "10000000000001", "", 999, 88003, "already-deleted")
        self.b.store.db.execute("UPDATE moment_notices SET created_at=? WHERE notice_id='9903'", (now_ts - 3700,))
        self.b.store.mark_moment_notice_deleted("9903")

        self.b.bot.deleted.clear()
        self.b._resume_moment_notice_cleanups()
        await asyncio.wait_for(asyncio.gather(*list(self.b._notice_tasks)), timeout=2.0)
        self.assertIn(88002, self.b.bot.deleted)
        self.assertNotIn(88003, self.b.bot.deleted)
        self.assertTrue(self.b.store.get_moment_notice("9902")["deleted"])

        # 3) Legacy SQLite DB without `deleted` column migrates cleanly on Store open
        legacy_db = Path(self.tmp.name) / "legacy_moment_notices.db"
        conn = sqlite3.connect(legacy_db)
        conn.execute(
            "CREATE TABLE moment_notices ("
            "notice_id TEXT PRIMARY KEY, moment_id TEXT NOT NULL, comment_id TEXT NOT NULL DEFAULT '', "
            "tg_chat INTEGER NOT NULL, tg_msg INTEGER NOT NULL, tg_text TEXT NOT NULL DEFAULT '', "
            "removed INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL)"
        )
        conn.execute(
            "INSERT INTO moment_notices VALUES('leg1', 'm1', '', 999, 77001, 'old', 0, ?)",
            (now_ts - 100,),
        )
        conn.commit()
        conn.close()
        migrated = Store(legacy_db)
        try:
            leg = migrated.get_moment_notice("leg1")
            self.assertIsNotNone(leg)
            self.assertFalse(leg["deleted"])
            self.assertEqual([r["notice_id"] for r in migrated.pending_moment_notices()], ["leg1"])
            migrated.mark_moment_notice_deleted("leg1")
            self.assertTrue(migrated.get_moment_notice("leg1")["deleted"])
            self.assertEqual(migrated.pending_moment_notices(), [])
        finally:
            migrated.close()

    def test_moments_comment_composer_sync_focus_and_scroll_alignment(self):
        import re
        import shutil
        import subprocess
        from bridge.web import load_text

        html_src = load_text("moments.html")
        self.assertIn("syncComposerViewport", html_src)
        self.assertIn("alignComposerTarget", html_src)
        self.assertIn("viewport_changed", html_src)
        self.assertIn("composerInput.focus({preventScroll: true})", html_src)
        self.assertNotIn("setTimeout(function () { try { composerInput.focus(); } catch (e) {} }", html_src)

        scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html_src)
        self.assertGreaterEqual(len(scripts), 1)
        full_js = scripts[-1].replace("__CFG__", "{}")

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        m_comp = re.search(
            r"(  var composerAlignTimers = \[\];.*?  function onMomentComment\(post, replyTo, anchorEl\) \{.*?\n  \})",
            full_js,
            re.S,
        )
        self.assertIsNotNone(m_comp)

        harness = r"""
const assert = require('assert');
let scrollY = 1200;
let layoutH = 760;
let baseDocH = 5000;
let focusCalls = [];
let blurCalls = 0;
let closePopCalls = 0;
let padBottomPx = 0;
let vv = { offsetTop: 0, offsetLeft: 0, height: 760, width: 390, _l: {}, addEventListener(k, fn) { (this._l[k] = this._l[k] || []).push(fn); } };
let winListeners = {};

const window = {
  innerHeight: 760,
  visualViewport: vv,
  addEventListener(k, fn) { (winListeners[k] = winListeners[k] || []).push(fn); },
  scrollTo(_x, y) {
    const maxY = Math.max(0, (baseDocH + padBottomPx) - layoutH);
    scrollY = Math.max(0, Math.min(maxY, y));
  }
};
const document = {
  documentElement: {
    get clientHeight() { return layoutH; },
    get scrollHeight() { return baseDocH + padBottomPx; }
  }
};
function scrollTopNow() { return scrollY; }
function requestAnimationFrame(fn) { return setTimeout(fn, 0); }
function cancelAnimationFrame(id) { clearTimeout(id); }
function newClientKey(p) { return p + '-1'; }
function closePop() { closePopCalls++; }

const classes = new Set();
const composerMask = {
  hidden: true,
  style: {},
  classList: {
    toggle(c, on) { if (on) classes.add(c); else classes.delete(c); },
    remove(c) { classes.delete(c); },
    contains(c) { return classes.has(c); }
  }
};
const composerBar = {
  height: 52,
  getBoundingClientRect() {
    const top = Math.max(0, Math.round(vv.offsetTop)) + Math.round(vv.height) - this.height;
    return { top, bottom: top + this.height, height: this.height };
  }
};
const composerInput = {
  value: '',
  placeholder: '',
  style: {},
  get offsetHeight() { return 36; },
  focus(opts) { focusCalls.push({ hiddenAtFocus: composerMask.hidden, opts }); },
  blur() { blurCalls++; }
};
const composerSend = { disabled: true, textContent: '发送' };
const navbar = { getBoundingClientRect() { return { bottom: 46 }; } };
const appShell = {
  style: {
    set paddingBottom(v) { padBottomPx = parseInt(v, 10) || 0; },
    get paddingBottom() { return padBottomPx ? padBottomPx + 'px' : ''; }
  }
};
const postDocBottom = { p1: 1900, p2: 1520, last: 4960 };
function makeEl(docBottom) {
  return {
    isConnected: true,
    getBoundingClientRect() { return { bottom: docBottom - scrollY, top: docBottom - 400 - scrollY }; }
  };
}
const feedEl = {
  querySelector(sel) {
    const m = /data-post-id="([^"]+)"/.exec(sel);
    return m && postDocBottom[m[1]] ? makeEl(postDocBottom[m[1]]) : null;
  }
};
let composerCtx = null;
""" + m_comp.group(1) + r"""

// 1) Clicking comment focuses synchronously BEFORE any timer fires, with composerMask already visible
onMomentComment({ id: 'p1' }, null, makeEl(postDocBottom.p1));
assert.strictEqual(focusCalls.length, 1, 'focus must run synchronously inside click gesture');
assert.strictEqual(focusCalls[0].hiddenAtFocus, false, 'composerMask must be visible before focus()');
assert.deepStrictEqual(focusCalls[0].opts, { preventScroll: true });
assert.strictEqual(closePopCalls, 1);

// 2) Simulate iOS keyboard opening (viewport shrinks to 440) AND WKWebView jumping scrollY +650px down
layoutH = 440;
window.innerHeight = 440;
vv.height = 440;
scrollY = 1850; // post p1 (docBottom=1900) jumped up near top, other posts shown
onComposerViewportChange();
// barRect.top = 440 - 52 = 388, gap = 6 -> desiredBottom = 382 -> targetY = 1900 - 382 = 1518
assert.strictEqual(scrollY, 1518, 'must recover from WKWebView jump and align post bottom right above composer bar');
assert.strictEqual(postDocBottom.p1 - scrollY, 382);

// 3) Simulate another involuntary WKWebView scroll jump during guard window -> corrected back
scrollY = 2100;
alignComposerTarget();
assert.strictEqual(scrollY, 1518);

// 4) Safari Mode 2: window.innerHeight stays 760 while visualViewport shrinks to 440 with offsetTop=40
closeComposer();
assert.strictEqual(blurCalls, 1);
assert.strictEqual(composerMask.hidden, true);
assert.strictEqual(padBottomPx, 0);

layoutH = 760;
window.innerHeight = 760;
vv.height = 760;
vv.offsetTop = 0;
scrollY = 1200;
onMomentComment({ id: 'p2' }, null, makeEl(postDocBottom.p2)); // p2 bottom at 320px (already above bar!)
vv.height = 440;
vv.offsetTop = 40;
scrollY = 1900; // WKWebView jump
onComposerViewportChange();
assert.strictEqual(composerMask.style.top, '40px');
assert.strictEqual(composerMask.style.height, '440px');
assert.strictEqual(composerMask.classList.contains('kb-open'), true);
assert.strictEqual(scrollY, 1200, 'post already above bar stays at openedScrollY instead of jumping away');

// 5) Replying to a specific comment on the very last post adds temporary bottom padding and cleans up on close
closeComposer();
vv.height = 760;
vv.offsetTop = 0;
layoutH = 760;
window.innerHeight = 760;
scrollY = 4240; // already at maxScroll (5000 - 760)
onMomentComment({ id: 'last' }, { id: 'c1', name: '小王' }, makeEl(postDocBottom.last));
vv.height = 440; // keyboard covers bottom in Mode 2 (layoutH still 760)
onComposerViewportChange();
// barRect.top = 388, reply gap = 10 -> desiredBottom = 378 -> targetY = 4960 - 378 = 4582 (> 4240)
assert.strictEqual(scrollY, 4582, 'last post scrolls above keyboard using temporary bottom padding');
assert.ok(padBottomPx > 0, 'temporary bottom padding applied');
closeComposer();
assert.strictEqual(padBottomPx, 0, 'temporary bottom padding cleaned up on close');
assert.strictEqual(composerMask.style.height, '');
process.exit(0);
"""
        res = subprocess.run(
            [node, "-e", harness],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    async def test_moments_media_stream_client_disconnect_connection_error_no_server_error_log(self):
        # 192 KiB > aiohttp StreamWriter LIMIT (64 KiB), ensuring resp.write() invokes drain().
        video_bytes = b"0123456789ABCDEF" * 12288
        self.daemon.add_post(
            "10000000000299", BOB,
            text="流式断连回归测试",
            kind="channels",
            media=[{"index": 0, "kind": "video", "full": True, "width": 720, "height": 1280, "durationSeconds": 15.0}],
            share={"kind": "channels", "title": "断连测试", "source": "测试号", "url": None},
        )
        self.daemon.media_blobs[("10000000000299", 0)] = (video_bytes, "video/mp4")
        self.daemon.media_etag[("10000000000299", 0)] = '"ch-etag-reset"'

        self.b.web_app.invalidate_all_caches()
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            feed = await r.json()
        p_ch = next(p for p in feed["items"] if p["id"] == "10000000000299")
        ch_full_url = f"http://127.0.0.1:{self.b.web_app.bound_port}{p_ch['media'][0]['fullUrl']}"

        # 1) 206 Range streaming client disconnect raising aiohttp ConnectionError("Connection lost")
        with _AiohttpDrainResetProbe() as probe:
            try:
                async with self.http.get(ch_full_url, headers={"Range": f"bytes=0-{len(video_bytes) - 1}"}) as r:
                    await r.read()
            except aiohttp.ClientError:
                pass
            await asyncio.sleep(0.03)
        self.assertGreater(probe.triggered, 0)
        self.assertEqual(probe.server_errors, [], f"unexpected aiohttp.server ERROR: {probe.server_errors}")

        # 2) HEAD request client disconnect before prepare() sends response headers
        with _AiohttpDrainResetProbe(on_prepare=True) as probe:
            try:
                async with self.http.head(ch_full_url) as r:
                    await r.read()
            except aiohttp.ClientError:
                pass
            await asyncio.sleep(0.03)
        self.assertGreater(probe.triggered, 0)
        self.assertEqual(probe.server_errors, [], f"unexpected aiohttp.server ERROR on HEAD: {probe.server_errors}")

        # 3) Server remains healthy for subsequent Range requests
        async with self.http.get(ch_full_url, headers={"Range": "bytes=0-31"}) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(await r.read(), video_bytes[:32])

    async def test_moments_real_cover_signature_cache_invalidation_and_upload(self):
        cover_v1 = b"\xff\xd8\xff\xe0" + b"fake-jpeg-cover-v1"
        cover_v2 = b"\x89PNG\r\n\x1a\n" + b"fake-png-cover-v2"
        self.daemon.self_wxid = "wxid_me"
        self.daemon.own_cover = (cover_v1, "image/jpeg")
        self.daemon.own_cover_offset = 2500
        self.daemon.own_cover_revision = "rev-init"
        self.daemon.own_profile_override = {"nickname": "我的昵称", "signature": "生活愉快[微笑]"}
        self.daemon.contacts[BOB] = {
            "id": BOB, "displayName": "Bob", "nickname": "Bob", "signature": "海内存知己[愉快]",
        }

        owner_init = _make_init_data(self.bot_token, 999)
        # 1) Feed returns real coverUrl, offset, revision, emoji-rendered signature, and canEditCover=True
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            feed = await r.json()
        prof = feed["profile"]
        self.assertEqual(prof["name"], "我的昵称")
        self.assertEqual(prof["signature"], "生活愉快🙂")
        self.assertEqual(prof["coverOffset"], 2500)
        self.assertEqual(prof["coverRevision"], "rev-init")
        self.assertTrue(prof["canEditCover"])
        self.assertIn("/moments/feed/cover?ticket=", prof["coverUrl"])
        self.assertIn("v=rev-init", prof["coverUrl"])

        # 2) GET /moments/feed/cover requires valid ticket, serves bytes, and caches by revision
        cover_url = f"http://127.0.0.1:{self.b.web_app.bound_port}{prof['coverUrl']}"
        async with self.http.get(f"{self.base}/moments/feed/cover?ticket=bad") as r:
            self.assertEqual(r.status, 403)
        async with self.http.get(cover_url) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Content-Type"), "image/jpeg")
            self.assertIn("immutable", r.headers.get("Cache-Control", ""))
            self.assertEqual(await r.read(), cover_v1)
        async with self.http.get(cover_url) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(await r.read(), cover_v1)
        self.assertEqual(self.daemon.cover_get_requests, 1)

        # 3) Remote sync contact.updated for own wxid invalidates cover cache (#1313)
        self.b.web_app.invalidate_contact("wxid_me")
        async with self.http.get(cover_url) as r:
            self.assertEqual(r.status, 200)
        self.assertEqual(self.daemon.cover_get_requests, 2)

        # 4) Friend album returns friend signature, no own coverUrl, canEditCover=False
        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"initData": owner_init, "author": BOB},
        ) as r:
            self.assertEqual(r.status, 200)
            friend_album = await r.json()
        fprof = friend_album["profile"]
        self.assertEqual(fprof["signature"], "海内存知己😊")
        self.assertEqual(fprof["coverUrl"], "")
        self.assertFalse(fprof["canEditCover"])

        # 5) POST /moments/feed/cover validates input and uploads new cover with vertical offset
        ticket = feed["ticket"]
        auth_headers = {"X-Moments-Ticket": ticket, "X-Moments-Init-Data": owner_init}
        async with self.http.post(f"{self.base}/moments/feed/cover", data=b"not-an-image", headers=auth_headers) as r:
            self.assertEqual(r.status, 400)
        async with self.http.post(
            f"{self.base}/moments/feed/cover?offset=9.9",
            data=cover_v2,
            headers={**auth_headers, "Content-Type": "image/png"},
        ) as r:
            self.assertEqual(r.status, 400)
        async with self.http.post(
            f"{self.base}/moments/feed/cover?offset=-0.4",
            data=cover_v2,
            headers={**auth_headers, "Content-Type": "image/png"},
        ) as r:
            self.assertEqual(r.status, 200)
            up = await r.json()
        self.assertTrue(up["ok"])
        self.assertEqual(up["coverOffset"], -4000)
        self.assertEqual(up["coverRevision"], "rev-1")
        self.assertIn("v=rev-1", up["coverUrl"])
        self.assertEqual(self.daemon.cover_uploads[-1], (cover_v2, "image/png", "-0.4"))

        # Next GET for new coverUrl fetches updated PNG bytes from daemon
        new_cover_url = f"http://127.0.0.1:{self.b.web_app.bound_port}{up['coverUrl']}"
        async with self.http.get(new_cover_url) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Content-Type"), "image/png")
            self.assertEqual(await r.read(), cover_v2)

        # 6) Verify coverOffsetPercent JS helper & moments.html cover/signature DOM hooks via Node
        import shutil
        import subprocess
        node = shutil.which("node")
        if node:
            html_text = Path("bridge/web/moments.html").read_text(encoding="utf-8")
            self.assertIn('id="coverPhoto"', html_text)
            self.assertIn('id="coverSignature"', html_text)
            self.assertIn('id="coverSheetMask"', html_text)
            self.assertIn('id="coverCropMask"', html_text)
            self.assertNotIn('id="navBrandPill"', html_text)
            self.assertIn('fetchpriority="high"', html_text)
            m = __import__("re").search(r"function coverOffsetPercent\(offset\)\s*\{[^}]+\}", html_text)
            self.assertIsNotNone(m)
            js_check = m.group(0) + """
const assert = require('assert');
assert.strictEqual(coverOffsetPercent(-10000), 0);
assert.strictEqual(coverOffsetPercent(0), 50);
assert.strictEqual(coverOffsetPercent(10000), 100);
assert.strictEqual(coverOffsetPercent(2500), 63);
assert.strictEqual(coverOffsetPercent(-3500), 33);
assert.strictEqual(coverOffsetPercent(99999), 100);
assert.strictEqual(coverOffsetPercent(-99999), 0);
assert.strictEqual(coverOffsetPercent(NaN), 50);
"""
            res = subprocess.run([node, "-e", js_check], capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

    async def test_own_avatar_fast_path_bypasses_friend_semaphore_and_prewarms_hero(self):
        own_png = b"\x89PNG\r\n\x1a\n" + b"fast-own-avatar-v1"
        own_png_v2 = b"\x89PNG\r\n\x1a\n" + b"fast-own-avatar-v2"
        cover_jpg = b"\xff\xd8\xff\xe0" + b"fast-cover-bytes"
        self.daemon.self_wxid = "wxid_me"
        self.daemon.own_avatar = (own_png, "image/png")
        self.daemon.own_avatar_revision = "av-rev-1"
        self.daemon.own_cover = (cover_jpg, "image/jpeg")
        self.daemon.own_cover_revision = "cov-rev-1"
        self.b.web_app.invalidate_all_caches()
        self.daemon.own_avatar_get_requests = 0
        self.daemon.cover_get_requests = 0
        self.daemon.avatar_refresh_requests.clear()

        # 1) Serving the HTML shell prewarms own avatar & cover in RAM before /data is even requested
        async with self.http.get(f"{self.base}/moments/feed") as r:
            self.assertEqual(r.status, 200)
        if self.b.web_app._own_hero_prewarm_task is not None:
            await self.b.web_app._own_hero_prewarm_task
        self.assertEqual(self.daemon.own_avatar_get_requests, 1)
        self.assertEqual(self.daemon.cover_get_requests, 1)
        self.assertEqual(self.daemon.avatar_refresh_requests, [])

        # 2) Feed profile carries avatarRevision (?v=av-rev-1) and serves straight from RAM with immutable caching
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            feed = await r.json()
        av_url = feed["profile"]["avatarUrl"]
        self.assertIn("v=av-rev-1", av_url)
        full_av_url = f"http://127.0.0.1:{self.b.web_app.bound_port}{av_url}"
        async with self.http.get(full_av_url) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Content-Type"), "image/png")
            self.assertIn("immutable", r.headers.get("Cache-Control", ""))
            self.assertEqual(await r.read(), own_png)
        # Served from prewarmed cache without any extra daemon hit
        self.assertEqual(self.daemon.own_avatar_get_requests, 1)

        # 3) Remote sync contact.updated invalidates own avatar cache & bypasses saturated friend semaphore
        self.daemon.own_avatar = (own_png_v2, "image/png")
        self.b.web_app.invalidate_contact("wxid_me")
        # Saturate all 8 friend avatar semaphore slots to prove own avatar is never starved
        acquired = []
        for _ in range(8):
            await self.b.web_app._avatar_slots.acquire()
            acquired.append(True)
        try:
            got = await asyncio.wait_for(self.b.web_app._get_own_avatar(ver="av-rev-2"), timeout=1.0)
            self.assertEqual(got, (own_png_v2, "image/png"))
        finally:
            for _ in acquired:
                self.b.web_app._avatar_slots.release()
        self.assertEqual(self.daemon.own_avatar_get_requests, 2)
        self.assertEqual(self.daemon.avatar_refresh_requests, [])

    async def test_moments_ssrf_via_proxy_cover_url_413_singleflight_budget_and_etag_304(self):
        from unittest.mock import AsyncMock
        from bridge.webapp.moments import _MOMENT_SHARE_DRAFT_MAX_BYTES, _validate_public_url

        # 1) SSRF guard validates hosts & local DNS even when via_proxy=True
        for bad in (
            "http://127.0.0.1/secret",
            "http://localhost/admin",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://printer.local/status",
            "http://169.254.169.254/latest/meta-data/",
        ):
            clean, err = await _validate_public_url(bad, via_proxy=True)
            self.assertEqual(clean, "", bad)
            self.assertTrue(err, bad)

        loop = asyncio.get_running_loop()
        fake_private_dns = [(2, 1, 6, "", ("10.0.0.5", 443))]
        with patch.object(loop, "getaddrinfo", new=AsyncMock(return_value=fake_private_dns)):
            clean, err = await _validate_public_url("https://rebind.example.com/a", via_proxy=True)
            self.assertEqual(clean, "")
            self.assertIn("内网", err)

        # 2) create_post rejects private/internal coverUrl before forwarding to daemon
        owner_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            feed = await r.json()
        ticket = feed["ticket"]

        for bad_cover in (
            "http://127.0.0.1:6174/v1/status",
            "http://169.254.169.254/latest/meta-data/",
            "file:///etc/passwd",
        ):
            async with self.http.post(
                f"{self.base}/moments/feed/data",
                json={
                    "ticket": ticket,
                    "action": "create_post",
                    "content": {
                        "kind": "link",
                        "title": "SSRF test",
                        "url": "https://example.com/post",
                        "coverUrl": bad_cover,
                    },
                },
            ) as r:
                self.assertEqual(r.status, 400, bad_cover)

        # 3) /moments/{eid}/data allows >64 KiB JSON (up to 256 KiB) and rejects >256 KiB with clean 413
        mid_body = json.dumps({"ticket": ticket, "action": "notices", "pad": "a" * (80 * 1024)}).encode("utf-8")
        async with self.http.post(
            f"{self.base}/moments/feed/data",
            data=mid_body,
            headers={"Content-Type": "application/json"},
        ) as r:
            self.assertEqual(r.status, 200)

        huge_body = json.dumps({"ticket": ticket, "pad": "a" * (270 * 1024)}).encode("utf-8")
        async with self.http.post(
            f"{self.base}/moments/feed/data",
            data=huge_body,
            headers={"Content-Type": "application/json"},
        ) as r:
            self.assertEqual(r.status, 413)
            self.assertIn("过大", (await r.json())["error"])

        # 4) Singleflight name deduplication across concurrent lookups
        calls: list[str] = []

        async def slow_name(uid: str | None, fallback: str | None = None) -> str:
            calls.append(str(uid))
            await asyncio.sleep(0.02)
            return f"Name({uid})"

        shared_cache: dict = {}
        with patch.object(self.b, "_moment_person_name", side_effect=slow_name):
            res = await asyncio.gather(*(
                self.b.web_app._resolve_moment_name(shared_cache, "wxid_same")
                for _ in range(8)
            ))
        self.assertEqual(res, ["Name(wxid_same)"] * 8)
        self.assertEqual(calls, ["wxid_same"])

        # 5) _moments_share_drafts enforces total byte budget cap
        self.b.web_app._moments_share_drafts.clear()
        self.b.web_app._moments_share_draft_bytes = 0
        chunk_img = b"\xff\xd8\xff\xe0" + b"0" * (9 * 1024 * 1024)
        dids = [
            self.b.web_app.create_moments_share_draft(
                url=f"https://example.com/{i}", title=f"T{i}", cover_bytes=chunk_img,
            )
            for i in range(5)
        ]
        self.assertLessEqual(self.b.web_app._moments_share_draft_bytes, _MOMENT_SHARE_DRAFT_MAX_BYTES)
        self.assertNotIn(dids[0], self.b.web_app._moments_share_drafts)
        self.assertIn(dids[-1], self.b.web_app._moments_share_drafts)
        self.b.web_app._moments_share_drafts.clear()
        self.b.web_app._moments_share_draft_bytes = 0

        # 6) Moments avatar and cover return strong ETag and 304 Not Modified on If-None-Match
        own_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
        self.daemon.own_avatar = (own_png, "image/png")
        self.daemon.own_cover = (own_png, "image/png")
        self.b.web_app._own_avatar_cache = None
        self.b.web_app._own_cover_cache = None
        self.b._self_wxid = "wxid_me"
        for ep in (
            f"{self.base}/moments/feed/avatar/wxid_me?ticket={ticket}",
            f"{self.base}/moments/feed/cover?ticket={ticket}",
        ):
            async with self.http.get(ep) as r1:
                self.assertEqual(r1.status, 200)
                etag = r1.headers.get("ETag", "")
                self.assertTrue(etag.startswith('"') and etag.endswith('"'))
            async with self.http.get(ep, headers={"If-None-Match": etag}) as r2:
                self.assertEqual(r2.status, 304)
                self.assertEqual(r2.headers.get("ETag"), etag)

    async def test_tightened_webapp_cache_caps_and_share_draft_idle_expiry(self):
        from bridge.webapp import favorites as fav_mod
        from bridge.webapp import history as hist_mod
        from bridge.webapp import media as media_mod
        from bridge.webapp import moments as mom_mod

        self.assertEqual(mom_mod._MOMENTS_MEDIA_CACHE_MAX_BYTES, 16 * 1024 * 1024)
        self.assertEqual(mom_mod._MOMENT_SHARE_DRAFT_MAX_BYTES, 12 * 1024 * 1024)
        self.assertEqual(fav_mod._FAV_MEDIA_CACHE_MAX_BYTES, 8 * 1024 * 1024)
        self.assertEqual(hist_mod._HISTORY_STICKER_CACHE_MAX_BYTES, 4 * 1024 * 1024)
        self.assertEqual(media_mod._AVATAR_CACHE_MAX, 256)

        app = self.b.web_app
        app._moments_share_drafts.clear()
        app._moments_share_draft_bytes = 0
        cover = b"\xff\xd8\xff\xe0" + b"a" * 500
        did = app.create_moments_share_draft(url="https://example.com/share", title="Share", cover_bytes=cover)
        draft = app._moments_share_drafts[did]
        created = draft["createdAt"]
        self.assertIsInstance(created, float)
        self.assertEqual(app._moments_share_draft_bytes, len(cover))

        app._last_web_access_at = created + 1850.0
        await app.prune_idle_caches(idle_seconds=600.0, now=created + 1850.0)
        self.assertNotIn(did, app._moments_share_drafts)
        self.assertEqual(app._moments_share_draft_bytes, 0)

    async def test_v411_moments_feed_status_wakeup_pill_auto_read_and_legacy_fallback(self):
        import re
        import shutil
        import subprocess
        from bridge.core import _event_session_key
        from bridge.web import load_text

        # 1) SSE session key serializes moment_feed.updated and moment_feed.read together
        self.assertEqual(
            _event_session_key({"kind": "moment_feed.updated", "data": {"latestMomentId": "300"}}),
            _event_session_key({"kind": "moment_feed.read", "data": {"origin": "remote", "upTo": 100, "cleared": True}}),
        )

        now_ts = int(time.time())
        self.daemon.add_post("10000000000100", ALICE, author_name="Alice", text="旧动态", created_at=now_ts - 600)
        self.daemon.feed_indicator = {
            "hasUnread": True,
            "latestMomentId": "10000000000200",
            "author": BOB,
            "createdAt": now_ts - 30,
            "lastReadAt": now_ts - 600,
        }
        owner_init = _make_init_data(self.bot_token, 999)

        # 2) moment_feed.updated stores wakeup hint without pushing any Telegram chat message
        sent_before = len(self.b.bot.sent)
        await self.b.handle_event({
            "cursor": "801",
            "kind": "moment_feed.updated",
            "data": {
                "latestMomentId": "10000000000200",
                "author": BOB,
                "authorName": "老王同步名",
                "createdAt": now_ts - 30,
            },
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)

        # 3) Cached Feed load (refresh=False) when latestMomentId is NOT in page 1:
        #    returns feedUpdate, skips unnecessary moment-notices call (unreadNoticeCount==0), does NOT mark read
        self.daemon.calls.clear()
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            f1 = await r.json()
        ticket = f1["ticket"]
        self.assertTrue(f1["feedStatusSupported"])
        self.assertEqual(f1["unreadNotices"], 0)
        fu = f1["feedUpdate"]
        self.assertIsInstance(fu, dict)
        self.assertTrue(fu["hasUnread"])
        self.assertEqual(fu["latestMomentId"], "10000000000200")
        self.assertEqual(fu["author"], BOB)
        self.assertTrue(fu["authorName"])
        self.assertTrue(fu["authorAvatarUrl"])
        self.assertTrue(self.daemon.feed_indicator["hasUnread"])
        self.assertFalse(any(ep == "moments/read" for _, ep, _ in self.daemon.calls))
        self.assertFalse(any(ep == "moment-notices" for _, ep, _ in self.daemon.calls))

        # Author avatar in feedUpdate is authorized for this Mini App session
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{fu['authorAvatarUrl']}") as rav:
            self.assertEqual(rav.status, 200)

        # 4) Lightweight feed_status poll reads local /moments/status without querying GET /moments
        self.daemon.calls.clear()
        async with self.http.post(
            f"{self.base}/moments/feed/data", json={"ticket": ticket, "action": "feed_status"},
        ) as r:
            self.assertEqual(r.status, 200)
            st = await r.json()
        self.assertTrue(st["supported"])
        self.assertEqual(st["feedUpdate"]["latestMomentId"], "10000000000200")
        self.assertEqual(st["unreadNotices"], 0)
        self.assertTrue(any(ep == "moments/status" for _, ep, _ in self.daemon.calls))
        self.assertFalse(any(ep == "moments" for _, ep, _ in self.daemon.calls))

        # 5) Explicit refresh (refresh=True) fetches fresh page 1 and marks feed read with upTo=createdAt
        self.daemon.add_post("10000000000200", BOB, author_name="Bob", text="刚发的动态", created_at=now_ts - 30)
        self.daemon.posts.sort(key=lambda p: int(p["createdAt"]), reverse=True)
        self.daemon.calls.clear()
        async with self.http.post(
            f"{self.base}/moments/feed/data", json={"ticket": ticket, "refresh": True},
        ) as r:
            self.assertEqual(r.status, 200)
            f2 = await r.json()
        self.assertIsNone(f2["feedUpdate"])
        self.assertFalse(self.daemon.feed_indicator["hasUnread"])
        read_calls = [body for _, ep, body in self.daemon.calls if ep == "moments/read"]
        self.assertEqual(len(read_calls), 1)
        self.assertEqual(read_calls[0], {"upTo": now_ts - 30})

        # 6) Cached Feed load when page 1 ALREADY contains latestMomentId auto-marks read
        self.daemon.feed_indicator = {
            "hasUnread": True,
            "latestMomentId": "10000000000200",
            "author": BOB,
            "createdAt": now_ts - 30,
            "lastReadAt": now_ts - 600,
        }
        self.daemon.calls.clear()
        async with self.http.post(
            f"{self.base}/moments/feed/data", json={"ticket": ticket, "refresh": False},
        ) as r:
            self.assertEqual(r.status, 200)
            f3 = await r.json()
        self.assertIsNone(f3["feedUpdate"])
        self.assertFalse(self.daemon.feed_indicator["hasUnread"])

        # 7) Remote moment_feed.read clears wakeup state and suppresses older stale updates
        await self.b.handle_event({
            "cursor": "802",
            "kind": "moment_feed.updated",
            "data": {
                "latestMomentId": "10000000000300",
                "author": ALICE,
                "authorName": "Alice",
                "createdAt": now_ts + 10,
            },
        })
        self.assertIsNotNone(self.b._moment_feed_wakeup)
        await self.b.handle_event({
            "cursor": "803",
            "kind": "moment_feed.read",
            "data": {"origin": "remote", "upTo": now_ts + 20, "cleared": True},
        })
        self.assertIsNone(self.b._moment_feed_wakeup)
        # Stale older update is ignored
        await self.b.handle_event({
            "cursor": "804",
            "kind": "moment_feed.updated",
            "data": {
                "latestMomentId": "10000000000299",
                "author": ALICE,
                "authorName": "Alice",
                "createdAt": now_ts + 5,
            },
        })
        self.assertIsNone(self.b._moment_feed_wakeup)

        # 8) When unreadNoticeCount > 0 on v4.11.0, feed_status fetches limit=1 notice for avatar only
        self.daemon.notices = [
            {
                "id": "9951", "kind": "like", "momentId": "10000000000200",
                "from": ALICE, "fromName": "Alice", "text": "",
                "commentId": None, "replyTo": None,
                "at": now_ts - 5, "unread": True, "relatedToMe": True,
            },
            {
                "id": "9950", "kind": "like", "momentId": "10000000000200",
                "from": BOB, "fromName": "Bob", "text": "",
                "commentId": None, "replyTo": None,
                "at": now_ts - 15, "unread": True, "relatedToMe": True,
            },
        ]
        self.daemon.calls.clear()
        async with self.http.post(
            f"{self.base}/moments/feed/data", json={"ticket": ticket, "action": "feed_status"},
        ) as r:
            self.assertEqual(r.status, 200)
            st_n = await r.json()
        self.assertEqual(st_n["unreadNotices"], 2)
        self.assertTrue(st_n["latestNoticeAvatarUrl"])
        notice_calls = [p for _, ep, p in self.daemon.calls if ep == "moment-notices"]
        self.assertEqual(len(notice_calls), 1)
        self.assertEqual(notice_calls[0].get("limit"), "1")

        # 9) Legacy daemon (<= v4.10.1 returning 400 invalid_moments_request on /moments/status) degrades cleanly
        self.daemon.moments_status_error = (400, "invalid_moments_request")
        async with self.http.post(
            f"{self.base}/moments/feed/data", json={"ticket": ticket, "refresh": False},
        ) as r:
            self.assertEqual(r.status, 200)
            f_old = await r.json()
        self.assertFalse(f_old["feedStatusSupported"])
        self.assertIsNone(f_old["feedUpdate"])
        self.assertEqual(f_old["unreadNotices"], 2)

        async with self.http.post(
            f"{self.base}/moments/feed/data", json={"ticket": ticket, "action": "feed_status"},
        ) as r:
            self.assertEqual(r.status, 200)
            st_old = await r.json()
        self.assertFalse(st_old["supported"])
        self.assertIsNone(st_old["feedUpdate"])
        self.daemon.moments_status_error = None

        # 10) Client validation for mark_moments_read rejects non-positive up_to
        with self.assertRaises(ValueError):
            await self.b.wx.mark_moments_read(up_to=0)

        # 11) moments.html compiles cleanly and preserves template invariants
        html_src = load_text("moments.html")
        self.assertNotIn("backdrop-filter", html_src)
        self.assertNotIn(".src !== ", html_src)
        for needle in ("feedPillWrap", "feed_status", "pollFeedStatus"):
            self.assertIn(needle, html_src)
        node = shutil.which("node")
        if node:
            scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html_src)
            self.assertGreaterEqual(len(scripts), 1)
            for sc in scripts:
                proc = subprocess.run(
                    [node, "--check"],
                    input=sc.replace("__CFG__", "{}"),
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

    async def test_v414_moment_published_sse_self_wakeup_and_friend_feed_isolation(self):
        from bridge.core import _event_session_key
        from bridge.web import load_text

        # 1) SSE session key serializes moment.published alongside moment_feed.updated / moment_feed.read
        self.assertEqual(
            _event_session_key({"kind": "moment.published", "data": {"momentId": "10000000000500", "origin": "remote"}}),
            "moment_feed",
        )
        self.assertEqual(
            _event_session_key({"kind": "moment.published", "data": {"momentId": "10000000000500", "origin": "local"}}),
            _event_session_key({"kind": "moment_feed.updated", "data": {"latestMomentId": "300"}}),
        )

        now_ts = int(time.time())
        self_id = self.b._self_wxid or "wxid_me"
        self.b._self_wxid = self_id
        self.daemon.add_post("10000000000100", ALICE, author_name="Alice", text="旧动态", created_at=now_ts - 600)
        owner_init = _make_init_data(self.bot_token, 999)

        # 2) Remote moment.published (e.g. posted from phone) records self wakeup without pushing Telegram chat
        #    and leaves friend-only feed wakeup / feed_indicator completely untouched.
        sent_before = len(self.b.bot.sent)
        await self.b.handle_event({
            "cursor": "901",
            "kind": "moment.published",
            "data": {
                "momentId": "10000000000501",
                "author": self_id,
                "authorName": "我自己[呲牙]",
                "createdAt": now_ts - 10,
                "origin": "remote",
            },
        })
        self.assertEqual(len(self.b.bot.sent), sent_before)
        self.assertIsNone(self.b._moment_feed_wakeup)
        self.assertIsNotNone(self.b._moment_self_published)
        self.assertEqual(self.b._moment_self_published["momentId"], "10000000000501")
        self.assertEqual(self.b._moment_self_published["origin"], "remote")

        # 3) Cached Feed load returns selfPublished (not in page 1), keeps feedUpdate None, does NOT call moments/read
        self.daemon.calls.clear()
        async with self.http.post(f"{self.base}/moments/feed/data", json={"initData": owner_init}) as r:
            self.assertEqual(r.status, 200)
            f1 = await r.json()
        ticket = f1["ticket"]
        self.assertIsNone(f1["feedUpdate"])
        sp = f1["selfPublished"]
        self.assertIsInstance(sp, dict)
        self.assertEqual(sp["momentId"], "10000000000501")
        self.assertEqual(sp["author"], self_id)
        self.assertEqual(sp["origin"], "remote")
        self.assertTrue(sp["authorAvatarUrl"])
        self.assertFalse(any(ep == "moments/read" for _, ep, _ in self.daemon.calls))

        # Author avatar in selfPublished is authorized for this Mini App session
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{sp['authorAvatarUrl']}") as rav:
            self.assertEqual(rav.status, 200)

        # 4) Lightweight feed_status poll returns selfPublished alongside friend-only feedUpdate
        self.daemon.calls.clear()
        async with self.http.post(
            f"{self.base}/moments/feed/data", json={"ticket": ticket, "action": "feed_status"},
        ) as r:
            self.assertEqual(r.status, 200)
            st = await r.json()
        self.assertTrue(st["supported"])
        self.assertIsNone(st["feedUpdate"])
        self.assertEqual(st["selfPublished"]["momentId"], "10000000000501")
        self.assertFalse(any(ep == "moments" for _, ep, _ in self.daemon.calls))

        # 5) Another friend's album never surfaces selfPublished; own album DOES surface it and clears on refresh
        async with self.http.post(
            f"{self.base}/moments/feed/data", json={"ticket": ticket, "author": ALICE, "refresh": False},
        ) as r:
            self.assertEqual(r.status, 200)
            alb_friend = await r.json()
        self.assertIsNone(alb_friend["selfPublished"])

        async with self.http.post(
            f"{self.base}/moments/feed/data", json={"ticket": ticket, "author": self_id, "refresh": False},
        ) as r:
            self.assertEqual(r.status, 200)
            alb_self_cached = await r.json()
        self.assertEqual(alb_self_cached["selfPublished"]["momentId"], "10000000000501")

        self.daemon.add_post("10000000000501", self_id, author_name="我", text="手机发的", created_at=now_ts - 10)
        self.daemon.calls.clear()
        async with self.http.post(
            f"{self.base}/moments/feed/data", json={"ticket": ticket, "author": self_id, "refresh": True},
        ) as r:
            self.assertEqual(r.status, 200)
            alb_self_refreshed = await r.json()
        self.assertIsNone(alb_self_refreshed["selfPublished"])
        self.assertIsNone(self.b._moment_self_published)
        # Clearing selfPublished NEVER calls POST /moments/read (strictly friend-only)
        self.assertFalse(any(ep == "moments/read" for _, ep, _ in self.daemon.calls))

        # 6) Stale older moment.published and Mini App's own create_post SSE echo are suppressed
        await self.b.handle_event({
            "cursor": "902",
            "kind": "moment.published",
            "data": {
                "momentId": "10000000000499",
                "author": self_id,
                "authorName": "我",
                "createdAt": now_ts - 20,
                "origin": "remote",
            },
        })
        self.assertIsNone(self.b._moment_self_published)

        async with self.http.post(
            f"{self.base}/moments/feed/data",
            json={"ticket": ticket, "action": "create_post", "content": {"kind": "text", "text": "Mini App 发的动态"}},
        ) as r:
            self.assertEqual(r.status, 200)
            created = await r.json()
        created_mid = created["momentId"]
        self.assertTrue(created_mid)
        # Local SSE echo for the post just created by Mini App does NOT trigger a redundant wakeup pill
        await self.b.handle_event({
            "cursor": "903",
            "kind": "moment.published",
            "data": {
                "momentId": created_mid,
                "author": self_id,
                "authorName": "我",
                "createdAt": now_ts + 30,
                "origin": "local",
                "operationId": "op-local-1",
            },
        })
        self.assertIsNone(self.b._moment_self_published)

        # 7) moments.html wires selfPublished cleanly
        html_src = load_text("moments.html")
        for needle in ("selfPublished", "applySelfPublished", "isPollableMomentsView"):
            self.assertIn(needle, html_src)

    def test_moments_edge_swipe_touchcancel_and_back_fallback_in_node(self):
        """Regression test: iOS touchcancel must not commit swipe-back, and stuck history.back falls back to prevUrl."""
        import re
        import shutil
        import subprocess
        from bridge.web import load_text

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        html_src = load_text("moments.html")
        scripts = re.findall(r'<script nonce="__NONCE__">([\s\S]*?)</script>', html_src)
        self.assertGreaterEqual(len(scripts), 2)
        moments_js = scripts[-1].replace("__CFG__", json.dumps({
            "base": "/wxcall",
            "eid": "a_wxid_anna",
            "sig": "sig1",
            "initialAuthor": "wxid_anna",
            "initialMomentId": "",
            "initialShareDraft": "",
            "maxUploadMb": 25,
        }))

        harness = r"""
const assert = require('assert');
const vm = require('vm');

function makeClassList() {
  const s = new Set();
  return {
    add(...xs) { xs.forEach(x => s.add(x)); },
    remove(...xs) { xs.forEach(x => s.delete(x)); },
    contains(x) { return s.has(x); },
    toggle(x, f) { if (f === undefined) { if (s.has(x)) { s.delete(x); return false; } s.add(x); return true; } if (f) s.add(x); else s.delete(x); return !!f; },
  };
}

function makeEl(tag, id) {
  const listeners = {};
  const attrs = {};
  const el = {
    tagName: (tag || 'div').toUpperCase(),
    id: id || '',
    className: '',
    hidden: false,
    disabled: false,
    value: '',
    style: {},
    dataset: {},
    children: [],
    parentNode: null,
    classList: makeClassList(),
    textContent: '',
    innerHTML: '',
    files: [],
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k] || null; },
    removeAttribute(k) { delete attrs[k]; },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    removeEventListener() {},
    appendChild(c) { if (c) { c.parentNode = this; this.children.push(c); } return c; },
    removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); return c; },
    insertBefore(c) { return this.appendChild(c); },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    closest() { return null; },
    focus() {},
    blur() {},
    click() {},
    getBoundingClientRect() { return {top: 0, left: 0, width: 390, height: 200, bottom: 200, right: 390}; },
    dispatchEvent(type, ev) { (listeners[type] || []).slice().forEach(fn => fn(ev || {preventDefault() {}, stopPropagation() {}, target: el})); },
  };
  return el;
}

function makeTimers() {
  let nextId = 1;
  const map = new Map();
  return {
    setTimeout(fn, ms) { const id = nextId++; map.set(id, {id, fn, ms: Number(ms) || 0}); return id; },
    clearTimeout(id) { map.delete(id); },
    runAll(pred) {
      const list = Array.from(map.values()).filter(t => !pred || pred(t));
      for (const t of list) {
        if (!map.has(t.id)) continue;
        map.delete(t.id);
        t.fn();
      }
      return list.length;
    },
  };
}

function bootMoments(momentsJs, prevUrl) {
  const byId = new Map();
  const winListeners = {};
  const docListeners = {};
  const timers = makeTimers();
  const storageMap = new Map();
  if (prevUrl) storageMap.set('wxMiniAppBackStack', JSON.stringify([prevUrl]));
  const storage = {
    getItem(k) { return storageMap.has(k) ? storageMap.get(k) : null; },
    setItem(k, v) { storageMap.set(k, String(v)); },
    removeItem(k) { storageMap.delete(k); },
  };
  const hiddenMasks = new Set([
    'lightbox', 'lbDraftBar', 'photoEditorOverlay', 'photoEditorTextModal',
    'composerMask', 'sheetMask', 'postOverlay', 'audOverlay',
    'cameraSheetMask', 'coverSheetMask', 'coverCropMask', 'backBtn',
    'noticesBtn', 'postBtn', 'feedPillWrap', 'noticePillWrap', 'toast',
  ]);
  function getEl(id) {
    if (!byId.has(id)) {
      const el = makeEl('div', id);
      if (hiddenMasks.has(id)) el.hidden = true;
      byId.set(id, el);
    }
    return byId.get(id);
  }
  const appShell = makeEl('div', 'appShell');
  const body = makeEl('body');
  const doc = {
    documentElement: makeEl('html'),
    body,
    hidden: false,
    getElementById: getEl,
    createElement(tag) { return makeEl(tag); },
    createTextNode(t) { return {tagName: '#TEXT', textContent: String(t)}; },
    createDocumentFragment() { return makeEl('fragment'); },
    querySelector(sel) { return sel === '.app-shell' ? appShell : null; },
    querySelectorAll() { return []; },
    addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
    removeEventListener() {},
  };
  let historyBackCalls = 0;
  let replacedUrl = null;
  const loc = {
    origin: 'https://example.com',
    href: 'https://example.com/wxcall/moments/a_wxid_anna?sig=sig1&back=1#tgWebAppVersion=8.0',
    search: '?sig=sig1&back=1',
    hash: '#tgWebAppVersion=8.0',
    replace(u) { replacedUrl = String(u); },
  };
  const ctx = {
    console, URL, URLSearchParams, Date, Math, JSON, Promise, Set, Map, Array, Object, RegExp, Error,
    Number, String, Boolean, parseInt, parseFloat, decodeURIComponent, encodeURIComponent,
    setTimeout: timers.setTimeout,
    clearTimeout: timers.clearTimeout,
    setInterval() { return 1; },
    clearInterval() {},
    requestAnimationFrame(fn) { fn(); return 1; },
    cancelAnimationFrame() {},
    document: doc,
    location: loc,
    sessionStorage: storage,
    history: {length: 2, back() { historyBackCalls += 1; }},
    innerWidth: 390,
    innerHeight: 844,
    scrollY: 0,
    scrollTo() {},
    matchMedia() { return {matches: false}; },
    navigator: {clipboard: null, userAgent: 'iPhone'},
    parent: {postMessage() {}},
    open() {},
    addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
    removeEventListener() {},
    fetch: async () => ({
      ok: true,
      status: 200,
      json: async () => ({ticket: 'mt1', posts: [], profile: {id: 'wxid_anna', name: '安娜'}, next: null}),
    }),
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(momentsJs, ctx);
  return {
    getEl, winListeners, docListeners, timers, storage,
    getHistoryBackCalls: () => historyBackCalls,
    getReplacedUrl: () => replacedUrl,
  };
}

// 1) touchcancel mid-swipe (e.g. iOS native screen-edge gesture takeover) must NOT commit history.back()
{
  const env = bootMoments(__MOMENTS_JS__, 'https://example.com/wxcall/directory/main?sig=d1');
  const ptr = env.getEl('ptrContent');
  (env.docListeners.touchstart || []).forEach(fn => fn({touches: [{clientX: 12, clientY: 300}]}));
  (env.docListeners.touchmove || []).forEach(fn => fn({touches: [{clientX: 150, clientY: 304}], preventDefault() {}}));
  (env.docListeners.touchcancel || []).forEach(fn => fn({}));
  env.timers.runAll();
  assert.strictEqual(env.getHistoryBackCalls(), 0, 'touchcancel must not call window.history.back()');
  assert.strictEqual(env.getReplacedUrl(), null, 'touchcancel must not call location.replace()');
  assert.strictEqual(ptr.style.transform, '', 'touchcancel must reset ptrContent transform');
}

// 2) Committed swipe calls history.back() once, and falls back to location.replace(prevUrl) if page stays alive
{
  const prevUrl = 'https://example.com/wxcall/directory/main?sig=d1';
  const env = bootMoments(__MOMENTS_JS__, prevUrl);
  (env.docListeners.touchstart || []).forEach(fn => fn({touches: [{clientX: 12, clientY: 300}]}));
  (env.docListeners.touchmove || []).forEach(fn => fn({touches: [{clientX: 150, clientY: 304}], preventDefault() {}}));
  (env.docListeners.touchend || []).forEach(fn => fn({}));
  env.timers.runAll(t => t.ms <= 250);
  assert.strictEqual(env.getHistoryBackCalls(), 1, 'Expected committed swipe to call history.back() once');
  assert.strictEqual(env.getReplacedUrl(), null, 'Fallback replace must wait for history.back() first');
  assert(env.timers.runAll(t => t.ms >= 300) >= 1, 'Expected history.back() fallback timer when prevUrl is available');
  assert.strictEqual(env.getReplacedUrl(), prevUrl, 'Expected fallback location.replace(prevUrl) if history.back() stalled');
}

// 3) When pagehide fires after history.back(), fallback location.replace() is cancelled
{
  const prevUrl = 'https://example.com/wxcall/directory/main?sig=d1';
  const env = bootMoments(__MOMENTS_JS__, prevUrl);
  (env.docListeners.touchstart || []).forEach(fn => fn({touches: [{clientX: 12, clientY: 300}]}));
  (env.docListeners.touchmove || []).forEach(fn => fn({touches: [{clientX: 150, clientY: 304}], preventDefault() {}}));
  (env.docListeners.touchend || []).forEach(fn => fn({}));
  env.timers.runAll(t => t.ms <= 250);
  assert.strictEqual(env.getHistoryBackCalls(), 1);
  (env.winListeners.pagehide || []).forEach(fn => fn({persisted: true}));
  env.timers.runAll();
  assert.strictEqual(env.getReplacedUrl(), null, 'Fallback replace must not run after pagehide');
}

console.log('OK');
""".replace("__MOMENTS_JS__", json.dumps(moments_js))

        res = subprocess.run(
            [node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(res.returncode, 0, f"Node harness failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        self.assertIn("OK", res.stdout)

    def test_moments_draft_photo_preview_and_editor_in_node(self):
        """TDD behavioral suite: composer tap-to-preview, drag separation, 5 editor tools, undo/reset, uploadSeq race guard, back-stack."""
        import re
        import shutil
        import subprocess
        from bridge.web import load_text

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        html_src = load_text("moments.html")
        # Template invariants
        self.assertNotIn("backdrop-filter", html_src)
        self.assertNotIn(".src !== ", html_src)
        for needle in (
            'id="lbDraftBar"',
            'id="lbDraftEditBtn"',
            'id="lbDraftDelBtn"',
            'id="photoEditorOverlay"',
            'id="photoEditorTextModal"',
            'id="peCanvas"',
            "长按或拖动图片可调整顺序",
        ):
            self.assertIn(needle, html_src)

        scripts = re.findall(r'<script nonce="__NONCE__">([\s\S]*?)</script>', html_src)
        self.assertGreaterEqual(len(scripts), 2)
        moments_js = scripts[-1].replace("__CFG__", json.dumps({
            "base": "/wxcall",
            "eid": "feed",
            "sig": "sig1",
            "initialAuthor": "",
            "initialMomentId": "",
            "initialShareDraft": "",
            "maxUploadMb": 25,
        }))

        harness = r"""
const assert = require('assert');
const vm = require('vm');

function makeClassList(el) {
  const s = new Set();
  const api = {
    add(...xs) { xs.forEach(x => { if (x) s.add(x); }); el._syncClassName(); },
    remove(...xs) { xs.forEach(x => s.delete(x)); el._syncClassName(); },
    contains(x) { return s.has(x); },
    toggle(x, f) {
      if (f === undefined) {
        if (s.has(x)) { s.delete(x); el._syncClassName(); return false; }
        s.add(x); el._syncClassName(); return true;
      }
      if (f) s.add(x); else s.delete(x);
      el._syncClassName();
      return !!f;
    },
    _setFromStr(str) {
      s.clear();
      String(str || '').split(/\s+/).filter(Boolean).forEach(x => s.add(x));
    },
    _toStr() { return Array.from(s).join(' '); },
  };
  return api;
}

function makeCanvasCtx() {
  const ops = [];
  return {
    ops,
    imageSmoothingEnabled: true,
    fillStyle: '',
    strokeStyle: '',
    lineWidth: 1,
    lineCap: 'butt',
    lineJoin: 'miter',
    font: '',
    textAlign: 'left',
    textBaseline: 'alphabetic',
    save() { ops.push('save'); },
    restore() { ops.push('restore'); },
    beginPath() { ops.push('beginPath'); },
    closePath() { ops.push('closePath'); },
    moveTo(x, y) { ops.push(['moveTo', x, y]); },
    lineTo(x, y) { ops.push(['lineTo', x, y]); },
    quadraticCurveTo(cx, cy, x, y) { ops.push(['q', cx, cy, x, y]); },
    arc() {},
    rect() {},
    roundRect() {},
    fill() { ops.push('fill'); },
    stroke() { ops.push('stroke'); },
    fillRect(x, y, w, h) { ops.push(['fillRect', x, y, w, h]); },
    strokeRect(x, y, w, h) { ops.push(['strokeRect', x, y, w, h]); },
    clearRect() {},
    drawImage() { ops.push('drawImage'); },
    translate() {},
    rotate() {},
    scale() {},
    clip() {},
    setLineDash() {},
    fillText(t) { ops.push(['fillText', t]); },
    strokeText(t) { ops.push(['strokeText', t]); },
    measureText(t) { return {width: String(t || '').length * 16}; },
    createPattern() { return {__pattern: true}; },
  };
}

function matchSelector(el, sel) {
  if (!el || !sel) return false;
  return sel.split(',').some(part => {
    const p = part.trim();
    if (!p) return false;
    if (p.startsWith('#')) return el.id === p.slice(1);
    const attrM = p.match(/^\[([a-zA-Z0-9_-]+)="([^"]*)"\]$/);
    if (attrM) return el.getAttribute(attrM[1]) === attrM[2];
    if (p.startsWith('.')) {
      const classes = p.slice(1).split('.');
      return classes.every(c => el.classList.contains(c));
    }
    return el.tagName === p.toUpperCase();
  });
}

function makeEl(tag, id) {
  const listeners = {};
  const attrs = {};
  let _className = '';
  let _innerHTML = '';
  let _src = '';
  const el = {
    tagName: (tag || 'div').toUpperCase(),
    id: id || '',
    hidden: false,
    disabled: false,
    value: '',
    style: {},
    dataset: {},
    children: [],
    parentNode: null,
    textContent: '',
    files: [],
    width: 400,
    height: 300,
    naturalWidth: 800,
    naturalHeight: 600,
    offsetWidth: 360,
    offsetHeight: 270,
    offsetLeft: 0,
    offsetTop: 0,
    complete: true,
    _syncClassName() { _className = el.classList._toStr(); },
    get className() { return _className; },
    set className(v) { _className = String(v || ''); el.classList._setFromStr(_className); },
    get innerHTML() { return _innerHTML; },
    set innerHTML(v) { _innerHTML = String(v || ''); if (!_innerHTML) el.children = []; },
    get src() { return _src; },
    set src(v) {
      _src = String(v || '');
      if (_src && typeof el.onload === 'function') {
        const cb = el.onload;
        Promise.resolve().then(() => cb());
      }
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return attrs[k] !== undefined ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; if (k === 'src') _src = ''; },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    removeEventListener(type, fn) {
      if (!listeners[type]) return;
      listeners[type] = listeners[type].filter(f => f !== fn);
    },
    appendChild(c) { if (c) { c.parentNode = this; this.children.push(c); } return c; },
    removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) { this.children.splice(i, 1); c.parentNode = null; } return c; },
    insertBefore(c, ref) {
      if (!c) return c;
      if (c.parentNode) c.parentNode.removeChild(c);
      const idx = ref ? this.children.indexOf(ref) : -1;
      c.parentNode = this;
      if (idx >= 0) this.children.splice(idx, 0, c);
      else this.children.push(c);
      return c;
    },
    querySelector(sel) {
      const all = this.querySelectorAll(sel);
      return all.length ? all[0] : null;
    },
    querySelectorAll(sel) {
      const out = [];
      function walk(node) {
        for (const ch of (node.children || [])) {
          if (matchSelector(ch, sel)) out.push(ch);
          walk(ch);
        }
      }
      walk(this);
      return out;
    },
    closest(sel) {
      let cur = this;
      while (cur) {
        if (matchSelector(cur, sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
    setPointerCapture() {},
    releasePointerCapture() {},
    focus() {},
    blur() {},
    click() { el.dispatchEvent('click', {target: el, preventDefault() {}, stopPropagation() {}}); },
    getBoundingClientRect() { return {top: 100, left: 20, width: 360, height: 270, bottom: 370, right: 380}; },
    getContext() { if (!el._ctx) el._ctx = makeCanvasCtx(); return el._ctx; },
    toBlob(cb, mime) {
      const blob = {type: mime || 'image/jpeg', size: 1234, name: 'edited.jpg', _editedBlob: true};
      cb(blob);
    },
    dispatchEvent(type, ev) {
      const e = Object.assign({type, target: el, preventDefault() {}, stopPropagation() {}}, ev || {});
      (listeners[type] || []).slice().forEach(fn => fn(e));
    },
  };
  el.classList = makeClassList(el);
  return el;
}

class MockImage {
  constructor() {
    this.naturalWidth = 800;
    this.naturalHeight = 600;
    this.width = 800;
    this.height = 600;
    this.complete = true;
    this._src = '';
  }
  get src() { return this._src; }
  set src(v) {
    this._src = String(v || '');
    if (this._src && typeof this.onload === 'function') {
      const cb = this.onload;
      Promise.resolve().then(() => cb());
    }
  }
  decode() { return Promise.resolve(); }
}

class MockAbortController {
  constructor() { this.signal = {aborted: false}; }
  abort() { this.signal.aborted = true; }
}

class MockFile {
  constructor(parts, name, opts) {
    this.parts = parts;
    this.name = name || 'photo.jpg';
    this.type = (opts && opts.type) || 'image/jpeg';
    this.size = 1024;
  }
}

async function runTests() {
  const byId = new Map();
  const winListeners = {};
  const docListeners = {};
  const uploadCalls = [];
  const createdUrls = [];
  const revokedUrls = [];
  let urlSeq = 0;

  const hiddenMasks = new Set([
    'lightbox', 'lbDraftBar', 'photoEditorOverlay', 'photoEditorTextModal',
    'composerMask', 'sheetMask', 'postOverlay', 'audOverlay',
    'cameraSheetMask', 'coverSheetMask', 'coverCropMask', 'backBtn',
    'noticesBtn', 'postBtn', 'feedPillWrap', 'noticePillWrap', 'toast',
  ]);
  function getEl(id) {
    if (!byId.has(id)) {
      const tag = id === 'peCanvas' ? 'canvas' : (id === 'lbImg' ? 'img' : 'div');
      const el = makeEl(tag, id);
      if (hiddenMasks.has(id)) el.hidden = true;
      byId.set(id, el);
    }
    return byId.get(id);
  }
  const appShell = makeEl('div', 'appShell');
  const body = makeEl('body');
  const doc = {
    documentElement: makeEl('html'),
    body,
    hidden: false,
    activeElement: null,
    getElementById: getEl,
    createElement(tag) { return makeEl(tag); },
    createTextNode(t) { return {tagName: '#TEXT', textContent: String(t)}; },
    createDocumentFragment() { return makeEl('fragment'); },
    querySelector(sel) { return sel === '.app-shell' ? appShell : null; },
    querySelectorAll() { return []; },
    addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
    removeEventListener() {},
  };
  const MockURL = {
    createObjectURL(obj) {
      const u = 'blob:mock/' + (++urlSeq);
      createdUrls.push({url: u, obj});
      return u;
    },
    revokeObjectURL(u) { revokedUrls.push(u); },
  };
  const ctx = {
    console, URL: MockURL, URLSearchParams, Date, Math, JSON, Promise, Set, Map, Array, Object, RegExp, Error,
    Number, String, Boolean, parseInt, parseFloat, decodeURIComponent, encodeURIComponent, isFinite,
    Image: MockImage,
    File: MockFile,
    AbortController: MockAbortController,
    setTimeout(fn) { return 1; },
    clearTimeout() {},
    setInterval() { return 1; },
    clearInterval() {},
    requestAnimationFrame(fn) { fn(); return 1; },
    cancelAnimationFrame() {},
    document: doc,
    location: {origin: 'https://example.com', href: 'https://example.com/wxcall/moments/feed?sig=sig1', search: '?sig=sig1', hash: ''},
    sessionStorage: {getItem() { return null; }, setItem() {}, removeItem() {}},
    history: {length: 1, back() {}},
    innerWidth: 390,
    innerHeight: 844,
    scrollY: 0,
    scrollTo() {},
    matchMedia() { return {matches: false}; },
    navigator: {clipboard: null, userAgent: 'iPhone'},
    parent: {postMessage() {}},
    open() {},
    addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
    removeEventListener(type, fn) {
      if (!winListeners[type]) return;
      winListeners[type] = winListeners[type].filter(f => f !== fn);
    },
    fetch: (url, opts) => {
      if (String(url).includes('/upload?')) {
        let resolveReq, rejectReq;
        const p = new Promise((res, rej) => { resolveReq = res; rejectReq = rej; });
        uploadCalls.push({url: String(url), opts: opts || {}, resolve: resolveReq, reject: rejectReq});
        return p;
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({ticket: 'mt1', posts: [], profile: {id: 'wxid_me', name: 'Me'}, next: null}),
      });
    },
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(__MOMENTS_JS__, ctx);

  // 1) Pick 2 photos via album input -> opens post composer & starts 2 uploads
  const f1 = new MockFile(['img1'], 'cafe.jpg', {type: 'image/jpeg'});
  const f2 = new MockFile(['img2'], 'sunset.png', {type: 'image/png'});
  const fileAlbumInput = getEl('fileAlbumInput');
  fileAlbumInput.files = [f1, f2];
  fileAlbumInput.dispatchEvent('change');

  assert.strictEqual(getEl('postOverlay').hidden, false, 'Composer should open after selecting photos');
  assert.strictEqual(uploadCalls.length, 2, 'Two initial uploads should start');

  const grid = getEl('postMediaArea').querySelector('.post-photo-grid');
  assert(grid, 'Photo grid should exist');
  const tiles = grid.querySelectorAll('.post-photo-tile');
  assert.strictEqual(tiles.length, 2, 'Two photo tiles should render');

  // 2) Multi-photo drag suppresses click (no Lightbox), whereas short tap + click opens Lightbox without pointerup ghost-click
  tiles[0].offsetLeft = 0; tiles[0].offsetWidth = 100;
  tiles[1].offsetLeft = 110; tiles[1].offsetWidth = 100;
  tiles[0].dispatchEvent('pointerdown', {pointerId: 9, pointerType: 'touch', button: 0, clientX: 50, clientY: 120});
  (winListeners.pointermove || []).slice().forEach(fn => fn({pointerId: 9, clientX: 70, clientY: 120}));
  (winListeners.pointerup || []).slice().forEach(fn => fn({pointerId: 9, clientX: 70, clientY: 120}));
  tiles[0].click();
  assert.strictEqual(getEl('lightbox').hidden, true, 'Drag-reorder must suppress synthetic click and NOT open Lightbox');

  // Advance clock past 450ms suppression window for a real tap
  const origNow = Date.now;
  let fakeNow = origNow() + 1000;
  Date.now = () => fakeNow;

  const tilesAfterDrag = getEl('postMediaArea').querySelectorAll('.post-photo-tile');
  tilesAfterDrag[0].dispatchEvent('pointerdown', {pointerId: 1, pointerType: 'touch', button: 0, clientX: 50, clientY: 120});
  (winListeners.pointerup || []).slice().forEach(fn => fn({pointerId: 1, clientX: 52, clientY: 121}));
  assert.strictEqual(getEl('lightbox').hidden, true, 'Lightbox must not open synchronously during pointerup (prevents iOS ghost-click)');
  tilesAfterDrag[0].click();

  assert.strictEqual(getEl('lightbox').hidden, false, 'Tap + click on photo tile should open Lightbox');
  assert.strictEqual(getEl('lbDraftBar').hidden, false, 'Draft bar should be visible in Lightbox');
  assert.strictEqual(getEl('lbCounter').textContent, '1 / 2');

  // 3) Click Edit button -> opens photo editor
  getEl('lbDraftEditBtn').click();
  await new Promise(r => setTimeout(r, 0));
  assert.strictEqual(getEl('photoEditorOverlay').hidden, false, 'Photo editor should open');

  // 3a) pointercancel mid-stroke must NOT commit stroke or mark dirty
  const peCanvas = getEl('peCanvas');
  peCanvas.dispatchEvent('pointerdown', {pointerId: 99, pointerType: 'touch', button: 0, clientX: 60, clientY: 140});
  (winListeners.pointermove || []).slice().forEach(fn => fn({pointerId: 99, clientX: 120, clientY: 180}));
  (winListeners.pointercancel || []).slice().forEach(fn => fn({type: 'pointercancel', pointerId: 99}));
  assert.strictEqual(getEl('peUndoBtn').disabled, true, 'pointercancel must not commit brush stroke');

  // 3b) Zero-change Done closes editor without starting a new upload
  const uploadsBeforeNoop = uploadCalls.length;
  getEl('peDoneBtn').click();
  await new Promise(r => setTimeout(r, 0));
  assert.strictEqual(getEl('photoEditorOverlay').hidden, true, 'Zero-change Done closes editor');
  assert.strictEqual(uploadCalls.length, uploadsBeforeNoop, 'Zero-change Done must NOT trigger re-upload');

  // 4) Re-open editor on photo 1 while first upload is STILL in-flight
  getEl('lbDraftEditBtn').click();
  await new Promise(r => setTimeout(r, 0));
  // Draw 22 strokes to exceed PE_MAX_UNDO (20), then undo all 20 -> dirty MUST remain true (hasEvictedHistory)
  for (let s = 0; s < 22; s++) {
    peCanvas.dispatchEvent('pointerdown', {pointerId: 100 + s, pointerType: 'mouse', button: 0, clientX: 50 + s, clientY: 140});
    (winListeners.pointermove || []).slice().forEach(fn => fn({pointerId: 100 + s, clientX: 80 + s, clientY: 160}));
    (winListeners.pointerup || []).slice().forEach(fn => fn({pointerId: 100 + s, clientX: 80 + s, clientY: 160}));
  }
  for (let u = 0; u < 20; u++) getEl('peUndoBtn').click();
  assert.strictEqual(getEl('peUndoBtn').disabled, true, 'Undo stack empty after 20 undos');
  assert.strictEqual(getEl('peResetBtn').disabled, false, 'Reset must stay enabled when evicted strokes remain on canvas');

  // Draw one fresh stroke on top
  peCanvas.dispatchEvent('pointerdown', {pointerId: 10, pointerType: 'mouse', button: 0, clientX: 60, clientY: 140});
  (winListeners.pointermove || []).slice().forEach(fn => fn({pointerId: 10, clientX: 160, clientY: 200}));
  (winListeners.pointerup || []).slice().forEach(fn => fn({pointerId: 10, clientX: 160, clientY: 200}));

  // Undo button should now be enabled
  assert.strictEqual(getEl('peUndoBtn').disabled, false, 'Undo should be enabled after drawing stroke');

  // 4b) Also exercise mosaic, shape (arrow + rect), text add, crop (1:1 + rotate 90° + apply), undo & reset-to-original
  // Switch to mosaic and stroke
  getEl('peDock').querySelector('[data-tool="mosaic"]').click();
  peCanvas.dispatchEvent('pointerdown', {pointerId: 11, pointerType: 'mouse', button: 0, clientX: 70, clientY: 150});
  (winListeners.pointermove || []).slice().forEach(fn => fn({pointerId: 11, clientX: 150, clientY: 190}));
  (winListeners.pointerup || []).slice().forEach(fn => fn({pointerId: 11, clientX: 150, clientY: 190}));

  // Switch to shape (arrow) and drag
  getEl('peDock').querySelector('[data-tool="shape"]').click();
  peCanvas.dispatchEvent('pointerdown', {pointerId: 12, pointerType: 'mouse', button: 0, clientX: 80, clientY: 130});
  (winListeners.pointermove || []).slice().forEach(fn => fn({pointerId: 12, clientX: 190, clientY: 220}));
  (winListeners.pointerup || []).slice().forEach(fn => fn({pointerId: 12, clientX: 190, clientY: 220}));

  // Add text via modal
  getEl('peDock').querySelector('[data-tool="text"]').click();
  assert.strictEqual(getEl('photoEditorTextModal').hidden, false, 'Clicking text tool with no texts opens text modal');
  getEl('peTextInput').value = '周末咖啡 ☕';
  getEl('peTextDoneBtn').click();
  assert.strictEqual(getEl('photoEditorTextModal').hidden, true, 'Committing text closes text modal');

  // Enter crop mode -> select 1:1 -> rotate 90° -> apply crop -> verify canvas dimensions changed -> Undo restores 800x600
  getEl('peDock').querySelector('[data-tool="crop"]').click();
  assert.strictEqual(getEl('peTopBar').hidden, true, 'Main topbar hidden in crop mode');
  assert.strictEqual(getEl('peCropBar').hidden, false, 'Crop action bar visible in crop mode');
  const ratioButtons = getEl('peSubbar').querySelectorAll('.pe-ratio-pill');
  const oneToOne = ratioButtons.find(b => b.textContent === '1:1');
  assert(oneToOne, '1:1 ratio pill should exist');
  oneToOne.click();
  getEl('peCropRotateBtn').click();
  getEl('peCropApplyBtn').click();
  assert.strictEqual(getEl('peCropBar').hidden, true, 'Crop bar hidden after applying crop');
  assert.strictEqual(peCanvas.width, peCanvas.height, '1:1 crop must produce square canvas');
  assert.strictEqual(peCanvas.width, 600, '1:1 crop of 800x600 rotated to 600x800 should be 600x600');

  // Undo crop restores 800x600 canvas
  getEl('peUndoBtn').click();
  assert.strictEqual(peCanvas.width, 800, 'Undo after crop restores original 800 width');
  assert.strictEqual(peCanvas.height, 600, 'Undo after crop restores original 600 height');

  // Verify 16:9 locked crop preserves 16:9 ratio even when shrunk to minimum via SE corner
  getEl('peDock').querySelector('[data-tool="crop"]').click();
  const ratio169 = getEl('peSubbar').querySelectorAll('.pe-ratio-pill').find(b => b.textContent === '16:9');
  assert(ratio169, '16:9 ratio pill should exist');
  ratio169.click();
  // Drag SE corner way towards NW to hit minimum size
  peCanvas.dispatchEvent('pointerdown', {pointerId: 50, pointerType: 'mouse', button: 0, clientX: 380, clientY: 336});
  (winListeners.pointermove || []).slice().forEach(fn => fn({pointerId: 50, clientX: 25, clientY: 110}));
  (winListeners.pointerup || []).slice().forEach(fn => fn({pointerId: 50, clientX: 25, clientY: 110}));
  getEl('peCropApplyBtn').click();
  const ratioOut = peCanvas.width / peCanvas.height;
  assert(Math.abs(ratioOut - (16 / 9)) < 0.08, 'Shrunk 16:9 crop must keep ~16:9 aspect ratio, got ' + ratioOut);
  getEl('peUndoBtn').click();
  assert.strictEqual(peCanvas.width, 800);

  // Test Back/Esc priority AND window keydown guard: window Escape/ArrowRight must NOT close/switch Lightbox under editor/modal/sheet
  getEl('peDock').querySelector('[data-tool="text"]').click();
  const addTextPill = getEl('peSubbar').querySelector('.pe-pill-btn');
  assert(addTextPill, 'Add text pill should exist in text subbar');
  addTextPill.click();
  assert.strictEqual(getEl('photoEditorTextModal').hidden, false, 'Add text pill opens text modal');
  (docListeners.keydown || []).forEach(fn => fn({key: 'Escape', preventDefault() {}, stopPropagation() {}}));
  (winListeners.keydown || []).forEach(fn => fn({key: 'Escape', preventDefault() {}}));
  (winListeners.keydown || []).forEach(fn => fn({key: 'ArrowRight', preventDefault() {}}));
  assert.strictEqual(getEl('photoEditorTextModal').hidden, true, 'First Esc closes text modal');
  assert.strictEqual(getEl('photoEditorOverlay').hidden, false, 'Editor stays open after closing text modal');
  assert.strictEqual(getEl('lightbox').hidden, false, 'window keydown Escape must NOT close Lightbox underneath editor');
  assert.strictEqual(getEl('lbCounter').textContent, '1 / 2', 'window keydown ArrowRight must NOT switch Lightbox underneath editor');

  (docListeners.keydown || []).forEach(fn => fn({key: 'Escape', preventDefault() {}, stopPropagation() {}}));
  assert.strictEqual(getEl('sheetMask').hidden, false, 'Esc on dirty editor opens discard confirmation sheet');
  (docListeners.keydown || []).forEach(fn => fn({key: 'Escape', preventDefault() {}, stopPropagation() {}}));
  (winListeners.keydown || []).forEach(fn => fn({key: 'Escape', preventDefault() {}}));
  assert.strictEqual(getEl('sheetMask').hidden, true, 'Esc closes discard sheet without closing editor');
  assert.strictEqual(getEl('photoEditorOverlay').hidden, false, 'Editor still open after cancelling discard sheet');
  assert.strictEqual(getEl('lightbox').hidden, false, 'Lightbox still open underneath editor');

  // Now click Done -> exports edited image, closes BOTH editor AND lightbox (per approved post-save-target=composer),
  // aborts stale upload 0, starts upload 3, and ignores late stale upload 0 resolution!
  getEl('peDoneBtn').click();
  await new Promise(r => setTimeout(r, 0));
  assert.strictEqual(getEl('photoEditorOverlay').hidden, true, 'Editor closes after Done');
  assert.strictEqual(getEl('lightbox').hidden, true, 'Lightbox closes after Done (composer target)');
  assert.strictEqual(uploadCalls.length, 3, 'Edited photo must trigger re-upload');
  assert.strictEqual(uploadCalls[0].opts.signal.aborted, true, 'In-flight stale upload must be aborted');
  const editedBadge = getEl('postMediaArea').querySelector('.post-media-edited');
  assert(editedBadge, 'Edited badge should appear on edited tile');

  // Resolve NEW upload (uploadCalls[2]) first, then resolve STALE upload (uploadCalls[0]) late
  uploadCalls[2].resolve({ok: true, status: 200, json: async () => ({sourceId: 'src_edited_new', ticket: 'mt2'})});
  uploadCalls[1].resolve({ok: true, status: 200, json: async () => ({sourceId: 'src_photo_2', ticket: 'mt2'})});
  await new Promise(r => setTimeout(r, 0));
  uploadCalls[0].resolve({ok: true, status: 200, json: async () => ({sourceId: 'src_stale_old', ticket: 'mt1'})});
  await new Promise(r => setTimeout(r, 0));
  assert.strictEqual(getEl('postSubmitBtn').disabled, false, 'Submit button enabled once both active uploads finish');

  // Verify reset-to-original on an UNEDITED photo (photo 2) does not redundantly re-upload
  const refreshedTiles = getEl('postMediaArea').querySelectorAll('.post-photo-tile');
  fakeNow += 1000;
  refreshedTiles[1].click();
  assert.strictEqual(getEl('lightbox').hidden, false, 'Second photo opens in Lightbox');
  getEl('lbDraftEditBtn').click();
  await new Promise(r => setTimeout(r, 0));
  peCanvas.dispatchEvent('pointerdown', {pointerId: 77, pointerType: 'mouse', button: 0, clientX: 60, clientY: 140});
  (winListeners.pointermove || []).slice().forEach(fn => fn({pointerId: 77, clientX: 140, clientY: 180}));
  (winListeners.pointerup || []).slice().forEach(fn => fn({pointerId: 77, clientX: 140, clientY: 180}));
  getEl('peResetBtn').click();
  await new Promise(r => setTimeout(r, 0));
  const uploadsBeforeOrigDone = uploadCalls.length;
  getEl('peDoneBtn').click();
  await new Promise(r => setTimeout(r, 0));
  assert.strictEqual(uploadCalls.length, uploadsBeforeOrigDone, 'Resetting an unedited photo and tapping Done must not redundantly re-upload');

  // Verify deleted photo from Lightbox works & cleans up draft
  fakeNow += 1000;
  getEl('postMediaArea').querySelectorAll('.post-photo-tile')[1].click();
  assert.strictEqual(getEl('lightbox').hidden, false, 'Second photo re-opens in Lightbox');
  getEl('lbDraftDelBtn').click();
  assert.strictEqual(getEl('postMediaArea').querySelectorAll('.post-photo-tile').length, 1, 'Deleting in Lightbox removes photo from composer');
  assert.strictEqual(getEl('lightbox').hidden, false, 'Lightbox stays open showing remaining photo');
  getEl('lbDraftDelBtn').click();
  assert.strictEqual(getEl('lightbox').hidden, true, 'Deleting last photo closes Lightbox');
  Date.now = origNow;

  console.log('EDITOR_OK');
}

runTests().catch(err => { console.error(err); process.exit(1); });
""".replace("__MOMENTS_JS__", json.dumps(moments_js))

        res = subprocess.run(
            [node, "-"], input=harness, capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(res.returncode, 0, f"Editor Node harness failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        self.assertIn("EDITOR_OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
