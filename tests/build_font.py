"""Rebuilds the MiSans subset embedded into signin cards.

The t2i service renders a detached HTML document, so the plugin cannot point it
at a font file on disk; the face has to travel inside the page. Shipping the
full 7.9 MB TTF would add ~10.5 MB of base64 to every signin request, so this
script keeps only the glyphs a card can actually display:

* every literal character in ``main.py`` (HTML template + UI strings),
* every name/alias in ``characters.json``,
* every string in ``songs.json`` when a local data pack is passed via
  ``--data-dir`` (song titles are Japanese),
* all GB2312 characters (common Simplified Chinese),
* all JIS X 0208 characters (Japanese song titles and names),
* CJK punctuation, kana and full-width forms.

Usage (from the plugin directory):

    pip install fonttools brotli
    python tests/build_font.py
    python tests/build_font.py --data-dir /path/to/plugin_data/astrbot_plugin_signin

Writes ``res/misans-subset.woff2`` and ``res/misans-subset.b64.txt``. The
base64 payload is ~1.8 MB instead of ~10.5 MB for the full TTF; missing glyphs
fall back to the system font stack, exactly like a normal webfont subset.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_FONT = ROOT / "MiSans-Medium.ttf"
OUTPUT_FONT = ROOT / "res" / "misans-subset.woff2"
OUTPUT_B64 = ROOT / "res" / "misans-subset.b64.txt"

# Files whose literal text can reach a card.
TEXT_SOURCES = (ROOT / "main.py", ROOT / "characters.json")

# Characters the UI draws itself: digits, Latin, ASCII punctuation, common
# symbols, plus the CJK/kana/full-width blocks a nickname or song title may
# introduce.
BASE_CHARACTERS = (
    "0123456789"
    "abcdefghijklmnopqrstuvwxyz"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    " .,:;!?'\"()[]{}/\\|-_=+*&%$#@~`^<>"
    "★☆♪♫✦✧▣◈▤●○◎※†‡§¶©®™°±×÷←→↑↓…—‘’“”"
)


def _walk(value: object, into: set[str]) -> None:
    if isinstance(value, str):
        into.update(value)
    elif isinstance(value, dict):
        for item in value.values():
            _walk(item, into)
    elif isinstance(value, list):
        for item in value:
            _walk(item, into)


def _gb2312_characters() -> set[str]:
    """All GB2312 hanzi (level 1 + level 2, 6763 characters)."""
    out: set[str] = set()
    for hi in range(0xB0, 0xF8):
        for lo in range(0xA1, 0xFF):
            try:
                out.add(bytes([hi, lo]).decode("gb2312"))
            except UnicodeDecodeError:
                continue
    return out


def _jis0208_characters() -> set[str]:
    """All JIS X 0208 characters, including level 2 kanji."""
    out: set[str] = set()
    for hi in range(0xA1, 0xFF):
        for lo in range(0xA1, 0xFF):
            try:
                out.add(bytes([hi, lo]).decode("euc_jp"))
            except UnicodeDecodeError:
                continue
    return out


def _collect_data_dir(data_dir: Path | None, into: set[str]) -> None:
    if data_dir is None:
        return
    songs_file = data_dir / "song" / "songs.json"
    if not songs_file.is_file():
        print(f"warning: {songs_file} not found; skipping song titles", file=sys.stderr)
        return
    try:
        payload = json.loads(songs_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"warning: could not read {songs_file}: {exc}", file=sys.stderr)
        return
    _walk(payload, into)


def collect_characters(data_dir: Path | None = None) -> set[str]:
    characters: set[str] = set(BASE_CHARACTERS)

    for source in TEXT_SOURCES:
        try:
            characters.update(source.read_text(encoding="utf-8"))
        except OSError as exc:
            print(f"warning: could not read {source}: {exc}", file=sys.stderr)

    _collect_data_dir(data_dir, characters)

    characters.update(_gb2312_characters())
    characters.update(_jis0208_characters())
    # Any punctuation / kana / full-width form the blocks above missed.
    characters.update(chr(code) for code in range(0x3000, 0x303F))
    characters.update(chr(code) for code in range(0x3040, 0x30FF))
    characters.update(chr(code) for code in range(0xFF00, 0xFF5F))
    return characters


def build(data_dir: Path | None = None) -> tuple[int, int, int]:
    try:
        from fontTools import subset
        from fontTools.subset import Options, Subsetter
    except ImportError:
        raise SystemExit("missing fonttools: pip install fonttools brotli")

    try:
        import brotli  # noqa: F401  (fontTools needs it to write WOFF2)
    except ImportError:
        raise SystemExit("missing brotli: pip install fonttools brotli")

    if not SOURCE_FONT.is_file():
        raise SystemExit(f"missing source font: {SOURCE_FONT}")

    characters = collect_characters(data_dir)
    text = "".join(sorted(characters))

    options = Options()
    options.layout_features = ["*"]
    options.name_IDs = ["*"]
    options.notdef_outline = True
    options.recalc_bounds = True
    options.recalc_timestamp = False
    options.drop_tables = ["DSIG"]

    font = subset.load_font(str(SOURCE_FONT), options)
    subsetter = Subsetter(options=options)
    subsetter.populate(text=text)
    subsetter.subset(font)
    font.flavor = "woff2"

    OUTPUT_FONT.parent.mkdir(parents=True, exist_ok=True)
    font.save(str(OUTPUT_FONT))

    encoded = base64.b64encode(OUTPUT_FONT.read_bytes()).decode("ascii")
    OUTPUT_B64.write_text(encoded, encoding="ascii")

    full_bytes = SOURCE_FONT.stat().st_size
    subset_bytes = OUTPUT_FONT.stat().st_size
    return len(text), subset_bytes, len(encoded), full_bytes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=os.environ.get("SIGNIN_DATA_DIR"),
        help="optional plugin_data/astrbot_plugin_signin directory with song/songs.json",
    )
    args = parser.parse_args()
    data_dir = Path(args.data_dir) if args.data_dir else None

    characters, subset_bytes, encoded_len, full_bytes = build(data_dir)
    print(f"{characters:,} characters -> {OUTPUT_FONT.name} ({subset_bytes:,} bytes)")
    print(f"base64 payload: {encoded_len:,} chars (~{encoded_len // 1024:,} KB per render)")
    print(f"full TTF: {full_bytes:,} bytes (base64 ~{full_bytes * 4 // 3 // 1024:,} KB)")
    print(f"reduction: {100 - encoded_len * 100 // (full_bytes * 4 // 3)}% smaller base64")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
