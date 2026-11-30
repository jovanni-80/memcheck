"""
gitlab_api - a tiny, dependency-free GitLab REST API (v4) client.

Works on Python 3.6+ using only the standard library.

Currently supported:
    * Merge requests (list / get, plus their pipelines)
    * Pipelines (get, list jobs)
    * Jobs (get, fetch trace/log)

Example:
    from gitlab_api import GitLab

    gl = GitLab("https://gitlab.example.com", token="glpat-...")

    for mr in gl.merge_requests("group/project", state="opened"):
        print(mr.iid, mr.title)
        for pipeline in mr.pipelines():
            for job in pipeline.jobs():
                print(job.name, job.status)
                print(job.trace())

Extending:
    Subclass BaseResource and implement its abstract `_base` property (the
    resource's API path). Add navigation methods that fetch JSON through
    `self._client.get_json(...)` / `self._client.get_json_list(...)` and wrap
    it in the resource class you want. Then add a getter on GitLab if you want
    a top-level entry point. See MergeRequest / Pipeline / Job below, e.g.:

        class Issue(BaseResource):
            _id_attr = "iid"

            @property
            def _base(self) -> str:
                return f"/projects/{self.project_id}/issues/{self.iid}"

            def notes(self) -> List["Note"]:
                data = self._client.get_json_list(self._base + "/notes")
                return [Note(self._client, d) for d in data]
"""

import json
import ssl
from abc import ABC, abstractmethod
from http.client import HTTPMessage
from typing import Any, Dict, Iterable, List, Optional, Tuple, Union
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

__all__ = [
    "GitLab",
    "GitLabError",
    "BaseResource",
    "Project",
    "MergeRequest",
    "Pipeline",
    "Job",
]

__version__ = "0.1.0"

