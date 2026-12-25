"""Message formatting, help texts, bot command menus, media helpers, and @mention matching."""
from __future__ import annotations

import array
import asyncio
from dataclasses import dataclass, field
import html
import io
import logging
import math
import os
import re
import sys
import time
import wave
import xml.etree.ElementTree as ET

from telethon import Button, errors, types, utils

from . import cards, stickers, tghtml
from .emojis import replace_wx_emojis, replace_wx_emojis_with_spans, unicode_to_wx_emojis
from .regions import localize_region_text
from .wechat import (
    APP,
    APP_BIG_XML,
    APP_CHANNELS,
    APP_CHANNELS_CARD,
    APP_FILE,
    APP_FILE_TYPES,
    APP_FILE_VARIANT,
    APP_FORWARDED,
    APP_GROUP_NOTE,
    APP_PAT,
    APP_QUOTE,
    APP_SHARED_STICKER,
    CALL_RECORD,
    CONTACT_CARD_TYPES,
    IMAGE,
    LOCATION,
    SHORT_VIDEO,
    STICKER,
    SYSTEM_TYPES,
    TEXT,
    VIDEO,
    VOICE,
    Media,
    is_pat_message,
    is_sticker_message,
)

log = logging.getLogger("bridge")

TG_TEXT_LIMIT = 4000
TG_CAPTION_LIMIT = 1000
DEAD_CHAT_ERRORS = (errors.ChatWriteForbiddenError, errors.ChatIdInvalidError, errors.PeerIdInvalidError,
                    errors.ChannelPrivateError, errors.ChatAdminRequiredError)


def _dead_chat(e: Exception) -> bool:
    # Telethon raises ValueError("Could not find the input entity ...") for chats it cannot reach.
    return isinstance(e, DEAD_CHAT_ERRORS) or (isinstance(e, ValueError) and "input entity" in str(e))


def _topic_gone(e: Exception) -> bool:
    """The forum topic we posted into was deleted (the forum itself is still there)."""
    # Telethon raises known errors as their own class (whose .message is generic), unknown ones as
    # a base class carrying Telegram's error string.
    return isinstance(e, getattr(errors, "TopicDeletedError", ())) or (
        isinstance(e, errors.RPCError) and getattr(e, "message", "") in ("TOPIC_DELETED", "TOPIC_ID_INVALID"))


def _msg_topic(msg) -> int | None:
    """Forum topic a message was posted in (id of the topic's first message); None = General / not a forum."""
    r = getattr(msg, "reply_to", None)
    if r is None or not getattr(r, "forum_topic", False):
        return None
    return getattr(r, "reply_to_top_id", None) or getattr(r, "reply_to_msg_id", None)


def _reply_target(msg) -> int | None:
    """The message this one really replies to. In forums every message "replies" to its topic's
    first message; that is only a topic marker, not a reply."""
    r = getattr(msg, "reply_to", None)
    rid = getattr(r, "reply_to_msg_id", None) if r is not None else None
    if not rid:
        return None
    if getattr(r, "forum_topic", False) and not getattr(r, "reply_to_top_id", None):
        return None
    return rid


def _reply_quote_info(msg) -> tuple[str | None, int | None]:
    """Return `(quote_text, quote_offset)` when a Telegram reply quotes a substring, else `(None, None)`."""
    if not _reply_target(msg):
        return None, None
    r = getattr(msg, "reply_to", None)
    if r is None:
        return None, None
    q_text = getattr(r, "quote_text", None)
    if not isinstance(q_text, str) or not q_text:
        return None, None
    raw_off = getattr(r, "quote_offset", None)
    q_off = int(raw_off) if isinstance(raw_off, int) and not isinstance(raw_off, bool) and raw_off >= 0 else None
    return q_text, q_off


def _is_official_account(thread: dict | str | None) -> bool:
    """True for WeChat official/service accounts (classification.category == 'business' or gh_* ID)."""
    if isinstance(thread, str):
        return thread.startswith("gh_")
    if not isinstance(thread, dict):
        return False
    cls = thread.get("classification") or {}
    if cls.get("category") == "business":
        return True
    return str(thread.get("id") or "").startswith("gh_")


