"""WeChat Favorites browsing, search, details, tag editing, and deletion (agent-wechat >= 4.1.0)."""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from datetime import datetime
from html.parser import HTMLParser
from typing import Any

from telethon import Button

from .formatting import MEDIA_REASONS, _esc, _fmt_wx_text, _reply_target, _short
from .wechat import _CHINA_TZ, WeChatError, is_group_id

log = logging.getLogger("favorites")

FAV_PAGE_SIZE = 8
FAV_TAG_PAGE_SIZE = 10
FAV_TAG_NAME_MAX_CHARS = 28
FAV_TEXT_MAX_BYTES = 512 * 1024
FAV_NOTE_MAX_CHARS = 100_000
FAV_NOTE_MAX_LINE_CHARS = 10_000
FAV_NOTE_ABSTRACT_LIMIT = 800
FAV_NOTE_MEDIA_LIMIT = 30
FAV_NOTE_FILE_MAX_BYTES = 200 * 1024 * 1024
FAV_NOTE_IMAGE_MAX_BYTES = 25 * 1024 * 1024
_FAV_OPEN_PROMPT = "点击下方按钮在 Mini App 中打开"

FAV_TYPES: dict[str, tuple[str, str]] = {
    "text": ("💬", "文字"),
    "image": ("🖼", "图片"),
    "voice": ("🎤", "语音"),
    "video": ("🎬", "视频"),
    "sight": ("📹", "小视频"),
    "link": ("🔗", "链接"),
    "location": ("📍", "位置"),
    "music": ("🎵", "音乐"),
    "file": ("📎", "文件"),
    "chat_history": ("📜", "聊天记录"),
    "note": ("📝", "笔记"),
    "mini_program": ("🧩", "小程序"),
    "channels": ("📺", "视频号"),
    "other": ("📦", "其他"),
}

# Filterable types accepted by `GET /favorites?type=...` (OpenAPI notes `other` is refused).
FILTERABLE_FAV_TYPES = (
    "link", "note", "text", "file", "chat_history", "image", "video", "location", "voice", "music", "mini_program", "channels",
)

_TYPE_ALIASES: dict[str, str] = {
    "text": "text", "文字": "text", "文本": "text",
    "image": "image", "img": "image", "pic": "image", "图片": "image",
    "voice": "voice", "语音": "voice",
    "video": "video", "视频": "video",
    "sight": "sight", "小视频": "sight",
    "link": "link", "url": "link", "链接": "link", "文章": "link",
    "location": "location", "loc": "location", "位置": "location",
    "music": "music", "音乐": "music",
    "file": "file", "文件": "file",
    "chat_history": "chat_history", "chat": "chat_history", "history": "chat_history", "聊天记录": "chat_history",
    "note": "note", "笔记": "note",
    "mini_program": "mini_program", "mini": "mini_program", "小程序": "mini_program",
    "channels": "channels", "视频号": "channels",
}

FAV_ERRORS = {
    "forbidden": "daemon 令牌没有 admin 权限，无法修改或删除收藏（请给桥接用的令牌加上 admin 范围）",
    "insufficient_scope": "daemon 令牌没有 admin 权限，无法修改或删除收藏（请给桥接用的令牌加上 admin 范围）",
    "favorite_not_found": "找不到该收藏条目",
    "favorite_tag_not_found": "找不到该收藏标签",
    "invalid_favorite_tag": f"收藏标签名称无效（需 1～{FAV_TAG_NAME_MAX_CHARS} 个字符且不能为空）",
    "invalid_favorite_type": "收藏类型参数无效",
    "favorite_change_rejected": "微信拒绝了此次收藏修改",
    "favorite_change_uncertain": "收藏修改未收到微信确认，已停止重试，下次同步将显示最新结果",
    # agent-wechat v4.2.0: Favorites add codes
    "invalid_favorite_text": "收藏文本或笔记内容无效（不能为空或含空字符；纯文本最大 512 KiB，笔记最多 100,000 字且单行不超过 10,000 字）",
    "favorite_media_upload_failed": "上传媒体到微信收藏失败，请稍后重试",
    "favorite_media_unavailable": "该消息的媒体附件不可用或尚未下载，无法收藏",
    "unsupported_favorite_message_type": "暂不支持收藏该类型的消息（仅支持文本、链接、位置、图片和视频）",
    "auth_required": "微信尚未登录，请先完成登录再试",
    "not_found": "找不到该收藏记录",
    # agent-wechat v4.4.0: profile snapshot busy & favorite note edit codes
    "profile_busy": "微信资料正在同步写入，请稍后重试",
    "profile_unavailable": "微信资料暂时不可读，请稍后再试",
    "favorite_details_failed": "从微信刷新收藏详情失败，请稍后重试",
    "favorite_details_incomplete": "该收藏笔记详情尚未同步完整，请稍后再试",
    "unsupported_favorite_note": "当前暂不支持编辑该收藏笔记（语音、位置、Markdown、自定义标题或冲突副本暂不支持）",
    "favorite_not_a_note": "该收藏条目不是微信笔记，无法按笔记编辑",
    "favorite_note_conflict_unsaved": "该笔记已在其他设备上修改，且冲突副本未能保存，请刷新查看最新内容后再试",
    "favorites_security_check_required": "微信要求在手机端完成安全验证后才能读取收藏详情",
    # agent-wechat v4.5.0: Favorites media download & rich note codes
    "favorite_item_not_found": "找不到该收藏附件条目",
    "favorite_media_too_large": "收藏附件超过微信 200 MB 大小限制",
    "favorite_note_changed": "该笔记正在被其他操作或设备修改，请刷新后重试",
    "favorite_note_item_not_found": "保留的收藏笔记附件不存在，请刷新后重试",
    "favorite_note_media_limit": "单篇收藏笔记最多支持 30 个图片、视频或文件附件",
    "invalid_favorite_note": "收藏笔记内容或附件块格式无效",
    "image_size_limit": "图片超过微信收藏 25 MB 大小限制",
    "media_expired": "该收藏媒体文件已过期，无法下载",
}


def _fav_api_error(e: WeChatError) -> str:
    if e.status == 403 and e.code not in FAV_ERRORS:
        return FAV_ERRORS["forbidden"]
    if e.status == 404 and e.code not in FAV_ERRORS:
        return FAV_ERRORS["not_found"]
    return FAV_ERRORS.get(e.code) or MEDIA_REASONS.get(e.code) or e.code


def validate_fav_tag_name(raw: str) -> tuple[str, str | None]:
    name = (raw or "").strip()
    if not name:
        return "", "收藏标签名称不能为空。"
    if len(name) > FAV_TAG_NAME_MAX_CHARS:
        return "", f"收藏标签名称太长了（最多 {FAV_TAG_NAME_MAX_CHARS} 个字符）。"
    return name, None


def validate_fav_note_text(raw: str) -> tuple[str, str | None]:
    """Validate plain-text WeChat Favorites note text against agent-wechat v4.4.0 limits."""
    text = str(raw or "").replace("\r\n", "\n").replace("\r", "\n")
    if "\x00" in text:
        return "", "笔记内容不能包含空字符（NUL）。"
    lines = text.split("\n")
    if not any(line.strip() for line in lines):
        return "", "笔记内容不能为空。"
    if len(text) > FAV_NOTE_MAX_CHARS:
        return "", f"笔记内容过长（最多 {FAV_NOTE_MAX_CHARS:,} 个字符）。"
    if any(len(line) > FAV_NOTE_MAX_LINE_CHARS for line in lines):
        return "", f"笔记单行过长（每行最多 {FAV_NOTE_MAX_LINE_CHARS:,} 个字符）。"
    return text, None


