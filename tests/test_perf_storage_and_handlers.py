"""Tests for astrbot_plugin_signin SQLite indexes/pragmas, PIL close, atomic JSON, and offload."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import io
import json
import sqlite3
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace

from PIL import Image

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def _load_signin_main():
    if "astrbot" not in sys.modules:
        astrbot = ModuleType("astrbot")
        api = ModuleType("astrbot.api")
        api.logger = SimpleNamespace(
            info=lambda *a, **k: None,
            warning=lambda *a, **k: None,
            error=lambda *a, **k: None,
            debug=lambda *a, **k: None,
        )
        api.AstrBotConfig = dict
        event_mod = ModuleType("astrbot.api.event")
        event_mod.filter = SimpleNamespace(
            EventMessageType=SimpleNamespace(GROUP_MESSAGE=1, PRIVATE_MESSAGE=2, ALL=3),
            event_message_type=lambda *a, **k: (lambda fn: fn),
            command=lambda *a, **k: (lambda fn: fn),
        )
        event_mod.AstrMessageEvent = object
        event_mod.MessageEventResult = object
        star_mod = ModuleType("astrbot.api.star")

        class _Star:
            def __init__(self, context=None):
                self.context = context

        star_mod.Context = object
        star_mod.Star = _Star
        star_mod.register = lambda *a, **k: (lambda cls: cls)
        comp_mod = ModuleType("astrbot.api.message_components")

        sys.modules["astrbot"] = astrbot
        sys.modules["astrbot.api"] = api
        sys.modules["astrbot.api.event"] = event_mod
        sys.modules["astrbot.api.star"] = star_mod
        sys.modules["astrbot.api.message_components"] = comp_mod

    spec = importlib.util.spec_from_file_location(
        "astrbot_plugin_signin_perf_test", PLUGIN_DIR / "main.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_signin_db_indexes_pragmas_batch_migrate_and_daily_state(tmp_path):
    mod = _load_signin_main()
    db_path = tmp_path / "signin.db"

    # Pre-seed legacy redundant indexes to verify _init_database drops them cleanly
    raw = sqlite3.connect(db_path)
    raw.executescript(
        """
        CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, ctx_id TEXT NOT NULL, user_id TEXT NOT NULL, username TEXT DEFAULT '', last_checkin TEXT, total_checkins INTEGER DEFAULT 0, max_streak INTEGER DEFAULT 0, current_streak INTEGER DEFAULT 0, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE(ctx_id, user_id));
        CREATE TABLE checkin_history (id INTEGER PRIMARY KEY AUTOINCREMENT, user_ref INTEGER NOT NULL, checkin_date TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE(user_ref, checkin_date));
        CREATE TABLE daily_signin_state (id INTEGER PRIMARY KEY AUTOINCREMENT, user_ref INTEGER NOT NULL, signin_date TEXT NOT NULL, fortune_level TEXT, fortune_desc TEXT, fortune_color TEXT, yi_activity TEXT, ji_activity TEXT, song1_name TEXT, song1_name_cn TEXT, song1_cover_base64 TEXT, song1_difficulty_type TEXT, song1_difficulty_level INTEGER, song1_difficulty_label TEXT, song2_name TEXT, song2_name_cn TEXT, song2_cover_base64 TEXT, song2_difficulty_type TEXT, song2_difficulty_level INTEGER, song2_difficulty_label TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE(user_ref, signin_date));
        CREATE INDEX idx_user_ctx ON users(ctx_id, user_id);
        CREATE INDEX idx_daily_state_date ON daily_signin_state(user_ref, signin_date);
        """
    )
    raw.commit()
    raw.close()

    db = mod.SigninDatabase(db_path)
    try:
        conn = db._get_conn()
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert conn.execute("PRAGMA cache_size").fetchone()[0] == -2048
        assert conn.execute("PRAGMA mmap_size").fetchone()[0] == 0
        assert conn.execute("PRAGMA temp_store").fetchone()[0] == 1  # FILE
        assert conn.execute("PRAGMA journal_size_limit").fetchone()[0] == 67108864
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"

        indexes = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "idx_daily_state_signin_date" in indexes
        assert "idx_checkin_history_user_date" in indexes
        assert "idx_user_ctx" not in indexes
        assert "idx_daily_state_date" not in indexes

        # Batch JSON migration
        db.migrate_from_json(
            {
                "user_1": {
                    "1": {
                        "username": "Alice",
                        "last_checkin": "2026-11-28",
                        "checkin_history": ["2026-11-27", "2026-11-28"],
                    }
                },
                "user_2": {
                    "2": {
                        "username": "Bob",
                        "last_checkin": "2026-11-28",
                        "checkin_history": ["2026-11-28"],
                    }
                },
            }
        )
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM checkin_history").fetchone()[0] == 3

        # Lightweight song_id ref roundtrip
        db.save_daily_state(
            "user_1",
            "1",
            "Alice",
            {
                "fortune_level": "大吉",
                "song1_id": "101",
                "song1_name": "CompA",
                "song1_name_cn": "SongA",
                "song1_cover_base64": "",
                "song2_id": "202",
                "song2_name": "CompB",
                "song2_name_cn": "SongB",
                "song2_cover_base64": "",
            },
        )
        state = db.get_daily_state("user_1", "1")
        assert state["song1_id"] == "101"
        assert state["song1_cover_base64"] == ""
        assert state["song2_id"] == "202"

        # maybe_cleanup caches _last_cleanup_date in memory and preserves thread-local conn on same-day calls
        db.maybe_cleanup(365)
        conn_before = db._get_conn()
        meta_calls = 0
        orig_get_meta = db.get_meta

        def spy_get_meta(key):
            nonlocal meta_calls
            meta_calls += 1
            return orig_get_meta(key)

        db.get_meta = spy_get_meta
        db.maybe_cleanup(365)
        conn_after = db._get_conn()
        assert conn_after is conn_before
        assert meta_calls == 0

        # record_checkin + get_user_stats must preserve username (never wipe to '') and compute streaks accurately
        assert db.record_checkin("grp_x", "u_keep", "MikuUser") is True
        stats = db.get_user_stats("grp_x", "u_keep")
        assert stats["is_signed_today"] is True
        assert stats["total"] >= 1
        row = conn.execute(
            "SELECT username FROM users WHERE ctx_id='grp_x' AND user_id='u_keep'"
        ).fetchone()
        assert row["username"] == "MikuUser"
    finally:
        db.close()


def test_signin_atomic_json_pil_close_and_handler_offload_stop_event(tmp_path):
    mod = _load_signin_main()
    inst = mod.MyPlugin.__new__(mod.MyPlugin)
    inst.config = {"sign_in_command": "签到", "show_song_recommendation": False}
    inst.data_dir = tmp_path
    inst.data_file = tmp_path / "signin_data.json"
    inst.song_dir = tmp_path / "song"
    inst.character_name_map = {}
    inst.character_alias_map = {}
    inst.character_images = {"miku": {"ok": "", "yi": "", "ji": ""}}
    inst.character_cards = {"miku": []}
    inst.characters = ["miku"]
    inst.history_keep_days = 365
    inst._font_path = tmp_path / "missing.ttf"
    inst._font_cache_ttl = 60.0
    inst._font_cache_lock = threading.Lock()
    inst._font_b64_cache = ""
    inst._font_cache_expire_at = 0.0
    inst._font_evict_handle = None
    inst.db = mod.SigninDatabase(tmp_path / "signin.db")

    # 1. Atomic JSON save leaves no tmp files
    inst._ensure_data_file()
    inst._save_data({"ok": True})
    assert json.loads(inst.data_file.read_text(encoding="utf-8")) == {"ok": True}
    assert list(tmp_path.glob("*.tmp")) == []

    # 2. PIL compression & recompress succeed cleanly
    buf = io.BytesIO()
    with Image.new("RGBA", (300, 300), (120, 80, 200, 255)) as im:
        im.save(buf, format="PNG")
    raw_png = buf.getvalue()
    mime, comp = inst._compress_image(raw_png, max_size=128, quality=70, fmt="JPEG")
    assert mime == "image/jpeg" and len(comp) > 0
    b64_uri = f"data:image/png;base64,{base64.b64encode(raw_png).decode()}"
    out_uri = inst._recompress_image_url(b64_uri, target_kb=1)
    assert out_uri.startswith("data:image/jpeg;base64,")

    # 3. Async handlers offload DB to worker thread and call stop_event() on match
    db_threads: list[int] = []
    orig_set_nick = inst.db.set_nickname

    def spy_set_nick(*args):
        db_threads.append(threading.get_ident())
        return orig_set_nick(*args)

    inst.db.set_nickname = spy_set_nick

    class FakeEvent:
        def __init__(self, text: str):
            self.message_str = text
            self.stopped = False

        def get_sender_id(self):
            return "u100"

        def get_sender_name(self):
            return "Tester"

        def plain_result(self, text):
            return ("plain", text)

        def image_result(self, url):
            return ("image", url)

        def stop_event(self):
            self.stopped = True

    async def fake_html_render(*args, **kwargs):
        return b64_uri

    inst.html_render = fake_html_render

    async def scenario():
        main_tid = threading.get_ident()
        ev_nick = FakeEvent("设置签到昵称 小初音")
        results = [r async for r in inst.set_nickname_handler(ev_nick)]
        assert any("小初音" in r[1] for r in results)
        assert ev_nick.stopped is True
        assert db_threads and db_threads[-1] != main_tid

        # Unmatched message must NOT stop_event
        ev_other = FakeEvent("普通聊天")
        other_res = [r async for r in inst.listen_signin(ev_other)]
        assert other_res == []
        assert ev_other.stopped is False

        # Matched signin must handle and stop_event
        ev_sign = FakeEvent("签到")
        sign_res = [r async for r in inst.listen_signin(ev_sign)]
        assert any(r[0] == "image" for r in sign_res)
        assert ev_sign.stopped is True

    try:
        asyncio.run(scenario())
    finally:
        inst.db.close()
