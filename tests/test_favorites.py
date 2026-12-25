"""WeChat Favorites browsing, search, details, tag editing, and deletion (agent-wechat >= 4.1.0)."""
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
from urllib.parse import parse_qs, urlencode, urlsplit

import aiohttp
import httpx

from bridge.config import BridgeConfig, Config, TelegramConfig, WeChatConfig
from bridge.core import Bridge
from bridge.favorites import (
    _fmt_bytes,
    extract_fav_note_info,
    fav_note_abstract,
    fav_note_html_byte_len,
    parse_fav_note_html,
    validate_fav_note_blocks,
    validate_fav_note_text,
    validate_fav_tag_name,
)
from tests.fakes import FakeBot, FakeDaemon, FakeUser, _AiohttpDrainResetProbe, _CallbackEvent

BOB = "wxid_bob"
ROOM = "room@chatroom"


class FavDaemon(FakeDaemon):
    def __init__(self):
        super().__init__()
        self.fav_items: list[dict] = []
        self.fav_by_id: dict[int, dict] = {}
        self.fav_tags: list[dict] = []
        self.usage: dict | None = {"usedBytes": 128 * 1024 * 1024, "totalBytes": 2 * 1024 * 1024 * 1024}
        self.calls: list[tuple[str, str, dict | None, dict]] = []
        self.change_override: dict | None = None
        self.note_edit_override: dict | None = None
        self.http_error: tuple[int, str] | None = None
        self._next_tag_id: int = 50
        self.fav_item_assets: dict[tuple[int, str], list[dict]] = {}
        self.fav_media_blobs: dict[str, tuple[bytes, str, bytes | None, str | None]] = {}
        self.fav_media_content_errors: dict[str, tuple[int, str]] = {}
        self.fav_channels_blobs: dict[tuple[int, str], tuple[bytes, str]] = {}
        self.fav_uploads: dict[str, dict] = {}
        self._next_upload_id: int = 1
        self._next_job_id: int = 1
        self.fav_media_jobs: dict[str, dict] = {}

    def add_fav_tag(self, tid: int, name: str, count: int = 1) -> dict:
        t = {"id": tid, "name": name, "itemCount": count}
        self.fav_tags.append(t)
        return t

    def add_fav(
        self,
        fid: int,
        ftype: str,
        *,
        title: str | None = None,
        description: str | None = None,
        tags: list[dict] | None = None,
        source: dict | None = None,
        created_at: int = 1_733_000_000,
        updated_at: int = 1_733_000_000,
        status: str = "complete",
        link: dict | None = None,
        location: dict | None = None,
        data_items: list[dict] | None = None,
        chat_history: list[dict] | None = None,
        channels: dict | None = None,
    ) -> dict:
        item = {
            "id": fid,
            "type": ftype,
            "typeCode": 1,
            "title": title,
            "description": description,
            "tags": tags or [],
            "source": source or {"from": None, "chat": None, "sourceId": None},
            "createdAt": created_at,
            "updatedAt": updated_at,
            "status": status,
            "link": link,
            "location": location,
            "dataItems": data_items or [],
            "chatHistory": chat_history,
            "channels": channels,
        }
        self.fav_items.append(item)
        self.fav_by_id[fid] = item
        return item

    def add_native_note(
        self,
        fid: int,
        text: str,
        *,
        title: str | None = None,
        tags: list[dict] | None = None,
        status: str = "complete",
        extra_data_items: list[dict] | None = None,
        updated_at: int = 1_733_000_000,
    ) -> dict:
        html_size = fav_note_html_byte_len(text)
        abstract = fav_note_abstract(text)
        data_items: list[dict] = [
            {
                "type": "file",
                "typeCode": 8,
                "title": f"{fid:032x}.htm",
                "description": f"{html_size}B",
                "format": ".htm",
                "size": html_size,
            },
        ]
        if abstract:
            data_items.append({
                "type": "text",
                "typeCode": 1,
                "title": None,
                "description": abstract,
                "format": None,
                "size": None,
            })
        if extra_data_items:
            data_items.extend(extra_data_items)
        return self.add_fav(
            fid, "note",
            title=title,
            description=None,
            tags=tags,
            status=status,
            updated_at=updated_at,
            data_items=data_items,
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/")
        rest = path.split("/")[2:]
        if not rest:
            return super().handler(request)
        m = request.method
        ct_hdr = (request.headers.get("content-type") or "").lower()
        body = json.loads(request.content) if (request.content and "json" in ct_hdr) else None
        params = dict(request.url.params)

        if rest == ["uploads"] and m == "POST":
            self.calls.append((m, "uploads", None, params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            uid = f"up_{self._next_upload_id}"
            self._next_upload_id += 1
            self.fav_uploads[uid] = {"id": uid, "bytes": bytes(request.content)}
            return httpx.Response(201, json={"id": uid})

        if len(rest) == 5 and rest[0] == "favorites" and rest[2] == "items" and rest[4] == "media" and m == "GET":
            fid = int(rest[1])
            did = rest[3]
            self.calls.append((m, f"favorites/{fid}/items/{did}/media", None, params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            items = self.fav_item_assets.get((fid, did), [])
            return httpx.Response(200, json={"items": items})

        if len(rest) == 5 and rest[0] == "favorites" and rest[2] == "items" and rest[4] == "media-transfers" and m == "POST":
            fid = int(rest[1])
            did = rest[3]
            self.calls.append((m, f"favorites/{fid}/items/{did}/media-transfers", body, params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            assets = self.fav_item_assets.get((fid, did), [])
            aid = (body or {}).get("assetId")
            qual = (body or {}).get("quality")
            for a in assets:
                if (aid and a.get("id") == aid) or (not aid and (qual in (None, "best") or a.get("variant") == qual)):
                    if a.get("state") == "pending":
                        a["state"] = "available"
                        a["actualVariant"] = a.get("variant")
                        self.fav_media_content_errors.pop(str(a.get("id") or ""), None)
            jid = f"fjob_{self._next_job_id}"
            self._next_job_id += 1
            job = {"id": jid, "state": "available", "reason": None, "retryable": False}
            self.fav_media_jobs[jid] = job
            return httpx.Response(202, json=job)

        if len(rest) == 2 and rest[0] == "media-jobs" and m == "GET":
            job = self.fav_media_jobs.get(rest[1])
            if job is not None:
                return httpx.Response(200, json=job)

        if len(rest) == 3 and rest[0] == "media" and rest[2] == "content" and m in ("GET", "HEAD"):
            aid = rest[1]
            self.calls.append((m, f"media/{aid}/content", None, params))
            if aid in self.fav_media_content_errors:
                st, code = self.fav_media_content_errors[aid]
                return httpx.Response(st, json={"error": {"code": code}})
            blob = self.fav_media_blobs.get(aid)
            if blob is not None:
                raw_b, mime, prev_b, prev_mime = blob
                if params.get("representation") == "preview" and prev_b is not None:
                    data_b, ct = prev_b, prev_mime or "image/jpeg"
                else:
                    data_b, ct = raw_b, mime
                return self._serve_range_bytes(request, data_b, ct, etag=f'"asset-{aid}"')

        if len(rest) == 4 and rest[0] == "favorites" and rest[2] == "channels" and rest[3] == "content" and m in ("GET", "HEAD"):
            fid = int(rest[1])
            variant = params.get("variant") or "full"
            self.calls.append((m, f"favorites/{fid}/channels/content", None, params))
            blob = self.fav_channels_blobs.get((fid, variant))
            if blob is None:
                return httpx.Response(404, json={"error": {"code": "channels_post_unavailable"}})
            data_b, ct = blob
            return self._serve_range_bytes(request, data_b, ct, etag=f'"ch-{fid}-{variant}"')

        if rest == ["favorites"] and m == "GET":
            self.calls.append((m, "favorites", body, params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            items = list(self.fav_items)
            if "type" in params:
                items = [it for it in items if it["type"] == params["type"]]
            if "tag" in params:
                tid = int(params["tag"])
                items = [it for it in items if any(t.get("id") == tid for t in it.get("tags") or [])]
            offset = int(params["cursor"]) if params.get("cursor") else 0
            limit = int(params.get("limit") or 50)
            # Match real agent-wechat FavoriteSummary: list entries omit detail-only `dataItems`
            page = [
                {k: v for k, v in it.items() if k not in ("dataItems", "link", "location", "chatHistory")}
                for it in items[offset:offset + limit]
            ]
            nxt = str(offset + limit) if offset + limit < len(items) else None
            return httpx.Response(200, json={"items": page, "nextCursor": nxt, "usage": self.usage})

        if rest == ["favorites"] and m == "POST":
            self.calls.append((m, "favorites", body, params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            if self.change_override is not None:
                return httpx.Response(200, json={"id": None, "favorite": None, **self.change_override})
            new_id = max((it["id"] for it in self.fav_items), default=200) + 1
            if body and isinstance(body.get("note"), dict):
                note_obj = body["note"]
                if "blocks" in note_obj:
                    clean_blks, combined_txt, berr = validate_fav_note_blocks(note_obj["blocks"], allow_existing=False)
                    if berr:
                        return httpx.Response(400, json={"error": {"code": "invalid_favorite_note"}})
                    extra_items = []
                    for idx, blk in enumerate(clean_blks, 1):
                        if blk["kind"] in ("image", "video", "file"):
                            extra_items.append({
                                "type": blk["kind"],
                                "dataId": f"new_{new_id}_{idx}",
                                "htmlId": f"WeNote_{idx}",
                                "title": f"att_{idx}",
                                "format": "jpg" if blk["kind"] == "image" else ("mp4" if blk["kind"] == "video" else "pdf"),
                                "size": 1024,
                            })
                    created = self.add_native_note(new_id, combined_txt or " ", extra_data_items=extra_items)
                    created["dataItems"][0]["dataId"] = f"body_{new_id}"
                    created["dataItems"][0]["htmlId"] = "WeNoteHtmlFile"
                else:
                    note_raw = str(note_obj.get("text") or "")
                    _, nerr = validate_fav_note_text(note_raw)
                    if nerr:
                        return httpx.Response(400, json={"error": {"code": "invalid_favorite_text"}})
                    created = self.add_native_note(new_id, note_raw)
            elif body and body.get("text"):
                created = self.add_fav(new_id, "text", title=body["text"], description="")
            else:
                created = self.add_fav(new_id, "text", title=f"来自消息 {body.get('messageId')}", description="")
            return httpx.Response(200, json={
                "id": new_id,
                "outcome": getattr(self, "add_outcome", "applied"),
                "serviceCode": None,
                "favorite": created,
                "profileError": None,
            })

        if len(rest) == 3 and rest[0] == "favorites" and rest[2] == "note" and m == "PUT":
            fid = int(rest[1])
            self.calls.append((m, f"favorites/{fid}/note", body, params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            item = self.fav_by_id.get(fid)
            if item is None:
                return httpx.Response(404, json={"error": {"code": "favorite_not_found"}})
            if item.get("type") != "note":
                return httpx.Response(400, json={"error": {"code": "favorite_not_a_note"}})
            if item.get("status") == "pending":
                return httpx.Response(409, json={"error": {"code": "favorite_details_incomplete"}})
            has_blocks = isinstance(body, dict) and "blocks" in body
            if has_blocks:
                clean_blks, new_text, berr = validate_fav_note_blocks(body["blocks"], allow_existing=True)
                if berr:
                    return httpx.Response(400, json={"error": {"code": "invalid_favorite_note"}})
                if not extract_fav_note_info(item)["is_rich_editable"]:
                    return httpx.Response(400, json={"error": {"code": "unsupported_favorite_note"}})
            else:
                new_text = str((body or {}).get("text") or "")
                _, nerr = validate_fav_note_text(new_text)
                if nerr:
                    return httpx.Response(400, json={"error": {"code": "invalid_favorite_text"}})
                if not extract_fav_note_info(item)["is_plain_editable"]:
                    return httpx.Response(400, json={"error": {"code": "unsupported_favorite_note"}})
                clean_blks = []
            if self.note_edit_override is not None:
                return httpx.Response(200, json={"id": fid, **self.note_edit_override})
            html_size = fav_note_html_byte_len(new_text)
            abstract = fav_note_abstract(new_text)
            new_items = [
                {
                    "type": "file",
                    "typeCode": 8,
                    "dataId": f"body_{fid}",
                    "htmlId": "WeNoteHtmlFile",
                    "title": f"{fid:032x}.htm",
                    "description": f"{html_size}B",
                    "format": ".htm",
                    "size": html_size,
                },
            ]
            if abstract:
                new_items.append({
                    "type": "text",
                    "typeCode": 1,
                    "title": None,
                    "description": abstract,
                    "format": None,
                    "size": None,
                })
            if has_blocks:
                old_by_id = {str(d.get("dataId") or ""): d for d in (item.get("dataItems") or []) if isinstance(d, dict)}
                for idx, blk in enumerate(clean_blks, 1):
                    if blk["kind"] == "existing":
                        prev_d = old_by_id.get(blk["dataId"])
                        if prev_d is None:
                            return httpx.Response(404, json={"error": {"code": "favorite_note_item_not_found"}})
                        new_items.append(dict(prev_d))
                    elif blk["kind"] in ("image", "video", "file"):
                        new_items.append({
                            "type": blk["kind"],
                            "dataId": f"ed_{fid}_{idx}",
                            "htmlId": f"WeNote_{idx}",
                            "title": f"uploaded_{idx}",
                            "format": "mp4" if blk["kind"] == "video" else ("jpg" if blk["kind"] == "image" else "bin"),
                            "size": 2048,
                        })
            item["dataItems"] = new_items
            item["updatedAt"] = int(item.get("updatedAt") or 0) + 60
            self.fav_items = [item] + [it for it in self.fav_items if it["id"] != fid]
            return httpx.Response(200, json={
                "id": fid,
                "outcome": "applied",
                "conflictCopyId": None,
                "serviceCode": None,
                "profileError": None,
            })

        if len(rest) == 2 and rest[0] == "favorites" and m == "GET":
            fid = int(rest[1])
            self.calls.append((m, f"favorites/{fid}", body, params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            item = self.fav_by_id.get(fid)
            if item is None:
                return httpx.Response(404, json={"error": {"code": "favorite_not_found"}})
            return httpx.Response(200, json=item)

        if len(rest) == 2 and rest[0] == "favorites" and m == "PATCH":
            fid = int(rest[1])
            self.calls.append((m, f"favorites/{fid}", body, params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            item = self.fav_by_id.get(fid)
            if item is None:
                return httpx.Response(404, json={"error": {"code": "favorite_not_found"}})
            body_dict = body if isinstance(body, dict) else {}
            if "starred" in body_dict:
                if body_dict.get("addTags") or body_dict.get("removeTags") or not isinstance(body_dict["starred"], bool):
                    return httpx.Response(400, json={"error": {"code": "invalid_request"}})
                starred_val = body_dict["starred"]
                # Mirror real daemon: PATCH returns accepted starred state; optional lag simulates pre-sync GET
                if not getattr(self, "star_sync_lag", False):
                    item["starred"] = starred_val
                return httpx.Response(200, json={"id": fid, "starred": starred_val, "tags": [], "profileError": None})
            edits = []
            cur = list(item.get("tags") or [])
            for ref in (body or {}).get("addTags") or []:
                if isinstance(ref, int):
                    tg = next((t for t in self.fav_tags if t["id"] == ref), None)
                    if tg and not any(x["id"] == tg["id"] for x in cur):
                        cur.append({"id": tg["id"], "name": tg["name"]})
                    edits.append({"id": ref, "name": tg["name"] if tg else str(ref), "action": "add", "outcome": "applied"})
                else:
                    tg = next((t for t in self.fav_tags if t["name"] == ref), None)
                    if tg is None:
                        self._next_tag_id += 1
                        tg = self.add_fav_tag(self._next_tag_id, str(ref), 1)
                    if not any(x["id"] == tg["id"] for x in cur):
                        cur.append({"id": tg["id"], "name": tg["name"]})
                    edits.append({"id": tg["id"], "name": tg["name"], "action": "add", "outcome": "applied"})
            for ref in (body or {}).get("removeTags") or []:
                if isinstance(ref, int):
                    cur = [x for x in cur if x["id"] != ref]
                    edits.append({"id": ref, "name": str(ref), "action": "remove", "outcome": "applied"})
                else:
                    cur = [x for x in cur if x["name"] != ref]
                    edits.append({"id": None, "name": str(ref), "action": "remove", "outcome": "applied"})
            item["tags"] = cur
            return httpx.Response(200, json={"id": fid, "tags": edits, "profileError": None})

        if len(rest) == 2 and rest[0] == "favorites" and m == "DELETE":
            fid = int(rest[1])
            self.calls.append((m, f"favorites/{fid}", body, params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            if self.change_override is not None:
                return httpx.Response(200, json={"id": fid, **self.change_override})
            if fid not in self.fav_by_id:
                return httpx.Response(404, json={"error": {"code": "favorite_not_found"}})
            self.fav_by_id.pop(fid, None)
            self.fav_items = [it for it in self.fav_items if it["id"] != fid]
            return httpx.Response(200, json={"id": fid, "outcome": "applied", "serviceCode": None, "profileError": None})

        if rest == ["favorite-tags"] and m == "GET":
            self.calls.append((m, "favorite-tags", body, params))
            return httpx.Response(200, json={"tags": list(self.fav_tags)})

        if len(rest) == 2 and rest[0] == "favorite-tags" and m == "PATCH":
            tid = int(rest[1])
            self.calls.append((m, f"favorite-tags/{tid}", body, params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            tg = next((t for t in self.fav_tags if t["id"] == tid), None)
            if tg is None:
                return httpx.Response(404, json={"error": {"code": "favorite_tag_not_found"}})
            tg["name"] = (body or {}).get("name", tg["name"])
            return httpx.Response(200, json={"id": tid, "outcome": "applied", "serviceCode": None, "profileError": None})

        if len(rest) == 2 and rest[0] == "favorite-tags" and m == "DELETE":
            tid = int(rest[1])
            self.calls.append((m, f"favorite-tags/{tid}", body, params))
            if self.http_error:
                st, code = self.http_error
                return httpx.Response(st, json={"error": {"code": code}})
            self.fav_tags = [t for t in self.fav_tags if t["id"] != tid]
            return httpx.Response(200, json={"id": tid, "outcome": "applied", "serviceCode": None, "profileError": None})

        return super().handler(request)

    @staticmethod
    def _serve_range_bytes(request: httpx.Request, data_b: bytes, ct: str, *, etag: str) -> httpx.Response:
        if request.headers.get("if-none-match") == etag:
            return httpx.Response(304, headers={"ETag": etag})
        rng = request.headers.get("range")
        total = len(data_b)
        if rng and rng.startswith("bytes="):
            spec = rng[6:].split(",", 1)[0].strip()
            s_part, _, e_part = spec.partition("-")
            start = int(s_part) if s_part else 0
            end = int(e_part) if e_part else total - 1
            if start >= total or end < start:
                return httpx.Response(416, headers={"Content-Range": f"bytes */{total}", "ETag": etag})
            end = min(end, total - 1)
            chunk = data_b[start:end + 1]
            return httpx.Response(
                206,
                content=b"" if request.method == "HEAD" else chunk,
                headers={
                    "Content-Type": ct,
                    "Content-Range": f"bytes {start}-{end}/{total}",
                    "Content-Length": str(len(chunk)),
                    "Accept-Ranges": "bytes",
                    "ETag": etag,
                },
            )
        return httpx.Response(
            200,
            content=b"" if request.method == "HEAD" else data_b,
            headers={
                "Content-Type": ct,
                "Content-Length": str(total),
                "Accept-Ranges": "bytes",
                "ETag": etag,
            },
        )


class FavoritesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cfg = Config(
            WeChatConfig(token="secret-token"),
            TelegramConfig(api_id=1, api_hash="x", bot_token="y"),
            BridgeConfig(create_interval_seconds=0, sync_avatar=False),
            Path(self.tmp.name) / "config.toml",
        )
        self.daemon = FavDaemon()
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
        await self.b.wx.resolve_account()

        self.daemon.add_contact(BOB, "小王", remark="小王", relation="friend")
        self.daemon.add_thread(ROOM, "读书群", kind="group")
        self.b.store.link(ROOM, -602, "👥 读书群")

        self.daemon.add_fav_tag(1, "工作", 2)
        self.daemon.add_fav_tag(2, "稍后看", 1)

        self.daemon.add_fav(
            101, "link",
            title="Rust 异步编程实战",
            description="深入理解 Tokio",
            tags=[{"id": 1, "name": "工作"}],
            source={"from": BOB, "chat": ROOM, "sourceId": None},
            link={"url": "https://example.com/rust", "title": "Rust 异步编程实战", "description": "深入理解 Tokio"},
        )
        self.daemon.add_fav(
            102, "location",
            title="西湖景区",
            location={"poiName": "断桥残雪", "label": "杭州市西湖区", "latitude": 30.259123, "longitude": 120.151456},
        )
        self.daemon.add_fav(
            103, "chat_history",
            title="项目评审记录",
            tags=[{"id": 1, "name": "工作"}, {"id": 2, "name": "稍后看"}],
            chat_history=[
                {"type": "text", "senderName": "小王", "time": "10:00", "sentAt": None, "description": "周三发布 v4.1"},
                {"type": "image", "senderName": "老李", "time": "10:02", "sentAt": None, "description": None},
            ],
        )
        self.daemon.add_fav(
            104, "note",
            title="旅行清单",
            description="护照、充电器",
            data_items=[
                {"type": "file", "typeCode": 8, "title": "行程单.pdf", "description": None, "format": "pdf", "size": 2_500_000},
            ],
        )

    async def asyncTearDown(self):
        await self.b.close()
        self.b.store.db.close()
        self.tmp.cleanup()

    @staticmethod
    def labels(buttons) -> list[str]:
        return [b.text for row in (buttons or []) for b in row]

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

    async def test_browse_pagination_filters_and_search(self):
        # Add extra items to test pagination (> 8)
        for fid in range(200, 207):
            self.daemon.add_fav(fid, "text", description=f"备忘条 {fid}")

        txt, kw = await self.private("/fav")
        self.assertIn("微信收藏夹", txt)
        self.assertIn("128.0 MB / 2.00 GB", txt)
        self.assertIn("Rust 异步编程实战", txt)
        self.assertIn("下一页 ➡️", self.labels(kw["buttons"]))

        # Next page -> Prev page
        cb_p2 = await self.click(kw["buttons"], "下一页")
        self.assertIn("第 2 页", cb_p2.edits[-1][0])
        self.assertIn("⬅️ 上一页", self.labels(cb_p2.edits[-1][1]["buttons"]))
        cb_p1 = await self.click(cb_p2.edits[-1][1]["buttons"], "上一页")
        self.assertIn("Rust 异步编程实战", cb_p1.edits[-1][0])

        # Filter by tag via UI
        cb_tags = await self.click(kw["buttons"], "按标签")
        self.assertIn("工作", cb_tags.edits[-1][0])
        cb_tag_list = await self.click(cb_tags.edits[-1][1]["buttons"], "工作")
        self.assertIn("🏷 工作", cb_tag_list.edits[-1][0])
        self.assertIn("Rust 异步编程实战", cb_tag_list.edits[-1][0])
        self.assertNotIn("旅行清单", cb_tag_list.edits[-1][0])

        # Filter by type via command & UI
        link_txt, _ = await self.private("/fav 链接")
        self.assertIn("🔗 链接", link_txt)
        self.assertIn("Rust 异步编程实战", link_txt)
        self.assertNotIn("西湖景区", link_txt)

        cb_types = await self.click(kw["buttons"], "按类型")
        cb_note = await self.click(cb_types.edits[-1][1]["buttons"], "笔记")
        self.assertIn("旅行清单", cb_note.edits[-1][0])

        # Keyword search across recent items
        s_txt, _ = await self.private("/fav Tokio")
        self.assertIn("搜索收藏「Tokio」", s_txt)
        self.assertIn("Rust 异步编程实战", s_txt)

    async def test_detail_rendering_for_link_location_chat_history_and_attachments(self):
        # Link detail with resolved source & URL button
        txt, kw = await self.private("/fav 101")
        self.assertIn("Rust 异步编程实战", txt)
        self.assertIn("来源：小王 · 群「读书群」", txt)
        self.assertIn("标签：工作", txt)
        self.assertIn("https://example.com/rust", txt)
        url_btn = kw["buttons"][0][0]
        self.assertIn("打开链接", url_btn.text)
        self.assertEqual(getattr(url_btn, "url", None) or getattr(url_btn.type, "url", None), "https://example.com/rust")

        # Location detail
        loc_txt, _ = await self.private("/fav 102")
        self.assertIn("断桥残雪 — 杭州市西湖区", loc_txt)
        self.assertIn("30.259123, 120.151456", loc_txt)

        # Chat history detail
        ch_txt, _ = await self.private("/fav 103")
        self.assertIn("聊天记录（共 2 条）", ch_txt)
        self.assertIn("周三发布 v4.1", ch_txt)

        # Note with file attachment metadata
        note_txt, _ = await self.private("/fav 104")
        self.assertIn("行程单.pdf", note_txt)
        self.assertIn("PDF · 2.4 MB", note_txt)
        self.assertIn("暂不支持直接下载原文件", note_txt)

    async def test_item_tag_picker_cli_tag_ops_and_delete(self):
        # Interactive tag picker on detail card
        _, kw = await self.private("/fav 101")
        cb_tp = await self.click(kw["buttons"], "编辑标签")
        self.assertIn("✅ 工作", self.labels(cb_tp.edits[-1][1]["buttons"]))
        self.assertIn("⬜ 稍后看", self.labels(cb_tp.edits[-1][1]["buttons"]))

        # Toggle 稍后看 on and 工作 off, then save -> sends both addTags and removeTags
        cb_t1 = await self.click(cb_tp.edits[-1][1]["buttons"], "稍后看")
        cb_t2 = await self.click(cb_t1.edits[-1][1]["buttons"], "工作")
        cb_save = await self.click(cb_t2.edits[-1][1]["buttons"], "保存标签")
        method, path, body, _ = self.daemon.calls[-2]
        self.assertEqual((method, path, body), ("PATCH", "favorites/101", {"addTags": [2], "removeTags": [1]}))
        self.assertIn("已更新收藏标签", cb_save.edits[-1][0])
        self.assertIn("标签：稍后看", cb_save.edits[-1][0])

        # CLI tag add (creates new tag), rename, and delete with confirmation
        add_txt, _ = await self.private("/fav tag add 101 精选")
        self.assertIn("添加标签「<b>精选</b>」", add_txt)
        ren_txt, _ = await self.private("/fav tag rename 精选 | 长期置顶")
        self.assertIn("重命名为「长期置顶」", ren_txt)
        del_ask_txt, del_ask_kw = await self.private("/fav tag del 长期置顶")
        self.assertIn("确定要删除收藏标签", del_ask_txt)
        cb_tdel = await self.click(del_ask_kw["buttons"], "确认删除")
        self.assertIn("删除收藏标签「长期置顶」已完成", cb_tdel.edits[-1][0])

        # Delete favorite via detail card two-step confirmation
        cb_del_ask = await self.click(cb_save.edits[-1][1]["buttons"], "删除收藏")
        self.assertIn("确定要删除收藏 <code>101</code>", cb_del_ask.edits[-1][0])
        cb_del = await self.click(cb_del_ask.edits[-1][1]["buttons"], "确认删除")
        self.assertEqual(self.daemon.calls[-1][:2], ("DELETE", "favorites/101"))
        self.assertIn("删除收藏 <code>101</code>已完成", cb_del.edits[-1][0])
        self.assertNotIn(101, self.daemon.fav_by_id)

        # Error translation (403 forbidden)
        self.daemon.http_error = (403, "forbidden")
        err_txt, _ = await self.private("/fav tag add 102 测试")
        self.assertIn("admin 权限", err_txt)

    def test_helpers_validate_and_format(self):
        self.assertEqual(validate_fav_tag_name("  笔记  "), ("笔记", None))
        self.assertIsNotNone(validate_fav_tag_name("")[1])
        self.assertIsNotNone(validate_fav_tag_name("a" * 29)[1])
        self.assertEqual(_fmt_bytes(512), "512 B")
        self.assertEqual(_fmt_bytes(2048), "2.0 KB")

        # v4.4.0 note text validation limits
        self.assertEqual(validate_fav_note_text("第一行\r\n\r\n第二行"), ("第一行\n\n第二行", None))
        self.assertIsNotNone(validate_fav_note_text("")[1])
        self.assertIsNotNone(validate_fav_note_text("\n  \n")[1])
        self.assertIsNotNone(validate_fav_note_text("a\x00b")[1])
        self.assertIsNotNone(validate_fav_note_text("x" * 10_001)[1])
        self.assertIsNotNone(validate_fav_note_text(("a" * 5000 + "\n") * 20 + "b")[1])
        self.assertEqual(fav_note_html_byte_len("a & b\n\nc"), len("<p>a &amp; b</p><br/><p>c</p>".encode()))

    async def test_v44_native_note_create_edit_and_conflict_commands(self):
        from tests.fakes import tg_event

        # 1) WeChatClient enforces exactly one of message_id / text / note_text
        with self.assertRaises(ValueError):
            await self.b.wx.add_favorite()
        with self.assertRaises(ValueError):
            await self.b.wx.add_favorite(text="a", note_text="b")

        # 2) Private `/fav note` creates a native note (multiline with blank line preserved)
        txt, kw = await self.private("/fav note\n露营清单\n\n帐篷\n炉头")
        self.assertIn("新建收藏笔记", txt)
        self.assertEqual(
            self.daemon.calls[-1][:3],
            ("POST", "favorites", {"note": {"text": "露营清单\n\n帐篷\n炉头"}}),
        )
        new_fid = max(self.daemon.fav_by_id)
        self.assertEqual(self.daemon.fav_by_id[new_fid]["type"], "note")

        # Bare `/fav 笔记` still filters by type `note` and hydrates untitled native note titles
        list_txt, _ = await self.private("/fav 笔记")
        self.assertIn("📝 笔记", list_txt)
        self.assertIn("露营清单", list_txt)

        # Detail view renders native note body cleanly and hides internal `.htm` body file
        det_txt, _ = await self.private(f"/fav {new_fid}")
        self.assertIn("露营清单", det_txt)
        self.assertIn("炉头", det_txt)
        self.assertNotIn(".htm", det_txt)
        self.assertNotIn("附件 / 条目", det_txt)

        # 3) Private `/fav edit <id> <new text>` updates native note via PUT .../note
        ed_txt, _ = await self.private(f"/fav edit {new_fid}\n露营清单\n帐篷\n睡袋")
        self.assertIn(f"已更新收藏笔记 <code>{new_fid}</code>", ed_txt)
        self.assertEqual(
            self.daemon.calls[-1][:3],
            ("PUT", f"favorites/{new_fid}/note", {"text": "露营清单\n帐篷\n睡袋"}),
        )
        det_after, _ = await self.private(f"/fav {new_fid}")
        self.assertIn("睡袋", det_after)

        # 4) Conflict copy outcome surfaces conflictCopyId + both jump buttons
        copy_item = self.daemon.add_native_note(888, "冲突修改版", title="Conflicting edit(2026-4-17)")
        self.daemon.note_edit_override = {
            "outcome": "conflict_copy",
            "conflictCopyId": copy_item["id"],
            "serviceCode": None,
            "profileError": None,
        }
        try:
            cf_txt, cf_kw = await self.private(f"/fav edit {new_fid} 冲突修改版")
            self.assertIn("冲突副本", cf_txt)
            self.assertIn("888", cf_txt)
            btn_labels = self.labels(cf_kw["buttons"])
            self.assertIn("📄 查看冲突副本", btn_labels)
            self.assertIn("📝 查看原笔记", btn_labels)
        finally:
            self.daemon.note_edit_override = None

        # 5) Attempting to edit non-note or titled/media note returns friendly errors
        err_not_note, _ = await self.private("/fav edit 101 改成笔记")
        self.assertIn("不是微信笔记", err_not_note)
        err_media, _ = await self.private("/fav edit 104 改成纯文本")
        self.assertIn("暂不支持编辑该收藏笔记", err_media)
        err_conflict_copy, _ = await self.private("/fav edit 888 改冲突副本")
        self.assertIn("暂不支持编辑该收藏笔记", err_conflict_copy)

        # 6) Bridged chat `/fav note <text>` also creates native note
        self.b.store.link(BOB, -611, "小王")
        await self.b.on_tg_message(tg_event(-611, 401, "/fav note 聊天里顺手建一篇笔记"))
        self.assertEqual(
            self.daemon.calls[-1][:3],
            ("POST", "favorites", {"note": {"text": "聊天里顺手建一篇笔记"}}),
        )
        self.assertIn("新建收藏笔记", self.b.bot.sent[-1].text)

        # 7) `/fav help` documents note creation & editing
        help_txt, _ = await self.private("/fav help")
        self.assertIn("/fav note", help_txt)
        self.assertIn("/fav edit", help_txt)


def _make_init_data(bot_token: str, user_id: int) -> str:
    pairs = {
        "auth_date": str(int(time.time())),
        "user": json.dumps({"id": user_id, "first_name": "Owner"}, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


class FavoritesMiniAppTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.bot_token = "123456:FAV_TEST_TOKEN"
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
        self.daemon = FavDaemon()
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
        await self.b.wx.resolve_account()

        self.daemon.add_contact(BOB, "小王", remark="小王", relation="friend")
        self.daemon.add_thread(ROOM, "读书群", kind="group")
        self.b.store.link(ROOM, -602, "👥 读书群")

        self.daemon.add_fav_tag(1, "工作", 2)
        self.daemon.add_fav_tag(2, "稍后看", 1)

        self.daemon.add_fav(
            101, "link",
            title="Rust 异步编程实战[呲牙]",
            description="深入理解 Tokio[玫瑰]",
            tags=[{"id": 1, "name": "工作"}],
            source={"from": BOB, "chat": ROOM, "sourceId": None},
            created_at=1_724_000_000,
            updated_at=1_724_000_000,
            link={"url": "https://example.com/rust", "title": "Rust 异步编程实战", "description": "深入理解 Tokio"},
        )
        self.daemon.add_fav(
            104, "file",
            title="行程单.pdf",
            description="出行安排",
            data_items=[
                {"type": "file", "typeCode": 8, "title": "行程单.pdf", "description": None, "format": "pdf", "size": 2_500_000},
            ],
        )
        self.daemon.add_fav(105, "image", title="风景照")
        self.daemon.add_fav(106, "video", title="旅行片段")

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

    @staticmethod
    def btn_url(btn) -> str | None:
        return getattr(btn, "url", None) or getattr(btn.type, "url", None)

    async def test_favorites_mini_app_links_auth_and_rpc(self):
        # 1) Bare /fav uses compact Mini App prompt; filtered/detail commands still attach Mini App URL buttons
        txt_list, kw_list = await self.private("/fav")
        self.assertEqual(txt_list, "点击下方按钮在 Mini App 中打开")
        self.assertEqual(len(kw_list["buttons"]), 1)
        self.assertEqual(len(kw_list["buttons"][0]), 1)
        self.assertEqual(kw_list["buttons"][0][0].text, "收藏夹")
        self.assertEqual(self.btn_url(kw_list["buttons"][0][0]), "https://t.me/mybot/app?startapp=f_list")

        _, kw_detail = await self.private("/fav 101")
        self.assertEqual(self.btn_url(kw_detail["buttons"][0][0]), "https://t.me/mybot/app?startapp=f_i_101")

        _, kw_type = await self.private("/fav 链接")
        self.assertEqual(self.btn_url(kw_type["buttons"][0][0]), "https://t.me/mybot/app?startapp=f_k_link")

        _, kw_tags = await self.private("/fav tags")
        self.assertEqual(self.btn_url(kw_tags["buttons"][0][0]), "https://t.me/mybot/app?startapp=f_list")

        # 2) Shell page served via tgWebAppStartParam
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=f_list") as r:
            self.assertEqual(r.status, 200)
            html_list = await r.text()
            self.assertIn("收藏", html_list)
            self.assertIn('"eid": "list"', html_list)
            self.assertIn("Content-Security-Policy", r.headers)

        async with self.http.get(f"{self.base}/?tgWebAppStartParam=f_i_101") as r:
            self.assertEqual(r.status, 200)
            html_item = await r.text()
            self.assertIn('"initialFavId": 101', html_item)

        async with self.http.get(f"{self.base}/?tgWebAppStartParam=f_t_1") as r:
            self.assertEqual(r.status, 200)
            self.assertIn('"initialTag": 1', await r.text())

        async with self.http.get(f"{self.base}/?tgWebAppStartParam=f_k_link") as r:
            self.assertEqual(r.status, 200)
            self.assertIn('"initialType": "link"', await r.text())

        # 3) Missing or foreign initData rejected with 403
        async with self.http.post(f"{self.base}/favorites/list/data", json={"action": "list"}) as r:
            self.assertEqual(r.status, 403)
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "list", "initData": _make_init_data(self.bot_token, 111)},
        ) as r:
            self.assertEqual(r.status, 403)

        # 4) Owner initData lists enriched items, usage, tags, and returns reusable ticket
        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "list", "initData": good_init},
        ) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()
        ticket = data["ticket"]
        self.assertTrue(ticket)
        self.assertEqual(data["usage"]["text"], "128.0 MB / 2.00 GB")
        self.assertEqual(len(data["tags"]), 2)
        self.assertEqual(len(data["items"]), 4)
        it101 = data["items"][0]
        self.assertEqual(it101["title"], "Rust 异步编程实战😁")
        self.assertEqual(it101["description"], "深入理解 Tokio🌹")
        self.assertEqual(it101["sourceName"], "小王 · 群「读书群」")
        self.assertRegex(it101["dateText"], r"^\d{4}年\d{1,2}月\d{1,2}日$")
        it104 = next(x for x in data["items"] if x["id"] == 104)
        self.assertEqual(it104["fileExt"], "pdf")

        # 5) Virtual `media` category combines image + video + sight
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "list", "type": "media", "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            mdata = await r.json()
        self.assertEqual([x["id"] for x in mdata["items"]], [105, 106])

        # 6) Search & detail via ticket auth
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "search", "query": "Tokio", "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            sdata = await r.json()
        self.assertEqual([x["id"] for x in sdata["items"]], [101])

        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 101, "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            ddata = await r.json()
        self.assertEqual(ddata["item"]["link"]["url"], "https://example.com/rust")
        self.assertEqual(ddata["item"]["sourceName"], "小王 · 群「读书群」")

        # 7) Edit tags (toggle existing ID + create new tag name + remove old ID)
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "edit_tags", "favId": 101, "addTags": [2, "精选"], "removeTags": [1], "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            edata = await r.json()
        self.assertTrue(edata["ok"])
        self.assertEqual({t["name"] for t in edata["item"]["tags"]}, {"稍后看", "精选"})
        self.assertIn("精选", {t["name"] for t in edata["tags"]})

        # 8) Rename tag, validation error, and delete tag
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "rename_tag", "tagId": 2, "name": "待精读", "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            rdata = await r.json()
        self.assertTrue(rdata["ok"])
        self.assertIn("待精读", {t["name"] for t in rdata["tags"]})

        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "rename_tag", "tagId": 2, "name": "a" * 29, "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 400)

        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "delete_tag", "tagId": 2, "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            dtdata = await r.json()
        self.assertTrue(dtdata["ok"])
        self.assertNotIn(2, {t["id"] for t in dtdata["tags"]})

        # 9) Delete favorite item
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "delete_fav", "favId": 101, "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            deldata = await r.json()
        self.assertTrue(deldata["ok"])
        self.assertNotIn(101, self.daemon.fav_by_id)

    async def test_favorites_plain_https_signed_url_mode(self):
        self.b.web_app.app_name = ""
        url = self.b.web_app.favorites_link()
        self.assertTrue(url.startswith("https://example.com/wxcall/favorites/list?sig="))
        sig = parse_qs(urlsplit(url).query)["sig"][0]

        async with self.http.get(f"{self.base}/favorites/list?sig={sig}") as r:
            self.assertEqual(r.status, 200)
            self.assertIn("收藏", await r.text())

        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "list", "sig": sig},
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(len((await r.json())["items"]), 4)

        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "list", "sig": "bad_sig"},
        ) as r:
            self.assertEqual(r.status, 403)

    async def test_v42_add_favorite_from_private_chat_reply_and_mini_app(self):
        from bridge.web import load_text
        from tests.fakes import tg_event

        # 1) Private `/fav add <text>`
        txt, kw = await self.private("/fav add 明天上午十点开会")
        self.assertIn("新建文字收藏", txt)
        self.assertEqual(self.daemon.calls[-1][:3], ("POST", "favorites", {"text": "明天上午十点开会"}))
        self.assertIn("在收藏夹中查看", kw["buttons"][0][0].text)

        # 2) Bridged chat replying `/fav` to a mapped WeChat message auto-cleans cmd & reply on applied success
        self.b._cmd_notice_ttl = 0.01
        self.b.store.link(BOB, -610, "小王")
        self.b.store.map_message(-610, "user", 301, BOB, "wx_msg_save_1", "9301")
        await self.b.on_tg_message(tg_event(-610, 302, "/fav", reply_to=301))
        self.assertEqual(self.daemon.calls[-1][:3], ("POST", "favorites", {"messageId": "wx_msg_save_1"}))
        fav_msg_reply = self.b.bot.sent[-1]
        self.assertIn("收藏该消息", fav_msg_reply.text)
        self.assertIn("在收藏夹中查看", fav_msg_reply.kwargs["buttons"][0][0].text)
        self.assertIn(302, self.b.user.deleted)

        # Unsupported message type error surfaces friendly Chinese message and stays visible
        self.daemon.http_error = (400, "unsupported_favorite_message_type")
        try:
            await self.b.on_tg_message(tg_event(-610, 303, "/fav", reply_to=301))
            fav_err_reply = self.b.bot.sent[-1]
            self.assertIn("暂不支持收藏该类型的消息", fav_err_reply.text)
            self.assertNotIn(303, self.b.user.deleted)
        finally:
            self.daemon.http_error = None

        # Bridged chat `/fav add <text>`, `/fav note <text>`, and bare `/fav` usage hint
        await self.b.on_tg_message(tg_event(-610, 304, "/fav add 群里顺手记一条"))
        self.assertEqual(self.daemon.calls[-1][:3], ("POST", "favorites", {"text": "群里顺手记一条"}))
        fav_add_reply = self.b.bot.sent[-1]
        self.assertIn(304, self.b.user.deleted)

        await self.b.on_tg_message(tg_event(-610, 306, "/fav note 群里顺手写笔记"))
        fav_note_reply = self.b.bot.sent[-1]
        self.assertIn("新建收藏笔记", fav_note_reply.text)
        self.assertIn(306, self.b.user.deleted)

        await self.b.on_tg_message(tg_event(-610, 305, "/fav"))
        fav_usage_reply = self.b.bot.sent[-1]
        self.assertIn("请回复一条消息", fav_usage_reply.text)
        self.assertNotIn(305, self.b.user.deleted)

        # `unconfirmed` outcome stays visible (not treated as confirmed applied)
        self.daemon.add_outcome = "unconfirmed"
        try:
            await self.b.on_tg_message(tg_event(-610, 307, "/fav add 未确认收藏"))
            fav_unconf_reply = self.b.bot.sent[-1]
            self.assertIn("未收到明确回执", fav_unconf_reply.text)
            self.assertNotIn(307, self.b.user.deleted)
        finally:
            self.daemon.add_outcome = "applied"

        await asyncio.sleep(0.06)
        self.assertIn(fav_msg_reply.id, self.b.bot.deleted)
        self.assertIn(fav_add_reply.id, self.b.bot.deleted)
        self.assertIn(fav_note_reply.id, self.b.bot.deleted)
        self.assertNotIn(fav_err_reply.id, self.b.bot.deleted)
        self.assertNotIn(fav_usage_reply.id, self.b.bot.deleted)
        self.assertNotIn(fav_unconf_reply.id, self.b.bot.deleted)

        # 3) Favorites Mini App `add_text` RPC & HTML check
        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "add_text", "text": "   ", "initData": good_init},
        ) as r:
            self.assertEqual(r.status, 400)

        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "add_text", "text": "Mini App 记事本条目", "initData": good_init},
        ) as r:
            self.assertEqual(r.status, 200)
            added = await r.json()
        self.assertTrue(added["ok"])
        self.assertEqual(added["outcome"], "applied")
        self.assertEqual(added["item"]["title"], "Mini App 记事本条目")
        self.assertIn("addFavBtn", load_text("favorites.html"))
        self.assertIn("add_note", load_text("favorites.html"))

    async def test_favorites_filehelper_markdown_note_and_template_invariants(self):
        from bridge.web import load_text

        # 1) `filehelper` resolves to 文件传输助手
        self.daemon.add_fav(
            107, "image",
            source={"from": "filehelper", "chat": None, "sourceId": None},
        )
        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "list", "initData": good_init},
        ) as r:
            self.assertEqual(r.status, 200)
            data = await r.json()
        it107 = next(x for x in data["items"] if x["id"] == 107)
        self.assertEqual(it107["sourceName"], "文件传输助手")
        # Only actually present categories are returned (no mini_program/note/chat_history/location)
        self.assertEqual(data["availableTypes"], ["media", "link", "file"])

        # 2) Multiline Markdown note saved via add_text RPC
        md_text = "# 会议纪要\n- [ ] 确认设计\n**重点**"
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "add_text", "text": md_text, "ticket": data["ticket"]},
        ) as r:
            self.assertEqual(r.status, 200)
            md_res = await r.json()
        self.assertTrue(md_res["ok"])
        self.assertEqual(md_res["item"]["title"], md_text)

        # 3) Template structural & bug-fix invariants
        html = load_text("favorites.html")
        self.assertNotIn("backdrop-filter", html)
        self.assertNotIn("🧩", html)
        self.assertIn("addFavBtn", html)
        self.assertIn("add_note", html)
        self.assertEqual(html.count("addFavBtn.addEventListener"), 1)
        self.assertIn("note_editor", html)
        self.assertIn("noteToolbar", html)
        self.assertIn("renderMarkdownToFragment", html)
        self.assertIn("visibleCats", html)
        self.assertIn("availableTypes", html)
        self.assertIn("favPopover", html)
        self.assertIn("selectDock", html)
        self.assertIn("tag_editor", html)
        self.assertIn("batch_edit_tags", html)
        self.assertIn("batch_delete_fav", html)
        # Ensure loadList clears `loading = false` BEFORE calling `renderListView()`
        load_start = html.index("async function loadList")
        load_end = html.index("async function openDetail", load_start)
        load_fn = html[load_start:load_end]
        self.assertLess(load_fn.index("loading = false"), load_fn.index("renderListView()"))

    async def test_favorites_batch_edit_tags_and_batch_delete_rpc(self):
        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "batch_edit_tags", "favIds": [105, 106], "addTags": [1, "旅行"], "initData": good_init},
        ) as r:
            self.assertEqual(r.status, 200)
            bres = await r.json()
        self.assertTrue(bres["ok"])
        self.assertEqual(bres["updatedIds"], [105, 106])
        self.assertEqual(bres["failedCount"], 0)
        self.assertIn("旅行", {t["name"] for t in bres["tags"]})
        self.assertEqual({t["name"] for t in self.daemon.fav_by_id[105]["tags"]}, {"工作", "旅行"})
        self.assertEqual({t["name"] for t in self.daemon.fav_by_id[106]["tags"]}, {"工作", "旅行"})

        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "batch_delete_fav", "favIds": [105, 106], "ticket": bres["ticket"]},
        ) as r:
            self.assertEqual(r.status, 200)
            dres = await r.json()
        self.assertTrue(dres["ok"])
        self.assertEqual(dres["deletedIds"], [105, 106])
        self.assertEqual(dres["failedCount"], 0)
        self.assertNotIn(105, self.daemon.fav_by_id)
        self.assertNotIn(106, self.daemon.fav_by_id)

    async def test_favorites_detail_emits_mini_app_reader_urls_for_links_and_markdown(self):
        from bridge.web import load_text

        oa_url = "https://mp.weixin.qq.com/s/fav_oa_article"
        bili_url = "https://b23.tv/favVid1"
        dy_url = "https://v.douyin.com/FavDy1/"
        xhs_url = "https://www.xiaohongshu.com/explore/66112233445566778899aabb"
        md_url = "https://example.com/docs/guide"
        tg_url = "https://t.me/demo_chan/1"
        self.daemon.add_fav(
            120, "link", title="收藏的公众号文章",
            link={"url": oa_url, "title": "收藏的公众号文章", "description": "摘要"},
        )
        self.daemon.add_fav(
            121, "note", title="学习笔记",
            description=f"推荐阅读 [指南]({md_url})、[B站]({bili_url})、[抖音]({dy_url})、[小红书]({xhs_url}) 和 [频道]({tg_url})",
        )
        self.daemon.add_fav(
            122, "link", title="收藏的小红书笔记",
            link={"url": xhs_url, "title": "收藏的小红书笔记", "description": "摘要"},
        )
        self.daemon.add_fav(
            123, "link", title="收藏的 B 站视频",
            link={"url": bili_url, "title": "收藏的 B 站视频", "description": "摘要"},
        )
        good_init = _make_init_data(self.bot_token, 999)

        # OA & Bilibili links emit `t.me/<bot>/<app>?startapp=r_<aid>` so favorites.html opens them in a
        # separate Mini App sheet inside Telegram via web_app_open_tg_link (keeps Favorites open underneath).
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 120, "initData": good_init},
        ) as r:
            self.assertEqual(r.status, 200)
            d_link = await r.json()
        oa_rurl = d_link["item"]["link"]["readerUrl"]
        self.assertTrue(oa_rurl.startswith("https://t.me/mybot/app?startapp=r_"), oa_rurl)
        async with self.http.get(f"{self.base}/?tgWebAppStartParam={oa_rurl.rsplit('startapp=', 1)[1]}") as r:
            self.assertEqual(r.status, 200)
            self.assertIn(oa_url, await r.text())

        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 123, "ticket": d_link["ticket"]},
        ) as r:
            self.assertEqual(r.status, 200)
            d_bili = await r.json()
        self.assertTrue(d_bili["item"]["link"]["readerUrl"].startswith("https://t.me/mybot/app?startapp=r_"))

        # Same-origin Xiaohongshu link keeps /read/{aid}?back=1
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 122, "ticket": d_bili["ticket"]},
        ) as r:
            self.assertEqual(r.status, 200)
            d_xhs = await r.json()
        xhs_rurl = d_xhs["item"]["link"]["readerUrl"]
        self.assertTrue(xhs_rurl.startswith("/wxcall/read/") and xhs_rurl.endswith("?back=1"), xhs_rurl)

        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 121, "ticket": d_xhs["ticket"]},
        ) as r:
            self.assertEqual(r.status, 200)
            d_note = await r.json()
        rlinks = d_note["item"]["readerLinks"]
        self.assertEqual(set(rlinks.keys()), {md_url, bili_url, dy_url, xhs_url})
        self.assertTrue(rlinks[md_url].startswith("https://t.me/mybot/app?startapp=r_"))
        self.assertTrue(rlinks[bili_url].startswith("https://t.me/mybot/app?startapp=r_"))
        self.assertTrue(rlinks[dy_url].startswith("https://t.me/mybot/app?startapp=r_"))
        self.assertTrue(rlinks[xhs_url].startswith("/wxcall/read/") and rlinks[xhs_url].endswith("?back=1"))
        self.assertNotIn(tg_url, rlinks)

        self.b.cfg.bridge.links_in_app = False
        try:
            async with self.http.post(
                f"{self.base}/favorites/list/data",
                json={"action": "detail", "favId": 120, "ticket": d_note["ticket"]},
            ) as r:
                self.assertEqual(r.status, 200)
                d_oa_off = await r.json()
            self.assertEqual(d_oa_off["item"]["link"]["readerUrl"], "")
            self.b.cfg.bridge.xhs_reader = False
            async with self.http.post(
                f"{self.base}/favorites/list/data",
                json={"action": "detail", "favId": 122, "ticket": d_note["ticket"]},
            ) as r:
                self.assertEqual(r.status, 200)
                d_off = await r.json()
            self.assertEqual(d_off["item"]["link"]["readerUrl"], "")
        finally:
            self.b.cfg.bridge.links_in_app = True
            self.b.cfg.bridge.xhs_reader = True

        html_src = load_text("favorites.html")
        self.assertIn("openShareUrl(fav.link.url, fav.link.readerUrl || '')", html_src)
        self.assertIn("openShareUrl(href, readerLinks && readerLinks[href])", html_src)
        self.assertIn("if (/^https:\\/\\/t\\.me(\\/|$)/i.test(readerUrl))", html_src)
        self.assertIn("postTg('web_app_open_tg_link', {path_full: rp})", html_src)
        self.assertIn("mp\\.weixin\\.qq\\.com", html_src)

    async def test_v44_favorites_profile_busy_auto_retry_and_friendly_errors(self):
        from bridge.favorites import _fav_api_error
        from bridge.wechat import WeChatError

        # 1) Transient 503 profile_busy on GET /favorites is retried automatically by WeChatClient._req
        self.b.wx._read_retry_delays = (0.0,)
        orig_handler = self.daemon.handler
        busy_left = 1

        def flaky_handler(request: httpx.Request) -> httpx.Response:
            nonlocal busy_left
            if request.method == "GET" and request.url.path.endswith("/favorites") and busy_left > 0:
                busy_left -= 1
                return httpx.Response(503, json={"error": {"code": "profile_busy", "retryable": True}})
            return orig_handler(request)

        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(flaky_handler),
            base_url="http://mock/v1/",
            headers={"Authorization": "Bearer secret-token"},
        )
        page = await self.b.wx.favorites(limit=10)
        self.assertEqual(busy_left, 0)
        self.assertIsInstance(page["items"], list)

        # 2) Friendly Chinese mappings for v4.4.0 profile_busy and favorite note codes
        self.assertIn("正在同步写入", _fav_api_error(WeChatError(503, "profile_busy", True)))
        self.assertIn("暂时不可读", _fav_api_error(WeChatError(409, "profile_unavailable", False)))
        self.assertIn("刷新收藏详情失败", _fav_api_error(WeChatError(502, "favorite_details_failed", False)))
        self.assertIn("尚未同步完整", _fav_api_error(WeChatError(409, "favorite_details_incomplete", False)))
        self.assertIn("暂不支持编辑该收藏笔记", _fav_api_error(WeChatError(400, "unsupported_favorite_note", False)))
        self.assertIn("不是微信笔记", _fav_api_error(WeChatError(400, "favorite_not_a_note", False)))
        self.assertIn("冲突副本未能保存", _fav_api_error(WeChatError(409, "favorite_note_conflict_unsaved", False)))
        self.assertIn("安全验证", _fav_api_error(WeChatError(409, "favorites_security_check_required", False)))

    async def test_v44_favorites_link_detail_share_to_moments(self):
        from bridge.web import load_text

        self.daemon.add_fav(
            130, "link", title="收藏的好文章",
            link={"url": "https://mp.weixin.qq.com/s/fav130", "title": "收藏的好文章", "description": "摘要"},
        )
        self.daemon.add_fav(131, "text", title="纯文本收藏", description="没有链接")
        good_init = _make_init_data(self.bot_token, 999)

        # Link detail enables canShareToMoments and share_to_moments returns a draft pageUrl
        self.b.web_app.invalidate_all_caches()
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 130, "initData": good_init},
        ) as r:
            self.assertEqual(r.status, 200)
            d44 = await r.json()
        self.assertTrue(d44["item"]["canShareToMoments"])
        ticket = d44["ticket"]

        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "share_to_moments", "favId": 130, "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            sh = await r.json()
        self.assertTrue(sh["ok"])
        self.assertTrue(sh["pageUrl"].startswith("/wxcall/?tgWebAppStartParam=m_s_"))
        self.assertTrue(sh["pageUrl"].endswith("&back=1"))

        # Following the returned pageUrl serves the Moments Mini App with that share draft preloaded
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{sh['pageUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertIn(f'"initialShareDraftId": "{sh["draftId"]}"', await r.text())

        # Non-link favorite refuses share_to_moments cleanly with 400
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "share_to_moments", "favId": 131, "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 400)
            self.assertIn("不包含可分享的网页链接", (await r.json())["error"])

        html_src = load_text("favorites.html")
        self.assertIn("share_to_moments", html_src)
        self.assertIn("分享到朋友圈", html_src)

    async def test_v44_favorites_mini_app_native_note_create_edit_and_conflict(self):
        from bridge.web import load_text

        good_init = _make_init_data(self.bot_token, 999)

        # Pre-seed an untitled native note (created on phone), a rich media note, a titled conflict copy,
        # and a long >800-char phone note
        self.daemon.add_native_note(210, "手机端记事\n第二行内容")
        self.daemon.add_native_note(
            211, "含图笔记",
            extra_data_items=[{"type": "image", "typeCode": 2, "title": "pic.jpg", "description": None, "format": "jpg", "size": 12000}],
        )
        self.daemon.add_native_note(212, "冲突正文", title="Conflicting edit(2026-4-17)")
        long_phone_note = "\n".join(f"第{i:03d}行：这是一段比较长的手机端笔记正文内容" for i in range(60))
        self.daemon.add_native_note(213, long_phone_note)

        # 1) Untitled phone note summary is hydrated in list & searchable by body text; editability gated by note structure
        self.b.web_app.invalidate_all_caches()
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "list", "initData": good_init},
        ) as r:
            self.assertEqual(r.status, 200)
            l44 = await r.json()
        ticket = l44["ticket"]

        it210 = next(x for x in l44["items"] if x["id"] == 210)
        self.assertEqual(it210["previewTitle"], "手机端记事")
        self.assertEqual(it210["previewSub"], "第二行内容")
        self.assertEqual(it210["noteText"], "手机端记事\n第二行内容")

        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "search", "query": "第二行内容", "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            sres = await r.json()
        self.assertEqual([x["id"] for x in sres["items"]], [210])

        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 210, "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            d210 = await r.json()
        self.assertTrue(d210["item"]["canEditNote"])
        self.assertFalse(d210["item"]["noteAbstractTruncated"])
        self.assertEqual(d210["item"]["editableNoteText"], "手机端记事\n第二行内容")
        self.assertEqual(d210["item"]["dataItems"], [])  # internal .htm & text abstract hidden

        # Media-containing note: not editable, real image attachment preserved
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 211, "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            d211 = await r.json()
        self.assertFalse(d211["item"]["canEditNote"])
        self.assertEqual(d211["item"]["noteText"], "含图笔记")
        self.assertEqual(len(d211["item"]["dataItems"]), 1)
        self.assertEqual(d211["item"]["dataItems"][0]["type"], "image")

        # Titled conflict copy note: not editable, body text still rendered cleanly
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 212, "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            d212 = await r.json()
        self.assertFalse(d212["item"]["canEditNote"])
        self.assertEqual(d212["item"]["title"], "Conflicting edit(2026-4-17)")
        self.assertEqual(d212["item"]["noteText"], "冲突正文")

        # Long >800-char phone note flags noteAbstractTruncated=True so UI warns before overwrite
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 213, "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            d213 = await r.json()
        self.assertTrue(d213["item"]["canEditNote"])
        self.assertTrue(d213["item"]["noteAbstractTruncated"])

        # 3) `add_note` RPC validation & lossless >800-char + blank-line + >64KiB body support
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "add_note", "text": "\n  \n", "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 400)

        large_note = "# 大纲\n\n" + ("\n".join("长行内容_" + ("A" * 180) for _ in range(380)))
        self.assertGreater(len(large_note.encode("utf-8")), 64 * 1024)
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "add_note", "text": large_note, "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            created = await r.json()
        self.assertTrue(created["ok"])
        self.assertEqual(created["item"]["type"], "note")
        new_id = created["id"]
        # Re-opening detail restores full text losslessly from verified session cache
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": new_id, "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            dnew = await r.json()
        self.assertTrue(dnew["item"]["canEditNote"])
        self.assertFalse(dnew["item"]["noteAbstractTruncated"])
        self.assertEqual(dnew["item"]["editableNoteText"], large_note)

        # 4) `edit_note` RPC: applied, conflict_copy, unconfirmed, and refused
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "edit_note", "favId": 210, "text": "已修改标题\n\n新段落", "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            ed = await r.json()
        self.assertTrue(ed["ok"])
        self.assertEqual(ed["outcome"], "applied")
        self.assertEqual(ed["item"]["editableNoteText"], "已修改标题\n\n新段落")
        self.assertFalse(ed["item"]["noteAbstractTruncated"])

        self.daemon.note_edit_override = {
            "outcome": "conflict_copy",
            "conflictCopyId": 212,
            "serviceCode": None,
            "profileError": None,
        }
        try:
            async with self.http.post(
                f"{self.base}/favorites/list/data",
                json={"action": "edit_note", "favId": 210, "text": "并发修改内容", "ticket": ticket},
            ) as r:
                self.assertEqual(r.status, 200)
                cf = await r.json()
            self.assertTrue(cf["ok"])
            self.assertEqual(cf["outcome"], "conflict_copy")
            self.assertEqual(cf["conflictCopyId"], 212)
            self.assertIn("冲突副本", cf["message"])
        finally:
            self.daemon.note_edit_override = None

        self.daemon.note_edit_override = {
            "outcome": "unconfirmed",
            "conflictCopyId": None,
            "serviceCode": None,
            "profileError": None,
        }
        try:
            async with self.http.post(
                f"{self.base}/favorites/list/data",
                json={"action": "edit_note", "favId": 210, "text": "待确认内容", "ticket": ticket},
            ) as r:
                self.assertEqual(r.status, 200)
                unc = await r.json()
            self.assertTrue(unc["ok"])
            self.assertEqual(unc["outcome"], "unconfirmed")
        finally:
            self.daemon.note_edit_override = None

        self.daemon.note_edit_override = {
            "outcome": "refused",
            "conflictCopyId": None,
            "serviceCode": -100,
            "profileError": None,
        }
        try:
            async with self.http.post(
                f"{self.base}/favorites/list/data",
                json={"action": "edit_note", "favId": 210, "text": "被拒绝内容", "ticket": ticket},
            ) as r:
                self.assertEqual(r.status, 400)
                self.assertIn("-100", (await r.json())["error"])
        finally:
            self.daemon.note_edit_override = None

        # 5) Template hooks & invariants
        html_src = load_text("favorites.html")
        self.assertIn("add_note", html_src)
        self.assertIn("edit_note", html_src)
        self.assertIn("canEditNote", html_src)
        self.assertIn("openConflictCopyModal", html_src)
        self.assertIn("openOverwriteTruncatedNoteModal", html_src)
        self.assertIn("noteAbstractTruncated", html_src)

    async def test_v45_favorites_error_codes_html_id_and_data_item_fields(self):
        from bridge.favorites import _fav_api_error, _is_fav_note_body_item
        from bridge.formatting import MEDIA_REASONS
        from bridge.wechat import WeChatError

        # 1) All v4.5.0 Favorites/note error codes map to friendly Chinese strings
        expected = {
            "favorite_item_not_found": "找不到该收藏附件条目",
            "favorite_media_too_large": "200 MB",
            "favorite_note_changed": "刷新后重试",
            "favorite_note_item_not_found": "附件不存在",
            "favorite_note_media_limit": "30 个",
            "invalid_favorite_note": "格式无效",
            "image_size_limit": "25 MB",
            "media_expired": "已过期",
            "unsupported_favorite_note": "暂不支持编辑该收藏笔记",
        }
        for code, needle in expected.items():
            self.assertIn(needle, _fav_api_error(WeChatError(400, code, False)), code)
        for code in (
            "favorite_item_not_found",
            "favorite_media_too_large",
            "favorite_note_changed",
            "favorite_note_item_not_found",
            "favorite_note_media_limit",
            "invalid_favorite_note",
        ):
            self.assertIn(code, MEDIA_REASONS)

        # 2) `_is_fav_note_body_item` & `extract_fav_note_info` recognize v4.5.0 `htmlId == "WeNoteHtmlFile"`
        self.assertTrue(_is_fav_note_body_item({"type": "file", "htmlId": "WeNoteHtmlFile", "dataId": "body_1"}))
        rich_note = {
            "id": 310,
            "type": "note",
            "status": "complete",
            "title": None,
            "description": None,
            "dataItems": [
                {
                    "type": "file",
                    "dataId": "body_310",
                    "htmlId": "WeNoteHtmlFile",
                    "title": "note.html",
                    "format": "html",
                    "size": 120,
                },
                {"type": "text", "dataId": "txt_310", "htmlId": None, "description": "图文笔记正文"},
                {
                    "type": "image",
                    "dataId": "img_310",
                    "htmlId": "WeNote_1",
                    "title": "photo.jpg",
                    "format": "jpg",
                    "size": 4096,
                },
            ],
        }
        info = extract_fav_note_info(rich_note)
        self.assertTrue(info["has_body_file"])
        self.assertEqual(info["body_data_id"], "body_310")
        self.assertTrue(info["has_supported_media_only"])
        self.assertFalse(info["is_plain_editable"])
        self.assertEqual(info["note_text"], "图文笔记正文")
        self.assertEqual(len(info["visible_data_items"]), 1)
        self.assertEqual(info["visible_data_items"][0]["dataId"], "img_310")

        # Voice attachment marks `has_supported_media_only=False`
        voice_note = {
            "id": 311,
            "type": "note",
            "status": "complete",
            "dataItems": [
                {"type": "file", "dataId": "body_311", "htmlId": "WeNoteHtmlFile", "size": 60},
                {"type": "voice", "dataId": "v_311", "htmlId": "WeNote_1", "size": 2048},
            ],
        }
        self.assertFalse(extract_fav_note_info(voice_note)["has_supported_media_only"])

        # 3) Mini App `detail` response exposes `dataId` and `htmlId` on visible `dataItems`
        self.daemon.add_fav(
            312,
            "note",
            data_items=rich_note["dataItems"],
        )
        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 312, "initData": good_init},
        ) as r:
            self.assertEqual(r.status, 200)
            detail = await r.json()
        self.assertEqual(len(detail["item"]["dataItems"]), 1)
        self.assertEqual(detail["item"]["dataItems"][0]["dataId"], "img_310")
        self.assertEqual(detail["item"]["dataItems"][0]["htmlId"], "WeNote_1")

    def test_v45_parse_fav_note_html_sanitization_and_blocks_validation(self):
        # 1) Strict sanitization strips scripts/iframes/svg/img/javascript: links & resolves inline/trailing placeholders
        raw_html = (
            '<html><head><title>x</title><script>alert(1)</script></head><body>'
            '<p>第一行<b>加粗</b></p>'
            '<br/>'
            '<p><a href="javascript:alert(2)">危险链接</a> <a href="https://example.com/ok">安全链接</a></p>'
            '<iframe src="https://evil.test">nope</iframe>'
            '<img src="https://evil.test/track.png" onerror="alert(3)">'
            '<wx-object name="WeNote_1"/>'
            '<div id="WeNote_2"><span>内部占位符</span></div>'
            '<p>结尾段</p>'
            '</body></html>'
        )
        visible = [
            {"dataId": "d_img", "htmlId": "WeNote_1", "type": "image"},
            {"dataId": "d_vid", "htmlId": "WeNote_2", "type": "video"},
            {"dataId": "d_trail", "htmlId": "WeNote_3", "type": "file"},
        ]
        parsed = parse_fav_note_html(raw_html, visible)
        self.assertTrue(parsed["hasVisibleContent"])
        self.assertEqual(parsed["referencedDataIds"], ["d_img", "d_vid"])
        self.assertEqual(parsed["trailingDataIds"], ["d_trail"])
        self.assertEqual(parsed["links"], ["https://example.com/ok"])
        dumped = json.dumps(parsed["nodes"], ensure_ascii=False)
        self.assertNotIn("alert(1)", dumped)
        self.assertNotIn("javascript:", dumped)
        self.assertNotIn("evil.test", dumped)
        self.assertNotIn("内部占位符", dumped)
        self.assertIn('"type": "attachment"', dumped)
        self.assertEqual(parsed["plainText"], "第一行加粗\n\n危险链接 安全链接\n结尾段")

        # 2) Lossless blank-line recovery matches both `<p>a</p><br/><p>b</p>` and `<p>a</p><p><br/></p><p>b</p>`
        self.assertEqual(parse_fav_note_html("<p>a</p><br/><p>b</p>", [])["plainText"], "a\n\nb")
        self.assertEqual(parse_fav_note_html("<p>a</p><p><br/></p><p>b</p>", [])["plainText"], "a\n\nb")

        # 3) Rich blocks validation enforces media-only support, existing restriction, and 30-item limit
        blks, txt, err = validate_fav_note_blocks([{"kind": "image", "sourceId": "up_1"}], allow_existing=False)
        self.assertIsNone(err)
        self.assertEqual(blks, [{"kind": "image", "sourceId": "up_1"}])
        self.assertEqual(txt, "")
        self.assertIsNotNone(validate_fav_note_blocks([{"kind": "existing", "dataId": "d1"}], allow_existing=False)[2])
        self.assertIsNone(validate_fav_note_blocks([{"kind": "existing", "dataId": "d1"}], allow_existing=True)[2])
        self.assertIsNotNone(
            validate_fav_note_blocks([{"kind": "file", "sourceId": f"u{i}"} for i in range(31)], allow_existing=False)[2]
        )
        self.assertIsNotNone(validate_fav_note_blocks([{"kind": "text", "text": "  \n "}], allow_existing=False)[2])

    async def test_v45_favorites_media_proxy_channels_and_full_note_html(self):
        self.b.web_app.invalidate_all_caches()

        # CSP includes media-src for inline video playback
        async with self.http.get(f"{self.base}/?tgWebAppStartParam=f_list") as r:
            self.assertEqual(r.status, 200)
            self.assertIn("media-src 'self' blob:", r.headers.get("Content-Security-Policy", ""))

        # Setup v4.5.0 favorites: image (WXGF with JPEG preview), video (Range), file (download), Channels video & live, and >800-char rich note
        jpeg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
        video_bytes = b"0123456789ABCDEF" * 4
        pdf_bytes = b"%PDF-1.7 sample file content"
        self.daemon.add_fav(
            401, "image", title="风景.jpg",
            data_items=[{"type": "image", "dataId": "img_401", "title": "风景.jpg", "format": "jpg", "size": len(jpeg_bytes)}],
        )
        self.daemon.fav_item_assets[(401, "img_401")] = [
            {"id": "a_401_t", "variant": "thumbnail", "actualVariant": "thumbnail", "state": "pending", "retryable": True,
             "contentType": "image/x-wxgf", "preview": {"contentType": "image/jpeg"}, "byteLength": len(jpeg_bytes)},
            {"id": "a_401_o", "variant": "original", "actualVariant": "original", "state": "available",
             "contentType": "image/jpeg", "byteLength": len(jpeg_bytes), "filename": "风景.jpg"},
        ]
        self.daemon.fav_media_blobs["a_401_t"] = (b"wxgf_raw", "image/x-wxgf", jpeg_bytes, "image/jpeg")
        self.daemon.fav_media_blobs["a_401_o"] = (jpeg_bytes, "image/jpeg", None, None)

        self.daemon.add_fav(
            402, "video", title="短片.mp4",
            data_items=[{"type": "video", "dataId": "vid_402", "title": "短片.mp4", "format": "mp4", "size": len(video_bytes)}],
        )
        self.daemon.fav_item_assets[(402, "vid_402")] = [
            {"id": "a_402_t", "variant": "thumbnail", "actualVariant": "thumbnail", "state": "available",
             "contentType": "image/jpeg", "byteLength": len(jpeg_bytes)},
            {"id": "a_402_o", "variant": "original", "actualVariant": "original", "state": "available",
             "contentType": "video/mp4", "byteLength": len(video_bytes), "filename": "短片.mp4"},
        ]
        self.daemon.fav_media_blobs["a_402_t"] = (jpeg_bytes, "image/jpeg", None, None)
        self.daemon.fav_media_blobs["a_402_o"] = (video_bytes, "video/mp4", None, None)

        self.daemon.add_fav(
            403, "file", title="报告.pdf",
            data_items=[{"type": "file", "dataId": "doc_403", "title": "报告.pdf", "format": "pdf", "size": len(pdf_bytes)}],
        )
        self.daemon.fav_item_assets[(403, "doc_403")] = [
            {"id": "a_403_o", "variant": "original", "actualVariant": "original", "state": "available",
             "contentType": "application/pdf", "byteLength": len(pdf_bytes), "filename": "报告.pdf"},
        ]
        self.daemon.fav_media_blobs["a_403_o"] = (pdf_bytes, "application/pdf", None, None)

        self.daemon.add_fav(
            404, "channels", title="海边日落",
            channels={"kind": "video", "author": "摄影师", "description": "海边日落延时", "durationSeconds": 42,
                      "hasCover": True, "playable": True, "liveStatus": None},
        )
        self.daemon.fav_channels_blobs[(404, "thumb")] = (jpeg_bytes, "image/jpeg")
        self.daemon.fav_channels_blobs[(404, "full")] = (video_bytes, "video/mp4")

        self.daemon.add_fav(
            405, "channels", title="晚间直播",
            channels={"kind": "live", "author": "主播A", "description": "技术分享直播", "durationSeconds": None,
                      "hasCover": True, "playable": False, "liveStatus": "live"},
        )
        self.daemon.fav_channels_blobs[(405, "thumb")] = (jpeg_bytes, "image/jpeg")

        long_full_text = "超长完整段落：" + ("测试文字" * 240)
        self.assertGreater(len(long_full_text), 900)
        note_html = f"<p>{long_full_text}</p><wx-object name=\"WeNote_1\"/><p>收尾[呲牙]</p>"
        self.daemon.add_fav(
            406, "note",
            data_items=[
                {"type": "file", "dataId": "body_406", "htmlId": "WeNoteHtmlFile", "title": "note.htm", "format": ".htm",
                 "size": len(note_html.encode())},
                {"type": "text", "dataId": "txt_406", "description": long_full_text[:800]},
                {"type": "image", "dataId": "img_406", "htmlId": "WeNote_1", "title": "图1.jpg", "format": "jpg", "size": 512},
                {"type": "file", "dataId": "doc_406", "htmlId": "WeNote_2", "title": "附件.pdf", "format": "pdf", "size": 2048},
            ],
        )
        self.daemon.fav_item_assets[(406, "body_406")] = [
            {"id": "a_406_html", "variant": "original", "actualVariant": "original", "state": "available",
             "contentType": "text/html", "byteLength": len(note_html.encode())},
        ]
        self.daemon.fav_media_blobs["a_406_html"] = (note_html.encode("utf-8"), "text/html", None, None)

        # 1) List exposes hydrated thumbnails and Channels live status
        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "list", "limit": 50, "initData": good_init},
        ) as r:
            self.assertEqual(r.status, 200)
            ldata = await r.json()
        ticket = ldata["ticket"]
        by_id = {x["id"]: x for x in ldata["items"]}
        self.assertIn("/favorites/list/item/401/img_401/media?variant=thumb", by_id[401]["thumbUrl"])
        self.assertIn("/favorites/list/channels/404/content?variant=thumb", by_id[404]["thumbUrl"])
        self.assertEqual(by_id[405]["channels"]["liveStatus"], "live")

        # 2) Image thumbnail triggers transfer job & serves JPEG preview for WXGF
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{by_id[401]['thumbUrl']}") as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Content-Type"), "image/jpeg")
            self.assertEqual(await r.read(), jpeg_bytes)

        # 3) Video detail + Range 206 streaming + 416 handling + allowlist 403
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 402, "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            d402 = await r.json()
        vid_url = d402["item"]["dataItems"][0]["mediaUrl"]
        async with self.http.get(
            f"http://127.0.0.1:{self.b.web_app.bound_port}{vid_url}",
            headers={"Range": "bytes=0-7"},
        ) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.headers.get("Content-Range"), f"bytes 0-7/{len(video_bytes)}")
            self.assertEqual(await r.read(), video_bytes[:8])
        async with self.http.get(
            f"http://127.0.0.1:{self.b.web_app.bound_port}{vid_url}",
            headers={"Range": "bytes=9999-10000"},
        ) as r:
            self.assertEqual(r.status, 416)
        async with self.http.get(
            f"{self.base}/favorites/list/item/402/unlisted_id/media?ticket={ticket}",
        ) as r:
            self.assertEqual(r.status, 403)

        # 4) File download sets Content-Disposition attachment
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 403, "ticket": ticket},
        ) as r:
            d403 = await r.json()
        dl_url = d403["item"]["dataItems"][0]["downloadUrl"]
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{dl_url}") as r:
            self.assertEqual(r.status, 200)
            self.assertIn("attachment", r.headers.get("Content-Disposition", ""))
            self.assertEqual(await r.read(), pdf_bytes)

        # 5) Channels video detail + Range 206 stream + unauthorized 403
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 404, "ticket": ticket},
        ) as r:
            d404 = await r.json()
        ch_vid_url = d404["item"]["channels"]["videoUrl"]
        async with self.http.get(
            f"http://127.0.0.1:{self.b.web_app.bound_port}{ch_vid_url}",
            headers={"Range": "bytes=4-11"},
        ) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(await r.read(), video_bytes[4:12])
        async with self.http.get(f"{self.base}/favorites/list/channels/9999/content?ticket={ticket}") as r:
            self.assertEqual(r.status, 403)

        # 6) Rich note detail downloads WeNoteHtmlFile, clears noteAbstractTruncated, exposes editableAttachments
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 406, "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            d406 = await r.json()
        it406 = d406["item"]
        self.assertTrue(it406["canEditNote"])
        self.assertTrue(it406["canEditRichNote"])
        self.assertFalse(it406["noteAbstractTruncated"])
        self.assertIn(long_full_text, it406["editableNoteText"])
        self.assertIn("收尾[呲牙]", it406["editableNoteText"])
        self.assertIn("😁", it406["noteText"])
        self.assertEqual(it406["noteHtmlTree"]["trailingDataIds"], ["doc_406"])
        self.assertEqual([a["dataId"] for a in it406["editableAttachments"]], ["img_406", "doc_406"])

        # 7) Expired item media maps to HTTP 410
        self.daemon.fav_item_assets[(403, "doc_403")] = [
            {"id": "a_403_exp", "variant": "original", "state": "expired", "reason": "media_expired", "retryable": False},
        ]
        async with self.http.get(f"http://127.0.0.1:{self.b.web_app.bound_port}{dl_url}") as r:
            self.assertEqual(r.status, 410)
            self.assertIn("已过期", (await r.json())["error"])

    async def test_v45_favorites_upload_and_rich_note_blocks_create_and_edit(self):
        from bridge.web import load_text

        self.b.web_app.invalidate_all_caches()

        # WeChatClient validation rejects specifying both text and blocks
        with self.assertRaises(ValueError):
            await self.b.wx.add_favorite(note_text="a", note_blocks=[{"kind": "text", "text": "b"}])
        with self.assertRaises(ValueError):
            await self.b.wx.edit_favorite_note(1, "a", blocks=[{"kind": "text", "text": "b"}])

        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "list", "initData": good_init},
        ) as r:
            ticket = (await r.json())["ticket"]

        # 1) Upload validation: unauthorized, empty, oversize image (413), valid image & video
        async with self.http.post(f"{self.base}/favorites/list/upload?kind=image&filename=a.jpg", data=b"abc") as r:
            self.assertEqual(r.status, 403)
        async with self.http.post(
            f"{self.base}/favorites/list/upload?kind=image&filename=empty.jpg",
            headers={"X-Favorites-Ticket": ticket, "Content-Type": "image/jpeg"},
            data=b"",
        ) as r:
            self.assertEqual(r.status, 400)
        async with self.http.post(
            f"{self.base}/favorites/list/upload?kind=image&filename=huge.jpg",
            headers={
                "X-Favorites-Ticket": ticket,
                "Content-Type": "image/jpeg",
                "Content-Length": str(30 * 1024 * 1024),
                "Connection": "close",
            },
            data=b"",
        ) as r:
            self.assertEqual(r.status, 413)
            self.assertIn("25 MB", (await r.json())["error"])

        async with self.http.post(
            f"{self.base}/favorites/list/upload?kind=image&filename=pic.jpg",
            headers={"X-Favorites-Ticket": ticket, "Content-Type": "image/jpeg"},
            data=b"\xff\xd8\xff\xe0hello_img",
        ) as r:
            self.assertEqual(r.status, 200)
            up_img = await r.json()
        self.assertTrue(up_img["ok"])
        src_img = up_img["sourceId"]

        # 2) Creating rich note rejects unowned sourceId with 403
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "add_note", "blocks": [{"kind": "image", "sourceId": "forged_src"}], "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 403)

        # 3) Creating rich note with text + uploaded image forwards `note.blocks`
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={
                "action": "add_note",
                "blocks": [{"kind": "text", "text": "图文笔记"}, {"kind": "image", "sourceId": src_img}],
                "ticket": ticket,
            },
        ) as r:
            self.assertEqual(r.status, 200)
            created = await r.json()
        self.assertTrue(created["ok"])
        new_fid = created["id"]
        self.assertEqual(
            self.daemon.calls[-1][:3],
            ("POST", "favorites", {"note": {"blocks": [{"kind": "text", "text": "图文笔记"}, {"kind": "image", "sourceId": src_img}]}}),
        )

        # 4) Editing rich note preserves existing attachment + appends a newly uploaded video
        async with self.http.post(
            f"{self.base}/favorites/list/upload?kind=video&filename=clip.mp4",
            headers={"X-Favorites-Ticket": ticket, "Content-Type": "video/mp4"},
            data=b"\x00\x00\x00\x18ftypmp42video_body",
        ) as r:
            self.assertEqual(r.status, 200)
            src_vid = (await r.json())["sourceId"]
        existing_did = self.daemon.fav_by_id[new_fid]["dataItems"][-1]["dataId"]

        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={
                "action": "edit_note",
                "favId": new_fid,
                "blocks": [
                    {"kind": "text", "text": "更新图文笔记"},
                    {"kind": "existing", "dataId": existing_did},
                    {"kind": "video", "sourceId": src_vid},
                ],
                "ticket": ticket,
            },
        ) as r:
            self.assertEqual(r.status, 200)
            edited = await r.json()
        self.assertTrue(edited["ok"])
        self.assertEqual(edited["outcome"], "applied")
        self.assertEqual(len(edited["item"]["editableAttachments"]), 2)
        self.assertEqual(
            [c for c in self.daemon.calls if c[0] == "PUT"][-1][:3],
            (
                "PUT",
                f"favorites/{new_fid}/note",
                {"blocks": [
                    {"kind": "text", "text": "更新图文笔记"},
                    {"kind": "existing", "dataId": existing_did},
                    {"kind": "video", "sourceId": src_vid},
                ]},
            ),
        )

        # 5) Daemon 409 `favorite_note_changed` surfaces friendly message
        self.daemon.http_error = (409, "favorite_note_changed")
        try:
            async with self.http.post(
                f"{self.base}/favorites/list/data",
                json={"action": "edit_note", "favId": new_fid, "blocks": [{"kind": "existing", "dataId": existing_did}], "ticket": ticket},
            ) as r:
                self.assertEqual(r.status, 409)
                self.assertIn("刷新后重试", (await r.json())["error"])
        finally:
            self.daemon.http_error = None

        # 6) Template hooks & invariants
        html_src = load_text("favorites.html")
        self.assertIn("buildSafeNoteHtmlFragment", html_src)
        self.assertIn("lightboxMask", html_src)
        self.assertIn("uploadNoteFile", html_src)
        self.assertIn("noteAttachments", html_src)
        self.assertNotIn("backdrop-filter", html_src)
        self.assertNotIn("🧩", html_src)
        self.assertEqual(html_src.count("addFavBtn.addEventListener"), 1)

    async def test_signed_keyboard_favorites_and_share_to_moments_with_app_name_set(self):
        self.assertEqual(self.b.web_app.app_name, "app")
        self.b.web_app.invalidate_all_caches()
        self.daemon.add_fav(
            501, "link", title="深度好文",
            link={"url": "https://example.com/a1", "title": "深度好文", "description": "摘要"},
        )

        fav_url = self.b.web_app.favorites_link(signed=True)
        self.assertTrue(fav_url.startswith("https://example.com/wxcall/favorites/list?sig="))
        fav_sig = parse_qs(urlsplit(fav_url).query)["sig"][0]

        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "list", "sig": fav_sig},
        ) as r:
            self.assertEqual(r.status, 200)
            listed = await r.json()
        self.assertTrue(any(it["id"] == 501 for it in listed["items"]))
        ticket = listed["ticket"]

        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "share_to_moments", "favId": 501, "sig": fav_sig, "ticket": ticket},
        ) as r:
            self.assertEqual(r.status, 200)
            shared = await r.json()
        page_url = shared["pageUrl"]
        self.assertTrue(page_url.startswith("/wxcall/moments/s_"))
        self.assertIn("?sig=", page_url)
        self.assertTrue(page_url.endswith("&back=1"))
        draft_sig = parse_qs(urlsplit(page_url).query)["sig"][0]
        draft_eid = urlsplit(page_url).path.rsplit("/", 1)[1]
        async with self.http.get(
            f"{self.base}/moments/{draft_eid}?sig={draft_sig}&back=1",
        ) as r:
            self.assertEqual(r.status, 200)
            self.assertIn(f'"sig": "{draft_sig}"', await r.text())
        self.assertEqual(self.b.web_app._authorize_moments(draft_eid, sig=draft_sig), "")

    async def test_v46_favorites_video_on_demand_streaming_head_and_fallback(self):
        self.b.web_app.invalidate_all_caches()

        jpeg_bytes = b"\xff\xd8\xff\xe0" + b"\x00" * 32
        video_bytes = b"0123456789ABCDEF" * 8

        # Uncached ("pending") favorite video, Channels favorite, expired video, and oversized video
        self.daemon.add_fav(
            601, "video", title="流式短片.mp4",
            data_items=[{"type": "video", "dataId": "vid_601", "title": "流式短片.mp4", "format": "mp4", "size": len(video_bytes)}],
        )
        self.daemon.fav_item_assets[(601, "vid_601")] = [
            {"id": "a_601_t", "kind": "image", "variant": "thumbnail", "state": "available",
             "contentType": "image/jpeg", "byteLength": len(jpeg_bytes)},
            {"id": "a_601_o", "kind": "video", "variant": "original", "actualVariant": None,
             "state": "pending", "retryable": True, "contentType": "video/mp4",
             "advertisedByteLength": len(video_bytes), "filename": "流式短片.mp4"},
        ]
        self.daemon.fav_media_blobs["a_601_o"] = (video_bytes, "video/mp4", None, None)

        self.daemon.add_fav(
            602, "channels", title="海边流式",
            channels={"kind": "video", "author": "摄影师", "description": "海边", "durationSeconds": 12,
                      "hasCover": True, "playable": True, "liveStatus": None},
        )
        self.daemon.fav_channels_blobs[(602, "full")] = (video_bytes, "video/mp4")

        self.daemon.add_fav(
            603, "video", title="过期视频.mp4",
            data_items=[{"type": "video", "dataId": "vid_603", "title": "过期视频.mp4", "format": "mp4", "size": 128}],
        )
        self.daemon.fav_item_assets[(603, "vid_603")] = [
            {"id": "a_603_o", "kind": "video", "variant": "original", "state": "expired",
             "reason": "media_expired", "retryable": False},
        ]

        self.daemon.add_fav(
            604, "video", title="超大视频.mp4",
            data_items=[{"type": "video", "dataId": "vid_604", "title": "超大视频.mp4", "format": "mp4", "size": 300 * 1024 * 1024}],
        )
        self.daemon.fav_item_assets[(604, "vid_604")] = [
            {"id": "a_604_o", "kind": "video", "variant": "original", "state": "pending",
             "retryable": True, "advertisedByteLength": 300 * 1024 * 1024},
        ]

        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "list", "limit": 50, "initData": good_init},
        ) as r:
            self.assertEqual(r.status, 200)
            ticket = (await r.json())["ticket"]

        host = f"http://127.0.0.1:{self.b.web_app.bound_port}"
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 601, "ticket": ticket},
        ) as r:
            vid_url = host + (await r.json())["item"]["dataItems"][0]["mediaUrl"]

        self.daemon.calls.clear()

        # 1) Uncached video streams 206 directly on v4.6.0 with ZERO transfer jobs
        async with self.http.get(vid_url, headers={"Range": "bytes=0-15"}) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.headers.get("Content-Range"), f"bytes 0-15/{len(video_bytes)}")
            self.assertEqual(r.headers.get("ETag"), '"asset-a_601_o"')
            self.assertEqual(await r.read(), video_bytes[:16])
        self.assertFalse(any(p.endswith("/media-transfers") for _, p, _, _ in self.daemon.calls))

        # 2) HEAD (both full 200 and Range 206) forwards HEAD upstream and returns authoritative headers with empty body
        async with self.http.head(vid_url) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Content-Length"), str(len(video_bytes)))
            self.assertEqual(r.headers.get("Content-Type"), "video/mp4")
            self.assertEqual(r.headers.get("ETag"), '"asset-a_601_o"')
            self.assertEqual(await r.read(), b"")
        async with self.http.head(vid_url, headers={"Range": "bytes=0-7"}) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.headers.get("Content-Range"), f"bytes 0-7/{len(video_bytes)}")
            self.assertEqual(r.headers.get("Content-Length"), "8")
            self.assertEqual(await r.read(), b"")
        head_calls = [c for c in self.daemon.calls if c[0] == "HEAD" and c[1] == "media/a_601_o/content"]
        self.assertEqual(len(head_calls), 2)
        self.assertFalse(any(p.endswith("/media-transfers") for _, p, _, _ in self.daemon.calls))

        # 3) HEAD on Channels favorite forwards HEAD upstream with exact Content-Length and empty body
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 602, "ticket": ticket},
        ) as r:
            ch_url = host + (await r.json())["item"]["channels"]["videoUrl"]
        async with self.http.head(ch_url) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("Content-Length"), str(len(video_bytes)))
            self.assertEqual(await r.read(), b"")
        self.assertTrue(any(m == "HEAD" and p == "favorites/602/channels/content" for m, p, _, _ in self.daemon.calls))

        # 4) Expired (410) and oversized (413) pending videos fail cleanly without starting a transfer job
        for fid, expected_status in ((603, 410), (604, 413)):
            async with self.http.post(
                f"{self.base}/favorites/list/data",
                json={"action": "detail", "favId": fid, "ticket": ticket},
            ) as r:
                u = host + (await r.json())["item"]["dataItems"][0]["mediaUrl"]
            async with self.http.get(u) as r:
                self.assertEqual(r.status, expected_status)
        self.assertFalse(any(p.endswith("/media-transfers") for _, p, _, _ in self.daemon.calls))

        # 5) If /media/{id}/content returns 404 media_not_available for an uncached asset, falls back to transfer job
        self.daemon.fav_media_content_errors["a_601_o"] = (404, "media_not_available")
        try:
            async with self.http.get(vid_url, headers={"Range": "bytes=8-15"}) as r:
                self.assertEqual(r.status, 206)
                self.assertEqual(await r.read(), video_bytes[8:16])
        finally:
            self.daemon.fav_media_content_errors.pop("a_601_o", None)
        self.assertTrue(any(p == "favorites/601/items/vid_601/media-transfers" for _, p, _, _ in self.daemon.calls))

    async def test_favorites_media_stream_client_disconnect_connection_error_no_server_error_log(self):
        self.b.web_app.invalidate_all_caches()
        video_bytes = b"0123456789ABCDEF" * 12288  # 192 KiB > 64 KiB StreamWriter drain threshold
        big_img = b"\xff\xd8\xff\xe0" + (b"\x11" * (192 * 1024 - 4))

        self.daemon.add_fav(
            690, "video", title="断连视频.mp4",
            data_items=[{"type": "video", "dataId": "vid_690", "title": "断连视频.mp4", "format": "mp4", "size": len(video_bytes)}],
        )
        self.daemon.fav_item_assets[(690, "vid_690")] = [
            {"id": "a_690_o", "kind": "video", "variant": "original", "actualVariant": None,
             "state": "available", "retryable": True, "contentType": "video/mp4",
             "advertisedByteLength": len(video_bytes), "filename": "断连视频.mp4"},
        ]
        self.daemon.fav_media_blobs["a_690_o"] = (video_bytes, "video/mp4", None, None)

        self.daemon.add_fav(
            691, "image", title="超大图片.jpg",
            data_items=[{"type": "image", "dataId": "img_691", "title": "超大图片.jpg", "format": "jpg", "size": len(big_img)}],
        )
        self.daemon.fav_item_assets[(691, "img_691")] = [
            {"id": "a_691_o", "kind": "image", "variant": "original", "actualVariant": "original",
             "state": "available", "retryable": False, "contentType": "image/jpeg",
             "byteLength": len(big_img), "filename": "超大图片.jpg"},
        ]
        self.daemon.fav_media_blobs["a_691_o"] = (big_img, "image/jpeg", None, None)

        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "list", "limit": 50, "initData": good_init},
        ) as r:
            self.assertEqual(r.status, 200)
            ticket = (await r.json())["ticket"]

        host = f"http://127.0.0.1:{self.b.web_app.bound_port}"
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 690, "ticket": ticket},
        ) as r:
            vid_url = host + (await r.json())["item"]["dataItems"][0]["mediaUrl"]
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 691, "ticket": ticket},
        ) as r:
            img_url = host + (await r.json())["item"]["dataItems"][0]["mediaUrl"]

        # 1) Zero-buffer 206 video pass-through client disconnect during write/drain
        with _AiohttpDrainResetProbe() as probe:
            try:
                async with self.http.get(vid_url, headers={"Range": f"bytes=0-{len(video_bytes) - 1}"}) as r:
                    await r.read()
            except aiohttp.ClientError:
                pass
            await asyncio.sleep(0.03)
        self.assertGreater(probe.triggered, 0)
        self.assertEqual(probe.server_errors, [], f"unexpected aiohttp.server ERROR: {probe.server_errors}")

        # 2) Image spill-to-stream path (no upstream Content-Length, payload > cache limit) client disconnect
        class _ChunkedImageStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                for off in range(0, len(big_img), 65536):
                    yield big_img[off:off + 65536]

        orig_handler = self.daemon.handler

        def _chunked_handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/media/a_691_o/content"):
                return httpx.Response(200, stream=_ChunkedImageStream(), headers={"Content-Type": "image/jpeg"})
            return orig_handler(req)

        await self.b.wx.http.aclose()
        self.b.wx.http = httpx.AsyncClient(
            transport=httpx.MockTransport(_chunked_handler),
            headers={"Authorization": "Bearer secret-token"},
        )
        with patch("bridge.webapp.favorites._FAV_MEDIA_CACHE_ITEM_MAX_BYTES", 65536):
            with _AiohttpDrainResetProbe() as probe:
                try:
                    async with self.http.get(img_url) as r:
                        await r.read()
                except aiohttp.ClientError:
                    pass
                await asyncio.sleep(0.03)
        self.assertGreater(probe.triggered, 0)
        self.assertEqual(probe.server_errors, [], f"unexpected aiohttp.server ERROR on spill: {probe.server_errors}")

    async def test_favorites_stable_ticket_300s_margin_and_cached_media_etag_304(self):
        from bridge.webapp.auth import make_handoff_ticket

        app = self.b.web_app
        now = time.time()
        # Ticket with only 60s left (< 300s margin) rotates; ticket with 600s left stays stable
        expiring_soon = make_handoff_ticket("f:list", self.bot_token, ttl=60.0, now=now)
        rotated = app._stable_favorites_ticket("list", expiring_soon)
        self.assertNotEqual(rotated, expiring_soon)

        plenty_left = make_handoff_ticket("f:list", self.bot_token, ttl=600.0, now=now)
        reused = app._stable_favorites_ticket("list", plenty_left)
        self.assertEqual(reused, plenty_left)

        # Cached favorite image returns strong ETag and 304 Not Modified on If-None-Match
        jpeg_bytes = b"\xff\xd8\xff\xe0" + b"\x11" * 48
        self.daemon.add_fav(
            770,
            "image",
            title="etag_pic.jpg",
            data_items=[{"type": "image", "dataId": "img_770", "title": "etag_pic.jpg", "format": "jpg", "size": len(jpeg_bytes)}],
        )
        self.daemon.fav_item_assets[(770, "img_770")] = [
            {
                "id": "a_770_o", "kind": "image", "variant": "original", "actualVariant": "original",
                "state": "available", "retryable": False, "contentType": "image/jpeg",
                "byteLength": len(jpeg_bytes), "filename": "etag_pic.jpg",
            }
        ]
        self.daemon.fav_media_blobs["a_770_o"] = (jpeg_bytes, "image/jpeg", None, None)

        good_init = _make_init_data(self.bot_token, 999)
        async with self.http.post(
            f"{self.base}/favorites/list/data",
            json={"action": "detail", "favId": 770, "initData": good_init},
        ) as r:
            self.assertEqual(r.status, 200)
            det = await r.json()
        media_url = f"http://127.0.0.1:{app.bound_port}{det['item']['dataItems'][0]['mediaUrl']}"
        async with self.http.get(media_url) as r1:
            self.assertEqual(r1.status, 200)
            etag = r1.headers.get("ETag", "")
            self.assertTrue(etag.startswith('"') and etag.endswith('"'))
            self.assertEqual(await r1.read(), jpeg_bytes)
        # Second request hits in-memory fav_media_cache and returns 304 on matching If-None-Match
        async with self.http.get(media_url, headers={"If-None-Match": etag}) as r2:
            self.assertEqual(r2.status, 304)
            self.assertEqual(r2.headers.get("ETag"), etag)

    async def test_v415_favorites_starring_filter_and_rpc(self):
        from bridge.web import load_text

        self.daemon.add_fav(801, "text", title="普通收藏", description="hello")
        self.daemon.fav_by_id[801]["starred"] = False
        self.daemon.add_fav(802, "link", title="星标收藏", description="important")
        self.daemon.fav_by_id[802]["starred"] = True

        good_init = _make_init_data(self.bot_token, 999)
        data_url = f"{self.base}/favorites/list/data"

        # 1) Default list returns starred field and advertises 'starred' in availableTypes
        async with self.http.post(data_url, json={"initData": good_init}) as r:
            self.assertEqual(r.status, 200)
            lst = await r.json()
        by_id = {it["id"]: it for it in lst["items"]}
        self.assertIs(by_id[801]["starred"], False)
        self.assertIs(by_id[802]["starred"], True)
        self.assertIn("starred", lst["availableTypes"])

        # 2) Filtering by type='starred' returns only starred items
        async with self.http.post(data_url, json={"initData": good_init, "type": "starred"}) as r:
            self.assertEqual(r.status, 200)
            starred_lst = await r.json()
        self.assertEqual([it["id"] for it in starred_lst["items"]], [802])

        # 3) RPC set_starred sends {"starred": true} alone and reflects new state even when GET lags behind sync
        self.daemon.star_sync_lag = True
        try:
            async with self.http.post(
                data_url, json={"initData": good_init, "action": "set_starred", "favId": 801, "starred": True},
            ) as r:
                self.assertEqual(r.status, 200)
                st_res = await r.json()
            self.assertTrue(st_res["ok"])
            self.assertIs(st_res["starred"], True)
            self.assertIs(st_res["item"]["starred"], True)
            patch_call = [c for c in self.daemon.calls if c[0] == "PATCH" and c[1] == "favorites/801"][-1]
            self.assertEqual(patch_call[2], {"starred": True})
        finally:
            self.daemon.star_sync_lag = False

        # 4) Unstarring returns starred=False; invalid boolean returns 400
        async with self.http.post(
            data_url, json={"initData": good_init, "action": "set_starred", "favId": 802, "starred": False},
        ) as r:
            self.assertEqual(r.status, 200)
            unst_res = await r.json()
        self.assertTrue(unst_res["ok"])
        self.assertIs(unst_res["starred"], False)
        self.assertIs(unst_res["item"]["starred"], False)

        async with self.http.post(
            data_url, json={"initData": good_init, "action": "set_starred", "favId": 802, "starred": "nope"},
        ) as r:
            self.assertEqual(r.status, 400)

        # 5) favorites.html exposes starred filter & star toggle hooks
        html_src = load_text("favorites.html")
        for needle in ("set_starred", "starFilled", "fav-star-badge", "星标", "取消星标"):
            self.assertIn(needle, html_src)


if __name__ == "__main__":
    unittest.main()