def fav_note_html_byte_len(text: str) -> int:
    """Compute exact UTF-8 byte length of the HTML body file WeChat generates for plain-text notes."""
    parts: list[str] = []
    for line in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not line:
            parts.append("<br/>")
        else:
            esc = (
                line.replace("&", "&amp;")
                .replace("'", "&apos;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace('"', "&quot;")
            )
            parts.append(f"<p>{esc}</p>")
    return len("".join(parts).encode("utf-8"))


def fav_note_abstract(text: str) -> str:
    """Reproduce WeChat's `favorite_note_abstract` text summary (non-empty lines, max 800 chars)."""
    lines = [ln for ln in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n") if ln]
    summary = "".join(f"{ln}\n" for ln in lines).replace("\ufffc", " ")
    return summary[:FAV_NOTE_ABSTRACT_LIMIT].strip()


def _is_fav_note_body_item(d: dict) -> bool:
    """True when a `<dataitem>` represents a WeChat note's internal `.htm` body file."""
    if str(d.get("htmlId") or "").strip() == "WeNoteHtmlFile":
        return True
    if str(d.get("type") or "") != "file":
        return False
    fmt = str(d.get("format") or "").strip().lower()
    if fmt == ".htm":
        return True
    title = str(d.get("title") or "").strip().lower()
    return fmt == "htm" and title.endswith(".htm")


def extract_fav_note_info(item: dict) -> dict:
    """Inspect a `type == 'note'` favorite's `dataItems` to extract text, real attachments, and editability."""
    ftype = str(item.get("type") or "")
    raw_title = str(item.get("title") or "").strip()
    raw_desc = str(item.get("description") or "").strip()
    status = str(item.get("status") or "complete")
    raw_items = [d for d in (item.get("dataItems") or []) if isinstance(d, dict)]

    body_items: list[dict] = []
    text_items: list[dict] = []
    other_items: list[dict] = []
    if ftype == "note":
        for d in raw_items:
            if _is_fav_note_body_item(d):
                body_items.append(d)
            elif str(d.get("type") or "") == "text":
                text_items.append(d)
            else:
                other_items.append(d)
    else:
        other_items = raw_items

    text_parts = [str(d.get("description") or "") for d in text_items if str(d.get("description") or "").strip()]
    note_text = "\n".join(text_parts).strip()
    body_size_raw = body_items[0].get("size") if len(body_items) == 1 else None
    body_size = int(body_size_raw) if isinstance(body_size_raw, int) and not isinstance(body_size_raw, bool) else None

    is_plain_editable = bool(
        ftype == "note"
        and status != "pending"
        and not raw_title
        and not raw_desc
        and len(body_items) == 1
        and len(text_items) <= 1
        and len(other_items) == 0
    )
    abstract_truncated = False
    if ftype == "note" and len(body_items) == 1:
        if len(note_text) >= FAV_NOTE_ABSTRACT_LIMIT - 5:
            abstract_truncated = True
        elif not note_text and body_size is not None and body_size > 0:
            abstract_truncated = True
        elif (
            note_text
            and len(note_text) >= FAV_NOTE_ABSTRACT_LIMIT - 50
            and body_size is not None
            and body_size > fav_note_html_byte_len(note_text) + 128
        ):
            abstract_truncated = True

    visible_data_items = other_items if (ftype == "note" and body_items) else raw_items
    body_data_id = str(body_items[0].get("dataId") or "").strip() if len(body_items) == 1 else ""
    has_supported_media_only = bool(other_items) and all(
        str(d.get("type") or "") in ("image", "video", "file") and bool(str(d.get("dataId") or "").strip())
        for d in other_items
    )
    is_rich_editable = bool(
        ftype == "note"
        and status != "pending"
        and not raw_title
        and not raw_desc
        and len(body_items) == 1
        and len(text_items) <= 1
        and (len(other_items) == 0 or has_supported_media_only)
    )
    return {
        "note_text": note_text,
        "body_size": body_size,
        "body_data_id": body_data_id,
        "has_body_file": bool(body_items),
        "has_supported_media_only": has_supported_media_only,
        "is_plain_editable": is_plain_editable,
        "is_rich_editable": is_rich_editable,
        "abstract_truncated": abstract_truncated,
        "visible_data_items": visible_data_items,
    }


def validate_fav_note_blocks(
    raw_blocks: object, *, allow_existing: bool = False,
) -> tuple[list[dict[str, Any]], str, str | None]:
    """Validate v4.5.0 rich note `blocks` payload against WeChat / agent-wechat limits.

    Returns `(clean_blocks, combined_text, error_or_None)`.
    """
    if not isinstance(raw_blocks, list) or not raw_blocks:
        return [], "", "笔记内容或附件不能为空。"
    clean_blocks: list[dict[str, Any]] = []
    text_parts: list[str] = []
    total_text_chars = 0
    has_non_blank_text = False
    media_count = 0

    for item in raw_blocks:
        if not isinstance(item, dict):
            return [], "", "收藏笔记内容块格式无效。"
        kind = str(item.get("kind") or "").strip().lower()
        if kind == "text":
            txt = str(item.get("text") or "").replace("\r\n", "\n").replace("\r", "\n")
            if "\x00" in txt:
                return [], "", "笔记内容不能包含空字符（NUL）。"
            lines = txt.split("\n")
            if any(len(line) > FAV_NOTE_MAX_LINE_CHARS for line in lines):
                return [], "", f"笔记单行过长（每行最多 {FAV_NOTE_MAX_LINE_CHARS:,} 个字符）。"
            total_text_chars += len(txt)
            if total_text_chars > FAV_NOTE_MAX_CHARS:
                return [], "", f"笔记内容过长（最多 {FAV_NOTE_MAX_CHARS:,} 个字符）。"
            if any(line.strip() for line in lines):
                has_non_blank_text = True
            if txt:
                text_parts.append(txt)
                clean_blocks.append({"kind": "text", "text": txt})
        elif kind in ("image", "video", "file"):
            sid = str(item.get("sourceId") or "").strip()
            if not sid or len(sid) > 256 or any(ord(c) < 32 for c in sid):
                return [], "", "附件上传 ID 无效。"
            media_count += 1
            clean_blocks.append({"kind": kind, "sourceId": sid})
        elif kind == "existing":
            if not allow_existing:
                return [], "", "新建笔记不能引用已有附件。"
            did = str(item.get("dataId") or "").strip()
            if not did or len(did) > 256 or any(ord(c) < 32 for c in did):
                return [], "", "保留的笔记附件 ID 无效。"
            media_count += 1
            clean_blocks.append({"kind": "existing", "dataId": did})
        elif kind == "message":
            mid = str(item.get("messageId") or "").strip()
            if not mid or len(mid) > 256 or any(ord(c) < 32 for c in mid):
                return [], "", "引用的消息 ID 无效。"
            media_count += 1
            clean_blocks.append({"kind": "message", "messageId": mid})
        else:
            return [], "", "收藏笔记包含不支持的内容块类型。"

    if media_count > FAV_NOTE_MEDIA_LIMIT:
        return [], "", f"单篇收藏笔记最多支持 {FAV_NOTE_MEDIA_LIMIT} 个图片、视频或文件附件。"
    if not has_non_blank_text and media_count == 0:
        return [], "", "请输入笔记内容或添加至少一个附件。"
    return clean_blocks, "\n".join(text_parts), None


_NOTE_HTML_SKIP_SUBTREE_TAGS = frozenset({
    "script", "style", "iframe", "svg", "math", "noscript", "template", "head",
    "title", "meta", "link", "form", "input", "button", "textarea", "select",
    "option", "embed", "applet", "audio", "video", "source", "canvas", "img",
    "object", "wx-object",
})
_NOTE_HTML_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
    "param", "source", "track", "wbr",
})
_NOTE_HTML_ALLOWED_TAGS = frozenset({
    "p", "div", "span", "strong", "b", "em", "i", "u", "s", "del",
    "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "blockquote",
    "pre", "code", "a", "br", "hr",
})
_NOTE_HTML_BLOCK_TAGS = frozenset({
    "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "blockquote", "pre",
})
_NOTE_HTML_MAX_DEPTH = 64
_NOTE_HTML_MAX_TAG_STACK = 256
_FAV_THREAD_TITLE_TTL = 300.0
_FAV_THREAD_TITLE_MISS_TTL = 30.0
_FAV_THREAD_TITLE_MAX = 256


class _FavNoteHtmlParser(HTMLParser):
    """Strict allowlist HTML parser for WeChat `WeNoteHtmlFile` bodies (never outputs raw HTML)."""

    def __init__(self, by_html_id: dict[str, str]):
        super().__init__(convert_charrefs=True)
        self.by_html_id = by_html_id
        self.root_children: list[dict[str, Any]] = []
        self.referenced_ids: list[str] = []
        self._referenced_set: set[str] = set()
        self.links: list[str] = []
        # AST element stack (strictly capped at `_NOTE_HTML_MAX_DEPTH`)
        self._node_stack: list[dict[str, Any]] = []
        # Tag stack entries: (tag_name, pushed_ast_node); capped to prevent pathological O(N^2) endtag scans.
        self._stack: list[tuple[str, bool]] = []
        self._overflow_depth: int = 0
        self._skip_depth: int = 0

    def _current_children(self) -> list[dict[str, Any]]:
        return self._node_stack[-1]["children"] if self._node_stack else self.root_children

    def _push_tag(self, tag: str, node: dict[str, Any] | None) -> None:
        if node is not None:
            self._node_stack.append(node)
        if len(self._stack) < _NOTE_HTML_MAX_TAG_STACK:
            self._stack.append((tag, node is not None))
        else:
            self._overflow_depth += 1

    def _match_placeholder(self, tag: str, attr_map: dict[str, str]) -> str | None:
        id_val = (attr_map.get("id") or "").strip()
        if id_val and id_val in self.by_html_id:
            return self.by_html_id[id_val]
        if tag in ("object", "wx-object"):
            name_val = (attr_map.get("name") or "").strip()
            if name_val and name_val in self.by_html_id:
                return self.by_html_id[name_val]
        return None

    def _open_tag(self, tag: str, attrs: list[tuple[str, str | None]], *, self_closing: bool) -> None:
        t = (tag or "").strip().lower()
        if not t:
            return
        is_void = self_closing or (t in _NOTE_HTML_VOID_TAGS)
        if self._skip_depth > 0:
            if not is_void:
                self._skip_depth += 1
            return

        attr_map = {(k or "").strip().lower(): (v or "") for k, v in attrs if k}
        matched_did = self._match_placeholder(t, attr_map)
        if matched_did is not None:
            if matched_did not in self._referenced_set:
                self._referenced_set.add(matched_did)
                self.referenced_ids.append(matched_did)
                self._current_children().append({"type": "attachment", "dataId": matched_did})
            if not is_void:
                self._skip_depth = 1
            return

        if t in _NOTE_HTML_SKIP_SUBTREE_TAGS:
            if not is_void:
                self._skip_depth = 1
            return

        if t == "br" or t == "hr":
            self._current_children().append({"type": "el", "tag": t, "children": []})
            return

        can_nest = len(self._node_stack) < _NOTE_HTML_MAX_DEPTH and self._overflow_depth == 0

        if t == "a":
            href = (attr_map.get("href") or "").strip()
            if href.lower().startswith(("http://", "https://")):
                if href not in self.links:
                    self.links.append(href)
                if can_nest:
                    node: dict[str, Any] = {"type": "el", "tag": "a", "href": href, "children": []}
                    self._current_children().append(node)
                    if not is_void:
                        self._push_tag(t, node)
                elif not is_void:
                    self._push_tag(t, None)
            elif not is_void:
                self._push_tag(t, None)
            return

        if t in _NOTE_HTML_ALLOWED_TAGS:
            if can_nest:
                node = {"type": "el", "tag": t, "children": []}
                self._current_children().append(node)
                if not is_void:
                    self._push_tag(t, node)
            elif not is_void:
                self._push_tag(t, None)
            return

        # Unknown non-dangerous wrapper tags (html, body, section, font, etc.): unwrap children.
        if not is_void:
            self._push_tag(t, None)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._open_tag(tag, attrs, self_closing=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._open_tag(tag, attrs, self_closing=True)

    def handle_endtag(self, tag: str) -> None:
        t = (tag or "").strip().lower()
        if not t or t in _NOTE_HTML_VOID_TAGS:
            return
        if self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._overflow_depth > 0:
            self._overflow_depth -= 1
            return
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx][0] == t:
                popped_nodes = sum(1 for _, has_node in self._stack[idx:] if has_node)
                del self._stack[idx:]
                if popped_nodes:
                    del self._node_stack[-popped_nodes:]
                break

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or not data:
            return
        cleaned = data.replace("\ufffc", "")
        if not cleaned:
            return
        children = self._current_children()
        if children and children[-1].get("type") == "text":
            children[-1]["text"] += cleaned
        else:
            children.append({"type": "text", "text": cleaned})


