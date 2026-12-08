"""Canonical API ministry catalogue and fail-closed group policy validation."""

from assistant_rh_api.core.errors import MinistryConfigurationError
from assistant_rh_api.core.models.auth import Group

MINISTRIES = frozenset(("matte", "mso", "mi", "masa"))

MINISTRY_PUBLISHER_ALIASES: dict[str, tuple[str, ...]] = {
    "matte": ("matte", "ministère de l'aménagement du territoire", "ministere de l'amenagement du territoire", "transition écologique"),
    "mi": ("mi", "ministère de l'intérieur", "ministere de l'interieur"),
    "masa": ("masa", "ministère de l'agriculture", "ministere de l'agriculture"),
    "mso": ("mso", "ministères sociaux", "ministeres sociaux"),
}


def matches_ministry(publisher: str | None, ministry: str | None, table_sources: tuple[str, ...] = ()) -> bool:
    key = (ministry or "").strip().lower()
    if not key or key not in MINISTRIES:
        return False
    if any((src or "").strip().lower() == key for src in table_sources):
        return True
    pub = (publisher or "").strip().lower()
    if not pub:
        return False
    if pub == key or pub.startswith((f"{key} ", f"{key}-", f"{key}_", f"{key}(")):
        return True
    return any(alias in pub for alias in MINISTRY_PUBLISHER_ALIASES.get(key, ())[1:])


def matches_legifrance(publisher: str | None, table_sources: tuple[str, ...] = ()) -> bool:
    if any((src or "").strip().lower() in {"dgafp", "legifrance", "légifrance"} for src in table_sources):
        return True
    pub = (publisher or "").strip().lower()
    if not pub:
        return False
    return "légifrance" in pub or "legifrance" in pub or pub == "dgafp" or pub.startswith(("dgafp ", "dgafp(", "dgafp-", "dgafp_"))


def document_corpora(ministry: str) -> tuple[str, ...]:
    return (ministry, "service_public", "legifrance") if ministry in MINISTRIES else ()


def valid_ministry_policy(group: Group) -> bool:
    return bool(group.allowed_ministries and set(group.allowed_ministries) <= MINISTRIES and group.default_ministry in group.allowed_ministries)


def validate_ministry_policy(group: Group) -> None:
    if not valid_ministry_policy(group):
        raise MinistryConfigurationError()
