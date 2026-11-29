"""Общий redirect-guard локаторов файлов артефактов (C2/C3).

Одна проверка для managed- и external-локаторов: symlink/junction в самом
компоненте или любом его предке отклоняются до чтения файла. Конкурентная
подмена после проверки — прежний принятый риск гонки (E05/C3), здесь не
закрывается.
"""

from __future__ import annotations

from pathlib import Path


def has_redirect(path: Path) -> bool:
    """Есть ли файловое перенаправление (symlink/junction) в самом пути или его предках."""
    return any(
        component.is_symlink() or component.is_junction() for component in (path, *path.parents)
    )
