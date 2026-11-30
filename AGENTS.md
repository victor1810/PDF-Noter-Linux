# PDF Noter Linux — инструкции для агента

Независимый PDF-просмотрщик для **Debian/Ubuntu**. Репозиторий:
<https://github.com/victor1810/PDF-Noter-Linux>. Windows-версия живёт отдельно:
<https://github.com/victor1810/PDF-Noter>.

## Основные правила

- Проект независим: **не использовать код, бинарники, иконки или ресурсы PDF-XChange**. Публичный интерфейс proprietary-программы служит только источником требований.
- Лицензия **AGPL-3.0-or-later** (обязательна из-за PyMuPDF). PySide6 — LGPLv3, Tesseract — Apache 2.0.
- Отвечать и писать комментарии/доки по-русски; код и имена идентификаторов — по-английски.
- Не коммитить `.venv/`, `build/`, `dist/`, `__pycache__/`, `.pyc` — они уже в `.gitignore`.

## Структура

- `src/main.py` — точка входа.
- `src/pdfnoter/app.py` — QApplication, версия `0.6.0-linux`, несколько PDF из аргументов командной строки.
- `src/pdfnoter/main_window.py` — вкладки, меню, toolbar, действия, диалоги, источники изображений.
- `src/pdfnoter/viewer.py` — ядро просмотра: масштаб, компоновка, поиск, аннотации, OCR, перемещение страниц.
- `src/pdfnoter/document_ops.py`, `annotations.py` — операции над документом и аннотациями (кроссплатформенные).
- `src/pdfnoter/panels.py` — dock-панели; `set_viewer()` переключает панели при смене вкладки.
- `src/pdfnoter/image_import.py` — файлы, буфер обмена и **SANE** (`scanimage`).
- `src/pdfnoter/ocr.py` — Tesseract через PyMuPDF.
- `src/pdfnoter/theme.py` — светлая/тёмная/системная тема.
- `src/pdfnoter/camera_dialog.py` — Qt Multimedia (опциональный аддон).
- `tests/` — `unittest`, в том числе `test_linux_platform.py`.
- `docs/PDF-XChange-Viewer-parity.md` — карта совместимости и план улучшений.
- `PDF-Noter-Linux.spec`, `build_deb.sh`, `install.sh`, `run.sh` — сборка и запуск.

## Команды

```bash
./install.sh                       # .venv + pip install -r requirements.txt
./run.sh [file.pdf ...]            # запуск из исходников

# Тесты (обязательно offscreen, иначе нет QPA-платформы):
QT_QPA_PLATFORM=offscreen .venv/bin/python -m unittest discover -s tests -v

# Пакет:
./build_deb.sh
sudo apt install ./dist/pdf-noter_0.6.0_amd64.deb
```

Системные зависимости: `python3 python3-venv python3-pip dpkg-dev fakeroot`;
для OCR — `tesseract-ocr tesseract-ocr-rus`; для сканирования — `sane-utils`,
для сетевых МФУ HP дополнительно `hplip libsane-hpaio`; для Qt — `libxcb1
libxcb-cursor0 libxkbcommon-x11-0 libgl1 libegl1 libdbus-1-3 libfontconfig1
libxrender1`.

## Важные технические решения (не ломать без причины)

- **Отмена/повтор:** `QUndoStack` с полными байтовыми снимками документа (`_doc.tobytes()`), лимит 20; пустой новый документ — `b""`. Одна единица стека на вкладку, управляется через `QUndoGroup`.
- **Импорт изображений:** `QImage` → PNG-байты → `fitz.Pixmap(data)`. Форма `fitz.Pixmap(stream=...)` не работает на PyMuPDF 1.28.2. Размер страницы считается из DPI изображения/сканера, по умолчанию 150 dpi.
- **Сканирование:** только SANE. `scan_via_sane()` пробует `--mode Color` + `--resolution`, при отказе устройства повторяет с минимальными флагами и сбрасывает DPI, чтобы страница не получилась неверного размера. Устройства `hpaio:/net/...` получают понятную метку с IP-адресом. Настройка DPI хранится в QSettings, ключ `scanDpi` (72–1200, по умолчанию 300).
- **OCR:** невидимый текстовый слой, язык по умолчанию `rus+eng`. Ищет `tessdata` в `/usr/share/tesseract-ocr/...`, рядом с бинарником и в `tessdata/` проекта. Tesseract не открывает пути с кириллицей — `_ascii_path()` копирует данные в ASCII-кэш. Для кириллического текста шрифт подставляется через `_unicode_font()`; если файл шрифта не найден, используется стандартный `helv`.
- **Тема:** системная через Qt `colorScheme()`, GNOME `gsettings`, затем GTK `settings.ini`. Реестр Windows не используется.
- **Перемещение страниц:** `fitz.Document.move_page(pno, to)` означает «поставить перед страницей `to`», `-1` — после последней. Конечный индекс нужно преобразовать в `before`.
- **PyInstaller:** на Linux `upx=False`; пакет кладётся в `/opt/pdf-noter`, создаются `/usr/bin/pdf-noter` и `.desktop`. Архитектура берётся из `dpkg --print-architecture`.

## Тесты

- GUI-тесты запускаются с `QT_QPA_PLATFORM=offscreen`.
- Перед `window.close()` вызывайте `window._mark_clean()` или очищайте стеки отмены вкладок, иначе появится модальный диалог сохранения.
- Тесты OCR пропускаются, если языковые данные недоступны.
- `Document.reload_page()` удалён намеренно: он вызывал `AssertionError: refs_old=... m_internal_old=...`.

## Рабочий процесс

1. `git pull` перед началом работы.
2. Мелкие коммиты с осмысленными сообщениями; `git push` после завершения этапа.
3. Перед коммитом: `python -m compileall -q src tests` и полный прогон тестов.
4. Сборку `.deb` проверяйте на реальной Debian/Ubuntu-машине; на Windows её выполнить нельзя.
