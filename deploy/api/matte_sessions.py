#!/usr/bin/env python3
"""Open independent, genuinely authenticated ProConnect integration sessions from the staging runner."""

from html.parser import HTMLParser
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import re
import stat
from urllib.error import HTTPError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import build_opener, HTTPCookieProcessor, HTTPRedirectHandler, ProxyHandler, Request
from uuid import UUID

STAGING = "https://staging.assistant-rh.beta.gouv.fr"
FEDERATION = "https://fca.integ01.dev-agentconnect.fr"
TEST_IDP = "https://test-idp.proconnect.gouv.fr"
ORIGINS = {STAGING, FEDERATION, TEST_IDP}
USER = "/api/v1.0/users/me/"
MODELS = "/api/v1.0/llm-configuration/"
MODEL = "assistant-rh-matte"
IDENTITIES = ("recette-rh-api-a2@test.proconnect.gouv.fr", "recette-rh-api-b@test.proconnect.gouv.fr")
CONFIG = Path("/run/assistant-rh-staging-recipe/matte-identities.json")
MAX_PAGE = 600_000
INPUT_VALUE = re.compile(r"[A-Za-z0-9._~%=-]{1,2048}")


class RecipeError(RuntimeError):
    """Report a fixed control stage without including external response text."""


def origin(url):
    parts = urlsplit(url)
    return parts.scheme + "://" + parts.netloc


class StagingRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, message, headers, new_url):
        if origin(new_url) not in ORIGINS:
            raise RecipeError("Redirection hors des hôtes de la recette staging")
        if code in {307, 308} and req.data is not None and origin(req.full_url) != origin(new_url):
            raise RecipeError("Redirection d’un formulaire vers une autre origine")
        return super().redirect_request(req, fp, code, message, headers, new_url)


class Forms(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms = []
        self.current = None

    def handle_starttag(self, tag, raw):
        attrs = dict(raw)
        if tag == "form":
            self.current = (attrs.get("action", ""), attrs.get("method", "get").lower(), {})
            self.forms.append(self.current)
        if tag in {"input", "select"} and self.current is not None and attrs.get("name"):
            self.current[2][attrs["name"]] = (attrs.get("type", ""), attrs.get("value", ""))

    def handle_endtag(self, tag):
        if tag == "form":
            self.current = None


def one_form(body, field, kind):
    page = Forms()
    page.feed(body)
    matches = [form for form in page.forms if form[2].get(field, ("absent", ""))[0] == kind]
    if len(matches) != 1 or matches[0][1] != "post":
        raise RecipeError("Le formulaire de connexion en intégration a changé")
    return matches[0]


def fetch(client, url, *, data=None, referer=None):
    if origin(url) not in ORIGINS:
        raise RecipeError("Hôte inattendu pour la recette staging")
    headers = {"User-Agent": "assistant-rh-staging-recipe/1"}
    if data is not None:
        if not referer or origin(referer) != origin(url):
            raise RecipeError("Le formulaire envoie ses données à une autre origine")
        headers.update({"Origin": origin(url), "Referer": referer})
    request = Request(url, data=None if data is None else urlencode(data).encode(), headers=headers)
    try:
        with client.open(request, timeout=16) as response:
            payload = response.read(MAX_PAGE + 1)
            if len(payload) > MAX_PAGE:
                raise RecipeError("La réponse de connexion est trop volumineuse")
            return response.status, response.geturl(), payload.decode()
    except HTTPError as error:
        return error.code, error.geturl(), ""


def load_identities():
    fd = os.open(CONFIG, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RecipeError("Le fichier local des identités de recette n’est pas protégé")
        identities = json.load(stream)
    if (tuple(item["email"] for item in identities) != IDENTITIES
            or any(not re.fullmatch(r"rh-recipe-[a-f0-9]{48}", item["subject"]) for item in identities)
            or len({item["subject"] for item in identities}) != len(IDENTITIES)):
        raise RecipeError("Identités synthétiques de recette inattendues")
    return identities


def make_browser_session(identity):
    jar = CookieJar()
    client = build_opener(ProxyHandler({}), HTTPCookieProcessor(jar), StagingRedirect())
    status, url, body = fetch(client, STAGING + "/api/v1.0/proconnect/authenticate/")
    if status != 200 or origin(url) != FEDERATION:
        raise RecipeError("La fédération de connexion staging est indisponible")
    action, _, fields = one_form(body, "email", "email")
    target = urljoin(url, action)
    if origin(target) != FEDERATION:
        raise RecipeError("Le formulaire d’adresse quitte la fédération attendue")
    payload = {name: value for name, (kind, value) in fields.items() if kind == "hidden"}
    payload["email"] = identity["email"]
    status, url, body = fetch(client, target, data=payload, referer=url)
    if status != 200 or origin(url) != TEST_IDP:
        raise RecipeError("Le fournisseur d’identité de test est indisponible")
    action, _, fields = one_form(body, "sub", "text")
    target = urljoin(url, action)
    if origin(target) != TEST_IDP or fields.get("email", ("", ""))[0] != "text":
        raise RecipeError("Le formulaire d’identité de test a changé")
    payload = {name: value for name, (_, value) in fields.items() if value}
    payload.update(email=identity["email"], sub=identity["subject"], acr="eidas1",
                   given_name="Recette", usual_name=identity["family_name"])
    for field in ("error", "error_description"):
        payload.pop(field, None)
    status, url, _ = fetch(client, target, data=payload, referer=url)
    if status != 200 or origin(url) != STAGING:
        raise RecipeError("Le retour ProConnect n’a pas atteint le staging attendu")
    return client, jar, urlsplit(url).path


def authenticated_sessions(identities):
    users, sessions = set(), []
    for label, identity in zip("AB", identities, strict=True):
        client, jar, _ = make_browser_session(identity)
        status, url, body = fetch(client, STAGING + USER)
        if status != 200 or url != STAGING + USER:
            raise RecipeError(f"La session staging {label} ne passe pas users/me")
        user = json.loads(body)
        if user.get("email", "").lower() != identity["email"] or user.get("is_staff") or user.get("is_superuser"):
            raise RecipeError(f"La session {label} ne correspond pas au compte de recette attendu")
        users.add(UUID(user["id"]))
        status, url, body = fetch(client, STAGING + MODELS)
        if status != 200 or url != STAGING + MODELS:
            raise RecipeError(f"Le catalogue authentifié demeure inaccessible pour la session {label}")
        allowed = {item["hrid"] for item in json.loads(body)["models"] if item.get("hrid", "").startswith("assistant-rh-")}
        if allowed != {MODEL}:
            raise RecipeError(f"Le compte {label} ne dispose pas exclusivement du modèle Assistant RH MATTE")
        cookies = {cookie.name: cookie.value for cookie in jar if cookie.secure
                   and cookie.domain.lstrip(".") == urlsplit(STAGING).hostname and cookie.path == "/"
                   and cookie.name in {"sessionid", "csrftoken"}}
        if set(cookies) != {"sessionid", "csrftoken"} or not all(INPUT_VALUE.fullmatch(value) for value in cookies.values()):
            raise RecipeError(f"Les cookies staging nécessaires à la recette sont incomplets pour la session {label}")
        sessions.append(cookies)
    if len(users) != len(IDENTITIES) or len({session["sessionid"] for session in sessions}) != len(IDENTITIES):
        raise RecipeError("Les deux sessions ont réutilisé une identité ou un cookie")
    return sessions
