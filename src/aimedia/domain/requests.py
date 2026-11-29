"""Типизированные доменные запросы.

Один универсальный request с десятками nullable-полей запрещён: каждый тип
задачи имеет собственную модель (`03-domain-model.md`, «Правильная модель
запросов»). В v0.1 существует `image.generate`; остальные kinds и их requests
добавляются вместе с соответствующими модулями, а не заранее.

`provider_options` — ограниченный escape hatch для специфических параметров
конкретной модели. Устойчивые доменные параметры имеют нормальные поля.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import Field

from aimedia.domain.base import DomainModel
from aimedia.domain.inputs import CompiledPrompt, InputRef
from aimedia.domain.refs import ModelRef, ProviderRef


class JobKind(StrEnum):
    """Тип AI-задачи.

    В v0.1 реально существует только `image.generate`; значения для будущих
    модулей не добавляются «на будущее» (`03-domain-model.md`).
    """

    IMAGE_GENERATE = "image.generate"


class FinalFormat(StrEnum):
    """Локальный конечный формат результата.

    Отделён от provider output: локальный WebP не означает native WebP модели,
    а alias `jpg` нормализуется в `jpeg` на границе CLI (решение baseline D08).
    `GIF` (F1-GIF) — не raster-конвертация, а native-сохранение анимации как есть
    (все кадры, durations, loop); доступен только через явный control
    `--native-format`, опция `--format` его не принимает, и локальная
    raster-конвертация для него запрещена.
    """

    PNG = "png"
    JPEG = "jpeg"
    WEBP = "webp"
    GIF = "gif"


class JobRequest(DomainModel):
    """Общая семантика всех доменных запросов.

    Наследование не является самоцелью: важен общий набор полей — `kind`,
    provider и логическая модель, по которым выбирается конкретный тип запроса.
    """

    kind: JobKind
    provider: ProviderRef
    model: ModelRef


class ImageGenerationRequest(JobRequest):
    """Запрос генерации изображения — основной тип v0.1.

    Допустимые значения `resolution`, `aspect_ratio`, `quality`, `background` и
    `complexity` определяет Model Registry: домен хранит запрошенное значение, а
    не список разрешённых (решение baseline D08). `background` — опциональный
    control GPT Image 2.6: `None` означает «не выбран», неявный default не
    подставляется. `complexity` — canonical control M1: `None` означает «не
    выбран явно», допустимые значения route-scoped из effective `ParameterSpec`,
    неявный перевод и общий default запрещены; в Polza wire mapping поле пока не
    включается (M2/M3).
    """

    kind: Literal[JobKind.IMAGE_GENERATE] = JobKind.IMAGE_GENERATE

    prompt: CompiledPrompt
    images: list[InputRef] = []

    aspect_ratio: str | None = None
    resolution: str | None = None
    quality: str | None = None
    background: str | None = None
    complexity: str | None = None

    # Финальный локальный формат (CLI `--format`) и, отдельно, параметр output
    # provider. Совпадать они не обязаны. `animation` (F1-GIF) — устойчивый
    # boolean control провайдера: `None` означает «не выбран», неявный default
    # (`false` у каталога 2.6) не подставляется и поле не отправляется.
    final_format: FinalFormat | None = None
    output_format: str | None = None
    animation: bool | None = None

    seed: int | None = None
    max_images: int = Field(default=1, ge=1)

    provider_options: dict[str, Any] = {}


AnyJobRequest = Annotated[ImageGenerationRequest, Field(discriminator="kind")]
