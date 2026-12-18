# -*- coding: utf-8 -*-
"""
Epic Games Haftalık Ücretsiz Oyun Bildirim ve Gemini AI İnceleme Modülü

Tarayıcı otomasyonu veya satın alma işlemi yapmadan aktif haftalık ücretsiz
oyunları bulur, Gemini AI + Google Arama ile oyunu değerlendirir ve sonucu
Telegram ile çalışma raporlarına iletir.
"""

from __future__ import annotations

import asyncio
import signal
from datetime import datetime

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from loguru import logger
from pytz import timezone

from models import WeeklyFreeGamesReport
from services.epic_promotions_service import fetch_current_free_games
from services.game_review_service import (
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


def _save_runtime_reports(report: WeeklyFreeGamesReport) -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    markdown_path = RUNTIME_DIR.joinpath("weekly_review_report.md")
    json_path = RUNTIME_DIR.joinpath("weekly_review_report.json")

    markdown_text = build_markdown_report(report)
    markdown_path.write_text(markdown_text, encoding="utf-8")
    json_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    logger.debug("Haftalık rapor dosyaları kaydedildi: {} | {}", markdown_path, json_path)


@logger.catch(reraise=True)
async def run_weekly_free_games_review() -> WeeklyFreeGamesReport:
    """Aktif Epic ücretsiz oyunlarını çeker, Gemini AI ile inceler ve raporlar."""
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

    resolved_model = resolve_gemini_model(settings.GEMINI_MODEL)
    logger.info(
        "Çalışma özeti | mod=report_only | gemini_model={} | base_url={} | telegram={}",
        resolved_model,
        settings.GEMINI_BASE_URL or "official",
        "enabled" if telegram_notifications_enabled() else "disabled",
    )

    try:
        games = await asyncio.to_thread(fetch_current_free_games)
        logger.info("Aktif ücretsiz oyun sayısı: {}", len(games))

        report = await review_weekly_free_games(
            games, api_key=api_key, model=resolved_model, base_url=settings.GEMINI_BASE_URL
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


async def deploy() -> None:
    """Raporlama akışını hemen çalıştırır ve isteğe bağlı haftalık zamanlayıcıyı başlatır."""
    await run_weekly_free_games_review()

    if not settings.ENABLE_APSCHEDULER:
        logger.debug("Zamanlayıcı devre dışı; çalışma tamamlandı")
        return

    scheduler = AsyncIOScheduler()
    scheduler.add_job(
        run_weekly_free_games_review,
        trigger=CronTrigger(day_of_week="thu", hour="19", minute="20", timezone="Europe/Istanbul"),
        id="weekly_epic_free_games_review_task",
        name="weekly_epic_free_games_review_task",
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
    logger.debug("Epic haftalık AI inceleme zamanlayıcısı başlatıldı")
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
