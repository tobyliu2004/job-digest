"""The employer judge: one verdict per company, cached, and never blocking.

No network here. `judge_fn` is replaced by a fake that records what it was
asked, so these tests pin the routing and failure behaviour, not the model.
"""

from __future__ import annotations

import json

import pytest

from src import employer_judge, employers
from src.employer_judge import EmployerGate, JudgeUnavailable, VerdictCache
from src.main import _digest_messages, filter_results
from src.models import Job, SourceResult

LIST = employers.Employers({
    "employers": {"tier_s": ["Jane Street"], "tier_1": ["Stripe"]},
    "exclude": ["Vetoed Inc"],
})


def job(company, title="Software Engineer Intern", n=1, **kw):
    return Job(company=company, title=title,
               apply_url=f"https://job-boards.greenhouse.io/{company.lower().replace(' ', '')}/jobs/{n}",
               source="repo", **kw)


class FakeJudge:
    def __init__(self, answers=None, fail=False):
        self.answers = answers or {}
        self.fail = fail
        self.calls: list[list[str]] = []

    def __call__(self, companies, employer_list, *, model, progress=None):
        self.calls.append(list(companies))
        if self.fail:
            raise JudgeUnavailable("API down")
        return {c: self.answers[c] for c in companies if c in self.answers}


def results(*jobs):
    return [SourceResult("repo", list(jobs))]


def gate(tmp_path, fake, **kw):
    return EmployerGate(LIST, VerdictCache(tmp_path / "v.json"), judge_fn=fake, **kw)


def run(g, res):
    g.prepare(res)
    kept, _ = filter_results(res, g.admit)
    return kept[0].jobs


def test_listed_company_needs_no_verdict(tmp_path):
    fake = FakeJudge()
    kept = run(gate(tmp_path, fake), results(job("Jane Street")))
    assert [j.company for j in kept] == ["Jane Street"]
    assert kept[0].extra["employer_source"] == "list"
    assert fake.calls == []


def test_yes_is_kept_and_tagged_no_is_dropped(tmp_path):
    fake = FakeJudge({"Tesla": ("yes", "top EV/AI eng brand"),
                      "Kimley-Horn": ("no", "civil engineering consultancy")})
    kept = run(gate(tmp_path, fake), results(job("Tesla"), job("Kimley-Horn")))
    assert [j.company for j in kept] == ["Tesla"]
    assert employer_judge.is_judged(kept[0])
    assert kept[0].extra["employer_reason"] == "top EV/AI eng brand"


def test_each_company_is_judged_once_across_runs(tmp_path):
    fake = FakeJudge({"Tesla": ("yes", "r")})
    g = gate(tmp_path, fake)
    run(g, results(job("Tesla", n=1), job("Tesla, Inc.", n=2)))
    g.cache.save()
    assert fake.calls == [["Tesla"]]          # spellings collapse to one ask

    fake2 = FakeJudge()
    kept = run(gate(tmp_path, fake2), results(job("Tesla", n=3)))
    assert fake2.calls == []                  # cache hit: no API call
    assert [j.company for j in kept] == ["Tesla"]


def test_exclude_beats_a_cached_yes(tmp_path):
    cache = VerdictCache(tmp_path / "v.json")
    cache.put("Vetoed Inc", "yes", "r", "m")
    fake = FakeJudge()
    g = EmployerGate(LIST, cache, judge_fn=fake)
    assert run(g, results(job("Vetoed Inc"))) == []
    assert fake.calls == []                   # vetoed companies are never asked about


def test_api_failure_defers_but_never_drops_tier_jobs(tmp_path):
    g = gate(tmp_path, FakeJudge(fail=True))
    kept = run(g, results(job("Jane Street"), job("Unknown Startup")))
    assert [j.company for j in kept] == ["Jane Street"]
    assert g.deferred == 1
    assert "API down" in g.failure_note()
    assert g.cache.entries == {}              # nothing cached, so retried next run


def test_per_run_cap_defers_the_rest(tmp_path):
    names = [f"Co {i:03}" for i in range(10)]
    fake = FakeJudge({n: ("no", "r") for n in names})
    g = gate(tmp_path, fake)
    g.prepare(results(*[job(n) for n in names]), limit=4)
    assert len(fake.calls[0]) == 4
    assert g.deferred == 6 and g.failure_note()


def test_disabled_judge_means_tier_list_only(tmp_path):
    fake = FakeJudge({"Tesla": ("yes", "r")})
    kept = run(gate(tmp_path, fake, enabled=False), results(job("Tesla"), job("Stripe")))
    assert [j.company for j in kept] == ["Stripe"]
    assert fake.calls == []


def test_cache_round_trips_and_survives_corruption(tmp_path):
    path = tmp_path / "v.json"
    cache = VerdictCache(path)
    cache.put("Tesla", "yes", "reason", "claude-opus-5-5")
    cache.save()
    data = json.loads(path.read_text())
    assert data["verdicts"]["tesla"]["verdict"] == "yes"
    assert VerdictCache(path).get("TESLA, Inc.")["reason"] == "reason"

    path.write_text("{not json")
    assert VerdictCache(path).entries == {}   # judge again; never crash the digest


def test_prompt_carries_the_tiers_as_anchors():
    prompt = employer_judge.system_prompt(LIST)
    assert "Jane Street" in prompt and "Stripe" in prompt
    assert "when in doubt, the answer is no" in prompt


# ---------------------------------------------------------------------------
# The email: judged rows get their own section, counted in the subject.
# ---------------------------------------------------------------------------

def judged(company, n=1, title="Software Engineer Intern"):
    j = job(company, title=title, n=n)
    j.extra.update(employer_source="judged", employer_reason=f"{company} reason")
    return j


def test_judged_section_renders_with_reason():
    part = _digest_messages([job("Stripe"), judged("Tesla")], [], "l", "Jan 2", "PM")[0]
    assert part.subject == "[Job Digest] 2 new postings - Jan 2 PM"
    assert "judged" in part.html and "Tesla reason" in part.html
    assert part.html.index("Direct Apply") < part.html.index("judged")
    assert "why: Tesla reason" in part.text


def test_judged_section_survives_splitting():
    jobs = [job("Stripe", title=f"SWE Intern {'x' * 80} {i}", n=i) for i in range(300)]
    jobs += [judged("Tesla", n=1000 + i, title=f"SWE Intern, Team {i}") for i in range(300)]
    parts = _digest_messages(jobs, [], "l", "Jan 2", "PM")
    assert len(parts) > 1
    assert sum(len(p.jobs) for p in parts) == 600
    assert sum(p.html.count("Tesla reason") for p in parts) == 300
