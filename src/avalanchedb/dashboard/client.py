"""A small client for the avalanchedb API, so the dashboard never touches the database directly.

The client acts for whoever is signed in: the session token of the visitor's dashboard session (kept in the
Flask session cookie) is sent as a bearer token with every request, and a visitor with none is a guest.
"""

import os
from urllib.parse import quote

import requests

DEFAULT_API_URL = "http://127.0.0.1:8000"
TIMEOUT_SECONDS = 120  # the first SED request loads the PHOENIX grid
SESSION_KEY = "avalanchedb_token"  # where the visitor's session token is kept in the Flask session


def _session_token() -> str | None:
    """The signed-in visitor's token from the Flask session, when a request is being served."""
    try:
        from flask import has_request_context, session

        return session.get(SESSION_KEY) if has_request_context() else None
    except Exception:  # noqa: BLE001 - no Flask or no session: nobody is signed in
        return None


def _visitor_address() -> dict[str, str]:
    """The visitor's address, passed on with a sign-in so the API's limit counts them, not this server."""
    try:
        from flask import has_request_context, request

        address = request.remote_addr if has_request_context() else None
    except Exception:  # noqa: BLE001 - no Flask: a script or a test
        return {}
    return {"X-Forwarded-For": address} if address else {}


def _part(text: str) -> str:
    """Text as one part of an API path: "?", "#" and "/" in a name cannot change which address is asked."""
    return quote(text, safe="")


class ApiError(RuntimeError):
    """The API could not be reached or answered with an error."""


