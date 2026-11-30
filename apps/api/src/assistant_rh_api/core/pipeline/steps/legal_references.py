"""Identify an indexed article by its legal text and number, or by its official ID."""

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from assistant_rh_api.core.models.retrieval import LegalReference
from assistant_rh_api.core.pipeline.steps.legal_search import fold_legal_text
from assistant_rh_api.core.sources import public_source_url

_ARTICLE_ID = r"(?:LEGIARTI|JORFARTI)[0-9]{12}"
_LEGI_HOSTS = ("www.legifrance.gouv.fr", "legifrance.gouv.fr")
_ARTICLE_ROUTES = ("codes/article_lc", "loda/article_lc", "jorf/article_jo", "codes/id", "loda/id", "jorf/id")
_ARTICLE_PATH = re.compile(rf"/(?:{'|'.join(_ARTICLE_ROUTES)})/({_ARTICLE_ID})/?")
_TEXT_KIND = r"\b(?:code|decret(?:-loi)?|loi|arrete|ordonnance|reglement|directive|traite|convention|charte|constitution|decision|cgfp)\b"
_LABEL = r"(?:articles?|art\.?)[ \t]+"
_CODE_PREFIX = r"(?:l[ \t]*\.?[ \t]*[op]|[aldpr])[ \t]*\.?[ \t]*\*?[ \t]*"
_NUMBER = rf"\b(?:{_CODE_PREFIX})?\d+(?:[ \t]*[-.][ \t]*\d+)*"
_NUMBER += r"(?:er|[ \t]*(?:bis|ter|quater|quinquies|sexies|septies|octies|nonies|decies|(?-i:[A-Z])))?\b"
_NUMBERS = rf"{_NUMBER}(?:(?:[ \t]*,[ \t]*|[ \t]+(?:et|ou)[ \t]+)(?:{_LABEL})?{_NUMBER})*"
_ARTICLE_NUMBERS = rf"(?:{_LABEL}|(?={_CODE_PREFIX})){_NUMBERS}"
_TEXT_NAME = rf"{_TEXT_KIND}[^\n:;!?()]*"
_AFTER_ARTICLE = re.compile(
    rf"(?P<numbers>{_ARTICLE_NUMBERS})[ \t]*(?:(?:du|de la|de l'|d')[ \t]*|\([ \t]*)(?=(?P<title>{_TEXT_NAME}))",
    re.I,
)
_BEFORE_ARTICLE = re.compile(
    rf"(?P<title>{_TEXT_KIND}[^\n:;!?()]*?)(?:[ \t]*\([a-z0-9 ]+\))?"
    rf"(?:[ \t]*[:;,][ \t]*|[ \t]+)(?P<numbers>{_ARTICLE_NUMBERS})",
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


def article_id_from_url(url: str) -> str:
    target = urlsplit(public_source_url(url))
    if target.hostname in _LEGI_HOSTS and (match := _ARTICLE_PATH.fullmatch(target.path)):
        return match[1]
    return ""


def article_urls(identifiers: tuple[str, ...]) -> list[str]:
    return [
        f"https://{host}/{route}/{identifier}{ending}"
        for identifier in identifiers
        for host in _LEGI_HOSTS
        for route in _ARTICLE_ROUTES
        for ending in ("", "/")
    ]


def cited_articles(text: str) -> tuple[ArticleCitation, ...]:
    clean = fold_legal_text(text, lowercase=False).replace("’", "'").replace("**", "")
    citations = [ArticleCitation(identifier=identifier.upper()) for identifier in re.findall(rf"\b{_ARTICLE_ID}\b", clean, re.I)]
    after = tuple(_AFTER_ARTICLE.finditer(clean))
    after_ends = {match.end("numbers") for match in after}
    before = (match for match in _BEFORE_ARTICLE.finditer(clean) if match.end("numbers") not in after_ends)
    for match in (*after, *before):
        citations.extend(ArticleCitation(normalize_number(number), match["title"]) for number in re.findall(_NUMBER, match["numbers"], re.I))
    return tuple(dict.fromkeys(citations))


def structured_articles(reference: dict) -> tuple[ArticleCitation, ...]:
    title = str(reference.get("title") or reference.get("titre") or "")
    if reference.get("decret_number"):
        title = f"décret n° {reference['decret_number']}"
    number = normalize_number(str(reference.get("number") or ""))
    identifier = str(reference.get("cid") or "").upper()
    if not re.fullmatch(_ARTICLE_ID, identifier):
        identifier = article_id_from_url(str(reference.get("url") or ""))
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
    strongest = 0
    matches: dict[str, LegalReference] = {}
    supplied = _normalized_title(citation.title)
    for article in candidates:
        version = article_id_from_url(article.url)
        if not version or (citation.number and normalize_number(article.number) != citation.number):
            continue
        if citation.identifier:
            score = 2 if citation.identifier == version else int(citation.identifier == article.cid)
        else:
            if not article.in_force:
                continue
            expected = _normalized_title(article.title)
            exact = expected and re.match(rf"{re.escape(expected)}\b", supplied)
            score = len(expected) + 1 if exact else int(bool(expected) and _title_key(expected) == _title_key(supplied))
        if not score or score < strongest:
            continue
        if score > strongest:
            matches.clear()
            strongest = score
        matches.setdefault(version, article if article.cid else replace(article, cid=version))
    return next(iter(matches.values())) if len(matches) == 1 else None
