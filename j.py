"""
jira_api - a tiny, dependency-free Jira REST API (v2) client.

Targets Jira Server / Data Center (REST API v2). Works on Python 3.6+ using
only the standard library. Mirrors the structure of gitlab.py.

Currently supported:
    * Issues (list via JQL / get, update fields, add/remove labels)
    * Projects (get, list their issues)

Pagination is intentionally not handled: list calls make a single request.

Example:
    from jira_api import Jira

    jira = Jira("https://jira.example.com", token="<personal access token>")

    for issue in jira.issues("OPS", jql="status = Open"):
        print(issue.key, issue.summary, issue.labels)

    jira.issue("OPS-123").add_label("needs-triage")

Extending:
    Subclass BaseResource and implement its abstract `_base` property (the
    resource's API path, relative to /rest/api/2). Add navigation methods that
    fetch JSON through `self._client.get_json(...)` /
    `self._client.get_json_list(...)` and wrap it in the resource class you
    want. Then add a getter on Jira if you want a top-level entry point. See
    Project / Issue below, e.g.:

        class Comment(BaseResource):
            @property
            def _base(self) -> str:
                return f"/issue/{self.get('issue_key')}/comment/{self.get('id')}"

        class MyIssue(Issue):
            def comments(self) -> List[Comment]:
                data = self._client.get_json_list(self._base + "/comment", items_key="comments")
                items = [Comment(self._client, d) for d in data]
                for c in items:
                    c.attrs.setdefault("issue_key", self.key)
                return items
"""

import json
import ssl
from abc import ABC, abstractmethod
from http.client import HTTPMessage
from typing import Dict, List, Optional, Sequence, Tuple, Union
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

__all__ = [
    "Jira",
    "JiraError",
    "BaseResource",
    "Project",
    "Issue",
]

__version__ = "0.1.0"

#: Any value that can appear in decoded JSON.
JSONValue = Union[None, bool, int, float, str, List["JSONValue"], Dict[str, "JSONValue"]]
#: A decoded JSON object as returned by the API.
JSON = Dict[str, JSONValue]
#: Query-string parameters; None values are dropped, lists are repeated.
Params = Dict[str, Union[None, bool, int, float, str, Sequence[str]]]
#: Anything that identifies a project: numeric id, "KEY", or a resource.
ProjectRef = Union[int, str, "BaseResource"]
#: Anything that identifies an issue: numeric id, "KEY-123", or an Issue.
IssueRef = Union[int, str, "Issue"]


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
    :param timeout: Socket timeout in seconds.
    :param verify_ssl: Set False to skip TLS certificate verification.
    :param max_results: Default number of issues returned by list calls.
    """

    def __init__(
        self,
        url: str,
        token: Optional[str] = None,
        timeout: float = 30,
        verify_ssl: bool = True,
        max_results: int = 50,
    ) -> None:
        self.base_url: str = url.rstrip("/") + "/rest/api/2"
        self.token: Optional[str] = token
        self.timeout: float = timeout
        self.max_results: int = max_results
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
        data: Optional[JSONValue] = None,
        raw: bool = False,
    ) -> Tuple[JSONValue, HTTPMessage]:
        """Perform a request and return (body, headers).

        `body` is decoded JSON (None for an empty response) unless `raw=True`,
        in which case it is text.
        """
        url = self.base_url + path
        if params:
            # drop None values so callers can pass optional filters freely
            params_with_values = {key: value for key, value in params.items() if value is not None}
            if params_with_values:
                url += "?" + urlencode(params_with_values, doseq=True)

        headers: Dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": f"jira_api.py/{__version__}",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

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
            response_text: str = response.read().decode("utf-8", "replace")
            response_headers: HTTPMessage = response.headers

        if raw:
            return response_text, response_headers

        parsed: JSONValue = json.loads(response_text) if response_text else None
        return parsed, response_headers

    # -- JSON helpers ------------------------------------------------------ #
    def get_json(self, path: str, params: Optional[Params] = None) -> JSON:
        """GET a single JSON object."""
        data, _ = self.request("GET", path, params=params)
        return _as_object(data, path)

    def get_json_list(
        self,
        path: str,
        params: Optional[Params] = None,
        items_key: Optional[str] = None,
    ) -> List[JSON]:
        """GET a list endpoint, returning its items as JSON dicts.

        Jira often wraps lists in an object (e.g. {"issues": [...]}); pass
        `items_key` to unwrap it. Makes a single request (no pagination).
        """
        data, _ = self.request("GET", path, params=params)
        if items_key is not None:
            data = _as_object(data, path).get(items_key)
        if data is None:
            return []
        if not isinstance(data, list):
            raise JiraError(f"GET {path}: expected a JSON list")
        return [_as_object(item, path) for item in data]

    def get_text(self, path: str, params: Optional[Params] = None) -> str:
        """GET an endpoint that returns plain text."""
        text, _ = self.request("GET", path, params=params, raw=True)
        return str(text)

    def post_json(self, path: str, data: JSONValue) -> JSON:
        """POST a JSON body; returns the response object ({} if empty)."""
        body, _ = self.request("POST", path, data=data)
        return _as_object(body, path)

    def put_json(self, path: str, data: JSONValue) -> JSON:
        """PUT a JSON body; returns the response object ({} if empty)."""
        body, _ = self.request("PUT", path, data=data)
        return _as_object(body, path)

    # -- top-level API ----------------------------------------------------- #
    def project(self, project: ProjectRef) -> "Project":
        """Fetch a project by numeric id or key ("ABC")."""
        return Project(self, self.get_json(f"/project/{_normalize_pkey(project)}"))

    def issues(
        self,
        project: Optional[ProjectRef] = None,
        jql: Optional[str] = None,
        fields: Optional[Sequence[str]] = None,
        max_results: Optional[int] = None,
    ) -> List["Issue"]:
        """List issues matching a JQL query (single request, no pagination).

        With `project`, results are limited to that project and `jql` (e.g.
        "status = Open") narrows them further. `fields` limits the returned
        fields, e.g. ["summary", "labels"].
        """
        clauses: List[str] = []
        if project is not None:
            clauses.append(f'project = "{_project_key(project)}"')
        if jql:
            clauses.append(f"({jql})" if clauses else jql)
        params: Params = {
            "jql": " AND ".join(clauses),
            "fields": ",".join(fields) if fields else None,
            "maxResults": max_results if max_results is not None else self.max_results,
        }
        data = self.get_json_list("/search", params, items_key="issues")
        return [Issue(self, d) for d in data]

    def issue(self, issue: IssueRef, fields: Optional[Sequence[str]] = None) -> "Issue":
        """Fetch one issue by key ("ABC-123") or numeric id."""
        params: Params = {"fields": ",".join(fields) if fields else None}
        return Issue(self, self.get_json(f"/issue/{_normalize_ikey(issue)}", params))

    def update_issue(
        self,
        issue: IssueRef,
        fields: Optional[JSON] = None,
        update: Optional[JSON] = None,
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
        self.put_json(f"/issue/{_normalize_ikey(issue)}", body)


def _as_object(value: JSONValue, path: str) -> JSON:
    """Return `value` as a JSON object; None becomes {}."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise JiraError(f"{path}: expected a JSON object, got {type(value).__name__}")
    return value


