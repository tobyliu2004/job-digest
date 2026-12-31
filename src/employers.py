"""Is this employer worth an email? (Separate from "is it a software job?")

relevance.py judges the ROLE. This judges the COMPANY, against the curated list
in config/employers.yaml: the bar is "at least as good a resume line as the
Capital One SWE internship already in hand". A listed company is guaranteed;
an `exclude:` company is never sent; anyone else goes to src/employer_judge.py.

WHY A LIST FIRST, AND A MODEL ONLY FOR THE REST

"Is Two Sigma better than Capital One?" is a stable judgement, and for the
companies that matter most the answer is known: those are listed, so they are
deterministic, free and never at the mercy of an API. The model covers the
long tail no list can enumerate (startups especially), once per company, with
its answer cached -- see employer_judge.py.

WHY EXACT MATCHING

Substring matching reads "Apple" into "Applied Materials" and "Epic" into
Epic Systems. Names are compared whole, after the same normalisation the dedup
keys use plus two extra steps -- dropping a "(...)" suffix and all spaces -- so
"D. E. Shaw & Co.", "DE Shaw" and "JPMorganChase"/"JP Morgan Chase" line up
without an alias apiece.

DROPPED JOBS ARE NOT REMEMBERED

Like relevance drops, main.py never stores these, so adding a company to the
YAML brings its currently-open postings back on the next run.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import yaml

from . import canonical

log = logging.getLogger(__name__)

EMPLOYERS_PATH = Path(__file__).resolve().parent.parent / "config" / "employers.yaml"

_PAREN = re.compile(r"\([^)]*\)")


def normalize(name: str) -> str:
    """'Susquehanna International Group (SIG)' -> 'susquehannainternational'."""
    return canonical.normalize_company(_PAREN.sub(" ", name or "")).replace(" ", "")


class Employers:
    """The compiled list. Construct via load()."""

    def __init__(self, cfg: dict | None = None):
        self.names: dict[str, str] = {}      # normalised key -> display name
        self.groups: dict[str, list[str]] = {}  # group -> display names, in order
        self.excluded: dict[str, str] = {}   # normalised key -> display name
        cfg = cfg or {}
        groups = cfg.get("employers") or {}
        for group, entries in groups.items():
            for name, aliases in self._entries(entries, f"employers.{group}"):
                self.groups.setdefault(group, []).append(name)
                for spelling in dict.fromkeys([name, *aliases]):
                    self._add(self.names, normalize(spelling), name, group)
        for name, aliases in self._entries(cfg.get("exclude"), "exclude"):
            for spelling in dict.fromkeys([name, *aliases]):
                key = normalize(spelling)
                if key in self.names:
                    # Listed AND vetoed is a contradiction; refuse rather than
                    # guess which one was meant.
                    raise ValueError(f"exclude: {name!r} is also listed as "
                                     f"{self.names[key]!r}")
                self._add(self.excluded, key, name, "exclude")

    @staticmethod
    def _entries(entries, where):
        for entry in entries or []:
            if isinstance(entry, str):
                yield entry, []
            elif isinstance(entry, dict) and len(entry) == 1:
                name, aliases = next(iter(entry.items()))
                yield name, aliases or []
            else:
                raise ValueError(f"{where}: bad entry {entry!r}")

    def _add(self, table: dict, key: str, name: str, group: str) -> None:
        if not key:
            raise ValueError(f"employers.{group}: {name!r} normalises to nothing")
        other = table.get(key)
        if other is not None and other != name:
            # Fail loudly: two entries claiming one name means one of them is a
            # typo, and silently keeping either would hide the other.
            raise ValueError(
                f"employers.{group}: {name!r} and {other!r} both normalise to {key!r}")
        table[key] = name

    def match(self, company: str) -> str:
        """The listed display name for this company, or '' if unlisted."""
        return self.names.get(normalize(company), "")

    def listed(self, job) -> bool:
        return bool(self.match(job.company))

    def is_excluded(self, company: str) -> bool:
        return normalize(company) in self.excluded


def load(path: Path = EMPLOYERS_PATH) -> Employers:
    with open(path) as fh:
        employers = Employers(yaml.safe_load(fh))
    log.info("Employer list: %d spellings of listed companies", len(employers.names))
    return employers
