"""Isolated idle-exiting subprocess worker for `ArticleFetcher` (`curl_cffi` / BoringSSL).

Running `curl_cffi` inside a short-lived worker subprocess keeps `libcurl-impersonate.so`,
BoringSSL, `_cffi_backend`, and their C heap allocations completely out of the long-lived
`telegram-bridge` process. The worker stays warm across burst fetches (reusing cookies & TLS
sessions) and exits cleanly when closed on idle, returning 100% of its memory to the OS.
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
from typing import Any

from .article import (
    IMPERSONATE_BROWSER,
    MAX_FETCH_CONCURRENCY,
    ArticleError,
    ArticleFetcher,
    article_to_dict,
)


def _write_json_line(payload: dict[str, Any], lock: threading.Lock) -> None:
    line = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    with lock:
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()


async def _handle_request(fetcher: ArticleFetcher, req_id: int, url: str) -> dict[str, Any]:
    try:
        art = await fetcher.fetch(url)
        return {"id": req_id, "ok": True, "article": article_to_dict(art)}
    except ArticleError as exc:
        return {
            "id": req_id,
            "ok": False,
            "error": {
                "message": str(exc),
                "code": exc.code,
                "fallback_original": exc.fallback_original,
            },
        }
    except Exception as exc:
        return {
            "id": req_id,
            "ok": False,
            "exception": {
                "type": type(exc).__name__,
                "message": str(exc),
            },
        }


async def _serve() -> int:
    loop = asyncio.get_running_loop()
    inbox: asyncio.Queue[bytes | None] = asyncio.Queue()

    def _stdin_reader() -> None:
        try:
            while True:
                raw = sys.stdin.buffer.readline()
                if not raw:
                    break
                loop.call_soon_threadsafe(inbox.put_nowait, raw)
        except Exception:
            pass
        finally:
            loop.call_soon_threadsafe(inbox.put_nowait, None)

    reader_thread = threading.Thread(target=_stdin_reader, name="article-worker-stdin", daemon=True)
    reader_thread.start()

    first = await inbox.get()
    if first is None:
        return 0
    try:
        init_msg = json.loads(first.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return 2

    if not isinstance(init_msg, dict) or init_msg.get("op") != "init":
        return 2

    fetcher = ArticleFetcher(
        proxy=str(init_msg.get("proxy") or ""),
        max_concurrency=int(init_msg.get("max_concurrency") or MAX_FETCH_CONCURRENCY),
        impersonate=str(init_msg.get("impersonate") or IMPERSONATE_BROWSER),
        idle_timeout=0.0,
        use_worker=False,
    )
    write_lock = threading.Lock()
    in_flight: set[asyncio.Task[None]] = set()

    async def _run_one(req_id: int, url: str) -> None:
        resp = await _handle_request(fetcher, req_id, url)
        _write_json_line(resp, write_lock)

    try:
        while True:
            raw = await inbox.get()
            if raw is None:
                break
            try:
                msg = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if not isinstance(msg, dict):
                continue
            op = msg.get("op")
            if op == "shutdown":
                break
            if op == "fetch":
                req_id = msg.get("id")
                url = msg.get("url")
                if isinstance(req_id, int) and isinstance(url, str):
                    task = asyncio.create_task(_run_one(req_id, url))
                    in_flight.add(task)
                    task.add_done_callback(in_flight.discard)
    finally:
        if in_flight:
            for t in list(in_flight):
                t.cancel()
            await asyncio.gather(*list(in_flight), return_exceptions=True)
        await fetcher.close()
    return 0


def main() -> int:
    try:
        return asyncio.run(_serve())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