def _project_key(project: ProjectRef) -> str:
    """Project key/id from an int, a str, or a resource."""
    if isinstance(project, BaseResource):
        return str(project.project_key)
    return str(project)


def _normalize_pkey(project: ProjectRef) -> str:
    """Normalize a project reference to a URL-safe key or id."""
    return quote(_project_key(project), safe="")


def _normalize_ikey(issue: IssueRef) -> str:
    """Normalize an issue reference to a URL-safe key or id."""
    ref = issue.key if isinstance(issue, Issue) else issue
    return quote(str(ref), safe="")


# --------------------------------------------------------------------------- #
# Resources
# --------------------------------------------------------------------------- #
class BaseResource(ABC):
    """Abstract base class for all API objects.

    Wraps the raw JSON dict returned by Jira. Fields are available as
    attributes (`project.name`) or items (`project["name"]`); the full dict is
    in `.attrs`. Subclasses must implement `_base` (the resource's API path),
    which `refresh()` uses, and add navigation methods (e.g. `project.issues()`).
    """

    #: Attribute used for repr / equality. Override in subclasses if needed.
    _id_attr = "id"

    _client: Jira
    attrs: JSON

    def __init__(self, client: Jira, attrs: Optional[JSON]) -> None:
        # use object.__setattr__ to avoid any future __setattr__ overrides
        object.__setattr__(self, "_client", client)
        initial: JSON = dict(attrs) if attrs is not None else {}
        object.__setattr__(self, "attrs", initial)

    @property
    @abstractmethod
    def _base(self) -> str:
        """API path of this resource, e.g. "/issue/ABC-1"."""

    def __getattr__(self, name: str) -> JSONValue:
        # only called when normal lookup fails -> fall back to JSON fields
        if name == "attrs":  # not set yet (e.g. during copy/unpickle)
            raise AttributeError(name)
        if name in self.attrs:
            return self.attrs[name]
        raise AttributeError(f"{type(self).__name__} has no attribute {name!r}")

    def __getitem__(self, key: str) -> JSONValue:
        return self.attrs[key]

    def get(self, key: str, default: JSONValue = None) -> JSONValue:
        return self.attrs.get(key, default)

    def to_dict(self) -> JSON:
        return dict(self.attrs)

    @property
    def project_key(self) -> Optional[str]:
        """Key of the project this resource belongs to, if known."""
        project = self.attrs.get("project")
        if isinstance(project, dict) and isinstance(project.get("key"), str):
            return str(project["key"])
        return None

    def refresh(self) -> None:
        """Re-fetch this resource from the server, updating attrs in place."""
        self.attrs.update(self._client.get_json(self._base))

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, BaseResource)
            and type(self) is type(other)
            and self.attrs.get(self._id_attr) == other.attrs.get(self._id_attr)
        )

    def __ne__(self, other: object) -> bool:
        return not self == other

    def __hash__(self) -> int:
        return hash((type(self).__name__, self.attrs.get(self._id_attr)))

    def __repr__(self) -> str:
        return (
            f"<{type(self).__name__} {self._id_attr}={self.attrs.get(self._id_attr)!r}>"
        )


