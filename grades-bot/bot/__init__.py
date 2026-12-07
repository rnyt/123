"""Telegram-бот для учёта оценок, ОКР и защиты лабораторных/практических работ."""

# До первого импорта aiogram: экономит ~90 МБ памяти (см. bot/lowmem.py).
try:
    from .lowmem import enable as _enable_low_memory
except ImportError:  # файл не загрузили на хостинг: бот запустится, но тяжелее
    print("⚠ Нет файла bot/lowmem.py — бот съест ~170 МБ и может не влезть в 128 МБ.", flush=True)
else:
    _enable_low_memory()

__version__ = "1.0.0"
