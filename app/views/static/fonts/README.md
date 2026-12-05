# Локальные глифы MapLibre

Шрифт `KlokanTech Noto Sans Regular` (Google Noto, объединённый KlokanTech) в формате PBF-глифов MapLibre.
Источник: https://github.com/klokantech/klokantech-gl-fonts (имя шрифта по условиям репозитория менять нельзя).

Включены диапазоны: 0-255, 256-511, 768-1023, 1024-1279 (кириллица), 8192-8447, 8448-8703 (пунктуация, стрелки).
Символа «₽» (U+20BD) в наборе нет; на картах он не используется.
Подключение: `glyphs: location.origin + '/static/fonts/{fontstack}/{range}.pbf'` в `app.js` и `rfmap.js`.
Проверка: `tests/test_static_assets.py`.
