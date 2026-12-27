"""Per-brand configuration (G2): tone, allowed actions, and supported languages."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class BrandConfig:
    brand: str
    tone: str = "polite, concise, helpful"
    allowed_actions: tuple[str, ...] = ("reattempt", "address_update", "prepaid", "rto")
    languages: tuple[str, ...] = ("en", "hinglish", "hi", "ta")
    allow_discounts: bool = False  # Always False per legal/client brief


BRAND_CONFIGS: dict[str, BrandConfig] = {
    "Wakefit": BrandConfig(brand="Wakefit", tone="warm, reassuring, home-friendly"),
    "Plum": BrandConfig(brand="Plum", tone="friendly, upbeat, concise"),
    "boAt": BrandConfig(brand="boAt", tone="energetic, crisp, modern"),
    "Sugar Cosmetics": BrandConfig(brand="Sugar Cosmetics", tone="warm, polite, stylish"),
    "Mamaearth": BrandConfig(brand="Mamaearth", tone="caring, gentle, polite"),
    "Bewakoof": BrandConfig(brand="Bewakoof", tone="casual-polite, crisp"),
    "The Souled Store": BrandConfig(brand="The Souled Store", tone="friendly, helpful, crisp"),
    "Bombay Shaving Co": BrandConfig(brand="Bombay Shaving Co", tone="courteous, direct, professional"),
    "Lenskart Lite": BrandConfig(brand="Lenskart Lite", tone="clear, helpful, reassuring"),
    "Snitch": BrandConfig(brand="Snitch", tone="modern, crisp, polite"),
}

DEFAULT_BRAND_CONFIG = BrandConfig(brand="Dellivery Partner")


def get_brand_config(brand: str | None) -> BrandConfig:
    if not brand:
        return DEFAULT_BRAND_CONFIG
    return BRAND_CONFIGS.get(brand, BrandConfig(brand=brand))
