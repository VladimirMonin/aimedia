"""CN-01: managed reference copies; no conversion, DB, source reread or cleanup."""

from __future__ import annotations

import hashlib
import os
import re
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple

from aimedia.application.inputs.image_probe import InvalidImageContentError
from aimedia.application.inputs.prepare import validate_reference_content
from aimedia.artifacts.output import publish_output
from aimedia.domain.errors import UnsupportedInputFormatError
from aimedia.domain.inputs import InputRef

_EXTENSION_BY_MIME = {"image/png": "png", "image/jpeg": "jpeg", "image/webp": "webp"}


class InputAvailability(StrEnum):
    """Публичные состояния локатора managed-копии (карточка C2).

    `verified` — фактические байты совпали с записанными SHA-256/размером/MIME
    и прошли структурную проверку; всё остальное — честная маркировка, не
    утверждение о пригодности входа для новой генерации.
    """

    VERIFIED = "verified"
    MISSING = "missing"
    INVALID = "invalid"
    UNREADABLE = "unreadable"


class InputInspectionReason(StrEnum):
    """Фиксированные коды причин; сырой текст FS-исключений наружу не выводится."""

    SIZE_MISMATCH = "size_mismatch"
    HASH_MISMATCH = "hash_mismatch"
    UNSUPPORTED_CONTENT = "unsupported_content"
    UNSAFE_PATH = "unsafe_path"
    READ_FAILED = "read_failed"


class ManagedInputInspection(NamedTuple):
    """Типизированный результат узкого query-метода `inspect`.

    `path` — разрешённый абсолютный локатор, если он безопасен (`None` только для
    небезопасной структуры, чтобы history не рекламировала путь через redirect).
    """

    availability: InputAvailability
    reason: InputInspectionReason | None
    path: Path | None


