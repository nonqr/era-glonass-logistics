"""Локальные глифы MapLibre: без них text-field на карте не работает, а кириллица не отрисовывается."""
import re
from pathlib import Path

from fastapi.testclient import TestClient

STATIC = Path(__file__).resolve().parents[1] / "app" / "views" / "static"
FONT = "KlokanTech Noto Sans Regular"
RANGES = ["0-255", "256-511", "768-1023", "1024-1279", "8192-8447", "8448-8703"]


def _varint(data, i):
    result = shift = 0
    while True:
        byte = data[i]
        i += 1
        result |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return result, i


def _fields(data):
    i = 0
    while i < len(data):
        key, i = _varint(data, i)
        field, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(data, i)
        elif wire == 2:
            size, i = _varint(data, i)
            value, i = data[i:i + size], i + size
        else:
            raise ValueError(f"wire type {wire}")
        yield field, value


def _parse(path):
    """glyphs.proto: stacks(1) -> name(1), range(2), glyphs(3) -> id(1). Возвращает (шрифт, диапазон, id глифов)."""
    stack = next(v for f, v in _fields(path.read_bytes()) if f == 1)
    name = rng = None
    ids = set()
    for field, value in _fields(stack):
        if field == 1:
            name = value.decode()
        elif field == 2:
            rng = value.decode()
        elif field == 3:
            ids.add(next(v for f, v in _fields(value) if f == 1))
    return name, rng, ids


def test_glyph_ranges_are_valid_and_cover_cyrillic():
    for rng in RANGES:
        name, declared, ids = _parse(STATIC / "fonts" / FONT / f"{rng}.pbf")
        assert (name, declared) == (FONT, rng)
        assert ids and min(ids) >= int(rng.split("-")[0]) and max(ids) <= int(rng.split("-")[1])
    ids = _parse(STATIC / "fonts" / FONT / "1024-1279.pbf")[2]
    assert set(range(0x410, 0x450)) | {0x401, 0x451} <= ids          # А–я, Ё, ё
    assert {ord(c) for c in "0123456789.,-/°"} <= _parse(STATIC / "fonts" / FONT / "0-255.pbf")[2]
    assert ord("→") in _parse(STATIC / "fonts" / FONT / "8448-8703.pbf")[2]


def test_map_styles_use_local_glyphs_and_the_same_font():
    for script in ("app.js", "rfmap.js"):
        source = (STATIC / script).read_text(encoding="utf-8")
        assert "/static/fonts/{fontstack}/{range}.pbf" in source, script
        assert FONT in source, script
        # каждому symbol-слою с text-field задан text-font из локального набора
        layers = re.findall(r"addLayer\(\{[^;]*?type:\s*['\"]symbol['\"].*?\}\);", source, flags=re.S)
        assert layers and all("text-font" in layer for layer in layers), script
        assert not re.search(r"demotiles|openmaptiles|fonts\.google", source), script


def test_glyph_files_are_served_by_the_app(tmp_path, monkeypatch):
    from app import api, booking
    monkeypatch.setattr(booking, "DB_PATH", str(tmp_path / "static.db"))
    client = TestClient(api.app)
    reply = client.get(f"/static/fonts/{FONT.replace(' ', '%20')}/1024-1279.pbf")   # без авторизации, как и остальная статика
    assert reply.status_code == 200
    assert reply.content == (STATIC / "fonts" / FONT / "1024-1279.pbf").read_bytes()
