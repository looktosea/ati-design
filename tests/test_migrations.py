from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase

from ati.db.store import Store


class TestMigrationTransactions(TestCase):
    def test_failed_rebuild_leaves_schema_and_ledger_retriable(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "001_initial.sql").write_text(
                "CREATE TABLE records(value TEXT); INSERT INTO records VALUES ('old');",
                encoding="utf-8",
            )
            migration = root / "002_rebuild.sql"
            rebuild = """ALTER TABLE records RENAME TO old_records;
            CREATE TABLE records(value TEXT, version INTEGER);
            INSERT INTO records SELECT value, 2 FROM old_records;
            DROP TABLE old_records;"""
            migration.write_text(rebuild + "\nINSERT INTO missing_table VALUES (1);", encoding="utf-8")
            with closing(Store(f"sqlite:///{root / 'test.db'}")) as store:
                with self.assertRaisesRegex(sqlite3.OperationalError, "missing_table"):
                    store.migrate(root)
                self.assertEqual([row[1] for row in store.conn.execute("PRAGMA table_info(records)")], ["value"])
                self.assertEqual(store.conn.execute("SELECT * FROM records").fetchone()[0], "old")
                self.assertEqual([row[0] for row in store.conn.execute("SELECT version FROM schema_migration")],
                                 ["001_initial.sql"])
                migration.write_text(rebuild, encoding="utf-8")
                store.migrate(root)
                store.migrate(root)
                self.assertEqual(tuple(store.conn.execute("SELECT * FROM records").fetchone()), ("old", 2))
                self.assertEqual(store.conn.execute("SELECT COUNT(*) FROM schema_migration").fetchone()[0], 2)

    def test_concurrent_stores_apply_file_once(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "001_initial.sql").write_text(
                """CREATE TABLE records(value TEXT);
                CREATE TABLE history(value TEXT);
                CREATE TRIGGER add_history AFTER INSERT ON records BEGIN
                    INSERT INTO history VALUES ('prefix;');
                    INSERT INTO history VALUES (NEW.value);
                END;
                INSERT INTO records VALUES ('record');
                -- This optional comment has a semicolon;""",
                encoding="utf-8",
            )
            start = Barrier(2)
            url = f"sqlite:///{root / 'test.db'}"

            def migrate():
                with closing(Store(url)) as store:
                    start.wait(timeout=5)
                    store.migrate(root)

            with ThreadPoolExecutor(max_workers=2) as executor:
                workers = [executor.submit(migrate) for _ in range(2)]
                for worker in workers:
                    worker.result(timeout=10)
            with closing(Store(url)) as store:
                self.assertEqual([row[0] for row in store.conn.execute("SELECT value FROM history")],
                                 ["prefix;", "record"])
                self.assertEqual(store.conn.execute("SELECT COUNT(*) FROM schema_migration").fetchone()[0], 1)

    def test_script_cannot_commit_its_own_transaction(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "001_initial.sql").write_text(
                "CREATE TABLE records(value TEXT); -- leading comment\n COMMIT;",
                encoding="utf-8",
            )
            with closing(Store(f"sqlite:///{root / 'test.db'}")) as store:
                with self.assertRaisesRegex(sqlite3.OperationalError, "cannot manage"):
                    store.migrate(root)
                self.assertIsNone(store.conn.execute("SELECT name FROM sqlite_master WHERE name = 'records'").fetchone())
                self.assertEqual(store.conn.execute("SELECT COUNT(*) FROM schema_migration").fetchone()[0], 0)


class TestWriteRetries(TestCase):
    def test_rollback_journal_retries_commit_after_reader_releases_lock(self):
        from unittest.mock import patch

        with TemporaryDirectory() as directory:
            url = f"sqlite:///{Path(directory) / 'test.db'}"
            with closing(Store(url, timeout=0)) as writer, closing(Store(url, timeout=0)) as reader:
                writer.conn.execute("CREATE TABLE records(value TEXT)")
                reader.conn.execute("BEGIN")
                reader.conn.execute("SELECT * FROM records").fetchall()

                def insert():
                    writer.conn.execute("INSERT INTO records VALUES ('record')")

                with patch("ati.db.store.sleep", side_effect=lambda _: reader.conn.rollback()) as wait:
                    writer.write(insert)
                self.assertEqual(wait.call_count, 1)
                self.assertFalse(writer.conn.in_transaction)
                self.assertEqual(writer.conn.execute("SELECT COUNT(*) FROM records").fetchone()[0], 1)

    def test_unavailable_writer_stops_after_bounded_retries(self):
        from unittest.mock import patch

        with TemporaryDirectory() as directory:
            url = f"sqlite:///{Path(directory) / 'test.db'}"
            with closing(Store(url, timeout=0)) as locked, closing(Store(url, timeout=0)) as writer:
                locked.conn.execute("BEGIN IMMEDIATE")
                with patch("ati.db.store.sleep") as wait:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        writer.write(lambda: self.fail("contended transaction ran"))
                self.assertEqual(wait.call_count, 2)
                self.assertFalse(writer.conn.in_transaction)
