"""Proactive recruiter discovery & cold outreach drafting for good companies + top matches.

Paces Hunter.io lookups to stay inside the free 50/month quota, strictly selects named recruiters or
hiring managers (confidence >= 75), tailors the resume, drafts a grounded cold email, and sends a
1-tap Approve & Send card to Telegram (preserving the human-in-the-loop safety rail)."""
import logging
import re
from datetime import datetime, timezone

from .. import config
from ..db import DB, now
from ..notify import telegram
from ..tailor.service import latest_resume, tailor
from .company import find_domain, norm_company
from .contacts import find_contacts, hunter_under_cap
from .draft import draft_outreach

log = logging.getLogger(__name__)
UNPAID = re.compile(r"\bunpaid\b", re.I)
CURATED_SOURCES = {"greenhouse", "lever", "ashby", "workday", "amazon"}


def watchlist_companies() -> set[str]:
    wl = config.WATCHLIST or {}
    names = {norm_company(s) for k in ("greenhouse", "lever", "ashby") for s in (wl.get(k) or [])}
    names |= {norm_company(e["company"]) for e in (wl.get("workday") or []) if e.get("company")}
    names.add("amazon")
    return names


def watchlist_domains() -> dict[str, str]:
    wl = config.WATCHLIST or {}
    out = {norm_company(e["company"]): e["domain"] for e in (wl.get("workday") or []) if e.get("company") and e.get("domain")}
    out["amazon"] = "amazon.com"
    return out


def is_watchlist(job: dict, wl: set[str]) -> bool:
    return job.get("source") in CURATED_SOURCES or norm_company(job.get("company", "")) in wl


def candidate_jobs(db: DB, limit: int = 10) -> list[dict]:
    cfg = config.SETTINGS.get("outreach", {}).get("auto_outreach", {})
    min_score = int(cfg.get("min_score", 85))
    wl_min = int(cfg.get("watchlist_min_score", 70))
    wl = watchlist_companies()

    rows = db.query(
        "select j.*, m.score, m.reasons, m.missing_skills, m.status from matches m join jobs j on j.id = m.job_id"
        " where m.status in ('new', 'shortlisted', 'tailored') and m.score >= ?"
        " order by m.score desc, j.first_seen desc limit 300",
        (min(min_score, wl_min),),
    )
    outreach_rows = db.query("select o.job_id, j.company from outreach o left join jobs j on j.id = o.job_id")
    seen_jobs = {r["job_id"] for r in outreach_rows if r.get("job_id")}
    seen_companies = {norm_company(r["company"]) for r in outreach_rows if r.get("company")}
    checked_companies = set((db.kv_get("hunter_checked", {}) or {}).keys())

    # Companies that already have a qualified Hunter contact don't need a new Hunter search.
    min_conf = int(cfg.get("min_confidence", 75))
    qualified_companies = {
        norm_company(r["company"])
        for r in db.query("select company from contacts where source = 'hunter' and name is not null and confidence >= ?",
                          (min_conf,))
        if r.get("company")
    }

    ranked = []
    for r in rows:
        comp_key = norm_company(r.get("company", ""))
        if not comp_key or r["id"] in seen_jobs or comp_key in seen_companies:
            continue
        if comp_key in checked_companies and comp_key not in qualified_companies:
            continue
        if UNPAID.search(f"{r.get('title', '')} {r.get('jd_text') or ''}"):
            continue
        wl_hit = is_watchlist(r, wl)
        if not wl_hit and r["score"] < min_score:
            continue
        if wl_hit and r["score"] < wl_min:
            continue
        tier = 2 if wl_hit else (1 if r.get("source") in ("simplify", "hn") else 0)
        ranked.append((tier, r["score"], len(r.get("jd_text") or ""), r))

    ranked.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    picked, seen = [], set()
    for _, _, _, r in ranked:
        k = norm_company(r["company"])
        if k in seen:
            continue
        seen.add(k)
        picked.append(r)
        if len(picked) >= limit:
            break
    return picked


def _existing_recruiter(db: DB, company: str, min_conf: int) -> dict | None:
    return db.one(
        "select * from contacts where company = ? and source = 'hunter' and name is not null and confidence >= ?"
        " order by confidence desc limit 1",
        (company, min_conf),
    )


def run(db: DB) -> dict:
    cfg = config.SETTINGS.get("outreach", {}).get("auto_outreach", {})
    if not cfg.get("enabled", True):
        return {"skipped": "disabled"}
    if not config.HUNTER_API_KEY:
        return {"skipped": "no hunter key"}

    today_key = f"proactive_drafts:{datetime.now(timezone.utc).date().isoformat()}"
    drafts_today = int(db.kv_get(today_key, 0) or 0)
    max_drafts = int(cfg.get("max_drafts_per_day", 2))
    min_conf = int(cfg.get("min_confidence", 75))
    if drafts_today >= max_drafts:
        return {"checked": 0, "drafted": 0, "reason": "daily draft cap reached"}

    checked, drafted, details = 0, 0, []
    wl_domains = watchlist_domains()
    for job in candidate_jobs(db, limit=12):
        if drafts_today >= max_drafts:
            break
        contact = _existing_recruiter(db, job["company"], min_conf)
        if not contact:
            if not hunter_under_cap(db):
                break
            known_domain = wl_domains.get(norm_company(job["company"]))
            if known_domain and not job.get("company_domain"):
                db.update("jobs", job["id"], {"company_domain": known_domain})
                job["company_domain"] = known_domain
            domain = job.get("company_domain") or find_domain(db, job["company"], job.get("url") or "")
            if not domain:
                continue  # don't spend a Hunter credit without a verified company domain
            checked += 1
            res = find_contacts(db, job["id"], limit=3, allow_role_inbox=False,
                                min_confidence=min_conf, only_people=True)
            saved = res.get("saved") or []
            contact = saved[0] if saved else None
            if not contact:
                continue

        if not latest_resume(db, job["id"]):
            tailor(db, job["id"])
        out = draft_outreach(db, job["id"], contact_id=contact["id"])
        if not out.get("drafts"):
            continue
        draft_row = db.get("outreach", out["drafts"][0])
        if draft_row:
            telegram.outreach_approval(job, contact, draft_row)
            drafts_today += 1
            drafted += 1
            db.kv_set(today_key, drafts_today)
            db.log("proactive", f"recruiter {contact.get('name')} ({contact.get('email')})", job["id"])
            details.append({"job_id": job["id"], "company": job["company"], "email": contact.get("email")})

    return {"checked": checked, "drafted": drafted, "items": details}


def run_task(db: DB, task: dict) -> dict:
    return run(db)
