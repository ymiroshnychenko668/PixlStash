import sqlite3
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError

from pixlstash.corvus.app import open_device_vault
from pixlstash.corvus.rollback import TARGET, prepare_rollback


@pytest.fixture
def device(tmp_path):
    state, root = tmp_path / "state", tmp_path / "library"
    with open_device_vault(state, root) as vault:
        uuid = vault.library_uuid
    with sqlite3.connect(root / "vault.db") as db:
        db.execute("INSERT INTO corvus_library(library_id) VALUES ('scope')")
        db.execute(
            "INSERT INTO corvus_catalog_field VALUES ('scope','model','id','name','edited')"
        )
        db.execute(
            "INSERT INTO corvus_inventory_favourite VALUES ('issuer','owner','model','id','scope')"
        )
    return state, root, uuid


def test_rollback_reopen_and_retry_preserve_both_catalog_tables(device):
    state, root, uuid = device
    with pytest.raises(ValueError, match="registration"):
        prepare_rollback(state, root, str(uuid4()))
    with open_device_vault(state, root, uuid):
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            prepare_rollback(state, root, uuid)
    assert prepare_rollback(state, root, uuid) == "0150_corvus_inventory_favourites"
    assert prepare_rollback(state, root, uuid) == TARGET
    with sqlite3.connect(root / "vault.db") as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            TARGET,
        )
        assert (
            db.execute("SELECT * FROM corvus_rollback_catalog_field").fetchone()[-1]
            == "edited"
        )
        assert (
            db.execute("SELECT * FROM corvus_rollback_inventory_favourite").fetchone()[
                1
            ]
            == "owner"
        )
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    with open_device_vault(state, root, uuid):
        pass
    with sqlite3.connect(root / "vault.db") as db:
        assert db.execute("SELECT value FROM corvus_catalog_field").fetchone() == (
            "edited",
        )
        assert db.execute(
            "SELECT subject FROM corvus_inventory_favourite"
        ).fetchone() == ("owner",)
        assert not db.execute(
            "SELECT name FROM sqlite_master WHERE name GLOB 'corvus_rollback_*'"
        ).fetchall()


def test_rollback_conflict_leaves_both_tables_and_revision_intact(device):
    state, root, uuid = device
    path = root / "vault.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE corvus_rollback_catalog_field (existing_user_data TEXT)"
        )
    with pytest.raises(OperationalError, match="already another table|already exists"):
        prepare_rollback(state, root, uuid)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchone() == (
            "0150_corvus_inventory_favourites",
        )
        assert db.execute("SELECT value FROM corvus_catalog_field").fetchone() == (
            "edited",
        )
        assert db.execute(
            "SELECT subject FROM corvus_inventory_favourite"
        ).fetchone() == ("owner",)
        assert not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='corvus_rollback_inventory_favourite'"
        ).fetchone()
