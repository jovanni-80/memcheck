"""
jira_api - a tiny, dependency-free Jira REST API (v2) client.

Targets Jira Server / Data Center (REST API v2). Standard library only - no
pip installs needed. Mirrors the structure of gitlab.py in this directory.

Currently supported:
    * Issues (get, JQL search, update fields, add/remove labels)
    * Projects (get, search their issues)

Pagination is intentionally not handled: `search` makes a single request.

Example:
    from jira_api import Jira

    jira = Jira("https://jira.example.com", token="<personal access token>")

    for issue in jira.search("project = OPS AND status = Open"):
        print(issue.key, issue.summary, issue.labels)

    jira.issue("OPS-123").add_label("needs-triage")

Authentication:
    * Personal access token: Jira(url, token="...")  (Bearer auth)
    * Basic auth:            Jira(url, username="bob", password="...")

Extending:
    Subclass BaseResource and implement its abstract `_base` property (the
    resource's API path, relative to /rest/api/2). Add navigation methods that
    call `self._client.get_json(...)` / `self._client.put_json(...)` etc. and
    wrap the result in the resource class you want, e.g.:

        class Comment(BaseResource):
            @property
            def _base(self) -> str:
                return f"/issue/{self.issue_key}/comment/{self.id}"

        class MyIssue(Issue):
            def comments(self) -> List[Comment]:
                data = self._client.get_json(self._base + "/comment")
                items = [Comment(self._client, c) for c in data["comments"]]
                for c in items:
                    c.attrs["issue_key"] = self.key
                return items

    Anything not wrapped can be reached with the raw helpers, e.g.
    `jira.get_json("/serverInfo")`.
"""

import base64
import json
import ssl
from abc import ABC, abstractmethod
from typing import Any, Dict, Iterable, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

__all__ = ["Jira", "JiraError", "BaseResource", "Project", "Issue"]

__version__ = "0.1.0"

#: A decoded JSON object as returned by the API.
JSON = Dict[str, Any]
#: Query-string parameters; None values are dropped.
Params = Dict[str, Any]


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class JiraError(Exception):
    """Raised for HTTP errors or connection problems."""

    def __init__(
        self, message: str, status: Optional[int] = None, body: Optional[str] = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


# --------------------------------------------------------------------------- #
# Low-level client
# --------------------------------------------------------------------------- #
class Jira:
    """Thin HTTP client for the Jira v2 REST API (Server / Data Center).

    :param url: Base URL of the Jira instance, e.g. "https://jira.example.com".
    :param token: Personal access token (sent as a Bearer token).
    :param username: Username for basic auth (used with `password`).
    :param password: Password for basic auth.
    :param timeout: Socket timeout in seconds.
    :param verify_ssl: Set False to skip TLS certificate verification.
    """

    def __init__(
        self,
        url: str,
        token: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        timeout: float = 30,
        verify_ssl: bool = True,
    ) -> None:
        self.base_url: str = url.rstrip("/") + "/rest/api/2"
        self.timeout: float = timeout
        self.headers: Dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": f"jira_api.py/{__version__}",
        }
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        elif username is not None:
            creds = f"{username}:{password or ''}".encode("utf-8")
            self.headers["Authorization"] = "Basic " + base64.b64encode(creds).decode("ascii")

        self._ssl_context: Optional[ssl.SSLContext] = None
        if not verify_ssl:
            self._ssl_context = ssl.create_default_context()
            self._ssl_context.check_hostname = False
            self._ssl_context.verify_mode = ssl.CERT_NONE

    # -- raw HTTP ---------------------------------------------------------- #
    def request(
        self,
        method: str,
        path: str,
        params: Optional[Params] = None,
        data: Optional[Any] = None,
    ) -> Any:
        """Perform a request and return the decoded JSON body (None if empty).

        `path` is relative to /rest/api/2, e.g. "/issue/ABC-1".
        """
        url = self.base_url + path
        if params:
            # drop None values so callers can pass optional filters freely
            params_with_values = {key: value for key, value in params.items() if value is not None}
            if params_with_values:
                url += "?" + urlencode(params_with_values)

        headers = dict(self.headers)
        payload: Optional[bytes] = None
        if data is not None:
            payload = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"

        request = Request(url, data=payload, headers=headers, method=method.upper())
        try:
            response = urlopen(request, timeout=self.timeout, context=self._ssl_context)
        except HTTPError as e:
            with e:
                body = e.read().decode("utf-8", "replace")
            raise JiraError(
                f"{method.upper()} {path} failed: {e.code} {body[:200]}",
                status=e.code,
                body=body,
            )
        except URLError as e:
            raise JiraError(f"{method.upper()} {path} failed: {e.reason}")

        with response:
            response_text = response.read().decode("utf-8", "replace")

        return json.loads(response_text) if response_text else None

    # -- JSON helpers ------------------------------------------------------ #
    def get_json(self, path: str, params: Optional[Params] = None) -> Any:
        """GET and return decoded JSON."""
        return self.request("GET", path, params=params)

    def post_json(self, path: str, data: Any) -> Any:
        """POST a JSON body and return the decoded response."""
        return self.request("POST", path, data=data)

    def put_json(self, path: str, data: Any) -> Any:
        """PUT a JSON body and return the decoded response."""
        return self.request("PUT", path, data=data)

    # -- top-level API ----------------------------------------------------- #
    def issue(self, key: str, fields: Optional[Iterable[str]] = None) -> "Issue":
        """Fetch one issue by key ("ABC-123") or id.

        `fields` optionally limits the returned fields, e.g. ["summary", "labels"].
        """
        params = {"fields": ",".join(fields) if fields else None}
        return Issue(self, self.get_json(f"/issue/{quote(str(key))}", params))

    def search(
        self,
        jql: str,
        fields: Optional[Iterable[str]] = None,
        max_results: int = 50,
    ) -> List["Issue"]:
        """Return issues matching a JQL query (single request, no pagination)."""
        body: JSON = {"jql": jql, "maxResults": max_results}
        if fields:
            body["fields"] = list(fields)
        data = self.post_json("/search", body) or {}
        return [Issue(self, d) for d in data.get("issues", [])]

    def update_issue(
        self, key: str, fields: Optional[JSON] = None, update: Optional[JSON] = None
    ) -> None:
        """Edit an issue (PUT /issue/{key}).

        `fields` sets values outright, e.g. {"summary": "New title"}.
        `update` applies operations, e.g. {"labels": [{"add": "x"}]}.
        """
        body: JSON = {}
        if fields:
            body["fields"] = fields
        if update:
            body["update"] = update
        self.put_json(f"/issue/{quote(str(key))}", body)

    def project(self, key: str) -> "Project":
        """Fetch a project by key ("ABC") or id."""
        return Project(self, self.get_json(f"/project/{quote(str(key))}"))


