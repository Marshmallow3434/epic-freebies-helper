# -*- coding: utf-8 -*-
"""Epic Games haftalık ücretsiz ve yaklaşan oyunlarını HTTP üzerinden çeker."""

from __future__ import annotations

import json
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any

import httpx
from loguru import logger

from models import PromotionGame
from settings import RUNTIME_DIR

URL_PROMOTIONS = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
URL_PRODUCT_PAGE_TR = "https://store.epicgames.com/tr/p/"
URL_PRODUCT_BUNDLES_TR = "https://store.epicgames.com/tr/bundles/"
URL_FREE_GAMES_TR = "https://store.epicgames.com/tr/free-games"


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    normalized = value.strip()
    if not normalized:
        return None
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _find_active_free_offer(element: dict[str, Any], now_utc: datetime) -> dict[str, Any] | None:
    promotions = element.get("promotions")
    if not isinstance(promotions, dict):
        return None

    offer_groups = promotions.get("promotionalOffers") or []
    if not isinstance(offer_groups, list):
        return None

    total_price = (element.get("price") or {}).get("totalPrice") or {}
    discount_price = total_price.get("discountPrice")

    for group in offer_groups:
        if not isinstance(group, dict):
            continue
        offers = group.get("promotionalOffers") or []
        if not isinstance(offers, list):
            continue
        for offer in offers:
            if not isinstance(offer, dict):
                continue
            discount_setting = offer.get("discountSetting") or {}
            if discount_setting.get("discountPercentage") != 0:
                continue

            start_dt = _parse_iso_datetime(offer.get("startDate"))
            end_dt = _parse_iso_datetime(offer.get("endDate"))
            if start_dt is not None and end_dt is not None:
                if start_dt <= now_utc < end_dt:
                    return offer
            elif discount_price == 0:
                return offer

    return None


def _find_upcoming_free_offer(element: dict[str, Any], now_utc: datetime) -> dict[str, Any] | None:
    promotions = element.get("promotions")
    if not isinstance(promotions, dict):
        return None

    offer_groups = promotions.get("upcomingPromotionalOffers") or []
    if not isinstance(offer_groups, list):
        return None

    for group in offer_groups:
        if not isinstance(group, dict):
            continue
        offers = group.get("promotionalOffers") or []
        if not isinstance(offers, list):
            continue
        for offer in offers:
            if not isinstance(offer, dict):
                continue
            discount_setting = offer.get("discountSetting") or {}
            if discount_setting.get("discountPercentage") != 0:
                continue

            start_dt = _parse_iso_datetime(offer.get("startDate"))
            if start_dt is None or start_dt >= now_utc:
                return offer

    return None


