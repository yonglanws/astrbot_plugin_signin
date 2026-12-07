"""Tests for astrbot_plugin_signin SigninDatabase multi-thread close & lazy font cache."""

from __future__ import annotations

import asyncio
import importlib.util
import sqlite3
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace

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
        "astrbot_plugin_signin_main_test", PLUGIN_DIR / "main.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_signin_db_multithread_close_and_pragmas(tmp_path):
    mod = _load_signin_main()
    db = mod.SigninDatabase(tmp_path / "signin.db")

    main_conn = db._get_conn()
    assert main_conn.execute("PRAGMA cache_size").fetchone()[0] == -2048
    assert main_conn.execute("PRAGMA mmap_size").fetchone()[0] == 0

    opened_conns = [main_conn]
    lock = threading.Lock()
    barrier = threading.Barrier(4)

    def worker():
        c = db._get_conn()
        assert c.execute("PRAGMA cache_size").fetchone()[0] == -2048
        with lock:
            opened_conns.append(c)
        barrier.wait()

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(db._connections) == 5

    # Closing from main thread must close EVERY thread's connection!
    db.close()
    assert len(db._connections) == 0
    for c in opened_conns:
        closed_err = False
        try:
            c.execute("SELECT 1")
        except sqlite3.ProgrammingError:
            closed_err = True
        assert closed_err, "Expected SQLite connection from worker thread to be closed"


def test_signin_font_is_lazy_and_clears_on_terminate(tmp_path):
    mod = _load_signin_main()
    inst = mod.MyPlugin.__new__(mod.MyPlugin)
    inst.plugin_dir = tmp_path
    inst._font_path = tmp_path / "MiSans-Medium.ttf"
    inst._font_path.write_bytes(b"FAKEFONT" * 100)
    inst._font_cache_ttl = 0.05
    inst._font_cache_lock = threading.Lock()
    inst._font_b64_cache = ""
    inst._font_cache_expire_at = 0.0
    inst._font_evict_handle = None
    inst._stop_event = threading.Event()
    inst._bg_tasks = set()
    inst.db = mod.SigninDatabase(tmp_path / "signin.db")

    # Not loaded until accessed
    assert inst._font_b64_cache == ""

    async def scenario():
        val = inst.base64_font
        assert len(val) > 100
        assert inst._font_b64_cache == val
        await inst.terminate()
        assert inst._font_b64_cache == ""
        assert len(inst.db._connections) == 0

    asyncio.run(scenario())


def test_signin_font_prefers_bundled_subset(tmp_path):
    mod = _load_signin_main()
    inst = mod.MyPlugin.__new__(mod.MyPlugin)
    inst.plugin_dir = tmp_path
    inst._font_path = tmp_path / "MiSans-Medium.ttf"
    inst._font_path.write_bytes(b"FULLFONT")
    subset_dir = tmp_path / "res"
    subset_dir.mkdir()
    inst._font_subset_path = subset_dir / "misans-subset.b64.txt"
    inst._font_subset_path.write_text("U1VCU0VU\n", encoding="ascii")
    inst._font_cache_ttl = 60.0
    inst._font_cache_lock = threading.Lock()
    inst._font_b64_cache = ""
    inst._font_payload_format = ""
    inst._font_cache_expire_at = 0.0
    inst._font_evict_handle = None

    assert inst.base64_font == "U1VCU0VU"
    assert inst._font_payload_format == "woff2"

    async def scenario():
        assert await inst._get_font_src_async() == "data:font/woff2;base64,U1VCU0VU"

    asyncio.run(scenario())
