"""Тестовый пакет CLI-набора.

Позволяет `tests/cli` и `tests/integration` содержать файлы с одинаковым
basename (например, `test_recovery_receipt.py` карточки C1) без конфликта
top-level импорта pytest: модули этого каталога собираются как `cli.*`.
"""