def _clean_slug(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    slug = raw.strip().strip("/")
    if not slug or slug == "[]":
        return ""
    if slug.endswith("/home"):
        slug = slug[: -len("/home")].strip("/")
    if not slug or slug == "[]":
        return ""
    return slug


def _extract_slug_from_mappings(mappings: object) -> str:
    if not isinstance(mappings, list):
        return ""

    for mapping in mappings:
        if not isinstance(mapping, dict):
            continue
        if mapping.get("pageType") == "productHome":
            slug = _clean_slug(mapping.get("pageSlug"))
            if slug:
                return slug

    for mapping in mappings:
        if not isinstance(mapping, dict):
            continue
        slug = _clean_slug(mapping.get("pageSlug"))
        if slug:
            return slug

    return ""


def _has_revealed_slug(element: dict[str, Any]) -> bool:
    if _extract_slug_from_mappings(element.get("offerMappings")):
        return True
    catalog_ns = element.get("catalogNs") or {}
    if _extract_slug_from_mappings(catalog_ns.get("mappings")):
        return True
    if _clean_slug(element.get("productSlug")):
        return True
    for attr in element.get("customAttributes") or []:
        if isinstance(attr, dict) and attr.get("key") == "com.epicgames.app.productSlug":
            if _clean_slug(attr.get("value")):
                return True
    return False


def _is_mystery_game(element: dict[str, Any]) -> bool:
    title_lower = str(element.get("title") or "").casefold()
    if "mystery game" in title_lower or "gizemli oyun" in title_lower:
        return True
    url_slug_lower = str(element.get("urlSlug") or "").casefold()
    return "mystery" in url_slug_lower and not _has_revealed_slug(element)


def _is_bundle_element(element: dict[str, Any]) -> bool:
    if element.get("offerType") == "BUNDLE":
        return True

    for cat in element.get("categories") or []:
        if isinstance(cat, dict) and "bundle" in str(cat.get("path", "")).lower():
            return True

    title = str(element.get("title") or "")
    if "Collection" in title:
        return True

    for mapping_source in (
        element.get("offerMappings"),
        (element.get("catalogNs") or {}).get("mappings"),
    ):
        if isinstance(mapping_source, list):
            for mapping in mapping_source:
                if isinstance(mapping, dict) and mapping.get("pageType") == "bundle":
                    return True

    return False


def _build_epic_store_url(element: dict[str, Any]) -> str:
    base_url = URL_PRODUCT_BUNDLES_TR if _is_bundle_element(element) else URL_PRODUCT_PAGE_TR

    slug = _extract_slug_from_mappings(element.get("offerMappings"))
    if not slug:
        catalog_ns = element.get("catalogNs") or {}
        slug = _extract_slug_from_mappings(catalog_ns.get("mappings"))
    if not slug:
        slug = _clean_slug(element.get("productSlug"))
    if not slug:
        for attr in element.get("customAttributes") or []:
            if isinstance(attr, dict) and attr.get("key") == "com.epicgames.app.productSlug":
                slug = _clean_slug(attr.get("value"))
                if slug:
                    break
    if not slug:
        slug = _clean_slug(element.get("urlSlug"))

    if not slug:
        return URL_FREE_GAMES_TR
    return f"{base_url.rstrip('/')}/{slug}"


def _extract_original_price(element: dict[str, Any]) -> str:
    total_price = (element.get("price") or {}).get("totalPrice") or {}
    raw_numeric = total_price.get("originalPrice")
    fmt_price = total_price.get("fmtPrice") or {}
    formatted = str(fmt_price.get("originalPrice") or "").strip()
    if not formatted or formatted == "0":
        return ""
    if isinstance(raw_numeric, (int, float)) and raw_numeric <= 0:
        return ""
    return formatted


def is_daily_holiday_drop(game: PromotionGame) -> bool:
    start_dt = _parse_iso_datetime(game.start_date)
    end_dt = _parse_iso_datetime(game.end_date)
    if start_dt is None or end_dt is None:
        return False
    duration_seconds = (end_dt - start_dt).total_seconds()
    return 0 < duration_seconds <= 36 * 3600


def is_newly_started_today(
    game: PromotionGame, now_utc: datetime | None = None, max_age_hours: float = 20.0
) -> bool:
    start_dt = _parse_iso_datetime(game.start_date)
    if start_dt is None:
        return True
    current = now_utc or datetime.now(timezone.utc)
    age_seconds = (current - start_dt).total_seconds()
    return -300 <= age_seconds <= max_age_hours * 3600


def _build_promotion_game(element: dict[str, Any], offer: dict[str, Any]) -> PromotionGame:
    is_mystery = _is_mystery_game(element)
    game_url = URL_FREE_GAMES_TR if is_mystery else _build_epic_store_url(element)
    return PromotionGame(
        title=str(element.get("title") or "Bilinmeyen Oyun").strip(),
        id=str(element.get("id") or ""),
        namespace=str(element.get("namespace") or ""),
        description=str(element.get("description") or "").strip(),
        offerType=str(element.get("offerType") or "").strip(),
        url=game_url,
        start_date=str(offer.get("startDate") or "").strip(),
        end_date=str(offer.get("endDate") or "").strip(),
        original_price=_extract_original_price(element),
        is_mystery=is_mystery,
    )


def fetch_free_games_catalog() -> tuple[list[PromotionGame], list[PromotionGame]]:
    """Epic Games Store Türkiye aktif ve yaklaşan ücretsiz oyunlarını döndürür."""
    params = {"locale": "tr", "country": "TR", "allowCountries": "TR"}
    headers = {"User-Agent": "Mozilla/5.0"}

    resp = httpx.get(
        URL_PROMOTIONS,
        params=params,
        headers=headers,
        timeout=httpx.Timeout(30.0, connect=10.0),
        follow_redirects=True,
    )
    resp.raise_for_status()
    data = resp.json()

    with suppress(Exception):
        cache_path = RUNTIME_DIR.joinpath("promotions.json")
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    elements = (((data.get("data") or {}).get("Catalog") or {}).get("searchStore") or {}).get(
        "elements"
    )
    if not isinstance(elements, list):
        raise RuntimeError("Epic freeGamesPromotions response did not include catalog elements")

    now_utc = datetime.now(timezone.utc)
    active_games: list[PromotionGame] = []
    upcoming_games: list[PromotionGame] = []
    active_keys: set[str] = set()
    upcoming_keys: set[str] = set()

    for element in elements:
        if not isinstance(element, dict):
            continue

        active_offer = _find_active_free_offer(element, now_utc)
        if active_offer is not None:
            promo = _build_promotion_game(element, active_offer)
            dedup_key = promo.id or promo.url or promo.namespace
            if dedup_key not in active_keys:
                active_keys.add(dedup_key)
                active_games.append(promo)
                logger.info("Aktif ücretsiz oyun bulundu: {} -> {}", promo.title, promo.url)
            continue

        upcoming_offer = _find_upcoming_free_offer(element, now_utc)
        if upcoming_offer is not None:
            promo = _build_promotion_game(element, upcoming_offer)
            dedup_key = promo.id or promo.url or promo.namespace
            if dedup_key not in active_keys and dedup_key not in upcoming_keys:
                upcoming_keys.add(dedup_key)
                upcoming_games.append(promo)
                logger.info(
                    "Yaklaşan ücretsiz oyun bulundu: {} (mystery={}) -> {}",
                    promo.title,
                    promo.is_mystery,
                    promo.start_date or "tarih yok",
                )

    upcoming_games.sort(key=lambda g: g.start_date or "9999")
    return active_games, upcoming_games


def fetch_current_free_games() -> list[PromotionGame]:
    """Epic Games Store Türkiye haftalık aktif ücretsiz oyunlarını getirir."""
    active_games, _ = fetch_free_games_catalog()
    return active_games
