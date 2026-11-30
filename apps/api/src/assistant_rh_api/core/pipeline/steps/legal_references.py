"""Identify an indexed article by its legal text and number, or by its official ID."""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from assistant_rh_api.core.models.retrieval import LegalReference
from assistant_rh_api.core.pipeline.steps.legal_search import fold_legal_text
from assistant_rh_api.core.sources import ARTICLE_ID_PATTERN, article_id_from_url

_TEXT_KIND = r"\b(?:code|decret(?:-loi)?|loi|arrete|ordonnance|reglement|directive|traite|convention|charte|constitution|decision|cgfp)\b"
_LABEL = r"(?:articles?|art\.?)[ \t]+"
_CODE_PREFIX = r"(?:l[ \t]*\.?[ \t]*[op]|[aldpr])[ \t]*\.?[ \t]*\*?[ \t]*"
_NUMBER = rf"\b(?:{_CODE_PREFIX})?\d+(?:[ \t]*[-.][ \t]*\d+)*"
_NUMBER += r"(?:er|[ \t]*(?:bis|ter|quater|quinquies|sexies|septies|octies|nonies|decies|(?-i:[A-Z])))?\b"
_NUMBERS = rf"{_NUMBER}(?:(?:[ \t]*,[ \t]*|[ \t]+(?:et|ou)[ \t]+)(?:{_LABEL})?{_NUMBER})*"
_ARTICLE_NUMBERS = rf"(?:{_LABEL}|(?={_CODE_PREFIX})){_NUMBERS}"
_ARTICLE_ID = rf"\b{ARTICLE_ID_PATTERN}\b"
_ANNEX = r",[ \t]*(?=annexes?\b)"
# Keep qualifiers that identify the text, even when set off by a comma.
_TITLE_WORDS = rf"(?:\bn\.(?=\s*\d)|{_ANNEX}|[^\n.,:;!?()])+?"
_VERSION_LABEL = r"(?:(?:dans[ \t]+(?:la|sa)|en)[ \t]+)?\bversion(?:[ \t]*:[ \t]*|[ \t]+)"
_VERSION_PREFIX = rf"[ \t]*(?:(?:,[ \t]*)?(?:\([ \t]*)?{_VERSION_LABEL}|\([ \t]*)"
_VERSION_ID_PREFIX = r"`?(?:https://(?:www\.)?legifrance\.gouv\.fr(?::443)?/(?:[a-z_]+/)*)?"
_LINKED_VERSION = re.compile(rf"{_VERSION_PREFIX}{_VERSION_ID_PREFIX}(?P<identifier>{_ARTICLE_ID})", re.I)
_TITLE_END = (
    rf"(?=$|{_LINKED_VERSION.pattern}|(?!{_ANNEX})[\n.,:;!?()]"
    rf"|[ \t]+(?:et|ou|avec)[ \t]+(?:la[ \t]+)?{_VERSION_LABEL}{_VERSION_ID_PREFIX}{_ARTICLE_ID}"
    r"|\s+(?:et\s+(?:l[' ]|les?\s+)?articles?"
    r"|prevoi(?:t|ent)|dispos(?:e|ent)|precis(?:e|ent)|fix(?:e|ent)|s'appliqu(?:e|ent))\b)"
)
_TEXT_CONNECTOR = r"(?:du|de la|de l'|d')"
_AFTER_ARTICLE = re.compile(
    rf"(?P<numbers>{_ARTICLE_NUMBERS})[ \t]*(?:{_TEXT_CONNECTOR}[ \t]*|\([ \t]*)"
    rf"(?P<title>{_TEXT_KIND}(?:{_TITLE_WORDS})??){_TITLE_END}",
    re.I,
)
_BEFORE_ARTICLE = re.compile(
    rf"(?P<title>{_TEXT_KIND}(?:{_TITLE_WORDS})?)(?:[ \t]*\([a-z0-9 ]+\))?"
    rf"[ \t]*[:,][ \t]*(?P<numbers>{_ARTICLE_NUMBERS})",
    re.I,
)
_TEXT_NUMBER = re.compile(
    r"^((?:decret(?:-loi)?|loi(?: organique)?|arrete|ordonnance|reglement|directive|decision))\s+"
    r"(?:n[°o.]\s*)?(\d+(?:[-/]\d+)+)\b"
)
_TEXT_DATE = re.compile(r"^((?:decret|loi|arrete|ordonnance|decision)\s+du\s+\d{1,2}(?:er)?\s+\w+\s+\d{4})\b")


@dataclass(frozen=True, slots=True)
class ArticleCitation:
    number: str = ""
    title: str = ""
    identifier: str = ""
    title_first: bool = False
    cid: str = ""


def normalize_number(number: str) -> str:
    number = re.sub(rf"^{_LABEL}", "", fold_legal_text(number).strip())
    number = "".join(number.split()).upper()
    return "1" if number == "1ER" else re.sub(r"^[A-Z.*]+", lambda prefix: prefix[0].replace(".", ""), number)


