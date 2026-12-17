"""WeChat Personal Profile (Me / 我) Mini App routes, inline editing, avatar/cover upload, and QR code."""
from __future__ import annotations

import json
import logging
import math
import secrets
import time
from urllib.parse import quote

import httpx
from aiohttp import web

from ..emojis import replace_wx_emojis
from ..web import load_text
from ..wechat import WeChatError
from .auth import (
    ME_PREFIX,
    make_handoff_ticket,
    make_me_sig,
    should_sign_inapp_nav,
    verify_handoff_ticket,
    verify_init_data,
    verify_me_sig,
)

log = logging.getLogger(__name__)

_ME_EID = "self"
_ME_TICKET_BUCKET_SECS = 600
_ME_TICKET_MIN_REMAIN = 600.0
_ME_IMAGE_MAX_BYTES = 10 * 1024 * 1024
_MAX_NICKNAME_BYTES = 64
_MAX_REGION_PART_BYTES = 64
_MAX_SIGNATURE_UNITS = 60
_MAX_PAT_SUFFIX_BYTES = 16

OWN_PROFILE_ERRORS: dict[str, str] = {
    "forbidden": "daemon 令牌缺少个人资料管理所需的 read / media / admin 权限",
    "insufficient_scope": "daemon 令牌缺少个人资料管理所需的 read / media / admin 权限",
    "auth_required": "微信尚未登录，请先完成登录再试",
    "gender_cannot_be_cleared": "微信不支持将已设置的性别清空，只能切换为男或女",
    "invalid_own_profile_field": "个人资料字段内容无效或超出长度限制",
    "invalid_own_profile_image": "图片格式无效或已损坏（支持 JPG/PNG/WebP/GIF）",
    "image_size_limit": "图片超过 10 MiB 大小限制",
    "no_own_profile_change": "资料内容没有变化",
    "own_avatar_not_set": "当前未设置个人头像",
    "own_avatar_upload_failed": "更换个人头像失败，请稍后重试",
    "own_cover_not_set": "当前未设置朋友圈封面",
    "own_cover_upload_failed": "更换朋友圈封面失败，请稍后重试",
    "own_profile_unavailable": "暂时无法读取个人资料，请稍后再试",
    "own_profile_update_rejected": "微信拒绝了此次个人资料修改，请检查内容后重试",
    "own_qr_code_unavailable": "暂时无法获取个人二维码，请稍后重试",
    "profile_busy": "微信资料正在同步写入，请稍后重试",
    "profile_unavailable": "微信资料暂时不可读，请稍后再试",
}


def own_profile_api_error(e: WeChatError) -> str:
    if e.code in OWN_PROFILE_ERRORS:
        return OWN_PROFILE_ERRORS[e.code]
    if e.status == 403:
        return OWN_PROFILE_ERRORS["forbidden"]
    return e.message or e.code or f"操作失败（HTTP {e.status}）"


def _halfwidth_units(text: str) -> int:
    """Count half-width display units (ASCII=1, non-ASCII=2) matching WeChat signature limits."""
    return sum(1 if ord(ch) < 128 else 2 for ch in text)


def _sniff_profile_image_mime(raw: bytes) -> str | None:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _validate_profile_patch(payload: dict) -> tuple[dict, str]:
    """Validate and normalize a `PATCH /profile` body from the Me Mini App."""
    out: dict = {}
    if "nickname" in payload and payload["nickname"] is not None:
        nick = str(payload["nickname"]).strip()
        if not nick:
            return {}, "昵称不能为空"
        if len(nick.encode("utf-8")) > _MAX_NICKNAME_BYTES:
            return {}, f"昵称长度不能超过 {_MAX_NICKNAME_BYTES} 字节"
        out["nickname"] = nick

    if "gender" in payload and payload["gender"] is not None:
        gender = str(payload["gender"]).strip().lower()
        if gender not in ("male", "female", "unspecified"):
            return {}, "性别参数无效"
        out["gender"] = gender

    if "region" in payload and payload["region"] is not None:
        reg = payload["region"]
        if not isinstance(reg, dict):
            return {}, "地区参数格式无效"
        cleaned: dict[str, str] = {}
        for k in ("country", "province", "city"):
            val = str(reg.get(k) or "").strip()
            if len(val.encode("utf-8")) > _MAX_REGION_PART_BYTES:
                return {}, "地区名称超出长度限制"
            cleaned[k] = val
        out["region"] = cleaned

    if "signature" in payload and payload["signature"] is not None:
        sig = str(payload["signature"]).strip()
        if _halfwidth_units(sig) > _MAX_SIGNATURE_UNITS:
            return {}, "个性签名最多 30 个汉字（60 个英文字符）"
        out["signature"] = sig

    if "patSuffix" in payload and payload["patSuffix"] is not None:
        pat = str(payload["patSuffix"]).strip()
        if len(pat.encode("utf-8")) > _MAX_PAT_SUFFIX_BYTES:
            return {}, "拍一拍后缀不能超过 16 字节（约 5 个汉字）"
        out["pat_suffix"] = pat

    if not out:
        return {}, "没有需要修改的资料字段"
    return out, ""


