"""Tests for the email-enrichment DB surface: query, write, stat, migration."""

from __future__ import annotations

import sqlite3

import pytest

from api import db


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    db.close()
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "pindrop-test.db")
    yield
    db.close()


def _seed(job="job", queries=("q1",)):
    db.create_job(job, {}, True, list(queries), 0)


def biz(name, website="", email="", url=None):
    return {
        "name": name, "website": website, "email": email,
        "url": url or f"https://maps/{name}",
    }


class TestWebsitesToEnrich:
    def test_filters_website_and_existing_email(self, isolated_db):
        _seed()
        db.record_result("job", "q1", biz("A", website="https://a.com"))
        db.record_result("job", "q1", biz("B", website="https://b.com", email="x@b.com"))
        db.record_result("job", "q1", biz("C"))  # no website at all

        needing = db.websites_to_enrich("job")
        assert [r["website"] for r in needing] == ["https://a.com"]

        everything = db.websites_to_enrich("job", include_have_email=True)
        assert {r["website"] for r in everything} == {"https://a.com", "https://b.com"}

    def test_empty_job(self, isolated_db):
        _seed()
        assert db.websites_to_enrich("job") == []


class TestSetEmail:
    def test_single_batch_and_stats(self, isolated_db):
        _seed()
        db.record_result("job", "q1", biz("A", website="https://a.com"))
        db.record_result("job", "q1", biz("B", website="https://b.com"))
        rows = {r["website"]: r["id"] for r in db.websites_to_enrich("job")}

        db.set_result_email("job", rows["https://a.com"], "info@a.com",
                            "info@a.com,sales@a.com", "https://a.com/contact")
        assert db.count_with_email("job") == 1

        written = db.set_result_emails("job", [(rows["https://b.com"], "hi@b.com", "hi@b.com", "https://b.com")])
        assert written == 1
        assert db.count_with_email("job") == 2
        assert db.stats("job")["with_email"] == 2

        results = {r["website"]: r for r in db.fetch_results("job")}
        a = results["https://a.com"]
        assert a["email"] == "info@a.com"
        assert a["emails_all"] == "info@a.com,sales@a.com"
        assert a["email_source_url"] == "https://a.com/contact"

    def test_batch_empty_is_noop(self, isolated_db):
        _seed()
        assert db.set_result_emails("job", []) == 0

    def test_update_scoped_to_job(self, isolated_db):
        _seed("jobA")
        _seed("jobB")
        db.record_result("jobA", "q1", biz("A", website="https://a.com"))
        db.record_result("jobB", "q1", biz("A", website="https://a.com"))
        a_id = db.websites_to_enrich("jobA")[0]["id"]
        # Writing with jobB's id must not touch jobA's row.
        db.set_result_email("jobB", a_id, "leak@a.com")
        assert db.count_with_email("jobA") == 0


class TestMigration:
    def test_adds_email_columns_to_preexisting_db(self, tmp_path, monkeypatch):
        db.close()
        path = tmp_path / "old.db"
        # An old results table created before the enrichment columns existed.
        raw = sqlite3.connect(str(path))
        raw.executescript(
            "CREATE TABLE results (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "job_id TEXT, query TEXT, dedup_key TEXT, name TEXT, website TEXT, email TEXT);"
        )
        raw.execute(
            "INSERT INTO results (job_id, query, dedup_key, name, website, email) "
            "VALUES ('j','q','k','A','https://a.com','')"
        )
        raw.commit()
        raw.close()

        monkeypatch.setattr(db, "DB_PATH", path)
        db.close()
        conn = db.connect()
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(results)")}
        assert "emails_all" in cols
        assert "email_source_url" in cols
        # Pre-existing row survived and the new columns can be written.
        conn.execute("UPDATE results SET emails_all='info@a.com' WHERE dedup_key='k'")
        conn.commit()
        row = conn.execute("SELECT emails_all FROM results WHERE dedup_key='k'").fetchone()
        assert row["emails_all"] == "info@a.com"
        db.close()
