# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import os
import re
import secrets
import shutil
import socket
import string
import time
from contextlib import suppress
from html import escape
from pathlib import Path

import httpx
from hcaptcha_challenger.models import ChallengeSignal
from loguru import logger
from playwright.async_api import Page, Response

from accounts import mask_email
from settings import settings

_CF_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
_LHR_URL_RE = re.compile(r"https://[a-zA-Z0-9-]+\.lhr\.life")
_NOVNC_WEB_DIR = Path("/usr/share/novnc")
_SECURITY_TEXT_MARKERS = (
    "one more step",
    "please complete a security check",
    "verify you are human",
    "verify that you are human",
)

# Prevents repeated Telegram portal prompts inside retry loops after a timeout.
_manual_timeout_abort = False


class ManualCaptchaTimeoutError(RuntimeError):
    """Raised when a manual CAPTCHA session expires without user completion."""


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _generate_vnc_password(length: int = 8) -> str:
    # Classic RFB / x11vnc -passwd uses up to 8 characters.
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _context_label_tr(context: str) -> str:
    ctx = (context or "").lower()
    if ctx == "pre_login":
        return "Ön Güvenlik Kontrolü"
    if ctx.startswith("login"):
        return "Epic Games Giriş"
    if ctx.startswith("cart_purchase"):
        return "Sepet Ödeme"
    if ctx.startswith("checkout"):
        return "Oyun Alma / Ödeme"
    return context or "Doğrulama"