def _extract_plain_text_from_note_nodes(nodes: list[dict[str, Any]]) -> str:
    """Recover lossless plain text from sanitized WeChat note AST nodes iteratively."""
    lines: list[str] = []
    inline_buf: list[str] = []

    def flush_inline() -> None:
        if inline_buf:
            chunk = "".join(inline_buf).replace("\r\n", "\n").replace("\r", "\n")
            lines.extend(chunk.split("\n"))
            inline_buf.clear()

    stack: list[tuple[bool, Any]] = [(False, n) for n in reversed(nodes)]
    while stack:
        is_exit, item = stack.pop()
        if is_exit:
            flush_inline()
            continue
        ntype = item.get("type")
        if ntype == "attachment":
            continue
        if ntype == "text":
            txt = str(item.get("text") or "").replace("\ufffc", "")
            if txt:
                inline_buf.append(txt)
            continue
        if ntype != "el":
            continue
        tag = str(item.get("tag") or "")
        if tag == "br":
            if inline_buf:
                flush_inline()
            else:
                lines.append("")
            continue
        if tag == "hr":
            flush_inline()
            continue
        children = item.get("children") or []
        if tag in _NOTE_HTML_BLOCK_TAGS:
            flush_inline()
            stack.append((True, None))
            for child in reversed(children):
                stack.append((False, child))
        else:
            for child in reversed(children):
                stack.append((False, child))

    flush_inline()
    return "\n".join(lines)


def _nodes_have_visible_content(nodes: list[dict[str, Any]]) -> bool:
    stack: list[dict[str, Any]] = list(reversed(nodes))
    while stack:
        n = stack.pop()
        ntype = n.get("type")
        if ntype == "attachment":
            return True
        if ntype == "text" and str(n.get("text") or "").strip():
            return True
        if ntype == "el":
            if n.get("tag") == "hr":
                return True
            children = n.get("children")
            if children:
                stack.extend(reversed(children))
    return False


def parse_fav_note_html(raw_html: str, visible_data_items: list[dict[str, Any]]) -> dict[str, Any]:
    """Sanitize a WeChat `WeNoteHtmlFile` HTML document into a safe render AST + lossless plain text."""
    by_html_id: dict[str, str] = {}
    ordered_visible_ids: list[str] = []
    for d in visible_data_items:
        if not isinstance(d, dict):
            continue
        did = str(d.get("dataId") or "").strip()
        hid = str(d.get("htmlId") or "").strip()
        if did:
            if did not in ordered_visible_ids:
                ordered_visible_ids.append(did)
            if hid:
                by_html_id.setdefault(hid, did)
            by_html_id.setdefault(did, did)

    parser = _FavNoteHtmlParser(by_html_id)
    parser.feed(str(raw_html or ""))
    parser.close()

    referenced_set = set(parser.referenced_ids)
    trailing_ids = [did for did in ordered_visible_ids if did not in referenced_set]
    plain_text = _extract_plain_text_from_note_nodes(parser.root_children)
    return {
        "nodes": parser.root_children,
        "referencedDataIds": parser.referenced_ids,
        "trailingDataIds": trailing_ids,
        "plainText": plain_text,
        "hasVisibleContent": _nodes_have_visible_content(parser.root_children),
        "links": parser.links,
    }


def _fmt_bytes(n: int | None) -> str:
    if n is None or n < 0:
        return ""
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    if n < 1024 * 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    return f"{n / (1024 * 1024 * 1024):.2f} GB"


def _fmt_fav_time(ts: object) -> str:
    try:
        val = int(ts)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    return datetime.fromtimestamp(val, tz=_CHINA_TZ).strftime("%Y-%m-%d %H:%M")


def _fav_type_meta(ftype: str | None) -> tuple[str, str]:
    return FAV_TYPES.get(str(ftype or ""), ("📦", "其他"))


def _fav_preview_title(item: dict) -> str:
    """Short human-friendly title/excerpt for one favorite summary or detail."""
    _, tlabel = _fav_type_meta(item.get("type"))
    title = str(item.get("title") or "").strip()
    desc = str(item.get("description") or "").strip()
    if title:
        return title
    if desc:
        return desc
    if item.get("type") == "note":
        note_txt = extract_fav_note_info(item)["note_text"]
        if note_txt:
            first_line = next((ln.strip() for ln in note_txt.splitlines() if ln.strip()), "")
            if first_line:
                return first_line
    if item.get("status") == "pending":
        return f"{tlabel}（同步中…）"
    return tlabel


def _describe_fav_change(res: dict, what: str) -> tuple[bool, str]:
    """Turn a `FavoriteChange` into `(ok_or_unconfirmed, html_message)`."""
    outcome = str(res.get("outcome") or "").strip()
    if outcome == "applied":
        extra = "（本地档案将在下次同步更新）" if res.get("profileError") else ""
        return True, f"✅ {what}已完成{extra}。"
    if outcome == "unconfirmed":
        return True, f"⏳ {what}已提交给微信，但未收到明确回执，下次同步后会显示最新结果。"
    code = res.get("serviceCode")
    suffix = f"（错误码 {code}）" if code is not None else ""
    return False, f"⚠️ 微信拒绝了{what}{suffix}。"


def _describe_fav_add(res: dict, what: str) -> tuple[bool, str]:
    """Turn a v4.2.0 `FavoriteAdd` response into `(ok_or_unconfirmed, html_message)`."""
    outcome = str(res.get("outcome") or "").strip()
    fid = res.get("id")
    id_suffix = f"（收藏 ID：<code>{fid}</code>）" if fid is not None else ""
    if outcome == "applied":
        extra = "；本地档案将在下次同步更新" if res.get("profileError") else ""
        return True, f"⭐ 已完成{what}{id_suffix}{extra}。"
    if outcome == "unconfirmed":
        return True, f"⏳ {what}已提交给微信，但未收到明确回执，下次同步后会显示最新结果。"
    code = res.get("serviceCode")
    suffix = f"（错误码 {code}）" if code is not None else ""
    return False, f"⚠️ 微信拒绝了{what}{suffix}。"


def _describe_fav_note_edit(res: dict, fid: int | str) -> tuple[bool, str]:
    """Turn a v4.4.0 `FavoriteNoteChange` response into `(ok_or_conflict_or_unconfirmed, html_message)`."""
    outcome = str(res.get("outcome") or "").strip()
    if outcome == "applied":
        extra = "（本地档案将在下次同步更新）" if res.get("profileError") else ""
        return True, f"✅ 已更新收藏笔记 <code>{fid}</code>{extra}。"
    if outcome == "conflict_copy":
        copy_id = res.get("conflictCopyId")
        copy_suffix = f"（收藏 ID：<code>{copy_id}</code>）" if copy_id is not None else ""
        return (
            True,
            f"⚠️ 笔记 <code>{fid}</code> 已在其他设备上修改。为避免覆盖，原笔记保持不变，"
            f"你的修改已另存为冲突副本{copy_suffix}。",
        )
    if outcome == "unconfirmed":
        return True, f"⏳ 收藏笔记 <code>{fid}</code> 的修改已提交给微信，但未收到明确回执，下次同步后会显示最新结果。"
    code = res.get("serviceCode")
    suffix = f"（错误码 {code}）" if code is not None else ""
    return False, f"⚠️ 微信拒绝了修改收藏笔记 <code>{fid}</code>{suffix}。"


def _split_first_token(raw: str) -> tuple[str, str]:
    """Split off the first whitespace-delimited token while preserving multiline remainder."""
    s = (raw or "").strip()
    for i, ch in enumerate(s):
        if ch.isspace():
            rest = s[i + 1:]
            if ch == "\r" and rest.startswith("\n"):
                rest = rest[1:]
            elif ch not in ("\n", "\r"):
                rest = rest.lstrip(" \t")
            return s[:i], rest
    return s, ""


def _match_fav_tag(tags: list[dict], target: str) -> dict | None:
    t = (target or "").strip()
    if not t:
        return None
    if t.isdigit():
        want = int(t)
        for tg in tags:
            try:
                if int(tg.get("id")) == want:
                    return tg
            except (TypeError, ValueError):
                continue
    for tg in tags:
        if str(tg.get("name") or "").strip() == t:
            return tg
    return None


def _parse_pipe_or_space_pair(rest: str) -> tuple[str, str]:
    s = (rest or "").strip()
    for sep in ("|", "｜"):
        if sep in s:
            left, _, right = s.partition(sep)
            return left.strip(), right.strip()
    parts = s.split(None, 1)
    if len(parts) < 2:
        return s, ""
    return parts[0].strip(), parts[1].strip()


