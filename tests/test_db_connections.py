"""Tests for SQLite connection lifecycle in app.db and app.boards.store."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from app import db
from app.boards import store as boards_store
from app.config import settings


def test_with_connect_closes_connection_and_commits(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "hub.db")

    with db.connect() as conn:
        conn.execute(
            "INSERT INTO hub_state(key, value) VALUES(?, ?)",
            ("conn_test", "committed"),
        )

    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")

    assert db.get_hub_state("conn_test") == "committed"


def test_with_connect_rolls_back_on_exception_and_closes(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "hub.db")

    with pytest.raises(RuntimeError, match="boom"):
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO hub_state(key, value) VALUES(?, ?)",
                ("conn_test_rb", "should_rollback"),
            )
            raise RuntimeError("boom")

    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")

    assert db.get_hub_state("conn_test_rb") is None


def test_manual_connect_stays_open_until_close(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "hub.db")

    conn = db.connect()
    try:
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    finally:
        conn.close()

    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_boards_store_conn_closes_after_with_and_rolls_back(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "hub.db")

    with boards_store._conn() as conn:
        conn.execute(
            "INSERT INTO hub_state(key, value) VALUES(?, ?)",
            ("boards_conn_ok", "yes"),
        )

    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")

    assert db.get_hub_state("boards_conn_ok") == "yes"

    with pytest.raises(RuntimeError, match="boards_boom"):
        with boards_store._conn() as conn_rb:
            conn_rb.execute(
                "INSERT INTO hub_state(key, value) VALUES(?, ?)",
                ("boards_conn_rb", "no"),
            )
            raise RuntimeError("boards_boom")

    with pytest.raises(sqlite3.ProgrammingError):
        conn_rb.execute("SELECT 1")

    assert db.get_hub_state("boards_conn_rb") is None
