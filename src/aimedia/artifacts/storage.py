"""Файловый adapter порта `ArtifactStorage`: валидация, конвертация, публикация.

Модуль связывает уже проверенные компоненты E05: `prepare_image`/`convert_image`
(фактические байты и метаданные) и `publish_output` (no-clobber публикация). Он
не знает ни о БД, ни о provider; безопасные события `artifact_converted`,
`artifact_saved`, `artifact_cleanup_failed` (C08c2a) пишутся через
необязательный `EventLogger`.

Правила хранения (`docs/plans/README.md` → E05, решения baseline D08/D09):

- managed-путь по умолчанию — `<data_root>/outputs/<job_id>/`, создаётся только
  этот управляемый каталог; в `Artifact.local_path` сохраняется путь **относительно**
  data-root, чтобы история не привязывалась к машине;
- явный пользовательский `output_dir` обязан уже существовать; в `local_path`
  сохраняется фактический абсолютный путь, а `ownership=user_output`. Скрытого
  двойного копирования нет: файл публикуется ровно один раз;
- формат и MIME определяются фактическими байтами, а не подсказкой `source_mime_type`
  и не расширением; роль `ORIGINAL` сохраняет исходные байты без конвертации, FINAL
  использует `final_format`, а при его отсутствии — фактический формат источника;
  GIF (F1-GIF) публикуется только native-байтами через bounded-валидацию
  `aimedia.artifacts.gif`, включая метаданные frames/durations/loop;
- метаданные описывают конечные опубликованные байты (размер, SHA-256, размеры,
  alpha, ownership); при отказе декодирования/кодирования/записи/публикации
  `Artifact` не возвращается, потому что ложный артефакт опаснее ошибки.
"""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path

from aimedia.artifacts.events import (
    log_artifact_cleanup_failed,
    log_artifact_converted,
    log_artifact_saved,
)
from aimedia.artifacts.gif import is_gif_container, prepare_animated_gif
from aimedia.artifacts.image import PreparedImage, convert_image, prepare_image
from aimedia.artifacts.output import PublishedOutput, _output_directory, publish_output
from aimedia.artifacts.redirects import has_redirect
from aimedia.domain.artifacts import Artifact, ArtifactKind, ArtifactRole
from aimedia.domain.errors import ArtifactVerificationError, ArtifactVerificationReason
from aimedia.domain.requests import FinalFormat
from aimedia.logging import EventLogger

OUTPUTS_DIRNAME = "outputs"
"""Каталог managed-результатов внутри data-root (`outputs/<job_id>/`)."""

DEFAULT_BASE_NAME = "result"
"""Безопасное имя по умолчанию: детерминировано внутри Job и уникально."""

_VERIFY_CHUNK_BYTES = 64 * 1024
"""Потоковая проверка (C3): чтение ограничено recorded size + 1, без полной загрузки."""

_EXTENSION_BY_FINAL: dict[FinalFormat, str] = {
    FinalFormat.PNG: "png",
    FinalFormat.JPEG: "jpeg",
    FinalFormat.WEBP: "webp",
    FinalFormat.GIF: "gif",
}


