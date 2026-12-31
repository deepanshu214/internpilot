import logging

from . import filters, llm
from .config import SETTINGS
from .db import DB
from .match.score import score_jobs
from .models import Job, _norm, from_iso
from .notify import telegram
from .sources import fetch_all

log = logging.getLogger(__name__)
SOURCE_PRIORITY = {"greenhouse": 4, "lever": 4, "ashby": 4, "workday": 4, "amazon": 4, "simplify": 3, "hn": 3}


def _dedup_key(company: str, title: str) -> str:
    return f"{_norm(company)}|{_norm(title)}"


def _score_orphans(db: DB, settings=SETTINGS) -> int:
    """Recover any jobs inserted right before a crash/sleep that missed their match row."""
    rows = db.query("select j.* from jobs j left join matches m on m.job_id = j.id where m.job_id is null limit 50")
    if not rows:
        return 0
    jobs = [Job(source=r["source"], company=r["company"], title=r["title"], location=r.get("location") or "",
                url=r.get("url") or "", jd_text=r.get("jd_text") or "", posted_at=from_iso(r.get("posted_at")),
                remote=bool(r.get("remote"))) for r in rows]
    for db_row, r in zip(rows, score_jobs(jobs, settings)):
        db.upsert_match(db_row["id"], r["score"], r["reasons"], r["missing"], r["method"],
                        deadline=r["job"].extra.get("deadline"))
    return len(jobs)


def run_once(db: DB | None = None, settings=SETTINGS) -> dict:
    db = db or DB()
    _score_orphans(db, settings)
    fetched, counts = fetch_all(settings)
    # Only web links: a "javascript:" or "file:" URL from a scraped page must never reach the dashboard.
    kept = [j for j in fetched if j.title and j.url and j.url.lower().startswith(("https://", "http://"))
            and filters.keep(j, settings)]

    # Prefer curated ATS/BigTech boards and richer JDs when the same company+title appears across multiple boards.
    ranked_kept = sorted(
        kept,
        key=lambda j: (SOURCE_PRIORITY.get(j.source, 1), len(j.jd_text or "")),
        reverse=True,
    )
    unique, seen_ct = {}, set()
    for j in ranked_kept:
        ct = _dedup_key(j.company, j.title)
        if j.id in unique or (len(_norm(j.title)) >= 8 and ct in seen_ct):
            continue
        unique[j.id] = j
        seen_ct.add(ct)
    seen = db.existing_ids(list(unique))
    existing_ct = {
        _dedup_key(r["company"], r["title"])
        for r in db.query("select company, title from jobs")
    }
    new_jobs = [j for jid, j in unique.items()
                if jid not in seen and (len(_norm(j.title)) < 8 or _dedup_key(j.company, j.title) not in existing_ct)]
    log.info("fetched %d, kept %d, unique %d, new %d (llm: %s)",
             len(fetched), len(kept), len(unique), len(new_jobs), llm.available("score") or "none")

    for r in score_jobs(new_jobs, settings):
        db.insert_job(r["job"], r["embedding"])
        db.upsert_match(r["job"].id, r["score"], r["reasons"], r["missing"], r["method"],
                        deadline=r["job"].extra.get("deadline"))

    cfg = settings["match"]
    sent = []
    for row in db.pending_alerts(cfg["alert_threshold"], cfg["max_alerts_per_run"]):
        if telegram.alert(row):
            sent.append(row["id"])
    # Only mark as notified when it really reached your phone; console previews (no Telegram yet) don't count,
    # so the best matches are still delivered once you connect the bot.
    if telegram.enabled():
        db.mark_notified(sent)

    summary = {"fetched": len(fetched), "kept": len(kept), "new": len(new_jobs), "alerted": len(sent),
               "failed_sources": [k for k, v in counts.items() if v < 0]}
    db.log("run", str(summary))
    db.kv_set("last_discover", summary)
    return summary


def run_task(db: DB, task: dict) -> dict:
    return run_once(db)
