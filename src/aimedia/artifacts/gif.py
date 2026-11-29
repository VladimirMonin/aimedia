"""Bounded-валидация анимированного GIF и native-сохранение без перекодирования (F1-GIF).

Модуль чистый: не пишет файлы, не считает hash и не знает о БД. Публикация —
`aimedia.artifacts.output` через `PillowArtifactStorage`, как у raster artifacts.

Правила среза F1-GIF (`aimedia-development-plan.md`, карточка F1; решение
владельца 29.11.2026):

- сохраняются **исходные native-байты** анимации: ни перекодирование с потерей
  timing, ни первый кадр вместо GIF не допускаются;
- анимация проверяется bounded-валидацией до любых аллокаций растра: cap по
  числу кадров (`MAX_ANIMATION_FRAMES`) и по суммарным decoded pixels
  (`MAX_ANIMATION_TOTAL_PIXELS`); слишком большая или повреждённая анимация —
  типизированный отказ без повторного provider submit;
- метаданные читаются из контейнера (Pillow `ImageSequence`): число кадров,
  durations каждого кадра в миллисекундах и `loop` из `info['loop']`
  (`0` = бесконечный цикл, отсутствие = проиграть один раз);
- концевой маркер GIF (0x3B) обязателен: Pillow принимает обрезанный контейнер,
  а обрезанный файл не должен становиться валидным артефактом.

Ошибки типизированы и не содержат ни байтов, ни путей.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageSequence, UnidentifiedImageError

from aimedia.artifacts.image import MAX_INPUT_BYTES, PreparedImage
from aimedia.domain.requests import FinalFormat

GIF_MIME_TYPE = "image/gif"

GIF_SIGNATURES = (b"GIF87a", b"GIF89a")

MAX_ANIMATION_FRAMES = 64
"""Cap числа кадров: консервативный предел сверх наблюдённых живьём 9 кадров
(пробы G2/G3, 29.11.2026) и документированного upstream-максимума 64."""

MAX_ANIMATION_TOTAL_PIXELS = 64_000_000
"""Cap суммарных decoded pixels (кадры × ширина × высота): ≈256 MiB RGBA в худшем
случае; запас над наблюдёнными живьём ≈38 Мп (9 кадров 2K) без разрешения
гигантского декодирования."""

_GIF_TRAILER = b"\x3b"


class AnimationError(Exception):
    """Безопасная ошибка анимации: сообщение не содержит байтов и путей."""


class UnsupportedAnimationError(AnimationError):
    """Байты не являются GIF-контейнером."""


class AnimationTooLargeError(AnimationError):
    """Число кадров или суммарные decoded pixels превышают безопасный предел."""


class AnimationDecodeError(AnimationError):
    """Контейнер распознан как GIF, но повреждён или обрезан."""


@dataclass(frozen=True, slots=True)
class AnimationFacts:
    """Фактические метаданные анимации, прочитанные из контейнера.

    `frame_durations_ms` — durations всех кадров в порядке следования;
    `loop` — значение GIF loop count (`0` = бесконечный цикл) или `None`, когда
    расширение цикла в контейнере отсутствует.
    """

    frames: int
    frame_durations_ms: tuple[int, ...]
    loop: int | None


def is_gif_container(data: bytes) -> bool:
    """Распознать GIF по сигнатуре контейнера (без декодирования)."""
    return data[:6] in GIF_SIGNATURES


def prepare_animated_gif(
    data: bytes,
    *,
    max_bytes: int = MAX_INPUT_BYTES,
    max_frames: int = MAX_ANIMATION_FRAMES,
    max_total_pixels: int = MAX_ANIMATION_TOTAL_PIXELS,
) -> PreparedImage:
    """Проверить анимированный GIF bounded-валидацией и вернуть его native-байты.

    `data` возвращаются неизменными: перекодирования нет, `converted` всегда
    `False`, `animation` несёт фактические кадры/durations/loop. Границы
    аргументов проверяются здесь, а не у вызывающей стороны, чтобы нулевой лимит
    не превратился в молчаливое «любой размер допустим». Cap по кадрам и суммарным
    пикселям применяется до полного декодирования кадров.
    """
    if max_bytes <= 0 or max_frames <= 0 or max_total_pixels <= 0:
        raise ValueError("Лимиты анимации должны быть положительными")
    if not data:
        raise UnsupportedAnimationError("Пустые байты не являются анимацией.")
    if len(data) > max_bytes:
        raise AnimationTooLargeError(f"Размер анимации превышает предел {max_bytes} байт.")
    if not is_gif_container(data):
        raise UnsupportedAnimationError("Содержимое не является GIF-контейнером.")

    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        image = _open_container(data)
        if image.format != "GIF":
            raise UnsupportedAnimationError("Формат контейнера анимации не GIF.")
        frames = _frame_count(image)
        width, height = image.size
        image.close()
    if frames < 1:
        raise AnimationDecodeError("GIF не содержит ни одного кадра.")
    if frames > max_frames:
        raise AnimationTooLargeError(f"Число кадров анимации превышает предел {max_frames}.")
    if frames * width * height > max_total_pixels:
        raise AnimationTooLargeError(
            f"Суммарные decoded pixels анимации превышают предел {max_total_pixels}."
        )
    if not data.endswith(_GIF_TRAILER):
        raise AnimationDecodeError("GIF обрезан: отсутствует концевой маркер контейнера.")

    durations = _decode_frames(data)
    if len(durations) != frames:
        raise AnimationDecodeError("Число декодированных кадров не совпало с заголовком.")

    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        image = _open_container(data)
        raw_loop = image.info.get("loop")
        image.close()
    loop = raw_loop if type(raw_loop) is int else None
    return PreparedImage(
        data=data,
        mime_type=GIF_MIME_TYPE,
        source_format=FinalFormat.GIF,
        final_format=FinalFormat.GIF,
        width=width,
        height=height,
        converted=False,
        alpha_flattened=False,
        animation=AnimationFacts(
            frames=frames,
            frame_durations_ms=tuple(durations),
            loop=loop,
        ),
    )


def _open_container(data: bytes) -> Image.Image:
    """Открыть контейнер лениво, превращая границы Pillow в типизированные ошибки."""
    try:
        return Image.open(BytesIO(data))
    except UnidentifiedImageError:
        raise UnsupportedAnimationError("Содержимое не распознано как GIF.") from None
    except (Image.DecompressionBombWarning, Image.DecompressionBombError):
        raise AnimationTooLargeError(
            "Анимация превышает безопасный предел по числу пикселей."
        ) from None
    except (OSError, ValueError):
        raise AnimationDecodeError("Заголовок GIF повреждён или обрезан.") from None


def _frame_count(image: Image.Image) -> int:
    """Число кадров из индекса контейнера; повреждённый поток — типизированный отказ.

    `n_frames` есть только у мультикадровых форматов Pillow; для одного кадра
    считается `1`. Stub `Image.Image` этого атрибута не объявляет — доступ
    через `getattr` с документированным default.
    """
    try:
        return int(getattr(image, "n_frames", 1))
    except (OSError, SyntaxError, ValueError, EOFError):
        raise AnimationDecodeError("Индекс кадров GIF повреждён.") from None


def _decode_frames(data: bytes) -> list[int]:
    """Полностью декодировать каждый кадр и собрать durations в миллисекундах."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        image = _open_container(data)
        durations: list[int] = []
        try:
            for frame in ImageSequence.Iterator(image):
                frame.load()
                durations.append(int(frame.info.get("duration", 0)))
        except (Image.DecompressionBombWarning, Image.DecompressionBombError):
            raise AnimationTooLargeError(
                "Анимация превышает безопасный предел по числу пикселей."
            ) from None
        except (OSError, SyntaxError, ValueError, EOFError):
            raise AnimationDecodeError("Кадры GIF не декодируются полностью.") from None
        finally:
            image.close()
    return durations