class PillowArtifactStorage:
    """Реализация `ArtifactStorage` на локальной файловой системе через Pillow.

    `data_root` — сконфигурированный app-data root (`Settings.data_dir`); он
    нормализуется в абсолютный путь один раз, а managed-каталог создаётся только
    под `outputs/`. Пользовательские пути adapter не создаёт и не удаляет.

    Необязательный `logger` включает безопасные события `artifact_converted`,
    `artifact_saved`, `artifact_cleanup_failed` (C08c2a). Диагностика — best-effort:
    её сбой не превращает успешную публикацию в ошибку.
    """

    def __init__(self, *, data_root: Path, logger: EventLogger | None = None) -> None:
        self._data_root = Path(os.path.abspath(data_root))
        self._logger = logger

    def preflight(self, *, job_id: int, output_dir: Path | None = None) -> None:
        """Check E05 directory guards and actual write access before paid submit.

        Only managed directories may be created. The exclusive empty probe is
        removed immediately; final publication still rechecks paths/no-clobber.
        """
        if type(job_id) is not int or job_id <= 0:
            raise ValueError("job_id must be a positive integer")
        directory, _ = self._select_directory(job_id=job_id, output_dir=output_dir)
        directory = _output_directory(directory)
        fd, name = tempfile.mkstemp(prefix=".aimedia-", suffix=".part", dir=directory)
        try:
            os.close(fd)
        finally:
            Path(name).unlink()

    def save(
        self,
        *,
        job_id: int,
        content: bytes,
        role: ArtifactRole = ArtifactRole.FINAL,
        final_format: FinalFormat | None = None,
        source_mime_type: str | None = None,
        output_dir: Path | None = None,
        base_name: str | None = None,
    ) -> Artifact:
        """Проверить байты, опубликовать файл no-clobber и вернуть метаданные файла.

        `source_mime_type` намеренно не используется для выбора формата: это
        недоверенная подсказка provider, а фактический MIME берётся из декодирования
        конечных байтов.
        """
        if type(job_id) is not int or job_id <= 0:
            raise ValueError("job_id must be a positive integer")
        prepared = self._prepare(content, role=role, final_format=final_format)
        directory, managed = self._select_directory(job_id=job_id, output_dir=output_dir)
        name = base_name if base_name is not None else DEFAULT_BASE_NAME
        extension = _EXTENSION_BY_FINAL[prepared.final_format]
        published = publish_output(prepared.data, directory, name, extension, managed=managed)

        local_path = published.path.relative_to(self._data_root) if managed else published.path
        artifact = Artifact(
            kind=ArtifactKind.IMAGE,
            role=role,
            local_path=local_path,
            mime_type=prepared.mime_type,
            size_bytes=published.size_bytes,
            sha256=published.sha256,
            metadata=self._metadata(prepared, ownership=published.ownership, published=published),
        )
        self._emit_publish_events(job_id=job_id, role=role, prepared=prepared, published=published)
        return artifact

    def exists(self, artifact: Artifact) -> bool:
        """Существует ли файл артефакта; история остаётся и после его удаления."""
        return self._resolve(artifact).exists()

    def verify(self, artifact: Artifact) -> None:
        """Подтвердить сохранённый файл по записанным size/SHA-256 (карточка C3).

        Наличие пути недостаточно: файл обязан быть обычным файлом по безопасному
        локатору и совпадать с записанными size/SHA-256. Внешний (`user_output`)
        локатор проходит redirect guards (symlink/junction в самом файле и его
        предках) до stat/open: target не читается и не изменяется. Чтение
        потоковое с capом `recorded_size + 1`, чтобы рост файла после stat не стал
        скрытым чтением произвольного объёма. Отсутствующие записанные hash/size —
        `unverifiable`: метаданные не подделываются по текущему файлу. Отказ —
        типизированная `ArtifactVerificationError` без сырого текста FS-исключения;
        файл не удаляется и не перезаписывается.
        """
        try:
            path = self._resolve(artifact)
        except ValueError:
            raise ArtifactVerificationError(ArtifactVerificationReason.UNSAFE_PATH) from None
        if (
            artifact.local_path is not None
            and artifact.local_path.is_absolute()
            and has_redirect(path)
        ):
            # Внешний локатор: redirect guards, как у managed в `_resolve` (C3).
            raise ArtifactVerificationError(ArtifactVerificationReason.UNSAFE_PATH) from None
        if artifact.sha256 is None or artifact.size_bytes is None:
            raise ArtifactVerificationError(ArtifactVerificationReason.UNVERIFIABLE)
        try:
            stat_result = path.stat()
        except FileNotFoundError:
            raise ArtifactVerificationError(ArtifactVerificationReason.MISSING) from None
        except OSError:
            raise ArtifactVerificationError(ArtifactVerificationReason.UNREADABLE) from None
        if not stat.S_ISREG(stat_result.st_mode):
            raise ArtifactVerificationError(ArtifactVerificationReason.NOT_REGULAR_FILE)
        if stat_result.st_size != artifact.size_bytes:
            raise ArtifactVerificationError(ArtifactVerificationReason.SIZE_MISMATCH)
        digest = hashlib.sha256()
        read_total = 0
        try:
            with path.open("rb") as stream:
                while read_total <= artifact.size_bytes:
                    chunk = stream.read(
                        min(_VERIFY_CHUNK_BYTES, artifact.size_bytes + 1 - read_total)
                    )
                    if not chunk:
                        break
                    read_total += len(chunk)
                    digest.update(chunk)
        except OSError:
            raise ArtifactVerificationError(ArtifactVerificationReason.UNREADABLE) from None
        if read_total != artifact.size_bytes:
            # Файл изменился после stat: рос или сжался между проверками.
            raise ArtifactVerificationError(ArtifactVerificationReason.SIZE_MISMATCH)
        if digest.hexdigest() != artifact.sha256:
            raise ArtifactVerificationError(ArtifactVerificationReason.HASH_MISMATCH)

    def resolve_path(self, artifact: Artifact) -> Path:
        """Вернуть фактический путь артефакта, отклонив выход за пределы data-root."""
        return self._resolve(artifact)

    def _prepare(
        self,
        content: bytes,
        *,
        role: ArtifactRole,
        final_format: FinalFormat | None,
    ) -> PreparedImage:
        """Проверить байты и выбрать конечный формат без скрытой перекодировки.

        `ORIGINAL` и FINAL без явного формата сохраняют исходный контейнер;
        FINAL с форматом конвертируется в него (включая no-op, когда формат уже
        совпадает). Native-ветка F1-GIF: запрошенный GIF и исходный GIF-контейнер
        в роли ORIGINAL проходят bounded-валидацию `aimedia.artifacts.gif` и
        сохраняются как есть — без перекодирования и без первого кадра вместо
        анимации.
        """
        if final_format is FinalFormat.GIF:
            return prepare_animated_gif(content)
        if role is ArtifactRole.ORIGINAL:
            # ORIGINAL сохраняет проверенный исходный контейнер: GIF-анимация —
            # native-байтами (F1-GIF), raster — прежней проверкой `prepare_image`.
            if is_gif_container(content):
                return prepare_animated_gif(content)
            return prepare_image(content)
        if final_format is None:
            return prepare_image(content)
        return convert_image(content, final_format=final_format)

    def _select_directory(self, *, job_id: int, output_dir: Path | None) -> tuple[Path, bool]:
        """Выбрать каталог публикации и его принадлежность.

        Managed-каталог `outputs/<job_id>` создаётся здесь и только он; явный
        пользовательский каталог не создаётся и обязан уже существовать — это
        проверяет `publish_output`.
        """
        if output_dir is not None:
            return Path(output_dir), False
        managed_dir = self._data_root / OUTPUTS_DIRNAME / str(job_id)
        # Check every existing ancestor before mkdir can follow one outside data-root.
        # As in publish_output, concurrent hostile replacement is outside the threat model.
        if has_redirect(managed_dir):
            raise ValueError("Symlinked or junction output directory")
        managed_dir.mkdir(parents=True, exist_ok=True)
        return managed_dir, True

    def _resolve(self, artifact: Artifact) -> Path:
        """Разрешить сохранённый путь безопасно.

        Абсолютный путь — внешний (`user_output`) и возвращается как есть; его
        redirect guards выполняет `verify`. Относительный managed-путь имеет форму
        `outputs/<positive-id>/<filename>`; переходы `..` и существующие файловые
        перенаправления отклоняются.
        """
        path = artifact.local_path
        if path is None:
            raise ValueError("Артефакт не имеет локального пути")
        if path.is_absolute():
            return path
        parts = path.parts
        if ".." in parts or len(parts) != 3 or parts[0] != OUTPUTS_DIRNAME:
            raise ValueError("Путь артефакта должен быть managed-путём внутри data-root")
        job_component = parts[1]
        if not (
            job_component.isascii()
            and job_component.isdecimal()
            and job_component[0] in "123456789"
        ):
            raise ValueError("Путь артефакта содержит недопустимый job_id")
        candidate = self._data_root / path
        if has_redirect(candidate):
            raise ValueError("Symlinked or junction managed artifact path")
        return candidate

    def _emit_publish_events(
        self,
        *,
        job_id: int,
        role: ArtifactRole,
        prepared: PreparedImage,
        published: PublishedOutput,
    ) -> None:
        """Best-effort события после фактической публикации файла.

        События пишутся только когда опубликованный файл уже существует. Сбой
        диагностики не должен превращать успешную публикацию в ошибку с orphan-
        файлом или подменять её, а сырой текст исключения в канал не переносится.
        Ремонт/идентификация артефакта остаётся в возвращаемом `Artifact`.
        """
        logger = self._logger
        if logger is None:
            return
        if prepared.converted:
            self._emit(
                lambda: log_artifact_converted(
                    logger,
                    job_id=job_id,
                    role=role,
                    source_format=prepared.source_format,
                    final_format=prepared.final_format,
                    width=prepared.width,
                    height=prepared.height,
                )
            )
        self._emit(
            lambda: log_artifact_saved(
                logger,
                job_id=job_id,
                role=role,
                final_format=prepared.final_format,
                size_bytes=published.size_bytes,
                width=prepared.width,
                height=prepared.height,
            )
        )
        if published.cleanup_failed_temp_path is not None:
            self._emit(lambda: log_artifact_cleanup_failed(logger, job_id=job_id, role=role))

    @staticmethod
    def _emit(event_call: Callable[[], None]) -> None:
        """Выполнить best-effort запись события, не подменяя результат публикации.

        Сбой обработчика диагностики проглатывается намеренно: файл уже опубликован,
        и ложный отказ `save` оставил бы orphan. Текст исключения логгеру не
        передаётся.
        """
        try:
            event_call()
        except Exception:
            return

    @staticmethod
    def _metadata(
        prepared: PreparedImage,
        *,
        ownership: str,
        published: PublishedOutput,
    ) -> dict[str, object]:
        """Метаданные конечных байтов без недоверенных и секретных значений.

        Сигнал `cleanup_failed_temp_path` публикации сохраняется как булев флаг, а
        не как путь: сырой временный путь не должен попадать в публичную
        диагностику/отчёты. Безопасное событие `artifact_cleanup_failed` пишется по
        этому флагу, но сам путь в запись не попадает.
        """
        metadata = {
            "ownership": ownership,
            "width": prepared.width,
            "height": prepared.height,
            "converted": prepared.converted,
            "source_format": prepared.source_format.value,
            "final_format": prepared.final_format.value,
            "alpha_flattened": prepared.alpha_flattened,
            "temp_cleanup_failed": published.cleanup_failed_temp_path is not None,
        }
        if prepared.animation is not None:
            # F1-GIF: фактические кадры/durations/loop сохранённой анимации.
            metadata["frames"] = prepared.animation.frames
            metadata["frame_durations_ms"] = list(prepared.animation.frame_durations_ms)
            metadata["loop"] = prepared.animation.loop
        return metadata
