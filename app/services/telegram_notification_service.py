# -*- coding: utf-8 -*-
from __future__ import annotations

import asyncio
import os
import re
from html import escape, unescape
from typing import TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit

import httpx
from loguru import logger

from models import PromotionGame
from services.epic_collection_summary_service import CollectionSummary
from services.epic_games_service import get_promotions

if TYPE_CHECKING:
    from models import WeeklyFreeGamesReport


def _env(name: str) -> str:
    return os.getenv(name, "").strip()


def telegram_notifications_enabled() -> bool:
    return bool(_env("TELEGRAM_BOT_TOKEN") and _env("TELEGRAM_CHAT_ID"))


def _format_error(error: Exception | str | None) -> str:
    if error is None:
        return "Bilinmeyen hata"

    message = str(error).strip() or type(error).__name__
    lines = [line.strip() for line in message.splitlines() if line.strip()]
    for line in lines:
        lowered = line.lower()
        if lowered.startswith(("traceback", "file \"")):
            continue
        message = line
        break

    prefix = type(error).__name__ if isinstance(error, Exception) else ""
    if prefix and prefix not in message:
        message = f"{prefix}: {message}"

    if len(message) > 360:
        return message[:350] + "...(kısaltıldı)"
    return message


def _format_game_title(game: PromotionGame) -> str:
    return game.title or game.url or "Bilinmeyen Oyun"


def _format_telegram_game_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.netloc.lower() != "store.epicgames.com":
        return url

    path = parts.path
    if path == "/en-US" or path.startswith("/en-US/"):
        path = f"/tr{path[len('/en-US'):]}"

    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def _format_game_link(game: PromotionGame) -> str:
    title = escape(_format_game_title(game), quote=True)
    url = game.url.strip()
    if not url:
        return title
    return f'<a href="{escape(_format_telegram_game_url(url), quote=True)}">{title}</a>'


def _format_games(games: list[PromotionGame]) -> str:
    if not games:
        return "Yok"

    lines = []
    for game in games:
        lines.append(f"- {_format_game_link(game)}")
    return "\n".join(lines)


def build_telegram_summary_message(
    summary: CollectionSummary, *, account_label: str | None = None
) -> str:
    if summary.error_message and summary.newly_claimed_promotions:
        status = "Kısmen Başarılı"
    elif summary.error_message:
        status = "Başarısız"
    elif summary.unconfirmed_promotions:
        status = "Onay Gerekiyor"
    else:
        status = "Başarılı"

    sections = ["🎮 Epic Games Haftalık Ücretsiz Oyun Sonucu"]

    if account_label:
        sections.extend(["", f"Hesap: {escape(account_label, quote=True)}"])

    sections.extend(
        [
            "",
            f"Durum: {status}",
            "",
            "Bu Haftanın Oyunları:",
            _format_games(summary.all_promotions),
            "",
            "Yeni Alınanlar:",
            _format_games(summary.newly_claimed_promotions),
            "",
            "Daha Önce Alınmış:",
            _format_games(summary.previously_claimed_promotions),
        ]
    )

    if summary.unconfirmed_promotions:
        sections.extend(["", "Doğrulanamayanlar:", _format_games(summary.unconfirmed_promotions)])

    if summary.failed_promotions:
        sections.extend(["", "Alınamayanlar:", _format_games(summary.failed_promotions)])

    if summary.error_message:
        sections.extend(
            ["", "Hata Nedeni:", escape(_format_error(summary.error_message), quote=True)]
        )

    message = "\n".join(sections)
    if len(message) > 3900:
        message = message[:3850].rsplit("\n", 1)[0]
        return message + "\n...(mesaj çok uzun olduğu için kısaltıldı)"
    return message


def _safe_current_promotions() -> list[PromotionGame]:
    try:
        return get_promotions()
    except Exception as err:
        logger.warning(
            "Failed to load current Epic promotions for failure notification | error_type={}",
            type(err).__name__,
        )
        return []