def wav_voice_meta(data: bytes = b"", *, path: str | None = None, bars: int = 63) -> tuple[int, bytes] | None:
    """Extract (duration_seconds, 5-bit Telegram waveform) from a PCM WAV without third-party dependencies."""
    if path is None and not data:
        return None
    try:
        src = path if path is not None else io.BytesIO(data)
        with wave.open(src, "rb") as wf:
            nchannels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            nframes = wf.getnframes()
            if framerate <= 0 or nframes <= 0 or nchannels <= 0 or sampwidth not in (1, 2, 3, 4):
                return None
            duration = max(1, round(nframes / framerate))
            num_bars = max(16, min(int(bars), 100))
            peaks: list[int] = []
            frame_bytes = nchannels * sampwidth
            for i in range(num_bars):
                start = i * nframes // num_bars
                end = max(start + 1, (i + 1) * nframes // num_bars)
                wf.setpos(min(start, nframes - 1))
                raw = wf.readframes(min(end - start, 1024))
                if not raw:
                    peaks.append(0)
                    continue
                if sampwidth == 2:
                    usable = len(raw) - (len(raw) % 2)
                    arr = array.array("h")
                    arr.frombytes(raw[:usable])
                    if sys.byteorder != "little":
                        arr.byteswap()
                    peak = max(abs(min(arr)), abs(max(arr))) if arr else 0
                elif sampwidth == 1:
                    peak = max(abs(min(raw) - 128), abs(max(raw) - 128)) if raw else 0
                elif sampwidth == 4:
                    usable = len(raw) - (len(raw) % 4)
                    arr4 = array.array("i")
                    arr4.frombytes(raw[:usable])
                    if sys.byteorder != "little":
                        arr4.byteswap()
                    peak = max(abs(min(arr4)), abs(max(arr4))) if arr4 else 0
                else:
                    usable = len(raw) - (len(raw) % 3)
                    peak = max(
                        (abs(int.from_bytes(raw[j:j + 3], "little", signed=True)) for j in range(0, usable, 3)),
                        default=0,
                    )
                if len(raw) < frame_bytes:
                    peak = 0
                peaks.append(peak)
        top = max(peaks, default=0)
        if top <= 0:
            levels = bytes(num_bars)
        else:
            levels = bytes(min(31, max(0, round(31 * ((p / top) ** 0.7)))) for p in peaks)
        return duration, utils.encode_waveform(levels)
    except Exception:
        return None


async def wav_to_ogg(data: bytes = b"", *, path: str | None = None, timeout: float = 60.0) -> bytes | None:
    """Convert WeChat voice (WAV) to OGG/Opus so Telegram shows it as a voice note. Needs ffmpeg."""
    ffmpeg = stickers.find_ffmpeg()
    if not ffmpeg or (path is None and not data):
        return None
    inp = path if path is not None else "pipe:0"
    stdin_arg = asyncio.subprocess.DEVNULL if path is not None else asyncio.subprocess.PIPE
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-hide_banner", "-loglevel", "error", "-i", inp, "-c:a", "libopus", "-b:a", "32k",
        "-f", "ogg", "pipe:1", stdin=stdin_arg, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    try:
        out, _ = await asyncio.wait_for(
            proc.communicate(None if path is not None else data),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.communicate()
        except Exception:
            pass
        log.warning("wav_to_ogg timed out after %.1fs", timeout)
        return None
    except BaseException:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except Exception:
            pass
        raise
    return out if proc.returncode == 0 and out else None


HELP = (
    "<b>📖 微信 ↔ Telegram 使用指南</b>\n\n"
    "每个微信会话对应一个 Telegram 群：发消息即发送到微信，<b>回复</b>即微信引用回复。\n\n"
    "<b>私聊命令</b>\n"
    "• <code>/find</code> [关键词] — 搜索联系人/群（留空列最近会话，点按钮打开）\n"
    "• <code>/open</code> [关键词] — 为联系人/群建群并发起聊天\n"
    "• <code>/chats</code>（<code>/list</code>）[关键词] — 查看已连接的会话列表\n"
    "• <code>/link</code> [关键词] — 点选或搜索绑定现有 Telegram 群与微信会话\n"
    "• <code>/requests</code> — 查看待处理的微信好友请求，一键通过\n"
    "• <code>/transfers</code> [in | out] — 处理待收/待退的微信转账\n"
    "• <code>/fav</code>（<code>/favorites</code>）[关键词 | 类型 | tags] — 浏览与管理微信收藏夹\n"
    "• <code>/labels</code> [add | rename | del | refresh] — 管理微信联系人标签\n"
    "• <code>/add</code> 微信号 [验证消息] — 按微信号添加微信好友\n"
    "• <code>/newgroup</code> 关键词 关键词 [| 群名] — 勾选好友新建微信群\n"
    "• <code>/syncnames</code> — 从微信重新同步全部好友资料与备注\n"
    "• <code>/status</code> · <code>/wxlogin</code> · <code>/voip</code> — 运行状态 / 登录微信 / 原生 VoIP 小号\n"
    "• <code>/start</code> — 查看简介与当前连接概览\n\n"
    "<b>群内命令</b>（群内发 <code>/help</code> 也可查看）\n"
    "<blockquote expandable><b>资料与会话</b>\n"
    "• <code>/contact</code>（<code>/info</code>）— 好友资料、标签与朋友圈权限\n"
    "• <code>/remark</code> 新备注 — 修改好友或群私有备注（<code>-</code> 清除）\n"
    "• <code>/labels</code> — 编辑当前好友的微信标签（单聊）\n"
    "• <code>/wx</code> — 查看当前群对应的微信会话\n\n"
    "<b>互动与消息</b>\n"
    "• <code>/call</code> [成员] — 语音/视频通话或群通话（需配置通话页面）\n"
    "• <code>/members</code>（<code>/at</code>）[关键词] — 群成员列表，点按复制 <code>@名字</code>\n"
    "• <code>/pat</code> [成员 | me] — 拍一拍好友或群成员\n"
    "• <code>/card</code>（<code>/sharecard</code>）[关键词 | me] — 发送微信名片\n"
    "• <code>/jielong</code> 标题 | 第一条 — 发起或参与微信群接龙\n"
    "• <code>/fav</code> — 回复消息收藏（或 <code>/fav add 文字</code> 新建）\n"
    "• <code>/pinmsg</code> — 回复群消息置顶到微信群顶部（<code>/pins</code> 查看置顶）\n"
    "• <code>/transfers</code> [in | out | all] — 查看当前会话待处理转账\n"
    "• <code>/recall</code> — 回复自己发的消息撤回（普通消息 2 分钟、文件 3 小时）\n\n"
    "<b>微信群与会话设置</b>\n"
    "• <code>/group</code> — 群资料与管理面板（免打扰、二维码、邀人/踢人、退群等）\n"
    "• <code>/announce</code> 内容 — 发布或清空群公告（<code>-</code> 清空，仅群主/管理员）\n"
    "• <code>/groupqr</code> — 获取当前微信群邀请二维码\n"
    "• <code>/invite</code> · <code>/kick</code> [关键词] — 邀请好友进群 / 移出群成员\n"
    "• <code>/groupname</code> 群名 · <code>/myname</code> 昵称 — 改群名 / 我的群昵称\n"
    "• <code>/mute</code> · <code>/unmute</code> — 免打扰；<code>/pin</code> · <code>/unpin</code> — 置顶；"
    "<code>/fold</code> · <code>/unfold</code> — 折叠；<code>/leave</code> — 退群\n\n"
    "<b>绑定与同步</b>\n"
    "• <code>/rename</code>（<code>/title</code>）· <code>/avatar</code> — 同步微信名称 / 头像到群\n"
    "• <code>/link</code> [关键词] · <code>/unlink</code> — 绑定、改绑或解绑会话\n"
    "• <code>/oaforum</code> — 把开启话题的群设为公众号专用话题群（<code>off</code> 取消）</blockquote>\n\n"
    "<b>实用技巧</b>\n"
    "<blockquote>• <b>原生转发</b>：单条原样转发，多选自动合并为聊天记录卡片\n"
    "• <b>群内 @ 提醒</b>：发 <code>@成员名</code> 或 <code>@所有人</code> 触发微信提醒\n"
    "• <b>撤回与本地消息</b>：删单条已发消息或回复 <code>/recall</code> 可撤回；<code>//</code> 开头仅留在 Telegram\n"
    "• <b>原图与通知</b>：图片默认原图收发，好友请求推送到私聊可直接通过</blockquote>"
)

GROUP_HELP = (
    "<b>📖 桥接群命令</b>\n\n"
    "<b>资料与会话</b>\n"
    "• <code>/contact</code>（<code>/info</code>）— 好友资料、标签与朋友圈权限\n"
    "• <code>/remark</code> 新备注 — 修改好友或群私有备注（<code>-</code> 清除）\n"
    "• <code>/labels</code> — 编辑当前好友的微信标签（单聊）\n"
    "• <code>/wx</code> — 查看当前群对应的微信会话\n\n"
    "<b>互动与消息</b>\n"
    "• <code>/call</code> [成员] — 语音/视频通话或群通话（需配置通话页面）\n"
    "• <code>/members</code>（<code>/at</code>）[关键词] — 群成员列表，点按复制 <code>@名字</code>\n"
    "• <code>/pat</code> [成员 | me] — 拍一拍好友或群成员\n"
    "• <code>/card</code>（<code>/sharecard</code>）[关键词 | me] — 发送微信名片\n"
    "• <code>/jielong</code> 标题 | 第一条 — 发起或参与微信群接龙\n"
    "• <code>/fav</code> — 回复消息收藏（或 <code>/fav add 文字</code> 新建）\n"
    "• <code>/pinmsg</code> — 回复群消息置顶到微信群顶部（<code>/pins</code> 查看置顶）\n"
    "• <code>/transfers</code> [in | out | all] — 查看当前会话待处理转账\n"
    "• <code>/recall</code> — 回复自己发的消息撤回（普通消息 2 分钟、文件 3 小时）\n\n"
    "<b>微信群与会话设置</b>\n"
    "• <code>/group</code> — 群资料与管理（免打扰、二维码、邀人/踢人、退群等）\n"
    "• <code>/announce</code> 内容 — 发布或清空群公告（<code>-</code> 清空，仅群主/管理员）\n"
    "• <code>/groupqr</code> — 获取微信群邀请二维码\n"
    "• <code>/invite</code> · <code>/kick</code> [关键词] — 邀请好友进群 / 移出群成员\n"
    "• <code>/groupname</code> 群名 · <code>/myname</code> 昵称 — 改群名 / 我的群昵称\n"
    "• <code>/mute</code> · <code>/unmute</code> — 免打扰；<code>/pin</code> · <code>/unpin</code> — 置顶；"
    "<code>/fold</code> · <code>/unfold</code> — 折叠；<code>/leave</code> — 退群\n\n"
    "<b>绑定与同步</b>\n"
    "• <code>/rename</code>（<code>/title</code>）· <code>/avatar</code> — 同步微信名称 / 头像到群\n"
    "• <code>/link</code> [关键词] · <code>/unlink</code> — 改绑或解除当前群与微信的绑定\n"
    "• <code>/oaforum</code> — 把开启话题的群设为公众号专用话题群\n\n"
    "<blockquote>💡 发 <code>@成员名</code> / <code>@所有人</code> 可微信提醒；删单条消息或回复 <code>/recall</code> 可撤回；"
    "<code>//</code> 开头仅留在 Telegram。</blockquote>"
)

TOPIC_HELP = (
    "<b>📖 微信 ↔ Telegram 使用指南（话题模式）</b>\n\n"
    "默认所有微信会话汇聚在同一个话题群（每会话一话题），也可按需把重要会话单独绑到普通群："
    "发消息即发送到微信，<b>回复</b>即微信引用回复。\n\n"
    "<b>私聊命令</b>\n"
    "• <code>/find</code> [关键词] — 搜索联系人/群（留空列最近会话，点按钮打开）\n"
    "• <code>/open</code> [关键词] — 为联系人/群新建话题并发起聊天\n"
    "• <code>/chats</code>（<code>/list</code>）[关键词] — 查看已连接的会话列表\n"
    "• <code>/link</code> 微信ID TG群ID — 把微信会话绑定到独立普通群\n"
    "• <code>/requests</code> — 查看待处理的微信好友请求，一键通过\n"
    "• <code>/transfers</code> [in | out] — 处理待收/待退的微信转账\n"
    "• <code>/fav</code>（<code>/favorites</code>）[关键词 | 类型 | tags] — 浏览与管理微信收藏夹\n"
    "• <code>/labels</code> [add | rename | del | refresh] — 管理微信联系人标签\n"
    "• <code>/add</code> 微信号 [验证消息] — 按微信号添加微信好友\n"
    "• <code>/newgroup</code> 关键词 关键词 [| 群名] — 勾选好友新建微信群\n"
    "• <code>/syncnames</code> — 从微信重新同步全部好友资料与备注\n"
    "• <code>/status</code> · <code>/wxlogin</code> · <code>/voip</code> — 运行状态 / 登录微信 / 原生 VoIP 小号\n"
    "• <code>/start</code> — 查看简介与当前连接概览\n\n"
    "<b>话题 / 独立群内命令</b>（群内发 <code>/help</code> 也可查看）\n"
    "<blockquote expandable><b>资料与会话</b>\n"
    "• <code>/contact</code>（<code>/info</code>）— 好友资料、标签与朋友圈权限\n"
    "• <code>/remark</code> 新备注 — 修改好友或群私有备注（<code>-</code> 清除）\n"
    "• <code>/labels</code> — 编辑当前好友的微信标签（单聊）\n"
    "• <code>/wx</code> — 查看当前话题/群对应的微信会话\n\n"
    "<b>互动与消息</b>\n"
    "• <code>/call</code> [成员] — 语音/视频通话或群通话（需配置通话页面）\n"
    "• <code>/members</code>（<code>/at</code>）[关键词] — 群成员列表，点按复制 <code>@名字</code>\n"
    "• <code>/pat</code> [成员 | me] — 拍一拍好友或群成员\n"
    "• <code>/card</code>（<code>/sharecard</code>）[关键词 | me] — 发送微信名片\n"
    "• <code>/jielong</code> 标题 | 第一条 — 发起或参与微信群接龙\n"
    "• <code>/fav</code> — 回复消息收藏（或 <code>/fav add 文字</code> 新建）\n"
    "• <code>/pinmsg</code> — 回复群消息置顶到微信群顶部（<code>/pins</code> 查看置顶）\n"
    "• <code>/transfers</code> [in | out | all] — 查看当前会话待处理转账\n"
    "• <code>/recall</code> — 回复自己发的消息撤回（普通消息 2 分钟、文件 3 小时）\n\n"
    "<b>微信群与会话设置</b>\n"
    "• <code>/group</code> — 群资料与管理面板（免打扰、二维码、邀人/踢人、退群等）\n"
    "• <code>/announce</code> 内容 — 发布或清空群公告（<code>-</code> 清空，仅群主/管理员）\n"
    "• <code>/groupqr</code> — 获取当前微信群邀请二维码\n"
    "• <code>/invite</code> · <code>/kick</code> [关键词] — 邀请好友进群 / 移出群成员\n"
    "• <code>/groupname</code> 群名 · <code>/myname</code> 昵称 — 改群名 / 我的群昵称\n"
    "• <code>/mute</code> · <code>/unmute</code> — 免打扰；<code>/pin</code> · <code>/unpin</code> — 置顶；"
    "<code>/fold</code> · <code>/unfold</code> — 折叠；<code>/leave</code> — 退群\n\n"
    "<b>绑定与话题群设置</b>\n"
    "• <code>/rename</code>（<code>/title</code>）· <code>/avatar</code> — 同步微信名称（独立群支持同步头像）\n"
    "• <code>/link</code> [关键词] · <code>/unlink</code> — 绑定、改绑或解绑（独立群解绑后回到话题群）\n"
    "• <code>/forum</code> · <code>/oaforum</code> — 设置桥接主话题群 / 公众号专用话题群</blockquote>\n\n"
    "<b>实用技巧</b>\n"
    "<blockquote>• <b>原生转发</b>：单条原样转发，多选自动合并为聊天记录卡片\n"
    "• <b>提醒与本地消息</b>：发 <code>@成员名</code> / <code>@所有人</code> 提醒微信；<code>//</code> 开头仅留在 Telegram\n"
    "• <b>单独拎出成群</b>：新建未开话题的普通群，拉我为管理员后发 <code>/link</code> 即可\n"
    "• <b>好友请求</b>：收到微信好友请求会推送到私聊，可直接通过</blockquote>"
)

TOPIC_GROUP_HELP = (
    "<b>📖 话题群命令</b>\n\n"
    "<b>资料与会话</b>\n"
    "• <code>/contact</code>（<code>/info</code>）— 好友资料、标签与朋友圈权限\n"
    "• <code>/remark</code> 新备注 — 修改好友或群私有备注（<code>-</code> 清除）\n"
    "• <code>/labels</code> — 编辑当前好友的微信标签（单聊）\n"
    "• <code>/wx</code> — 查看当前话题对应的微信会话\n\n"
    "<b>互动与消息</b>\n"
    "• <code>/call</code> [成员] — 语音/视频通话或群通话（需配置通话页面）\n"
    "• <code>/members</code>（<code>/at</code>）[关键词] — 群成员列表，点按复制 <code>@名字</code>\n"
    "• <code>/pat</code> [成员 | me] — 拍一拍好友或群成员\n"
    "• <code>/card</code>（<code>/sharecard</code>）[关键词 | me] — 发送微信名片\n"
    "• <code>/jielong</code> 标题 | 第一条 — 发起或参与微信群接龙\n"
    "• <code>/fav</code> — 回复消息收藏（或 <code>/fav add 文字</code> 新建）\n"
    "• <code>/pinmsg</code> — 回复群消息置顶到微信群顶部（<code>/pins</code> 查看置顶）\n"
    "• <code>/transfers</code> [in | out | all] — 查看当前会话待处理转账\n"
    "• <code>/recall</code> — 回复自己发的消息撤回（普通消息 2 分钟、文件 3 小时）\n\n"
    "<b>微信群与会话设置</b>\n"
    "• <code>/group</code> — 群资料与管理（免打扰、二维码、邀人/踢人、退群等）\n"
    "• <code>/announce</code> 内容 — 发布或清空群公告（<code>-</code> 清空，仅群主/管理员）\n"
    "• <code>/groupqr</code> — 获取微信群邀请二维码\n"
    "• <code>/invite</code> · <code>/kick</code> [关键词] — 邀请好友进群 / 移出群成员\n"
    "• <code>/groupname</code> 群名 · <code>/myname</code> 昵称 — 改群名 / 我的群昵称\n"
    "• <code>/mute</code> · <code>/unmute</code> — 免打扰；<code>/pin</code> · <code>/unpin</code> — 置顶；"
    "<code>/fold</code> · <code>/unfold</code> — 折叠；<code>/leave</code> — 退群\n\n"
    "<b>绑定与话题群设置</b>\n"
    "• <code>/rename</code>（<code>/title</code>）— 同步最新微信名称为话题标题\n"
    "• <code>/link</code> [关键词] · <code>/unlink</code> — 绑定、改绑或解绑微信会话\n"
    "• <code>/forum</code> · <code>/oaforum</code> — 设置桥接主话题群 / 公众号专用话题群\n\n"
    "<blockquote>💡 发 <code>@成员名</code> / <code>@所有人</code> 可微信提醒；回复 <code>/recall</code> 可撤回；"
    "<code>//</code> 开头仅留在 Telegram。</blockquote>"
)


WEBAPP_HELP = (
    "<b>📖 微信 ↔ Telegram 使用指南</b>\n\n"
    "每个微信会话对应一个 Telegram 群：发消息即发送到微信，<b>回复</b>即微信引用回复。\n\n"
    "<b>私聊命令</b>\n"
    "<i>💡 底部快捷栏可直接打开「朋友圈 / 通讯录 / 我」</i>\n"
    "• <code>/contacts</code>（<code>/txl</code>）— 通讯录 Mini App（好友、新朋友、群聊、标签）\n"
    "• <code>/moments</code>（<code>/pyq</code>）[好友 | me | ID] — 朋友圈动态或好友相册\n"
    "• <code>/me</code> [qr] — 个人资料 Mini App（昵称、头像、封面、拍一拍与个人二维码）\n"
    "• <code>/fav</code>（<code>/favorites</code>）[关键词 | 类型] — 微信收藏夹 Mini App\n"
    "• <code>/open</code> [关键词] — 搜索联系人/群并建群发起聊天\n"
    "• <code>/chats</code>（<code>/list</code>）[关键词] — 查看已连接的会话列表\n"
    "• <code>/link</code> [关键词] — 绑定现有 Telegram 群与微信会话\n"
    "• <code>/transfers</code> [in | out] — 处理待收/待退的微信转账\n"
    "• <code>/status</code> · <code>/wxlogin</code> · <code>/voip</code> — 运行状态 / 登录微信 / 原生 VoIP 小号\n"
    "• <code>/start</code> — 查看简介与当前连接概览\n\n"
    "<b>群内命令</b>（群内发 <code>/help</code> 也可查看）\n"
    "<blockquote expandable><b>资料与面板</b>\n"
    "• <code>/info</code> — 好友资料（备注/标签/免打扰/置顶/折叠/权限）或群聊管理\n"
    "• <code>/moments</code>（<code>/pyq</code>）— 打开当前好友的朋友圈（单聊）\n"
    "• <code>/wx</code> — 查看当前群对应的微信会话\n\n"
    "<b>互动与消息</b>\n"
    "• <code>/call</code> [成员] — 发起语音/视频通话或群通话\n"
    "• <code>/members</code>（<code>/at</code>）[关键词] — 群成员列表，点按复制 <code>@名字</code>\n"
    "• <code>/pat</code> [成员 | me] — 拍一拍好友或群成员\n"
    "• <code>/card</code>（<code>/sharecard</code>）[关键词 | me] — 发送微信名片\n"
    "• <code>/jielong</code> 标题 | 第一条 — 发起或参与微信群接龙\n"
    "• <code>/fav</code> — 回复消息收藏（或 <code>/fav add 文字</code> 新建）\n"
    "• <code>/pinmsg</code> — 回复群消息置顶到微信群顶部（<code>/pins</code> 查看置顶）\n"
    "• <code>/transfers</code> [in | out | all] — 查看当前会话待处理转账\n"
    "• <code>/recall</code> — 回复自己发的消息撤回（普通消息 2 分钟、文件 3 小时）\n\n"
    "<b>绑定与同步</b>\n"
    "• <code>/rename</code>（<code>/title</code>）· <code>/avatar</code> — 同步微信名称 / 头像到群\n"
    "• <code>/link</code> [关键词] · <code>/unlink</code> — 绑定、改绑或解绑会话\n"
    "• <code>/oaforum</code> — 把开启话题的群设为公众号专用话题群（<code>off</code> 取消）</blockquote>\n\n"
    "<b>实用技巧</b>\n"
    "<blockquote>• <b>原生转发</b>：单条原样转发，多选自动合并为聊天记录卡片\n"
    "• <b>提醒与本地消息</b>：发 <code>@成员名</code> / <code>@所有人</code> 提醒微信；<code>//</code> 开头仅留在 Telegram\n"
    "• <b>快捷命令</b>：习惯 <code>/remark</code>、<code>/mute</code>、<code>/add</code> 等纯文字命令仍可直接输入</blockquote>"
)

WEBAPP_GROUP_HELP = (
    "<b>📖 桥接群命令</b>\n\n"
    "<b>资料与面板</b>\n"
    "• <code>/info</code> — 好友资料（备注/标签/免打扰/置顶/折叠/权限）或群聊管理\n"
    "• <code>/moments</code>（<code>/pyq</code>）— 打开当前好友的朋友圈（单聊）\n"
    "• <code>/wx</code> — 查看当前群对应的微信会话\n\n"
    "<b>互动与消息</b>\n"
    "• <code>/call</code> [成员] — 发起语音/视频通话或群通话\n"
    "• <code>/members</code>（<code>/at</code>）[关键词] — 群成员列表，点按复制 <code>@名字</code>\n"
    "• <code>/pat</code> [成员 | me] — 拍一拍好友或群成员\n"
    "• <code>/card</code>（<code>/sharecard</code>）[关键词 | me] — 发送微信名片\n"
    "• <code>/jielong</code> 标题 | 第一条 — 发起或参与微信群接龙\n"
    "• <code>/fav</code> — 回复消息收藏（或 <code>/fav add 文字</code> 新建）\n"
    "• <code>/pinmsg</code> — 回复群消息置顶到微信群顶部（<code>/pins</code> 查看置顶）\n"
    "• <code>/transfers</code> [in | out | all] — 查看当前会话待处理转账\n"
    "• <code>/recall</code> — 回复自己发的消息撤回（普通消息 2 分钟、文件 3 小时）\n\n"
    "<b>绑定与同步</b>\n"
    "• <code>/rename</code>（<code>/title</code>）· <code>/avatar</code> — 同步微信名称 / 头像到群\n"
    "• <code>/link</code> [关键词] · <code>/unlink</code> — 改绑或解除当前群与微信的绑定\n"
    "• <code>/oaforum</code> — 把开启话题的群设为公众号专用话题群\n\n"
    "<blockquote>💡 备注、标签、群公告、群二维码、免打扰、置顶、折叠、邀人/踢人等均可在 <code>/info</code> 中完成；"
    "旧文字命令手动输入仍兼容。</blockquote>"
)

WEBAPP_TOPIC_HELP = (
    "<b>📖 微信 ↔ Telegram 使用指南（话题模式）</b>\n\n"
    "默认所有微信会话汇聚在同一个话题群（每会话一话题），也可按需把重要会话单独绑到普通群。\n\n"
    "<b>私聊命令</b>\n"
    "<i>💡 底部快捷栏可直接打开「朋友圈 / 通讯录 / 我」</i>\n"
    "• <code>/contacts</code>（<code>/txl</code>）— 通讯录 Mini App（好友、新朋友、群聊、标签）\n"
    "• <code>/moments</code>（<code>/pyq</code>）[好友 | me | ID] — 朋友圈动态或好友相册\n"
    "• <code>/me</code> [qr] — 个人资料 Mini App（昵称、头像、封面、拍一拍与个人二维码）\n"
    "• <code>/fav</code>（<code>/favorites</code>）[关键词 | 类型] — 微信收藏夹 Mini App\n"
    "• <code>/open</code> [关键词] — 为联系人/群新建话题并发起聊天\n"
    "• <code>/chats</code>（<code>/list</code>）[关键词] — 查看已连接的会话列表\n"
    "• <code>/link</code> 微信ID TG群ID — 把微信会话绑定到独立普通群\n"
    "• <code>/transfers</code> [in | out] — 处理待收/待退的微信转账\n"
    "• <code>/status</code> · <code>/wxlogin</code> · <code>/voip</code> — 运行状态 / 登录微信 / 原生 VoIP 小号\n"
    "• <code>/start</code> — 查看简介与当前连接概览\n\n"
    "<b>话题 / 独立群内命令</b>（群内发 <code>/help</code> 也可查看）\n"
    "<blockquote expandable><b>资料与面板</b>\n"
    "• <code>/info</code> — 好友资料（备注/标签/免打扰/置顶/折叠/权限）或群聊管理\n"
    "• <code>/moments</code>（<code>/pyq</code>）— 打开当前好友的朋友圈（单聊）\n"
    "• <code>/wx</code> — 查看当前话题/群对应的微信会话\n\n"
    "<b>互动与消息</b>\n"
    "• <code>/call</code> [成员] — 发起语音/视频通话或群通话\n"
    "• <code>/members</code>（<code>/at</code>）[关键词] — 群成员列表，点按复制 <code>@名字</code>\n"
    "• <code>/pat</code> [成员 | me] — 拍一拍好友或群成员\n"
    "• <code>/card</code>（<code>/sharecard</code>）[关键词 | me] — 发送微信名片\n"
    "• <code>/jielong</code> 标题 | 第一条 — 发起或参与微信群接龙\n"
    "• <code>/fav</code> — 回复消息收藏（或 <code>/fav add 文字</code> 新建）\n"
    "• <code>/pinmsg</code> — 回复群消息置顶到微信群顶部（<code>/pins</code> 查看置顶）\n"
    "• <code>/transfers</code> [in | out | all] — 查看当前会话待处理转账\n"
    "• <code>/recall</code> — 回复自己发的消息撤回（普通消息 2 分钟、文件 3 小时）\n\n"
    "<b>绑定与话题群设置</b>\n"
    "• <code>/rename</code>（<code>/title</code>）· <code>/avatar</code> — 同步微信名称（独立群支持同步头像）\n"
    "• <code>/link</code> [关键词] · <code>/unlink</code> — 绑定、改绑或解绑（独立群解绑后回到话题群）\n"
    "• <code>/forum</code> · <code>/oaforum</code> — 设置桥接主话题群 / 公众号专用话题群</blockquote>\n\n"
    "<b>实用技巧</b>\n"
    "<blockquote>• <b>原生转发</b>：单条原样转发，多选自动合并为聊天记录卡片\n"
    "• <b>提醒与本地消息</b>：发 <code>@成员名</code> / <code>@所有人</code> 提醒微信；<code>//</code> 开头仅留在 Telegram\n"
    "• <b>单独拎出成群</b>：新建未开话题的普通群，拉我为管理员后发 <code>/link</code> 即可\n"
    "• <b>快捷命令</b>：习惯 <code>/remark</code>、<code>/mute</code>、<code>/add</code> 等纯文字命令仍可直接输入</blockquote>"
)

WEBAPP_TOPIC_GROUP_HELP = (
    "<b>📖 话题群命令</b>\n\n"
    "<b>资料与面板</b>\n"
    "• <code>/info</code> — 好友资料（备注/标签/免打扰/置顶/折叠/权限）或群聊管理\n"
    "• <code>/moments</code>（<code>/pyq</code>）— 打开当前好友的朋友圈（单聊）\n"
    "• <code>/wx</code> — 查看当前话题对应的微信会话\n\n"
    "<b>互动与消息</b>\n"
    "• <code>/call</code> [成员] — 发起语音/视频通话或群通话\n"
    "• <code>/members</code>（<code>/at</code>）[关键词] — 群成员列表，点按复制 <code>@名字</code>\n"
    "• <code>/pat</code> [成员 | me] — 拍一拍好友或群成员\n"
    "• <code>/card</code>（<code>/sharecard</code>）[关键词 | me] — 发送微信名片\n"
    "• <code>/jielong</code> 标题 | 第一条 — 发起或参与微信群接龙\n"
    "• <code>/fav</code> — 回复消息收藏（或 <code>/fav add 文字</code> 新建）\n"
    "• <code>/pinmsg</code> — 回复群消息置顶到微信群顶部（<code>/pins</code> 查看置顶）\n"
    "• <code>/transfers</code> [in | out | all] — 查看当前会话待处理转账\n"
    "• <code>/recall</code> — 回复自己发的消息撤回（普通消息 2 分钟、文件 3 小时）\n\n"
    "<b>绑定与话题群设置</b>\n"
    "• <code>/rename</code>（<code>/title</code>）— 同步最新微信名称为话题标题\n"
    "• <code>/link</code> [关键词] · <code>/unlink</code> — 绑定、改绑或解绑微信会话\n"
    "• <code>/forum</code> · <code>/oaforum</code> — 设置桥接主话题群 / 公众号专用话题群\n\n"
    "<blockquote>💡 备注、标签、群公告、群二维码、免打扰、置顶、折叠、邀人/踢人等均可在 <code>/info</code> 中完成；"
    "旧文字命令手动输入仍兼容。</blockquote>"
)

_WEBAPP_HELP_MAP = {
    HELP: WEBAPP_HELP,
    GROUP_HELP: WEBAPP_GROUP_HELP,
    TOPIC_HELP: WEBAPP_TOPIC_HELP,
    TOPIC_GROUP_HELP: WEBAPP_TOPIC_GROUP_HELP,
}


def format_start(
    *,
    topics: bool = False,
    bot_only: bool = False,
    web_app: bool = True,
    wx_state: str = "",
    wx_account: str = "",
    linked_count: int | None = None,
    forum_ready: bool = True,
) -> str:
    """Return a concise welcome & quick-start card for private `/start`."""
    if topics:
        intro = (
            "微信会话默认汇聚在同一个话题群（每会话一话题），也可按需绑定到独立普通群。"
            "在话题或群里发消息即发送到微信，<b>回复</b>即微信引用回复。"
        )
        mode_label = "话题模式"
        noun, where = "话题", "话题/群"
    elif bot_only:
        intro = (
            "每个微信会话对应一个 Telegram 群（收到新消息或发 <code>/open</code> 时可一键新建/选群绑定）。"
            "在群里发消息即发送到微信，<b>回复</b>即微信引用回复。"
        )
        mode_label = "群组模式（仅机器人）"
        noun, where = "群", "群"
    else:
        intro = (
            "每个微信会话自动对应一个 Telegram 群："
            "在群里发消息即发送到微信，<b>回复</b>消息即微信引用回复。"
        )
        mode_label = "群组模式"
        noun, where = "群", "群"

    status_lines: list[str] = []
    mode_line = f"模式：{mode_label}"
    if linked_count is not None:
        mode_line += f" · 已连接 {linked_count} 个会话"
    status_lines.append(mode_line)
    if wx_state:
        wx_line = f"微信：{_esc(wx_state)}"
        if wx_account:
            wx_line += f" · <code>{_esc(wx_account)}</code>"
        status_lines.append(wx_line)
    if topics and not forum_ready:
        status_lines.append("⚠️ 尚未设置话题群：在开启「话题」的群里设为管理员后发 <code>/forum</code>")
    status_block = "<blockquote>" + "\n".join(status_lines) + "</blockquote>\n\n"

    if web_app:
        quick = (
            "<b>快速开始</b>\n"
            "• <b>底部快捷栏</b>：点按下方「朋友圈 / 通讯录 / 我」直达微信面板\n"
            f"• <b>发起聊天</b>：发 <code>/open</code> [关键词] 打开或新建{noun}，<code>/chats</code> 查看已连接会话\n"
            f"• <b>{where}内常用</b>：<code>/info</code> 管理好友或群聊，<code>/call</code> 语音/视频通话，回复 <code>/recall</code> 撤回\n"
            "• <b>小技巧</b>：发 <code>@成员名</code> 触发提醒，<code>//</code> 开头仅留在 Telegram，支持原生转发\n\n"
        )
    else:
        quick = (
            "<b>快速开始</b>\n"
            f"• <b>发起聊天</b>：<code>/find</code> 搜索联系人/群，<code>/open</code> [关键词] 打开或新建{noun}\n"
            "• <b>常用管理</b>：<code>/chats</code> 已连接会话，<code>/fav</code> 收藏夹，<code>/transfers</code> 待处理转账\n"
            f"• <b>{where}内常用</b>：<code>/contact</code> 或 <code>/group</code> 查看资料与管理，回复 <code>/recall</code> 撤回\n"
            "• <b>小技巧</b>：发 <code>@成员名</code> 触发提醒，<code>//</code> 开头仅留在 Telegram，支持原生转发\n\n"
        )

    return (
        "👋 <b>微信 ↔ Telegram 桥接</b>\n\n"
        f"{intro}\n\n"
        f"{status_block}"
        f"{quick}"
        "发送 <code>/help</code> 查看完整命令指南，<code>/status</code> 查看详细运行状态。"
    )


def format_help(template: str, *, web_app: bool = True) -> str:
    """Return help text for `web_app` (streamlined Mini App help) or plain bot mode (legacy full CLI help)."""
    if web_app:
        return _WEBAPP_HELP_MAP.get(template, template)
    return "\n".join(
        line for line in template.split("\n")
        if "<code>/moments</code>" not in line and "<code>/contacts</code>" not in line
    )


def forum_setup_text(bot_username: str) -> str:
    return (
        "<b>设置话题群</b>（只需一次）\n"
        "1. 新建一个 Telegram 群，在群设置里开启「话题」(Topics)\n"
        f"2. 把 @{_esc(bot_username)} 拉进群并设为管理员，勾选「管理话题」权限\n"
        "3. 在群里发送 <code>/forum</code>\n\n"
        "之后每个微信会话会自动在群里生成一个话题。"
    )


PRIVATE_BOT_COMMANDS = [
    ("find", "搜索微信联系人或群（可一键建群）"),
    ("open", "为微信会话建群发起聊天"),
    ("chats", "查看已连接的会话列表"),
    ("link", "选择绑定微信会话与TG群"),
    ("requests", "查看待处理的微信好友请求"),
    ("transfers", "查看待处理的微信转账（收款/退还）"),
    ("labels", "查看与管理微信联系人标签"),
    ("fav", "浏览、搜索与管理微信收藏夹"),
    ("moments", "浏览微信朋友圈动态与好友相册"),
    ("contacts", "打开微信通讯录（好友、新朋友、群聊、标签）"),
    ("me", "查看或管理个人资料与微信二维码"),
    ("add", "按微信号添加微信好友"),
    ("newgroup", "勾选好友新建微信群"),
    ("syncnames", "从微信重新同步好友备注"),
    ("status", "查看运行与微信在线状态"),
    ("wxlogin", "重新登录微信（手机确认或扫码）"),
    ("voip", "管理原生 VoIP 话务桥接小号"),
    ("help", "查看使用指南"),
]

GROUP_BOT_COMMANDS = [
    ("wx", "查看对应的微信会话"),
    ("contact", "查看好友资料、标签与朋友圈权限"),
    ("card", "发送微信名片（好友、公众号或本人）"),
    ("pat", "拍一拍好友或群成员"),
    ("jielong", "发起或参与微信群接龙"),
    ("remark", "修改好友备注或群私有备注"),
    ("labels", "编辑当前好友的微信标签"),
    ("moments", "查看当前好友的朋友圈相册"),
    ("transfers", "查看待处理的微信转账（收款/退还）"),
    ("call", "给好友打微信语音/视频电话或发起群通话"),
    ("members", "查看群成员（点按复制 @名字）"),
    ("group", "微信群资料与管理"),
    ("announce", "发布或清空微信群公告"),
    ("pinmsg", "回复消息以置顶到微信群顶部"),
    ("pins", "查看或管理微信群置顶消息"),
    ("groupqr", "获取微信群邀请二维码"),
    ("invite", "邀请好友进微信群"),
    ("kick", "把成员移出微信群"),
    ("groupname", "修改微信群名"),
    ("myname", "修改我在本群的昵称"),
    ("mute", "开启微信消息免打扰"),
    ("unmute", "关闭微信消息免打扰"),
    ("pin", "置顶当前微信会话"),
    ("unpin", "取消置顶当前微信会话"),
    ("fold", "折叠当前已免打扰的微信会话"),
    ("unfold", "取消折叠当前微信会话"),
    ("leave", "退出微信群"),
    ("recall", "回复消息以撤回微信消息"),
    ("pinmsg", "回复消息以置顶到微信群顶部"),
    ("avatar", "同步微信头像到群头像"),
    ("rename", "同步最新微信名称到群标题"),
    ("link", "绑定或切换当前群对应的微信会话"),
    ("unlink", "解除当前群与微信的绑定"),
    ("oaforum", "把当前话题群设为公众号/服务号专用话题群"),
    ("help", "查看群内命令帮助"),
]


TOPIC_PRIVATE_BOT_COMMANDS = [
    ("find", "搜索微信联系人或群（可一键建话题）"),
    ("open", "为微信会话新建话题发起聊天"),
    ("chats", "查看已连接的会话列表"),
    ("link", "绑定微信会话与独立TG群"),
    ("requests", "查看待处理的微信好友请求"),
    ("transfers", "查看待处理的微信转账（收款/退还）"),
    ("labels", "查看与管理微信联系人标签"),
    ("fav", "浏览、搜索与管理微信收藏夹"),
    ("moments", "浏览微信朋友圈动态与好友相册"),
    ("contacts", "打开微信通讯录（好友、新朋友、群聊、标签）"),
    ("me", "查看或管理个人资料与微信二维码"),
    ("add", "按微信号添加微信好友"),
    ("newgroup", "勾选好友新建微信群"),
    ("syncnames", "从微信重新同步好友备注"),
    ("status", "查看运行与微信在线状态"),
    ("wxlogin", "重新登录微信（手机确认或扫码）"),
    ("voip", "管理原生 VoIP 话务桥接小号"),
    ("help", "查看使用指南"),
]

TOPIC_GROUP_BOT_COMMANDS = [
    ("wx", "查看对应的微信会话"),
    ("contact", "查看好友资料、标签与朋友圈权限"),
    ("card", "发送微信名片（好友、公众号或本人）"),
    ("pat", "拍一拍好友或群成员"),
    ("jielong", "发起或参与微信群接龙"),
    ("remark", "修改好友备注或群私有备注"),
    ("labels", "编辑当前好友的微信标签"),
    ("moments", "查看当前好友的朋友圈相册"),
    ("transfers", "查看待处理的微信转账（收款/退还）"),
    ("call", "给好友打微信语音/视频电话或发起群通话"),
    ("members", "查看群成员（点按复制 @名字）"),
    ("group", "微信群资料与管理"),
    ("announce", "发布或清空微信群公告"),
    ("pinmsg", "回复消息以置顶到微信群顶部"),
    ("pins", "查看或管理微信群置顶消息"),
    ("groupqr", "获取微信群邀请二维码"),
    ("invite", "邀请好友进微信群"),
    ("kick", "把成员移出微信群"),
    ("groupname", "修改微信群名"),
    ("myname", "修改我在本群的昵称"),
    ("mute", "开启微信消息免打扰"),
    ("unmute", "关闭微信消息免打扰"),
    ("pin", "置顶当前微信会话"),
    ("unpin", "取消置顶当前微信会话"),
    ("fold", "折叠当前已免打扰的微信会话"),
    ("unfold", "取消折叠当前微信会话"),
    ("leave", "退出微信群"),
    ("recall", "回复消息以撤回微信消息"),
    ("pinmsg", "回复消息以置顶到微信群顶部"),
    ("avatar", "同步微信头像到独立群头像"),
    ("rename", "同步最新微信名称到群/话题标题"),
    ("link", "绑定或切换当前群/话题对应的微信会话"),
    ("unlink", "解除当前群/话题与微信的绑定"),
    ("forum", "把当前群设为桥接话题群"),
    ("oaforum", "把当前群设为公众号/服务号专用话题群"),
    ("help", "查看群内命令帮助"),
]

# Streamlined menus registered when WEB_APP_URL is configured (heavy management moved into Mini Apps).
WEBAPP_PRIVATE_BOT_COMMANDS = [
    ("contacts", "微信通讯录（好友、新朋友、群聊、标签）"),
    ("moments", "微信朋友圈动态与好友相册"),
    ("me", "个人资料、头像封面与我的二维码"),
    ("fav", "微信收藏夹"),
    ("open", "为微信会话建群发起聊天"),
    ("transfers", "查看待处理的微信转账（收款/退还）"),
    ("chats", "查看已连接的会话列表"),
    ("link", "选择绑定微信会话与TG群"),
    ("status", "查看运行与微信在线状态"),
    ("wxlogin", "重新登录微信（手机确认或扫码）"),
    ("voip", "管理原生 VoIP 话务桥接小号"),
    ("help", "查看使用指南"),
]

WEBAPP_TOPIC_PRIVATE_BOT_COMMANDS = [
    ("contacts", "微信通讯录（好友、新朋友、群聊、标签）"),
    ("moments", "微信朋友圈动态与好友相册"),
    ("me", "个人资料、头像封面与我的二维码"),
    ("fav", "微信收藏夹"),
    ("open", "为微信会话新建话题发起聊天"),
    ("transfers", "查看待处理的微信转账（收款/退还）"),
    ("chats", "查看已连接的会话列表"),
    ("link", "绑定微信会话与独立TG群"),
    ("status", "查看运行与微信在线状态"),
    ("wxlogin", "重新登录微信（手机确认或扫码）"),
    ("voip", "管理原生 VoIP 话务桥接小号"),
    ("help", "查看使用指南"),
]

WEBAPP_GROUP_BOT_COMMANDS = [
    ("info", "当前好友资料或群聊管理"),
    ("moments", "查看当前好友的朋友圈相册"),
    ("members", "查看群成员（点按复制 @名字）"),
    ("call", "发起微信语音/视频通话或群通话"),
    ("recall", "回复消息以撤回微信消息"),
    ("pinmsg", "回复消息以置顶到微信群顶部"),
    ("pat", "拍一拍好友或群成员"),
    ("card", "发送微信名片（好友、公众号或本人）"),
    ("jielong", "发起或参与微信群接龙"),
    ("transfers", "查看待处理的微信转账（收款/退还）"),
    ("wx", "查看对应的微信会话"),
    ("rename", "同步最新微信名称到群标题"),
    ("avatar", "同步微信头像到群头像"),
    ("link", "绑定或切换当前群对应的微信会话"),
    ("unlink", "解除当前群与微信的绑定"),
    ("oaforum", "把当前话题群设为公众号/服务号专用话题群"),
    ("help", "查看群内命令帮助"),
]

WEBAPP_TOPIC_GROUP_BOT_COMMANDS = [
    ("info", "当前好友资料或群聊管理"),
    ("moments", "查看当前好友的朋友圈相册"),
    ("members", "查看群成员（点按复制 @名字）"),
    ("call", "发起微信语音/视频通话或群通话"),
    ("recall", "回复消息以撤回微信消息"),
    ("pinmsg", "回复消息以置顶到微信群顶部"),
    ("pat", "拍一拍好友或群成员"),
    ("card", "发送微信名片（好友、公众号或本人）"),
    ("jielong", "发起或参与微信群接龙"),
    ("transfers", "查看待处理的微信转账（收款/退还）"),
    ("wx", "查看对应的微信会话"),
    ("rename", "同步最新微信名称到群/话题标题"),
    ("avatar", "同步微信头像到独立群头像"),
    ("link", "绑定或切换当前群/话题对应的微信会话"),
    ("unlink", "解除当前群/话题与微信的绑定"),
    ("forum", "把当前群设为桥接话题群"),
    ("oaforum", "把当前群设为公众号/服务号专用话题群"),
    ("help", "查看群内命令帮助"),
]


def _esc(s: str | None) -> str:
    return html.escape(s or "")


_WX_TOPIC_RE = re.compile(r"(?<![A-Za-z0-9_/:.?&=])#([^\s#<>/?&=]{1,30})#")
_TOPIC_BOUNDARY = set(" \t\r\n,，。！？、；：.!?;:)）]】\"'”’")


def _clip_text(text: str, limit: int) -> str:
    """Truncate text to at most `limit` codepoints without splitting a ZWJ/variation-selector emoji cluster."""
    if len(text) <= limit:
        return text
    cut = limit
    while cut > 0 and (
        text[cut] in ("\ufe0f", "\u200d")
        or text[cut - 1] == "\u200d"
        or 0x1F3FB <= ord(text[cut]) <= 0x1F3FF
    ):
        cut -= 1
    return text[:cut]


def _normalize_wx_text(s: str | None) -> str:
    """Convert WeChat #topic# tags and built-in emoji codes into plain Telegram-friendly text."""
    text = replace_wx_emojis(s)
    if not text:
        return ""
    if "#" in text:
        def _topic_sub(m: re.Match) -> str:
            lead = " " if m.start() > 0 and ("\u4e00" <= text[m.start() - 1] <= "\u9fff") else ""
            nxt = text[m.end()] if m.end() < len(text) else ""
            tail = " " if nxt and nxt not in _TOPIC_BOUNDARY else ""
            return f"{lead}#{m.group(1)}{tail}"

        text = _WX_TOPIC_RE.sub(_topic_sub, text)
    return text


def _fmt_wx_text(s: str | None) -> str:
    """Convert WeChat #topic# tags and [emoji] codes into Telegram-friendly HTML-escaped text."""
    return _esc(_normalize_wx_text(s))


_CHANNELS_PLACEHOLDER_TITLE = "当前版本不支持展示该内容"
_CHANNELS_PLACEHOLDER_TITLES = (
    "当前版本不支持展示该内容",
    "当前微信版本不支持展示该内容",
)
_CHANNELS_PLACEHOLDER_URL = "support.weixin.qq.com/security/readtemplate"


def _is_channels_placeholder(text: str) -> bool:
    s = (text or "").strip()
    if s.startswith("[Link] "):
        s = s[len("[Link] "):].strip()
    return any(s.startswith(t) for t in _CHANNELS_PLACEHOLDER_TITLES)


def _format_duration(seconds: int | float | None) -> str:
    if seconds is None or isinstance(seconds, bool):
        return ""
    sec = int(seconds)
    if sec <= 0:
        return ""
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def extract_channels_meta(msg: dict | None) -> dict:
    """Extract normalized WeChat Channels (`49/51`) metadata without legacy upgrade placeholders."""
    if not isinstance(msg, dict):
        return {}
    link = msg.get("link") if isinstance(msg.get("link"), dict) else {}
    author = str(link.get("sourceName") or "").strip()
    title = str(link.get("title") or "").strip()
    desc = str(link.get("description") or "").strip()
    if title and _is_channels_placeholder(title):
        title = ""
    if desc and _is_channels_placeholder(desc):
        desc = ""
    if title and title == desc:
        title = ""
    dur = _clean_opt_int(link.get("durationSeconds"))
    if dur is not None and dur <= 0:
        dur = None
    if not (author or title or desc):
        body = str(msg.get("body") or "")
        for raw_ln in body.splitlines():
            ln = raw_ln.strip()
            if not ln or _is_channels_placeholder(ln) or _CHANNELS_PLACEHOLDER_URL in ln:
                continue
            for prefix in ("[Channels video] ", "[Channels] "):
                if ln.startswith(prefix):
                    ln = ln[len(prefix):].strip()
                    break
            if ln:
                desc = ln
                break
    out: dict = {}
    if author:
        out["author"] = author
    if title:
        out["title"] = title
    if desc:
        out["description"] = desc
    if dur is not None:
        out["durationSeconds"] = dur
    return out


_CHANNELS_HASH_RE = re.compile(r"(?<![A-Za-z0-9_/:.?&=])#(?=[A-Za-z0-9_\u4e00-\u9fff])")
_CHANNELS_SINGLE_TAG_RE = re.compile(r"^#[A-Za-z0-9_\u4e00-\u9fff][^\s#]{0,30}$")
_CHANNELS_MULTI_NL_RE = re.compile(r"\n{3,}")
_CHANNELS_EXPAND_CHARS = 70
_CHANNELS_EXPAND_LINES = 2


def _neutralize_channels_hashtags(text: str) -> str:
    """Insert a Word Joiner after `#` so WeChat Channels tags don't turn into clickable Telegram hashtags."""
    if not text or "#" not in text:
        return text
    return _CHANNELS_HASH_RE.sub("#\u2060", text)


def _split_channels_trailing_tags(text: str) -> tuple[str, str]:
    """Separate a pure trailing `#tag1 #tag2` cluster onto its own subtle footer line when body text precedes it."""
    if not text or "#" not in text:
        return text, ""
    stripped = text.rstrip()
    if not stripped:
        return text, ""
    pos = len(stripped)
    rev_tags: list[str] = []
    split_at = pos
    while pos > 0:
        tok_start = pos
        while tok_start > 0 and not stripped[tok_start - 1].isspace():
            tok_start -= 1
        tok = stripped[tok_start:pos]
        if not _CHANNELS_SINGLE_TAG_RE.match(tok):
            break
        ws_start = tok_start
        has_newline = False
        while ws_start > 0 and stripped[ws_start - 1] in " \t\r\n":
            if stripped[ws_start - 1] in "\r\n":
                has_newline = True
            ws_start -= 1
        if ws_start == tok_start:
            break
        rev_tags.append(tok)
        split_at = ws_start
        if has_newline:
            break
        pos = ws_start
    if not rev_tags:
        return text, ""
    head = stripped[:split_at].rstrip()
    if not head:
        return text, ""
    return head, " ".join(reversed(rev_tags))


def _wrap_channels_quote(html_lines: list[str], plain_lines: list[str]) -> str:
    if not html_lines:
        return ""
    plain = "\n".join(plain_lines)
    expandable = len(plain) > _CHANNELS_EXPAND_CHARS or plain.count("\n") >= _CHANNELS_EXPAND_LINES
    tag = "<blockquote expandable>" if expandable else "<blockquote>"
    return f"{tag}" + "\n".join(html_lines) + "</blockquote>"


def _channels_body(link: dict | None, body: str = "", *, has_video: bool = False) -> str:
    """Render WeChat Channels (type 49/51) with clean hierarchy, expandable long captions, and safe `#` tags."""
    if link:
        source = (link.get("sourceName") or "").strip()
        dur = "" if has_video else _format_duration(link.get("durationSeconds"))
        header = f"🎬 <b>视频号 · {_esc(source)}</b>" if source else "🎬 <b>视频号</b>"
        if dur:
            header += f" ({dur})"
        title = (link.get("title") or "").strip()
        desc = (link.get("description") or "").strip()
        url = (link.get("url") or "").strip()
        if _is_channels_placeholder(title) or title == desc:
            title = ""
        if _is_channels_placeholder(desc):
            desc = ""
        if _CHANNELS_PLACEHOLDER_URL in url:
            url = ""

        quote_html: list[str] = []
        quote_plain: list[str] = []
        if title:
            norm_title = _CHANNELS_MULTI_NL_RE.sub("\n\n", _normalize_wx_text(title).strip())
            if norm_title:
                quote_plain.append(norm_title)
                quote_html.append(f"<b>{_esc(_neutralize_channels_hashtags(norm_title))}</b>")
        if desc:
            norm_desc = _CHANNELS_MULTI_NL_RE.sub("\n\n", _normalize_wx_text(desc).strip())
            if norm_desc:
                main_desc, trailing_tags = _split_channels_trailing_tags(norm_desc)
                quote_plain.append(main_desc)
                quote_html.append(_esc(_neutralize_channels_hashtags(main_desc)))
                if trailing_tags:
                    quote_plain.append(trailing_tags)
                    quote_html.append(f"<i>{_esc(_neutralize_channels_hashtags(trailing_tags))}</i>")
        quote_block = _wrap_channels_quote(quote_html, quote_plain)
        return "\n".join(p for p in (header, quote_block, _esc(url)) if p)
    lines = []
    for raw_ln in (body or "").splitlines():
        ln = raw_ln.strip()
        if not ln or _is_channels_placeholder(ln) or _CHANNELS_PLACEHOLDER_URL in ln:
            continue
        for prefix in ("[Channels video] ", "[Channels] "):
            if ln.startswith(prefix):
                ln = ln[len(prefix):].strip()
                break
        if ln:
            lines.append(ln)
    if not lines:
        return "🎬 <b>视频号</b>"
    norm_body = _CHANNELS_MULTI_NL_RE.sub("\n\n", _normalize_wx_text("\n".join(lines)).strip())
    main_body, trailing_tags = _split_channels_trailing_tags(norm_body)
    quote_plain = [main_body]
    quote_html = [_esc(_neutralize_channels_hashtags(main_body))]
    if trailing_tags:
        quote_plain.append(trailing_tags)
        quote_html.append(f"<i>{_esc(_neutralize_channels_hashtags(trailing_tags))}</i>")
    return "\n".join(("🎬 <b>视频号</b>", _wrap_channels_quote(quote_html, quote_plain)))


def format_xhs_caption(
    *,
    account: str = "",
    title: str = "",
    has_explicit_title: bool = False,
    description: str = "",
    orig_url: str = "",
    is_album: bool = False,
    sent_images: int = 0,
    total_images: int = 0,
) -> str:
    """Format a clean Telegram HTML caption for a directly extracted Xiaohongshu video or photo note."""
    author = (account or "").strip()
    header = f"📕 <b>小红书 · {_esc(author)}</b>" if author else "📕 <b>小红书</b>"

    quote_html: list[str] = []
    quote_plain: list[str] = []
    clean_title = _CHANNELS_MULTI_NL_RE.sub("\n\n", (title or "").strip())
    clean_desc = _CHANNELS_MULTI_NL_RE.sub("\n\n", (description or "").strip())
    if has_explicit_title and clean_title:
        quote_plain.append(clean_title)
        quote_html.append(f"<b>{_esc(_neutralize_channels_hashtags(clean_title))}</b>")
    if clean_desc:
        main_desc, trailing_tags = _split_channels_trailing_tags(clean_desc)
        quote_plain.append(main_desc)
        quote_html.append(_esc(_neutralize_channels_hashtags(main_desc)))
        if trailing_tags:
            quote_plain.append(trailing_tags)
            quote_html.append(f"<i>{_esc(_neutralize_channels_hashtags(trailing_tags))}</i>")
    elif not has_explicit_title and clean_title and clean_title != "小红书笔记":
        quote_plain.append(clean_title)
        quote_html.append(_esc(_neutralize_channels_hashtags(clean_title)))

    quote_block = _wrap_channels_quote(quote_html, quote_plain)
    remaining = max(0, int(total_images) - int(sent_images)) if (total_images > 0 and sent_images > 0) else 0
    footer = ""
    if remaining > 0:
        if orig_url:
            footer = f'<i>共 {total_images} 张，剩余 {remaining} 张请点 <a href="{_esc(orig_url)}">原链接</a> 查看</i>'
        else:
            footer = f"<i>共 {total_images} 张，剩余 {remaining} 张请点原链接查看</i>"
    elif is_album and orig_url:
        footer = f'<a href="{_esc(orig_url)}">🔗 原链接</a>'
    return "\n".join(p for p in (header, quote_block, footer) if p)


def _guess_image_media(data: bytes, stem: str) -> Media:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return Media(data, "image/png", f"{stem}.png")
    if data.startswith(b"GIF8"):
        return Media(data, "image/gif", f"{stem}.gif")
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return Media(data, "image/webp", f"{stem}.webp")
    return Media(data, "image/jpeg", f"{stem}.jpg")


def _msg_link(msg: dict) -> tuple[dict | None, int | None, bool]:
    """Return (link_payload, app_type, is_native_app_link) for WeChat link cards and app share texts."""
    t = msg.get("type")
    sub = msg.get("appMessageType")
    if (
        t == APP
        and sub not in (APP_CHANNELS, APP_CHANNELS_CARD, APP_GROUP_NOTE, APP_PAT, APP_SHARED_STICKER, *APP_FILE_TYPES)
        and (link := msg.get("link"))
    ):
        return link, sub, True
    if t == TEXT or (t == APP and sub == APP_QUOTE and not msg.get("link")):
        if link := cards.extract_text_link(msg.get("body")):
            return link, None, False
    return None, None, False


def _is_link_card(msg: dict) -> bool:
    return _msg_link(msg)[0] is not None


def _link_url(link: dict | None) -> str:
    if not isinstance(link, dict):
        return ""
    cands = [link.get("url")]
    if isinstance(music := link.get("music"), dict):
        cands.extend((music.get("lowUrl"), music.get("dataUrl"), music.get("lowDataUrl")))
    for raw in cands:
        url = str(raw or "").strip()
        if url.startswith(("http://", "https://")):
            return url
    return ""


def _music_summary_desc(link: dict | None) -> str:
    """Build a concise description line for music cards (49/3 & 49/76) using v4.2.0 `link.music`."""
    if not isinstance(link, dict):
        return ""
    desc = str(link.get("description") or "").strip()
    music = link.get("music")
    if not isinstance(music, dict):
        return desc
    title = str(link.get("title") or "").strip()
    singer = str(music.get("singer") or "").strip() or desc
    album = str(music.get("album") or "").strip()
    maker = str(music.get("mvMakerNickname") or "").strip()
    parts: list[str] = []
    if singer:
        parts.append(singer)
    elif maker:
        parts.append(maker)
    if album and album != title and album not in parts:
        parts.append(album)
    return " · ".join(parts) if parts else desc


def _link_buttons(link: dict | None, app_type: int | None, open_url: str | None = None,
                  *, original: bool = False) -> list | None:
    """CTA button for a link card; open_url (the reader Mini App link) replaces the raw URL.

    original=True adds the raw URL as a second button, for pages the Mini App merely opens in place (it has no
    address bar or "open in browser"), so a page that needs a real browser is still one tap away."""
    if url := _link_url(link):
        src = cards.identify_link_source(link, app_type)
        row = [Button.url(src.button_label, open_url or url)]
        if open_url and original:
            row.append(Button.url("🔗 原链接", url))
        return [row]
    return None


def _link_body(link: dict, app_type: int | None = None, *, inline_url: bool = False) -> str:
    src = cards.identify_link_source(link, app_type)
    icon = {
        "xhs": "📕", "wxmp": "📄", "bili": "📺", "zhihu": "💡",
        "douyin": "🎬", "kuaishou": "🎬", "music": "🎵", "video": "🎬",
    }.get(src.brand, "🔗")
    title = (link.get("title") or "").strip()
    desc = _music_summary_desc(link)
    url = _link_url(link)
    if title:
        head = (
            f'{icon} <a href="{_esc(url)}"><b>{_fmt_wx_text(title)}</b></a>'
            if (url and inline_url) else f"{icon} <b>{_fmt_wx_text(title)}</b>"
        )
    elif url and inline_url:
        head = f'{icon} <a href="{_esc(url)}"><b>{_esc(src.label)}</b></a>'
    else:
        head = f"{icon} <b>{_esc(src.label)}</b>"
    parts = [head]
    if desc:
        parts.append(_fmt_wx_text(desc))
    parts.append(f"<i>来自 {_esc(src.label)}</i>")
    return "\n".join(parts)


def _plain_sender(header: str) -> str:
    """Extract plain sender label from an HTML bridge header for non-HTML Telegram fields."""
    if not header:
        return ""
    s = re.sub(r"<[^>]+>", "", header).rstrip("\n")
    if s.endswith(("：", ":")):
        s = s[:-1]
    return html.unescape(s).strip()


def _location_venue(loc: dict, body: str = "", sender: str = "") -> tuple[str, str]:
    """Build (title, address) for Telegram InputMediaVenue from a WeChat location payload."""
    name = " ".join((loc.get("name") or "").split())
    address = " ".join((loc.get("address") or "").split())
    fallback_body = " ".join((body or "").split())
    coord = f"{loc['latitude']:.6f}, {loc['longitude']:.6f}"
    base_title = name or ("位置" if address else (fallback_body or "位置"))
    title = f"{sender}：{base_title}" if sender else base_title
    if address and address != base_title:
        venue_address = address
    elif fallback_body and fallback_body != base_title:
        venue_address = fallback_body
    else:
        venue_address = coord
    return title, venue_address


# agent-wechat reason codes for attachments it could not fetch
MEDIA_REASONS = {
    "unsupported_sticker_source": "这个表情没有可下载的地址（比如自定义/加密表情），agent-wechat 拿不到",
    "sticker_source_not_allowed": "表情地址不在 agent-wechat 允许的服务器上",
    "sticker_source_dns_not_public": "表情服务器解析失败",
    "sticker_dns_failed": "表情服务器解析失败",
    "media_expired": "已过期",
    "unsupported_media": "不支持",
    "unsupported_media_transport": "不支持",
    "unsupported_attachment_transport": "上游暂不支持该附件类型",
    "unsupported_media_variant": "暂不支持该媒体格式",
    "tp_media_source_not_allowed": "企业微信媒体地址不在允许的服务器上",
    "tp_media_dns_failed": "企业微信媒体服务器解析失败",
    "tp_media_dns_not_public": "企业微信媒体服务器解析失败",
    "tp_media_size_limit": "企业微信媒体文件超过大小限制",
    "tp_media_encoding_refused": "企业微信媒体响应编码不被支持",
    "tp_media_fetch_failed": "企业微信媒体下载失败",
    "media_integrity_failed": "文件校验失败",
    "media_processing_failed": "媒体解码或处理失败",
    "voice_cancelled": "对方已取消发送该语音",
    "media_cancelled": "媒体传输已取消",
    "media_queue_full": "媒体下载队列已满，请稍后重试",
    "media_job_not_retryable": "该媒体任务当前无法重试",
    "invalid_media_batch": "批量媒体请求无效",
    "media_set_too_small": "合并为一组至少需要 3 个图片或视频",
    "media_retry_admission_stopped": "批量重试已暂停，请稍后再试",
    "video_representation_mismatch": "视频版本校验不一致",
    "cdn_download_failed": "微信 CDN 下载失败",
    "media_source_changed": "源文件已变更",
    "media_identity_unavailable": "媒体标识不可用",
    "auth_required": "微信登录鉴权已失效，请重新登录",
    "transport_unavailable": "传输服务暂不可用",
    "media_service_rejected": "微信媒体服务拒绝请求",
    "channels_post_unavailable": "该视频号内容已删除、过期或设为私密",
    "channels_unsupported_media": "暂不支持该类型的视频号内容",
    "channels_route_unsupported": "当前通道不支持获取该视频号视频",
    "channels_rejected": "微信拒绝获取该视频号内容",
    "channels_media_too_large": "视频号视频超过大小限制",
    "channels_download_failed": "视频号视频下载失败",
    "channels_integrity_failed": "视频号视频校验失败",
    "channels_ticket_failed": "获取视频号凭证失败",
    "channels_page_failed": "获取视频号页面失败",
    "channels_detail_failed": "获取视频号详情失败",
    "channels_ticket_unreadable": "解析视频号凭证失败",
    "channels_page_unreadable": "解析视频号页面失败",
    "channels_detail_unreadable": "解析视频号详情失败",
    # agent-wechat v3.8.0 / v4.1.0: WXGF & image validation/decode
    "wxgf_invalid": "WXGF 图像格式无效",
    "wxgf_unsupported": "暂不支持该 WXGF 图像格式（网格平铺或 VVC 编码）",
    "wxgf_key_picture_missing": "WXGF 图像缺少关键帧",
    "wxgf_partition_missing": "WXGF 图像缺少有效数据分区",
    "wxgf_partition_limit": "WXGF 图像分区数量超出限制",
    "wxgf_decode_failed": "WXGF 图像解码失败",
    "wxgf_decoder_unavailable": "WXGF 图像解码器不可用（需安装 ffmpeg）",
    "wxgf_decode_timeout": "WXGF 图像解码超时",
    "wxgf_preview_limit": "WXGF 预览图超出大小或尺寸限制",
    "media_metadata_invalid": "媒体元数据无效，无法下载",
    "source_size_limit": "媒体源文件超出大小限制",
    "image_size_limit": "图片超出大小或尺寸限制",
    "image_decode_limit": "图片解码超出资源限制",
    "image_decode_failed": "图片解码失败",
    "image_no_frames": "图片中不包含有效帧",
    "jpeg_trailer_missing": "JPEG 图片数据不完整",
    "png_trailer_missing": "PNG 图片数据不完整",
    "gif_trailer_missing": "GIF 图片数据不完整",
    "webp_length_invalid": "WebP 图片长度校验无效",
    # agent-wechat v3.8.0: sticker source / send / preparation / sync / pack
    "unsupported_sticker_send_format": "暂不支持发送该格式的表情",
    "sticker_source_unavailable": "表情源文件不可用",
    "sticker_source_size_limit": "表情源文件超出大小限制",
    "sticker_source_changed": "表情源文件已变更",
    "sticker_source_message_mismatch": "表情源与原消息不匹配",
    "sticker_preview_size_limit": "表情预览图超出大小限制",
    "sticker_projection_conflict": "表情状态冲突，请重试",
    "sticker_archive_expansion_limit": "表情归档解压超出大小限制",
    "sticker_archive_pair_missing": "表情归档缺少配套文件",
    "sticker_response_too_large": "表情服务器响应过大",
    "sticker_content_encoding_refused": "表情响应编码不被支持",
    "sticker_preparation_not_available": "表情预处理尚未就绪",
    "sticker_preparation_expired": "表情预处理已过期，请重试",
    "sticker_preparation_not_found": "未找到对应的表情预处理记录",
    "sticker_adjustment_required": "表情需要调整尺寸或格式后才能发送",
    "sticker_input_unsupported": "不支持该表情输入格式",
    "sticker_output_size_limit": "表情转码后超出大小限制",
    "sticker_decoded_size_limit": "表情解码后尺寸超出限制",
    "sticker_frame_limit": "动态表情帧数超出限制",
    "sticker_timing_invalid": "动态表情帧间隔时间无效",
    "sticker_trim_invalid": "动态表情裁剪参数无效",
    "sticker_duration_changed": "动态表情时长发生异常变更",
    "sticker_encoder_unavailable": "表情编码器不可用",
    "sticker_encoder_timeout": "表情编码超时",
    "sticker_encoder_failed": "表情编码失败",
    "sticker_encoder_output_limit": "表情编码输出超出大小限制",
    "sticker_send_rejected": "微信拒绝发送该表情",
    "sticker_send_reply_mismatch": "表情发送回执与请求不匹配",
    "sticker_send_final_id_missing": "表情发送缺少最终消息标识",
    "invalid_sticker_send_source": "表情发送源参数无效",
    "invalid_sticker_send_identity": "表情发送标识无效",
    "invalid_sticker_cache_month": "表情缓存月份参数无效",
    "sticker_upload_rejected": "微信拒绝上传该表情",
    "sticker_upload_item_rejected": "表情上传条目被微信拒绝",
    "sticker_upload_reply_invalid": "表情上传响应无效",
    "sticker_upload_identity_mismatch": "表情上传校验标识不匹配",
    "sticker_upload_progress_invalid": "表情上传进度异常",
    "sticker_upload_offset_invalid": "表情上传分片偏移量无效",
    "sticker_cache_unreadable": "本地表情缓存无法读取",
    "sticker_submission_needs_review": "表情提交结果不明确，请先确认是否已送达",
    "sticker_revision_mismatch": "表情版本已变更，请重试",
    "sticker_readback_mismatch": "表情回读校验不一致",
    "sticker_version_unavailable": "表情版本信息不可用",
    "custom_stickers_rejected": "微信拒绝获取自定义表情列表",
    "custom_sticker_mutation_rejected": "微信拒绝修改自定义表情",
    "custom_sticker_not_found": "未找到该自定义表情",
    "custom_sticker_anchor_not_found": "未找到自定义表情定位锚点",
    "invalid_sticker_id": "表情 ID 无效",
    "invalid_sticker_ids": "表情 ID 列表无效",
    "invalid_sticker_cursor": "表情同步游标无效",
    "invalid_sticker_completion": "表情完成状态参数无效",
    "invalid_sticker_metadata": "表情元数据无效",
    "invalid_sticker_placement": "表情排序位置参数无效",
    "invalid_sticker_source": "表情来源参数无效",
    "invalid_sticker_consumer": "表情同步消费端标识无效",
    "sticker_cursor_limit": "表情同步游标超出长度限制",
    "sticker_cursor_missing": "表情同步缺少游标",
    "sticker_cursor_not_advancing": "表情同步游标未推进",
    "sticker_page_limit": "表情同步页数超出限制",
    "sticker_receipt_limit": "表情回执数量超出限制",
    "sticker_request_limit": "表情请求数量超出限制",
    "sticker_list_invalid": "表情列表响应无效",
    "sticker_metadata_limit": "表情元数据超出大小限制",
    "sticker_metadata_incomplete": "表情元数据不完整",
    "unrequested_sticker_metadata": "返回了未请求的表情元数据",
    "sticker_pack_not_eligible": "当前表情包不支持该操作",
    "sticker_pack_membership_rejected": "微信拒绝更新表情包添加状态",
    "sticker_pack_readback_mismatch": "表情包回读校验不一致",
    "sticker_pack_list_restarted": "表情包列表同步已重置，请重试",
    "sticker_pack_list_invalid": "表情包列表响应无效",
    "sticker_pack_list_rejected": "微信拒绝获取表情包列表",
    "sticker_pack_detail_rejected": "微信拒绝获取表情包详情",
    "sticker_pack_captions_rejected": "微信拒绝获取表情包文案",
    "sticker_pack_acquisition_rejected": "微信拒绝获取该表情包",
    "sticker_pack_identity_mismatch": "表情包标识不匹配",
    "sticker_pack_duplicate_item": "表情包中存在重复条目",
    "sticker_pack_item_limit": "表情包条目数量超出限制",
    "sticker_pack_item_not_found": "未找到该表情包条目",
    "sticker_pack_not_added": "尚未添加该表情包",
    "sticker_caption_duplicate_language": "表情包文案存在重复语言条目",
    "invalid_sticker_pack_id": "表情包 ID 无效",
    "invalid_sticker_pack_record": "表情包记录格式无效",
    "invalid_sticker_pack_scalar": "表情包字段值无效",
    "invalid_sticker_pack_locator": "表情包定位参数无效",
    # agent-wechat v3.8.0: ProfileError codes
    "profile_invalid": "微信本地数据目录无效",
    "profile_snapshot_required": "需要先创建本地数据快照",
    "profile_snapshot_unavailable": "本地数据快照不可用",
    "profile_source_changed": "本地数据文件已变更",
    "profile_file_unsupported": "不支持该本地数据文件类型",
    "profile_resource_limit": "读取本地数据超出资源限制",
    "profile_keys_missing": "缺少本地数据库密钥配置",
    "profile_keys_insecure": "本地数据库密钥文件权限不安全",
    "profile_keys_invalid": "本地数据库密钥格式无效",
    "profile_account_mismatch": "本地数据与当前登录账号不匹配",
    "profile_key_unavailable": "无法获取本地数据库密钥",
    "profile_key_mismatch": "本地数据库密钥不匹配",
    "profile_database_open_failed": "打开本地微信数据库失败",
    "profile_sqlcipher_unavailable": "当前环境缺少 SQLCipher 支持",
    "profile_schema_unsupported": "不支持当前版本的本地数据库结构",
    "profile_writes_unsupported": "本地数据库只读，不支持写入",
    "profile_invalid_cursor": "本地数据查询游标无效",
    "profile_cursor_expired": "本地数据查询游标已过期",
    "profile_invalid_query": "本地数据查询参数无效",
    "profile_not_cached": "该内容未缓存在本地数据中",
    "profile_image_quality_unavailable": "本地未缓存该清晰度的图片",
    "profile_image_key_unavailable": "无法获取本地图片解密密钥",
    "profile_invalid_dat": "本地加密图片文件无效",
    "profile_invalid_metadata": "本地数据元信息无效",
    "profile_io_failed": "读取本地微信数据文件失败",
    "profile_database_failed": "查询本地微信数据库失败",
    # agent-wechat v4.4.0 (#1148): retryable profile write-contention code
    "profile_busy": "微信资料正在同步写入，请稍后重试",
    "profile_unavailable": "微信资料暂时不可读，请稍后再试",
    # agent-wechat v3.8.0: other media codes
    "file_reservation_needs_review": "文件预留状态不明确，请稍后确认",
    "media_authorization_changed": "媒体访问权限已变更，请重试",
    # agent-wechat v3.9.0: contact card send & avatar codes
    "invalid_contact_card_request": "名片发送参数无效",
    "unsupported_contact_card_target": "暂不支持发送该类型联系人的名片（仅支持微信好友、公众号或本人）",
    "contact_not_found": "找不到该微信联系人",
    "contact_card_avatar_unavailable": "无法获取该名片头像",
    # agent-wechat v3.9.0: message forwarding (`POST /forwards`) codes
    "invalid_forward_request": "转发请求参数无效",
    "unsupported_forward_message_type": "包含暂不支持转发的消息类型（如语音条、通话记录、系统提示或企微名片）",
    "unsupported_combine_message_type": "包含不支持合并转发的消息（如微信名片或缺少有效 MD5 的表情仅支持逐条转发）",
    "forward_disabled": "该消息被微信限制禁止转发",
    "forward_not_found": "找不到该转发操作记录",
    "forward_source_thread_mismatch": "所选消息不属于当前微信会话",
    "message_recalled": "所选消息已被撤回，无法转发",
    "forward_media_unavailable": "所选消息的媒体附件无法获取或已过期，无法转发",
    "forward_operation_interrupted": "转发操作因守护进程重启或连接中断而中止，请先在手机微信确认后再决定是否重试",
    "forward_step_projected_externally": "转发结果已同步",
    # agent-wechat v4.0.0: file upload reconciliation, chat-history item media, 49/8 stickers, pats & HTTP error codes
    "file_upload_pending": "对方仍在上传该文件，请稍候",
    "chat_history_item_required": "聊天记录中的附件需按条目分别获取",
    "chat_history_item_not_found": "聊天记录中找不到该条目",
    "unsupported_application_media": "该消息暂不支持下载附件",
    "service_stopping": "agent-wechat 服务正在停止或重启，请稍后重试",
    "session_superseded": "微信登录会话已更新，请稍后重试",
    "push_session_superseded": "微信连接状态已更新，请稍后重试",
    "authorization_generation_changed": "微信登录状态已变更，请重试",
    "completed_upload_retry_not_admitted": "该上传任务当前不可复用重试",
    "media_disconnected": "微信连接已断开，请确认登录后重试",
    "media_server_id_missing": "缺少语音服务端标识，无法下载",
    "media_voice_length_missing": "语音缺少时长元数据，无法下载",
    "read_notification_boundary_unavailable": "当前会话暂无可标记已读的消息",
    "profile_format_key_required": "agent-wechat 缺少本地数据格式密钥配置",
    "invalid_pat_request": "拍一拍请求参数无效",
    "pat_reference_unavailable": "对方在该会话暂无历史消息，无法拍一拍",
    "invalid_group_note_request": "群接龙参数无效（仅支持普通微信群，条目需为单行且不能包含 ]]>）",
    "group_note_unavailable": "找不到该群接龙记录，或原接龙格式不完整无法继续参与",
    "group_note_send_pending": "上一条群接龙还在发送中，请稍候再试",
    # agent-wechat v4.1.0: group QR, contact labels, transfers, favorites, moments
    "group_qr_code_unavailable": "暂时无法获取该群二维码，请稍后再试",
    "contact_label_id_invalid": "联系人标签 ID 无效",
    "contact_label_id_repeated": "联系人标签列表包含重复项",
    "contact_label_name_empty": "标签名称不能为空",
    "contact_label_name_invalid_character": "标签名称包含不允许的字符",
    "contact_label_name_taken": "已存在同名联系人标签",
    "contact_label_name_too_long": "标签名称过长",
    "contact_label_not_found": "找不到该联系人标签",
    "transfer_status_unavailable": "暂时无法向微信查询转账状态，未执行收退操作，请稍后重试",
    "transfer_target_unavailable": "该消息不是当前可处理的待收款转账",
    "real_name_required": "当前微信账号未完成微信支付实名认证，无法操作转账",
    "favorite_not_found": "找不到该收藏条目",
    "favorite_tag_not_found": "找不到该收藏标签",
    "invalid_favorite_tag": "收藏标签名称无效",
    "invalid_favorite_type": "收藏类型参数无效",
    "favorite_change_rejected": "微信拒绝了此次收藏修改",
    "favorite_change_uncertain": "收藏修改未收到微信确认，已停止重试，下次同步将显示最新结果",
    "invalid_moments_request": "朋友圈查询参数无效",
    "moment_not_found": "找不到该条朋友圈动态",
    "moment_media_unavailable": "该朋友圈媒体不可用或尚未缓存",
    "moments_media_download_failed": "朋友圈媒体下载失败",
    "moments_media_integrity_failed": "朋友圈媒体校验失败",
    "moments_media_key_missing": "缺少朋友圈媒体解密密钥",
    "moments_media_source_invalid": "朋友圈媒体地址无效",
    "moments_media_source_not_allowed": "朋友圈媒体地址不在允许的服务器上",
    "moments_media_too_large": "朋友圈媒体超出大小限制",
    "moments_rejected": "微信拒绝读取朋友圈",
    "moments_reply_invalid": "朋友圈响应解析失败",
    "moments_request_failed": "读取朋友圈失败，请稍后重试",
    # agent-wechat v4.2.0: favorites add, moments interactions, WeCom contacts
    "invalid_favorite_text": "收藏文本不能为空或超过大小限制",
    "favorite_media_upload_failed": "上传媒体到微信收藏失败",
    "favorite_media_unavailable": "该消息的媒体附件不可用，无法收藏",
    "unsupported_favorite_message_type": "暂不支持收藏该类型的消息",
    "moment_comment_not_deletable": "该朋友圈评论暂时无法删除",
    "moment_comment_not_found": "找不到该条朋友圈评论",
    "moment_comment_not_own": "只能删除自己发表的评论",
    "moment_reply_not_allowed": "无法回复非好友发表的评论",
    "moments_profile_refused": "本地资料库拒绝写入该朋友圈状态",
    "wecom_labels_unsupported": "企业微信联系人不支持设置标签",
    "wecom_privacy_unsupported": "企业微信联系人不支持该朋友权限设置",
    "wecom_context_required": "查找该企业微信联系人需要所在群上下文",
    "wecom_contact_required": "指定群聊上下文时仅支持查找企业微信联系人",
    # agent-wechat v4.5.0: Favorites media downloads, rich notes & Channels streaming
    "favorite_item_not_found": "找不到该收藏附件条目",
    "favorite_media_too_large": "收藏附件超过微信 200 MB 大小限制",
    "favorite_note_changed": "该收藏笔记正在被其他操作修改，请刷新后重试",
    "favorite_note_item_not_found": "保留的收藏笔记附件不存在",
    "favorite_note_media_limit": "单篇收藏笔记最多支持 30 个媒体附件",
    "invalid_favorite_note": "收藏笔记内容或附件格式无效",
    "channels_range_not_satisfiable": "视频分段范围无效",
    # agent-wechat v4.6.0: on-demand video Range streaming & image limits
    "media_not_available": "该媒体暂不可用或尚未缓存",
    "unsupported_image_size": "图片尺寸超出支持范围",
    "unsupported_image_variant": "暂不支持该图片格式或规格",
    # agent-wechat v4.9.0: quoted media/voice/sticker/batch sends & single-ID quote refs (#1293, #1302)
    "invalid_quote_reference": "引用消息参数无效",
    "invalid_quote_request": "引用消息请求无效",
    "unsupported_quote_send_kind": "当前消息类型不支持引用回复",
    "unsupported_quote_type": "暂不支持引用该类型的消息",
    "quote_content_unavailable": "被引用消息内容不可用",
    "quote_sender_unavailable": "被引用消息发送者信息不可用",
    "quote_target_ambiguous": "匹配到多条相同的被引用消息",
    "quote_target_mismatch": "被引用消息标识不匹配",
    "quote_target_unavailable": "找不到被引用消息或该消息不可引用",
    # agent-wechat v4.14.0: partial-text quoted replies (#1368)
    "invalid_quote_partial_text": "部分引用文本内容无效",
    "quote_partial_text_ambiguous": "部分引用文本在原消息中出现多次，无法唯一定位",
    "quote_partial_text_not_found": "原消息中未找到该部分引用文本",
    "quote_partial_text_unsupported": "当前被引用消息或回复类型不支持部分文本引用",
    # agent-wechat v4.15.0: recall eligibility/window, article blocked, idempotency expiry & native voice transcription
    "recall_window_expired": "已超过微信撤回时限（普通消息 2 分钟、文件 3 小时）",
    "not_eligible": "该类消息或会话不支持微信撤回",
    "idempotency_key_expired": "操作幂等键已过期，请重新操作",
    "article_blocked": "微信拦截了该文章页面，无法打开",
    "voice_audio_unavailable": "语音音频暂不可用，无法转文字",
    "voice_message_required": "该消息不是语音消息，无法转文字",
    "voice_transcription_failed": "微信语音转文字失败，请稍后重试",
    "voice_transcription_timeout": "微信语音转文字超时，请稍后重试",
    # agent-wechat v4.15.0 (#1441): native message translation
    "invalid_translation_language": "微信不支持翻译为该目标语言",
    "translation_not_needed": "该消息已经是目标语言，无需翻译",
    "voice_transcript_required": "请先将该语音转为文字后再翻译",
    "translation_text_required": "该消息没有可翻译的文字内容",
    "translation_text_too_long": "消息文本过长（超过 16 KiB），无法翻译",
    "translation_failed": "微信消息翻译失败，请稍后重试",
    "message_not_found": "找不到对应的微信消息",
    "invalid_location_request": "位置消息参数无效（坐标超范围或地点名称无效）",
    "contact_remark_image_not_set": "该联系人尚未设置备注图片",
    "contact_remark_image_unavailable": "暂时无法获取备注图片，请稍后重试",
    "contact_remark_image_update_failed": "更新备注图片失败，请稍后重试",
    "invalid_contact_remark_image": "备注图片格式无效或超过 10 MB 大小限制",
    "group_change_rejected": "微信拒绝了此群管理操作（通常仅群主可操作）",
    "group_change_uncertain": "群管理操作未收到微信确认，请重试",
    "group_member_not_found": "该成员不在当前群聊中",
    "group_pin_id_invalid": "群置顶 ID 无效",
    "group_pin_limit_reached": "当前群置顶已达 5 条上限",
    "group_pin_not_found": "找不到该条群置顶",
    "group_pin_rejected": "微信拒绝了此次群置顶操作",
    "group_pin_uncertain": "群置顶操作未收到微信确认，请重试",
    "group_pin_unsupported_message": "该消息类型暂不支持群置顶",
    "group_pins_unavailable": "暂时无法获取群置顶列表，请稍后重试",
}

WX_TYPE_NAMES = {
    37: "好友验证请求",
    42: "名片",
    50: "语音/视频通话",
    66: "企业微信名片",
    67: "企业微信客服名片",
    10002: "系统通知",
}

APP_TYPE_NAMES = {
    1: "文本分享",
    3: "音乐",
    4: "视频链接",
    5: "链接",
    6: "文件",
    8: "表情",
    17: "实时位置共享",
    19: "聊天记录",
    24: "收藏笔记",
    33: "小程序",
    36: "小程序",
    40: "聊天记录",
    50: "视频号名片",
    51: "视频号",
    53: "群接龙",
    57: "引用消息",
    62: "拍一拍",
    63: "视频号直播",
    74: "文件上传中",
    76: "音乐视频",
    87: "群公告",
    130: "文件",
    131: "文件上传中",
    2000: "转账",
    2001: "红包",
    2002: "亲属卡",
    2011: "转账",
}


def _is_openim(wx_id: str | None) -> bool:
    """True for WeCom contacts (`…@openim`) and WeCom customer service (`…@kefu.openim`)."""
    return bool(wx_id) and wx_id.rsplit("@", 1)[-1].endswith("openim")


def _media_failure_text(msg: dict, reason: str) -> str:
    """The `[图片，无法获取：…]` notice for an attachment that could not be fetched (escaped HTML)."""
    t = msg.get("type")
    label = "表情" if is_sticker_message(msg) else {IMAGE: "图片", VIDEO: "视频", VOICE: "语音"}.get(t, "文件")
    if t == APP and msg.get("appMessageType") in APP_FILE_TYPES:
        name = ((msg.get("link") or {}).get("title") or msg.get("body") or "").strip()
        if name:
            label += f"「{name}」"
    why = MEDIA_REASONS.get(reason, reason)
    return f"[{_esc(label)}，无法获取：{_esc(why)}]"


_CHAT_HISTORY_PREFIX = "[Chat History]"
_CHAT_HISTORY_UNAVAILABLE = "[Chat History unavailable]"
_CHAT_HISTORY_UNAVAILABLE_ZH = "<i>（合并转发聊天记录暂不可用，加载成功后将自动更新，也可在手机微信查看）</i>"
_HISTORY_TAG_ZH = {
    "[Sticker]": "[动画表情]",
    "[Image]": "[图片]",
    "[Photo]": "[图片]",
    "[Video]": "[视频]",
    "[Voice]": "[语音]",
    "[File]": "[文件]",
    "[Location]": "[位置]",
    "[Link]": "[链接]",
    "[Music]": "[音乐]",
    "[Mini Program]": "[小程序]",
    "[Channels]": "[视频号]",
    "[Channels Live]": "[视频号直播]",
    "[Note]": "[收藏笔记]",
    "[App Message]": "[应用消息]",
    "[Chat History]": "[聊天记录]",
}
_HISTORY_KIND_LABELS = {
    "image": "图片",
    "voice": "语音",
    "video": "视频",
    "link": "链接",
    "location": "位置",
    "music": "音乐",
    "file": "文件",
    "contact_card": "名片",
    "chat_history": "聊天记录",
    "mini_program": "小程序",
    "note": "收藏笔记",
    "channels": "视频号",
    "channels_live": "视频号直播",
    "sticker": "动画表情",
}


def format_byte_size(num_bytes: int | None) -> str:
    """Format a non-negative byte length into a concise human-readable string."""
    if not isinstance(num_bytes, int) or isinstance(num_bytes, bool) or num_bytes < 0:
        return ""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        kb = num_bytes / 1024
        return f"{kb:.0f} KB" if kb >= 100 else f"{kb:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        mb = num_bytes / (1024 * 1024)
        return f"{mb:.0f} MB" if mb >= 100 else f"{mb:.1f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


def format_history_item_body(body: str | None) -> str:
    """Normalize upstream English bracket tags & WeChat Channels upgrade placeholders in 49/19 items."""
    raw = (body or "").rstrip("\n")
    if not raw:
        return ""
    stripped = raw.strip()
    if _is_channels_placeholder(stripped):
        return "[视频号]"
    if "\n" not in stripped:
        if mapped := _HISTORY_TAG_ZH.get(stripped):
            return mapped
        for eng, zh in _HISTORY_TAG_ZH.items():
            if stripped.startswith(eng + " "):
                return zh + stripped[len(eng):]
    return raw


@dataclass
class ChatHistoryItem:
    """One structured item from `agent-wechat` v4.0.0's `NativeMessage.chatHistory.items`."""

    item_id: str = ""
    kind: str = "text"
    data_type: int | None = None
    sender: str = ""
    sender_id: str = ""
    sent_at: str = ""
    sent_at_text: str = ""
    title: str = ""
    text: str = ""
    source_name: str = ""
    file_ext: str = ""
    advertised_size: int | None = None
    duration_seconds: int | None = None
    url: str = ""
    nested_items: list[ChatHistoryItem] = field(default_factory=list)
    unavailable: str = ""

    @property
    def is_nested(self) -> bool:
        return self.kind == "chat_history" or bool(self.nested_items) or bool(self.unavailable)

    @property
    def nested_title(self) -> str:
        return (self.title or "聊天记录") if self.is_nested else ""

    @property
    def nested_note(self) -> str:
        if self.unavailable == "depth_limit":
            return "嵌套聊天记录超出层级上限"
        if self.unavailable == "unreadable":
            return "嵌套聊天记录暂不可用"
        return ""

    @property
    def has_media(self) -> bool:
        return self.kind in ("image", "video", "file") and bool(self.item_id)

    def display_body(self) -> str:
        """Render this item into concise Chinese text (used for card previews, quotes, and text fallbacks)."""
        k = self.kind
        if k == "chat_history" or self.is_nested:
            t = self.title.strip()
            return f"[聊天记录] {t}" if t else "[聊天记录]"
        if k == "text":
            return format_history_item_body(self.text or self.title)
        if k == "image":
            return "[图片]"
        if k == "sticker":
            return "[动画表情]"
        if k == "voice":
            return "[语音]"
        if k == "video":
            dur = _format_duration(self.duration_seconds)
            return f"[视频] {dur}" if dur else "[视频]"
        if k == "file":
            name = self.title.strip() or self.text.strip()
            return f"[文件] {name}" if name else "[文件]"
        if k == "link":
            detail = self.title.strip() or self.text.strip() or self.url.strip()
            return f"[链接] {detail}" if detail else "[链接]"
        if k == "location":
            parts = [p for p in (self.title.strip(), self.text.strip()) if p]
            detail = " ".join(dict.fromkeys(parts))
            return f"[位置] {detail}" if detail else "[位置]"
        if k == "channels":
            cand_t = self.title.strip()
            if cand_t and _is_channels_placeholder(cand_t):
                cand_t = ""
            cand_x = self.text.strip()
            if cand_x and _is_channels_placeholder(cand_x):
                cand_x = ""
            cand = cand_x or cand_t or self.source_name.strip()
            return f"[视频号] {cand}" if cand else "[视频号]"
        if k in _HISTORY_KIND_LABELS:
            label = _HISTORY_KIND_LABELS[k]
            detail = self.title.strip() or self.text.strip()
            if detail and _is_channels_placeholder(detail):
                detail = ""
            return f"[{label}] {detail}" if detail else f"[{label}]"
        raw = self.text.strip() or self.title.strip()
        return format_history_item_body(raw) if raw else "[消息]"


@dataclass
class ParsedChatHistory:
    title: str
    items: list[ChatHistoryItem] = field(default_factory=list)
    description: str = ""
    unavailable: bool = False
    truncated: bool = False

    def preview_lines(self, max_items: int = 4) -> list[str]:
        """Plain-text preview lines (with WeChat emojis converted) for card images and quotes."""
        out: list[str] = []
        for item in self.items:
            if len(out) >= max_items:
                break
            sender = replace_wx_emojis(item.sender).strip()
            if item.is_nested:
                val = f"[聊天记录] {replace_wx_emojis(item.nested_title).strip()}"
            else:
                norm_body = item.display_body()
                first_line = replace_wx_emojis(norm_body).splitlines()[0].strip() if norm_body else ""
                val = first_line or "[消息]"
            out.append(f"{sender}: {val}" if sender else val)
        if not out and self.description:
            for raw in replace_wx_emojis(self.description).splitlines():
                s = raw.strip()
                if s:
                    if ": " in s:
                        head, tail = s.split(": ", 1)
                        out.append(f"{head}: {format_history_item_body(tail)}")
                    else:
                        out.append(format_history_item_body(s))
                if len(out) >= max_items:
                    break
        return out


def _clean_opt_int(val: object) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    return None


def _parse_chat_history_item(raw: dict) -> ChatHistoryItem:
    kind = str(raw.get("kind") or "other").strip() or "other"
    nested_raw = raw.get("items")
    nested = [
        _parse_chat_history_item(child)
        for child in (nested_raw if isinstance(nested_raw, list) else ())
        if isinstance(child, dict)
    ]
    return ChatHistoryItem(
        item_id=str(raw.get("id") or "").strip(),
        kind=kind,
        data_type=_clean_opt_int(raw.get("dataType")),
        sender=str(raw.get("senderName") or "").strip(),
        sender_id=str(raw.get("senderId") or "").strip(),
        sent_at=str(raw.get("sentAt") or "").strip(),
        sent_at_text=str(raw.get("sentAtText") or "").strip(),
        title=str(raw.get("title") or "").strip(),
        text=str(raw.get("text") or "").rstrip("\n"),
        file_ext=str(raw.get("fileExtension") or "").strip(),
        advertised_size=_clean_opt_int(raw.get("advertisedByteLength")),
        duration_seconds=_clean_opt_int(raw.get("durationSeconds")),
        url=str(raw.get("url") or "").strip(),
        nested_items=nested,
        unavailable=str(raw.get("unavailable") or "").strip(),
    )


def _apply_channels_source_meta(item: ChatHistoryItem, src: dict) -> None:
    """Fill missing or placeholder Channels metadata on `item` from saved `sources` metadata."""
    ch = src.get("channels") if isinstance(src.get("channels"), dict) else {}
    author = str(ch.get("author") or "").strip()
    title = str(ch.get("title") or "").strip()
    desc = str(ch.get("description") or "").strip()
    dur = _clean_opt_int(ch.get("durationSeconds"))
    if title and _is_channels_placeholder(title):
        title = ""
    if desc and _is_channels_placeholder(desc):
        desc = ""
    if not (author or title or desc):
        preview = str(src.get("preview") or "").strip()
        cand = preview.removeprefix("🎬").strip()
        if cand and cand != "[视频号]" and not _is_channels_placeholder(cand):
            if cand.startswith("视频号 · "):
                author = cand[len("视频号 · "):].strip()
            else:
                desc = cand
    if author and not item.source_name:
        item.source_name = author
    if title and (not item.title or _is_channels_placeholder(item.title)):
        item.title = title
    if desc and (not item.text or _is_channels_placeholder(item.text)):
        item.text = desc
    if dur and dur > 0 and not item.duration_seconds:
        item.duration_seconds = dur


def enrich_history_items_from_sources(items: list[ChatHistoryItem], sources: list[dict]) -> None:
    """Enrich structured `ChatHistoryItem`s (e.g. Channels metadata stripped by upstream 49/19) from `sources`."""
    if not items or not sources or len(items) != len(sources):
        return
    for it, src in zip(items, sources, strict=True):
        if isinstance(src, dict) and it.kind == "channels":
            _apply_channels_source_meta(it, src)


def history_items_from_sources(sources: list[dict]) -> list[ChatHistoryItem]:
    """Build synthetic `ChatHistoryItem`s from Telegram-side combine-forward source metadata before daemon fetch."""
    items: list[ChatHistoryItem] = []
    for idx, s in enumerate(sources or ()):
        if not isinstance(s, dict):
            continue
        item_id = str(idx)
        t = s.get("type")
        sub = s.get("appMessageType")
        sender = str(s.get("senderName") or "").strip()
        sender_id = str(s.get("senderId") or "").strip()
        sent_at = str(s.get("createdAt") or "").strip()
        preview = str(s.get("preview") or "").strip()
        if t == IMAGE:
            items.append(ChatHistoryItem(
                item_id=item_id, kind="image", sender=sender, sender_id=sender_id, sent_at=sent_at,
            ))
        elif t == VIDEO:
            items.append(ChatHistoryItem(
                item_id=item_id, kind="video", sender=sender, sender_id=sender_id, sent_at=sent_at,
            ))
        elif t == VOICE:
            items.append(ChatHistoryItem(
                item_id=item_id, kind="voice", sender=sender, sender_id=sender_id, sent_at=sent_at,
            ))
        elif is_sticker_message(s):
            items.append(ChatHistoryItem(
                item_id=item_id, kind="sticker", sender=sender, sender_id=sender_id, sent_at=sent_at,
            ))
        elif t == LOCATION:
            loc_text = preview.removeprefix("📍").strip()
            items.append(ChatHistoryItem(
                item_id=item_id, kind="location", sender=sender, sender_id=sender_id, sent_at=sent_at, text=loc_text,
            ))
        elif t == APP and sub in APP_FILE_TYPES:
            fname = preview.removeprefix("[文件]").strip()
            items.append(ChatHistoryItem(
                item_id=item_id, kind="file", sender=sender, sender_id=sender_id, sent_at=sent_at, title=fname,
            ))
        elif t == APP and sub == APP_CHANNELS:
            ch_item = ChatHistoryItem(
                item_id=item_id, kind="channels", sender=sender, sender_id=sender_id, sent_at=sent_at,
            )
            _apply_channels_source_meta(ch_item, s)
            items.append(ch_item)
        elif t == APP and sub in (APP_FORWARDED, APP_BIG_XML):
            ntitle = preview.removeprefix("📜").strip().removeprefix("聊天记录").lstrip(" ·").strip() or "聊天记录"
            items.append(ChatHistoryItem(
                item_id=item_id, kind="chat_history", sender=sender, sender_id=sender_id, sent_at=sent_at, title=ntitle,
            ))
        else:
            items.append(ChatHistoryItem(
                item_id=item_id, kind="text", sender=sender, sender_id=sender_id, sent_at=sent_at, text=preview,
            ))
    return items


def _strip_chat_history_tag(line: str) -> tuple[bool, str]:
    s = line.strip()
    if s == _CHAT_HISTORY_PREFIX:
        return True, ""
    if s.startswith(_CHAT_HISTORY_PREFIX + " "):
        return True, s[len(_CHAT_HISTORY_PREFIX) + 1:].strip()
    return False, s


def parse_chat_history(msg_or_history: dict | None) -> ParsedChatHistory:
    """Parse `agent-wechat` v4.0.0's structured `NativeMessage.chatHistory` payload."""
    if not isinstance(msg_or_history, dict):
        return ParsedChatHistory(title="聊天记录", unavailable=True)

    if isinstance(msg_or_history.get("chatHistory"), dict):
        ch = msg_or_history["chatHistory"]
    elif isinstance(msg_or_history.get("items"), list) and "type" not in msg_or_history:
        ch = msg_or_history
    else:
        body = str(msg_or_history.get("body") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        title = "聊天记录"
        desc = ""
        if body and body != _CHAT_HISTORY_UNAVAILABLE:
            if body.endswith(_CHAT_HISTORY_UNAVAILABLE):
                body = body[:-len(_CHAT_HISTORY_UNAVAILABLE)].rstrip("\n")
            lines = body.split("\n")
            has_tag, head = _strip_chat_history_tag(lines[0])
            if has_tag:
                if head:
                    title = head
                desc = "\n".join(x for x in lines[1:] if x.strip()).strip()
            else:
                desc = body.strip()
        return ParsedChatHistory(title=title, description=desc, unavailable=True)

    title = str(ch.get("title") or "").strip() or "聊天记录"
    truncated = bool(ch.get("truncated"))
    raw_items = ch.get("items")
    items = [
        _parse_chat_history_item(it)
        for it in (raw_items if isinstance(raw_items, list) else ())
        if isinstance(it, dict)
    ]
    return ParsedChatHistory(title=title, items=items, unavailable=False, truncated=truncated)


def _render_history_items_html(items: list[ChatHistoryItem], depth: int = 0) -> list[str]:
    pad = "  " * depth
    lines: list[str] = []
    for item in items:
        sender_html = f"<b>{_fmt_wx_text(item.sender)}</b>：" if item.sender else ""
        if item.is_nested:
            lines.append(f"{pad}{sender_html}📜 <b>{_fmt_wx_text(item.nested_title)}</b>")
            if item.nested_items:
                lines.extend(_render_history_items_html(item.nested_items, depth + 1))
            if item.nested_note:
                lines.append(f"{pad}  <i>（{_esc(item.nested_note)}）</i>")
        elif item.kind == "link" and item.url.startswith(("http://", "https://")):
            label = item.title.strip() or item.url.strip()
            lines.append(f'{pad}{sender_html}[链接] <a href="{_esc(item.url)}">{_fmt_wx_text(label)}</a>')
        elif item.kind == "file":
            fname = item.title.strip() or item.text.strip()
            size_txt = format_byte_size(item.advertised_size)
            suffix = f" ({size_txt})" if size_txt else ""
            body_txt = f"[文件] {fname}{suffix}" if fname else f"[文件]{suffix}"
            lines.append(f"{pad}{sender_html}{_fmt_wx_text(body_txt)}")
        else:
            body_html = _fmt_wx_text(item.display_body())
            if "\n" in body_html and pad:
                body_html = body_html.replace("\n", "\n" + pad)
            lines.append(f"{pad}{sender_html}{body_html}")
    return lines


def _history_head_html(parsed: ParsedChatHistory, *, suffix: str = "") -> str:
    count_tag = f"（共 {len(parsed.items)} 条）" if (parsed.items and not suffix) else suffix
    if parsed.title and parsed.title != "聊天记录":
        return f"📜 聊天记录\n<b>{_fmt_wx_text(parsed.title)}</b>{count_tag}"
    return f"📜 聊天记录{count_tag}"


def format_chat_history_compact(parsed: ParsedChatHistory) -> str:
    """Short HTML summary used when a Mini App viewer button is attached without a PNG card."""
    head = _history_head_html(parsed)
    previews = parsed.preview_lines(max_items=4)
    parts = [head]
    if previews:
        parts.append("<blockquote>" + "\n".join(_esc(line) for line in previews) + "</blockquote>")
    if parsed.unavailable:
        parts.append(_CHAT_HISTORY_UNAVAILABLE_ZH)
    return "\n".join(parts)


def format_chat_history_chunks(
    parsed: ParsedChatHistory,
    *,
    header: str = "",
    prefix: str = "",
    limit: int = TG_TEXT_LIMIT,
) -> list[str]:
    """Render chat history with balanced `<blockquote expandable>` blocks across Telegram chunks."""
    title_line = _history_head_html(parsed)
    if parsed.unavailable:
        desc_html = f"\n<blockquote>{_fmt_wx_text(parsed.description)}</blockquote>" if parsed.description else ""
        return _chunks(f"{header}{prefix}{title_line}{desc_html}\n{_CHAT_HISTORY_UNAVAILABLE_ZH}", limit)

    item_lines = _render_history_items_html(parsed.items)
    if not item_lines and parsed.description:
        item_lines = [_fmt_wx_text(line) for line in parsed.description.split("\n")]
    if parsed.truncated:
        item_lines.append("<i>（聊天记录过长已截断，完整内容请在手机微信查看）</i>")
    if not item_lines:
        return [f"{header}{prefix}{title_line}"]

    open_tag = "<blockquote expandable>"
    close_tag = "</blockquote>"
    first_head = f"{header}{prefix}{title_line}\n"
    cont_head = f"{_history_head_html(parsed, suffix='（续）')}\n"
    first_overhead = tghtml.utf16_len(first_head) + len(open_tag) + len(close_tag)
    cont_overhead = tghtml.utf16_len(cont_head) + len(open_tag) + len(close_tag)
    min_body = min(200, max(20, limit // 2))

    chunks: list[str] = []
    cur_lines: list[str] = []
    cur_len = 0

    def _cur_max_body() -> int:
        overhead = first_overhead if not chunks else cont_overhead
        return max(min_body, limit - overhead)

    def flush() -> None:
        nonlocal cur_lines, cur_len
        if not cur_lines:
            return
        head = first_head if not chunks else cont_head
        chunks.append(f"{head}{open_tag}" + "\n".join(cur_lines) + close_tag)
        cur_lines = []
        cur_len = 0

    for line in item_lines:
        max_body = _cur_max_body()
        # Guard against a single huge item exceeding max_body (counted in Telegram UTF-16 code units).
        sub_lines = _chunks(line, max_body) if tghtml.utf16_len(line) > max_body else [line]
        for sub in sub_lines:
            max_body = _cur_max_body()
            sub_len = tghtml.utf16_len(sub)
            add_len = sub_len + (1 if cur_lines else 0)
            if cur_lines and cur_len + add_len > max_body:
                flush()
            cur_lines.append(sub)
            cur_len += sub_len + (1 if len(cur_lines) > 1 else 0)
    flush()
    return chunks or [f"{header}{prefix}{title_line}"]


def _unsupported_label(t: int | None, sub: int | None) -> str:
    if t == APP and sub in APP_TYPE_NAMES:
        return f"[暂不支持的微信消息：{APP_TYPE_NAMES[sub]} ({t}/{sub})]"
    if t != APP and t in WX_TYPE_NAMES:
        return f"[暂不支持的微信消息：{WX_TYPE_NAMES[t]} ({t})]"
    return f"[暂不支持的微信消息类型 {t}/{sub}]"


def _avatar_photo(data: bytes, size: int = 512) -> bytes:
    """WeChat hands out small avatars (~132 px) that Telegram rejects as a chat photo
    (PhotoCropSizeSmallError), so centre-crop to a square and scale up to size x size JPEG."""
    from PIL import Image
    from .mem import configure_pil_plugins
    configure_pil_plugins()
    if data.startswith(b"wxgf"):  # WeChat's own HEVC-based format, which Pillow can't read
        if not (ffmpeg := stickers.find_ffmpeg()):
            raise ValueError("avatar is in WeChat's wxgf format and ffmpeg is not installed")
        im = stickers.wxgf_to_image(data, ffmpeg)
    else:
        try:
            im = Image.open(io.BytesIO(data))
            im.load()
        except Exception as e:
            raise ValueError(f"avatar is not a readable image (starts with {data[:8]!r})") from e
    w, h = im.size
    side = min(w, h)
    im = im.crop(((w - side) // 2, (h - side) // 2, (w - side) // 2 + side, (h - side) // 2 + side))
    if side < size:
        im = im.resize((size, size), Image.LANCZOS)
    out = io.BytesIO()
    stickers.on_white(im).save(out, "JPEG", quality=92)
    return out.getvalue()


WX_IMAGE_MAX_BYTES = 26_214_383
WX_JPEG_MAX_EDGE = 8192
WX_JPEG_MAX_PIXELS = 64_000_000
WX_OTHER_IMAGE_MAX_EDGE = 4096
WX_OTHER_IMAGE_MAX_PIXELS = 16_777_216
_IMAGE_EXT_MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
    ".tif": "image/tiff", ".tiff": "image/tiff", ".heic": "image/heic",
    ".heif": "image/heif", ".avif": "image/avif",
}
_GENERIC_MIMES = frozenset({
    "",
    "application/octet-stream",
    "binary/octet-stream",
    "application/binary",
    "application/x-octet-stream",
    "application/force-download",
    "application/unknown",
    "unknown/unknown",
})
_GENERIC_EXTS = frozenset({"", ".bin", ".tmp", ".dat", ".img", ".image"})
_HEIF_AVIF_BRANDS = frozenset({
    b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs",
    b"mif1", b"msf1", b"avif", b"avis",
})
_DIRECT_IMAGE_FORMATS: dict[str, tuple[str, tuple[str, ...]]] = {
    "PNG": ("image/png", (".png",)),
    "WEBP": ("image/webp", (".webp",)),
    "GIF": ("image/gif", (".gif",)),
}


def _filename_ext(name: str | None) -> str:
    """Return a lowercase extension (e.g. `.jpg`) from `name`, ignoring dots in dates/labels."""
    if not name:
        return ""
    ext = os.path.splitext(name)[1].lower()
    if ext and len(ext) <= 9 and ext[1:].isalnum() and not ext[1:].isdigit():
        return ext
    return ""


def _read_magic_head(data: bytes, path: str | None, n: int = 32) -> bytes:
    if path is not None:
        try:
            with open(path, "rb") as fp:
                return fp.read(n)
        except OSError:
            return b""
    return data[:n]


def _looks_like_raster_image_bytes(head: bytes) -> bool:
    if len(head) < 4:
        return False
    if head.startswith(b"\xff\xd8\xff"):  # JPEG / MPO
        return True
    if head.startswith(b"\x89PNG\r\n\x1a\n"):  # PNG
        return True
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":  # WebP
        return True
    if head[:6] in (b"GIF87a", b"GIF89a"):  # GIF
        return True
    if head[:4] in (b"II*\x00", b"MM\x00*"):  # TIFF
        return True
    if head[:2] == b"BM" and len(head) >= 18:  # BMP
        return head[6:10] == b"\x00\x00\x00\x00" and int.from_bytes(head[14:18], "little") in (
            12, 40, 52, 56, 64, 108, 124,
        )
    if len(head) >= 12 and head[4:8] == b"ftyp":
        if head[8:12] in _HEIF_AVIF_BRANDS:
            return True
        for off in range(16, len(head) - 3, 4):
            if head[off:off + 4] in _HEIF_AVIF_BRANDS:
                return True
    return False


def _with_image_ext(name: str, valid_exts: tuple[str, ...]) -> str:
    base = name or "image"
    cur_low = _filename_ext(base)
    if cur_low in valid_exts:
        return base
    if cur_low and (cur_low in _IMAGE_EXT_MIME or cur_low in _GENERIC_EXTS):
        stem = os.path.splitext(base)[0]
        if stem:
            return stem + valid_exts[0]
    return base + valid_exts[0]


def _image_from_file(data: bytes, mime: str, name: str, ext: str, *, path: str | None = None) -> Media | None:
    """Validate/prepare an image sent as a Telegram file so WeChat receives it as an original image."""
    norm_mime = mime.split(";")[0].strip().lower()
    if norm_mime == "image/jpg":
        norm_mime = "image/jpeg"
    name_ext = _filename_ext(name)
    ext_low = ext.lower()
    # Prefer the filename's own extension over `ext`: Telethon's `File.ext` guesses `.bin` from
    # `application/octet-stream` before inspecting `DocumentAttributeFilename` (e.g. pasted `IMG000.jpg`).
    file_ext = name_ext or ext_low
    if norm_mime == "image/svg+xml" or file_ext == ".svg":
        return None
    has_img_ext = name_ext in _IMAGE_EXT_MIME or ext_low in _IMAGE_EXT_MIME
    is_generic_mime = norm_mime in _GENERIC_MIMES or "/" not in norm_mime
    is_img = norm_mime.startswith("image/") or has_img_ext
    if not is_img and is_generic_mime and file_ext in _GENERIC_EXTS:
        is_img = _looks_like_raster_image_bytes(_read_magic_head(data, path))
    if not is_img:
        return None
    from PIL import Image, ImageOps
    from .mem import configure_pil_plugins
    configure_pil_plugins()
    try:
        byte_len = os.path.getsize(path) if path is not None else len(data)
        src = path if path is not None else io.BytesIO(data)
        with Image.open(src) as im:
            w, h = im.size
            fmt = (im.format or "").upper()
            if fmt == "GIF" and getattr(im, "n_frames", 1) > 1:
                return None  # keep animated GIF as a file so WeChat doesn't flatten it to a static image
            if fmt == "JPEG":
                if byte_len <= WX_IMAGE_MAX_BYTES and max(w, h) <= WX_JPEG_MAX_EDGE and w * h <= WX_JPEG_MAX_PIXELS:
                    return Media(data, "image/jpeg", _with_image_ext(name, (".jpg", ".jpeg")), path=path)
                log.info(
                    "Keeping Telegram JPEG document %s as file (%d bytes, %dx%d exceeds WeChat image limits)",
                    name, byte_len, w, h,
                )
                return None
            if direct := _DIRECT_IMAGE_FORMATS.get(fmt):
                direct_mime, valid_exts = direct
                if byte_len <= WX_IMAGE_MAX_BYTES and max(w, h) <= WX_OTHER_IMAGE_MAX_EDGE and w * h <= WX_OTHER_IMAGE_MAX_PIXELS:
                    return Media(data, direct_mime, _with_image_ext(name, valid_exts), path=path)
            if max(w, h) <= WX_JPEG_MAX_EDGE and w * h <= WX_JPEG_MAX_PIXELS:
                im.load()
                try:
                    im = ImageOps.exif_transpose(im)
                except Exception:
                    pass
                out = io.BytesIO()
                stickers.on_white(im).save(out, "JPEG", quality=95)
                jpg = out.getvalue()
                if len(jpg) <= WX_IMAGE_MAX_BYTES:
                    return Media(jpg, "image/jpeg", _with_image_ext(name, (".jpg", ".jpeg")))
            log.info(
                "Keeping Telegram %s image document %s as file (%d bytes, %dx%d exceeds WeChat image limits)",
                fmt or "unknown", name, byte_len, w, h,
            )
    except Exception as e:
        log.info(
            "Keeping Telegram image-like document %s as file (mime=%s, ext=%s): %s: %s",
            name, norm_mime, file_ext, type(e).__name__, e,
        )
        return None
    return None


def _fingerprint(m) -> tuple:
    """What the bot's copy and your account's copy of one message have in common."""
    media = getattr(m, "media", None)
    if isinstance(media, types.MessageMediaWebPage):
        media = None
    return (getattr(m, "message", None) or "", type(media).__name__ if media else "")


def _dice_text(media) -> str:
    """Turn a Telegram interactive emoji (`MessageMediaDice`: 🎲/🎯/🏀/⚽/🎳/🎰) into plain text for WeChat."""
    if not isinstance(media, types.MessageMediaDice):
        return ""
    emo = (getattr(media, "emoticon", None) or "").strip()
    if not emo:
        return ""
    val = getattr(media, "value", None)
    if emo == "🎲" and isinstance(val, int) and 1 <= val <= 6:
        return f"🎲 {val}"
    return emo


_LOCATION_TEXT_MAX_BYTES = 4096


def _sanitize_location_line(text: str | None, *, max_bytes: int = _LOCATION_TEXT_MAX_BYTES) -> str:
    """Normalize a location title/address into one control-char-free UTF-8 line within `max_bytes`."""
    cleaned = " ".join("".join(" " if (ord(c) < 32 or ord(c) == 127) else c for c in str(text or "")).split())
    if not cleaned:
        return ""
    raw = cleaned.encode("utf-8")
    if len(raw) <= max_bytes:
        return cleaned
    return raw[:max_bytes].decode("utf-8", errors="ignore").rstrip()


def _extract_tg_location(media) -> tuple[float, float, str, str | None] | str | None:
    """Extract `(latitude, longitude, name, address)` from a Telegram Geo/Venue media, error string, or None."""
    geo_types = tuple(
        cls for cls in (
            getattr(types, "MessageMediaGeo", None),
            getattr(types, "MessageMediaVenue", None),
            getattr(types, "MessageMediaGeoLive", None),
        )
        if cls is not None
    )
    if not geo_types or not isinstance(media, geo_types):
        return None
    geo = getattr(media, "geo", None)
    lat = getattr(geo, "lat", None)
    lon = getattr(geo, "long", None)
    if (
        not isinstance(lat, (int, float)) or isinstance(lat, bool)
        or not isinstance(lon, (int, float)) or isinstance(lon, bool)
        or not (math.isfinite(lat) and math.isfinite(lon))
        or not (-90.0 <= float(lat) <= 90.0 and -180.0 <= float(lon) <= 180.0)
    ):
        return "缺少有效的位置坐标"
    lat_f, lon_f = float(lat), float(lon)
    title = _sanitize_location_line(getattr(media, "title", None))
    address = _sanitize_location_line(getattr(media, "address", None))
    if not title:
        title = address or f"{lat_f:.6f}, {lon_f:.6f}"
        if title == address:
            address = ""
    return lat_f, lon_f, title, (address or None)


def _tg_msg_fingerprint(m) -> tuple:
    """Fingerprint a user-sent message across user and bot sessions, including Telegram media IDs."""
    media = getattr(m, "media", None)
    if isinstance(media, (types.MessageMediaWebPage, types.MessageMediaEmpty)):
        media = None
    media_id = None
    if isinstance(media, types.MessageMediaDice):
        media_id = (getattr(media, "emoticon", None), getattr(media, "value", None))
    elif (loc := _extract_tg_location(media)) and isinstance(loc, tuple):
        media_id = (round(loc[0], 5), round(loc[1], 5))
    elif media is not None:
        media_id = getattr(getattr(media, "document", None), "id", None) or getattr(
            getattr(media, "photo", None), "id", None)
    return (getattr(m, "message", None) or "", type(media).__name__ if media else "", media_id)


def _describe_tg_msg(msg) -> str:
    """Short human-readable label for a Telegram message shown in failure reports."""
    text = " ".join((getattr(msg, "message", None) or "").split())
    snippet = (text[:24] + "…") if len(text) > 25 else text
    if getattr(msg, "sticker", None):
        return "贴纸"
    if getattr(msg, "photo", None):
        return f"图片「{snippet}」" if snippet else "图片"
    if getattr(msg, "voice", None):
        return "语音"
    if getattr(msg, "video_note", None):
        return "视频消息"
    if getattr(msg, "gif", None):
        return f"GIF「{snippet}」" if snippet else "GIF"
    if getattr(msg, "video", None):
        return f"视频「{snippet}」" if snippet else "视频"
    media = getattr(msg, "media", None)
    if isinstance(media, types.MessageMediaDice):
        emo = (getattr(media, "emoticon", None) or "").strip()
        return f"「{emo}」" if emo else "表情"
    if isinstance(media, types.MessageMediaVenue):
        vtitle = _sanitize_location_line(getattr(media, "title", None))
        vsnip = (vtitle[:24] + "…") if len(vtitle) > 25 else vtitle
        return f"位置「{vsnip}」" if vsnip else "位置"
    geo_live = getattr(types, "MessageMediaGeoLive", None)
    if isinstance(media, types.MessageMediaGeo) or (geo_live is not None and isinstance(media, geo_live)):
        return "位置"
    if media and not isinstance(media, (types.MessageMediaWebPage, types.MessageMediaEmpty)):
        f = getattr(msg, "file", None)
        name = (getattr(f, "name", None) or "").strip()
        return f"文件 {name}" if name else "文件"
    if snippet:
        return f"「{snippet}」"
    return "消息"


def _chunks(text: str, size: int = TG_TEXT_LIMIT, *, rest_size: int | None = None) -> list[str]:
    return tghtml.split_html(text, size, rest_limit=rest_size)


# Group-call member picker: members per page (two per row) and names listed in the message text.
DIAL_PICK_PAGE = 10
DIAL_PICK_SHOWN = 12
CALL_INVITEES_SHOWN = 40  # names listed on a group call card (the list folds away in Telegram)


def _short(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _member_label(m: dict) -> str:
    """How a member is @mentioned: their own name in the group, never my private remark."""
    return (
        m.get("mentionName") or m.get("roomDisplayName") or m.get("displayName") or m.get("nickname") or m.get("id") or ""
    ).strip()


def _member_name(m: dict) -> str:
    """How a member is shown to me: agent-wechat's `displayName` is my remark first, then their group name."""
    return str(
        m.get("displayName") or m.get("roomDisplayName") or m.get("nickname") or m.get("mentionName") or m.get("id") or ""
    ).strip()


def _card(title: str, lines: list[str]) -> str:
    """A call card: bold title, then the details grouped in a quote block."""
    return f"{title}\n<blockquote>" + "\n".join(lines) + "</blockquote>"


def _call_time_line(entry: dict) -> str:
    """When the call connected (in each reader's own timezone) and, once over, how long it lasted."""
    start = entry.get("connected_at")
    if not start:
        return ""
    at = tghtml.tg_time(start, time.strftime("%H:%M", time.localtime(start)))
    end = entry.get("ended_at")
    if entry.get("terminal") and end:
        return f"时长：<b>{_format_duration(end - start) or '0:00'}</b>（{at} 接通）"
    return f"接通：{at}"


_MENTION_SEP = "\u2005"  # U+2005 FOUR-PER-EM SPACE required by agent-wechat inline mention positions
_MAX_MENTION_USERS = 128
_MAX_MENTION_POSITIONS = 256


def _is_mention_boundary(name: str, after: str) -> bool:
    if not after:
        return True
    ch = after[0]
    if ch.isspace() or not ch.isalnum():
        return True
    return name[-1].isascii() and not ch.isascii()


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _safe_mention_label(label: str, fallback: str) -> str:
    """Keep mention labels within agent-wechat's safe_label constraints (<=1024 UTF-8 bytes, no controls/U+2005)."""
    def _clean(raw: str) -> str:
        s = "".join(ch for ch in raw if not (ord(ch) <= 0x1F or 0x7F <= ord(ch) <= 0x9F or ch == _MENTION_SEP))
        while len(s.encode("utf-8")) > 1024:
            s = s[:-1]
        return s

    cleaned = _clean(label)
    if cleaned.strip():
        return cleaned
    cleaned_fb = _clean(fallback)
    return cleaned_fb if cleaned_fb.strip() else "member"


def _find_mention_hits(text: str, members: list[dict]) -> list[tuple[int, int, bool, list[str]]]:
    """Scan `text` for @all/@所有人 and @memberName occurrences -> [(start, end, is_all, uids)]."""
    if not text or "@" not in text:
        return []
    candidates: list[tuple[str, str]] = []
    for m in members:
        uid = m.get("id")
        if not uid or uid == "notify@all":
            continue
        for key in ("mentionName", "roomDisplayName", "displayName", "nickname", "alias"):
            name = (m.get(key) or "").strip()
            if name:
                candidates.append((name, uid))
    candidates.sort(key=lambda item: len(item[0]), reverse=True)

    hits: list[tuple[int, int, bool, list[str]]] = []
    i = 0
    while (pos := text.find("@", i)) != -1:
        if pos > 0 and text[pos - 1].isalnum():
            i = pos + 1
            continue
        rest = text[pos + 1:]
        if rest.startswith("所有人") and _is_mention_boundary("所有人", rest[3:]):
            hits.append((pos, pos + 4, True, []))
            i = pos + 4
            continue
        if rest[:3].lower() == "all" and _is_mention_boundary("all", rest[3:]):
            hits.append((pos, pos + 4, True, []))
            i = pos + 4
            continue
        matched_len = 0
        hit_uids: list[str] = []
        for name, uid in candidates:
            if len(name) < matched_len:
                break
            if rest[:len(name)].lower() == name.lower() and _is_mention_boundary(name, rest[len(name):]):
                matched_len = len(name)
                if uid not in hit_uids:
                    hit_uids.append(uid)
        if matched_len:
            hits.append((pos, pos + 1 + matched_len, False, hit_uids))
        i = pos + 1 + (matched_len or 0)
    return hits


def _prepare_wx_mentions(
    text: str,
    members: list[dict],
    *,
    emoji_to_wechat: bool = False,
) -> tuple[str, dict | None]:
    """Prepare WeChat text and agent-wechat inline `mentions` (with UTF-16 `positions`) from Telegram text.

    Without `positions`, agent-wechat prepends `@name\\u2005` in front of `text`, duplicating mentions
    already present in the user's message. Emitting `@label\\u2005` tokens with exact UTF-16 `positions`
    tells agent-wechat to replace those inline spans in place.
    """
    hits = _find_mention_hits(text, members)
    if not hits:
        return (unicode_to_wx_emojis(text) if emoji_to_wechat else text), None

    mention_all = any(is_all for _, _, is_all, _ in hits)
    user_ids: list[str] = []
    uid_to_idx: dict[str, int] = {}
    positions: list[dict[str, int]] = []
    out: list[str] = []
    utf16_pos = 0
    src_pos = 0

    def _emit_plain(segment: str) -> None:
        nonlocal utf16_pos
        if not segment:
            return
        rendered = unicode_to_wx_emojis(segment) if emoji_to_wechat else segment
        out.append(rendered)
        utf16_pos += _utf16_len(rendered)

    for start, end, is_all, hit_uids in hits:
        if start > src_pos:
            _emit_plain(text[src_pos:start])

        if mention_all and not is_all:
            raw_seg = text[start:end]
            out.append(raw_seg)
            utf16_pos += _utf16_len(raw_seg)
            src_pos = end
            continue

        if mention_all:
            if len(positions) < _MAX_MENTION_POSITIONS:
                label = _safe_mention_label(text[start + 1:end], "all")
                token = f"@{label}{_MENTION_SEP}"
                tok_len = _utf16_len(token)
                positions.append({"start": utf16_pos, "end": utf16_pos + tok_len, "index": 0})
                out.append(token)
                utf16_pos += tok_len
                src_pos = end + 1 if end < len(text) and text[end] in (" ", _MENTION_SEP) else end
            else:
                raw_seg = text[start:end]
                out.append(raw_seg)
                utf16_pos += _utf16_len(raw_seg)
                src_pos = end
        else:
            emitted_any = False
            for uid in hit_uids:
                if len(positions) >= _MAX_MENTION_POSITIONS:
                    break
                if uid in uid_to_idx:
                    idx = uid_to_idx[uid]
                elif len(user_ids) < _MAX_MENTION_USERS:
                    idx = len(user_ids)
                    uid_to_idx[uid] = idx
                    user_ids.append(uid)
                else:
                    continue
                label = _safe_mention_label(text[start + 1:end], uid)
                token = f"@{label}{_MENTION_SEP}"
                tok_len = _utf16_len(token)
                positions.append({"start": utf16_pos, "end": utf16_pos + tok_len, "index": idx})
                out.append(token)
                utf16_pos += tok_len
                emitted_any = True
            if emitted_any:
                src_pos = end + 1 if end < len(text) and text[end] in (" ", _MENTION_SEP) else end
            else:
                raw_seg = text[start:end]
                out.append(raw_seg)
                utf16_pos += _utf16_len(raw_seg)
                src_pos = end

    if src_pos < len(text):
        _emit_plain(text[src_pos:])

    wx_text = "".join(out)
    if not positions:
        return wx_text, None
    return wx_text, {"all": mention_all, "userIds": [] if mention_all else user_ids, "positions": positions}


def _match_mentions_with_spans(text: str, members: list[dict]) -> tuple[dict | None, list[tuple[int, int]]]:
    """Resolve @all/@所有人 and @memberName occurrences in `text` and return matched character spans."""
    hits = _find_mention_hits(text, members)
    if not hits:
        return None, []
    mention_all = any(is_all for _, _, is_all, _ in hits)
    user_ids: list[str] = []
    if not mention_all:
        for _, _, _, hit_uids in hits:
            for uid in hit_uids:
                if uid not in user_ids and len(user_ids) < _MAX_MENTION_USERS:
                    user_ids.append(uid)
    spans = [(start, end) for start, end, _, _ in hits]
    return {"all": mention_all, "userIds": user_ids}, spans


def _match_mentions(text: str, members: list[dict]) -> dict | None:
    """Resolve @all/@所有人 and @memberName occurrences in `text` to an agent-wechat mentions payload."""
    return _match_mentions_with_spans(text, members)[0]


def _tg_text_to_wx(text: str, mention_spans: list[tuple[int, int]]) -> str:
    """Convert Telegram Unicode emojis to WeChat [emoji] codes while preserving matched @mention names."""
    if not mention_spans:
        return unicode_to_wx_emojis(text)
    out: list[str] = []
    pos = 0
    for start, end in mention_spans:
        if start > pos:
            out.append(unicode_to_wx_emojis(text[pos:start]))
        out.append(text[start:end])
        pos = end
    if pos < len(text):
        out.append(unicode_to_wx_emojis(text[pos:]))
    return "".join(out)


_CONTACT_CARD_KINDS = {
    "personal": ("🪪", "个人名片"),
    "official_account": ("📰", "公众号名片"),
    "wecom": ("🏢", "企业微信名片"),
    "customer_support": ("🎧", "企业微信客服名片"),
    "photo_account": ("🖼️", "图片号名片"),
    "channels": ("🎬", "视频号名片"),
}


def _is_displayable_card_username(username: str) -> bool:
    return bool(username) and not username.startswith("wxid_") and not username.endswith(("@stranger", "@finder"))

_SUMMARY_CALL_OUTCOMES = {
    "not_connected": "未接通",
    "canceled": "已取消",
    "canceled_by_peer": "对方已取消",
    "declined": "已拒绝",
    "declined_by_peer": "对方已拒绝",
    "busy": "忙线未接听",
    "busy_peer": "对方忙线中",
    "not_answered": "未应答",
    "not_answered_by_peer": "对方无应答",
    "answered_elsewhere": "已在其他设备接听",
    "declined_elsewhere": "已在其他设备拒绝",
    "ended": "通话已结束",
    "unsupported_by_peer": "对方客户端不支持通话",
}


def _clean_summary_str(val: object) -> str:
    return val.strip() if isinstance(val, str) else ""


def _call_summary_detail(summary: dict) -> str:
    display = _clean_summary_str(summary.get("displayText"))
    outcome = _clean_summary_str(summary.get("outcome"))
    dur = _format_duration(summary.get("durationSeconds"))
    if outcome == "connected":
        return f"通话时长 {dur}" if dur else (display or "通话已结束")
    if outcome == "ended":
        return f"通话已结束（{dur}）" if dur else (display or "通话已结束")
    if outcome in _SUMMARY_CALL_OUTCOMES:
        return _SUMMARY_CALL_OUTCOMES[outcome]
    if display:
        return display
    if dur:
        return f"通话时长 {dur}"
    return ""


_RED_PACKET_STATUS_LABELS = {
    "unopened": "待领取",
    "opened": "已领取",
    "all_opened": "已领完",
    "expired": "已过期",
}


def _transfer_status_label(status: str, *, outgoing: bool = False) -> str:
    if status == "pending":
        return "待对方收款" if outgoing else "待收款"
    if status == "pending_delayed":
        return "延迟到账 · 待对方收款" if outgoing else "延迟到账 · 待确认收款"
    if status == "accepted":
        return "已收款"
    if status == "accepted_delayed":
        return "已收款" if outgoing else "已收款 · 延迟到账处理中"
    if status == "rejected":
        return "已退还"
    if status == "expired":
        return "已过期"
    return ""


def format_wx_summary(summary: object, *, direction: str | None = None, resolve_name=None) -> str:
    """Render an agent-wechat >= 3.4.0 structured `MessageSummary` into localized Telegram HTML.

    Returns "" when `summary` is absent or carries an unknown future `kind` so callers fall back cleanly.
    """
    if not isinstance(summary, dict):
        return ""
    kind = _clean_summary_str(summary.get("kind"))
    if not kind:
        return ""

    if kind == "contact_card":
        card_kind = _clean_summary_str(summary.get("cardKind"))
        icon, kind_label = _CONTACT_CARD_KINDS.get(card_kind, ("🪪", "名片"))
        nickname = _clean_summary_str(summary.get("nickname"))
        username = _clean_summary_str(summary.get("username"))
        alias = _clean_summary_str(summary.get("alias"))
        org = _clean_summary_str(summary.get("organization"))
        cert = _clean_summary_str(summary.get("certInfo"))
        region = localize_region_text(_clean_summary_str(summary.get("region")))
        contact_id = _clean_summary_str(summary.get("contactId"))
        is_self = summary.get("isSelf") is True
        verified = summary.get("verified") is True
        badges: list[str] = []
        if is_self:
            badges.append("本人")
        if verified:
            badges.append("已认证")
        head = f"{icon} <b>{kind_label}</b>" + "".join(f" · {b}" for b in badges)
        details: list[str] = []
        if name := (nickname or alias or username):
            details.append(f"<b>{_fmt_wx_text(name)}</b>")
        if not is_self and contact_id and callable(resolve_name):
            rname = _clean_summary_str(resolve_name(contact_id))
            if rname and rname not in (nickname, alias, username, contact_id, "我"):
                details.append(f"备注：{_esc(rname)}")
        if org:
            details.append(f"企业：{_fmt_wx_text(org)}")
        if cert:
            details.append(f"认证：{_fmt_wx_text(cert)}")
        if region:
            details.append(f"地区：{_fmt_wx_text(region)}")
        if alias:
            details.append(f"微信号：<code>{_esc(alias)}</code>")
        elif _is_displayable_card_username(username):
            details.append(f"账号：<code>{_esc(username)}</code>")
        if details:
            return f"{head}\n<blockquote>" + "\n".join(details) + "</blockquote>"
        return head

    if kind == "call":
        media = _clean_summary_str(summary.get("media"))
        icon, label = ("📹", "视频通话") if media == "video" else (
            ("📞", "语音通话") if media == "voice" else ("📞", "通话")
        )
        detail = _call_summary_detail(summary)
        return f"{icon} <b>{label}</b>：{_fmt_wx_text(detail)}" if detail else f"{icon} <b>{label}</b>"

    if kind == "note":
        title = _clean_summary_str(summary.get("title"))
        excerpt = _clean_summary_str(summary.get("excerpt"))
        lines = ["📝 <b>收藏笔记</b>"]
        if title:
            lines.append(f"<b>{_fmt_wx_text(title)}</b>")
        if excerpt and excerpt != title:
            lines.append(_fmt_wx_text(excerpt))
        return "\n".join(lines)

    if kind == "mini_program":
        title = _clean_summary_str(summary.get("title"))
        desc = _clean_summary_str(summary.get("description"))
        app_name = _clean_summary_str(summary.get("appName"))
        base = "小程序名片" if summary.get("isProfileCard") is True else "小程序"
        head = f"🧩 <b>{base} · {_fmt_wx_text(app_name)}</b>" if app_name else f"🧩 <b>{base}</b>"
        lines = [head]
        if title and title != app_name:
            lines.append(_fmt_wx_text(title))
        if desc and desc not in (title, app_name):
            lines.append(_fmt_wx_text(desc))
        return "\n".join(lines)

    if kind == "channels_live":
        title = _clean_summary_str(summary.get("title"))
        host = _clean_summary_str(summary.get("hostName"))
        live_status = _clean_summary_str(summary.get("liveStatus"))
        icon = "🔴" if live_status == "live" else "📺"
        badge = {"live": "直播中", "ended": "直播已结束"}.get(live_status, "")
        head = f"{icon} <b>视频号直播 · {_fmt_wx_text(host)}</b>" if host else f"{icon} <b>视频号直播</b>"
        if badge:
            head += f"（{badge}）"
        lines = [head]
        if title and title != host:
            lines.append(_fmt_wx_text(title))
        return "\n".join(lines)

    if kind == "transfer":
        status = _clean_summary_str(summary.get("status"))
        amount = _clean_summary_str(summary.get("amountText"))
        memo = _clean_summary_str(summary.get("memo"))
        recipient_id = _clean_summary_str(summary.get("recipientId"))
        status_label = _transfer_status_label(status, outgoing=(direction == "outgoing"))
        head = f"💸 <b>微信转账 · {_esc(amount)}</b>" if amount else "💸 <b>微信转账</b>"
        if status_label:
            head += f"（{status_label}）"
        lines = [head]
        if summary.get("isGroup") is True and recipient_id and callable(resolve_name):
            if rname := _clean_summary_str(resolve_name(recipient_id)):
                lines.append(f"收款人：{_esc(rname)}")
        if memo:
            lines.append(f"说明：{_fmt_wx_text(memo)}")
        return "\n".join(lines)

    if kind == "red_packet":
        scene = _clean_summary_str(summary.get("scene"))
        status = _clean_summary_str(summary.get("status"))
        greeting = _clean_summary_str(summary.get("greeting"))
        desc = _clean_summary_str(summary.get("description"))
        recipient_id = _clean_summary_str(summary.get("recipientId"))
        label = "专属红包" if recipient_id else ("企业微信红包" if scene == "enterprise" else "微信红包")
        status_label = _RED_PACKET_STATUS_LABELS.get(status, "")
        head = f"🧧 <b>{label}</b>" + (f"（{status_label}）" if status_label else "")
        lines = [head]
        if greeting:
            lines.append(_fmt_wx_text(greeting))
        if desc and desc != greeting:
            lines.append(_fmt_wx_text(desc))
        if recipient_id and callable(resolve_name):
            if rname := _clean_summary_str(resolve_name(recipient_id)):
                lines.append(f"仅限 {_esc(rname)} 领取")
        return "\n".join(lines)

    if kind == "split_bill":
        title = _clean_summary_str(summary.get("title"))
        involvement = _clean_summary_str(summary.get("involvement"))
        inv_label = {
            "creator": "我发起的",
            "payer": "需我支付",
            "not_involved": "无需我支付",
        }.get(involvement, "")
        head = "🧾 <b>群收款</b>" + (f"（{inv_label}）" if inv_label else "")
        lines = [head]
        if title:
            lines.append(_fmt_wx_text(title))
        return "\n".join(lines)

    if kind == "location_sharing":
        title = _clean_summary_str(summary.get("title"))
        return f"📍 <b>实时位置共享</b>\n{_fmt_wx_text(title)}" if title else "📍 <b>实时位置共享</b>"

    if kind == "file_upload":
        filename = _clean_summary_str(summary.get("filename"))
        size_txt = format_byte_size(_clean_opt_int(summary.get("size")))
        if filename and size_txt:
            return f"📎 <b>文件上传中</b>：{_fmt_wx_text(filename)}（{size_txt}）"
        return f"📎 <b>文件上传中</b>：{_fmt_wx_text(filename)}" if filename else "📎 <b>文件上传中</b>"

    if kind == "group_announcement":
        text = _clean_summary_str(summary.get("text"))
        return f"📢 <b>群公告</b>\n{_fmt_wx_text(text)}" if text else "📢 <b>群公告</b>"

    if kind == "group_note":
        title = _clean_summary_str(summary.get("title"))
        fmt = _clean_summary_str(summary.get("format"))
        extra = _clean_summary_str(summary.get("extra"))
        raw_entries = summary.get("entries") if isinstance(summary.get("entries"), list) else []
        entry_lines: list[str] = []
        for idx, item in enumerate(raw_entries, 1):
            if isinstance(item, dict) and (etext := _clean_summary_str(item.get("text"))):
                entry_lines.append(f"{idx}. {_fmt_wx_text(etext)}")
        if not (title or fmt or entry_lines or extra):
            return ""
        head = f"📋 <b>群接龙</b>（共 {len(entry_lines)} 条）" if entry_lines else "📋 <b>群接龙</b>"
        lines = [head]
        if title:
            lines.append(f"<b>{_fmt_wx_text(title)}</b>")
        if fmt:
            lines.append(f"<i>{_fmt_wx_text(fmt)}</i>")
        lines.extend(entry_lines)
        if extra:
            lines.append(_fmt_wx_text(extra))
        return "\n".join(lines)

    if kind == "pat":
        from_id = _clean_summary_str(summary.get("fromId"))
        patted_id = _clean_summary_str(summary.get("pattedId"))
        suffix = _clean_summary_str(summary.get("suffix"))
        patter = _clean_summary_str(resolve_name(from_id)) if (from_id and callable(resolve_name)) else ""
        if not patter:
            patter = "我" if direction == "outgoing" else (from_id or "有人")
        if summary.get("targetsSelf") is True:
            patted = "我"
        else:
            patted = _clean_summary_str(resolve_name(patted_id)) if (patted_id and callable(resolve_name)) else ""
            patted = patted or patted_id or "对方"
        sentence = f"{patter} 拍了拍 {patted}"
        if suffix:
            sentence = f"{sentence}{suffix}" if suffix.startswith("的") else f"{sentence} {suffix}"
        return f"<i>{_esc(replace_wx_emojis(sentence))}</i>"

    return ""


def contact_card_caption_tail(summary: object) -> str:
    """One-line tap-to-copy account/WeChat ID footer attached below a rendered `contact-card.png`."""
    if not isinstance(summary, dict) or summary.get("kind") != "contact_card":
        return ""
    alias = _clean_summary_str(summary.get("alias"))
    if alias:
        return f"微信号：<code>{_esc(alias)}</code>"
    username = _clean_summary_str(summary.get("username"))
    if _is_displayable_card_username(username):
        return f"账号：<code>{_esc(username)}</code>"
    return ""


def format_summary_quote(summary: object, *, direction: str | None = None) -> str:
    """Render a one-line Chinese quote excerpt from `MessageSummary` / `embeddedSummary`."""
    if not isinstance(summary, dict):
        return ""
    kind = _clean_summary_str(summary.get("kind"))
    if not kind:
        return ""

    def _bracket(label: str, detail: str = "") -> str:
        one_line = " ".join(detail.split())
        return f"[{label}] {one_line}" if one_line else f"[{label}]"

    if kind == "contact_card":
        _, kind_label = _CONTACT_CARD_KINDS.get(_clean_summary_str(summary.get("cardKind")), ("🪪", "名片"))
        if summary.get("isSelf") is True:
            kind_label = f"{kind_label}·本人"
        name = (
            _clean_summary_str(summary.get("nickname"))
            or _clean_summary_str(summary.get("alias"))
            or _clean_summary_str(summary.get("username"))
        )
        org = _clean_summary_str(summary.get("organization"))
        detail = f"{name} ({org})" if (name and org) else (name or org)
        return _bracket(kind_label, detail)

    if kind == "call":
        media = _clean_summary_str(summary.get("media"))
        label = "视频通话" if media == "video" else ("语音通话" if media == "voice" else "通话")
        return _bracket(label, _call_summary_detail(summary))

    if kind == "note":
        detail = _clean_summary_str(summary.get("title")) or _clean_summary_str(summary.get("excerpt"))
        return _bracket("收藏笔记", detail)

    if kind == "mini_program":
        label = "小程序名片" if summary.get("isProfileCard") is True else "小程序"
        detail = (
            _clean_summary_str(summary.get("title"))
            or _clean_summary_str(summary.get("appName"))
            or _clean_summary_str(summary.get("description"))
        )
        return _bracket(label, detail)

    if kind == "channels_live":
        host = _clean_summary_str(summary.get("hostName"))
        title = _clean_summary_str(summary.get("title"))
        detail = "：".join(p for p in (host, title if title != host else "") if p)
        return _bracket("视频号直播", detail)

    if kind == "transfer":
        amount = _clean_summary_str(summary.get("amountText"))
        status_label = _transfer_status_label(
            _clean_summary_str(summary.get("status")), outgoing=(direction == "outgoing"),
        )
        memo = _clean_summary_str(summary.get("memo"))
        detail = " · ".join(p for p in (amount, status_label or memo) if p)
        return _bracket("转账", detail)

    if kind == "red_packet":
        label = "专属红包" if _clean_summary_str(summary.get("recipientId")) else "红包"
        greeting = _clean_summary_str(summary.get("greeting")) or _clean_summary_str(summary.get("description"))
        status_label = _RED_PACKET_STATUS_LABELS.get(_clean_summary_str(summary.get("status")), "")
        detail = " · ".join(p for p in (greeting, status_label) if p)
        return _bracket(label, detail)

    if kind == "split_bill":
        return _bracket("群收款", _clean_summary_str(summary.get("title")))

    if kind == "location_sharing":
        return _bracket("实时位置共享", _clean_summary_str(summary.get("title")))

    if kind == "file_upload":
        return _bracket("文件", _clean_summary_str(summary.get("filename")))

    if kind == "group_announcement":
        return _bracket("群公告", _clean_summary_str(summary.get("text")))

    if kind == "group_note":
        title = _clean_summary_str(summary.get("title"))
        raw_entries = summary.get("entries") if isinstance(summary.get("entries"), list) else []
        detail = title or (f"共 {len(raw_entries)} 条" if raw_entries else "")
        return _bracket("群接龙", detail)

    if kind == "pat":
        return _bracket("拍一拍", _clean_summary_str(summary.get("suffix")))

    return ""


_SYSMSG_ENVELOPE_RE = re.compile(r"^[^\n:<]{1,128}:\n(?=<sysmsg\b)")
_SYSMSG_TMPL_VAR_RE = re.compile(r"\$([^$\s]{1,64})\$")
_WX_SYS_INLINE_TAG_RE = re.compile(r"<(a|_wc_custom_link_)\b[^>]*>(.*?)</\1>", re.IGNORECASE | re.DOTALL)


def parse_wx_system_text(raw: str | None, *, resolve_name=None) -> str:
    """Extract human-readable text from WeChat type 10000 / 10002 system notices.

    Handles `<sysmsg type="sysmsgtemplate">` XML (group invites/joins/renames/etc.),
    silently drops non-displayable internal `<sysmsg>` control envelopes, and strips
    WeChat inline `<a>` / `<_wc_custom_link_>` markup from plain system notices.
    """
    text = str(raw or "").strip()
    if not text or len(text) > 256 * 1024:
        return ""
    text = _SYSMSG_ENVELOPE_RE.sub("", text, count=1).lstrip()
    low_head = text[:256].lower()
    if "<!doctype" in low_head or "<!entity" in low_head:
        return ""
    if text.startswith("<sysmsg"):
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            return ""
        if root.tag != "sysmsg" or root.attrib.get("type") != "sysmsgtemplate":
            return ""
        content_tmpl = root.find(".//content_template")
        if content_tmpl is None:
            return ""
        tmpl = (content_tmpl.findtext("template") or "").strip()
        plain = (content_tmpl.findtext("plain") or "").strip()
        if tmpl:
            links: dict[str, str] = {}
            link_list = content_tmpl.find("link_list")
            if link_list is not None:
                for link in link_list.findall("link"):
                    lname = (link.attrib.get("name") or "").strip()
                    if not lname:
                        continue
                    mlist = link.find("memberlist")
                    if mlist is not None:
                        names: list[str] = []
                        for member in mlist.findall("member"):
                            uid = (member.findtext("username") or "").strip()
                            nick = (member.findtext("nickname") or "").strip()
                            resolved = ""
                            if uid and callable(resolve_name):
                                cand = str(resolve_name(uid) or "").strip()
                                if cand and cand != uid:
                                    resolved = cand
                            label = resolved or nick or uid
                            if label:
                                names.append(label)
                        sep = link.findtext("separator")
                        links[lname] = (sep if sep is not None and sep != "" else "、").join(names)
                    else:
                        title = (link.findtext("title") or "").strip()
                        links[lname] = title
            rendered = _SYSMSG_TMPL_VAR_RE.sub(lambda m: links.get(m.group(1), ""), tmpl)
            rendered = re.sub(r"[ \t]{2,}", " ", rendered).strip()
            if rendered:
                return rendered
        return plain
    if "<" in text and ("<a" in text.lower() or "<_wc_custom_link_" in text.lower()):
        text = _WX_SYS_INLINE_TAG_RE.sub(r"\2", text).strip()
    return text


def format_wx_body(msg: dict, *, resolve_name=None, has_video: bool = False) -> str:
    t, body = msg.get("type"), msg.get("body") or ""
    if t == TEXT:
        if link := cards.extract_text_link(body):
            note = f"{_fmt_wx_text(link['note'])}\n" if link.get("note") else ""
            return note + _link_body(link, inline_url=True)
        if body.strip():
            return _fmt_wx_text(body)
        return "<i>[空白消息]</i>" if body else ""
    if t in SYSTEM_TYPES:
        if rendered := parse_wx_system_text(body, resolve_name=resolve_name):
            return f"<i>{_esc(replace_wx_emojis(rendered))}</i>"
        if summary_html := format_wx_summary(
            msg.get("summary"), direction=msg.get("direction"), resolve_name=resolve_name,
        ):
            return summary_html
        return ""
    if is_pat_message(msg):
        if pat_text := body.strip():
            return f"<i>{_esc(replace_wx_emojis(pat_text))}</i>"
        if summary_html := format_wx_summary(
            msg.get("summary"), direction=msg.get("direction"), resolve_name=resolve_name,
        ):
            return summary_html
        return "<i>[拍一拍]</i>"
    if t == LOCATION:
        loc = msg.get("location") or {}
        return "📍 " + _esc(" ".join(x for x in (loc.get("name"), loc.get("address")) if x) or body)
    if is_sticker_message(msg):
        return "[表情]"
    sub = msg.get("appMessageType")
    if t == APP and sub == APP_CHANNELS:
        return _channels_body(msg.get("link"), body, has_video=has_video)
    if (
        t == APP
        and sub not in (APP_CHANNELS_CARD, APP_GROUP_NOTE, APP_PAT, APP_SHARED_STICKER)
        and (link := msg.get("link"))
    ):
        return _link_body(link, sub, inline_url=True)
    if t == APP and sub == APP_QUOTE and (link := cards.extract_text_link(body)):
        note = f"{_fmt_wx_text(link['note'])}\n" if link.get("note") else ""
        return note + _link_body(link, inline_url=True)
    if t == APP and sub in (APP_FORWARDED, APP_BIG_XML):
        parsed = parse_chat_history(msg)
        return "\n".join(format_chat_history_chunks(parsed))
    summary = msg.get("summary")
    if summary_html := format_wx_summary(
        summary, direction=msg.get("direction"), resolve_name=resolve_name,
    ):
        return summary_html
    if (isinstance(summary, dict) and summary.get("kind") == "group_note") or (t == APP and sub == APP_GROUP_NOTE):
        return f"📋 <b>群接龙</b>\n{_fmt_wx_text(body.strip())}" if body.strip() else "📋 <b>群接龙</b>"
    if body.strip():
        return _fmt_wx_text(body)
    if t == APP and sub == APP_QUOTE:
        return "<i>[空白消息]</i>" if body else ""
    return _unsupported_label(t, sub)


_PARTIAL_QUOTE_MAX_BYTES = 16 * 1024
_PARTIAL_QUOTE_FORBIDDEN_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufffe\uffff]")


def quote_partial_text(q: dict) -> str:
    """Format a verified `NativePartialQuote` (`quote.partial`, v4.14.0+) with `…` truncation markers, or ''."""
    if not isinstance(q, dict) or q.get("state") == "recalled":
        return ""
    p = q.get("partial")
    if not isinstance(p, dict):
        return ""
    text = p.get("text")
    if not isinstance(text, str) or not text:
        return ""
    return f"{'…' if p.get('truncatedBefore') else ''}{text}{'…' if p.get('truncatedAfter') else ''}"


def is_valid_partial_quote_text(text: str) -> bool:
    """True when `text` satisfies `agent-wechat` v4.14.0 `QuotePartialSelection.text` rules."""
    if not isinstance(text, str) or not text:
        return False
    if len(text.encode("utf-8")) > _PARTIAL_QUOTE_MAX_BYTES:
        return False
    return _PARTIAL_QUOTE_FORBIDDEN_RE.search(text) is None


def _wx_partial_quote_source_text(orig: dict) -> str:
    """Return the canonical text of `orig` that `agent-wechat` accepts partial quotes against, or ''."""
    if not isinstance(orig, dict) or orig.get("recall"):
        return ""
    t = orig.get("type")
    if t == TEXT:
        body = orig.get("body")
        return body if isinstance(body, str) and body else ""
    if t == APP:
        sub = orig.get("appMessageType")
        if sub is None and isinstance(orig.get("quote"), dict):
            sub = APP_QUOTE
        if sub in (1, APP_GROUP_NOTE, APP_QUOTE):
            body = orig.get("body")
            return body if isinstance(body, str) and body else ""
        if sub == 87:
            summary = orig.get("summary")
            if isinstance(summary, dict) and isinstance(summary.get("text"), str) and summary["text"]:
                return summary["text"]
            body = orig.get("body")
            return body if isinstance(body, str) and body else ""
    return ""


def _find_overlapping_positions(haystack: str, needle: str) -> list[int]:
    if not needle:
        return []
    positions: list[int] = []
    start = 0
    while True:
        idx = haystack.find(needle, start)
        if idx == -1:
            break
        positions.append(idx)
        start = idx + 1
    return positions


def _utf16_offset_to_str_index(text: str, utf16_offset: int) -> int:
    units = 0
    for i, ch in enumerate(text):
        if units >= utf16_offset:
            return i
        units += 2 if ord(ch) > 0xFFFF else 1
    return len(text)


def _orig_to_rendered_idx(spans: list[tuple[int, int]], orig_pos: int) -> int:
    for i, (s, _e) in enumerate(spans):
        if s >= orig_pos:
            return i
    return len(spans)


def resolve_partial_quote_selection(
    orig: dict | None,
    tg_quote_text: str,
    *,
    tg_quote_offset: int | None = None,
    tg_reply_text: str | None = None,
) -> dict | None:
    """Resolve a Telegram partial quote into an `agent-wechat` v4.14.0 `QuotePartialSelection` dict, or None.

    Returns `None` when the selection covers the whole message, does not match the original WeChat text,
    cannot be unambiguously located, or targets a message type that does not support partial quotes
    (caller should then send a normal whole-message quote).
    """
    if not isinstance(tg_quote_text, str) or not tg_quote_text:
        return None
    if orig is None:
        return {"text": tg_quote_text} if is_valid_partial_quote_text(tg_quote_text) else None

    canonical = _wx_partial_quote_source_text(orig)
    if not canonical:
        return None

    rendered, spans = replace_wx_emojis_with_spans(canonical, normalize_newlines=True)

    # 1) Prefer verbatim substring matches in canonical WeChat text; otherwise align through
    #    rendered text (emoji codes + CRLF/CR -> LF) back to exact slices in `canonical`.
    candidates: list[tuple[int, str, int]] = []  # (orig_start, orig_slice, rendered_start)
    if tg_quote_text == canonical:
        return None
    direct_positions = _find_overlapping_positions(canonical, tg_quote_text)
    if direct_positions:
        for pos in direct_positions:
            candidates.append((pos, tg_quote_text, _orig_to_rendered_idx(spans, pos)))
    else:
        tg_needle = tg_quote_text.replace("\r\n", "\n").replace("\r", "\n")
        if not tg_needle or tg_needle == rendered:
            return None
        for r_start in _find_overlapping_positions(rendered, tg_needle):
            r_end = r_start + len(tg_needle)
            if r_start > 0 and spans[r_start] == spans[r_start - 1]:
                continue
            if r_end < len(rendered) and spans[r_end - 1] == spans[r_end]:
                continue
            o_start = spans[r_start][0]
            o_end = spans[r_end - 1][1]
            o_slice = canonical[o_start:o_end]
            if o_slice == canonical:
                return None
            candidates.append((o_start, o_slice, r_start))

    if not candidates:
        return None

    chosen: tuple[int, str, int] | None = None
    if len(candidates) == 1:
        chosen = candidates[0]
    elif tg_quote_offset is not None and tg_quote_offset >= 0:
        expected_r_start: int | None = None
        if isinstance(tg_reply_text, str) and tg_reply_text:
            body_pos = tg_reply_text.rfind(rendered)
            if body_pos != -1:
                tg_char_idx = _utf16_offset_to_str_index(tg_reply_text, tg_quote_offset)
                expected_r_start = tg_char_idx - body_pos
        else:
            expected_r_start = _utf16_offset_to_str_index(rendered, tg_quote_offset)
        if expected_r_start is not None:
            for cand in candidates:
                if cand[2] == expected_r_start:
                    chosen = cand
                    break

    if chosen is None:
        return None

    o_start, o_slice, _ = chosen
    if not o_slice or o_slice == canonical or not is_valid_partial_quote_text(o_slice):
        return None
    all_positions = _find_overlapping_positions(canonical, o_slice)
    if o_start not in all_positions:
        return None
    if len(all_positions) == 1:
        return {"text": o_slice}
    occ = all_positions.index(o_start)
    if occ > 0xFFFFFFFF:
        return None
    return {"text": o_slice, "occurrence": occ}


def quote_has_embedded_content(q: dict) -> bool:
    """True when `q` carries actual quoted content (not just bare type/sender attribution from #1286)."""
    if not isinstance(q, dict) or q.get("state") == "recalled":
        return False
    if quote_partial_text(q):
        return True
    emb_summary = q.get("embeddedSummary")
    if isinstance(emb_summary, dict):
        if emb_summary.get("kind") == "pat" and (q.get("embeddedText") or "").strip():
            return True
        if format_summary_quote(emb_summary, direction=q.get("direction")):
            return True
    if q.get("embeddedText"):
        return True
    if any(
        q.get(k)
        for k in ("embeddedImage", "embeddedSticker", "embeddedVideo", "embeddedVoice", "embeddedFile", "embeddedLocation")
    ):
        return True
    el = q.get("embeddedLink")
    if isinstance(el, dict) and any(
        el.get(k) for k in ("title", "description", "sourceName")
    ):
        return True
    if isinstance(el, dict) and el.get("durationSeconds") is not None:
        return True
    for key in ("text", "body", "content", "title"):
        val = q.get(key)
        if isinstance(val, str) and val.strip():
            return True
    return False


def quote_inline_text(q: dict) -> str:
    if not isinstance(q, dict):
        return ""
    if q.get("state") == "recalled":
        return "引用内容已撤回"
    if partial := quote_partial_text(q):
        return partial
    emb_summary = q.get("embeddedSummary")
    if isinstance(emb_summary, dict) and emb_summary.get("kind") == "pat":
        if emb_pat := (q.get("embeddedText") or "").strip():
            return f"[拍一拍] {' '.join(emb_pat.split())}"
    if summary_quote := format_summary_quote(emb_summary, direction=q.get("direction")):
        return summary_quote
    el = q.get("embeddedLink") or {}
    el_title = el.get("title") or ""
    if _is_channels_placeholder(el_title) or (
        not el_title and (el.get("description") or el.get("sourceName") or el.get("durationSeconds") is not None)
    ):
        el_title = el.get("description") or (f"视频号 · {el['sourceName']}" if el.get("sourceName") else "视频号")
    emb_text = q.get("embeddedText") or ""
    for pfx in ("[Channels video] ", "[Channels] "):
        if emb_text.startswith(pfx):
            emb_text = "🎬 " + emb_text[len(pfx):]
            break
    if emb_text == _CHAT_HISTORY_PREFIX or emb_text.startswith(_CHAT_HISTORY_PREFIX + " ") or emb_text.startswith(_CHAT_HISTORY_PREFIX + "\n"):
        first_line = emb_text.splitlines()[0]
        _, h_title = _strip_chat_history_tag(first_line)
        return f"📜 {h_title}" if h_title and h_title != "聊天记录" else "[聊天记录]"
    if emb_text:
        return emb_text
    if q.get("embeddedImage"):
        return "[图片]"
    if q.get("embeddedSticker"):
        return "[表情]"
    if q.get("embeddedVideo"):
        return "[视频]"
    if q.get("embeddedVoice"):
        return "[语音]"
    if ef := q.get("embeddedFile"):
        name = (ef.get("filename") or ef.get("title") or "") if isinstance(ef, dict) else ""
        return f"[文件] {name}" if name else "[文件]"
    if eloc := q.get("embeddedLocation"):
        label = " ".join(x for x in (eloc.get("name"), eloc.get("address")) if x) if isinstance(eloc, dict) else ""
        return f"📍 {label}" if label else "[位置]"
    if el_title:
        return el_title
    for key in ("text", "body", "content", "title"):
        val = q.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    qt, qsub = q.get("type"), q.get("appMessageType")
    if qt == APP:
        mapped = {
            APP_FILE: "[文件]",
            APP_FILE_VARIANT: "[文件]",
            APP_SHARED_STICKER: "[表情]",
            APP_FORWARDED: "[聊天记录]",
            APP_BIG_XML: "[聊天记录]",
            APP_CHANNELS_CARD: "[视频号名片]",
            APP_CHANNELS: "[视频号]",
            APP_GROUP_NOTE: "[群接龙]",
            APP_QUOTE: "[引用消息]",
            APP_PAT: "[拍一拍]",
        }.get(qsub)
        if mapped:
            return mapped
        if qsub in APP_TYPE_NAMES:
            return f"[{APP_TYPE_NAMES[qsub]}]"
        return "[应用消息]" if q.get("state") == "missing" else ""
    if qt in (IMAGE, VOICE, VIDEO, SHORT_VIDEO, STICKER, LOCATION):
        return {
            IMAGE: "[图片]",
            VOICE: "[语音]",
            VIDEO: "[视频]",
            SHORT_VIDEO: "[视频]",
            STICKER: "[表情]",
            LOCATION: "[位置]",
        }[qt]
    if qt == TEXT:
        return "[文字]"
    if qt in WX_TYPE_NAMES:
        return f"[{WX_TYPE_NAMES[qt]}]"
    return ""


def quote_msg_summary(orig: dict) -> str:
    if not isinstance(orig, dict):
        return ""
    if orig.get("recall"):
        return "引用内容已撤回"
    t, sub, body = orig.get("type"), orig.get("appMessageType"), (orig.get("body") or "").strip()
    if is_pat_message(orig) and body:
        return f"[拍一拍] {' '.join(body.split())}"
    if summary_quote := format_summary_quote(orig.get("summary"), direction=orig.get("direction")):
        return summary_quote
    if t == TEXT:
        if link := cards.extract_text_link(body):
            return (link.get("title") or link.get("description") or link.get("url") or body).strip()
        return body
    if is_sticker_message(orig):
        return "[表情]"
    if t in (IMAGE, VOICE, VIDEO, SHORT_VIDEO):
        return {IMAGE: "[图片]", VOICE: "[语音]", VIDEO: "[视频]", SHORT_VIDEO: "[视频]"}[t]
    if t in CONTACT_CARD_TYPES or t == CALL_RECORD:
        return f"[{WX_TYPE_NAMES[t]}]" if t in WX_TYPE_NAMES else "[消息]"
    if t == LOCATION:
        loc = orig.get("location") or {}
        label = " ".join(x for x in (loc.get("name"), loc.get("address")) if x) or body
        return f"📍 {label}" if label else "[位置]"
    if t == APP:
        link = orig.get("link") or {}
        if sub in APP_FILE_TYPES:
            name = (link.get("title") or "").strip()
            return f"[文件] {name}" if name else "[文件]"
        if sub == APP_CHANNELS_CARD:
            return "[视频号名片]"
        if sub == APP_GROUP_NOTE:
            first = body.splitlines()[0].strip() if body else ""
            return f"[群接龙] {first}" if first else "[群接龙]"
        if sub == APP_CHANNELS:
            title = (link.get("description") or link.get("title") or "").strip()
            if title and not _is_channels_placeholder(title):
                return f"🎬 {title}"
            return f"🎬 视频号 · {link['sourceName']}" if link.get("sourceName") else "[视频号]"
        if sub in (APP_FORWARDED, APP_BIG_XML):
            parsed = parse_chat_history(orig)
            if parsed.title and parsed.title != "聊天记录":
                return f"📜 聊天记录 · {parsed.title}"
            previews = parsed.preview_lines(max_items=1)
            return f"📜 聊天记录 · {previews[0]}" if previews else "[聊天记录]"
        if link:
            return (link.get("title") or link.get("description") or link.get("url") or "").strip()
        if sub in APP_TYPE_NAMES:
            return f"[{APP_TYPE_NAMES[sub]}]"
    return body


# ---------------------------------------------------------------------------
# Native WeChat message translation helpers (agent-wechat >= 4.15.0 #1441)
# ---------------------------------------------------------------------------
TRANSLATION_TEXT_MAX_BYTES = 16384

TRANSLATION_LANGUAGE_LABELS: dict[str, str] = {
    "zh_CN": "简体中文",
    "zh_TW": "繁体中文",
    "zh_HK": "繁体中文（香港）",
    "en": "英语",
    "id": "印尼语",
    "ms": "马来语",
    "es": "西班牙语",
    "ko": "韩语",
    "it": "意大利语",
    "ja": "日语",
    "pt": "葡萄牙语",
    "ru": "俄语",
    "th": "泰语",
    "vi": "越南语",
    "ar": "阿拉伯语",
    "tr": "土耳其语",
    "de": "德语",
    "fr": "法语",
}

_TR_STRIP_RE = re.compile(
    r"https?://\S+|www\.\S+|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"|\[[^\s\[\]]{1,12}\]|(?:^|(?<=\s))@[^\s\u2005]+",
    re.IGNORECASE,
)


def format_translation_language_label(code: str | None) -> str:
    """Return a friendly Chinese display label for a WeChat translation language code."""
    c = (code or "").strip()
    if not c:
        return ""
    return TRANSLATION_LANGUAGE_LABELS.get(c, c)


def is_non_chinese_translatable(text: str | None) -> bool:
    """True when `text` is a translatable non-Chinese message that should display the translate button."""
    raw = (text or "").strip()
    if not raw or len(raw.encode("utf-8")) > TRANSLATION_TEXT_MAX_BYTES:
        return False
    cleaned = _TR_STRIP_RE.sub(" ", raw)
    han = kana = hangul = latin = other_alpha = 0
    for ch in cleaned:
        cp = ord(ch)
        if (
            (0x4E00 <= cp <= 0x9FFF)
            or (0x3400 <= cp <= 0x4DBF)
            or (0xF900 <= cp <= 0xFAFF)
            or (0x20000 <= cp <= 0x2EBEF)
        ):
            han += 1
        elif (0x3040 <= cp <= 0x30FF) or (0x31F0 <= cp <= 0x31FF) or (0xFF66 <= cp <= 0xFF9F):
            kana += 1
        elif (0xAC00 <= cp <= 0xD7AF) or (0x1100 <= cp <= 0x11FF) or (0x3130 <= cp <= 0x318F):
            hangul += 1
        elif (
            ("A" <= ch <= "Z")
            or ("a" <= ch <= "z")
            or (0x00C0 <= cp <= 0x024F)
            or (0x1E00 <= cp <= 0x1EFF)
        ):
            latin += 1
        elif ch.isalpha():
            other_alpha += 1

    if kana > 0 or hangul > 0:
        return True
    if other_alpha > 0:
        return han == 0 or other_alpha >= han * 3
    if latin == 0:
        return False
    if han == 0:
        return latin >= 2
    if han == 1:
        return latin >= 6
    return latin >= han * 4
