"""Final source identities, public links and Markdown presentation."""

import json
import re
from collections.abc import Mapping
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID

from assistant_rh_api.core.models.context import ContextItem
from assistant_rh_api.core.models.conversations import RunSource

SOURCES_MARKER = "\n\n---\n**Sources :**\n"
_ANSWER_URL = re.compile(
    r"(?:(?<![\w+.-])[a-z][a-z0-9+.-]*://|(?<![\w:])//"
    # Bare hosts need a path/query/fragment, so filenames and versions stay text.
    r"|(?<![\w@.-])(?:[a-z0-9-]+\.)+[a-z0-9-]+(?::[0-9]+)?(?=[/?#]))"
    # Stop between adjacent Markdown links without splitting parentheses inside URLs.
    r"(?:(?!\)[.,;:!?]*\[)[^\s<>\"'`])+",
    re.IGNORECASE,
)
_ANSWER_BOUNDARY = re.compile(r"""[\s<>"'`]""")


class AnswerStream:
    """Apply answer policy before delivery, retaining unfinished URLs/source markers.

    The provider byte limit also bounds a token with no delimiter. Such a token
    cannot be released early: a later fragment may turn it into a private URL.
    """

    def __init__(self) -> None:
        self._pending = ""
        self._carriage_return = ""
        self._started = False
        self._stopped = False

    def feed(self, text: str, *, final: bool = False) -> str:
        if self._stopped:
            return ""
        text = self._carriage_return + text
        self._carriage_return = "\r" if not final and text.endswith("\r") else ""
        if self._carriage_return:
            text = text[:-1]
        self._pending += text.replace("\r\n", "\n").replace("\r", "\n")
        leading_marker = SOURCES_MARKER.lstrip("\n")
        marker = self._pending.find(SOURCES_MARKER)
        if not self._started and self._pending.startswith(leading_marker):
            marker = 0
        if marker >= 0:
            self._pending = self._pending[:marker]
            final = True
        if final:
            self._stopped = True
            result = redact_private_urls(self._pending)
            self._pending = ""
            return result
        if not self._started and leading_marker.startswith(self._pending):
            return ""
        limit = len(self._pending)
        for size in range(min(limit, len(SOURCES_MARKER) - 1), 0, -1):
            if self._pending.endswith(SOURCES_MARKER[:size]):
                limit -= size
                break
        # URL matching cannot cross these delimiters. Keep the last unfinished
        # token and any reserved marker prefix until their meaning is known.
        boundary = 0
        for match in _ANSWER_BOUNDARY.finditer(self._pending, 0, limit):
            boundary = match.end()
        ready, self._pending = self._pending[:boundary], self._pending[boundary:]
        self._started = self._started or bool(ready)
        return redact_private_urls(ready)


def redact_private_urls(text: str, *, replacement: str = "[lien privé retiré]") -> str:
    """Apply the source-link allowlist to URLs echoed in generated Markdown/HTML."""

    def redact(match: re.Match[str]) -> str:
        token = match.group()
        # Keep Markdown closers and prose punctuation outside the URL.
        url = token.rstrip(".,;:!?)]}")
        suffix = token[len(url) :]
        # An allowed hostname must not authorize another URL embedded in its path.
        if public_source_url(url) and not _ANSWER_URL.search(urlsplit(url).path):
            return token
        return replacement + suffix

    return _ANSWER_URL.sub(redact, text)


def public_source_url(raw_url: str) -> str:
    if any(ch in raw_url for ch in ("\r", "\n", "\t")):
        return ""
    try:
        url = urlsplit(raw_url)
        public = (
            url.scheme == "https"
            and url.hostname in {"www.service-public.fr", "www.service-public.gouv.fr", "www.legifrance.gouv.fr", "legifrance.gouv.fr"}
            and not (url.username or url.password or url.query or url.fragment)
            and url.port in (None, 443)
        )
    except ValueError:
        return ""
    return raw_url if public else ""


_CODIFIED_ARTICLE = re.compile(r"^(LO|L|R|D|A)[.\s-]*([0-9][0-9A-Za-z-]*(?:\s+(?:bis|ter|quater|quinquies))?)$", re.IGNORECASE)
_UNICODE_DASHES = str.maketrans({"\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-"})


def _normalize_url_key(public_url: str) -> str:
    if not public_url:
        return ""
    parts = urlsplit(public_url)
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = parts.path.rstrip("/")
    return f"{host}{path}"


def _format_legifrance_title(raw_number: str, raw_title: str) -> str:
    number = re.sub(r"^Article\b\s*", "", raw_number.strip(), flags=re.IGNORECASE).strip()
    if not number:
        return raw_title
    legal_title = re.sub(
        r"^(?:Article\s+)?" + re.escape(number) + r"(?!\w)(?:\s*[—–-]\s*|\s*$)", "", raw_title.strip(), flags=re.IGNORECASE
    ).strip()
    return f"Article {number} - {legal_title}" if legal_title else f"Article {number}"


