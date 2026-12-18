# -*- coding: utf-8 -*-
"""Haftalık Epic ücretsiz oyunları için Steam bağlamı + Gemini AI inceleme servisi."""

from __future__ import annotations

import asyncio
import html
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
DEPRECATED_MODEL_PREFIXES = ("gemini-2.5-", "gemini-2.0-", "gemini-1.5-")
DEPRECATED_MODEL_EXACT = frozenset({"gemini-4-argon"})

STEAM_STORE_SEARCH_URL = "https://store.steampowered.com/api/storesearch/"
STEAM_APP_DETAILS_URL = "https://store.steampowered.com/api/appdetails"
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
Görevin, Epic Games Store'da haftanın ücretsiz oyunu hakkında Google Arama (google_search) ile güncel ve doğrulanmış bilgileri toplayıp oyunu dürüstçe değerlendirmektir.

KESİN KURALLAR:
1. Oyun bedava veriliyor diye puanı asla şişirme! Oyunu sanki parayla satın alacakmış gibi objektif değerlendir.
2. Özellikle şu kritik soruyu aklında tutarak yanıtla:
   "Bu oyunu bugün ücretli olarak satın alacak olsaydım, gerçekten satın alır mıydım?"
3. Aşağıdaki 10 detayı mutlaka araştır ve doldur:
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
   - Epic Games Store oyuncu puanı (ör. "4.6 / 5" — doğrulanamazsa "Doğrulanamadı") ve Steam oyuncu inceleme özeti/puanı (ör. "Çok Olumlu (%87)" — Steam'de yoksa "Steam'de bulunmuyor") ile doğrulanmış Steam mağaza linki (Steam'de yoksa veya doğrulanamazsa "").
   - ASLA sahte URL veya uydurma puan yazma. Doğrulanamayan bilgi için dürüstçe belirt.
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

            details_resp = client.get(
                STEAM_APP_DETAILS_URL, params={"appids": str(appid), "l": "turkish", "cc": "TR"}
            )
            details_resp.raise_for_status()
            details_json = details_resp.json()
            app_entry = details_json.get(str(appid)) or {}
            if not app_entry.get("success") or not isinstance(app_entry.get("data"), dict):
                return SteamContext(appid=appid, name=matched_name, steam_url=steam_url)

            data = app_entry["data"]
            supported_languages = _strip_html(str(data.get("supported_languages") or ""))
            metacritic_raw = (data.get("metacritic") or {}).get("score")
            metacritic_score = int(metacritic_raw) if isinstance(metacritic_raw, int) else None
            release_date = str((data.get("release_date") or {}).get("date") or "").strip()
            genres = tuple(
                str(g.get("description") or "").strip()
                for g in (data.get("genres") or [])
                if isinstance(g, dict) and g.get("description")
            )
            return SteamContext(
                appid=appid,
                name=str(data.get("name") or matched_name).strip(),
                steam_url=steam_url,
                supported_languages=supported_languages,
                metacritic_score=metacritic_score,
                release_date=release_date,
                genres=genres,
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


def _build_game_prompt(game: PromotionGame, steam_ctx: SteamContext | None) -> str:
    lines = [
        "Aşağıdaki Epic Games haftalık ücretsiz oyununu Google Arama ile araştır ve istenen JSON şemasına uygun şekilde incele.",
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
                "Doğrulanmış Steam API Bilgileri (referans olarak kullan):",
                f"- Steam Adı: {steam_ctx.name}",
                f"- Steam URL: {steam_ctx.steam_url}",
            ]
        )
        if steam_ctx.release_date:
            lines.append(f"- Çıkış Tarihi: {steam_ctx.release_date}")
        if steam_ctx.genres:
            lines.append(f"- Steam Türleri: {', '.join(steam_ctx.genres)}")
        if steam_ctx.metacritic_score is not None:
            lines.append(f"- Metacritic Puanı: {steam_ctx.metacritic_score}")
        if steam_ctx.supported_languages:
            lines.append(f"- Desteklenen Diller: {steam_ctx.supported_languages}")

    lines.extend(
        [
            "",
            "Lütfen Epic Games Store oyuncu puanını (5 üzerinden), Steam kullanıcı inceleme özetini/yüzdesini, "
            "HowLongToBeat ana hikâye ve yan/tüm içerik sürelerini, güncel olumsuz oyuncu şikâyetlerini, "
            "teknik sorunları, Türkçe dil desteğini ve tüm karar alanlarını doğrulanmış verilerle doldur.",
        ]
    )
    return "\n".join(lines)


def review_game_with_gemini(
    game: PromotionGame, *, api_key: str, model: str | None = None, base_url: str = ""
) -> tuple[GameReview, str]:
    cleaned_key = (api_key or "").strip()
    if not cleaned_key:
        raise RuntimeError("GEMINI_API_KEY is empty; cannot evaluate game with Gemini.")

    resolved_model = resolve_gemini_model(model)
    steam_ctx = _fetch_steam_context(game.title)
    user_prompt = _build_game_prompt(game, steam_ctx)
    schema = GameReview.model_json_schema()

    client_kwargs: dict[str, Any] = {"api_key": cleaned_key}
    cleaned_base_url = (base_url or "").strip().rstrip("/")
    if cleaned_base_url:
        client_kwargs["http_options"] = {"base_url": cleaned_base_url}

    use_google_search = True
    last_error: Exception | None = None

    with genai.Client(**client_kwargs) as client:
        for attempt in range(1, 3):
            request_kwargs: dict[str, Any] = {
                "model": resolved_model,
                "system_instruction": SYSTEM_INSTRUCTION,
                "input": user_prompt,
                "response_format": {
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": schema,
                },
                "store": False,
                "timeout": 120.0,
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
                    }
                )
                return normalized_review, resolved_model
            except Exception as err:
                last_error = err
                if _is_auth_error(err):
                    raise

                status = _extract_http_status(err)
                if status == 400 and use_google_search and attempt == 1:
                    logger.warning(
                        "Gemini returned 400 with google_search + structured output for '{}'; "
                        "retrying once without google_search tool",
                        game.title,
                    )
                    use_google_search = False
                    continue

                if attempt == 1:
                    logger.warning(
                        "Gemini review attempt 1 failed for '{}' | error_type={} | retrying once",
                        game.title,
                        type(err).__name__,
                    )
                    continue
                break

    assert last_error is not None
    raise last_error


