# -*- coding: utf-8 -*-
"""Haftalık Epic ücretsiz oyunları için canlı Steam bağlamı + Gemini AI inceleme servisi."""

from __future__ import annotations

import asyncio
import html
import os
import re
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from google import genai
from loguru import logger

from models import GameReview, GameReviewEntry, PromotionGame, WeeklyFreeGamesReport
from utils import redact_sensitive_text

DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"
FREE_TIER_FALLBACK_MODELS = ("gemini-4-hydrogen", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite")
DEPRECATED_MODEL_PREFIXES = ("gemini-2.5-", "gemini-2.0-", "gemini-1.5-")
DEPRECATED_MODEL_EXACT = frozenset({"gemini-4-argon"})

_TRUTHY = {"1", "true", "yes", "on"}

STEAM_STORE_SEARCH_URL = "https://store.steampowered.com/api/storesearch/"
STEAM_APP_DETAILS_URL = "https://store.steampowered.com/api/appdetails"
STEAM_STORE_PAGE_URL = "https://store.steampowered.com/app/{appid}/?l=turkish"
STEAM_CURRENT_PLAYERS_URL = (
    "https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/"
)
STEAMSPY_APP_DETAILS_URL = "https://steamspy.com/api.php"
STEAM_SKIP_EXTRA_MARKERS = (
    "soundtrack",
    "original score",
    "ost",
    "artbook",
    "art book",
    "demo",
    "dlc",
    "season pass",
    "expansion pass",
    "supporter pack",
    "upgrade pack",
)

SYSTEM_INSTRUCTION = """Sen deneyimli, objektif ve eleştirel düşünen bir PC oyun editörüsün.
Görevin, Epic Games Store'da haftanın ücretsiz oyunu için verilen doğrulanmış Epic/Steam mağaza verileri ile kendi güvenilir oyun bilgilerini birleştirip oyunu dürüstçe değerlendirmektir.

KESİN KURALLAR:
1. Oyun bedava veriliyor diye puanı asla şişirme! Oyunu sanki parayla satın alacakmış gibi objektif değerlendir.
2. Özellikle şu kritik soruyu aklında tutarak yanıtla:
   "Bu oyunu bugün ücretli olarak satın alacak olsaydım, gerçekten satın alır mıydım?"
3. Aşağıdaki 10 detayı mutlaka doldur:
   - Oyun türü (Açık dünya, FPS, TPS, RPG, strateji, simülasyon, hayatta kalma vb.)
   - Oynanış (Oyuncu oyunda gerçekte ne yapıyor? Sürekli aynı görevleri mi tekrarlıyor?)
   - Grafikler (Günümüz standartlarına göre nasıl?)
   - Hikâye (Hikâyeli mi, hikâye güçlü mü?)
   - Oyun süresi (Ana hikâye ve yan/tüm içerikler ayrı ayrı kaç saat?)
   - Zorluk (Kolay, orta, zor veya sinir bozucu derecede zor mu?)
   - Oyuncu yorumları (Olumlu yönler ve özellikle olumsuz yorumların ortak şikâyetleri neler?)
   - Teknik sorunlar (Çökme, optimizasyon ve kontrol sorunları var mı?)
   - Çevrimiçi durum (Çok oyunculuysa aktif oyuncusu var mı? Tek oyunculuysa bunu açıkça belirt.)
   - Ek maliyetler (DLC, mikro ödeme veya oyunun tamamlanması için ek satın alma gerekiyor mu?)
4. Ek olarak şunları mutlaka belirle:
   - Türkçe dil desteği: Yalnızca "Var", "Yok" veya "Kısmi" değerlerinden biri.
   - En büyük dezavantajı.
   - İki ayrı karar: Kütüphaneye eklemeye değer mi (true/false + kısa gerekçe) ve gerçekten oynanmaya değer mi (true/false + kısa gerekçe).
   - Epic Games Store oyuncu puanı (ör. "4.6 / 5" — güvenilir şekilde doğrulanamıyorsa "Doğrulanamadı" yaz) ve Steam inceleme özeti/puanı (promptta verilen Steam bilgisini koru; Steam'de yoksa "Steam'de bulunmuyor") ile doğrulanmış Steam mağaza linki (Steam'de yoksa "").
   - ASLA sahte URL veya uydurma puan yazma. Doğrulanamayan bilgi için dürüstçe "Doğrulanamadı" belirt.
5. Puanlama skalası (score 0-100 arası):
   - 80–100: Kesinlikle değerlendir (Oynanmaya değer. Kütüphaneye ekle ve oynama listene al.)
   - 65–79: Alınabilir (İyi bir oyun. Ancak öncelikli oynanacaklar arasında olmayabilir.)
   - 50–64: İsteğe bağlı (Türünü seviyorsan değerlendir.)
   - 0–49: Geç (Zaman ayırmaya değecek yeterli özellik taşımıyor.)
6. game_category alanı şu 5 seçenekten BİREBİR biri olmalıdır:
   - "Gerçekten kaliteli oyun."
   - "Ortalama ama eğlenceli oyun."
   - "Çok niş bir kitleye hitap eden oyun."
   - "Düşük kaliteli, basit ve tekrar eden oyun."
   - "Eski, artık oynanış açısından eskimiş oyun."
7. Tüm metin alanlarını doğal, akıcı ve net Türkçe ile yaz. Her alan 1–2 özlü cümle olsun; gereksiz laf kalabalığı yapma.
"""


@dataclass(frozen=True)
class SteamContext:
    appid: int
    name: str
    steam_url: str
    supported_languages: str = ""
    metacritic_score: int | None = None
    release_date: str = ""
    genres: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    dlc_count: int | None = None
    developers: tuple[str, ...] = ()
    publishers: tuple[str, ...] = ()
    short_description: str = ""
    review_summary_tr: str = ""
    positive_reviews: int | None = None
    negative_reviews: int | None = None
    average_playtime_hours: float | None = None
    median_playtime_hours: float | None = None
    current_players: int | None = None

    @property
    def formatted_steam_score(self) -> str:
        if (
            self.positive_reviews is not None
            and self.negative_reviews is not None
            and (self.positive_reviews + self.negative_reviews) > 0
        ):
            total = self.positive_reviews + self.negative_reviews
            pct = round(self.positive_reviews * 100 / total)
            total_fmt = f"{total:,}".replace(",", ".")
            if self.review_summary_tr:
                return f"{self.review_summary_tr} (%{pct}, ~{total_fmt} inceleme)"
            return f"%{pct} olumlu (~{total_fmt} inceleme)"
        if self.review_summary_tr:
            return self.review_summary_tr
        return ""


def _is_google_search_enabled() -> bool:
    raw = os.getenv("GEMINI_ENABLE_GOOGLE_SEARCH", "").strip().lower()
    return raw in _TRUTHY


def resolve_gemini_model(configured_model: str | None) -> str:
    candidate = (configured_model or "").strip()
    if not candidate:
        return DEFAULT_GEMINI_MODEL

    lowered = candidate.lower()
    if lowered in DEPRECATED_MODEL_EXACT or lowered.startswith(DEPRECATED_MODEL_PREFIXES):
        logger.warning(
            "Deprecated Gemini model '{}' configured; substituting '{}'",
            candidate,
            DEFAULT_GEMINI_MODEL,
        )
        return DEFAULT_GEMINI_MODEL
    return candidate


def _build_model_candidates(configured_model: str | None) -> list[str]:
    primary = resolve_gemini_model(configured_model)
    candidates: list[str] = []
    for model_name in (primary, *FREE_TIER_FALLBACK_MODELS):
        if model_name and model_name not in candidates:
            candidates.append(model_name)
    return candidates


def resolve_score_tier(score: int) -> tuple[str, str]:
    if score >= 80:
        return ("Kesinlikle değerlendir", "Oynanmaya değer. Kütüphaneye ekle ve oynama listene al.")
    if score >= 65:
        return ("Alınabilir", "İyi bir oyun. Ancak öncelikli oynanacaklar arasında olmayabilir.")
    if score >= 50:
        return ("İsteğe bağlı", "Türünü seviyorsan değerlendir.")
    return ("Geç", "Zaman ayırmaya değecek yeterli özellik taşımıyor.")


def format_istanbul_datetime(iso_str: str) -> str:
    cleaned = (iso_str or "").strip()
    if not cleaned:
        return ""
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    istanbul_dt = dt.astimezone(ZoneInfo("Europe/Istanbul"))
    return istanbul_dt.strftime("%d.%m.%Y %H:%M TSİ")


def _normalize_title(title: str) -> str:
    cleaned = (title or "").replace("™", " ").replace("®", " ").replace("©", " ")
    cleaned = re.sub(r"[^\w\s]", " ", cleaned, flags=re.UNICODE)
    return " ".join(cleaned.casefold().split())


def _is_skipped_extra_item(item_name: str, epic_title: str) -> bool:
    item_lower = item_name.casefold()
    epic_lower = epic_title.casefold()
    return any(
        marker in item_lower and marker not in epic_lower for marker in STEAM_SKIP_EXTRA_MARKERS
    )


def _strip_html(raw_html: str) -> str:
    text = re.sub(r"<br\s*/?>", ", ", raw_html, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    return " ".join(html.unescape(text).split())


def _fetch_steam_review_summary_tr(client: httpx.Client, appid: int) -> str:
    try:
        resp = client.get(
            STEAM_STORE_PAGE_URL.format(appid=appid), timeout=httpx.Timeout(6.0, connect=4.0)
        )
        resp.raise_for_status()
        match = re.search(r"game_review_summary[^>]*>([^<]+)<", resp.text)
        if match:
            return html.unescape(match.group(1)).strip()
    except Exception:
        return ""
    return ""


def _fetch_steam_current_players(client: httpx.Client, appid: int) -> int | None:
    try:
        resp = client.get(
            STEAM_CURRENT_PLAYERS_URL,
            params={"appid": str(appid)},
            timeout=httpx.Timeout(5.0, connect=4.0),
        )
        resp.raise_for_status()
        payload = resp.json()
        response_data = payload.get("response") or {}
        if response_data.get("result") == 1 and isinstance(response_data.get("player_count"), int):
            return int(response_data["player_count"])
    except Exception:
        return None
    return None


def _fetch_steamspy_details(
    client: httpx.Client, appid: int
) -> tuple[int | None, int | None, float | None, float | None]:
    try:
        resp = client.get(
            STEAMSPY_APP_DETAILS_URL,
            params={"request": "appdetails", "appid": str(appid)},
            timeout=httpx.Timeout(6.0, connect=4.0),
        )
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict):
            return None, None, None, None
        pos = payload.get("positive")
        neg = payload.get("negative")
        avg_min = payload.get("average_forever")
        med_min = payload.get("median_forever")
        pos_val = int(pos) if isinstance(pos, int) and pos >= 0 else None
        neg_val = int(neg) if isinstance(neg, int) and neg >= 0 else None
        avg_hours = (
            round(avg_min / 60.0, 1) if isinstance(avg_min, (int, float)) and avg_min > 0 else None
        )
        med_hours = (
            round(med_min / 60.0, 1) if isinstance(med_min, (int, float)) and med_min > 0 else None
        )
        return pos_val, neg_val, avg_hours, med_hours
    except Exception:
        return None, None, None, None


def _fetch_steam_context(title: str) -> SteamContext | None:
    cleaned_title = (title or "").strip()
    if not cleaned_title:
        return None

    target_norm = _normalize_title(cleaned_title)
    if not target_norm:
        return None

    try:
        with httpx.Client(
            timeout=httpx.Timeout(10.0, connect=5.0),
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0"},
        ) as client:
            search_resp = client.get(
                STEAM_STORE_SEARCH_URL, params={"term": cleaned_title, "l": "turkish", "cc": "TR"}
            )
            search_resp.raise_for_status()
            search_data = search_resp.json()
            items = search_data.get("items") or []
            if not isinstance(items, list):
                return None

            matched_item: dict[str, Any] | None = None
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_name = str(item.get("name") or "").strip()
                if not item_name or _is_skipped_extra_item(item_name, cleaned_title):
                    continue
                if _normalize_title(item_name) == target_norm:
                    matched_item = item
                    break

            if matched_item is None or not matched_item.get("id"):
                return None

            appid = int(matched_item["id"])
            steam_url = f"https://store.steampowered.com/app/{appid}/"
            matched_name = str(matched_item.get("name") or cleaned_title).strip()

            supported_languages = ""
            metacritic_score: int | None = None
            release_date = ""
            genres: tuple[str, ...] = ()
            categories: tuple[str, ...] = ()
            dlc_count: int | None = None
            developers: tuple[str, ...] = ()
            publishers: tuple[str, ...] = ()
            short_description = ""
            resolved_name = matched_name

            with suppress(Exception):
                details_resp = client.get(
                    STEAM_APP_DETAILS_URL, params={"appids": str(appid), "l": "turkish", "cc": "TR"}
                )
                details_resp.raise_for_status()
                details_json = details_resp.json()
                app_entry = details_json.get(str(appid)) or {}
                if app_entry.get("success") and isinstance(app_entry.get("data"), dict):
                    data = app_entry["data"]
                    resolved_name = str(data.get("name") or matched_name).strip()
                    supported_languages = _strip_html(str(data.get("supported_languages") or ""))
                    metacritic_raw = (data.get("metacritic") or {}).get("score")
                    metacritic_score = (
                        int(metacritic_raw) if isinstance(metacritic_raw, int) else None
                    )
                    release_date = str((data.get("release_date") or {}).get("date") or "").strip()
                    genres = tuple(
                        str(g.get("description") or "").strip()
                        for g in (data.get("genres") or [])
                        if isinstance(g, dict) and g.get("description")
                    )
                    categories = tuple(
                        str(c.get("description") or "").strip()
                        for c in (data.get("categories") or [])
                        if isinstance(c, dict) and c.get("description")
                    )
                    dlc_list = data.get("dlc")
                    if isinstance(dlc_list, list):
                        dlc_count = len(dlc_list)
                    developers = tuple(
                        str(d).strip() for d in (data.get("developers") or []) if str(d).strip()
                    )
                    publishers = tuple(
                        str(p).strip() for p in (data.get("publishers") or []) if str(p).strip()
                    )
                    short_description = _strip_html(str(data.get("short_description") or ""))

            review_summary_tr = _fetch_steam_review_summary_tr(client, appid)
            current_players = _fetch_steam_current_players(client, appid)
            pos_reviews, neg_reviews, avg_hours, med_hours = _fetch_steamspy_details(client, appid)

            return SteamContext(
                appid=appid,
                name=resolved_name,
                steam_url=steam_url,
                supported_languages=supported_languages,
                metacritic_score=metacritic_score,
                release_date=release_date,
                genres=genres,
                categories=categories,
                dlc_count=dlc_count,
                developers=developers,
                publishers=publishers,
                short_description=short_description,
                review_summary_tr=review_summary_tr,
                positive_reviews=pos_reviews,
                negative_reviews=neg_reviews,
                average_playtime_hours=avg_hours,
                median_playtime_hours=med_hours,
                current_players=current_players,
            )
    except Exception as err:
        logger.debug(
            "Steam context lookup skipped for '{}' | error_type={}",
            cleaned_title,
            type(err).__name__,
        )
        return None


def _extract_http_status(err: Exception) -> int | None:
    for attr in ("status_code", "code"):
        val = getattr(err, attr, None)
        if isinstance(val, int):
            return val
    raw_response = getattr(err, "raw_response", None)
    if raw_response is not None:
        status_code = getattr(raw_response, "status_code", None)
        if isinstance(status_code, int):
            return status_code
    return None


def _is_auth_error(err: Exception) -> bool:
    status = _extract_http_status(err)
    if status in {401, 403}:
        return True
    lowered = str(err).lower()
    return (
        "api_key_invalid" in lowered
        or "api key not valid" in lowered
        or "permission_denied" in lowered
    )


def _format_safe_error(err: Exception, max_chars: int = 800) -> str:
    safe = redact_sensitive_text(f"{type(err).__name__}: {err}")
    if len(safe) > max_chars:
        return safe[: max_chars - 3] + "..."
    return safe


def _extract_interaction_text(interaction: Any) -> str:
    output_text = getattr(interaction, "output_text", None)
    if isinstance(output_text, str) and output_text.strip():
        return output_text.strip()

    chunks: list[str] = []
    for step in getattr(interaction, "steps", None) or []:
        if getattr(step, "type", None) != "model_output":
            continue
        for part in getattr(step, "content", None) or []:
            if getattr(part, "type", None) == "text":
                text = getattr(part, "text", None)
                if isinstance(text, str) and text.strip():
                    chunks.append(text.strip())
    return "\n".join(chunks).strip()


def _strip_json_fences(raw_text: str) -> str:
    stripped = raw_text.strip()
    if stripped.startswith("```"):
        match = re.search(r"```(?:json)?\s*([\s\S]*?)```", stripped)
        if match:
            return match.group(1).strip()
    return stripped


def _normalize_steam_url(raw_url: str, steam_ctx: SteamContext | None) -> str:
    candidate = (raw_url or "").strip()
    if candidate:
        parts = urlsplit(candidate)
        if parts.scheme in {"http", "https"} and parts.netloc.lower() == "store.steampowered.com":
            app_match = re.match(r"^/app/(\d+)", parts.path)
            if app_match:
                return f"https://store.steampowered.com/app/{app_match.group(1)}/"
            return f"https://store.steampowered.com{parts.path}"
    if steam_ctx is not None:
        return steam_ctx.steam_url
    return ""


def _resolve_steam_score(model_score: str, steam_ctx: SteamContext | None) -> str:
    cleaned = (model_score or "").strip()
    if steam_ctx is not None and steam_ctx.formatted_steam_score:
        lowered = cleaned.casefold()
        if not cleaned or lowered in {"doğrulanamadı", "steam'de bulunmuyor", "bilinmiyor"}:
            return steam_ctx.formatted_steam_score
        if "%" not in cleaned and "inceleme" not in lowered:
            return steam_ctx.formatted_steam_score
    return cleaned or (
        steam_ctx.formatted_steam_score
        if steam_ctx and steam_ctx.formatted_steam_score
        else "Doğrulanamadı"
    )


def _build_game_prompt(game: PromotionGame, steam_ctx: SteamContext | None) -> str:
    lines = [
        "Aşağıdaki Epic Games haftalık ücretsiz oyununu değerlendir ve istenen JSON şemasına uygun şekilde incele.",
        "",
        f"Oyun Adı: {game.title}",
        f"Epic Games Store URL: {game.url}",
    ]
    if game.description and game.description.strip().casefold() != game.title.strip().casefold():
        lines.append(f"Epic Açıklaması: {game.description}")
    if game.original_price:
        lines.append(f"Normal Fiyatı (TR): {game.original_price}")
    if formatted_end := format_istanbul_datetime(game.end_date):
        lines.append(f"Ücretsiz Bitiş Tarihi: {formatted_end}")

    if steam_ctx is not None:
        lines.extend(
            [
                "",
                "Doğrulanmış Canlı Steam / SteamSpy Verileri (bunları doğrudan referans al):",
                f"- Steam Adı: {steam_ctx.name}",
                f"- Steam URL: {steam_ctx.steam_url}",
            ]
        )
        if steam_ctx.release_date:
            lines.append(f"- Çıkış Tarihi: {steam_ctx.release_date}")
        if steam_ctx.developers:
            lines.append(f"- Geliştirici: {', '.join(steam_ctx.developers)}")
        if steam_ctx.publishers:
            lines.append(f"- Yayıncı: {', '.join(steam_ctx.publishers)}")
        if steam_ctx.genres:
            lines.append(f"- Steam Türleri: {', '.join(steam_ctx.genres)}")
        if steam_ctx.categories:
            lines.append(f"- Steam Özellikleri: {', '.join(steam_ctx.categories)}")
        if steam_ctx.formatted_steam_score:
            lines.append(f"- Steam İnceleme Puanı: {steam_ctx.formatted_steam_score}")
        if steam_ctx.current_players is not None:
            lines.append(f"- Steam Anlık Aktif Oyuncu: {steam_ctx.current_players}")
        if (
            steam_ctx.average_playtime_hours is not None
            or steam_ctx.median_playtime_hours is not None
        ):
            playtime_bits = []
            if steam_ctx.average_playtime_hours is not None:
                playtime_bits.append(f"ortalama {steam_ctx.average_playtime_hours} saat")
            if steam_ctx.median_playtime_hours is not None:
                playtime_bits.append(f"medyan {steam_ctx.median_playtime_hours} saat")
            lines.append(f"- Steam Oynanış İstatistiği: {', '.join(playtime_bits)}")
        if steam_ctx.dlc_count is not None:
            lines.append(f"- Steam DLC Sayısı: {steam_ctx.dlc_count}")
        if steam_ctx.metacritic_score is not None:
            lines.append(f"- Metacritic Puanı: {steam_ctx.metacritic_score}")
        if steam_ctx.supported_languages:
            lines.append(f"- Desteklenen Diller: {steam_ctx.supported_languages}")
        if steam_ctx.short_description:
            lines.append(f"- Steam Kısa Tanıtım: {steam_ctx.short_description}")

    lines.extend(
        [
            "",
            "Lütfen Epic Games Store oyuncu puanını (5 üzerinden; doğrulanamıyorsa 'Doğrulanamadı'), "
            "Steam kullanıcı inceleme özetini/yüzdesini, ana hikâye ve yan/tüm içerik oyun sürelerini, "
            "olumsuz oyuncu şikâyetlerini, teknik sorunları, Türkçe dil desteğini ve tüm karar alanlarını doldur.",
        ]
    )
    return "\n".join(lines)


def review_game_with_gemini(
    game: PromotionGame, *, api_key: str, model: str | None = None, base_url: str = ""
) -> tuple[GameReview, str]:
    cleaned_key = (api_key or "").strip()
    if not cleaned_key:
        raise RuntimeError("GEMINI_API_KEY is empty; cannot evaluate game with Gemini.")

    candidate_models = _build_model_candidates(model)
    steam_ctx = _fetch_steam_context(game.title)
    user_prompt = _build_game_prompt(game, steam_ctx)
    schema = GameReview.model_json_schema()

    http_options: dict[str, Any] = {
        "retry_options": {"attempts": 2, "initial_delay": 1.0, "max_delay": 4.0}
    }
    cleaned_base_url = (base_url or "").strip().rstrip("/")
    if cleaned_base_url:
        http_options["base_url"] = cleaned_base_url

    client_kwargs: dict[str, Any] = {"api_key": cleaned_key, "http_options": http_options}

    use_google_search = _is_google_search_enabled()
    last_error: Exception | None = None

    with genai.Client(**client_kwargs) as client:
        for model_index, candidate_model in enumerate(candidate_models):
            if model_index > 0:
                logger.warning(
                    "Falling back to Free Tier Gemini model '{}' for '{}'",
                    candidate_model,
                    game.title,
                )

            for attempt in range(1, 3):
                request_kwargs: dict[str, Any] = {
                    "model": candidate_model,
                    "system_instruction": SYSTEM_INSTRUCTION,
                    "input": user_prompt,
                    "response_format": {
                        "type": "text",
                        "mime_type": "application/json",
                        "schema": schema,
                    },
                    "store": False,
                    "timeout": 90.0,
                }
                if use_google_search:
                    request_kwargs["tools"] = [{"type": "google_search"}]

                try:
                    interaction = client.interactions.create(**request_kwargs)
                    raw_text = _extract_interaction_text(interaction)
                    if not raw_text:
                        raise RuntimeError("Gemini returned an empty interaction response")
                    review = GameReview.model_validate_json(_strip_json_fences(raw_text))
                    clamped_score = max(0, min(100, review.score))
                    normalized_review = review.model_copy(
                        update={
                            "score": clamped_score,
                            "epic_url": game.url,
                            "steam_url": _normalize_steam_url(review.steam_url, steam_ctx),
                            "steam_score": _resolve_steam_score(review.steam_score, steam_ctx),
                        }
                    )
                    return normalized_review, candidate_model
                except Exception as err:
                    last_error = err
                    if _is_auth_error(err):
                        raise

                    status = _extract_http_status(err)
                    if use_google_search and status in {400, 429} and attempt == 1:
                        logger.warning(
                            "Gemini returned {} with google_search enabled (Paid Tier feature) for '{}'; "
                            "disabling google_search and retrying once on '{}'",
                            status,
                            game.title,
                            candidate_model,
                        )
                        use_google_search = False
                        continue

                    if status in {429, 404, 503}:
                        logger.warning(
                            "Gemini model '{}' unavailable for '{}' (status={}) | {}",
                            candidate_model,
                            game.title,
                            status,
                            _format_safe_error(err),
                        )
                        break

                    if attempt == 1:
                        logger.warning(
                            "Gemini review attempt 1 failed on '{}' for '{}' | {} | retrying once",
                            candidate_model,
                            game.title,
                            _format_safe_error(err),
                        )
                        continue
                    break

    assert last_error is not None
    raise last_error


async def review_weekly_free_games(
    games: list[PromotionGame],
    *,
    upcoming_games: list[PromotionGame] | None = None,
    api_key: str,
    model: str | None = None,
    base_url: str = "",
) -> WeeklyFreeGamesReport:
    resolved_model = resolve_gemini_model(model)
    entries: list[GameReviewEntry] = []

    for game in games:
        if game.is_mystery:
            logger.info("Gizemli oyun henüz açıklanmamış; AI incelemesi atlandı: {}", game.title)
            entries.append(
                GameReviewEntry(
                    game=game,
                    review=None,
                    error="Oyun henüz Epic tarafından açıklanmadı (Gizemli Oyun).",
                    model_used=resolved_model,
                )
            )
            continue

        logger.info("Gemini AI ile oyun inceleniyor: {} (tercih={})", game.title, resolved_model)
        try:
            review, used_model = await asyncio.to_thread(
                review_game_with_gemini,
                game,
                api_key=api_key,
                model=resolved_model,
                base_url=base_url,
            )
            tier_label, _ = resolve_score_tier(review.score)
            logger.success(
                "Oyun incelemesi tamamlandı: {} | Model={} | Puan={}/100 ({}) | Kategori={}",
                game.title,
                used_model,
                review.score,
                tier_label,
                review.game_category,
            )
            entries.append(GameReviewEntry(game=game, review=review, model_used=used_model))
        except Exception as err:
            if _is_auth_error(err):
                raise
            safe_error = _format_safe_error(err, max_chars=600)
            logger.error("Oyun incelemesi başarısız: {} | {}", game.title, safe_error)
            entries.append(
                GameReviewEntry(game=game, review=None, error=safe_error, model_used=resolved_model)
            )

    return WeeklyFreeGamesReport(
        generated_at=datetime.now(timezone.utc).isoformat(),
        items=entries,
        upcoming_games=list(upcoming_games or []),
    )


def _build_upcoming_markdown_lines(upcoming_games: list[PromotionGame]) -> list[str]:
    if not upcoming_games:
        return []

    lines = ["", "---", "", "### 📅 Önümüzdeki Haftanın / Sıradaki Ücretsiz Oyunu", ""]
    for upcoming in upcoming_games:
        start_tsi = format_istanbul_datetime(upcoming.start_date)
        end_tsi = format_istanbul_datetime(upcoming.end_date)

        if upcoming.is_mystery:
            when_bits = f"Açıklanma: **{start_tsi or 'Yakında'}**"
            if end_tsi:
                when_bits += f" (Bitiş: {end_tsi})"
            lines.append(
                f"- 🎁 **Gizemli Oyun** ({upcoming.title}) — {when_bits} — "
                f"[Epic Ücretsiz Oyunlar]({upcoming.url})"
            )
        else:
            details: list[str] = []
            if start_tsi:
                details.append(f"Başlangıç: **{start_tsi}**")
            if end_tsi:
                details.append(f"Bitiş: **{end_tsi}**")
            if upcoming.original_price:
                details.append(f"Normal Fiyat: {upcoming.original_price}")
            suffix = f" — {' | '.join(details)}" if details else ""
            lines.append(f"- 🆕 **[{upcoming.title}]({upcoming.url})**{suffix}")

    return lines


def build_markdown_report(report: WeeklyFreeGamesReport) -> str:
    from services.epic_promotions_service import is_daily_holiday_drop

    if not report.items:
        sections = [
            "## 🎮 Epic Games Haftalık Ücretsiz Oyunlar",
            "",
            "Şu anda Epic Games Store'da aktif ücretsiz oyun bulunamadı.",
        ]
        sections.extend(_build_upcoming_markdown_lines(report.upcoming_games))
        return "\n".join(sections).strip() + "\n"

    is_holiday = any(is_daily_holiday_drop(entry.game) for entry in report.items)
    header = (
        "## 🎄 Epic Games Yılbaşı Gizemli Oyun İncelemesi"
        if is_holiday
        else "## 🎮 Epic Games Haftalık Ücretsiz Oyun İncelemesi"
    )
    sections = [header]
    if generated_tsi := format_istanbul_datetime(report.generated_at):
        sections.append(f"\n_Oluşturulma zamanı: {generated_tsi}_")

    for idx, entry in enumerate(report.items, 1):
        game = entry.game
        review = entry.review
        prefix = f"{idx}. " if len(report.items) > 1 else ""
        sections.append(f"\n---\n\n### {prefix}{game.title}")

        meta_parts: list[str] = []
        if game.original_price:
            meta_parts.append(f"**Normal Fiyat:** {game.original_price}")
        if end_tsi := format_istanbul_datetime(game.end_date):
            meta_parts.append(f"**Ücretsiz Bitiş:** {end_tsi}")
        if meta_parts:
            sections.append(" | ".join(meta_parts))

        if review is None:
            if game.is_mystery:
                sections.extend(
                    [
                        "\n> 🎁 Gizemli oyun henüz Epic tarafından açıklanmadı.",
                        f"\n- **Epic Ücretsiz Oyunlar:** {game.url}",
                    ]
                )
            else:
                sections.extend(
                    [
                        f"\n> ⚠️ Yapay zekâ incelemesi alınamadı: `{entry.error or 'Bilinmeyen hata'}`",
                        f"\n- **Epic Games Linki:** {game.url}",
                    ]
                )
            continue

        tier_label, tier_desc = resolve_score_tier(review.score)
        library_decision = "Evet" if review.worth_adding_to_library else "Hayır"
        play_decision = "Evet" if review.worth_playing else "Hayır"

        sections.extend(
            [
                "",
                f"**Puan:** **{review.score}/100** — **{tier_label}**  ",
                f"_{tier_desc}_",
                "",
                f"**AI Sınıflandırması:** {review.game_category}",
                "",
                f"- **Oyun türü:** {review.genre}",
                f"- **Oynanış:** {review.gameplay}",
                f"- **Grafikler:** {review.graphics}",
                f"- **Hikâye:** {review.story}",
                f"- **Oyun süresi:** {review.playtime}",
                f"- **Zorluk:** {review.difficulty}",
                f"- **Oyuncu yorumları:** {review.player_reviews}",
                f"- **Teknik sorunlar:** {review.technical_issues}",
                f"- **Çevrimiçi durum:** {review.online_status}",
                f"- **Ek maliyetler:** {review.extra_costs}",
                f"- **Türkçe desteği:** {review.turkish_support}",
                f"- **En büyük dezavantajı:** {review.biggest_disadvantage}",
                "",
                "**Bu oyunu bugün ücretli olarak satın alacak olsaydım, gerçekten satın alır mıydım?**  ",
                review.would_buy_if_paid,
                "",
                "**İki Ayrı Karar:**",
                f"- **Kütüphaneye eklemeye değer mi?** {library_decision} — {review.worth_adding_reason}",
                f"- **Gerçekten oynanmaya değer mi?** {play_decision} — {review.worth_playing_reason}",
                "",
                f"**Yapay Zekânın Nihai Kararı: {review.final_verdict_title}**  ",
                review.final_verdict_summary,
                "",
                "**Mağaza Puanları ve Linkler:**",
                f"- **Epic Games:** {review.epic_score} — [{game.title} (Epic Store)]({review.epic_url})",
            ]
        )

        if review.steam_url:
            sections.append(
                f"- **Steam:** {review.steam_score} — [{game.title} (Steam)]({review.steam_url})"
            )
        else:
            sections.append(f"- **Steam:** {review.steam_score}")

        with suppress(Exception):
            if entry.model_used:
                sections.append(f"\n_Model: `{entry.model_used}`_")

    sections.extend(_build_upcoming_markdown_lines(report.upcoming_games))
    return "\n".join(sections).strip() + "\n"