def _answer_cites_article(answer: str, raw_number: str) -> bool:
    normalized_answer = answer.translate(_UNICODE_DASHES)
    number = re.sub(r"^Article\b\s*", "", raw_number.strip().translate(_UNICODE_DASHES), flags=re.IGNORECASE).strip()
    if not number:
        return False
    codified = _CODIFIED_ARTICLE.match(number)
    if codified:
        prefix, rest = codified.groups()
        rest_pattern = r"\s+".join(re.escape(part) for part in rest.split())
        if "-" not in rest:
            # Avoid matching ordinary prose like "a 1 mois" for short codes like A1.
            pattern = rf"(?<![A-Za-z0-9]){re.escape(prefix.upper())}[.\s-]*{rest_pattern}(?![A-Za-z0-9-])"
            return bool(re.search(pattern, normalized_answer))
        pattern = rf"(?<![A-Za-z0-9]){re.escape(prefix)}[.\s-]*{rest_pattern}(?![A-Za-z0-9-])"
        return bool(re.search(pattern, normalized_answer, flags=re.IGNORECASE))
    pattern = rf"\b(?:articles?|art\.)\s+(?:n[°º]?\s*)?{re.escape(number)}(?![A-Za-z0-9-])"
    return bool(re.search(pattern, normalized_answer, flags=re.IGNORECASE))


_TITLE_CODIFIED_ARTICLE = re.compile(
    r"(?<![A-Za-z0-9])((?:LO|L|R|D|A)[.\s-]*[0-9]+-[0-9A-Za-z-]+(?:\s+(?i:bis|ter|quater|quinquies))?)(?![A-Za-z0-9-])"
)
_TITLE_ARTICLE_RANGE = re.compile(
    r"(?<![A-Za-z0-9])((?:LO|L|R|D|A)[.\s-]*[0-9]+-)([0-9]+)\s+[àa]\s+((?:LO|L|R|D|A)[.\s-]*[0-9]+-)?([0-9]+)(?![A-Za-z0-9-])"
)
_TITLE_TEXT_NUMBER = re.compile(r"\b(?:d[ée]cret|loi(?:\s+organique)?|ordonnance)\s+n[°º]?\s*([0-9]{2,4}-[0-9]+)\b", re.IGNORECASE)
_TEXT_NUMBER_VALUE = re.compile(r"^[0-9]{2,4}-[0-9]+$")
_LEGIFRANCE_URL_CID = re.compile(r"/(LEGIARTI[0-9]+|JORFARTI[0-9]+|LEGISCTA[0-9]+|LEGITEXT[0-9]+|JORFTEXT[0-9]+)(?=/|$)", re.IGNORECASE)


def _extract_url_cid(public_url: str) -> str:
    matches = _LEGIFRANCE_URL_CID.findall(public_url)
    return matches[-1].upper() if matches else ""


def _normalize_article_prefix(prefix: str) -> str:
    return re.sub(r"[.\s-]+", "", prefix).upper()


def _answer_cites_legal_reference(answer: str, ref: Mapping[str, object]) -> bool:
    number = str(ref.get("number") or "").strip()
    if number:
        return _answer_cites_article(answer, number)
    normalized_answer = answer.translate(_UNICODE_DASHES)
    raw_title = str(ref.get("title") or ref.get("titre") or ref.get("text") or "").strip().translate(_UNICODE_DASHES)
    for match in _TITLE_CODIFIED_ARTICLE.finditer(raw_title):
        if _answer_cites_article(normalized_answer, match.group(1)):
            return True
    for match in _TITLE_ARTICLE_RANGE.finditer(raw_title):
        prefix, start_s, second_prefix, end_s = match.groups()
        if second_prefix and _normalize_article_prefix(second_prefix) != _normalize_article_prefix(prefix):
            continue
        start_i, end_i = int(start_s), int(end_s)
        if 0 <= end_i - start_i <= 20:
            for num in range(start_i, end_i + 1):
                if _answer_cites_article(normalized_answer, f"{prefix}{num}"):
                    return True
    decret_number = str(ref.get("decret_number") or "").strip().translate(_UNICODE_DASHES)
    if _TEXT_NUMBER_VALUE.fullmatch(decret_number) and re.search(
        rf"(?<![A-Za-z0-9-]){re.escape(decret_number)}(?![A-Za-z0-9-])", normalized_answer
    ):
        return True
    for match in _TITLE_TEXT_NUMBER.finditer(raw_title):
        if re.search(rf"(?<![A-Za-z0-9-]){re.escape(match.group(1))}(?![A-Za-z0-9-])", normalized_answer):
            return True
    return False