def failure_summary_from_exception(err: Exception) -> CollectionSummary:
    summary = getattr(err, "summary", None)
    if not isinstance(summary, CollectionSummary):
        promotions = _safe_current_promotions()
        summary = CollectionSummary(all_promotions=promotions, unconfirmed_promotions=promotions)

    if not summary.error_message:
        summary.error_message = _format_error(err)
    return summary


async def send_collection_summary_to_telegram(
    summary: CollectionSummary, *, account_label: str | None = None
) -> None:
    token = _env("TELEGRAM_BOT_TOKEN")
    chat_id = _env("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        logger.debug("Telegram notification is not configured; skipping delivery")
        return

    endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        payload: dict[str, object] = {
            "chat_id": chat_id,
            "text": build_telegram_summary_message(summary, account_label=account_label),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
            response = await client.post(endpoint, json=payload)
            response.raise_for_status()
    except httpx.HTTPStatusError as err:
        logger.warning("Telegram notification failed | status={}", err.response.status_code)
        return
    except httpx.HTTPError as err:
        logger.warning("Telegram notification failed | error_type={}", type(err).__name__)
        return
    except Exception as err:
        logger.warning(
            "Telegram notification failed before delivery | error_type={}", type(err).__name__
        )
        return

    logger.success("Telegram claim summary sent")


def _safe_http_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not cleaned:
        return ""
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return ""
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return ""
    return cleaned


def _split_html_lines(lines: list[str], max_len: int = 3800) -> list[str]:
    """Split self-contained HTML lines into Telegram-safe chunks on newline boundaries."""
    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0
    suffix = "...(kısaltıldı)"

    for line in lines:
        if len(line) > max_len:
            if current_lines:
                chunks.append("\n".join(current_lines))
                current_lines = []
                current_len = 0
            plain = unescape(re.sub(r"<[^>]+>", "", line))
            limit = max(1, max_len - len(suffix))
            clipped = escape(plain[:limit], quote=True)
            while len(clipped) > limit and limit > 1:
                limit = max(1, limit - 32)
                clipped = escape(plain[:limit], quote=True)
            chunks.append(clipped + suffix)
            continue

        added_len = len(line) + (1 if current_lines else 0)
        if current_lines and current_len + added_len > max_len:
            chunks.append("\n".join(current_lines))
            current_lines = [line]
            current_len = len(line)
        else:
            current_lines.append(line)
            current_len += added_len

    if current_lines:
        chunks.append("\n".join(current_lines))
    return chunks


def _build_upcoming_html_lines(upcoming_games: list[PromotionGame]) -> list[str]:
    if not upcoming_games:
        return []

    from services.game_review_service import format_istanbul_datetime

    lines = ["", "📅 <b>Önümüzdeki Haftanın / Sıradaki Ücretsiz Oyunu</b>"]
    for upcoming in upcoming_games:
        u_title = escape(_format_game_title(upcoming), quote=True)
        u_url = _safe_http_url(_format_telegram_game_url(upcoming.url))
        start_tsi = format_istanbul_datetime(upcoming.start_date)
        end_tsi = format_istanbul_datetime(upcoming.end_date)

        if upcoming.is_mystery:
            when_part = (
                f"⏳ {escape(start_tsi, quote=True)} tarihinde açıklanacak"
                if start_tsi
                else "⏳ Yakında açıklanacak"
            )
            link_part = (
                f' (<a href="{escape(u_url, quote=True)}">Epic Ücretsiz Oyunlar</a>)'
                if u_url
                else ""
            )
            lines.append(f"• 🎁 <b>Gizemli Oyun</b> ({u_title}) — {when_part}{link_part}")
        else:
            title_part = (
                f'<a href="{escape(u_url, quote=True)}">{u_title}</a>' if u_url else u_title
            )
            date_parts = [escape(part, quote=True) for part in (start_tsi, end_tsi) if part]
            when_part = f" — ⏳ {' – '.join(date_parts)}" if date_parts else ""
            price_part = (
                f" (Normal Fiyat: {escape(upcoming.original_price, quote=True)})"
                if upcoming.original_price
                else ""
            )
            lines.append(f"• 🆕 {title_part}{when_part}{price_part}")

    return lines


def build_telegram_weekly_review_messages(report: WeeklyFreeGamesReport) -> list[str]:
    from services.epic_promotions_service import is_daily_holiday_drop
    from services.game_review_service import format_istanbul_datetime, resolve_score_tier

    if not report.items:
        base_lines = [
            "🎮 <b>Epic Games Haftalık Ücretsiz Oyunlar</b>",
            "",
            "Şu anda Epic Games Store'da aktif ücretsiz oyun bulunamadı.",
        ]
        base_lines.extend(_build_upcoming_html_lines(report.upcoming_games))
        return _split_html_lines(base_lines)

    messages: list[str] = []
    total = len(report.items)

    for idx, entry in enumerate(report.items, 1):
        game = entry.game
        review = entry.review
        title = _format_game_title(game)
        epic_url = _safe_http_url(
            _format_telegram_game_url(review.epic_url if review else game.url)
        )
        header_suffix = f" ({idx}/{total})" if total > 1 else ""
        header_label = (
            "🎄 <b>Epic Games Yılbaşı Gizemli Oyun İncelemesi"
            if is_daily_holiday_drop(game)
            else "🎮 <b>Epic Games Haftalık Ücretsiz Oyun İncelemesi"
        )

        lines: list[str] = [
            f"{header_label}{header_suffix}</b>",
            f"🕹️ <b>{escape(title, quote=True)}</b>",
        ]

        meta_items: list[str] = []
        if game.original_price:
            meta_items.append(f"💰 Normal Fiyat: {escape(game.original_price, quote=True)}")
        if end_tsi := format_istanbul_datetime(game.end_date):
            meta_items.append(f"⏳ Ücretsiz Bitiş: {escape(end_tsi, quote=True)}")
        if meta_items:
            lines.append(" | ".join(meta_items))

        if review is None:
            lines.append("")
            if game.is_mystery:
                lines.append("🎁 <b>Gizemli oyun henüz Epic tarafından açıklanmadı.</b>")
            else:
                lines.append(
                    f"⚠️ <b>Yapay zekâ incelemesi alınamadı:</b> "
                    f"{escape(_format_error(entry.error), quote=True)}"
                )
            if epic_url:
                lines.append(
                    f'🔗 <a href="{escape(epic_url, quote=True)}">'
                    f"{escape(title, quote=True)} (Epic Games Store)</a>"
                )
            if idx == total:
                lines.extend(_build_upcoming_html_lines(report.upcoming_games))
            messages.extend(_split_html_lines(lines))
            continue

        tier_label, tier_desc = resolve_score_tier(review.score)
        library_decision = "Evet" if review.worth_adding_to_library else "Hayır"
        play_decision = "Evet" if review.worth_playing else "Hayır"
        steam_url = _safe_http_url(review.steam_url)

        lines.extend(
            [
                "",
                f"⭐ <b>Puan: {review.score}/100 — {escape(tier_label, quote=True)}</b>",
                f"<i>{escape(tier_desc, quote=True)}</i>",
                f"🏷️ <b>AI Sınıfı:</b> {escape(review.game_category, quote=True)}",
                "",
                f"• <b>Oyun Türü:</b> {escape(review.genre, quote=True)}",
                f"• <b>Oynanış:</b> {escape(review.gameplay, quote=True)}",
                f"• <b>Grafikler:</b> {escape(review.graphics, quote=True)}",
                f"• <b>Hikâye:</b> {escape(review.story, quote=True)}",
                f"• <b>Oyun Süresi:</b> {escape(review.playtime, quote=True)}",
                f"• <b>Zorluk:</b> {escape(review.difficulty, quote=True)}",
                f"• <b>Oyuncu Yorumları:</b> {escape(review.player_reviews, quote=True)}",
                f"• <b>Teknik Sorunlar:</b> {escape(review.technical_issues, quote=True)}",
                f"• <b>Çevrimiçi Durum:</b> {escape(review.online_status, quote=True)}",
                f"• <b>Ek Maliyetler:</b> {escape(review.extra_costs, quote=True)}",
                "",
                f"🌐 <b>Türkçe Desteği:</b> {escape(review.turkish_support, quote=True)}",
                f"⚠️ <b>En Büyük Dezavantajı:</b> {escape(review.biggest_disadvantage, quote=True)}",
                f"💸 <b>Ücretli Olsa Alır mıydım?</b> {escape(review.would_buy_if_paid, quote=True)}",
                "",
                "📌 <b>İki Ayrı Karar</b>",
                (
                    f"• <b>Kütüphaneye eklemeye değer mi?</b> {library_decision} — "
                    f"{escape(review.worth_adding_reason, quote=True)}"
                ),
                (
                    f"• <b>Gerçekten oynanmaya değer mi?</b> {play_decision} — "
                    f"{escape(review.worth_playing_reason, quote=True)}"
                ),
                "",
                f"🧠 <b>Yapay Zekânın Nihai Kararı: {escape(review.final_verdict_title, quote=True)}</b>",
                escape(review.final_verdict_summary, quote=True),
                "",
                "🔗 <b>Mağaza Puanları ve Linkler</b>",
            ]
        )

        if epic_url:
            lines.append(
                f"• <b>Epic Games:</b> {escape(review.epic_score, quote=True)} — "
                f'<a href="{escape(epic_url, quote=True)}">'
                f"{escape(title, quote=True)} (Epic Store)</a>"
            )
        else:
            lines.append(f"• <b>Epic Games:</b> {escape(review.epic_score, quote=True)}")

        if steam_url:
            lines.append(
                f"• <b>Steam:</b> {escape(review.steam_score, quote=True)} — "
                f'<a href="{escape(steam_url, quote=True)}">'
                f"{escape(title, quote=True)} (Steam)</a>"
            )
        else:
            lines.append(f"• <b>Steam:</b> {escape(review.steam_score, quote=True)}")

        if idx == total:
            lines.extend(_build_upcoming_html_lines(report.upcoming_games))

        messages.extend(_split_html_lines(lines))

    return messages


def build_telegram_error_message(error: Exception | str) -> str:
    return (
        "⚠️ <b>Epic Games Haftalık Ücretsiz Oyun Kontrolü Başarısız</b>\n\n"
        f"<b>Hata Nedeni:</b> {escape(_format_error(error), quote=True)}"
    )


def _extract_telegram_error_description(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    description = payload.get("description")
    return description.strip() if isinstance(description, str) else ""


async def _post_telegram_html_message(text: str) -> bool:
    token = _env("TELEGRAM_BOT_TOKEN")
    chat_id = _env("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        logger.debug("Telegram notification is not configured; skipping delivery")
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
    except httpx.HTTPStatusError as err:
        description = _extract_telegram_error_description(err.response)
        if description:
            logger.warning(
                "Telegram notification failed | status={} | description={}",
                err.response.status_code,
                description,
            )
        else:
            logger.warning("Telegram notification failed | status={}", err.response.status_code)
        return False
    except httpx.HTTPError as err:
        logger.warning("Telegram notification failed | error_type={}", type(err).__name__)
        return False
    except Exception as err:
        logger.warning(
            "Telegram notification failed before delivery | error_type={}", type(err).__name__
        )
        return False

    return True


async def send_weekly_review_to_telegram(report: WeeklyFreeGamesReport) -> None:
    if not telegram_notifications_enabled():
        logger.debug("Telegram notification is not configured; skipping delivery")
        return

    messages = build_telegram_weekly_review_messages(report)
    sent_count = 0
    for index, text in enumerate(messages):
        if index > 0:
            await asyncio.sleep(0.5)
        if await _post_telegram_html_message(text):
            sent_count += 1

    if sent_count == len(messages):
        logger.success("Telegram haftalık oyun değerlendirmesi gönderildi ({} mesaj)", sent_count)
    elif sent_count > 0:
        logger.warning(
            "Telegram haftalık oyun değerlendirmesi kısmen gönderildi ({}/{})",
            sent_count,
            len(messages),
        )


async def send_error_to_telegram(error: Exception | str) -> None:
    if not telegram_notifications_enabled():
        logger.debug("Telegram notification is not configured; skipping error alert")
        return

    if await _post_telegram_html_message(build_telegram_error_message(error)):
        logger.info("Telegram hata bildirimi gönderildi")
