"""Case-by-case employer judgement for companies not on config/employers.yaml.

WHY THIS EXISTS

The employer list is Toby's own tier ranking, and it is guaranteed. But no
list enumerates every company worth applying to -- startups especially -- and
"is it at least as good as Capital One?" is a world-knowledge question a
model can answer. So every company that reaches the employer step with a
real SWE internship and is NOT on the list is judged here, once.

THE BAR IS STRICT ON PURPOSE

The digest is meant to be short. The prompt says "if unsure, NO": an obscure
company, a defense contractor, an industrial or insurance firm with no
engineering reputation is cut. A "yes" lands in its own labelled email
section with the model's reason, so a wrong call is visible and one line in
`exclude:` vetoes it for good.

STABILITY

Verdicts are cached in state/employer_verdicts.json, keyed by normalised name,
and never expire: the same company cannot be in Tuesday's digest and out of
Wednesday's. To re-judge one, delete its entry.

FAILURE NEVER BLOCKS THE DIGEST

No SDK, no key, API down, a refusal: the companies awaiting a verdict are
dropped FOR THIS RUN ONLY. Dropped postings are never stored as seen, so they
come back and are judged on the next run. Tier-list companies never touch
this module.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import employers

log = logging.getLogger(__name__)

VERDICTS_PATH = Path(__file__).resolve().parent.parent / "state" / "employer_verdicts.json"

# Company reputation is a knowledge question, and the volume is tiny (each
# company is judged once, ever), so the strongest default model is used.
MODEL = "claude-opus-5-5"

# Companies per request: one copy of the instructions shared by 40 names.
BATCH_SIZE = 40

# How many never-seen companies one scheduled run may judge. The first run
# after a cold cache would otherwise spend many minutes judging ~1,000
# companies inside the send window; the rest simply wait for the next run.
# `--judge-employers` ignores this to fill the cache in one go.
MAX_NEW_PER_RUN = 120

SOURCE_KEY = "employer_source"      # Job.extra: "list" | "judged"
REASON_KEY = "employer_reason"      # Job.extra: the judge's reason, for "judged"

_SYSTEM = """\
You decide which employers belong in a computer-science student's internship \
digest. The student already holds a Capital One Software Engineering \
internship offer. A company belongs ONLY if a Software Engineering internship \
there is AT LEAST as strong a resume signal as Capital One's SWE internship. \
The digest must stay short: when in doubt, the answer is no.

Answer "yes" only when the company CLEARLY meets one of these:
  1. A well-known quantitative trading, market-making or hedge fund firm \
recognised for technology.
  2. A large technology company widely known for its software engineering.
  3. A top AI company or startup with a real name: roughly a $1B+ valuation, \
top-tier investors, and a recognised engineering brand.
  4. A company whose SWE interns are paid at or above Capital One's level \
(about $50/hour or more) AND that is broadly recognised by recruiters.

Answer "no" for everything else, including: companies you do not confidently \
recognise; small or early startups without a notable reputation; defense \
contractors and government services firms; industrial, manufacturing, \
automotive, insurance, healthcare, retail and consulting companies whose \
engineering reputation is not their strength; regional or mid-size banks; \
universities, labs and non-profits; staffing agencies and job aggregators.

Calibration. These are the student's own rankings; every one is a "yes" \
(they are listed so you can place an unfamiliar company relative to them):
{anchors}

Capital One itself is the bar, not above it. Peers that are roughly level \
with Capital One rather than clearly at or above it (for example Target, \
Walmart, Wayfair, IBM, Intel, eBay, Zillow, Expedia, Cisco, Visa, Mastercard, \
American Express) were removed by the student: treat companies of that \
standing as "no".