class Project(BaseResource):
    _id_attr = "key"

    @property
    def key(self) -> str:
        return str(self.attrs.get("key", ""))

    @property
    def project_key(self) -> Optional[str]:
        return self.key

    @property
    def _base(self) -> str:
        return f"/project/{_normalize_pkey(self)}"

    def issues(
        self,
        jql: Optional[str] = None,
        fields: Optional[Sequence[str]] = None,
        max_results: Optional[int] = None,
    ) -> List["Issue"]:
        return self._client.issues(self, jql=jql, fields=fields, max_results=max_results)

    def issue(self, issue: IssueRef) -> "Issue":
        return self._client.issue(issue)

    def __repr__(self) -> str:
        return f"<Project key={self.get('key')!r} name={self.get('name')!r}>"


class Issue(BaseResource):
    """A Jira issue.

    Entries of `issue.fields` are also exposed as attributes, so
    `issue.summary` is shorthand for `issue.fields["summary"]`.
    """

    _id_attr = "key"

    @property
    def key(self) -> str:
        return str(self.attrs.get("key", ""))

    @property
    def fields(self) -> JSON:
        fields = self.attrs.get("fields")
        return fields if isinstance(fields, dict) else {}

    @property
    def project_key(self) -> Optional[str]:
        project = self.fields.get("project")
        if isinstance(project, dict) and isinstance(project.get("key"), str):
            return str(project["key"])
        return self.key.rsplit("-", 1)[0] if "-" in self.key else None

    @property
    def labels(self) -> List[str]:
        """Labels as last fetched (call refresh() to re-read from the server)."""
        labels = self.fields.get("labels")
        if not isinstance(labels, list):
            return []
        return [label for label in labels if isinstance(label, str)]

    @property
    def _base(self) -> str:
        return f"/issue/{_normalize_ikey(self)}"

    def __getattr__(self, name: str) -> JSONValue:
        if name == "attrs":  # not set yet (e.g. during copy/unpickle)
            raise AttributeError(name)
        if name in self.attrs:
            return self.attrs[name]
        fields = self.attrs.get("fields")
        if isinstance(fields, dict) and name in fields:
            return fields[name]
        raise AttributeError(f"{type(self).__name__} has no attribute {name!r}")

    def update(self, fields: Optional[JSON] = None, update: Optional[JSON] = None) -> None:
        """Edit this issue; see `Jira.update_issue`. Call refresh() afterwards
        to see the server's view of the issue."""
        self._client.update_issue(self, fields=fields, update=update)

    def add_label(self, *labels: str) -> None:
        """Add one or more labels, keeping existing ones."""
        ops: List[JSONValue] = [{"add": label} for label in labels]
        self.update(update={"labels": ops})
        current = self.labels
        self._set_local_labels(current + [label for label in labels if label not in current])

    def remove_label(self, *labels: str) -> None:
        """Remove one or more labels."""
        ops: List[JSONValue] = [{"remove": label} for label in labels]
        self.update(update={"labels": ops})
        self._set_local_labels([label for label in self.labels if label not in labels])

    def _set_local_labels(self, labels: List[str]) -> None:
        fields = self.fields
        new_labels: List[JSONValue] = list(labels)
        fields["labels"] = new_labels
        self.attrs["fields"] = fields

    def __repr__(self) -> str:
        return f"<Issue {self.key} {self.fields.get('summary')!r}>"