#: A decoded JSON object as returned by the API.
JSON = Dict[str, Any]
#: Query-string parameters; None values are dropped, lists are repeated.
Params = Dict[str, Any]
#: Anything that identifies a project: numeric id, "group/name" path, or a resource.
ProjectRef = Union[int, str, "BaseResource"]


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class GitLabError(Exception):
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
class GitLab:
    """Thin HTTP client for the GitLab v4 REST API.

    :param url: Base URL of the GitLab instance, e.g. "https://gitlab.com".
    :param token: Personal/project access token (sent as PRIVATE-TOKEN).
    :param timeout: Socket timeout in seconds.
    :param verify_ssl: Set False to skip TLS certificate verification.
    :param per_page: Page size used when auto-paginating lists.
    """

    def __init__(
        self,
        url: str,
        token: Optional[str] = None,
        timeout: float = 30,
        verify_ssl: bool = True,
        per_page: int = 100,
    ) -> None:
        self.base_url: str = url.rstrip("/") + "/api/v4"
        self.token: Optional[str] = token
        self.timeout: float = timeout
        self.per_page: int = per_page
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
        raw: bool = False,
    ) -> Tuple[Any, HTTPMessage]:
        """Perform a request and return (body, headers).

        `body` is decoded JSON unless `raw=True`, in which case it is text.
        """
        url = self.base_url + path
        if params:
            # drop None values so callers can pass optional filters freely
            params_with_values = {key: value for key, value in params.items() if value is not None}
            if params_with_values:
                url += "?" + urlencode(params_with_values, doseq=True)

        headers: dict[str,str] = {
            "Accept": "application/json",
            "User-Agent": f"gitlab_api.py/{__version__}",
        }
        if self.token:
            headers["PRIVATE-TOKEN"] = self.token

        payload: Optional[bytes] = None
        if data is not None:
            payload = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"

        request = Request(url, data=payload, headers=headers, method=method.upper())
        try:
            response = urlopen(request, timeout=self.timeout, context=self._ssl_context)
        except HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            raise GitLabError(
                f"{method.upper()} {path} failed: {e.code} {body[:200]}",
                status=e.code,
                body=body,
            )
        except URLError as e:
            raise GitLabError(f"{method.upper()} {path} failed: {e.reason}")

        with response:
            response_text = response.read().decode("utf-8", "replace")
            response_headers = response.headers

        if raw:
            return response_text, response_headers

        return (json.loads(response_text) if response_text else None), response_headers

    # -- JSON helpers ------------------------------------------------------ #
    def get_json(self, path: str, params: Optional[Params] = None) -> JSON:
        """GET a single JSON object."""
        data, _ = self.request("GET", path, params=params)
        return dict(data or {})

    def get_json_list(
        self,
        path: str,
        params: Optional[Params] = None,
        all_pages: bool = True,
        limit: Optional[int] = None,
    ) -> List[JSON]:
        """GET a list endpoint, returning its items as JSON dicts.

        Follows GitLab's X-Next-Page header when `all_pages` is True.
        `limit` caps the total number of returned items.
        """
        query: Params = dict(params or {})
        query.setdefault("per_page", self.per_page)
        query.setdefault("page", 1)

        results: List[JSON] = []
        while True:
            data, headers = self.request("GET", path, params=query)
            for item in data or []:
                results.append(item)
                if limit is not None and len(results) >= limit:
                    return results
            next_page = headers.get("X-Next-Page")
            if not all_pages or not next_page:
                return results
            query["page"] = next_page

    def get_text(self, path: str, params: Optional[Params] = None) -> str:
        """GET an endpoint that returns plain text (e.g. job traces)."""
        text, _ = self.request("GET", path, params=params, raw=True)
        return str(text)

    # -- top-level API ----------------------------------------------------- #
    def project(self, project: ProjectRef) -> "Project":
        """Fetch a project by numeric id or "group/name" path."""
        return Project(self, self.get_json(f"/projects/{_normalize_pid(project)}"))

    def merge_requests(
        self,
        project: Optional[ProjectRef] = None,
        all_pages: bool = True,
        limit: Optional[int] = None,
        **filters: Any,
    ) -> List["MergeRequest"]:
        """List merge requests.

        With `project`, lists that project's MRs; otherwise lists MRs visible
        to the token (GET /merge_requests). Any GitLab filter can be passed as
        a keyword, e.g. state="opened", author_username="bob", labels="bug".
        Pass all_pages=False or limit=N to control pagination.
        """
        if project is None:
            path = "/merge_requests"
        else:
            path = f"/projects/{_normalize_pid(project)}/merge_requests"
        data = self.get_json_list(path, filters, all_pages=all_pages, limit=limit)
        return [MergeRequest(self, d) for d in data]

    def merge_request(self, project: ProjectRef, iid: int) -> "MergeRequest":
        """Fetch one merge request by project and MR iid (the !number)."""
        data = self.get_json(f"/projects/{_normalize_pid(project)}/merge_requests/{iid}")
        return MergeRequest(self, data)

    def pipeline(self, project: ProjectRef, pipeline_id: int) -> "Pipeline":
        """Fetch one pipeline by project and pipeline id."""
        data = self.get_json(f"/projects/{_normalize_pid(project)}/pipelines/{pipeline_id}")
        return Pipeline(self, data)

    def job(self, project: ProjectRef, job_id: int) -> "Job":
        """Fetch one job by project and job id."""
        return Job(self, self.get_json(f"/projects/{_normalize_pid(project)}/jobs/{job_id}"))

    def job_trace(self, project: ProjectRef, job_id: int) -> str:
        """Fetch a job's log without fetching the job object first."""
        return self.get_text(f"/projects/{_normalize_pid(project)}/jobs/{job_id}/trace")


def _normalize_pid(project: ProjectRef) -> str:
    """Normalize a project reference to a URL-safe id.

    Accepts an int id, a "group/name" path, or a Project/BaseResource.
    """
    ref = project.project_id if isinstance(project, BaseResource) else project
    return quote(str(ref), safe="")