class FavoritesMixin:
    """WeChat Favorites `/fav` browser, details, tag editor, and deletion. Mixed into Bridge."""

    def _favorites_web_url(
        self, *, fav_id: int | None = None, tag: int | None = None, fav_type: str = "",
    ) -> str | None:
        wa = getattr(self, "web_app", None)
        if not wa:
            return None
        return wa.favorites_link(fav_id=fav_id, tag=tag, fav_type=fav_type)

    def _new_fav_session(
        self, *, tag: int | None = None, tag_name: str = "", fav_type: str | None = None,
    ) -> str:
        while len(self._fav_sessions) >= 40:
            self._fav_sessions.pop(next(iter(self._fav_sessions)))
        sid = secrets.token_hex(6)
        self._fav_sessions[sid] = {
            "tag": tag,
            "tag_name": tag_name,
            "fav_type": fav_type,
            "cursors": [None],
            "page": 0,
        }
        return sid

    def _new_fav_tag_pick(self, state: dict) -> str:
        while len(self._fav_tag_picks) >= 40:
            self._fav_tag_picks.pop(next(iter(self._fav_tag_picks)))
        pid = secrets.token_hex(6)
        self._fav_tag_picks[pid] = state
        return pid

    async def _resolve_fav_source(self, source: dict | None) -> str:
        if not isinstance(source, dict):
            return ""
        from_id = str(source.get("from") or "").strip()
        chat_id = str(source.get("chat") or "").strip()

        async def _who(uid: str) -> str:
            if not uid:
                return ""
            if uid == self._self_wxid:
                return "我"
            if uid == "filehelper":
                return "文件传输助手"
            if is_group_id(uid):
                if title := self._link_title(uid):
                    return title[2:].strip() if title.startswith("👥 ") else title
                cache = getattr(self, "_fav_thread_title_cache", None)
                if cache is None:
                    cache = {}
                    self._fav_thread_title_cache = cache
                now = time.monotonic()
                if hit := cache.get(uid):
                    exp, cached_title = hit
                    if now < exp:
                        return cached_title or uid
                    cache.pop(uid, None)
                dname = ""
                ttl = _FAV_THREAD_TITLE_MISS_TTL
                try:
                    th = await self.wx.thread(uid)
                    dname = str(th.get("displayName") or "").strip()
                    if dname:
                        ttl = _FAV_THREAD_TITLE_TTL
                except WeChatError:
                    pass
                if len(cache) >= _FAV_THREAD_TITLE_MAX:
                    cache.pop(next(iter(cache)))
                cache[uid] = (now + ttl, dname)
                return dname or uid
            remark, nick = await self._contact_names(uid)
            return remark or nick or uid

        parts: list[str] = []
        if from_id:
            parts.append(await _who(from_id))
        if chat_id and chat_id != from_id:
            parts.append(f"群「{await _who(chat_id)}」")
        return " · ".join(p for p in parts if p)

    # --- list & filter views ------------------------------------------------------
    async def _render_fav_list(self, sid: str, *, page: int | None = None, note: str = "") -> tuple[str, list]:
        st = self._fav_sessions.get(sid)
        if not st:
            sid = self._new_fav_session()
            st = self._fav_sessions[sid]

        if page is not None:
            st["page"] = max(0, min(int(page), len(st["cursors"]) - 1))
        cur_page = int(st["page"])
        cursor = st["cursors"][cur_page] if cur_page < len(st["cursors"]) else None
        tag_id = st.get("tag")
        tag_name = str(st.get("tag_name") or "")
        fav_type = st.get("fav_type")

        data = await self.wx.favorites(limit=FAV_PAGE_SIZE, cursor=cursor, tag=tag_id, fav_type=fav_type)
        items: list[dict] = data.get("items") or []
        next_cursor = data.get("nextCursor")
        usage = data.get("usage")
        if next_cursor:
            if len(st["cursors"]) == cur_page + 1:
                st["cursors"].append(next_cursor)
            else:
                st["cursors"][cur_page + 1] = next_cursor
        else:
            del st["cursors"][cur_page + 1:]

        title_parts = ["⭐ <b>微信收藏夹</b>"]
        if tag_name:
            title_parts.append(f"🏷 {_esc(tag_name)}")
        elif tag_id is not None:
            title_parts.append(f"🏷 #{tag_id}")
        if fav_type:
            icon, tlabel = _fav_type_meta(fav_type)
            title_parts.append(f"{icon} {tlabel}")
        header = " · ".join(title_parts)
        if cur_page > 0:
            header += f"（第 {cur_page + 1} 页）"

        lines = [header]
        if isinstance(usage, dict) and usage.get("totalBytes"):
            used_s = _fmt_bytes(int(usage.get("usedBytes") or 0))
            tot_s = _fmt_bytes(int(usage.get("totalBytes") or 0))
            lines.append(f"已用空间：{used_s} / {tot_s}")

        buttons: list = []
        if web_url := self._favorites_web_url(tag=tag_id, fav_type=fav_type or ""):
            buttons.append([Button.url("⭐ 在 Mini App 浏览收藏夹", web_url)])
        if not items:
            lines += ["", "当前条件下没有找到收藏条目。"]
            if cur_page == 0 and tag_id is None and not fav_type:
                lines.append("<i>首次读取会在后台向微信同步收藏，稍后点「🔄 刷新」再看。</i>")
        else:
            lines.append("")
            hydrate_fids = [
                int(it.get("id") or 0)
                for it in items
                if (
                    it.get("type") == "note"
                    and not str(it.get("title") or "").strip()
                    and not str(it.get("description") or "").strip()
                    and it.get("status") != "pending"
                    and "dataItems" not in it
                    and int(it.get("id") or 0) > 0
                )
            ]
            hydrated: dict[int, dict] = {}
            if hydrate_fids:
                sem = asyncio.Semaphore(4)

                async def _fetch_note(note_fid: int) -> tuple[int, dict | None]:
                    async with sem:
                        try:
                            return note_fid, await self.wx.favorite(note_fid)
                        except WeChatError:
                            return note_fid, None

                for note_fid, detail in await asyncio.gather(*(_fetch_note(f) for f in hydrate_fids)):
                    if detail is not None:
                        hydrated[note_fid] = detail
            for idx, it in enumerate(items, 1):
                fid = int(it.get("id") or 0)
                icon, _ = _fav_type_meta(it.get("type"))
                preview_item = hydrated.get(fid, it)
                preview = _short(_fav_preview_title(preview_item), 36)
                when = _fmt_fav_time(it.get("updatedAt") or it.get("createdAt"))
                tag_list = [str(t.get("name")) for t in (it.get("tags") or []) if isinstance(t, dict) and t.get("name")]
                tag_str = f" [{'、'.join(_esc(n) for n in tag_list[:3])}]" if tag_list else ""
                when_str = f" · {when[:10]}" if when else ""
                lines.append(f"{idx}. {icon} <b>{_fmt_wx_text(preview)}</b>{tag_str}{when_str} (<code>{fid}</code>)")
                buttons.append([Button.inline(
                    f"{idx}. {icon} {_short(preview, 22)}",
                    self._make_ui_token({"action": "fv_view", "fid": fid, "sid": sid}),
                )])

        if note:
            lines += ["", note]

        nav: list = []
        if cur_page > 0:
            nav.append(Button.inline("⬅️ 上一页", self._make_ui_token({"action": "fv_list", "sid": sid, "page": cur_page - 1})))
        if next_cursor:
            nav.append(Button.inline("下一页 ➡️", self._make_ui_token({"action": "fv_list", "sid": sid, "page": cur_page + 1})))
        if nav:
            buttons.append(nav)

        filter_row = [
            Button.inline("🏷 按标签", self._make_ui_token({"action": "fv_tags", "sid": sid})),
            Button.inline("📂 按类型", self._make_ui_token({"action": "fv_types", "sid": sid})),
            Button.inline("🔄 刷新", self._make_ui_token({"action": "fv_list", "sid": sid, "page": cur_page})),
        ]
        buttons.append(filter_row)
        if tag_id is not None or fav_type:
            buttons.append([Button.inline("📋 显示全部收藏", self._make_ui_token({"action": "fv_all"}))])
        return "\n".join(lines), buttons

    async def _render_fav_detail(self, fid: int, *, sid: str = "", note: str = "") -> tuple[str, list]:
        fav = await self.wx.favorite(fid)
        icon, tlabel = _fav_type_meta(fav.get("type"))
        lines = [f"{icon} <b>{tlabel}收藏</b> · ID <code>{fid}</code>"]

        title = str(fav.get("title") or "").strip()
        desc = str(fav.get("description") or "").strip()
        link = fav.get("link") if isinstance(fav.get("link"), dict) else None
        loc = fav.get("location") if isinstance(fav.get("location"), dict) else None
        chat_hist = fav.get("chatHistory") if isinstance(fav.get("chatHistory"), list) else None
        note_info = extract_fav_note_info(fav) if fav.get("type") == "note" else None
        data_items = note_info["visible_data_items"] if note_info is not None else [
            d for d in (fav.get("dataItems") or []) if isinstance(d, dict)
        ]

        if title:
            lines += ["", f"<b>{_fmt_wx_text(_short(title, 200))}</b>"]
        body_text = desc if (desc and desc != title) else (note_info["note_text"] if note_info else "")
        if body_text and body_text != title:
            clipped = body_text if len(body_text) <= 1200 else body_text[:1200] + "…"
            lines += ["", _fmt_wx_text(clipped)]
            if note_info and note_info["abstract_truncated"]:
                lines.append("<i>注：微信接口仅返回前 800 字摘要，完整内容请在微信客户端查看。</i>")

        meta: list[str] = []
        if src := await self._resolve_fav_source(fav.get("source")):
            meta.append(f"来源：{_esc(src)}")
        if created := _fmt_fav_time(fav.get("createdAt")):
            meta.append(f"收藏时间：{created}")
        elif updated := _fmt_fav_time(fav.get("updatedAt")):
            meta.append(f"更新时间：{updated}")
        tag_names = [
            str(t.get("name") or f"#{t.get('id')}")
            for t in (fav.get("tags") or []) if isinstance(t, dict) and (t.get("name") or t.get("id") is not None)
        ]
        if tag_names:
            meta.append(f"标签：{'、'.join(_esc(n) for n in tag_names)}")
        if meta:
            lines += [""] + meta

        link_url = ""
        if link:
            raw_url = str(link.get("url") or "").strip()
            if raw_url.startswith(("http://", "https://")):
                link_url = raw_url
                lines.append(f"链接：<code>{_esc(_short(link_url, 160))}</code>")
            ltitle = str(link.get("title") or "").strip()
            ldesc = str(link.get("description") or "").strip()
            if ltitle and ltitle != title:
                lines.append(f"网页标题：{_fmt_wx_text(_short(ltitle, 120))}")
            if ldesc and ldesc not in (desc, ltitle, title):
                lines.append(f"网页摘要：{_fmt_wx_text(_short(ldesc, 240))}")

        if loc:
            poi = str(loc.get("poiName") or "").strip()
            addr = str(loc.get("label") or "").strip()
            lat, lng = loc.get("latitude"), loc.get("longitude")
            loc_parts = [p for p in (poi, addr) if p]
            if loc_parts:
                lines += ["", f"📍 {' — '.join(_esc(p) for p in loc_parts)}"]
            if lat is not None and lng is not None:
                lines.append(f"坐标：<code>{lat:.6f}, {lng:.6f}</code>")

        if chat_hist:
            lines += ["", f"<b>📜 聊天记录（共 {len(chat_hist)} 条）</b>"]
            for m in chat_hist[:12]:
                if not isinstance(m, dict):
                    continue
                who = str(m.get("senderName") or "").strip()
                when = str(m.get("time") or "").strip() or _fmt_fav_time(m.get("sentAt"))
                micon, mlabel = _fav_type_meta(m.get("type"))
                mdesc = str(m.get("description") or "").strip() or f"[{mlabel}]"
                prefix = f"<b>{_esc(who)}</b>" if who else ""
                if when:
                    prefix = f"{prefix} ({_esc(when)})" if prefix else f"({_esc(when)})"
                lines.append(f"• {prefix + '：' if prefix else ''}{micon} {_fmt_wx_text(_short(mdesc, 90))}")
            if len(chat_hist) > 12:
                lines.append(f"（仅展示前 12 条，共 {len(chat_hist)} 条）")

        if data_items and not chat_hist:
            non_text = any(d.get("type") not in ("text", None) for d in data_items)
            lines += ["", f"<b>📎 附件 / 条目（{len(data_items)} 项）</b>"]
            for d in data_items[:10]:
                dicon, dlabel = _fav_type_meta(d.get("type"))
                dname = str(d.get("title") or d.get("description") or dlabel).strip()
                fmt = str(d.get("format") or "").strip()
                sz = _fmt_bytes(d.get("size")) if d.get("size") is not None else ""
                tail = " · ".join(x for x in (fmt.upper() if fmt else "", sz) if x)
                lines.append(f"• {dicon} {_fmt_wx_text(_short(dname, 60))}" + (f"（{_esc(tail)}）" if tail else ""))
            if len(data_items) > 10:
                lines.append(f"（共 {len(data_items)} 项）")
            if non_text:
                lines.append("<i>注：收藏附件内容仅展示元数据，暂不支持直接下载原文件。</i>")

        if fav.get("status") == "pending":
            lines += ["", "⏳ 该收藏的详细内容仍在从微信同步，稍后点「🔄 刷新」再看。"]
        if note:
            lines += ["", note]

        buttons: list = []
        if web_url := self._favorites_web_url(fav_id=fid):
            buttons.append([Button.url("⭐ 在 Mini App 查看详情", web_url)])
        if link_url:
            buttons.append([Button.url("🔗 打开链接", link_url)])
        buttons.append([
            Button.inline("🏷 编辑标签", self._make_ui_token({"action": "fv_item_tags", "fid": fid, "sid": sid})),
            Button.inline("🔄 刷新", self._make_ui_token({"action": "fv_view", "fid": fid, "sid": sid})),
        ])
        bottom = [Button.inline("🗑 删除收藏", self._make_ui_token({"action": "fv_del_ask", "fid": fid, "sid": sid}))]
        if sid:
            bottom.append(Button.inline("⬅️ 返回列表", self._make_ui_token({"action": "fv_list", "sid": sid})))
        else:
            bottom.append(Button.inline("📋 收藏列表", self._make_ui_token({"action": "fv_all"})))
        buttons.append(bottom)
        return "\n".join(lines), buttons

    async def _render_fav_tags_view(self, *, sid: str = "", page: int = 0, note: str = "") -> tuple[str, list]:
        tags = await self.wx.favorite_tags()
        if not tags:
            lines = ["🏷 <b>微信收藏标签</b>", "", "当前还没有任何收藏标签。"]
            if note:
                lines += ["", note]
            lines += ["", "💡 发送 <code>/fav tag add 收藏ID 标签名</code> 可创建并添加收藏标签。"]
            back = (
                Button.inline("⬅️ 返回列表", self._make_ui_token({"action": "fv_list", "sid": sid}))
                if sid else Button.inline("📋 查看收藏", self._make_ui_token({"action": "fv_all"}))
            )
            empty_btns: list = []
            if web_url := self._favorites_web_url():
                empty_btns.append([Button.url("⭐ 在 Mini App 浏览收藏夹", web_url)])
            empty_btns.append([back])
            return "\n".join(lines), empty_btns

        pages = max(1, (len(tags) + FAV_TAG_PAGE_SIZE - 1) // FAV_TAG_PAGE_SIZE)
        page = max(0, min(page, pages - 1))
        chunk = tags[page * FAV_TAG_PAGE_SIZE:(page + 1) * FAV_TAG_PAGE_SIZE]

        lines = [f"🏷 <b>微信收藏标签</b>（共 {len(tags)} 个）", ""]
        buttons: list = []
        if web_url := self._favorites_web_url():
            buttons.append([Button.url("🏷 在 Mini App 管理收藏", web_url)])
        row: list = []
        for tg in chunk:
            tid = int(tg.get("id") or 0)
            tname = str(tg.get("name") or f"#{tid}")
            cnt = int(tg.get("itemCount") or 0)
            lines.append(f"• <b>{_esc(tname)}</b>（{cnt} 条）— ID <code>{tid}</code>")
            row.append(Button.inline(
                f"🏷 {_short(tname, 12)} ({cnt})",
                self._make_ui_token({"action": "fv_by_tag", "tid": tid, "tname": tname}),
            ))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)

        if pages > 1:
            nav = []
            if page > 0:
                nav.append(Button.inline("⬅️ 上一页", self._make_ui_token({"action": "fv_tags", "sid": sid, "page": page - 1})))
            nav.append(Button.inline(f"{page + 1}/{pages}", self._make_ui_token({"action": "fv_tags", "sid": sid, "page": page})))
            if page + 1 < pages:
                nav.append(Button.inline("下一页 ➡️", self._make_ui_token({"action": "fv_tags", "sid": sid, "page": page + 1})))
            buttons.append(nav)

        if note:
            lines += ["", note]
        lines += [
            "",
            "点下方标签筛选对应收藏。",
            "💡 管理标签：<code>/fav tag rename ID或旧名 新名</code> · <code>/fav tag del ID或标签名</code>",
        ]
        back = (
            Button.inline("⬅️ 返回列表", self._make_ui_token({"action": "fv_list", "sid": sid}))
            if sid else Button.inline("📋 全部收藏", self._make_ui_token({"action": "fv_all"}))
        )
        buttons.append([back])
        return "\n".join(lines), buttons

    def _render_fav_types_view(self, *, sid: str = "") -> tuple[str, list]:
        lines = ["📂 <b>按类型筛选收藏</b>", "", "选择要查看的收藏类型："]
        buttons: list = []
        row: list = []
        for ftype in FILTERABLE_FAV_TYPES:
            icon, tlabel = _fav_type_meta(ftype)
            row.append(Button.inline(f"{icon} {tlabel}", self._make_ui_token({"action": "fv_by_type", "ftype": ftype})))
            if len(row) == 3:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        back = (
            Button.inline("⬅️ 返回列表", self._make_ui_token({"action": "fv_list", "sid": sid}))
            if sid else Button.inline("📋 全部收藏", self._make_ui_token({"action": "fv_all"}))
        )
        buttons.append([back])
        return "\n".join(lines), buttons

    def _render_fav_tag_picker(self, pid: str, *, note: str = "") -> tuple[str, list | None]:
        st = self._fav_tag_picks.get(pid)
        if not st:
            return "编辑界面已过期，请重新打开收藏详情。", None
        fid = int(st["fid"])
        sid = str(st.get("sid") or "")
        all_tags: list[dict] = st["tags"]
        selected: set[int] = st["selected"]
        title = str(st.get("title") or f"#{fid}")

        def tok(action: str, **kw) -> bytes:
            return self._make_ui_token({"action": action, "pid": pid, **kw})

        back_btn = Button.inline("↩️ 返回详情", self._make_ui_token({"action": "fv_view", "fid": fid, "sid": sid}))
        if not all_tags:
            lines = [
                f"🏷 <b>编辑收藏标签</b> · {_esc(_short(title, 30))}",
                "",
                "当前还没有任何已保存的收藏标签。",
                f"💡 发送 <code>/fav tag add {fid} 新标签名</code> 可直接创建并添加标签。",
            ]
            if note:
                lines += ["", note]
            return "\n".join(lines), [[back_btn]]

        sel_names = [str(t.get("name") or f"#{t.get('id')}") for t in all_tags if int(t["id"]) in selected]
        lines = [f"🏷 <b>编辑收藏标签</b> · {_esc(_short(title, 30))}", ""]
        if sel_names:
            lines.append(f"已选（{len(sel_names)}）：{_esc('、'.join(sel_names))}")
        else:
            lines.append("已选：无")
        if note:
            lines += ["", note]
        lines += ["", f"点按切换标签后点「💾 保存标签」；如需新建标签可发 <code>/fav tag add {fid} 新标签名</code>。"]

        pages = max(1, (len(all_tags) + FAV_TAG_PAGE_SIZE - 1) // FAV_TAG_PAGE_SIZE)
        page = max(0, min(int(st.get("page") or 0), pages - 1))
        st["page"] = page
        chunk = all_tags[page * FAV_TAG_PAGE_SIZE:(page + 1) * FAV_TAG_PAGE_SIZE]

        buttons: list = []
        row: list = []
        for tg in chunk:
            tid = int(tg["id"])
            tname = str(tg.get("name") or f"#{tid}")
            mark = "✅" if tid in selected else "⬜"
            row.append(Button.inline(f"{mark} {_short(tname, 14)}", tok("fv_tp_toggle", tid=tid)))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        if pages > 1:
            nav = []
            if page > 0:
                nav.append(Button.inline("⬅️ 上一页", tok("fv_tp_page", page=page - 1)))
            nav.append(Button.inline(f"{page + 1}/{pages}", tok("fv_tp_page", page=page)))
            if page + 1 < pages:
                nav.append(Button.inline("下一页 ➡️", tok("fv_tp_page", page=page + 1)))
            buttons.append(nav)
        buttons.append([Button.inline("💾 保存标签", tok("fv_tp_save")), back_btn])
        return "\n".join(lines), buttons

    async def _search_favorites(self, keyword: str) -> tuple[str, list]:
        kw = keyword.strip().lower()
        data = await self.wx.favorites(limit=200)
        items = data.get("items") or []
        hits: list[dict] = []
        for it in items:
            tags_txt = " ".join(str(t.get("name") or "") for t in (it.get("tags") or []) if isinstance(t, dict))
            _, tlabel = _fav_type_meta(it.get("type"))
            hay = " ".join((
                str(it.get("title") or ""),
                str(it.get("description") or ""),
                tags_txt,
                tlabel,
                str(it.get("id") or ""),
            )).lower()
            if kw in hay:
                hits.append(it)
        if not hits:
            return (
                f"没有在最近 {len(items)} 条收藏中找到匹配「<b>{_esc(keyword)}</b>」的内容。",
                [[Button.inline("📋 查看全部收藏", self._make_ui_token({"action": "fv_all"}))]],
            )
        lines = [f"🔎 <b>搜索收藏「{_esc(keyword)}」</b>（找到 {len(hits)} 条）", ""]
        buttons: list = []
        for idx, it in enumerate(hits[:10], 1):
            fid = int(it.get("id") or 0)
            icon, _ = _fav_type_meta(it.get("type"))
            preview = _short(_fav_preview_title(it), 36)
            when = _fmt_fav_time(it.get("updatedAt") or it.get("createdAt"))
            when_str = f" · {when[:10]}" if when else ""
            lines.append(f"{idx}. {icon} <b>{_fmt_wx_text(preview)}</b>{when_str} (<code>{fid}</code>)")
            buttons.append([Button.inline(
                f"{idx}. {icon} {_short(preview, 22)}",
                self._make_ui_token({"action": "fv_view", "fid": fid, "sid": ""}),
            )])
        if len(hits) > 10:
            lines.append(f"\n（仅显示前 10 条，共匹配 {len(hits)} 条）")
        buttons.append([Button.inline("📋 查看全部收藏", self._make_ui_token({"action": "fv_all"}))])
        return "\n".join(lines), buttons

    # --- /fav private command -----------------------------------------------------
    async def cmd_favorites(self, event, arg: str = "") -> None:
        """Private `/fav [关键词 | 类型 | 收藏ID | tags | tag ... | del <ID>]` command."""
        raw = (arg or "").strip()
        try:
            if not raw:
                if (wa := getattr(self, "web_app", None)) is not None:
                    await event.reply(
                        _FAV_OPEN_PROMPT,
                        parse_mode="html",
                        buttons=[[Button.url("收藏夹", wa.favorites_link())]],
                        link_preview=False,
                    )
                    return
                sid = self._new_fav_session()
                text, buttons = await self._render_fav_list(sid)
                await event.reply(text, parse_mode="html", buttons=buttons, link_preview=False)
                return

            if raw.isdigit():
                text, buttons = await self._render_fav_detail(int(raw))
                await event.reply(text, parse_mode="html", buttons=buttons, link_preview=False)
                return

            sub, rest = _split_first_token(raw)
            sub_l = sub.lower()

            if sub_l in ("help", "?", "帮助"):
                await event.reply(
                    "⭐ <b>微信收藏夹使用说明</b>\n\n"
                    "• <code>/fav</code> — 分页浏览最近收藏，支持按标签/类型筛选\n"
                    "• <code>/fav note 笔记内容</code> — 新建一条微信原生笔记（支持多行，最多 10 万字）\n"
                    "• <code>/fav edit 收藏ID 新的笔记正文</code> — 替换一条无标题纯文本微信笔记的正文\n"
                    "• <code>/fav add 文字内容</code> — 新建一条纯文本收藏（最大 512 KiB）\n"
                    "• 在桥接聊天中回复消息并发送 <code>/fav</code> — 收藏该条消息（文本/链接/位置/图片/视频）\n"
                    "• <code>/fav 关键词</code> — 在最近 200 条收藏中按标题/正文/标签搜索\n"
                    "• <code>/fav 链接</code> / <code>/fav 笔记</code> / <code>/fav 文件</code> — 按类型筛选\n"
                    "• <code>/fav 1024</code> — 按收藏 ID 查看详情\n"
                    "• <code>/fav tags</code> — 查看全部收藏标签\n"
                    "• <code>/fav tag add 收藏ID 标签名</code> — 给收藏打标签（不存在自动新建）\n"
                    "• <code>/fav tag rm 收藏ID 标签名或ID</code> — 移除收藏上的标签\n"
                    "• <code>/fav tag rename 原名或ID 新名</code> — 重命名收藏标签\n"
                    "• <code>/fav tag del 标签名或ID</code> — 删除收藏标签\n"
                    "• <code>/fav del 收藏ID</code> — 删除收藏条目",
                    parse_mode="html",
                )
                return

            if sub_l in ("note", "笔记") and rest:
                note_text, v_err = validate_fav_note_text(rest)
                if v_err:
                    await event.reply(f"⚠️ {v_err}", parse_mode="html")
                    return
                res = await self.wx.add_favorite(note_text=note_text)
                ok, msg_txt = _describe_fav_add(res, "新建收藏笔记")
                btns = None
                fid = res.get("id")
                if ok and fid is not None:
                    if url := self._favorites_web_url(fav_id=int(fid)):
                        btns = [[Button.url("⭐ 在收藏夹中查看", url)]]
                    else:
                        btns = [[Button.inline("📄 查看详情", self._make_ui_token({"action": "fv_view", "fid": int(fid), "sid": ""}))]]
                await event.reply(msg_txt, parse_mode="html", buttons=btns, link_preview=False)
                return

            if sub_l in ("edit", "修改", "编辑"):
                fid_s, new_raw = _split_first_token(rest)
                if not fid_s.isdigit() or not new_raw:
                    await event.reply(
                        "用法：<code>/fav edit 收藏ID 新的笔记正文</code>（支持多行；仅支持编辑无标题的纯文本微信笔记）",
                        parse_mode="html",
                    )
                    return
                note_text, v_err = validate_fav_note_text(new_raw)
                if v_err:
                    await event.reply(f"⚠️ {v_err}", parse_mode="html")
                    return
                fid = int(fid_s)
                res = await self.wx.edit_favorite_note(fid, note_text)
                ok, msg_txt = _describe_fav_note_edit(res, fid)
                btns = None
                outcome = str(res.get("outcome") or "").strip()
                copy_id = res.get("conflictCopyId")
                if outcome == "conflict_copy" and copy_id is not None:
                    cid = int(copy_id)
                    if url_copy := self._favorites_web_url(fav_id=cid):
                        row = [Button.url("📄 查看冲突副本", url_copy)]
                        if url_orig := self._favorites_web_url(fav_id=fid):
                            row.append(Button.url("📝 查看原笔记", url_orig))
                        btns = [row]
                    else:
                        btns = [[
                            Button.inline("📄 查看冲突副本", self._make_ui_token({"action": "fv_view", "fid": cid, "sid": ""})),
                            Button.inline("📝 查看原笔记", self._make_ui_token({"action": "fv_view", "fid": fid, "sid": ""})),
                        ]]
                elif ok:
                    if url := self._favorites_web_url(fav_id=fid):
                        btns = [[Button.url("⭐ 在收藏夹中查看", url)]]
                    else:
                        btns = [[Button.inline("📄 查看详情", self._make_ui_token({"action": "fv_view", "fid": fid, "sid": ""}))]]
                await event.reply(msg_txt, parse_mode="html", buttons=btns, link_preview=False)
                return

            if sub_l in ("add", "new", "新建", "添加"):
                add_text = rest.strip()
                if not add_text:
                    await event.reply("用法：<code>/fav add 文字内容</code>", parse_mode="html")
                    return
                if len(add_text.encode("utf-8")) > FAV_TEXT_MAX_BYTES:
                    await event.reply("⚠️ 收藏文本超过大小限制（最大 512 KiB）。", parse_mode="html")
                    return
                res = await self.wx.add_favorite(text=add_text)
                ok, msg_txt = _describe_fav_add(res, "新建文字收藏")
                btns = None
                fid = res.get("id")
                if ok and fid is not None:
                    if url := self._favorites_web_url(fav_id=int(fid)):
                        btns = [[Button.url("⭐ 在收藏夹中查看", url)]]
                    else:
                        btns = [[Button.inline("📄 查看详情", self._make_ui_token({"action": "fv_view", "fid": int(fid), "sid": ""}))]]
                await event.reply(msg_txt, parse_mode="html", buttons=btns, link_preview=False)
                return

            if sub_l in ("tags", "标签") and not rest:
                text, buttons = await self._render_fav_tags_view()
                await event.reply(text, parse_mode="html", buttons=buttons, link_preview=False)
                return

            if sub_l in ("tag", "tags", "标签"):
                await self._cmd_fav_tag(event, rest.strip())
                return

            if sub_l in ("del", "delete", "rm", "删除"):
                del_id = rest.strip()
                if not del_id.isdigit():
                    await event.reply("用法：<code>/fav del 收藏ID</code>", parse_mode="html")
                    return
                fid = int(del_id)
                fav = await self.wx.favorite(fid)
                preview = _short(_fav_preview_title(fav), 40)
                buttons = [[
                    Button.inline("⚠️ 确认删除", self._make_ui_token({"action": "fv_del", "fid": fid, "sid": ""})),
                    Button.inline("↩️ 取消", self._make_ui_token({"action": "cancel"})),
                ]]
                await event.reply(
                    f"确定要删除收藏「<b>{_fmt_wx_text(preview)}</b>」（ID：<code>{fid}</code>）吗？\n\n"
                    "删除后会同步从微信收藏夹移除，无法恢复。",
                    parse_mode="html", buttons=buttons,
                )
                return

            if not rest and sub_l in _TYPE_ALIASES:
                ftype = _TYPE_ALIASES[sub_l]
                sid = self._new_fav_session(fav_type=ftype)
                text, buttons = await self._render_fav_list(sid)
                await event.reply(text, parse_mode="html", buttons=buttons, link_preview=False)
                return

            # Fallback: search by keyword across recent favorites.
            text, buttons = await self._search_favorites(raw)
            await event.reply(text, parse_mode="html", buttons=buttons, link_preview=False)
        except WeChatError as e:
            await event.reply(f"⚠️ 收藏夹操作失败：{_esc(_fav_api_error(e))}", parse_mode="html")

    async def cmd_chat_fav(
        self, chat_id: int, reply_to: int | None, msg, thread_id: str, arg: str = "", *, tg_side: str = "user",
    ) -> None:
        """`/fav` inside a bridged chat: reply to a message to save it, or `/fav add <text>` to add a text note."""
        cmd_msg_id = getattr(msg, "id", None)

        async def say(text: str, buttons=None) -> None:
            await self.bot.send_message(
                chat_id, text, parse_mode="html", buttons=buttons, reply_to=reply_to, link_preview=False,
            )

        async def say_done(text: str, buttons=None) -> None:
            delay = self._cmd_notice_ttl * 2 if buttons else self._cmd_notice_ttl
            await self._reply_and_cleanup_cmd(
                chat_id, thread_id, cmd_msg_id, text,
                parse_mode="html", buttons=buttons, link_preview=False,
                delay=delay, label="/fav reply",
            )

        if not self.wx_ready:
            await say("🔐 微信尚未登录，登录后再添加到微信收藏。")
            return
        raw = (arg or "").strip()
        reply_id = _reply_target(msg)
        try:
            if raw:
                sub, rest = _split_first_token(raw)
                sub_l = sub.lower()
                if sub_l in ("note", "笔记"):
                    if not rest:
                        await say("用法：<code>/fav note 笔记内容</code>")
                        return
                    note_text, v_err = validate_fav_note_text(rest)
                    if v_err:
                        await say(f"⚠️ {v_err}")
                        return
                    res = await self.wx.add_favorite(note_text=note_text)
                    ok, msg_txt = _describe_fav_add(res, "新建收藏笔记")
                    fid = res.get("id")
                    btns = None
                    if ok and fid is not None and (url := self._favorites_web_url(fav_id=int(fid))):
                        btns = [[Button.url("⭐ 在收藏夹中查看", url)]]
                    if ok and str(res.get("outcome") or "").strip() == "applied":
                        await say_done(msg_txt, btns)
                    else:
                        await say(msg_txt, btns)
                    return
                if sub_l in ("add", "new", "新建", "添加"):
                    text_to_save = rest.strip()
                    if not text_to_save:
                        await say("用法：<code>/fav add 文字内容</code>")
                        return
                    if len(text_to_save.encode("utf-8")) > FAV_TEXT_MAX_BYTES:
                        await say("⚠️ 收藏文本超过大小限制（最大 512 KiB）。")
                        return
                    res = await self.wx.add_favorite(text=text_to_save)
                    ok, msg_txt = _describe_fav_add(res, "新建文字收藏")
                    fid = res.get("id")
                    btns = None
                    if ok and fid is not None and (url := self._favorites_web_url(fav_id=int(fid))):
                        btns = [[Button.url("⭐ 在收藏夹中查看", url)]]
                    if ok and str(res.get("outcome") or "").strip() == "applied":
                        await say_done(msg_txt, btns)
                    else:
                        await say(msg_txt, btns)
                    return

            if not reply_id:
                await say(
                    "请回复一条消息（文本、链接、位置、图片或视频）并发送 <code>/fav</code> 将其加入微信收藏，"
                    "或发送 <code>/fav note 笔记内容</code> / <code>/fav add 文字内容</code> 新建收藏。",
                )
                return

            wx_msg_id = await self._resolve_replied_wx_msg_id(chat_id, reply_id, thread_id, tg_side)
            if not wx_msg_id:
                await say("找不到这条消息对应的微信记录，无法添加到微信收藏。")
                return
            res = await self.wx.add_favorite(message_id=wx_msg_id)
            ok, msg_txt = _describe_fav_add(res, "收藏该消息")
            fid = res.get("id")
            btns = None
            if ok and fid is not None and (url := self._favorites_web_url(fav_id=int(fid))):
                btns = [[Button.url("⭐ 在收藏夹中查看", url)]]
            if ok and str(res.get("outcome") or "").strip() == "applied":
                await say_done(msg_txt, btns)
            else:
                await say(msg_txt, btns)
        except WeChatError as e:
            await say(f"⚠️ 添加到微信收藏失败：{_esc(_fav_api_error(e))}")

    async def _cmd_fav_tag(self, event, rest: str) -> None:
        if not rest:
            text, buttons = await self._render_fav_tags_view()
            await event.reply(text, parse_mode="html", buttons=buttons, link_preview=False)
            return
        op, _, tail = rest.partition(" ")
        op_l = op.lower()
        tail = tail.strip()

        if op_l in ("add", "新建", "添加"):
            fid_s, _, tag_raw = tail.partition(" ")
            tag_raw = tag_raw.strip()
            if not fid_s.isdigit() or not tag_raw:
                await event.reply("用法：<code>/fav tag add 收藏ID 标签名</code>", parse_mode="html")
                return
            tag_name, err = validate_fav_tag_name(tag_raw)
            if err:
                await event.reply(f"⚠️ {err}", parse_mode="html")
                return
            fid = int(fid_s)
            res = await self.wx.update_favorite_tags(fid, add_tags=[tag_name])
            edits = res.get("tags") or []
            if edits and all(e.get("outcome") == "unconfirmed" for e in edits if isinstance(e, dict)):
                await event.reply(
                    f"⏳ 已向微信提交为收藏 <code>{fid}</code> 添加标签「<b>{_esc(tag_name)}</b>」，下次同步后生效。",
                    parse_mode="html",
                )
            else:
                await event.reply(
                    f"✅ 已为收藏 <code>{fid}</code> 添加标签「<b>{_esc(tag_name)}</b>」。",
                    parse_mode="html",
                )
            return

        if op_l in ("rm", "remove", "移除"):
            fid_s, _, tag_raw = tail.partition(" ")
            tag_raw = tag_raw.strip()
            if not fid_s.isdigit() or not tag_raw:
                await event.reply("用法：<code>/fav tag rm 收藏ID 标签名或ID</code>", parse_mode="html")
                return
            fid = int(fid_s)
            ref: int | str = int(tag_raw) if tag_raw.isdigit() else tag_raw
            await self.wx.update_favorite_tags(fid, remove_tags=[ref])
            await event.reply(
                f"✅ 已从收藏 <code>{fid}</code> 移除标签「<b>{_esc(tag_raw)}</b>」。",
                parse_mode="html",
            )
            return

        if op_l in ("rename", "ren", "mv", "重命名", "改名"):
            target, new_raw = _parse_pipe_or_space_pair(tail)
            if not target or not new_raw:
                await event.reply(
                    "用法：<code>/fav tag rename 原标签名或ID 新标签名</code>（含空格可用 <code>|</code> 分隔）",
                    parse_mode="html",
                )
                return
            new_name, err = validate_fav_tag_name(new_raw)
            if err:
                await event.reply(f"⚠️ {err}", parse_mode="html")
                return
            tags = await self.wx.favorite_tags()
            hit = _match_fav_tag(tags, target)
            if hit is None:
                await event.reply(f"⚠️ 找不到收藏标签「{_esc(target)}」，请先发送 <code>/fav tags</code> 查看。", parse_mode="html")
                return
            tid = int(hit["id"])
            old_name = str(hit.get("name") or target)
            if new_name == old_name:
                await event.reply(f"ℹ️ 收藏标签名称没有变化，仍为「<b>{_esc(old_name)}</b>」。", parse_mode="html")
                return
            res = await self.wx.rename_favorite_tag(tid, new_name)
            _, msg = _describe_fav_change(res, f"将收藏标签「{_esc(old_name)}」重命名为「{_esc(new_name)}」")
            await event.reply(msg, parse_mode="html")
            return

        if op_l in ("del", "delete", "删除"):
            if not tail:
                await event.reply("用法：<code>/fav tag del 标签名或ID</code>", parse_mode="html")
                return
            tags = await self.wx.favorite_tags()
            hit = _match_fav_tag(tags, tail)
            if hit is None:
                await event.reply(f"⚠️ 找不到收藏标签「{_esc(tail)}」，请先发送 <code>/fav tags</code> 查看。", parse_mode="html")
                return
            tid = int(hit["id"])
            tname = str(hit.get("name") or tail)
            cnt = int(hit.get("itemCount") or 0)
            buttons = [[
                Button.inline("⚠️ 确认删除", self._make_ui_token({"action": "fv_tag_del", "tid": tid, "tname": tname})),
                Button.inline("↩️ 取消", self._make_ui_token({"action": "cancel"})),
            ]]
            await event.reply(
                f"确定要删除收藏标签「<b>{_esc(tname)}</b>」（当前关联 {cnt} 条收藏）吗？\n\n"
                "删除后会从所有收藏条目上移除该标签，不会删除收藏内容本身。",
                parse_mode="html", buttons=buttons,
            )
            return

        # Otherwise treat `rest` as a tag name/ID filter!
        tags = await self.wx.favorite_tags()
        hit = _match_fav_tag(tags, rest)
        if hit is None:
            await event.reply(f"⚠️ 找不到收藏标签「{_esc(rest)}」，发送 <code>/fav tags</code> 查看全部标签。", parse_mode="html")
            return
        sid = self._new_fav_session(tag=int(hit["id"]), tag_name=str(hit.get("name") or rest))
        text, buttons = await self._render_fav_list(sid)
        await event.reply(text, parse_mode="html", buttons=buttons, link_preview=False)

    # --- UI callbacks (`fv_*`) ----------------------------------------------------
    async def on_favorite_ui(self, event, payload: dict) -> None:
        if not self.wx_ready:
            await event.answer("微信还没有登录，请先 /wxlogin", alert=True)
            return
        action = str(payload.get("action") or "")
        handler = {
            "fv_all": self._ui_fv_all,
            "fv_list": self._ui_fv_list,
            "fv_view": self._ui_fv_view,
            "fv_tags": self._ui_fv_tags,
            "fv_by_tag": self._ui_fv_by_tag,
            "fv_types": self._ui_fv_types,
            "fv_by_type": self._ui_fv_by_type,
            "fv_item_tags": self._ui_fv_item_tags,
            "fv_tp_toggle": self._ui_fv_tp_toggle,
            "fv_tp_page": self._ui_fv_tp_page,
            "fv_tp_save": self._ui_fv_tp_save,
            "fv_del_ask": self._ui_fv_del_ask,
            "fv_del": self._ui_fv_del,
            "fv_tag_del": self._ui_fv_tag_del,
        }.get(action)
        if handler is None:
            await event.answer()
            return
        try:
            await handler(event, payload)
        except WeChatError as e:
            await self._edit_ui_msg(event, f"⚠️ 收藏夹操作失败：{_esc(_fav_api_error(e))}")
            await event.answer("操作失败")
        except Exception as e:
            log.exception("Favorite action %s failed", action)
            await self._edit_ui_msg(event, f"⚠️ 收藏夹操作失败：{_esc(type(e).__name__)}")
            await event.answer("操作失败")

    async def _ui_fv_all(self, event, _p: dict) -> None:
        await event.answer()
        sid = self._new_fav_session()
        text, buttons = await self._render_fav_list(sid)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_fv_list(self, event, p: dict) -> None:
        await event.answer()
        sid = str(p.get("sid") or "")
        page = p.get("page")
        text, buttons = await self._render_fav_list(sid, page=int(page) if page is not None else None)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_fv_view(self, event, p: dict) -> None:
        await event.answer()
        text, buttons = await self._render_fav_detail(int(p["fid"]), sid=str(p.get("sid") or ""))
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_fv_tags(self, event, p: dict) -> None:
        await event.answer()
        text, buttons = await self._render_fav_tags_view(sid=str(p.get("sid") or ""), page=int(p.get("page") or 0))
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_fv_by_tag(self, event, p: dict) -> None:
        await event.answer()
        sid = self._new_fav_session(tag=int(p["tid"]), tag_name=str(p.get("tname") or ""))
        text, buttons = await self._render_fav_list(sid)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_fv_types(self, event, p: dict) -> None:
        await event.answer()
        text, buttons = self._render_fav_types_view(sid=str(p.get("sid") or ""))
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_fv_by_type(self, event, p: dict) -> None:
        await event.answer()
        sid = self._new_fav_session(fav_type=str(p.get("ftype") or "") or None)
        text, buttons = await self._render_fav_list(sid)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_fv_item_tags(self, event, p: dict) -> None:
        await event.answer()
        fid = int(p["fid"])
        sid = str(p.get("sid") or "")
        fav = await self.wx.favorite(fid)
        all_tags = await self.wx.favorite_tags()
        current: set[int] = set()
        for tg in fav.get("tags") or []:
            if isinstance(tg, dict) and tg.get("id") is not None:
                try:
                    current.add(int(tg["id"]))
                except (TypeError, ValueError):
                    pass
        pid = self._new_fav_tag_pick({
            "fid": fid,
            "sid": sid,
            "title": _fav_preview_title(fav),
            "tags": all_tags,
            "selected": set(current),
            "initial": set(current),
            "page": 0,
        })
        text, buttons = self._render_fav_tag_picker(pid)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_fv_tp_toggle(self, event, p: dict) -> None:
        await event.answer()
        pid = str(p.get("pid") or "")
        st = self._fav_tag_picks.get(pid)
        if not st:
            await self._edit_ui_msg(event, "编辑界面已过期，请重新打开收藏详情。")
            return
        tid = int(p["tid"])
        sel: set[int] = st["selected"]
        if tid in sel:
            sel.discard(tid)
        else:
            sel.add(tid)
        text, buttons = self._render_fav_tag_picker(pid)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_fv_tp_page(self, event, p: dict) -> None:
        await event.answer()
        pid = str(p.get("pid") or "")
        st = self._fav_tag_picks.get(pid)
        if not st:
            await self._edit_ui_msg(event, "编辑界面已过期，请重新打开收藏详情。")
            return
        st["page"] = int(p.get("page") or 0)
        text, buttons = self._render_fav_tag_picker(pid)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_fv_tp_save(self, event, p: dict) -> None:
        pid = str(p.get("pid") or "")
        st = self._fav_tag_picks.get(pid)
        if not st:
            await event.answer("按钮已过期", alert=True)
            await self._edit_ui_msg(event, "编辑界面已过期，请重新打开收藏详情。")
            return
        fid = int(st["fid"])
        sid = str(st.get("sid") or "")
        add_ids = sorted(st["selected"] - st["initial"])
        remove_ids = sorted(st["initial"] - st["selected"])
        if not add_ids and not remove_ids:
            self._fav_tag_picks.pop(pid, None)
            await event.answer("标签没有变化")
            text, buttons = await self._render_fav_detail(fid, sid=sid, note="ℹ️ 收藏标签没有变化。")
            await self._edit_ui_msg(event, text, buttons)
            return

        await event.answer("正在保存标签…")
        res = await self.wx.update_favorite_tags(fid, add_tags=add_ids or None, remove_tags=remove_ids or None)
        self._fav_tag_picks.pop(pid, None)
        edits = res.get("tags") or []
        unconfirmed = any(isinstance(e, dict) and e.get("outcome") == "unconfirmed" for e in edits)
        note = "⏳ 标签修改已提交，下次同步后更新。" if unconfirmed else "✅ 已更新收藏标签。"
        text, buttons = await self._render_fav_detail(fid, sid=sid, note=note)
        await self._edit_ui_msg(event, text, buttons)

    async def _ui_fv_del_ask(self, event, p: dict) -> None:
        await event.answer()
        fid = int(p["fid"])
        sid = str(p.get("sid") or "")
        buttons = [[
            Button.inline("⚠️ 确认删除", self._make_ui_token({"action": "fv_del", "fid": fid, "sid": sid})),
            Button.inline("↩️ 返回详情", self._make_ui_token({"action": "fv_view", "fid": fid, "sid": sid})),
        ]]
        await self._edit_ui_msg(
            event,
            f"确定要删除收藏 <code>{fid}</code> 吗？\n\n删除后会同步从微信收藏夹移除，无法恢复。",
            buttons,
        )

    async def _ui_fv_del(self, event, p: dict) -> None:
        fid = int(p["fid"])
        sid = str(p.get("sid") or "")
        await event.answer("正在删除…")
        res = await self.wx.delete_favorite(fid)
        ok, msg = _describe_fav_change(res, f"删除收藏 <code>{fid}</code>")
        if ok and sid:
            text, buttons = await self._render_fav_list(sid, note=msg)
            await self._edit_ui_msg(event, text, buttons)
            return
        buttons = [[Button.inline("📋 收藏列表", self._make_ui_token({"action": "fv_all"}))]]
        await self._edit_ui_msg(event, msg, buttons)

    async def _ui_fv_tag_del(self, event, p: dict) -> None:
        tid = int(p["tid"])
        tname = str(p.get("tname") or f"#{tid}")
        await event.answer("正在删除…")
        res = await self.wx.delete_favorite_tag(tid)
        _, msg = _describe_fav_change(res, f"删除收藏标签「{_esc(tname)}」")
        buttons = [[Button.inline("🏷 查看收藏标签", self._make_ui_token({"action": "fv_tags", "sid": ""}))]]
        await self._edit_ui_msg(event, msg, buttons)
