"""Direct Consideration newsletter: parsing real issues and applying Toby's rules.

Rules (2026-12-31): SWE-related INTERNSHIPS from any company, plus SWE/quant
programs from the Watchlist. New grad, PhD, PM, design, hardware dropped.
The fixtures are real issues with the per-subscriber footer cut off.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.main import _digest_messages, filter_results
from src.models import Job, SourceResult
from src.scrapers import direct_consideration as dc

FIXTURES = Path(__file__).parent / "fixtures" / "direct_consideration"


def issue(n):
    return (FIXTURES / f"issue_{n}.txt").read_text()


def kept(n):
    return {(j.company, j.title) for j in dc.jobs_from_issue(issue(n))}


def test_parser_reads_every_item():
    items = dc.parse_issue(issue("050"))
    assert len(items) == 9                     # 8 daily drops + 1 watchlist
    first = items[0]
    assert first["title"] == "Asana Summer 2027 SWE Internship"
    assert first["cohort"] == "Internship"
    assert first["link_text"] == "Apply to Asana"
    assert "Vancouver" in first["description"]
    assert items[-1]["section"] == "watchlist"


def test_issue_050_keeps_swe_internships_quant_dev_and_the_hrt_program():
    assert kept("050") == {
        ("Asana", "Asana Summer 2027 SWE Internship"),
        ("Smartsheet", "Smartsheet SWE Internship"),
        # Title says only "Quant"; the description says Quantitative Development.
        ("Akuna", "Akuna Capital Summer 2027 Quant Internship"),
        ("Hudson River Trading", "[Program] Hudson River Trading: Explore HRT"),
    }
    # Dropped: Disney PM, Amazon ASIC, Microsoft PhD research, and two new-grad roles.


def test_issue_055():
    assert kept("055") == {
        ("Tesla", "Tesla Summer 2027 SWE Internship"),
        ("eBay", "eBay SWE Internship"),
        ("Disney", "Disney AI Software Engineering Internship"),
        ("Tesla", "Tesla ML Software Engineering Internship"),
    }
    # Dropped: data analytics, PM, two security internships, three new-grad roles.


def test_issue_060_has_nothing_for_a_swe_intern():
    assert kept("060") == set()                # ML/AI, PM, product designer


def test_links_lose_the_newsletter_tracking():
    urls = {j.company: j.apply_url for j in dc.jobs_from_issue(issue("050"))}
    assert urls["Asana"] == "https://asana.com/jobs/apply/8443370"
    # Akuna puts the tag in the PATH.
    assert urls["Akuna"] == "https://akunacapital.com/careers/job/8021481/"


def test_rows_carry_a_note_and_the_curated_flag():
    job = next(j for j in dc.jobs_from_issue(issue("050")) if j.company == "Asana")
    assert job.source == dc.SOURCE
    assert job.extra[dc.CURATED_KEY] is True
    assert job.extra[dc.NOTE_KEY].startswith("Internship · Asana posted")


@pytest.mark.parametrize("title, cohort, expect", [
    ("Stripe Backend Engineering Internship", "Internship", True),
    ("Figma Software Engineer", "BS / MS Internship", True),
    ("Google SWE Role", "New Grad", False),
    ("Meta Research Internship", "PhD Internship", False),
    ("Notion Product Designer Internship", "Internship", False),
    ("Acme Infrastructure Security Internship", "Internship", False),
])
def test_rules(title, cohort, expect):
    item = {"section": "daily drops", "title": title, "cohort": cohort,
            "description": "", "link_text": "Apply to X", "url": "https://x.com/j/1"}
    assert (dc.to_job(item) is not None) == expect


def test_curated_jobs_skip_the_role_and_employer_filters():
    curated = dc.jobs_from_issue(issue("050"))
    other = Job("Nobody Inc", "Software Engineer Intern", "https://x.com/1", "repo")
    out, dropped = filter_results([SourceResult("x", curated + [other])], lambda j: False)
    assert out[0].jobs == curated and dropped == 1


def test_newsletter_rows_get_their_own_section():
    curated = dc.jobs_from_issue(issue("050"))
    tier = Job("Stripe", "Software Engineer Intern", "https://stripe.com/jobs/1", "repo")
    part = _digest_messages([tier] + curated, [], "l", "Jan 5", "PM")[0]
    assert part.subject == "[Job Digest] 5 new postings - Jan 5 PM"
    html = part.html
    assert html.index("Direct Apply") < html.index("From Direct Consideration")
    assert "Quantitative Development" in html     # the note line renders
    assert "From Direct Consideration" in part.text


def test_imap_date_is_locale_proof():
    from datetime import datetime
    assert dc._imap_date(datetime(2027, 1, 4)) == "04-Jan-2027"
