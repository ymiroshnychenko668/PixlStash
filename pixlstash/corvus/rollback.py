"""Prepare a stopped device catalog for the 0148 release."""

import argparse
from contextlib import ExitStack
from pathlib import Path

from alembic import command, op

TARGET = "0148_corvus_catalog"
SUPPORTED = {TARGET, "0149_corvus_catalog_fields", "0150_corvus_inventory_favourites"}


def restore_archived_table(table):
    """Called only with the fixed names in the two device migrations."""
    conn = op.get_bind()
    archive = "corvus_rollback_" + table.removeprefix("corvus_")
    if not conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (archive,)
    ).scalar():
        return False
    # pysqlite does not begin a transaction for DDL. Restore the rows and
    # advance the revision in the same transaction, even on a cold open.
    if not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
    op.rename_table(archive, table)
    return True


def downgrade_table(table):
    if op.get_context().config.attributes.get("corvus_rollback_0148"):
        op.rename_table(table, "corvus_rollback_" + table.removeprefix("corvus_"))
    else:
        op.drop_table(table)


def prepare_rollback(state_dir, root, vault_uuid):
    from pixlstash.corvus.app import registered_device_vault
    from pixlstash.database import create_configured_engine
    from pixlstash.hub.bootstrap import prevalidate_opened_library
    from pixlstash.services.restore.schema_upgrade import _alembic_config
    from pixlstash.trusted_sqlite import TrustedSQLiteLocation

    state_dir, root = Path(state_dir).resolve(), Path(root).resolve()
    if (
        not vault_uuid
        or not (state_dir / "hub.db").is_file()
        or not (root / ".corvus-device-vault").is_file()
    ):
        raise ValueError("Expected an existing registered device catalog and its UUID")

    with (
        registered_device_vault(state_dir, root, vault_uuid) as registration,
        ExitStack() as stack,
    ):
        library = registration.library
        path = library.vault_path
        guard = stack.enter_context(
            TrustedSQLiteLocation.open(path, require_trusted_owner=True)
        )
        engine = create_configured_engine(path)
        stack.callback(engine.dispose)
        with engine.begin() as conn:
            guard.verify_after_open()
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            prevalidate_opened_library(conn, library)
            previous = conn.exec_driver_sql(
                "SELECT version_num FROM alembic_version"
            ).scalar_one()
            if previous not in SUPPORTED:
                raise ValueError(f"Unsupported device catalog revision: {previous}")
            if previous != TARGET:
                config = _alembic_config()
                config.attributes.update(connection=conn, corvus_rollback_0148=True)
                command.downgrade(config, TARGET)
                current = conn.exec_driver_sql(
                    "SELECT version_num FROM alembic_version"
                ).scalar_one()
                if current != TARGET:
                    raise RuntimeError("Device catalog downgrade did not reach 0148")
            return previous


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--vault", required=True, type=Path)
    parser.add_argument("--vault-uuid", required=True)
    args = parser.parse_args()
    previous = prepare_rollback(args.state_dir, args.vault, args.vault_uuid)
    print(f"{args.vault_uuid}  {previous} -> {TARGET}")


if __name__ == "__main__":
    main()
