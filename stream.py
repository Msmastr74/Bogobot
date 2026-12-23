import io
import asyncio
import hashlib
import inspect
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from typing import Callable

import discord.backoff
from PIL import Image

from utils.logger_pipe import PipeLogger, log_subprocess_pipe
from utils.type import Coro

COOKIE_DIR = Path(__file__).resolve().parent / "stream_cookies"
# A client that accepts cookie logins and offers live HLS.
LOGGED_IN_EXTRACTOR_ARGS = "youtube:player_client=web_safari"
STALL_TIMEOUT_S = 90

FrameCallback = Callable[[Image.Image], None | Coro[None]]


class StreamHandler:
    PNG_SIG = b"\x89PNG\r\n\x1a\n"
    IEND = b"IEND"

    def __init__(
        self,
        *,
        url: str,
        quality: str,
        on_new_frame: FrameCallback,
        fps: float,
        quiet: bool = False,
        quick_fail_s: float = 120,
        backoff_base_s: int = 2,
        cookies: list[str] | None = None,
        http_headers: list[str] | None = None,
        logger: logging.Logger | None = None,
        loop: asyncio.AbstractEventLoop | None = None
    ):
        self.url = url
        self.quality = quality
        self.on_new_frame = on_new_frame
        self.fps = fps
        self.quiet = quiet
        self.quick_fail_s = quick_fail_s
        self.backoff_base_s = backoff_base_s
        self.cookies = cookies or []
        self.http_headers = http_headers or []
        self.logger = logger or logging.getLogger(__name__)
        self.async_loop: asyncio.AbstractEventLoop | None = loop
        self._frame_future = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._procs: list[subprocess.Popen[bytes]] = []
        self._stderr_loggers: list[PipeLogger] = []

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self, timeout: float | None = 10) -> None:
        self._stop.set()
        self._kill_procs()
        if self._thread:
            self._thread.join(timeout)

    def _callback_is_async(self) -> bool:
        return inspect.iscoroutinefunction(self.on_new_frame)

    def _loop(self) -> None:
        backoff = discord.backoff.ExponentialBackoff(base=self.backoff_base_s)
        while not self._stop.is_set():
            t0 = time.monotonic()
            try:
                self._run_once()
            except Exception:
                self.logger.warning("Stream failed with error", exc_info=True)
            lifetime = time.monotonic() - t0
            self._kill_procs()
            if lifetime < self.quick_fail_s:
                delay = backoff.delay()
                self.logger.info(f"Stream restart scheduled in {delay:.1f}s")
                self._sleep(delay)
            else:
                # A long run (e.g. the ~6h manifest expiry) restarts right away.
                backoff = discord.backoff.ExponentialBackoff(base=self.backoff_base_s)

    def _run_once(self) -> None:
        source = self._resolve_stream()
        if source is None or self._stop.is_set():
            return
        stream_url, user_agent = source
        ffmpeg = subprocess.Popen(
            [
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel", "error" if self.quiet else "info",
                *(["-user_agent", user_agent] if user_agent else []),
                "-re",
                "-i", stream_url,
                "-vf", f"fps={self.fps}",
                "-f", "image2pipe",
                "-vcodec", "png",
                "pipe:1",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._procs = [ffmpeg]
        ffmpeg_logger = log_subprocess_pipe(
            ffmpeg.stderr,
            self.logger,
            prefix="ffmpeg",
            level=logging.DEBUG,
        )
        if ffmpeg_logger:
            self._stderr_loggers.append(ffmpeg_logger)
        if ffmpeg.stdout is None:
            raise RuntimeError("ffmpeg stdout was not piped")
        buf = bytearray()
        # ffmpeg can keep retrying an expired stream URL without exiting, so
        # kill it when frames stop; _loop then resolves a fresh URL.
        watchdog = self._start_watchdog(ffmpeg, "ffmpeg produced no frames")
        try:
            while not self._stop.is_set():
                chunk = os.read(ffmpeg.stdout.fileno(), 8192)
                if not chunk:
                    break
                buf.extend(chunk)
                for png in self._pop_pngs(buf):
                    watchdog.cancel()
                    watchdog = self._start_watchdog(ffmpeg, "ffmpeg produced no frames")
                    img = Image.open(io.BytesIO(png))
                    img.load()
                    self._emit_frame(img)
        finally:
            watchdog.cancel()
            # Nothing reads its output anymore, so it could block instead of exiting.
            if ffmpeg.poll() is None:
                ffmpeg.kill()

        self._close_pipe_logger(ffmpeg_logger)

    def _resolve_stream(self) -> tuple[str, str | None] | None:
        """Ask yt-dlp for the stream's URL and the user agent to request it with."""
        height = re.sub(r"\D", "", self.quality)
        cmd = [
            sys.executable, "-m", "yt_dlp",
            "--ignore-config",
            "--quiet",
            "--no-playlist",
            # Node.js solves YouTube's JavaScript challenges.
            "--no-js-runtimes", "--js-runtimes", "node",
            "--format", f"best[height<={height}]/best" if height else self.quality,
            "--print", "%(.{url,http_headers})j",
        ]
        if cookie_file := self._cookie_file():
            cmd += ["--cookies", str(cookie_file), "--extractor-args", LOGGED_IN_EXTRACTOR_ARGS]
        for header in self.http_headers:
            name, _, value = header.partition("=")
            cmd += ["--add-headers", f"{name}:{value}"]

        ytdlp = subprocess.Popen(
            [*cmd, self.url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._procs = [ytdlp]
        ytdlp_logger = log_subprocess_pipe(
            ytdlp.stderr,
            self.logger,
            prefix="yt-dlp",
            level=logging.WARNING,
        )
        if ytdlp_logger:
            self._stderr_loggers.append(ytdlp_logger)
        if ytdlp.stdout is None:
            raise RuntimeError("yt-dlp stdout was not piped")
        watchdog = self._start_watchdog(ytdlp, "yt-dlp did not finish")
        try:
            output = ytdlp.stdout.read()
            returncode = ytdlp.wait()
        finally:
            watchdog.cancel()
            ytdlp.stdout.close()
        self._close_pipe_logger(ytdlp_logger)
        if returncode != 0 or not output.strip():
            return None
        info = json.loads(output)
        return info["url"], (info.get("http_headers") or {}).get("User-Agent")

    def _cookie_file(self) -> Path | None:
        """Return the cookie jar yt-dlp reads and saves refreshed cookies to.

        The jar is created from the configured cookies and named after their hash,
        so refreshed values persist until different cookies are configured.
        """
        if not self.cookies:
            return None
        digest = hashlib.sha256("\n".join(self.cookies).encode()).hexdigest()[:16]
        path = COOKIE_DIR / f"{digest}.txt"
        if path.exists():
            return path
        COOKIE_DIR.mkdir(mode=0o700, exist_ok=True)
        for old in COOKIE_DIR.glob("*.txt"):
            old.unlink()
        expires = int(time.time()) + 365 * 24 * 60 * 60
        lines = ["# Netscape HTTP Cookie File"]
        for cookie in self.cookies:
            name, _, value = cookie.partition("=")
            lines.append("\t".join((".youtube.com", "TRUE", "/", "TRUE", str(expires), name, value)))
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as file:
            file.write("\n".join(lines) + "\n")
        return path

    def _start_watchdog(self, process: subprocess.Popen[bytes], reason: str) -> threading.Timer:
        def expire() -> None:
            self.logger.warning(f"{reason} for {STALL_TIMEOUT_S}s; restarting the stream")
            process.kill()

        timer = threading.Timer(STALL_TIMEOUT_S, expire)
        timer.daemon = True
        timer.start()
        return timer

    def _emit_frame(self, img: Image.Image) -> None:
        if self._callback_is_async():
            loop = self.async_loop
            if loop is None:
                raise RuntimeError("Async frame callback was used, but no async loop exists")
            if self._frame_future and not self._frame_future.done():
                self.logger.warning("Previous frame is still being processed, dropping frame")
                return
            async def runner() -> None:
                await self.on_new_frame(img)  # type: ignore[misc]
            self._frame_future = asyncio.run_coroutine_threadsafe(runner(), loop)
            self._frame_future.add_done_callback(self._log_frame_callback_error)
        else:
            self.on_new_frame(img)

    def _log_frame_callback_error(self, future: Future):
        if future.cancelled():
            return
        exception = future.exception()
        if exception is None:
            return
        self.logger.critical(
            "Stream frame callback failed",
            exc_info=(type(exception), exception, exception.__traceback__),
        )

    def _pop_pngs(self, buf: bytearray) -> list[bytes]:
        out = []
        while True:
            start = buf.find(self.PNG_SIG)
            if start < 0:
                buf.clear()
                return out
            del buf[:start]
            pos = len(self.PNG_SIG)
            while True:
                if len(buf) < pos + 8:
                    return out
                n = int.from_bytes(buf[pos:pos + 4], "big")
                typ = bytes(buf[pos + 4:pos + 8])
                pos += 12 + n
                if len(buf) < pos:
                    return out
                if typ == self.IEND:
                    out.append(bytes(buf[:pos]))
                    del buf[:pos]
                    break

    def _kill_procs(self) -> None:
        for p in self._procs:
            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=3)
                except Exception:
                    p.kill()
        self._procs = []
        for pipe_logger in self._stderr_loggers:
            pipe_logger.close()
        self._stderr_loggers = []

    def _close_pipe_logger(self, pipe_logger: PipeLogger | None) -> None:
        if pipe_logger is None:
            return
        pipe_logger.close()
        try:
            self._stderr_loggers.remove(pipe_logger)
        except ValueError:
            pass

    def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while not self._stop.is_set() and time.monotonic() < end:
            time.sleep(min(0.25, end - time.monotonic()))
