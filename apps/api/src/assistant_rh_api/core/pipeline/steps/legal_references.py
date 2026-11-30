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
# Stop at sentence punctuation while retaining the abbreviation "n." in text numbers.
_TITLE_WORDS = r"(?:\bn\.(?=\s*\d)|[^\n.,:;!?()])+?"
_TITLE_END = (
    r"(?=$|[\n.,:;!?()]|\s+(?:et\s+(?:l[' ]|les?\s+)?articles?"
    r"|prevoi(?:t|ent)|dispos(?:e|ent)|precis(?:e|ent)|fix(?:e|ent)|s'appliqu(?:e|ent))\b)"
)
_TEXT_CONNECTOR = r"(?:du|de la|de l'|d')"
_AFTER_ARTICLE = re.compile(
    rf"(?P<numbers>{_ARTICLE_NUMBERS})[ \t]*(?:{_TEXT_CONNECTOR}[ \t]*|\([ \t]*)"
    rf"(?P<title>{_TEXT_KIND}(?:{_TITLE_WORDS})?){_TITLE_END}",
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
    citations = [ArticleCitation(identifier=identifier.upper()) for identifier in re.findall(rf"\b{ARTICLE_ID_PATTERN}\b", clean, re.I)]
    after = tuple(_AFTER_ARTICLE.finditer(clean))
    after_ends = {match.end("numbers") for match in after}
    before = (
        match for match in _BEFORE_ARTICLE.finditer(clean)
        if match.end("numbers") not in after_ends
        and not re.match(rf"[ \t]+{_TEXT_CONNECTOR}", clean[match.end("numbers"):], re.I)
    )
    for matches, title_first in ((after, False), (before, True)):
        for match in matches:
            citations.extend(
                ArticleCitation(normalize_number(number), match["title"], title_first=title_first)
                for number in re.findall(_NUMBER, match["numbers"], re.I)
            )
    return tuple(dict.fromkeys(citations))


def structured_articles(reference: dict) -> tuple[ArticleCitation, ...]:
    title = str(reference.get("title") or reference.get("titre") or "")
    if reference.get("decret_number"):
        title = f"décret n° {reference['decret_number']}"
    number = normalize_number(str(reference.get("number") or ""))
    identifier = article_id_from_url(str(reference.get("url") or ""))
    cid = str(reference.get("cid") or "").upper()
    if not identifier and re.fullmatch(ARTICLE_ID_PATTERN, cid):
        identifier = cid
    if identifier or (number and title):
        return (ArticleCitation(number, title, identifier),)
    return cited_articles(f"{title}: {reference.get('complement') or ''}")


def _normalized_title(title: str) -> str:
    return " ".join(fold_legal_text(title).replace("’", "'").split()).strip(" ,.:()")


def _title_key(title: str) -> str:
    if re.match(r"^cgfp\b", title):
        return "code general de la fonction publique"
    if match := _TEXT_NUMBER.match(title):
        return f"{match[1]} {match[2]}"
    if match := _TEXT_DATE.match(title):
        return match[1]
    return title


def resolve_article(citation: ArticleCitation, candidates: Sequence[LegalReference]) -> LegalReference | None:
    matches: dict[str, LegalReference] = {}
    supplied = _normalized_title(citation.title)
    supplied_key = _title_key(supplied)
    qualified_title = not citation.title_first or bool(_TEXT_NUMBER.fullmatch(supplied) or _TEXT_DATE.fullmatch(supplied)) or supplied == "cgfp"
    for article in candidates:
        version = article_id_from_url(article.url)
        if not version or (citation.number and normalize_number(article.number) != citation.number):
            continue
        if citation.identifier:
            if citation.identifier != version:
                continue
        else:
            expected = _normalized_title(article.title)
            title_matches = supplied == expected or (qualified_title and supplied_key == _title_key(expected))
            if not article.in_force or not supplied or not title_matches:
                continue
        matches.setdefault(version, article)
    return next(iter(matches.values())) if len(matches) == 1 else None