class LocalManagedInputStorage:
    """Scoped adapter of ManagedInputStorage, using the E05 publisher.

    Existing ancestor redirects are rejected before mkdir/read. As with E05,
    hostile concurrent ancestor replacement after preflight is not guarded.
    Published files are never deleted, even if a later check/DB write fails.
    """

    def __init__(self, *, data_root: Path) -> None:
        self._data_root = Path(os.path.abspath(data_root))

    def save(self, *, job_id: int, ref: InputRef, content: bytes) -> InputRef:
        if type(job_id) is not int or job_id <= 0:
            raise ValueError("Managed input requires a positive job_id")
        if type(ref.position) is not int or ref.position < 0 or ref.managed_path is not None:
            raise ValueError("Managed input requires an unarchived ordered reference")
        validate_reference_content(ref, content)
        extension = _EXTENSION_BY_MIME[ref.mime_type or ""]
        directory = self._data_root / "inputs" / str(job_id)
        self._reject_redirects(directory)
        directory.mkdir(parents=True, exist_ok=True)
        published = publish_output(content, directory, str(ref.position), extension, managed=True)
        copied = InputRef.model_validate(
            {**ref.model_dump(), "managed_path": published.path.relative_to(self._data_root)}
        )
        # Actual published bytes, not merely the attempted write, must match.
        self.resolve_path(copied)
        return copied

    def resolve_path(self, ref: InputRef) -> Path:
        # Revalidate even a model_copy/model_construct supplied by a caller.
        ref = InputRef.model_validate(ref.model_dump())
        candidate = self._locator_candidate(ref)
        if not candidate.is_file():
            raise ValueError("Managed reference copy is missing")
        assert ref.size_bytes is not None
        if candidate.stat().st_size != ref.size_bytes:
            raise ValueError("Managed reference copy size mismatch")
        # Bound allocation to the recorded size even if the file grows after stat.
        with candidate.open("rb") as stream:
            content = stream.read(ref.size_bytes + 1)
        validate_reference_content(ref, content)
        return candidate

    def inspect(self, ref: InputRef) -> ManagedInputInspection:
        """Узкая типизированная доступность копии; строгий `resolve_path` не ослабляется.

        Тот же безопасный локатор и то же ограниченное чтение, что у
        `resolve_path`; ожидаемые FS/content отказы переводятся в фиксированные
        коды `availability`/`reason`, а не в исключение. Ошибки программирования
        не подавляются широким `except Exception`, а текст исходного исключения
        наружу не выводится. Результат — наблюдение на момент проверки, не
        постоянная гарантия: последующее изменение файла его не меняет.
        """
        ref = InputRef.model_validate(ref.model_dump())
        try:
            candidate = self._locator_candidate(ref)
        except ValueError:
            return ManagedInputInspection(
                InputAvailability.INVALID, InputInspectionReason.UNSAFE_PATH, None
            )
        try:
            stat_result = candidate.stat()
        except FileNotFoundError:
            # Symlink/junction в компонентах уже отклонены выше; leaf-redirect
            # не обходится через resolve(), поэтому отсутствующий leaf — missing.
            return ManagedInputInspection(InputAvailability.MISSING, None, candidate)
        except OSError:
            # Permission/access fault — не «файл отсутствует».
            return ManagedInputInspection(
                InputAvailability.UNREADABLE, InputInspectionReason.READ_FAILED, candidate
            )
        assert ref.size_bytes is not None
        if not os.path.isfile(candidate):
            # Паритет со строгим resolve_path: не-regular leaf — «копия отсутствует».
            return ManagedInputInspection(InputAvailability.MISSING, None, candidate)
        if stat_result.st_size != ref.size_bytes:
            return ManagedInputInspection(
                InputAvailability.INVALID, InputInspectionReason.SIZE_MISMATCH, candidate
            )
        try:
            with candidate.open("rb") as stream:
                content = stream.read(ref.size_bytes + 1)
        except OSError:
            return ManagedInputInspection(
                InputAvailability.UNREADABLE, InputInspectionReason.READ_FAILED, candidate
            )
        if len(content) != ref.size_bytes:
            return ManagedInputInspection(
                InputAvailability.INVALID, InputInspectionReason.SIZE_MISMATCH, candidate
            )
        if hashlib.sha256(content).hexdigest() != ref.sha256:
            return ManagedInputInspection(
                InputAvailability.INVALID, InputInspectionReason.HASH_MISMATCH, candidate
            )
        try:
            validate_reference_content(ref, content)
        except (ValueError, InvalidImageContentError, UnsupportedInputFormatError):
            return ManagedInputInspection(
                InputAvailability.INVALID, InputInspectionReason.UNSUPPORTED_CONTENT, candidate
            )
        return ManagedInputInspection(InputAvailability.VERIFIED, None, candidate)

    def _locator_candidate(self, ref: InputRef) -> Path:
        """Общая безопасная проверка структуры managed-локатора (карточка C2).

        Общая для строгого `resolve_path` и узкого `inspect`: только форма пути и
        существующие перенаправления, без чтения байтов. Ошибка структуры —
        `ValueError`, как раньше.
        """
        path = ref.managed_path
        if path is None:
            raise ValueError("Reference has no managed copy")
        parts = path.parts
        extension = _EXTENSION_BY_MIME.get(ref.mime_type or "")
        if (
            len(parts) != 3
            or parts[0] != "inputs"
            or re.fullmatch(r"[1-9][0-9]*", parts[1]) is None
            or extension is None
            or ref.position < 0
            or re.fullmatch(rf"{ref.position}(?:_[0-9]{{3,}})?\.{extension}", parts[2]) is None
        ):
            raise ValueError("Invalid managed reference path")
        candidate = self._data_root / path
        self._reject_redirects(candidate)
        return candidate

    @staticmethod
    def _reject_redirects(path: Path) -> None:
        for component in (path, *path.parents):
            if component.is_symlink() or component.is_junction():
                raise ValueError("Symlinked or junction managed input path")