class MeWebMixin:
    """Personal Profile (Me / 我) Mini App routes & helpers mixed into `WebApp`."""

    def me_link(self, *, signed: bool = False) -> str:
        me = getattr(self.bridge, "bot_me", None)
        if not signed and self.app_name and me and me.username:
            return f"https://t.me/{me.username}/{quote(self.app_name)}?startapp={ME_PREFIX}{_ME_EID}"
        sig = make_me_sig(_ME_EID, self.bridge.cfg.telegram.bot_token)
        return f"{self.base_url}/me/{_ME_EID}?sig={sig}"

    def _stable_me_ticket(self, eid: str, incoming: str = "") -> str:
        bot_token = self.bridge.cfg.telegram.bot_token
        token = f"u:{eid}"
        now = time.time()
        if incoming and verify_handoff_ticket(incoming, token, bot_token, now=now):
            exp_s, _, _ = incoming.partition(".")
            if exp_s.isdigit() and int(exp_s) - now >= _ME_TICKET_MIN_REMAIN:
                return incoming
        bucket_now = float((int(now) // _ME_TICKET_BUCKET_SECS) * _ME_TICKET_BUCKET_SECS)
        return make_handoff_ticket(token, bot_token, ttl=1800.0, now=bucket_now)

    def _authorize_me(
        self, eid: str, *, init_data: str = "", ticket: str = "", sig: str = "",
    ) -> str:
        if eid != _ME_EID:
            return "个人资料链接无效或已过期"
        bot_token = self.bridge.cfg.telegram.bot_token
        if init_data:
            uid = verify_init_data(init_data, bot_token)
            if uid is not None:
                if self.bridge.owner_id and uid != self.bridge.owner_id:
                    return "只有桥接账号本人可以查看或编辑个人资料"
                return ""
        if ticket and verify_handoff_ticket(ticket, f"u:{eid}", bot_token):
            return ""
        if sig and verify_me_sig(sig, eid, bot_token):
            return ""
        return "请在 Telegram 客户端内通过机器人按钮打开个人资料"

    def _serialize_own_profile(
        self,
        eid: str,
        ticket: str,
        prof: dict,
        *,
        signed_nav: bool = False,
    ) -> dict:
        username = str(prof.get("username") or getattr(self.bridge, "_self_wxid", "") or "").strip()
        if username:
            self.bridge._set_self_wxid(username)
        alias = str(prof.get("alias") or "").strip()
        nickname = str(prof.get("nickname") or "").strip()
        gender = str(prof.get("gender") or "unspecified").strip().lower()
        if gender not in ("male", "female", "unspecified"):
            gender = "unspecified"
        raw_reg = prof.get("region") if isinstance(prof.get("region"), dict) else {}
        region = {
            "country": str(raw_reg.get("country") or "").strip(),
            "province": str(raw_reg.get("province") or "").strip(),
            "city": str(raw_reg.get("city") or "").strip(),
        }
        signature = str(prof.get("signature") or "").strip()
        pat_suffix = str(prof.get("patSuffix") or "").strip()
        try:
            pat_ver = int(prof.get("patSuffixVersion") or 0)
        except (TypeError, ValueError):
            pat_ver = 0
        av_avail = bool(prof.get("avatarAvailable", True))
        av_rev = str(prof.get("avatarRevision") or "").strip()
        av_url = ""
        if av_avail:
            av_url = self._append_avatar_ver(
                f"{self.prefix}/me/{quote(eid)}/avatar?ticket={quote(ticket, safe='')}",
                username or _ME_EID,
                explicit_ver=av_rev,
            )
        cov = prof.get("cover") if isinstance(prof.get("cover"), dict) else {}
        cov_avail = bool(cov.get("available"))
        cov_rev = str(cov.get("revision") or "").strip()
        try:
            cov_offset = max(-10000, min(10000, int(cov.get("offset") or 0)))
        except (TypeError, ValueError):
            cov_offset = 0
        cov_url = ""
        if cov_avail:
            cov_url = f"{self.prefix}/me/{quote(eid)}/cover?ticket={quote(ticket, safe='')}"
            if cov_rev:
                cov_url += f"&v={quote(cov_rev, safe='')}"
        moments_url = ""
        if username:
            moments_url = self.moments_link(author=username, signed=signed_nav)
            if signed_nav:
                sep = "&" if "?" in moments_url else "?"
                moments_url = f"{moments_url}{sep}back=1"
        return {
            "username": username,
            "alias": alias,
            "nickname": nickname,
            "nicknameRendered": replace_wx_emojis(nickname),
            "gender": gender,
            "region": region,
            "signature": signature,
            "signatureRendered": replace_wx_emojis(signature),
            "patSuffix": pat_suffix,
            "patSuffixRendered": replace_wx_emojis(pat_suffix),
            "patSuffixVersion": pat_ver,
            "avatarAvailable": av_avail,
            "avatarRevision": av_rev,
            "avatarUrl": av_url,
            "coverAvailable": cov_avail,
            "coverOffset": cov_offset,
            "coverRevision": cov_rev,
            "coverUrl": cov_url,
            "momentsUrl": moments_url,
            "syncedAt": str(prof.get("syncedAt") or "").strip(),
        }

    def _me_shell(self, eid: str, *, sig: str = "") -> web.Response:
        nonce = secrets.token_urlsafe(12)
        safe_eid = eid if eid == _ME_EID else ""
        if safe_eid:
            self._prewarm_own_hero()
        cfg = json.dumps(
            {"base": self.prefix, "eid": safe_eid, "sig": sig},
            ensure_ascii=False,
        ).replace("<", "\\u003c").replace(">", "\\u003e")
        body = ME_HTML.replace("__NONCE__", nonce).replace("__CFG__", cfg)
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

    async def _me_page(self, request: web.Request) -> web.Response:
        return self._me_shell(request.match_info["eid"], sig=request.query.get("sig", ""))

    async def _me_data(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        init_data = str(payload.get("initData") or "")
        sig = str(payload.get("sig") or "")
        err = self._authorize_me(
            eid,
            init_data=init_data,
            ticket=str(payload.get("ticket") or ""),
            sig=sig,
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

        ticket = self._stable_me_ticket(eid, str(payload.get("ticket") or ""))
        signed_nav = should_sign_inapp_nav(init_data, sig, self.bridge.cfg.telegram.bot_token)
        action = str(payload.get("action") or "").strip().lower()
        refresh = bool(payload.get("refresh")) or action == "refresh"

        try:
            if action == "patch":
                fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
                patch_kw, verr = _validate_profile_patch(fields)
                if verr:
                    return web.json_response(
                        {"error": verr}, status=400, headers={"Cache-Control": "no-store"},
                    )
                updated = await self.bridge.wx.update_own_profile(**patch_kw)
                self_id = str(updated.get("username") or getattr(self.bridge, "_self_wxid", "") or "").strip()
                if self_id:
                    self.bridge._forget_names(self_id)
                    self.invalidate_contact(self_id)
                return web.json_response(
                    {
                        "ok": True,
                        "ticket": ticket,
                        "profile": self._serialize_own_profile(eid, ticket, updated, signed_nav=signed_nav),
                    },
                    headers={"Cache-Control": "no-store"},
                )

            prof = await self.bridge.wx.own_profile(refresh=refresh)
            profile_out = self._serialize_own_profile(eid, ticket, prof, signed_nav=signed_nav)
            self._prewarm_own_hero(
                avatar_rev=profile_out["avatarRevision"],
                avatar_available=profile_out["avatarAvailable"],
                cover_rev=profile_out["coverRevision"],
                cover_available=profile_out["coverAvailable"],
            )
            return web.json_response(
                {"ok": True, "ticket": ticket, "profile": profile_out},
                headers={"Cache-Control": "no-store"},
            )
        except WeChatError as e:
            return web.json_response(
                {"error": own_profile_api_error(e), "code": e.code},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )
        except httpx.HTTPError as e:
            return web.json_response(
                {"error": f"个人资料请求失败：{e}"},
                status=502,
                headers={"Cache-Control": "no-store"},
            )

    async def _me_avatar(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        if eid != _ME_EID:
            return web.Response(status=404, text="not found")
        ticket = request.query.get("ticket", "")
        if not verify_handoff_ticket(ticket, f"u:{eid}", self.bridge.cfg.telegram.bot_token):
            return web.Response(status=403, text="forbidden")
        ver = str(request.query.get("v") or "").strip()
        got = await self._get_own_avatar(ver=ver)
        if got is None:
            return web.Response(status=404, text="not found")
        raw, mime = got
        cache_ctl = "private, max-age=3600, immutable" if ver else "private, max-age=300"
        return web.Response(
            body=raw,
            content_type=mime,
            headers={"Cache-Control": cache_ctl, "X-Content-Type-Options": "nosniff"},
        )

    async def _me_set_avatar(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        init_data = str(request.headers.get("X-Me-Init-Data") or "")
        sig = str(request.headers.get("X-Me-Sig") or request.query.get("sig") or "")
        err = self._authorize_me(
            eid,
            init_data=init_data,
            ticket=str(request.headers.get("X-Me-Ticket") or request.query.get("ticket") or ""),
            sig=sig,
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

        cl_hdr = request.headers.get("Content-Length")
        if cl_hdr and cl_hdr.isdigit() and int(cl_hdr) > _ME_IMAGE_MAX_BYTES:
            return web.json_response(
                {"error": OWN_PROFILE_ERRORS["image_size_limit"]},
                status=413,
                headers={"Cache-Control": "no-store"},
            )
        buf = bytearray()
        async for chunk in request.content.iter_chunked(256 * 1024):
            if not chunk:
                continue
            if len(buf) + len(chunk) > _ME_IMAGE_MAX_BYTES:
                return web.json_response(
                    {"error": OWN_PROFILE_ERRORS["image_size_limit"]},
                    status=413,
                    headers={"Cache-Control": "no-store"},
                )
            buf.extend(chunk)
        if not buf:
            return web.json_response(
                {"error": "上传的头像图片为空"}, status=400, headers={"Cache-Control": "no-store"},
            )
        raw = bytes(buf)
        mime = _sniff_profile_image_mime(raw)
        if mime is None:
            return web.json_response(
                {"error": OWN_PROFILE_ERRORS["invalid_own_profile_image"]},
                status=400,
                headers={"Cache-Control": "no-store"},
            )

        try:
            updated = await self.bridge.wx.upload_own_avatar(raw, content_type=mime)
        except WeChatError as e:
            return web.json_response(
                {"error": own_profile_api_error(e), "code": e.code},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )
        except httpx.HTTPError as e:
            return web.json_response(
                {"error": f"更换头像失败：{e}"}, status=502, headers={"Cache-Control": "no-store"},
            )

        self_id = str(updated.get("username") or getattr(self.bridge, "_self_wxid", "") or "").strip()
        self._own_avatar_cache = None
        if self_id:
            self.invalidate_contact(self_id)
        ticket = self._stable_me_ticket(
            eid, str(request.headers.get("X-Me-Ticket") or request.query.get("ticket") or ""),
        )
        signed_nav = should_sign_inapp_nav(init_data, sig, self.bridge.cfg.telegram.bot_token)
        return web.json_response(
            {
                "ok": True,
                "ticket": ticket,
                "profile": self._serialize_own_profile(eid, ticket, updated, signed_nav=signed_nav),
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _me_cover(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        if eid != _ME_EID:
            return web.Response(status=404, text="not found")
        ticket = request.query.get("ticket", "")
        if not verify_handoff_ticket(ticket, f"u:{eid}", self.bridge.cfg.telegram.bot_token):
            return web.Response(status=403, text="forbidden")
        ver = str(request.query.get("v") or "").strip()
        got = await self._get_own_cover(ver=ver)
        if got is None:
            return web.Response(status=404, text="not found")
        raw, mime = got
        cache_ctl = "private, max-age=3600, immutable" if ver else "private, max-age=300"
        return web.Response(
            body=raw,
            content_type=mime,
            headers={"Cache-Control": cache_ctl, "X-Content-Type-Options": "nosniff"},
        )

    async def _me_set_cover(self, request: web.Request) -> web.Response:
        eid = request.match_info["eid"]
        init_data = str(request.headers.get("X-Me-Init-Data") or "")
        sig = str(request.headers.get("X-Me-Sig") or request.query.get("sig") or "")
        err = self._authorize_me(
            eid,
            init_data=init_data,
            ticket=str(request.headers.get("X-Me-Ticket") or request.query.get("ticket") or ""),
            sig=sig,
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

        offset: float | None = None
        raw_offset = str(request.query.get("offset") or "").strip()
        if raw_offset:
            try:
                offset = float(raw_offset)
            except ValueError:
                offset = math.nan
            if not math.isfinite(offset) or offset < -1.0 or offset > 1.0:
                return web.json_response(
                    {"error": "封面位置偏移参数无效"}, status=400, headers={"Cache-Control": "no-store"},
                )

        cl_hdr = request.headers.get("Content-Length")
        if cl_hdr and cl_hdr.isdigit() and int(cl_hdr) > _ME_IMAGE_MAX_BYTES:
            return web.json_response(
                {"error": OWN_PROFILE_ERRORS["image_size_limit"]},
                status=413,
                headers={"Cache-Control": "no-store"},
            )
        buf = bytearray()
        async for chunk in request.content.iter_chunked(256 * 1024):
            if not chunk:
                continue
            if len(buf) + len(chunk) > _ME_IMAGE_MAX_BYTES:
                return web.json_response(
                    {"error": OWN_PROFILE_ERRORS["image_size_limit"]},
                    status=413,
                    headers={"Cache-Control": "no-store"},
                )
            buf.extend(chunk)
        if not buf:
            return web.json_response(
                {"error": "上传的封面图片为空"}, status=400, headers={"Cache-Control": "no-store"},
            )
        raw = bytes(buf)
        mime = _sniff_profile_image_mime(raw)
        if mime is None:
            return web.json_response(
                {"error": OWN_PROFILE_ERRORS["invalid_own_profile_image"]},
                status=400,
                headers={"Cache-Control": "no-store"},
            )

        try:
            updated = await self.bridge.wx.upload_own_cover(raw, content_type=mime, offset=offset)
        except WeChatError as e:
            return web.json_response(
                {"error": own_profile_api_error(e), "code": e.code},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )
        except httpx.HTTPError as e:
            return web.json_response(
                {"error": f"更换封面失败：{e}"}, status=502, headers={"Cache-Control": "no-store"},
            )

        self._own_cover_cache = None
        ticket = self._stable_me_ticket(
            eid, str(request.headers.get("X-Me-Ticket") or request.query.get("ticket") or ""),
        )
        signed_nav = should_sign_inapp_nav(init_data, sig, self.bridge.cfg.telegram.bot_token)
        return web.json_response(
            {
                "ok": True,
                "ticket": ticket,
                "profile": self._serialize_own_profile(eid, ticket, updated, signed_nav=signed_nav),
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _me_qr_response(self, request: web.Request, *, reset: bool) -> web.Response:
        eid = request.match_info["eid"]
        err = self._authorize_me(
            eid,
            init_data=str(request.headers.get("X-Me-Init-Data") or ""),
            ticket=str(request.headers.get("X-Me-Ticket") or request.query.get("ticket") or ""),
            sig=str(request.headers.get("X-Me-Sig") or request.query.get("sig") or ""),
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
        style = str(request.query.get("style") or "classic").strip().lower()
        if style not in ("classic", "colorful"):
            return web.json_response(
                {"error": "二维码样式无效（仅支持 classic / colorful）"},
                status=400,
                headers={"Cache-Control": "no-store"},
            )
        try:
            if reset:
                raw, mime, qr_url, qr_footer = await self.bridge.wx.reset_own_qr_code(style=style)
            else:
                raw, mime, qr_url, qr_footer = await self.bridge.wx.own_qr_code(style=style)
        except WeChatError as e:
            return web.json_response(
                {"error": own_profile_api_error(e), "code": e.code},
                status=e.status if 400 <= e.status < 600 else 502,
                headers={"Cache-Control": "no-store"},
            )
        except httpx.HTTPError as e:
            return web.json_response(
                {"error": f"获取个人二维码失败：{e}"}, status=502, headers={"Cache-Control": "no-store"},
            )
        headers = {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        }
        if qr_url:
            headers["X-Qr-Code-Url"] = qr_url
        if qr_footer:
            headers["X-Qr-Code-Footer"] = quote(qr_footer, safe="")
        return web.Response(body=raw, content_type=mime, headers=headers)

    async def _me_qr(self, request: web.Request) -> web.Response:
        return await self._me_qr_response(request, reset=False)

    async def _me_qr_reset(self, request: web.Request) -> web.Response:
        return await self._me_qr_response(request, reset=True)


ME_HTML = load_text("me.html")
