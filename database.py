"""
database.py — SQLite persistence for CareerBot.

Jobs are stored so searches are instant (served from DB) and background
refresh keeps the data fresh every 6 hours without blocking the user.
Tables: jobs, job_alerts, scrape_log
"""

import sqlite3
import json
import hashlib
import logging
from datetime import datetime, timedelta
from contextlib import contextmanager

logger = logging.getLogger(__name__)
DB_PATH = "careerbot.db"


def _conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def get_db():
    conn = _conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    """Create tables if they don't exist."""
    with get_db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS jobs (
            id          TEXT PRIMARY KEY,
            title       TEXT NOT NULL,
            company     TEXT NOT NULL,
            location    TEXT,
            role        TEXT,
            employment_type TEXT,
            work_mode   TEXT,
            company_type TEXT,
            salary_lpa  REAL,
            salary_text TEXT,
            source      TEXT,
            domain      TEXT,
            company_logo TEXT,
            application_link TEXT,
            description TEXT,
            experience  TEXT,
            posted_date TEXT,
            scraped_at  TEXT NOT NULL,
            is_active   INTEGER DEFAULT 1
        );

        CREATE INDEX IF NOT EXISTS idx_jobs_role     ON jobs(role);
        CREATE INDEX IF NOT EXISTS idx_jobs_location ON jobs(location);
        CREATE INDEX IF NOT EXISTS idx_jobs_company  ON jobs(company);
        CREATE INDEX IF NOT EXISTS idx_jobs_scraped  ON jobs(scraped_at);
        CREATE INDEX IF NOT EXISTS idx_jobs_active   ON jobs(is_active);

        CREATE TABLE IF NOT EXISTS job_alerts (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            email       TEXT NOT NULL,
            roles       TEXT NOT NULL,
            locations   TEXT NOT NULL,
            min_salary  REAL,
            created_at  TEXT NOT NULL,
            last_sent   TEXT,
            is_active   INTEGER DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS scrape_log (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            source      TEXT NOT NULL,
            jobs_found  INTEGER DEFAULT 0,
            duration_s  REAL,
            error       TEXT,
            ran_at      TEXT NOT NULL
        );
        """)
    logger.info("Database initialised at %s", DB_PATH)


def job_id(title: str, company: str) -> str:
    """Stable fingerprint used as primary key."""
    key = f"{title.lower().strip()}|{company.lower().strip()}"
    return hashlib.md5(key.encode()).hexdigest()


def upsert_jobs(jobs: list) -> int:
    """Insert new jobs; skip exact duplicates. Returns count of new rows."""
    now = datetime.utcnow().isoformat()
    new_count = 0
    with get_db() as conn:
        for job in jobs:
            jid = job_id(job.get("title", ""), job.get("company", ""))
            existing = conn.execute(
                "SELECT id FROM jobs WHERE id=?", (jid,)
            ).fetchone()
            if existing:
                # Refresh scraped_at so the job isn't purged as stale
                conn.execute(
                    "UPDATE jobs SET scraped_at=?, is_active=1 WHERE id=?",
                    (now, jid)
                )
            else:
                conn.execute("""
                    INSERT INTO jobs
                    (id, title, company, location, role, employment_type,
                     work_mode, company_type, salary_lpa, salary_text,
                     source, domain, company_logo, application_link,
                     description, experience, posted_date, scraped_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, (
                    jid,
                    job.get("title", ""),
                    job.get("company", ""),
                    job.get("location", ""),
                    job.get("role_matched", job.get("title", "")),
                    job.get("employment_type", "Full-time"),
                    job.get("work_mode", "On-site"),
                    job.get("company_type", ""),
                    job.get("salary_lpa"),
                    job.get("salary_text", "Not Disclosed"),
                    job.get("source", ""),
                    job.get("domain", ""),
                    job.get("company_logo"),
                    job.get("application_link", ""),
                    job.get("description", "")[:500],
                    job.get("experience", "Fresher"),
                    job.get("posted_date", datetime.utcnow().strftime("%Y-%m-%d")),
                    now,
                ))
                new_count += 1
    return new_count


def mark_stale(older_than_hours: int = 48):
    """Mark jobs not refreshed in the last N hours as inactive."""
    cutoff = (datetime.utcnow() - timedelta(hours=older_than_hours)).isoformat()
    with get_db() as conn:
        conn.execute(
            "UPDATE jobs SET is_active=0 WHERE scraped_at < ?", (cutoff,)
        )


def query_jobs(roles=None, locations=None, employment_types=None,
               work_modes=None, company_types=None,
               min_salary=None, salary_nd_ok=True,
               include_unpaid=True, limit=200) -> list:
    """
    Query the DB for matching jobs, applying all user filters.
    Returns list of dicts ordered by scraped_at desc.
    """
    clauses = ["is_active = 1"]
    params  = []

    if roles:
        role_clauses = []
        for r in roles:
            role_clauses.append("(LOWER(title) LIKE ? OR LOWER(role) LIKE ?)")
            params.extend([f"%{r.lower()}%", f"%{r.lower()}%"])
        clauses.append("(" + " OR ".join(role_clauses) + ")")

    if locations:
        loc_clauses = []
        for loc in locations:
            loc_clauses.append("LOWER(location) LIKE ?")
            params.append(f"%{loc.lower()}%")
        clauses.append("(" + " OR ".join(loc_clauses) + ")")

    if employment_types:
        et_clauses = " OR ".join(["employment_type=?" for _ in employment_types])
        clauses.append(f"({et_clauses})")
        params.extend(employment_types)

    if work_modes:
        wm_clauses = " OR ".join(["work_mode=?" for _ in work_modes])
        clauses.append(f"({wm_clauses})")
        params.extend(work_modes)

    if company_types:
        ct_clauses = " OR ".join(["company_type=?" for _ in company_types])
        clauses.append(f"({ct_clauses})")
        params.extend(company_types)

    if min_salary is not None:
        if salary_nd_ok:
            clauses.append("(salary_lpa IS NULL OR salary_lpa >= ?)")
        else:
            clauses.append("salary_lpa >= ?")
        params.append(min_salary)

    if not include_unpaid:
        clauses.append("NOT (employment_type='Internship' AND (salary_lpa IS NULL OR salary_lpa=0))")

    where = " AND ".join(clauses)
    sql   = f"SELECT * FROM jobs WHERE {where} ORDER BY scraped_at DESC LIMIT ?"
    params.append(limit)

    with get_db() as conn:
        rows = conn.execute(sql, params).fetchall()

    return [dict(r) for r in rows]


def get_db_stats() -> dict:
    with get_db() as conn:
        total   = conn.execute("SELECT COUNT(*) FROM jobs WHERE is_active=1").fetchone()[0]
        sources = conn.execute(
            "SELECT source, COUNT(*) as n FROM jobs WHERE is_active=1 GROUP BY source ORDER BY n DESC LIMIT 10"
        ).fetchall()
        last_scrape = conn.execute(
            "SELECT MAX(scraped_at) FROM jobs"
        ).fetchone()[0]
    return {
        "total_active_jobs": total,
        "top_sources":       [dict(r) for r in sources],
        "last_scraped":      last_scrape,
    }


def add_alert(email: str, roles: list, locations: list, min_salary=None) -> int:
    with get_db() as conn:
        cur = conn.execute("""
            INSERT INTO job_alerts (email, roles, locations, min_salary, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (
            email,
            json.dumps(roles),
            json.dumps(locations),
            min_salary,
            datetime.utcnow().isoformat()
        ))
        return cur.lastrowid


def get_active_alerts() -> list:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM job_alerts WHERE is_active=1"
        ).fetchall()
    alerts = []
    for r in rows:
        d = dict(r)
        d["roles"]     = json.loads(d["roles"])
        d["locations"] = json.loads(d["locations"])
        alerts.append(d)
    return alerts


def update_alert_sent(alert_id: int):
    with get_db() as conn:
        conn.execute(
            "UPDATE job_alerts SET last_sent=? WHERE id=?",
            (datetime.utcnow().isoformat(), alert_id)
        )


def log_scrape(source: str, jobs_found: int, duration_s: float, error: str = None):
    with get_db() as conn:
        conn.execute("""
            INSERT INTO scrape_log (source, jobs_found, duration_s, error, ran_at)
            VALUES (?,?,?,?,?)
        """, (source, jobs_found, duration_s, error, datetime.utcnow().isoformat()))