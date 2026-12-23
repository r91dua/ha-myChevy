"""Project mobile exchange scopes onto fixed, non-sensitive catalog attributes."""

from .constants import GM_TOKEN_SCOPE

UPGRADE_SCOPE = f"{GM_TOKEN_SCOPE} priv"
KNOWN_SCOPES = ("onstar", "gmoc", "user", "msso", "priv")
ScopeReport = dict[str, list[str] | None]


def response_words(scope: object) -> list[str] | None:
    """Only a readable space-delimited response can establish a grant."""
    if not isinstance(scope, str) or not scope.isascii() or not scope.isprintable():
        return None
    if not scope.strip() or any(char in scope for char in (',', '"', '\\')):
        return None
    return scope.split()


def _known(words: list[str] | None) -> list[str] | None:
    # Always emit our own labels. Unknown scope names may contain account data.
    return None if words is None else [name for name in KNOWN_SCOPES if name in words]


def _claim(value: object) -> list[str] | None:
    """JWT scope claims can also be arrays. Never apply this to the response."""
    if isinstance(value, list):
        if any(not isinstance(item, str) or response_words(item) != [item] for item in value):
            return None
        return _known(value)
    return _known(response_words(value))


def scope_report(requested: str, returned: object = None, claims: dict | None = None) -> ScopeReport:
    """Compare only response scopes with the request. JWT claims are observational."""
    wanted = _known(requested.split()) or []
    reported = _known(response_words(returned))
    claims = claims or {}
    return {
        "requested": wanted,
        "returned": reported,
        "missing": None if reported is None else [name for name in wanted if name not in reported],
        "jwt_scope": _claim(claims.get("scope")),
        "jwt_scp": _claim(claims.get("scp")),
    }