async def review_weekly_free_games(
    games: list[PromotionGame], *, api_key: str, model: str | None = None, base_url: str = ""
) -> WeeklyFreeGamesReport:
    resolved_model = resolve_gemini_model(model)
    entries: list[GameReviewEntry] = []

    for game in games:
        logger.info("Gemini AI ile oyun inceleniyor: {} (model={})", game.title, resolved_model)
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
                "Oyun incelemesi tamamlandı: {} | Puan={}/100 ({}) | Kategori={}",
                game.title,
                review.score,
                tier_label,
                review.game_category,
            )
            entries.append(GameReviewEntry(game=game, review=review, model_used=used_model))
        except Exception as err:
            if _is_auth_error(err):
                raise
            safe_error = redact_sensitive_text(f"{type(err).__name__}: {err}")
            if len(safe_error) > 300:
                safe_error = safe_error[:297] + "..."
            logger.error("Oyun incelemesi başarısız: {} | {}", game.title, safe_error)
            entries.append(
                GameReviewEntry(game=game, review=None, error=safe_error, model_used=resolved_model)
            )

    return WeeklyFreeGamesReport(generated_at=datetime.now(timezone.utc).isoformat(), items=entries)


def build_markdown_report(report: WeeklyFreeGamesReport) -> str:
    if not report.items:
        return (
            "## 🎮 Epic Games Haftalık Ücretsiz Oyunlar\n\n"
            "Şu anda Epic Games Store'da aktif ücretsiz oyun bulunamadı."
        )

    sections = ["## 🎮 Epic Games Haftalık Ücretsiz Oyun İncelemesi"]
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

    return "\n".join(sections).strip() + "\n"
