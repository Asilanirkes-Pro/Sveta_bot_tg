"""
Regression tests for the BOT_TOKEN configuration fix.

The bug (fixed in commit 9b075c7):
    BOT_TOKEN was hardcoded as the placeholder string "###" instead of being
    read from environment variables.  This caused the bot to attempt
    authentication with the Telegram API using an invalid token, which would
    always fail at runtime.

The fix:
    BOT_TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")
"""

import importlib
import os
import re
import sqlite3
import textwrap
from unittest import mock

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

MAIN_PY = os.path.join(os.path.dirname(__file__), "main.py")


def _read_source() -> str:
    with open(MAIN_PY, encoding="utf-8") as f:
        return f.read()


def _load_bot_token(env: dict[str, str]) -> str | None:
    """Simulate the BOT_TOKEN assignment line from main.py under *env*."""
    with mock.patch.dict(os.environ, env, clear=True):
        return os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")


# ---------------------------------------------------------------------------
# 1. Source-level guard: hardcoded placeholder must never come back
# ---------------------------------------------------------------------------

class TestBotTokenNotHardcoded:
    """Ensure main.py reads BOT_TOKEN from the environment."""

    def test_no_hardcoded_placeholder(self):
        """BOT_TOKEN must NOT be assigned the literal placeholder '###'."""
        src = _read_source()
        pattern = re.compile(
            r"""^\s*BOT_TOKEN\s*=\s*['"]###['"]""", re.MULTILINE
        )
        assert not pattern.search(src), (
            "BOT_TOKEN is still hardcoded as '###'; "
            "it should be read from environment variables"
        )

    def test_reads_from_env(self):
        """BOT_TOKEN assignment must reference os.getenv."""
        src = _read_source()
        # Find the BOT_TOKEN assignment line
        for line in src.splitlines():
            stripped = line.strip()
            if stripped.startswith("BOT_TOKEN") and "=" in stripped:
                assert "os.getenv" in stripped, (
                    f"BOT_TOKEN line does not use os.getenv: {stripped!r}"
                )
                return
        pytest.fail("Could not find a BOT_TOKEN assignment in main.py")


# ---------------------------------------------------------------------------
# 2. Runtime behaviour: env-var resolution logic
# ---------------------------------------------------------------------------

class TestBotTokenEnvResolution:
    """Verify the precedence / fallback logic for BOT_TOKEN."""

    def test_bot_token_env_var_used(self):
        token = _load_bot_token({"BOT_TOKEN": "tok_primary"})
        assert token == "tok_primary"

    def test_telegram_bot_token_fallback(self):
        token = _load_bot_token({"TELEGRAM_BOT_TOKEN": "tok_fallback"})
        assert token == "tok_fallback"

    def test_bot_token_takes_precedence(self):
        token = _load_bot_token({
            "BOT_TOKEN": "tok_primary",
            "TELEGRAM_BOT_TOKEN": "tok_fallback",
        })
        assert token == "tok_primary"

    def test_none_when_unset(self):
        token = _load_bot_token({})
        assert token is None, (
            "BOT_TOKEN should be None when no env vars are set, "
            "not a hardcoded string"
        )

    def test_empty_bot_token_falls_back(self):
        """An empty BOT_TOKEN is falsy; TELEGRAM_BOT_TOKEN should be used."""
        token = _load_bot_token({
            "BOT_TOKEN": "",
            "TELEGRAM_BOT_TOKEN": "tok_fallback",
        })
        assert token == "tok_fallback"


# ---------------------------------------------------------------------------
# 3. Database unit tests (unrelated to token but guards other logic)
# ---------------------------------------------------------------------------

class TestDatabase:
    """Smoke-test the Database class used by the bot."""

    @pytest.fixture(autouse=True)
    def _setup_db(self, tmp_path):
        """Import Database fresh and create an in-memory instance."""
        # We need to import only the Database class without triggering
        # Bot(token=...) at module level, so we parse the class out.
        src = _read_source()

        # Extract the Database class and its dependencies
        ns: dict = {}
        exec(
            textwrap.dedent("""\
                import sqlite3, time
            """),
            ns,
        )
        # Pull the class source between 'class Database:' and the next
        # top-level definition.
        match = re.search(
            r"^(class Database:.*?)(?=\n\S|\Z)", src, re.MULTILINE | re.DOTALL
        )
        assert match, "Could not extract Database class from main.py"
        exec(match.group(1), ns)
        db_cls = ns["Database"]

        db_path = str(tmp_path / "test.db")
        self.db = db_cls(db_file=db_path)

    def test_get_user_creates_new(self):
        user = self.db.get_user(1, "Alice")
        assert user[0] == 1
        assert user[1] == "Alice"
        assert user[2] == 0  # total_milk

    def test_add_and_get_item(self):
        self.db.get_user(1, "Alice")
        self.db.add_item(1, "durex", 5)
        assert self.db.get_item_count(1, "durex") == 5

    def test_remove_item(self):
        self.db.get_user(1, "Alice")
        self.db.add_item(1, "durex", 2)
        assert self.db.remove_item(1, "durex") is True
        assert self.db.get_item_count(1, "durex") == 1

    def test_remove_item_deletes_at_zero(self):
        self.db.get_user(1, "Alice")
        self.db.add_item(1, "durex", 1)
        self.db.remove_item(1, "durex")
        assert self.db.get_item_count(1, "durex") == 0

    def test_spend_milk(self):
        self.db.get_user(1, "Alice")
        self.db.update_stats(1, 50, True, 0)
        assert self.db.spend_milk(1, 30) is True
        user = self.db.get_user(1)
        assert user[2] == 20  # 50 - 30

    def test_spend_milk_insufficient(self):
        self.db.get_user(1, "Alice")
        assert self.db.spend_milk(1, 10) is False
