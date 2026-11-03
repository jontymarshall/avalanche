"""A small client for the stardb API, so the dashboard never touches the database directly."""

import os

import requests

DEFAULT_API_URL = "http://127.0.0.1:8000"
TIMEOUT_SECONDS = 120  # the first SED request loads the PHOENIX grid


class ApiError(RuntimeError):
    """The API could not be reached or answered with an error."""


class ApiClient:
    """`token` (default: the STARDB_API_TOKEN variable) is sent with the requests that start jobs."""

    token: str | None = None

    def __init__(
        self, base_url: str | None = None, session: requests.Session | None = None, token: str | None = None
    ) -> None:
        self.base_url = (base_url or os.environ.get("STARDB_API_URL") or DEFAULT_API_URL).rstrip("/")
        self._session = session or requests.Session()
        self.token = token or os.environ.get("STARDB_API_TOKEN") or None

    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def can_write(self) -> bool:
        """True if this dashboard may start jobs: it has a token, or the API needs none.

        A dashboard without a token is read-only, which suits a public one."""
        try:
            writes = self.health().get("writes")
        except ApiError:
            return False
        return writes == "open" or self.token is not None

    def _request(self, method: str, path: str, **kwargs: object) -> requests.Response:
        try:
            response = self._session.request(method, self.base_url + path, timeout=TIMEOUT_SECONDS, **kwargs)
        except requests.RequestException as error:
            raise ApiError(
                f"cannot reach the stardb API at {self.base_url} ({error.__class__.__name__})"
            ) from error
        if response.status_code >= 500:
            raise ApiError(f"the stardb API failed: {response.status_code} {response.text[:200]}")
        return response

    def health(self) -> dict:
        """The API's status; raises ApiError when it cannot be reached."""
        response = self._request("GET", "/health")
        if response.status_code != 200:
            raise ApiError(f"the stardb API answered {response.status_code} to /health")
        return response.json()

    def star(self, name: str) -> dict | None:
        """Everything stored for a star, or None if it is not in the database."""
        response = self._request("GET", f"/star/{name}")
        return response.json() if response.status_code == 200 else None

    def sed(self, name: str) -> dict | None:
        """Photometry and fitted curves, or None while the star has no stellar fit."""
        response = self._request("GET", f"/sed/{name}")
        return response.json() if response.status_code == 200 else None

    def start_job(self, action: str, name: str) -> dict:
        """Start a fetch, refresh or fit job; returns the job (see `stardb.jobs.Job`)."""
        response = self._request("POST", "/jobs", json={"action": action, "name": name}, headers=self._auth())
        if response.status_code != 202:
            raise ApiError(self._refusal(response))
        return response.json()

    def start_batch(self, action: str, names: list[str], max_age_days: float | None = None) -> dict:
        """Queue one job per name; returns {"jobs": [job, ...], "skipped": [name, ...]}."""
        body: dict[str, object] = {"action": action, "names": names}
        if max_age_days is not None:
            body["max_age_days"] = max_age_days
        response = self._request("POST", "/jobs/batch", json=body, headers=self._auth())
        if response.status_code != 202:
            raise ApiError(self._refusal(response))
        return response.json()

    @staticmethod
    def _refusal(response: requests.Response) -> str:
        if response.status_code == 401:
            return "this dashboard has no valid API token, so it cannot start jobs"
        return response.json().get("detail", response.text)

    def jobs(self, limit: int = 50) -> list[dict]:
        """The most recent jobs, newest first."""
        return self._checked("/jobs", {"limit": str(limit)}).json()

    def job(self, job_id: str) -> dict | None:
        response = self._request("GET", f"/jobs/{job_id}")
        return response.json() if response.status_code == 200 else None

    def _checked(self, path: str, params: dict[str, str]) -> requests.Response:
        response = self._request("GET", path, params=params)
        if response.status_code != 200:
            raise ApiError(response.json().get("detail", response.text))
        return response

    def schema(self) -> list[dict]:
        """The group table's columns, each with its kind (number, flag, text) and origin."""
        return self._checked("/stars/schema", {}).json()

    def stars(self, params: dict[str, str]) -> dict:
        """One page of the group table: {"total", "offset", "limit", "stars": [row, ...]}."""
        return self._checked("/stars", params).json()

    def points(self, params: dict[str, str]) -> dict[str, list]:
        """Every matching star as one list of values per column (`columns` is required)."""
        return self._checked("/stars/points", params).json()

    def csv(self, params: dict[str, str]) -> str:
        """Every matching star as CSV text."""
        return self._checked("/stars.csv", params).text
