# -*- coding: utf-8 -*-
"""
Epic Games Haftalık Ücretsiz Oyun Bildirim ve Gemini AI İnceleme Modülü

Tarayıcı otomasyonu veya satın alma işlemi yapmadan aktif ve yaklaşan ücretsiz
oyunları bulur, Gemini AI ile değerlendirir ve sonucu Telegram ile çalışma
raporlarına iletir.
"""

from __future__ import annotations

import asyncio
import os
import signal
from datetime import datetime, timezone as dt_timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from loguru import logger
from pytz import timezone

from models import PromotionGame, WeeklyFreeGamesReport
from services.epic_promotions_service import fetch_free_games_catalog, is_newly_started_today
from services.game_review_service import (
    _build_upcoming_markdown_lines,
    build_markdown_report,
    resolve_gemini_model,
    resolve_score_tier,
    review_weekly_free_games,
)
from services.telegram_notification_service import (
    send_error_to_telegram,
    send_weekly_review_to_telegram,
    telegram_notifications_enabled,
)
from settings import LOG_DIR, RUNTIME_DIR, settings
from utils import init_log

init_log(
    runtime=LOG_DIR.joinpath("runtime.log"),
    error=LOG_DIR.joinpath("error.log"),
    serialize=LOG_DIR.joinpath("serialize.log"),
)

TIMEZONE = timezone("Europe/Istanbul")
_TRUTHY = {"1", "true", "yes", "on"}


def _resolve_only_new_today(only_new_today: bool | None) -> bool:
    if only_new_today is not None:
        return only_new_today
    return os.getenv("ONLY_NEW_TODAY", "").strip().lower() in _TRUTHY


def _save_runtime_reports(report: WeeklyFreeGamesReport, markdown_override: str = "") -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    markdown_path = RUNTIME_DIR.joinpath("weekly_review_report.md")
    json_path = RUNTIME_DIR.joinpath("weekly_review_report.json")

    markdown_text = markdown_override or build_markdown_report(report)
    markdown_path.write_text(markdown_text, encoding="utf-8")
    json_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    logger.debug("Haftalık rapor dosyaları kaydedildi: {} | {}", markdown_path, json_path)


def _build_skipped_daily_markdown(upcoming_games: list[PromotionGame]) -> str:
    lines = [
        "## 🎄 Epic Games Günlük Kontrol",
        "",
        "Bugün yeni açıklanan ücretsiz oyun yok (mevcut ücretsiz oyun daha önce başladı); tekrar bildirim gönderilmedi.",
    ]
    lines.extend(_build_upcoming_markdown_lines(upcoming_games))
    return "\n".join(lines).strip() + "\n"


