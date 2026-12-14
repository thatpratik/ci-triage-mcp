from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .models import RunbookHit

TOKEN = re.compile(r"[a-z0-9][a-z0-9_\-]*[a-z0-9]|[a-z0-9]")
HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
STOPWORDS = frozenset(
    "a an and are as at be by for from has have in is it its of on or that the this to was were will with"
    " when what why how if not no do does did can".split()
)


GENERIC = frozenset(
    "error errors failed failure fail exception raise process completed exit run runs warning".split()
)
MIN_SCORE = 2.0


def tokenize(text: str) -> list[str]:
    return [t for t in TOKEN.findall(text.lower()) if t not in STOPWORDS]


@dataclass(frozen=True)
class Section:
    path: str
    heading: str
    text: str
    tokens: tuple[str, ...]


def split_sections(path: str, markdown: str) -> list[Section]:
    sections: list[Section] = []
    title = Path(path).stem
    heading = title
    body: list[str] = []

    def flush() -> None:
        text = "\n".join(body).strip()
        if text:
            sections.append(Section(path, heading, text, tuple(tokenize(f"{title} {heading} {heading} {text}"))))

    in_code = False
    for line in markdown.splitlines():
        if line.lstrip().startswith("```"):
            in_code = not in_code
        match = None if in_code else HEADING.match(line)
        if match:
            flush()
            heading = match.group(2).strip()
            if len(match.group(1)) == 1:
                title = heading
            body = []
        else:
            body.append(line)
    flush()
    return sections


class RunbookIndex:
    def __init__(self, sections: list[Section], k1: float = 1.5, b: float = 0.75) -> None:
        self.sections = sections
        self.k1 = k1
        self.b = b
        self.doc_freq: Counter[str] = Counter()
        for section in sections:
            self.doc_freq.update(set(section.tokens))
        self.avg_len = sum(len(s.tokens) for s in sections) / len(sections) if sections else 0.0

    @classmethod
    def from_dirs(cls, dirs: tuple[Path, ...]) -> tuple[RunbookIndex, list[str]]:
        sections: list[Section] = []
        problems: list[str] = []
        for directory in dirs:
            if not directory.is_dir():
                problems.append(f"{directory} is not a directory")
                continue
            for file in sorted(directory.rglob("*.md")):
                try:
                    text = file.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as exc:
                    problems.append(f"{file}: {type(exc).__name__}")
                    continue
                sections.extend(split_sections(str(file.relative_to(directory.parent)), text))
        return cls(sections), problems

    def _idf(self, term: str) -> float:
        n = len(self.sections)
        df = self.doc_freq.get(term, 0)
        return math.log(1 + (n - df + 0.5) / (df + 0.5))

    def search(
        self, query: str, limit: int = 3, max_quote_chars: int = 1200, min_score: float = MIN_SCORE
    ) -> list[RunbookHit]:
        terms = [t for t in tokenize(query) if t not in GENERIC] or tokenize(query)
        if not terms or not self.sections:
            return []
        scored: list[tuple[float, Section]] = []
        for section in self.sections:
            counts = Counter(section.tokens)
            length = len(section.tokens)
            score = 0.0
            for term in set(terms):
                tf = counts.get(term, 0)
                if not tf:
                    continue
                norm = tf * (self.k1 + 1) / (tf + self.k1 * (1 - self.b + self.b * length / (self.avg_len or 1)))
                score += self._idf(term) * norm
            if score >= min_score:
                scored.append((score, section))
        scored.sort(key=lambda item: item[0], reverse=True)
        hits: list[RunbookHit] = []
        for score, section in scored[:limit]:
            quote = section.text
            if len(quote) > max_quote_chars:
                quote = quote[:max_quote_chars].rsplit("\n", 1)[0] + "\n..."
            hits.append(RunbookHit(path=section.path, heading=section.heading, score=round(score, 3), quote=quote))
        return hits
