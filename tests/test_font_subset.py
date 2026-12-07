"""Integrity checks for the bundled MiSans WOFF2 subset."""

from __future__ import annotations

import base64
import io
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1]
SUBSET_B64 = PLUGIN_DIR / "res" / "misans-subset.b64.txt"
FULL_FONT = PLUGIN_DIR / "MiSans-Medium.ttf"


def _decode_subset() -> bytes:
    encoded = SUBSET_B64.read_text(encoding="ascii").strip()
    return base64.b64decode(encoded, validate=True)


def test_subset_is_woff2_and_much_smaller_than_full_font():
    raw = _decode_subset()
    assert raw[:4] == b"wOF2"
    assert len(raw) < 2_500_000
    assert FULL_FONT.is_file()
    assert len(raw) < FULL_FONT.stat().st_size // 2


def test_subset_contains_card_glyphs():
    pytest.importorskip("fontTools.ttLib")
    from fontTools.ttLib import TTFont

    font = TTFont(io.BytesIO(_decode_subset()))
    cmap = font.getBestCmap()
    # UI copy, Latin/digits, Chinese nicknames, Japanese song titles, kana.
    for char in "签到今日运势歌曲推荐0123ABCabc昵称积分连续世界初音ミク僕恋廻":
        assert ord(char) in cmap, f"missing glyph: {char!r}"