@logger.catch(reraise=True)
async def run_weekly_free_games_review(
    *, only_new_today: bool | None = None
) -> WeeklyFreeGamesReport:
    """Aktif ve yaklaşan Epic ücretsiz oyunlarını çeker, Gemini AI ile inceler ve raporlar."""
    api_key = settings.resolved_gemini_api_key
    if not api_key:
        config_error = (
            "Invalid Gemini configuration: GEMINI_API_KEY is empty. "
            "Add GEMINI_API_KEY under GitHub Actions Secrets or in your local .env file."
        )
        logger.error(config_error)
        if telegram_notifications_enabled():
            await send_error_to_telegram(config_error)
        raise RuntimeError(config_error)

    filter_new_only = _resolve_only_new_today(only_new_today)
    resolved_model = resolve_gemini_model(settings.GEMINI_MODEL)
    logger.info(
        "Çalışma özeti | mod=report_only | only_new_today={} | gemini_model={} | base_url={} | telegram={}",
        filter_new_only,
        resolved_model,
        settings.GEMINI_BASE_URL or "official",
        "enabled" if telegram_notifications_enabled() else "disabled",
    )

    try:
        active_games, upcoming_games = await asyncio.to_thread(fetch_free_games_catalog)
        logger.info(
            "Aktif ücretsiz oyun sayısı: {} | Yaklaşan oyun sayısı: {}",
            len(active_games),
            len(upcoming_games),
        )

        if filter_new_only:
            active_games = [game for game in active_games if is_newly_started_today(game)]
            if not active_games:
                logger.info(
                    "Bugün yeni açıklanan ücretsiz oyun yok (mevcut ücretsiz oyun daha önce başladı); tekrar bildirim atlandı."
                )
                skipped_report = WeeklyFreeGamesReport(
                    generated_at=datetime.now(dt_timezone.utc).isoformat(),
                    items=[],
                    upcoming_games=upcoming_games,
                )
                _save_runtime_reports(
                    skipped_report, markdown_override=_build_skipped_daily_markdown(upcoming_games)
                )
                return skipped_report

        report = await review_weekly_free_games(
            active_games,
            upcoming_games=upcoming_games,
            api_key=api_key,
            model=resolved_model,
            base_url=settings.GEMINI_BASE_URL,
        )
    except Exception as err:
        logger.error("Haftalık ücretsiz oyun incelemesi başarısız: {}", err)
        if telegram_notifications_enabled():
            await send_error_to_telegram(err)
        raise

    _save_runtime_reports(report)

    for entry in report.items:
        if entry.review is None:
            logger.warning("İnceleme üretilemedi: {} | hata={}", entry.game.title, entry.error)
            continue
        tier_label, _ = resolve_score_tier(entry.review.score)
        logger.info(
            "Özet | {} | {}/100 ({}) | {} | Nihai karar: {}",
            entry.game.title,
            entry.review.score,
            tier_label,
            entry.review.game_category,
            entry.review.final_verdict_title,
        )

    if telegram_notifications_enabled():
        await send_weekly_review_to_telegram(report)
    else:
        logger.debug("Telegram bildirimi yapılandırılmamış; mesaj gönderimi atlandı")

    if report.items and all(entry.review is None for entry in report.items):
        errors = "; ".join(f"{entry.game.title}: {entry.error}" for entry in report.items)
        raise RuntimeError(f"Gemini AI failed to review any weekly free game: {errors}")

    return report


async def _run_holiday_daily_review() -> None:
    if datetime.now(TIMEZONE).weekday() == 3:
        return
    await run_weekly_free_games_review(only_new_today=True)


async def deploy() -> None:
    """Raporlama akışını hemen çalıştırır ve isteğe bağlı zamanlayıcıyı başlatır."""
    await run_weekly_free_games_review()

    if not settings.ENABLE_APSCHEDULER:
        logger.debug("Zamanlayıcı devre dışı; çalışma tamamlandı")
        return

    scheduler = AsyncIOScheduler()
    scheduler.add_job(
        run_weekly_free_games_review,
        trigger=CronTrigger(day_of_week="thu", hour="19", minute="5", timezone="Europe/Istanbul"),
        id="weekly_epic_free_games_review_task",
        name="weekly_epic_free_games_review_task",
        kwargs={"only_new_today": False},
        replace_existing=False,
        max_instances=1,
    )
    scheduler.add_job(
        _run_holiday_daily_review,
        trigger=CronTrigger(
            month="12", day="15-31", hour="19", minute="5", timezone="Europe/Istanbul"
        ),
        id="holiday_december_free_games_review_task",
        name="holiday_december_free_games_review_task",
        replace_existing=False,
        max_instances=1,
    )
    scheduler.add_job(
        _run_holiday_daily_review,
        trigger=CronTrigger(
            month="1", day="1-7", hour="19", minute="5", timezone="Europe/Istanbul"
        ),
        id="holiday_january_free_games_review_task",
        name="holiday_january_free_games_review_task",
        replace_existing=False,
        max_instances=1,
    )

    shutdown_event = asyncio.Event()

    def signal_handler(signum, frame):
        logger.debug(f"Received signal {signal.Signals(signum).name}, initiating graceful shutdown")
        shutdown_event.set()

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    scheduler.start()
    logger.debug("Epic haftalık ve yılbaşı AI inceleme zamanlayıcısı başlatıldı")
    logger.debug(f"Current time: {datetime.now(TIMEZONE).strftime('%Y-%m-%d %H:%M:%S %Z')}")

    for job in scheduler.get_jobs():
        if next_run := job.next_run_time:
            logger.debug(
                f"Next execution scheduled: {next_run.strftime('%Y-%m-%d %H:%M:%S %Z')} (job_id: {job.id})"
            )

    try:
        await shutdown_event.wait()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        scheduler.shutdown(wait=True)
        logger.success("Scheduler stopped gracefully")


if __name__ == "__main__":
    asyncio.run(deploy())
