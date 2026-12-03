"""Разбор PDF в отдельном коротком процессе — чтобы бот не разрастался в памяти.

pypdf при разборе берёт ~15 МБ, и Python не отдаёт их системе обратно: на хостинге со 128 МБ
рядом с туннелем это лишнее. Процесс-«работник» читает файл, возвращает результат и завершается —
вся его память освобождается. Протокол: на вход pickle (вид, адрес, данные, тип, сегодня),
на выход pickle ("ok", результат) или ("err", понятный текст).
"""

from __future__ import annotations

import pickle
import sys


def main() -> None:
    kind, url, data, ctype, today = pickle.loads(sys.stdin.buffer.read())
    from bot import source

    f = source.Fetched(url, data, ctype)
    try:
        result = source.read_schedule(f) if kind == "schedule" else source.read_changes(f, today)
        out = ("ok", result)
    except source.SourceError as exc:
        out = ("err", str(exc))
    sys.stdout.buffer.write(pickle.dumps(out))
    sys.stdout.buffer.flush()


if __name__ == "__main__":
    main()