Return a verdict for every company, by its index. Keep each reason under 12 \
words and specific (what the company is, why it clears or misses the bar)."""

_SCHEMA = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "verdict": {"type": "string", "enum": ["yes", "no"]},
                    "reason": {"type": "string"},
                },
                "required": ["index", "verdict", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["verdicts"],
    "additionalProperties": False,
}


class JudgeUnavailable(RuntimeError):
    """No SDK, no credentials, the API failed, or the model declined.

    Callers treat this as "those companies wait for the next run", never as a
    verdict: an unreachable API must not decide anything.
    """


def system_prompt(employer_list) -> str:
    groups = getattr(employer_list, "groups", {}) or {}
    anchors = "\n".join(f"  {group}: {', '.join(names)}" for group, names in groups.items())
    return _SYSTEM.format(anchors=anchors or "  (none)")


# --------------------------------------------------------------------------
# The API call
# --------------------------------------------------------------------------

def _client():
    try:
        import anthropic
    except ModuleNotFoundError as exc:
        raise JudgeUnavailable("the anthropic SDK is not installed") from exc
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        # A stored `ant auth login` profile can still authenticate locally; in
        # CI there is none, so this is the common "secret not set" case.
        log.warning("ANTHROPIC_API_KEY is not set; trying a stored auth profile")
    return anthropic.Anthropic()


def _judge_batch(client, companies: list[str], system: str, model: str) -> dict[str, tuple[str, str]]:
    import anthropic

    listing = "\n".join(f"{i}. {c}" for i, c in enumerate(companies))
    try:
        response = client.beta.messages.create(
            model=model,
            max_tokens=16000,
            system=system,
            output_config={
                "effort": "low",
                "format": {"type": "json_schema", "schema": _SCHEMA},
            },
            # On a policy decline the API re-runs the request on a fallback
            # model inside the same call, so one odd company name cannot cost
            # the whole batch.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=[{"role": "user", "content": listing}],
        )
    except anthropic.AuthenticationError as exc:
        raise JudgeUnavailable(f"authentication failed: {exc.message}") from exc
    except anthropic.RateLimitError as exc:
        raise JudgeUnavailable(f"rate limited: {exc.message}") from exc
    except anthropic.APIStatusError as exc:
        raise JudgeUnavailable(f"API error {exc.status_code}: {exc.message}") from exc
    except anthropic.APIConnectionError as exc:
        raise JudgeUnavailable(f"could not reach the API: {exc}") from exc
    except TypeError as exc:
        # The SDK resolves credentials lazily, so a missing key surfaces here.
        if "authentication" in str(exc).lower() or "api_key" in str(exc).lower():
            raise JudgeUnavailable("no credentials - set ANTHROPIC_API_KEY") from exc
        raise

    if response.stop_reason == "refusal":
        raise JudgeUnavailable("the model declined this batch")
    if response.stop_reason == "max_tokens":
        raise JudgeUnavailable("response truncated (max_tokens)")

    text = next((b.text for b in response.content if b.type == "text"), "")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise JudgeUnavailable(f"unparseable response: {exc}") from exc

    out: dict[str, tuple[str, str]] = {}
    for row in payload.get("verdicts", []):
        index = row.get("index")
        if isinstance(index, int) and 0 <= index < len(companies) \
                and row.get("verdict") in ("yes", "no"):
            out[companies[index]] = (row["verdict"], str(row.get("reason", ""))[:200])
    return out


def judge(companies: list[str], employer_list, *, model: str = MODEL,
          batch_size: int = BATCH_SIZE, client=None, progress=None) -> dict[str, tuple[str, str]]:
    """Judge companies. Returns {company: (verdict, reason)} for those answered.

    Raises JudgeUnavailable only if NOTHING could be judged; a failure after
    some batches succeeded returns what was answered (those are real verdicts
    worth caching) and logs the rest as deferred.
    """
    client = client or _client()
    system = system_prompt(employer_list)
    results: dict[str, tuple[str, str]] = {}
    for start in range(0, len(companies), batch_size):
        chunk = companies[start:start + batch_size]
        try:
            results.update(_judge_batch(client, chunk, system, model))
        except JudgeUnavailable:
            if not results:
                raise
            log.warning("Employer judge failed after %d verdicts; %d companies deferred",
                        len(results), len(companies) - start)
            break
        if progress:
            progress(min(start + batch_size, len(companies)), len(companies))
    return results


# --------------------------------------------------------------------------
# The cache
# --------------------------------------------------------------------------

class VerdictCache:
    """state/employer_verdicts.json: normalised name -> verdict record."""

    def __init__(self, path: Path = VERDICTS_PATH):
        self.path = Path(path)
        self.entries: dict[str, dict] = {}
        self.dirty = False
        if self.path.exists():
            try:
                self.entries = json.loads(self.path.read_text()).get("verdicts", {}) or {}
            except (json.JSONDecodeError, OSError) as exc:
                # Unreadable means "judge again", which costs cents -- never a
                # reason to fail the digest.
                log.error("Verdict cache %s unreadable (%s); starting empty", self.path, exc)

    def get(self, company: str) -> dict | None:
        return self.entries.get(employers.normalize(company))

    def put(self, company: str, verdict: str, reason: str, model: str) -> None:
        self.entries[employers.normalize(company)] = {
            "name": company, "verdict": verdict, "reason": reason, "model": model,
            "judged": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        }
        self.dirty = True

    def save(self) -> None:
        if not self.dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"count": len(self.entries), "verdicts": self.entries}
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(payload, fh, indent=1, sort_keys=True)
            os.replace(tmp, self.path)
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        self.dirty = False
        log.info("Saved %d employer verdicts to %s", len(self.entries), self.path)


# --------------------------------------------------------------------------
# The gate main.py filters through
# --------------------------------------------------------------------------

class EmployerGate:
    """listed -> keep; excluded -> drop; cached yes -> keep (judged); else drop.

    Call prepare() once with the role-filtered results, then use admit() as
    the per-job predicate.
    """

    def __init__(self, employer_list, cache: VerdictCache, *, enabled: bool = True,
                 judge_fn=judge, model: str = MODEL):
        self.employers = employer_list
        self.cache = cache
        self.enabled = enabled
        self.judge_fn = judge_fn
        self.model = model
        self.error = ""          # set when some companies could not be judged
        self.deferred = 0        # companies left without a verdict this run
        self.newly_judged = 0

    def pending(self, results) -> list[str]:
        """Unlisted, un-vetoed companies with no cached verdict, first spelling wins."""
        seen: dict[str, str] = {}
        for result in results:
            for job in result.jobs:
                company = job.company
                if (not company or self.employers.listed(job)
                        or self.employers.is_excluded(company) or self.cache.get(company)):
                    continue
                seen.setdefault(employers.normalize(company), company)
        return sorted(seen.values(), key=str.lower)

    def prepare(self, results, *, limit: int | None = MAX_NEW_PER_RUN, progress=None) -> None:
        if not self.enabled:
            return
        todo = self.pending(results)
        if not todo:
            return
        batch = todo if limit is None else todo[:limit]
        log.info("Employer judge: %d new compan%s to judge%s", len(todo),
                 "y" if len(todo) == 1 else "ies",
                 f" ({len(batch)} this run)" if len(batch) < len(todo) else "")
        try:
            verdicts = self.judge_fn(batch, self.employers, model=self.model, progress=progress)
        except JudgeUnavailable as exc:
            verdicts = {}
            self.error = str(exc)
        for company, (verdict, reason) in verdicts.items():
            self.cache.put(company, verdict, reason, self.model)
        self.newly_judged = len(verdicts)
        self.deferred = len(todo) - len(verdicts)
        if self.deferred and not self.error:
            self.error = "verdict limit reached for this run" if len(batch) < len(todo) \
                else "some companies got no verdict"
        if self.deferred:
            log.warning("Employer judge: %d compan%s deferred to the next run (%s)",
                        self.deferred, "y" if self.deferred == 1 else "ies", self.error)

    def admit(self, job) -> bool:
        if self.employers.listed(job):
            job.extra[SOURCE_KEY] = "list"
            return True
        if not self.enabled or self.employers.is_excluded(job.company):
            return False
        entry = self.cache.get(job.company)
        if entry and entry.get("verdict") == "yes":
            job.extra[SOURCE_KEY] = "judged"
            job.extra[REASON_KEY] = entry.get("reason", "")
            return True
        return False

    def failure_note(self) -> str:
        """One line for the email footer, or '' when every company was decided."""
        if not self.deferred:
            return ""
        return (f"Employer judge: {self.deferred} unlisted compan"
                f"{'y' if self.deferred == 1 else 'ies'} not judged yet ({self.error})")


def is_judged(job) -> bool:
    return job.extra.get(SOURCE_KEY) == "judged"
