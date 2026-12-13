import re
from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator

ITEM_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
TEXT_NAME_RE = re.compile(r"textgroup|\bemc\b|emc|text|txt|word|label", re.IGNORECASE)
STICKERSET_LINK_RE = re.compile(r"(?:t\.me/addstickers/|telegram\.me/addstickers/)([a-zA-Z0-9_]{3,64})", re.IGNORECASE)


class TelegramAPIError(RuntimeError):
    def __init__(self, message: str, error_code: int | None = None, retry_after: int | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.retry_after = retry_after


FiniteFloat = Annotated[float, Field(allow_inf_nan=False)]


class GlyphContour(BaseModel):
    c: bool = True
    v: list[Annotated[list[FiniteFloat], Field(min_length=2, max_length=3)]] = Field(default_factory=list, max_length=350)
    i: list[Annotated[list[FiniteFloat], Field(min_length=2, max_length=3)]] = Field(default_factory=list, max_length=350)
    o: list[Annotated[list[FiniteFloat], Field(min_length=2, max_length=3)]] = Field(default_factory=list, max_length=350)


class StickerSetRequest(BaseModel):
    itemId: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    packName: str = Field(..., min_length=3, max_length=64)
    packTitle: str = Field(default="Мои стикеры", max_length=64)
    packType: Literal["emoji", "sticker"] = "emoji"
    emoji: str = Field(default="✨", max_length=12)
    colorMap: dict[str, str] = Field(default_factory=dict)
    text: str = Field(default="", max_length=64)
    rawGlyphs: list[GlyphContour] = Field(default_factory=list, max_length=200)
    rawBounds: list[FiniteFloat] = Field(default_factory=lambda: [0.0, -70.0, 100.0, 10.0], min_length=4, max_length=4)
    textScale: FiniteFloat = Field(default=1.0, ge=0.3, le=2.5)
    textColorOn: bool = False
    textFill: str = Field(default="#FFFFFF", pattern=r"^#[0-9A-Fa-f]{6}$")
    textStroke: str = Field(default="#000000", pattern=r"^#[0-9A-Fa-f]{6}$")
    textStrokeWidth: FiniteFloat = Field(default=0.0, ge=0.0, le=40.0)
    offsetX: FiniteFloat = Field(default=0.0, ge=-220.0, le=220.0)
    offsetY: FiniteFloat = Field(default=0.0, ge=-220.0, le=220.0)
    scale: FiniteFloat = Field(default=1.0, ge=0.2, le=2.5)
    rotation: FiniteFloat = Field(default=0.0, ge=-180.0, le=180.0)

    @field_validator("colorMap")
    @classmethod
    def validate_color_map(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 64:
            raise ValueError("Слишком много замен цветов")
        for k, v in value.items():
            if not HEX_RE.match(k) or not HEX_RE.match(v):
                raise ValueError("Некорректный формат цвета")
        return value
