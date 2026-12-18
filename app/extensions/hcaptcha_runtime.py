# -*- coding: utf-8 -*-
import asyncio

from hcaptcha_challenger.agent import AgentV
from hcaptcha_challenger.models import ChallengeSignal
from loguru import logger

from settings import settings


def is_manual_captcha_mode() -> bool:
    return (getattr(settings, "CAPTCHA_SOLVER", "llm") or "llm").strip().lower() == "manual"


async def wait_for_challenge_signal(
    agent: AgentV, *, context: str, timeout_seconds: float
) -> ChallengeSignal:
    if is_manual_captcha_mode():
        from services.manual_captcha_service import solve_captcha_manually_via_telegram

        signal = await solve_captcha_manually_via_telegram(
            agent.page,
            context=context,
            timeout_seconds=settings.MANUAL_CAPTCHA_TIMEOUT_SECONDS,
        )
        logger.info("Manual hCaptcha result | context={} | signal={}", context, signal.value)
        return signal

    try:
        signal = await asyncio.wait_for(agent.wait_for_challenge(), timeout=timeout_seconds)
    except Exception as err:
        logger.warning(
            "hCaptcha challenge wait failed | context={} | timeout={}s | err={!r}",
            context,
            timeout_seconds,
            err,
        )
        raise

    logger.info("hCaptcha challenge result | context={} | signal={}", context, signal.value)
    return signal
