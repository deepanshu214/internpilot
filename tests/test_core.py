from datetime import datetime, timedelta, timezone

from worker import filters
from worker.config import SETTINGS
from worker.db import DB
from worker.match.score import heuristic_score
from worker.match.skills import find_skills, skill_gap
from worker.models import Job, clean_html


def job(title="Software Engineer Intern", location="Bengaluru, India", jd="", **kw):
    return Job(source="test", company="Acme", title=title, location=location, url="https://x", jd_text=jd, **kw)


def test_title_filter():
    assert filters.title_ok("Software Engineering Intern")
    assert filters.title_ok("Summer Internship - Backend")
    assert not filters.title_ok("Senior Software Engineer")
    assert not filters.title_ok("Software Engineer")
    assert not filters.title_ok("PhD Research Intern")
    assert not filters.title_ok("Internal Tools Engineer")
    assert filters.title_ok("Security Engineering Intern (Summer 2027)")


def test_location_and_freshness():
    assert filters.keep(job())
    assert not filters.keep(job(location="San Francisco, CA"))
    assert filters.keep(job(location="Remote", remote=True))
    assert not filters.keep(job(location="Remote in USA", remote=True))
    assert not filters.keep(job(location="San Francisco, CA; Remote in USA"))
    old = datetime.now(timezone.utc) - timedelta(days=SETTINGS["max_age_days"] + 5)
    assert not filters.keep(job(posted_at=old))


def test_dedup_id_normalizes():
    assert job(title="SWE Intern ").id == job(title="swe intern").id
    assert job(title="SWE Intern").id != job(title="ML Intern").id


def test_skill_matching_boundaries():
    assert find_skills("Experience with C++ and Postgres", ["C++", "PostgreSQL"]) == {"C++", "PostgreSQL"}
    assert find_skills("javascript developer", ["Java"]) == set()
    have, missing = skill_gap("We use Python, FastAPI, Kubernetes and Kafka. Go above and beyond!")
    assert {"Python", "FastAPI"} <= set(have)
    assert {"Kubernetes", "Kafka"} <= set(missing)
    assert "Go" not in missing


def test_heuristic_prefers_relevant_jd():
    good = job(jd="Backend intern: Python, FastAPI, PostgreSQL, Docker, REST APIs, network security, JWT. " * 5)
    bad = job(jd="iOS intern: Swift, Kotlin, Android, React, Angular, Ruby, PHP mobile apps. " * 5)
    assert heuristic_score(good, 0.5)[0] > heuristic_score(bad, 0.5)[0]


def test_clean_html():
    assert clean_html("&lt;p&gt;Hello &amp;amp; world&lt;/p&gt;") == "Hello & world"


def test_db_roundtrip(tmp_path, make_db):
    db = make_db()
    j = job()
    db.insert_job(j, None)
    db.insert_job(j, None)  # idempotent
    db.upsert_match(j.id, 90, ["r"], ["Kafka"], "heuristic")
    assert db.existing_ids([j.id, "nope"]) == {j.id}
    rows = db.pending_alerts(70, 10)
    assert len(rows) == 1 and rows[0]["score"] == 90
    db.mark_notified([j.id])
    assert db.pending_alerts(70, 10) == []


def test_alerts_without_telegram_stay_pending(make_db, monkeypatch):
    from worker import pipeline
    from worker.notify import telegram
    db = make_db()
    j = job(jd="Python FastAPI PostgreSQL Docker backend intern")
    monkeypatch.setattr(pipeline, "fetch_all", lambda s: ([j], {}))
    monkeypatch.setattr(pipeline, "score_jobs", lambda jobs, s: [
        {"job": x, "score": 90, "reasons": ["r"], "missing": [], "method": "heuristic", "embedding": None} for x in jobs])
    monkeypatch.setattr(telegram, "enabled", lambda: False)
    monkeypatch.setattr(telegram, "send", lambda *a, **k: True)
    pipeline.run_once(db)
    assert len(db.pending_alerts(70, 10)) == 1          # printed, not delivered → still pending
    monkeypatch.setattr(telegram, "enabled", lambda: True)
    monkeypatch.setattr(pipeline, "fetch_all", lambda s: ([], {}))
    pipeline.run_once(db)
    assert db.pending_alerts(70, 10) == []              # delivered once Telegram is connected


def test_score_orphans_recovers_missing_match_with_existing_id(make_db):
    from worker.pipeline import _score_orphans
    db = make_db()
    db.execute("insert into jobs (id, source, company, title, location, remote, url, jd_text, first_seen) "
               "values (?,?,?,?,?,?,?,?,?)",
               ("legacy-id-1", "gmail:linkedin", "Acme", "Security Intern", "India", 0,
                "https://acme.com/1", "Python network security", "2026-12-01T00:00:00+00:00"))
    assert _score_orphans(db) == 1
    m = db.get("matches", "legacy-id-1", key="job_id")
    assert m is not None and m["score"] >= 0


def test_filters_exclude_unpaid_spam_and_non_tech():
    assert not filters.keep(job(title="SEO Intern"))
    assert not filters.keep(job(title="WordPress Developer Intern"))
    assert not filters.keep(Job("internshala", "College KakshA", "Cyber Security Intern", "India", "https://x/1",
                               "Python", extra={"is_internship": True}))
    assert not filters.keep(Job("internshala", "RealCo", "Backend Development", "India", "https://x/2",
                               "Python. Stipend: Unpaid", extra={"is_internship": True}))


def test_pipeline_dedups_cross_board_and_caps_stub_jds(make_db, monkeypatch):
    from worker import llm, pipeline
    from worker.notify import telegram
    db = make_db()
    li = Job("jobspy:linkedin", "PayPal", "Cyber Security Engineer - Intern", "Bengaluru, India",
             "https://linkedin.com/jobs/1", "Python security " * 20)
    wd = Job("workday", "PayPal", "Cyber Security Engineer - Intern", "Bengaluru; Chennai, India",
             "https://paypal.wd1.myworkdayjobs.com/1", "Python security intrusion detection " * 25)
    stub = Job("gmail:linkedin", "StubCo", "AI/ML Intern", "India", "https://linkedin.com/jobs/2", "AI/ML Intern")
    monkeypatch.setattr(pipeline, "fetch_all", lambda s: ([li, wd, stub], {}))
    monkeypatch.setattr(telegram, "send", lambda *a, **k: True)
    monkeypatch.setattr(llm, "available", lambda *a, **k: "groq_small")
    monkeypatch.setattr(llm, "chat_json", lambda *a, **k: {"score": 98, "reasons": ["fit"], "missing_skills": []})
    pipeline.run_once(db)
    rows = db.query("select j.source, j.company, m.score from jobs j join matches m on m.job_id=j.id order by j.company")
    assert len(rows) == 2
    assert rows[0]["company"] == "PayPal" and rows[0]["source"] == "workday"
    assert rows[1]["company"] == "StubCo" and rows[1]["score"] < SETTINGS["match"]["hot_threshold"]