# --------------------------------------------------------------------------- #
# Resources
# --------------------------------------------------------------------------- #
class BaseResource(ABC):
    """Abstract base class for all API objects.

    Wraps the raw JSON dict returned by GitLab. Fields are available as
    attributes (`mr.title`) or items (`mr["title"]`); the full dict is in
    `.attrs`. Subclasses must implement `_base` (the resource's API path),
    which `refresh()` uses, and add navigation methods (e.g. `pipeline.jobs()`).
    """

    #: Attribute used for repr / equality. Override in subclasses if needed.
    _id_attr = "id"

    _client: GitLab
    attrs: JSON

    def __init__(self, client: GitLab, attrs: Optional[JSON]) -> None:
        # use object.__setattr__ to avoid any future __setattr__ overrides
        object.__setattr__(self, "_client", client)
        object.__setattr__(self, "attrs", dict(attrs or {}))

    @property
    @abstractmethod
    def _base(self) -> str:
        """API path of this resource, e.g. "/projects/1/jobs/2"."""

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

    @property
    def project_id(self) -> Optional[int]:
        """Project id this resource belongs to (most resources carry it)."""
        return self.attrs.get("project_id")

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
    @property
    def project_id(self) -> Optional[int]:
        return self.attrs.get("id")

    @property
    def _base(self) -> str:
        return f"/projects/{self.id}"

    def merge_requests(self, **filters: Any) -> List["MergeRequest"]:
        return self._client.merge_requests(self.id, **filters)

    def merge_request(self, iid: int) -> "MergeRequest":
        return self._client.merge_request(self.id, iid)

    def pipeline(self, pipeline_id: int) -> "Pipeline":
        return self._client.pipeline(self.id, pipeline_id)

    def __repr__(self) -> str:
        return (
            f"<Project id={self.get('id')!r} path={self.get('path_with_namespace')!r}>"
        )


class MergeRequest(BaseResource):
    _id_attr = "iid"

    @property
    def _base(self) -> str:
        return f"/projects/{self.project_id}/merge_requests/{self.iid}"

    def pipelines(self, **params: Any) -> List["Pipeline"]:
        """Pipelines run for this MR, newest first.

        Note: GitLab's MR pipelines endpoint returns abbreviated pipeline
        objects; call `.refresh()` on one for full details.
        """
        data = self._client.get_json_list(self._base + "/pipelines", params)
        items = [Pipeline(self._client, d) for d in data]
        for p in items:
            # the MR endpoint omits project_id on some GitLab versions
            p.attrs.setdefault("project_id", self.project_id)

        return items

    def latest_pipeline(self) -> Optional["Pipeline"]:
        """The MR's head pipeline (full object), or None."""
        if not self.get("head_pipeline"):
            self.refresh()
        head = self.get("head_pipeline")
        if not head:
            return None
        data = self._client.get_json(
            f"/projects/{self.project_id}/pipelines/{head['id']}"
        )
        return Pipeline(self._client, data)

    def changes(self) -> List[JSON]:
        """Raw diff data (GET .../diffs)."""
        return self._client.get_json_list(self._base + "/diffs")

    def __repr__(self) -> str:
        return f"<MergeRequest !{self.get('iid')} {self.get('title')!r}>"


class Pipeline(BaseResource):
    @property
    def _base(self) -> str:
        return f"/projects/{self.project_id}/pipelines/{self.id}"

    def jobs(
        self,
        scope: Optional[Union[str, Iterable[str]]] = None,
        include_retried: Optional[bool] = None,
        **params: Any,
    ) -> List["Job"]:
        """Jobs in this pipeline. `scope` can be e.g. "failed" or ["failed", "canceled"]."""
        if scope is not None:
            params["scope[]"] = [scope] if isinstance(scope, str) else list(scope)
        if include_retried is not None:
            params["include_retried"] = str(include_retried).lower()
        data = self._client.get_json_list(self._base + "/jobs", params)
        items = [Job(self._client, d) for d in data]
        for j in items:
            j.attrs.setdefault("project_id", self.project_id)
        return items

    def failed_jobs(self) -> List["Job"]:
        return self.jobs(scope="failed")

    def traces(self, **job_filters: Any) -> Dict[str, str]:
        """Dict of {job name: trace text} for jobs in this pipeline."""
        return {job.name: job.trace() for job in self.jobs(**job_filters)}

    def __repr__(self) -> str:
        return (
            f"<Pipeline id={self.get('id')!r} status={self.get('status')!r} "
            f"ref={self.get('ref')!r}>"
        )


class Job(BaseResource):
    @property
    def project_id(self) -> Optional[int]:
        # Job JSON has no project_id field but includes pipeline.project_id
        project_id = self.attrs.get("project_id")
        if project_id is None:
           project_id = (self.attrs.get("pipeline") or {}).get("project_id")
        return project_id

    @property
    def _base(self) -> str:
        return f"/projects/{self.project_id}/jobs/{self.id}"

    def trace(self) -> str:
        """The job's log as text."""
        return self._client.get_text(self._base + "/trace")

    def __repr__(self) -> str:
        return (
            f"<Job id={self.get('id')!r} name={self.get('name')!r} "
            f"status={self.get('status')!r}>"
        )

