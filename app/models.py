# -*- coding: utf-8 -*-
# Time       : 2023/8/14 23:16
# Author     : QIN2DIM
# GitHub     : https://github.com/QIN2DIM
# Description:

from typing import List, Literal

from pydantic import BaseModel, Field


class OrderItem(BaseModel):
    description: str
    offerId: str
    namespace: str


class Order(BaseModel):
    orderType: str
    orderId: str
    items: List[OrderItem] = Field(default_factory=list)


class CompletedOrder(BaseModel):
    offerId: str
    namespace: str


class PromotionGame(BaseModel):
    title: str
    id: str
    namespace: str
    description: str = ""
    offerType: str = ""
    url: str
    start_date: str = ""
    end_date: str = ""
    original_price: str = ""
    is_mystery: bool = False


GameCategory = Literal[
    "Gerçekten kaliteli oyun.",
    "Ortalama ama eğlenceli oyun.",
    "Çok niş bir kitleye hitap eden oyun.",
    "Düşük kaliteli, basit ve tekrar eden oyun.",
    "Eski, artık oynanış açısından eskimiş oyun.",
]

TurkishSupport = Literal["Var", "Yok", "Kısmi"]


class GameReview(BaseModel):
    score: int = Field(
        ..., ge=0, le=100, description="0-100 arası genel kalite ve oynanabilirlik puanı."
    )
    game_category: GameCategory = Field(
        ..., description="Oyunun kalite ve kitle açısından girdiği kategori."
    )
    genre: str = Field(
        ...,
        description="Oyun türü: Açık dünya, FPS, TPS, RPG, strateji, simülasyon, hayatta kalma vb.",
    )
    gameplay: str = Field(
        ...,
        description="Oynanış: Oyuncu oyunda gerçekte ne yapıyor, görev döngüsü tekrar ediyor mu?",
    )
    graphics: str = Field(
        ..., description="Grafikler: Günümüz standartlarına göre görsel kalite değerlendirmesi."
    )
    story: str = Field(..., description="Hikâye: Hikâye odaklı mı, hikâye anlatımı güçlü mü?")
    playtime: str = Field(
        ..., description="Oyun süresi: Ana hikâye ve yan/tüm içerikler ayrı ayrı saat cinsinden."
    )
    difficulty: str = Field(
        ..., description="Zorluk: Kolay, orta, zor veya sinir bozucu derecede zor mu?"
    )
    player_reviews: str = Field(
        ...,
        description="Oyuncu yorumları: Olumlu yönler ve özellikle olumsuz yorumların ortak şikâyetleri.",
    )
    technical_issues: str = Field(
        ..., description="Teknik sorunlar: Çökme, optimizasyon ve kontrol sorunları durumu."
    )
    online_status: str = Field(
        ...,
        description="Çevrimiçi durum: Çok oyunculuysa aktif oyuncu durumu, tek oyunculuysa açıkça belirt.",
    )
    extra_costs: str = Field(
        ...,
        description="Ek maliyetler: DLC, mikro ödeme veya tamamlamak için ek satın alma gerekiyor mu?",
    )
    turkish_support: TurkishSupport = Field(
        ..., description="Türkçe dil desteği durumu: Var, Yok veya Kısmi."
    )
    biggest_disadvantage: str = Field(..., description="Oyunun en büyük dezavantajı.")
    would_buy_if_paid: str = Field(
        ...,
        description=(
            "'Bu oyunu bugün ücretli olarak satın alacak olsaydım, gerçekten satın alır mıydım?' "
            "sorusuna net ve dürüst değerlendirme."
        ),
    )
    worth_adding_to_library: bool = Field(
        ..., description="Kütüphaneye ücretsiz eklemeye değer mi?"
    )
    worth_adding_reason: str = Field(
        ..., description="Kütüphaneye ekleme kararının kısa gerekçesi."
    )
    worth_playing: bool = Field(..., description="Zaman ayırıp gerçekten oynanmaya değer mi?")
    worth_playing_reason: str = Field(
        ..., description="Oynanmaya değer olup olmama kararının kısa gerekçesi."
    )
    final_verdict_title: str = Field(
        ...,
        description="Yapay zekânın nihai karar başlığı (örn. Kesinlikle değerlendir / Alınmaya değer / İsteğe bağlı / Geç).",
    )
    final_verdict_summary: str = Field(
        ...,
        description="Oynanış, içerik ve göz önünde bulundurulması gereken dezavantajlarla nihai karar özeti.",
    )
    epic_score: str = Field(
        ...,
        description="Epic Games Store oyuncu puanı (örn. '4.6 / 5' veya doğrulanamadıysa 'Doğrulanamadı').",
    )
    epic_url: str = Field(..., description="Epic Games Store Türkiye ürün sayfası linki.")
    steam_score: str = Field(
        ...,
        description="Steam inceleme özeti/puanı (örn. 'Çok Olumlu (%87)' veya yoksa 'Steam'de bulunmuyor').",
    )
    steam_url: str = Field(
        ...,
        description="Steam mağaza linki (https://store.steampowered.com/app/...), oyun Steam'de yoksa boş string.",
    )


class GameReviewEntry(BaseModel):
    game: PromotionGame
    review: GameReview | None = None
    error: str = ""
    model_used: str = ""


class WeeklyFreeGamesReport(BaseModel):
    generated_at: str
    items: list[GameReviewEntry] = Field(default_factory=list)
    upcoming_games: list[PromotionGame] = Field(default_factory=list)
