"""Screen seller names against the US Treasury OFAC sanctions lists.

The data is OFAC's public SDN list and its aliases (sdn.csv and alt.csv, from the Sanctions List
Service). The worker refreshes it every day, or by hand:

    uv run python -m maxx.compliance.sanctions refresh

Matching is deliberately generous: names are normalised (accents, punctuation, word order and
common company suffixes removed) and compared by shared words and by Jaro-Winkler similarity, so
"Acme Trading LLC" also finds "TRADING ACME". A match never rejects anyone by itself: it sends the
seller to a person, who clears or blocks them. If the list has never been loaded, nobody is
cleared; screening waits until it is.

The list is about 40,000 names. It is kept as one compressed text (0.8 MB), a name a line, and
searched as text, because a Durable Object has 128 MB of memory and may write 100,000 rows a day.
"""

from __future__ import annotations

import csv
import logging
import re
import sys
import time
import unicodedata
import zlib
from dataclasses import dataclass

import httpx2 as httpx
from sqlalchemy import delete, select

from maxx import audit, schema, storage
from maxx.config import settings

log = logging.getLogger(__name__)
VERSION_FLAG = "sanctions_loaded_at"
SUFFIXES = {
    "LTD",
    "LIMITED",
    "LLC",
    "LLP",
    "INC",
    "INCORPORATED",
    "CORP",
    "CORPORATION",
    "CO",
    "COMPANY",
    "GMBH",
    "AG",
    "SA",
    "SAS",
    "SARL",
    "SRL",
    "SPA",
    "BV",
    "NV",
    "PLC",
    "PTY",
    "OOO",
    "OAO",
    "ZAO",
    "PJSC",
    "JSC",
    "AO",
    "THE",
    "AND",
    "OF",
    "DE",
    "LA",
    "EL",
    "AL",
}


@dataclass(frozen=True)
class Hit:
    entry_id: str
    name: str
    program: str
    score: float

    def as_dict(self) -> dict:
        return {
            "entry_id": self.entry_id,
            "name": self.name,
            "program": self.program,
            "score": round(self.score, 3),
        }


def normalise(name: str) -> str:
    text = unicodedata.normalize("NFKD", name or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).upper()
    text = re.sub(r"[^A-Z0-9 ]+", " ", text)
    words = [w for w in text.split() if w not in SUFFIXES]
    return " ".join(sorted(words))