class ApiClient:
    """`token`, if set, is sent instead of the signed-in visitor's (tests and scripts use it)."""

    token: str | None = None

    def __init__(
        self, base_url: str | None = None, session: requests.Session | None = None, token: str | None = None
    ) -> None:
        self.base_url = (base_url or os.environ.get("AVALANCHEDB_API_URL") or DEFAULT_API_URL).rstrip("/")
        self._session = session or requests.Session()
        self.token = token

    def _auth(self) -> dict[str, str]:
        token = self.token or _session_token()
        return {"Authorization": f"Bearer {token}"} if token else {}

    def _request(self, method: str, path: str, **kwargs: object) -> requests.Response:
        try:
            response = self._session.request(method, self.base_url + path, timeout=TIMEOUT_SECONDS, **kwargs)
        except requests.RequestException as error:
            raise ApiError(
                f"cannot reach the avalanchedb API at {self.base_url} ({error.__class__.__name__})"
            ) from error
        if response.status_code >= 500:
            raise ApiError(f"the avalanchedb API failed: {response.status_code} {response.text[:200]}")
        return response

    def _call(self, method: str, path: str, **kwargs: object) -> requests.Response:
        """A request made as the signed-in visitor."""
        return self._request(method, path, headers=self._auth(), **kwargs)

    @staticmethod
    def _refusal(response: requests.Response) -> str:
        try:
            detail = response.json().get("detail", response.text)
        except ValueError:
            detail = response.text
        return detail if isinstance(detail, str) else str(detail)

    def _checked(self, path: str, params: dict[str, str]) -> requests.Response:
        response = self._call("GET", path, params=params)
        if response.status_code != 200:
            raise ApiError(self._refusal(response))
        return response

    # --- who is asking ---

    def login(self, username: str, password: str) -> dict:
        """Sign in: {"token", "name", "role"}; raises ApiError with the API's reason when refused."""
        response = self._request(
            "POST",
            "/auth/login",
            json={"username": username, "password": password},
            headers=_visitor_address(),
        )
        if response.status_code != 200:
            raise ApiError(self._refusal(response))
        return response.json()

    def me(self) -> dict:
        """{"name", "role", "open"} for the visitor ("guest": no sign-in; "open": no accounts exist)."""
        try:
            response = self._call("GET", "/auth/me")
        except ApiError:
            return {"name": "guest", "role": "guest", "open": False}
        if response.status_code != 200:  # an expired session: a guest again
            return {"name": "guest", "role": "guest", "open": False}
        return response.json()

    def role(self) -> str:
        """ "guest", "user" or "admin"."""
        return self.me()["role"]

    # --- reading ---

    def health(self) -> dict:
        """The API's status; raises ApiError when it cannot be reached."""
        response = self._request("GET", "/health")
        if response.status_code != 200:
            raise ApiError(f"the avalanchedb API answered {response.status_code} to /health")
        return response.json()

    def star(self, name: str) -> dict | None:
        """Everything stored for a star, or None if it is not in the database."""
        response = self._call("GET", f"/star/{_part(name)}")
        return response.json() if response.status_code == 200 else None

    def sed(self, name: str) -> dict | None:
        """Photometry and fitted curves, or None while the star has no stellar fit."""
        response = self._call("GET", f"/sed/{_part(name)}")
        return response.json() if response.status_code == 200 else None

    def surveys(self) -> list[dict]:
        """The predefined samples (key, alias, name, bibcodes, parent, stars)."""
        response = self._call("GET", "/surveys")
        return response.json() if response.status_code == 200 else []

    def schema(self) -> list[dict]:
        """The sample table's columns, each with its kind (number, flag, text) and origin."""
        return self._checked("/stars/schema", {}).json()

    def stars(self, params: dict[str, str]) -> dict:
        """One page of the sample table: {"total", "offset", "limit", "stars": [row, ...]}."""
        return self._checked("/stars", params).json()

    def points(self, params: dict[str, str]) -> dict[str, list]:
        """Every matching star as one list of values per column (`columns` is required)."""
        return self._checked("/stars/points", params).json()

    def csv(self, params: dict[str, str]) -> str:
        """Every matching star as CSV text."""
        return self._checked("/stars.csv", params).text

    # --- administration ---

    def start_job(self, action: str, name: str) -> dict:
        """Start a fetch, refresh or fit job; returns the job (see `avalanchedb.jobs.Job`)."""
        response = self._call("POST", "/jobs", json={"action": action, "name": name})
        if response.status_code != 202:
            raise ApiError(self._refusal(response))
        return response.json()

    def start_batch(self, action: str, names: list[str], max_age_days: float | None = None) -> dict:
        """Queue one job per name; returns {"jobs": [job, ...], "skipped": [name, ...]}."""
        body: dict[str, object] = {"action": action, "names": names}
        if max_age_days is not None:
            body["max_age_days"] = max_age_days
        response = self._call("POST", "/jobs/batch", json=body)
        if response.status_code != 202:
            raise ApiError(self._refusal(response))
        return response.json()

    def start_ingest(self, kind: str, source: str, names: list[str], survey: str | None = None) -> dict:
        """Queue an ingest of a catalog or paper for these stars; returns {"jobs": [job, ...]}."""
        body = {"kind": kind, "source": source, "names": names, "survey": survey or None}
        response = self._call("POST", "/ingest", json=body)
        if response.status_code != 202:
            raise ApiError(self._refusal(response))
        return response.json()

    def ingest_sources(self) -> dict:
        """{"catalogs": [...], "papers": [...]}: what an ingest can take."""
        return self._checked("/ingest/sources", {}).json()

    def save_survey(self, body: dict) -> dict:
        """Make or change a survey (key, alias, name, bibcodes, description, parent)."""
        response = self._call("POST", "/surveys", json=body)
        if response.status_code != 200:
            raise ApiError(self._refusal(response))
        return response.json()

    def add_survey_members(self, key: str, names: list[str], bibcode: str | None = None) -> dict:
        """Put stored stars in a survey: {"added": n, "missing": [names]}."""
        response = self._call(
            "POST", f"/surveys/{_part(key)}/members", json={"names": names, "bibcode": bibcode}
        )
        if response.status_code != 200:
            raise ApiError(self._refusal(response))
        return response.json()

    def jobs(self, limit: int = 50) -> list[dict]:
        """The most recent jobs, newest first."""
        return self._checked("/jobs", {"limit": str(limit)}).json()

    def job(self, job_id: str) -> dict | None:
        response = self._call("GET", f"/jobs/{_part(job_id)}")
        return response.json() if response.status_code == 200 else None