def number_variants(number: str) -> tuple[str, ...]:
    """Look up the normalized and legacy spellings with equality on the number column."""
    if number == "1":
        return "1", "1er"
    if match := re.fullmatch(r"([A-Z]+)(.+)", number):
        prefix, tail = match.groups()
        spaced_suffix = re.sub(r"(?<=\d)([A-Z])$", r" \1", number)
        return number, f"{prefix}.{tail}", f"{prefix}. {tail}", f"{prefix} {tail}", spaced_suffix
    if match := re.fullmatch(r"([\d.-]+)([A-Z]+)", number):
        stem, suffix = match.groups()
        return number, f"{stem}{suffix.lower()}", f"{stem} {suffix.lower()}", f"{stem} {suffix}"
    return (number,)


def cited_articles(text: str) -> tuple[ArticleCitation, ...]:
    clean = fold_legal_text(text, lowercase=False).replace("’", "'").replace("**", "")
    citations: list[ArticleCitation] = []
    bound_identifiers: set[int] = set()
    after = tuple(_AFTER_ARTICLE.finditer(clean))
    after_ends = {match.end("numbers") for match in after}
    before = (
        match for match in _BEFORE_ARTICLE.finditer(clean)
        if match.end("numbers") not in after_ends
        and not re.match(rf"[ \t]+{_TEXT_CONNECTOR}", clean[match.end("numbers"):], re.I)
    )
    for matches, title_first in ((after, False), (before, True)):
        for match in matches:
            identifier = ""
            if version := _LINKED_VERSION.match(clean, match.end()):
                identifier = version["identifier"].upper()
                bound_identifiers.add(version.start("identifier"))
            citations.extend(
                ArticleCitation(normalize_number(number), match["title"], identifier, title_first)
                for number in re.findall(_NUMBER, match["numbers"], re.I)
            )
    citations.extend(
        ArticleCitation(identifier=match[0].upper())
        for match in re.finditer(_ARTICLE_ID, clean, re.I)
        if match.start() not in bound_identifiers
    )
    return tuple(dict.fromkeys(sorted(citations, key=lambda citation: not citation.identifier)))


def structured_articles(reference: dict) -> tuple[ArticleCitation, ...]:
    title = str(reference.get("title") or reference.get("titre") or "")
    if reference.get("decret_number"):
        title = f"décret n° {reference['decret_number']}"
    number = normalize_number(str(reference.get("number") or ""))
    identifier = article_id_from_url(str(reference.get("url") or ""))
    if identifier:
        return (ArticleCitation(number, identifier=identifier),)
    cid = str(reference.get("cid") or "").upper()
    if re.fullmatch(ARTICLE_ID_PATTERN, cid):
        return (ArticleCitation(number, cid=cid),)
    if number and title:
        return (ArticleCitation(number, title),)
    return cited_articles(f"{title}: {reference.get('complement') or ''}")


def _normalized_title(title: str) -> str:
    normalized = " ".join(fold_legal_text(title).replace("’", "'").split()).strip(" ,.:()")
    return re.sub(r"[ \t]*,[ \t]*", ", ", normalized)


def _matches_title(citation: ArticleCitation, title: str) -> bool:
    supplied = _normalized_title(citation.title)
    expected = _normalized_title(title)
    supplied = "code general de la fonction publique" if supplied == "cgfp" else supplied
    expected = "code general de la fonction publique" if expected == "cgfp" else expected
    if not supplied or not expected:
        return False
    supplied, *supplied_annex = re.split(r", (?=annexes?\b)", supplied, maxsplit=1)
    expected, *expected_annex = re.split(r", (?=annexes?\b)", expected, maxsplit=1)
    if supplied_annex != expected_annex:
        return False
    if supplied == expected:
        return True

    text_number = (_TEXT_NUMBER.fullmatch if citation.title_first else _TEXT_NUMBER.match)(supplied)
    if text_number and (expected_number := _TEXT_NUMBER.match(expected)):
        return text_number.groups() == expected_number.groups()

    # A date is only a fallback when the citation itself supplies no fuller title.
    date = _TEXT_DATE.fullmatch(supplied)
    return bool(date and (expected_date := _TEXT_DATE.match(expected)) and date[1] == expected_date[1])


def matches_numbered_article(citation: ArticleCitation, number: str, title: str) -> bool:
    return citation.number == normalize_number(number) and _matches_title(citation, title)


def resolve_article(citation: ArticleCitation, candidates: Sequence[LegalReference]) -> LegalReference | None:
    matches: dict[str, LegalReference] = {}
    for article in candidates:
        version = article_id_from_url(article.url)
        if not version or (citation.number and normalize_number(article.number) != citation.number):
            continue
        if citation.identifier:
            if citation.identifier != version:
                continue
        else:
            if not article.in_force:
                continue
            if citation.cid and citation.cid != article.cid:
                continue
            if not citation.cid and not citation.title:
                continue
        if citation.title and not _matches_title(citation, article.title):
            continue
        matches.setdefault(version, article)
    return next(iter(matches.values())) if len(matches) == 1 else None