# --------------------------------------------------------------------------- #
# Resources
# --------------------------------------------------------------------------- #
class BaseResource(ABC):
    """Abstract base class for all API objects.

    Wraps the raw JSON dict returned by Jira. Fields are available as
    attributes (`project.name`) or items (`project["name"]`); the full dict is
    in `.attrs`. Subclasses must implement `_base` (the resource's API path,
    relative to /rest/api/2), which `refresh()` uses.
    """

    #: Attribute used for repr / equality. Override in subclasses if needed.
    _id_attr = "id"

    _client: Jira
    attrs: JSON

    def __init__(self, client: Jira, attrs: Optional[JSON]) -> None:
        # use object.__setattr__ to avoid any future __setattr__ overrides
        object.__setattr__(self, "_client", client)
        object.__setattr__(self, "attrs", dict(attrs or {}))

    @property
    @abstractmethod
    def _base(self) -> str:
        """API path of this resource, e.g. "/issue/ABC-1"."""

    def __getattr__(self, name: str) -> Any:
        # only called when normal lookup fails -> fall back to JSON fields
        attrs = self.__dict__.get("attrs", {})
        if name in attrs:
            return attrs[name]
        raise AttributeError(f"{type(self).__name__} has no attribute {name!r}")

    def __getitem__(self, key: str) -> Any:
        return self.attrs[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.attrs.get(key, default)

    def to_dict(self) -> JSON:
        return dict(self.attrs)

    def refresh(self) -> None:
        """Re-fetch this resource from the server, updating attrs in place."""
        self.attrs.update(self._client.get_json(self._base) or {})

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, BaseResource)
            and type(self) is type(other)
            and self.attrs.get(self._id_attr) == other.attrs.get(self._id_attr)
        )

    def __hash__(self) -> int:
        return hash((type(self).__name__, self.attrs.get(self._id_attr)))

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self._id_attr}={self.attrs.get(self._id_attr)!r}>"


class Project(BaseResource):
    _id_attr = "key"

    @property
    def _base(self) -> str:
        return f"/project/{quote(self.key)}"

    def issues(self, jql: Optional[str] = None, **kwargs: Any) -> List["Issue"]:
        """Issues in this project, optionally narrowed by extra JQL
        (e.g. "status = Open"). Keyword arguments go to `Jira.search`."""
        query = f'project = "{self.key}"'
        if jql:
            query += f" AND ({jql})"
        return self._client.search(query, **kwargs)


class Issue(BaseResource):
    """A Jira issue.

    Entries of `issue.fields` are also exposed as attributes, so
    `issue.summary` is shorthand for `issue.fields["summary"]`.
    """

    _id_attr = "key"

    @property
    def _base(self) -> str:
        return f"/issue/{quote(self.key)}"

    def __getattr__(self, name: str) -> Any:
        attrs = self.__dict__.get("attrs", {})
        if name in attrs:
            return attrs[name]
        fields = attrs.get("fields") or {}
        if name in fields:
            return fields[name]
        raise AttributeError(f"{type(self).__name__} has no attribute {name!r}")

    @property
    def labels(self) -> List[str]:
        """Labels as last fetched (call refresh() to re-read from the server)."""
        return list((self.attrs.get("fields") or {}).get("labels") or [])

    def update(self, fields: Optional[JSON] = None, update: Optional[JSON] = None) -> None:
        """Edit this issue; see `Jira.update_issue`. Call refresh() afterwards
        to see the server's view of the issue."""
        self._client.update_issue(self.key, fields=fields, update=update)

    def add_label(self, *labels: str) -> None:
        """Add one or more labels, keeping existing ones."""
        self.update(update={"labels": [{"add": label} for label in labels]})
        current = self.labels
        self._set_local_labels(current + [l for l in labels if l not in current])

    def remove_label(self, *labels: str) -> None:
        """Remove one or more labels."""
        self.update(update={"labels": [{"remove": label} for label in labels]})
        self._set_local_labels([l for l in self.labels if l not in labels])

    def _set_local_labels(self, labels: List[str]) -> None:
        self.attrs.setdefault("fields", {})["labels"] = labels

    def __repr__(self) -> str:
        summary = (self.attrs.get("fields") or {}).get("summary")
        return f"<Issue {self.get('key')} {summary!r}>"
