"""Run with: python -m unittest discover tests"""
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db
import scanner_core
from scraper import CraigslistPost

LONG_AGO = "2000-01-01 00:00:00"

OLD_SCHEMA = """
    CREATE TABLE users (
        id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL UNIQUE, token TEXT,
        token_expires TIMESTAMP, unsubscribe_token TEXT,
        last_digest_sent TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, name TEXT NOT NULL,
        region TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'sss', query TEXT NOT NULL,
        min_price INTEGER, max_price INTEGER, active INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, last_checked TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    );
    CREATE TABLE seen_posts (
        post_id TEXT PRIMARY KEY, title TEXT, price TEXT, url TEXT,
        neighborhood TEXT DEFAULT '', alert_id INTEGER,
        first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (alert_id) REFERENCES alerts(id) ON DELETE CASCADE
    );
    INSERT INTO users (id, email) VALUES (1, 'a@example.test'), (2, 'b@example.test');
    INSERT INTO alerts (id, user_id, name, region, query)
        VALUES (1, 1, 'Bikes', 'portland', 'bike'), (2, 2, 'Bikes', 'portland', 'bike');
    INSERT INTO seen_posts (post_id, title, price, url, neighborhood, alert_id, first_seen) VALUES
        ('p1', 'Red bike', '$100', 'https://example.test/p1', 'Lents', 1, '2026-01-02 03:04:05'),
        ('p2', 'Blue bike', '$200', 'https://example.test/p2', '', 1, '2026-01-03 03:04:05'),
        ('orphan', 'Gone', '$1', 'https://example.test/x', '', 99, '2026-01-01 00:00:00'),
        ('no-alert', 'Gone', '$1', 'https://example.test/y', '', NULL, '2026-01-01 00:00:00');
"""


def listings(*ids):
    return [CraigslistPost(i, f"Bike {i}", "$50", f"https://example.test/{i}", "", "") for i in ids]


class SharedListingsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patch in (
            mock.patch.object(db, "DB_PATH", os.path.join(tmp.name, "test.db")),
            mock.patch.object(scanner_core, "polite_delay"),
            mock.patch.object(scanner_core, "notify_new_posts"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def scan(self, *ids):
        with mock.patch.object(scanner_core, "scrape_listings", return_value=listings(*ids)) as scrape:
            scanner_core.scan_all_alerts()
        return scrape.call_count

    def add_user(self, email, *alerts):
        uid = db.create_user(email)
        return uid, [db.add_alert(uid, name, "portland", "sss", query) for name, query in alerts]

    def seen(self, alert_id):
        return sorted(p["post_id"] for p in db.get_posts_for_alert(alert_id))

    def digest(self, uid):
        found = db.get_digest_results_for_user(uid, LONG_AGO)
        return sorted(p["url"].rsplit("/", 1)[-1] for posts in found.values() for p in posts)

    def test_two_users_with_the_same_search_both_get_every_listing(self):
        db.init_db()
        a, (alert_a,) = self.add_user("a@example.test", ("Bikes", "bike"))
        b, (alert_b,) = self.add_user("b@example.test", ("Cheap bikes", "bike"))
        self.assertEqual(self.scan("p1", "p2", "p3"), 1, "identical searches are fetched once")
        for uid, alert in ((a, alert_a), (b, alert_b)):
            self.assertEqual(self.seen(alert), ["p1", "p2", "p3"])
            self.assertEqual(self.digest(uid), ["p1", "p2", "p3"])

    def test_rescanning_only_adds_new_listings(self):
        db.init_db()
        a, (alert,) = self.add_user("a@example.test", ("Bikes", "bike"))
        self.scan("p1")
        self.scan("p1", "p2")
        self.assertEqual(self.seen(alert), ["p1", "p2"])
        self.assertEqual([n["post_count"] for n in db.get_notifications_for_user(a)].count(1), 2)

    def test_one_user_with_overlapping_alerts_gets_a_listing_once_per_email(self):
        db.init_db()
        a, alerts = self.add_user("a@example.test", ("All bikes", "bike"), ("Bike p1", "bike p1"))
        self.scan("p1")
        self.assertEqual([self.seen(x) for x in alerts], [["p1"], ["p1"]])
        self.assertEqual(self.digest(a), ["p1"])

    def test_deleting_one_alert_keeps_the_other_users_listings(self):
        db.init_db()
        a, (alert_a,) = self.add_user("a@example.test", ("Bikes", "bike"))
        b, (alert_b,) = self.add_user("b@example.test", ("Bikes", "bike"))
        self.scan("p1")
        db.delete_alert(alert_a, a)
        self.assertEqual(self.seen(alert_b), ["p1"])

    def make_old_db(self):
        conn = sqlite3.connect(db.DB_PATH)
        conn.executescript(OLD_SCHEMA)
        conn.close()

    def test_migration_keeps_listings_and_does_not_announce_them_again(self):
        self.make_old_db()
        db.init_db()
        db.init_db()  # safe to run on every start
        rows = {p["post_id"]: p for p in db.get_posts_for_alert(1)}
        self.assertEqual(sorted(rows), ["p1", "p2"])
        self.assertEqual(
            [rows["p1"][k] for k in ("title", "price", "url", "neighborhood", "first_seen")],
            ["Red bike", "$100", "https://example.test/p1", "Lents", "2026-01-02 03:04:05"],
        )
        self.scan("p1", "p2", "p3")
        self.assertEqual([n["post_count"] for n in db.get_notifications_for_user(1)], [1])
        self.assertEqual(self.seen(2), ["p1", "p2", "p3"])

    def test_migration_backs_up_the_original_database_once(self):
        self.make_old_db()
        db.init_db()
        path = f"{db.DB_PATH}.before-shared-listings.bak"
        self.scan("p3")
        db.init_db()  # must not replace the backup with migrated data
        backup = sqlite3.connect(path)
        self.addCleanup(backup.close)
        self.assertEqual(backup.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        ids = [r[0] for r in backup.execute("SELECT post_id FROM seen_posts ORDER BY 1")]
        self.assertEqual(ids, ["no-alert", "orphan", "p1", "p2"])
        self.assertEqual(backup.execute("SELECT count(*) FROM users").fetchone()[0], 2)
        self.assertFalse(os.path.exists(f"{path}.partial"))

    def test_nothing_changes_if_the_backup_fails(self):
        self.make_old_db()
        with mock.patch.object(db, "_backup_db", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                db.init_db()
        conn = sqlite3.connect(db.DB_PATH)
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT count(*) FROM seen_posts").fetchone()[0], 4)

    def test_new_database_makes_no_backup(self):
        db.init_db()
        self.assertEqual([f for f in os.listdir(os.path.dirname(db.DB_PATH)) if ".bak" in f], [])

    def test_failed_migration_leaves_the_old_table_untouched(self):
        self.make_old_db()
        conn = db.get_connection()
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE seen_posts_new (x)")  # makes the rebuild fail
        conn.commit()
        with self.assertRaises(sqlite3.OperationalError):
            db._migrate_seen_posts(conn)
        self.assertFalse(conn.in_transaction)
        self.assertEqual(conn.execute("SELECT count(*) FROM seen_posts").fetchone()[0], 4)


if __name__ == "__main__":
    unittest.main()