def _jaro_winkler(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    window = max(len(a), len(b)) // 2 - 1
    flags_a, flags_b = [False] * len(a), [False] * len(b)
    matches = 0
    for i, char in enumerate(a):
        for j in range(max(0, i - window), min(len(b), i + window + 1)):
            if not flags_b[j] and b[j] == char:
                flags_a[i] = flags_b[j] = True
                matches += 1
                break
    if not matches:
        return 0.0
    transpositions, k = 0, 0
    for i, char in enumerate(a):
        if flags_a[i]:
            while not flags_b[k]:
                k += 1
            if char != b[k]:
                transpositions += 1
            k += 1
    m = float(matches)
    jaro = (m / len(a) + m / len(b) + (m - transpositions / 2) / m) / 3
    prefix = 0
    for x, y in zip(a[:4], b[:4], strict=False):
        if x != y:
            break
        prefix += 1
    return jaro + prefix * 0.1 * (1 - jaro)


def _covered(words: list[str], other: list[str]) -> float:
    """How well every word of `words` is matched by some word of `other` (mean best match)."""
    return sum(max(_jaro_winkler(w, o) for o in other) for w in words) / len(words)


def similarity(query: str, entry: str) -> float:
    """How alike a screened name and a list entry are, from 0 to 1 (both normalised).

    Each word must match a word of the other name (spelling variants allowed), so one shared word
    ("TRADING") is not a match. A name of two or more words whose words all appear exactly in a
    listed name also counts, because leaving out a middle name is the easiest way to slip past
    screening. That over-flags common names, which is why a match goes to a person.
    """
    q, e = query.split(), entry.split()
    if not q or not e:
        return 0.0
    if len(q) == 1 or len(e) == 1:
        return _jaro_winkler(query, entry)
    contained = 1.0 if len(q) >= 2 and set(q) <= set(e) else 0.0
    return max(contained, min(_covered(q, e), _covered(e, q)))


def loaded() -> bool:
    if audit.flag(VERSION_FLAG) is None:
        return False
    # The flag can arrive with moved data that leaves the list itself to be downloaded again.
    with storage.get_store().engine.connect() as db:
        return db.execute(select(schema.sanctions_lists.c.id)).first() is not None


def screen(names: list[str]) -> list[Hit]:
    """Possible matches for any of these names, best first. Raises if the list is not loaded."""
    if not loaded():
        raise RuntimeError("The sanctions list has not been loaded yet.")
    with storage.get_store().engine.connect() as db:
        packed = db.execute(select(schema.sanctions_lists.c.names)).scalar()
    text = zlib.decompress(packed).decode()
    hits: dict[str, Hit] = {}
    for raw in names:
        query = normalise(raw)
        if len(query) < 3:
            continue
        for line in _candidates(query, text):
            norm, entry_id, name, program = line.split("\t")
            score = similarity(query, norm)
            if score >= settings.sanctions_threshold:
                best = hits.get(entry_id)
                if best is None or score > best.score:
                    hits[entry_id] = Hit(entry_id, name, program, score)
    return sorted(hits.values(), key=lambda h: -h.score)[:10]


def _candidates(query: str, text: str) -> set[str]:
    """The lines with a word that starts like one of the query's words."""
    found: set[str] = set()
    for start in {word[:4] for word in query.split()}:
        end = "" if len(start) == 4 else r"(?=[ \t])"
        found.update(re.findall(rf"^(?:[A-Z0-9]+ )*{start}{end}.*$", text, re.M))
    return found


# ---- loading -----------------------------------------------------------------------------------


def _clean(value: str) -> str:
    value = (value or "").strip()
    return "" if value == "-0-" else value


class _Packer:
    """Turns the two CSV files into the stored text a line at a time, never holding either whole."""

    def __init__(self):
        self.programs: dict[str, str] = {}
        self.seen: set[tuple[str, str]] = set()
        self.zip = zlib.compressobj()
        self.parts: list[bytes] = []

    def _add(self, entry_id: str, alias_id: str, name: str) -> None:
        norm = normalise(name)[:400]
        if norm and (entry_id, alias_id) not in self.seen:
            self.seen.add((entry_id, alias_id))
            fields = (norm, entry_id, name[:400], self.programs.get(entry_id, ""))
            line = "\t".join(re.sub(r"\s+", " ", field) for field in fields) + "\n"
            self.parts.append(self.zip.compress(line.encode()))

    def primary(self, line: str) -> None:
        """A line of sdn.csv."""
        record = next(csv.reader([line]), [])
        if len(record) >= 4 and record[0].strip().isdigit():
            entry_id = record[0].strip()
            self.programs[entry_id] = _clean(record[3])[:200]
            self._add(entry_id, "0", _clean(record[1]))

    def alias(self, line: str) -> None:
        """A line of alt.csv."""
        record = next(csv.reader([line]), [])
        if len(record) >= 4 and record[0].strip().isdigit():
            self._add(record[0].strip(), record[1].strip(), _clean(record[3]))

    def save(self, source: str) -> int:
        names = len(self.seen)
        if names < 10 and source == "ofac":
            raise RuntimeError("The downloaded sanctions list looks empty; keeping the old one.")
        packed = b"".join([*self.parts, self.zip.flush()])
        with storage.get_store().engine.begin() as db:
            db.execute(delete(schema.sanctions_lists))
            db.execute(schema.sanctions_lists.insert().values(id="ofac", names=packed))
        audit.set_flag(VERSION_FLAG, f"{int(time.time())}:{names}:{source}"[:200])
        audit.record("system", "sanctions.loaded", source, f"{names} names")
        return names


def load(sdn_csv: str, alt_csv: str, source: str = "file") -> int:
    packer = _Packer()
    for line in sdn_csv.splitlines():
        packer.primary(line)
    for line in alt_csv.splitlines():
        packer.alias(line)
    return packer.save(source)


async def _as_configured(url: str) -> str:
    return url


# Cloudflare's fetch cannot agree on encryption with OFAC's server; worker/entry.py asks it over a
# socket where the file is and puts that here.
file_address = _as_configured


async def refresh() -> int:
    """Download the current lists from OFAC and replace the stored one."""
    packer = _Packer()
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as http:
        for url, take in (
            (settings.sanctions_sdn_url, packer.primary),
            (settings.sanctions_alt_url, packer.alias),
        ):
            async with http.stream("GET", await file_address(url)) as answer:
                if answer.status_code != 200:
                    raise RuntimeError(f"OFAC download failed ({answer.status_code}).")
                async for line in answer.aiter_lines():
                    take(line)
    return packer.save("ofac")


def age_seconds() -> float | None:
    value = audit.flag(VERSION_FLAG)
    if not value or not loaded():
        return None
    return time.time() - int(value.split(":")[0])


if __name__ == "__main__":
    import asyncio

    if sys.argv[1:] != ["refresh"]:
        print("usage: python -m maxx.compliance.sanctions refresh")
        sys.exit(2)
    print(f"Loaded {asyncio.run(refresh())} OFAC names.")
