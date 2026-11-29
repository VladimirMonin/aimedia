"""Автоматический offline-guard для дочерних Python-процессов тестов.

Интерпретатор импортирует `sitecustomize` при старте, если каталог `tests/offline`
есть в `PYTHONPATH`. Каталог добавляет `offline_policy.child_process_env()`, поэтому
любой Python-процесс, запущенный тестами, получает тот же сетевой guard, что и
сам pytest. Proxy-переменные удаляются здесь же, до импорта любого HTTP-клиента:
унаследованный proxy обходил guard через разрешённый loopback relay.

Ошибки импорта здесь не подавляются: молчаливый `sitecustomize` скрыл бы отказ
политики.
"""

import os

from offline_policy import ensure_socket_guard, scrub_proxy_env

scrub_proxy_env(os.environ)
ensure_socket_guard()