async def send_telegram_html_message(text: str) -> bool:
    token = _env("TELEGRAM_BOT_TOKEN")
    chat_id = _env("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        logger.warning("Telegram bot credentials missing; cannot send manual CAPTCHA link")
        return False

    endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
    payload: dict[str, object] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
            response = await client.post(endpoint, json=payload)
            response.raise_for_status()
        return True
    except Exception as err:
        logger.warning(
            "Failed to deliver Telegram CAPTCHA message | error_type={}", type(err).__name__
        )
        return False


async def has_visible_captcha(page: Page) -> bool:
    for frame in page.frames:
        frame_url = (frame.url or "").lower()
        if "hcaptcha" not in frame_url:
            continue

        is_checkbox = "frame=checkbox" in frame_url
        if is_checkbox and "size=invisible" in frame_url:
            continue

        min_w = 200 if not is_checkbox else 180
        min_h = 150 if not is_checkbox else 50

        with suppress(Exception):
            frame_el = await frame.frame_element()
            box = await frame_el.evaluate(
                """
                (el) => {
                  const r = el.getBoundingClientRect();
                  const s = window.getComputedStyle(el);
                  const opacity = parseFloat(s.opacity || '1');
                  const inViewport =
                    r.right > 0 &&
                    r.bottom > 0 &&
                    r.left < window.innerWidth &&
                    r.top < window.innerHeight;
                  return {
                    w: r.width,
                    h: r.height,
                    visible:
                      r.width > 0 &&
                      r.height > 0 &&
                      inViewport &&
                      s.visibility !== 'hidden' &&
                      s.display !== 'none' &&
                      opacity > 0.05
                  };
                }
                """
            )
            if (
                isinstance(box, dict)
                and box.get("visible")
                and box.get("w", 0) >= min_w
                and box.get("h", 0) >= min_h
            ):
                return True

    with suppress(Exception):
        title = (await page.title()).lower()
        if "just a moment" in title:
            return True

    with suppress(Exception):
        body_text = (await page.locator("body").inner_text(timeout=1000)).lower()
        if any(marker in body_text for marker in _SECURITY_TEXT_MARKERS):
            return True

    with suppress(Exception):
        for frame in page.frames:
            if "purchase" in (frame.url or "").lower():
                frame_text = (await frame.locator("body").inner_text(timeout=800)).lower()
                if any(marker in frame_text for marker in _SECURITY_TEXT_MARKERS):
                    return True

    return False


async def _wait_for_local_port(port: int, timeout: float = 12.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()
            return True
        except OSError:
            await asyncio.sleep(0.25)
    return False


async def _wait_for_tunnel_http_ok(base_url: str, timeout: float = 25.0) -> bool:
    deadline = time.monotonic() + timeout
    target = f"{base_url}/vnc.html"
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(5.0, connect=4.0), follow_redirects=True
    ) as client:
        while time.monotonic() < deadline:
            with suppress(Exception):
                resp = await client.get(target)
                if resp.status_code == 200:
                    return True
            await asyncio.sleep(1.5)
    return False


class _ManualVncPortal:
    def __init__(self) -> None:
        self._procs: list[asyncio.subprocess.Process] = []
        self._drain_tasks: list[asyncio.Task[None]] = []
        self.portal_urls: list[tuple[str, str]] = []

    @staticmethod
    def is_supported() -> bool:
        return bool(
            os.getenv("DISPLAY")
            and shutil.which("x11vnc")
            and shutil.which("websockify")
            and _NOVNC_WEB_DIR.exists()
            and (shutil.which("ssh") or shutil.which("cloudflared"))
        )

    async def _start_ssh_tunnel(
        self, web_port: int, vnc_password: str
    ) -> tuple[str, str] | None:
        if not shutil.which("ssh"):
            return None
        proc = await asyncio.create_subprocess_exec(
            "ssh",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ServerAliveInterval=30",
            "-o",
            "ConnectTimeout=15",
            "-R",
            f"80:127.0.0.1:{web_port}",
            "nokey@localhost.run",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        self._procs.append(proc)
        tunnel_url = await self._read_matching_url(proc, _LHR_URL_RE, timeout=25.0)
        if not tunnel_url:
            return None
        self._drain_tasks.append(asyncio.create_task(self._drain_stream(proc.stdout)))
        if not await _wait_for_tunnel_http_ok(tunnel_url, timeout=20.0):
            return None
        return (
            "Bağlantı 1 (lhr.life)",
            f"{tunnel_url}/vnc.html?autoconnect=true&resize=scale&password={vnc_password}",
        )

    async def _start_cloudflared_tunnel(
        self, web_port: int, vnc_password: str
    ) -> tuple[str, str] | None:
        if not shutil.which("cloudflared"):
            return None
        proc = await asyncio.create_subprocess_exec(
            "cloudflared",
            "tunnel",
            "--no-autoupdate",
            "--protocol",
            "http2",
            "--url",
            f"http://127.0.0.1:{web_port}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        self._procs.append(proc)
        tunnel_url = await self._read_matching_url(proc, _CF_URL_RE, timeout=25.0)
        if not tunnel_url:
            return None
        self._drain_tasks.append(asyncio.create_task(self._drain_stream(proc.stdout)))
        if not await _wait_for_tunnel_http_ok(tunnel_url, timeout=25.0):
            return None
        return (
            "Bağlantı 2 (Cloudflare)",
            f"{tunnel_url}/vnc.html?autoconnect=true&resize=scale&password={vnc_password}",
        )

    async def __aenter__(self) -> "_ManualVncPortal":
        display = os.getenv("DISPLAY", "")
        vnc_port = _find_free_port()
        web_port = _find_free_port()
        vnc_password = _generate_vnc_password(8)

        try:
            x11vnc_proc = await asyncio.create_subprocess_exec(
                "x11vnc",
                "-display",
                display,
                "-rfbport",
                str(vnc_port),
                "-listen",
                "127.0.0.1",
                "-passwd",
                vnc_password,
                "-forever",
                "-shared",
                "-noxdamage",
                "-quiet",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            self._procs.append(x11vnc_proc)
            if not await _wait_for_local_port(vnc_port, timeout=12.0):
                raise RuntimeError("x11vnc did not start listening on localhost")

            websockify_proc = await asyncio.create_subprocess_exec(
                "websockify",
                f"--web={_NOVNC_WEB_DIR}",
                f"127.0.0.1:{web_port}",
                f"127.0.0.1:{vnc_port}",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            self._procs.append(websockify_proc)
            if not await _wait_for_local_port(web_port, timeout=12.0):
                raise RuntimeError("websockify/noVNC did not start listening on localhost")

            results = await asyncio.gather(
                self._start_ssh_tunnel(web_port, vnc_password),
                self._start_cloudflared_tunnel(web_port, vnc_password),
                return_exceptions=True,
            )
            self.portal_urls = [
                item for item in results if isinstance(item, tuple) and len(item) == 2
            ]
            if not self.portal_urls:
                raise RuntimeError("No verified tunnel URL became reachable (HTTP 200)")

            return self
        except Exception:
            await self.__aexit__(None, None, None)
            raise

    @staticmethod
    async def _read_matching_url(
        proc: asyncio.subprocess.Process,
        pattern: re.Pattern[str],
        timeout: float = 25.0,
    ) -> str | None:
        if proc.stdout is None:
            return None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = max(0.1, deadline - time.monotonic())
            try:
                raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
            except asyncio.TimeoutError:
                return None
            if not raw_line:
                return None
            text = raw_line.decode("utf-8", errors="ignore")
            match = pattern.search(text)
            if match:
                return match.group(0)
        return None

    @staticmethod
    async def _drain_stream(stream: asyncio.StreamReader | None) -> None:
        if stream is None:
            return
        with suppress(asyncio.CancelledError, Exception):
            while await stream.readline():
                pass

    async def __aexit__(self, exc_type, exc, tb) -> None:
        for task in self._drain_tasks:
            task.cancel()
        for task in self._drain_tasks:
            with suppress(asyncio.CancelledError, Exception):
                await task
        self._drain_tasks.clear()

        for proc in reversed(self._procs):
            if proc.returncode is None:
                with suppress(Exception):
                    proc.terminate()
        for proc in reversed(self._procs):
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except asyncio.TimeoutError:
                    with suppress(Exception):
                        proc.kill()
                        await proc.wait()
        self._procs.clear()
        self.portal_urls.clear()


async def solve_captcha_manually_via_telegram(
    page: Page,
    *,
    context: str,
    timeout_seconds: float | None = None,
) -> ChallengeSignal:
    global _manual_timeout_abort

    if _manual_timeout_abort:
        logger.warning(
            "Skipping duplicate manual CAPTCHA prompt after previous timeout ({})", context
        )
        return ChallengeSignal.FAILURE

    solve_timeout = float(timeout_seconds or settings.MANUAL_CAPTCHA_TIMEOUT_SECONDS or 300)
    is_probe = context in {"checkout_probe", "checkout_extended_probe"}
    if context == "pre_login":
        appear_wait = 0.0
    elif context == "checkout_probe":
        appear_wait = 8.0
    elif context == "checkout_extended_probe":
        appear_wait = 15.0
    else:
        appear_wait = 10.0

    passed_event = asyncio.Event()

    async def _on_response(response: Response) -> None:
        url_lower = (response.url or "").lower()
        if "hcaptcha" not in url_lower or "checkcaptcha" not in url_lower:
            return
        with suppress(Exception):
            data = await response.json()
            if isinstance(data, dict) and data.get("pass") is True:
                passed_event.set()

    page.on("response", _on_response)
    try:
        # Phase 1: Wait briefly to confirm whether a visible CAPTCHA actually appears.
        captcha_detected = await has_visible_captcha(page)
        appear_deadline = time.monotonic() + appear_wait
        while not captcha_detected and time.monotonic() < appear_deadline:
            if passed_event.is_set():
                logger.info("Manual CAPTCHA check: hCaptcha passed automatically ({})", context)
                return ChallengeSignal.SUCCESS
            if (
                context != "pre_login"
                and context.startswith("login")
                and "/id/login" not in (page.url or "").lower()
            ):
                logger.info("Manual CAPTCHA check: login progressed without CAPTCHA ({})", context)
                return ChallengeSignal.SUCCESS
            await asyncio.sleep(0.5)
            captcha_detected = await has_visible_captcha(page)

        if not captcha_detected:
            if is_probe:
                logger.debug("No visible CAPTCHA detected during probe ({})", context)
                return ChallengeSignal.FAILURE
            logger.debug("No visible CAPTCHA detected during wait ({})", context)
            return ChallengeSignal.SUCCESS

        # Phase 2: CAPTCHA is visible -> start temporary VNC portal and notify via Telegram.
        with suppress(Exception):
            await page.bring_to_front()

        label = _context_label_tr(context)
        minutes = max(1, round(solve_timeout / 60))
        account_text = mask_email(settings.EPIC_EMAIL) if settings.EPIC_EMAIL else ""

        portal: _ManualVncPortal | None = None
        if _ManualVncPortal.is_supported():
            portal = _ManualVncPortal()
            await portal.__aenter__()
            msg_lines = [
                "🧩 <b>Epic Games CAPTCHA Doğrulaması Gerekiyor</b>",
                "",
                f"Aşama: {escape(label)}",
            ]
            if account_text:
                msg_lines.append(f"Hesap: <code>{escape(account_text)}</code>")
            msg_lines.append("")
            for link_label, url in portal.portal_urls:
                msg_lines.append(f'🔗 <a href="{escape(url, quote=True)}">{escape(link_label)}</a>')
            msg_lines.extend(
                [
                    "",
                    f"⏳ Süre: {minutes} dakika. Biri açılmazsa diğer linki dene; çözdüğünde işlem otomatik devam edecek ve bağlantılar kapanacaktır.",
                ]
            )
            sent = await send_telegram_html_message("\n".join(msg_lines))
            if not sent:
                raise ManualCaptchaTimeoutError(
                    "Manual CAPTCHA required, but Telegram notification could not be delivered. "
                    "Check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID."
                )
            logger.warning(
                "Manual CAPTCHA portal active | context={} | timeout={}s | links={} | sent to Telegram",
                context,
                int(solve_timeout),
                len(portal.portal_urls),
            )
        else:
            msg_lines = [
                "🧩 <b>Epic Games CAPTCHA Doğrulaması Gerekiyor</b>",
                "",
                f"Aşama: {escape(label)}",
                "Yerel tarayıcı penceresinden CAPTCHA'yı çözebilirsin.",
                f"⏳ Süre: {minutes} dakika.",
            ]
            await send_telegram_html_message("\n".join(msg_lines))
            logger.warning(
                "Manual CAPTCHA waiting in local browser | context={} | timeout={}s",
                context,
                int(solve_timeout),
            )

        is_login_context = context != "pre_login" and context.startswith("login")

        try:
            deadline = time.monotonic() + solve_timeout
            absent_since: float | None = None

            while time.monotonic() < deadline:
                if passed_event.is_set():
                    await asyncio.sleep(1.5)
                    clear_deadline = time.monotonic() + 2.5
                    while time.monotonic() < clear_deadline and await has_visible_captcha(page):
                        await asyncio.sleep(0.5)
                    logger.success(
                        "Manual CAPTCHA solved (hCaptcha pass response) | context={}", context
                    )
                    await send_telegram_html_message(
                        f"✅ <b>CAPTCHA çözüldü!</b> ({escape(label)})\n"
                        "İşleme devam ediliyor ve geçici bağlantı kapatılıyor..."
                    )
                    return ChallengeSignal.SUCCESS

                still_visible = await has_visible_captcha(page)
                if not still_visible:
                    if is_login_context and "/id/login" not in (page.url or "").lower():
                        logger.success(
                            "Manual CAPTCHA solved (login redirected) | context={}", context
                        )
                        await send_telegram_html_message(
                            f"✅ <b>CAPTCHA çözüldü!</b> ({escape(label)})\n"
                            "İşleme devam ediliyor ve geçici bağlantı kapatılıyor..."
                        )
                        return ChallengeSignal.SUCCESS
                    if not is_login_context:
                        if absent_since is None:
                            absent_since = time.monotonic()
                        elif time.monotonic() - absent_since >= 2.5:
                            logger.success(
                                "Manual CAPTCHA solved (overlay cleared) | context={}", context
                            )
                            await send_telegram_html_message(
                                f"✅ <b>CAPTCHA çözüldü!</b> ({escape(label)})\n"
                                "İşleme devam ediliyor ve geçici bağlantı kapatılıyor..."
                            )
                            return ChallengeSignal.SUCCESS
                else:
                    absent_since = None

                await asyncio.sleep(0.5)

            _manual_timeout_abort = True
            logger.error(
                "Manual CAPTCHA timed out after {}s | context={}", int(solve_timeout), context
            )
            await send_telegram_html_message(
                f"⏰ <b>CAPTCHA süresi doldu</b> ({minutes} dk, {escape(label)}).\n"
                "Geçici bağlantı kapatıldı."
            )
            raise ManualCaptchaTimeoutError(
                f"Manual CAPTCHA timed out after {int(solve_timeout)}s ({context})"
            )
        finally:
            if portal is not None:
                await portal.__aexit__(None, None, None)
                logger.info("Manual CAPTCHA portal closed | context={}", context)
    finally:
        with suppress(Exception):
            page.remove_listener("response", _on_response)