def _iter_legal_references(item: ContextItem) -> list[Mapping[str, object]]:
    refs = item.references_juridiques
    if not refs:
        return []
    if isinstance(refs, str):
        try:
            refs = json.loads(refs)
        except (ValueError, json.JSONDecodeError):
            return []
    if not isinstance(refs, (list, tuple)):
        return []
    return [ref for ref in refs if isinstance(ref, Mapping)]


def final_sources(items: tuple[ContextItem, ...], *, answer: str | None = None) -> tuple[RunSource, ...]:
    """Only served context grants source authority; internal URLs never escape."""
    sources: list[RunSource] = []
    seen: set[str] = set()
    seen_urls: set[str] = set()
    for item in items:
        metadata = item.metadata
        raw_document_id = str(metadata.get("doc_id") or "")
        try:
            document_id = str(UUID(raw_document_id))
        except ValueError:
            document_id = None
        public_url = public_source_url(item.document_url or "")
        hostname = urlsplit(public_url).hostname
        publisher = item.publisher or ""
        title = item.document_title or str(metadata.get("full_title") or metadata.get("title") or item.heading or "Document")
        if hostname in {"www.legifrance.gouv.fr", "legifrance.gouv.fr"}:
            publisher = "Légifrance"
            title = str(metadata.get("full_title") or metadata.get("title") or item.document_title or item.heading or "Document")
            title = _format_legifrance_title(str(metadata.get("number") or ""), title)
        elif hostname in {"www.service-public.fr", "www.service-public.gouv.fr"}:
            publisher = "Service-Public"
        reference = str(document_id or metadata.get("doc_short_id") or raw_document_id or metadata.get("cid") or "")
        if not reference:
            reference = "source-" + sha256(f"{item.publisher}\n{item.section_id}\n{title}\n{item.document_url}".encode()).hexdigest()
        if reference in seen:
            continue
        seen.add(reference)
        item_cid = str(metadata.get("cid") or "").strip() or _extract_url_cid(public_url)
        if item_cid:
            seen.add(item_cid)
        url_key = _normalize_url_key(public_url)
        if url_key:
            seen_urls.add(url_key)
        sources.append(
            RunSource(
                doc_ref=reference,
                title=redact_private_urls(title),
                url=public_url,
                document_id=document_id,
                publisher=redact_private_urls(publisher),
                access="public" if public_url else "authenticated",
            )
        )
    if answer:
        body = answer.replace("\r\n", "\n").replace("\r", "\n").split(SOURCES_MARKER, 1)[0]
        for item in items:
            for ref in _iter_legal_references(item):
                public_url = public_source_url(str(ref.get("url") or ""))
                hostname = urlsplit(public_url).hostname
                if hostname not in {"www.legifrance.gouv.fr", "legifrance.gouv.fr"}:
                    continue
                if not _answer_cites_legal_reference(body, ref):
                    continue
                number = str(ref.get("number") or "").strip()
                cid = str(ref.get("cid") or "").strip() or _extract_url_cid(public_url)
                reference = cid or ("source-" + sha256(f"Légifrance\n{number}\n{public_url}".encode()).hexdigest())
                url_key = _normalize_url_key(public_url)
                if reference in seen or (url_key and url_key in seen_urls):
                    continue
                seen.add(reference)
                if url_key:
                    seen_urls.add(url_key)
                raw_title = str(ref.get("title") or ref.get("titre") or ref.get("text") or "").strip()
                title = _format_legifrance_title(number, raw_title) if number else (raw_title or "Texte de référence")
                sources.append(
                    RunSource(
                        doc_ref=reference,
                        title=redact_private_urls(title),
                        url=public_url,
                        document_id=None,
                        publisher="Légifrance",
                        access="public",
                    )
                )
    return tuple(sources)


def source_text(value: str) -> str:
    # Metadata remains plain text even if a document title contains Markdown/HTML.
    value = " ".join(value.split()).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    for character in "\\`*_{}[]()#!|":
        value = value.replace(character, "\\" + character)
    return value


def with_sources(answer: str, sources: tuple[RunSource, ...]) -> str:
    # This reserved block is owned by served context, never by generated text.
    answer = answer.replace("\r\n", "\n").replace("\r", "\n")
    # The provider gateway strips leading whitespace from completions.
    if answer.startswith(SOURCES_MARKER.lstrip("\n")):
        answer = ""
    answer = redact_private_urls(answer.split(SOURCES_MARKER, 1)[0])
    if not sources:
        return answer
    lines = []
    for index, source in enumerate(sources, 1):
        title = source_text(source.title)
        if source.url:
            safe_url = source.url.replace("(", "%28").replace(")", "%29").replace(" ", "%20").replace("<", "%3C").replace(">", "%3E")
            title = f"[{title}]({safe_url})"
        publisher = f" — {source_text(source.publisher)}" if source.publisher else ""
        lines.append(f"{index}. {title}{publisher}")
    return answer + SOURCES_MARKER + "\n".join(lines)
