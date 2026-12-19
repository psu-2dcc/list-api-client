"""LiST REST client: samples, activities, files, imports, inventory."""

from __future__ import annotations

import logging
import mimetypes
from contextlib import ExitStack
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Iterable, Literal, Sequence
from urllib.parse import quote, urljoin

import requests

from listapi import ids
from listapi._jwt import post_for_jwt
from listapi.errors import FeatureNotSupported, ListApiError
from listapi.input import InputMetadata, InputNamespace, PushResult
from listapi.instruments import (
    MAX_EVENTS_PER_PUSH,
    InstrumentEvent,
    InstrumentPushError,
    InstrumentPushResult,
)

logger = logging.getLogger(__name__)

_DEFAULT_PAGE_SIZE = 100
_ACTIVITY_QUERY_MAX_SAMPLES = 100

# Refresh proactively once the JWT is this close to expiring, rather than
# waiting to be turned away with a 401.
_REFRESH_MARGIN_SEC = 60


class Client:
    """Session-backed LiST API client (Bearer JWT and/or X-API-Key).

    The JWT's lifetime is set by the server (``X-Token-Expiration`` on
    sign-in/refresh), not fixed here. However it was obtained — API key,
    Entra, or Shibboleth — ``POST auth/jwt/api`` with the current JWT as a
    bearer token returns a fresh one while the old one is still valid; see
    :meth:`refresh`. ``request`` calls this proactively near expiry and once
    on a 401, so a long-lived script generally never has to re-run sign-in.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        jwt: str | None = None,
        api_version: int = 2,
        jwt_expiration: datetime | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.jwt = jwt
        self.api_version = api_version
        self.jwt_expiration = jwt_expiration
        self._upload_many_missing = False  # set once upload-many answered 404/405 for an existing activity
        self._session = requests.Session()
        if jwt:
            self._session.headers["Authorization"] = f"Bearer {jwt}"
        if api_key:
            self._session.headers["X-API-Key"] = api_key
        self._session.headers.setdefault("Accept", "application/json")
        #: Input queue (Gatekeeper pushes): ``client.input.push(...)``; see :mod:`listapi.input`.
        self.input = InputNamespace(self)
        self._server_info: dict[str, Any] | None = None
        #: Probe the server once and refuse early on a build without instrument history
        #: (see :meth:`instrument_history_supported`). Set False to skip the probe.
        self.check_server = True
        self._instrument_history_supported: bool | None = None

    def refresh(self) -> bool:
        """
        Exchange the current JWT for a new one via ``POST auth/jwt/api``.

        Works regardless of how the original JWT was obtained (API key, Entra,
        or Shibboleth) as long as it hasn't expired yet. Returns ``False``
        (leaving the client's JWT untouched) if there is no JWT to refresh or
        the exchange fails; callers needing a hard failure should re-run the
        original sign-in instead.
        """
        if not self.jwt:
            return False
        token, expiration = post_for_jwt(self.base_url, "auth/jwt/api", bearer=self.jwt)
        if not token:
            return False
        self.jwt = token
        self.jwt_expiration = expiration
        self._session.headers["Authorization"] = f"Bearer {token}"
        return True

    def _jwt_near_expiry(self) -> bool:
        if not self.jwt or not self.jwt_expiration:
            return False
        remaining = (self.jwt_expiration - datetime.now(timezone.utc)).total_seconds()
        return remaining <= _REFRESH_MARGIN_SEC

    # -- URL helpers ----------------------------------------------------------

    def _api(self, path: str, *, version: int | None = None) -> str:
        ver = self.api_version if version is None else version
        rel = path.lstrip("/")
        return urljoin(self.base_url + "/", f"api/v{ver}/{rel}")

    def _abs(self, path_or_url: str) -> str:
        if path_or_url.startswith("http://") or path_or_url.startswith("https://"):
            return path_or_url
        return urljoin(self.base_url + "/", path_or_url.lstrip("/"))

    def _request(
        self,
        method: str,
        url: str,
        *,
        timeout: float = 120,
        **kwargs: Any,
    ) -> requests.Response:
        if self._jwt_near_expiry():
            self.refresh()
        logger.debug("%s %s", method.upper(), url)
        kwargs.setdefault("allow_redirects", False)  # surfaced by _raise as RedirectError
        resp = self._session.request(method, url, timeout=timeout, **kwargs)
        if resp.status_code == 401 and self.jwt and self.refresh():
            logger.debug("401 on %s %s; refreshed JWT and retrying once", method.upper(), url)
            resp = self._session.request(method, url, timeout=timeout, **kwargs)
        return resp

    def _raise(self, resp: requests.Response, what: str) -> None:
        if resp.ok and not 300 <= resp.status_code < 400:
            return
        raise ListApiError.from_response(resp, what)

    def request(
        self,
        method: str,
        path: str,
        *,
        version: int | None = None,
        timeout: float = 120,
        **kwargs: Any,
    ) -> Any:
        """
        Call any LiST API path with the current auth (Bearer JWT and/or X-API-Key).

        ``path`` is under ``/api/v{version}/`` (default: this client's ``api_version``),
        e.g. ``"projects"`` or ``"samples/MBE2.123/notes"``. Absolute ``http(s)://…``
        URLs are also accepted. Returns parsed JSON when the body is JSON; otherwise
        the raw :class:`requests.Response`. Raises :class:`ListApiError` on 4xx/5xx.

        See ``{url}/swagger`` for available routes.
        """
        if path.startswith("http://") or path.startswith("https://"):
            url = path
        else:
            url = self._api(path, version=version)
        resp = self._request(method, url, timeout=timeout, **kwargs)
        self._raise(resp, f"{method.upper()} {path}")
        if not resp.content:
            return None
        content_type = (resp.headers.get("Content-Type") or "").lower()
        if "json" in content_type:
            return resp.json()
        try:
            return resp.json()
        except ValueError:
            return resp

    def server_info(self, *, refresh: bool = False) -> dict[str, Any]:
        """
        Which LiST build this is: ``GET api/v1/system-config`` (anonymous) ``build`` block —
        ``branch``, ``commitHash``, ``buildDate``, ``version`` — plus ``environment``. Cached per
        client; ``refresh=True`` asks again. The build's ``version`` is not a feature level (production
        reports ``1.0.0``); use feature checks such as ``client.input.supported()``.
        """
        if self._server_info is None or refresh:
            data = self.get("system-config", version=1)
            if not isinstance(data, dict):
                raise ValueError(f"Expected object from system-config, got {type(data)}")
            info = dict(data.get("build") or {})
            info["environment"] = data.get("environment")
            self._server_info = info
        return dict(self._server_info)

    def whoami(self) -> dict[str, Any]:
        """
        ``GET api/v1/users/current`` — who the server thinks signed you in.

        Includes ``Id``, ``Login``, ``Eppn``, ``AuthMethod`` (``"msal"``,
        ``"shibboleth"``, or absent for anonymous/API-key access), name, roles
        and more. Works with any auth (JWT, API key, or none — an anonymous
        caller gets the community role back rather than an error).
        """
        return self.get("users/current", version=1)

    def whoami_str(self) -> str:
        """Human-readable summary of :meth:`whoami`."""
        me = self.whoami()
        first = me.get("firstName")
        last = me.get("lastName")
        eppn = me.get("eppn")

        role_id = me.get("selectedRole")
        role = next((r["name"] for r in me.get("roles", []) if r["id"] == role_id), None)

        return f"{first} {last} <{eppn}> — role: {role} (auth: {me.get('authMethod')})"

    def get(self, path: str, **kwargs: Any) -> Any:
        """GET helper — see :meth:`request`."""
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> Any:
        """POST helper — see :meth:`request`."""
        return self.request("POST", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> Any:
        """PUT helper — see :meth:`request`."""
        return self.request("PUT", path, **kwargs)

    def patch(self, path: str, **kwargs: Any) -> Any:
        """PATCH helper — see :meth:`request`."""
        return self.request("PATCH", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> Any:
        """DELETE helper — see :meth:`request`."""
        return self.request("DELETE", path, **kwargs)

    # -- Samples --------------------------------------------------------------

    def get_sample(self, sample: int | str | dict[str, Any]) -> dict[str, Any]:
        """GET /api/v{n}/samples/{idOrLabel}."""
        ref = ids.sample_ref(sample)
        url = self._api(f"samples/{ref}")
        resp = self._request("GET", url)
        self._raise(resp, f"GET samples/{ref}")
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError(f"Expected object from get_sample, got {type(data)}")
        return data

    def find_samples(
        self,
        *,
        syn_instrument: str | None = None,
        syn_technique: str | None = None,
        char_instrument: str | None = None,
        char_technique: str | None = None,
        materials: list[int] | None = None,
        material_names: list[str] | None = None,
        elements: list[str] | None = None,
        grown_after: str | date | datetime | None = None,
        grown_before: str | date | datetime | None = None,
        sample_id: str | None = None,
        label: str | None = None,
        page_size: int = _DEFAULT_PAGE_SIZE,
        limit: int | None = None,
        **criteria: Any,
    ) -> list[dict[str, Any]]:
        """
        POST /api/v{n}/samples/search — auto-page until exhausted (or ``limit`` rows).

        Synthesis and characterization filters are independent and can be combined
        (same as SampleSearchCriteria on the server):

        - ``syn_instrument`` / ``syn_technique`` → ``instrumentId`` / ``techniqueId``
        - ``char_instrument`` / ``char_technique`` → ``characterizationInstrumentId`` /
          ``characterizationTechniqueId``
        - ``materials`` → catalog material ids; ``material_names`` → names (server resolves
          to ids); ``elements`` → chemical symbols (server resolves to materials)

        Extra kwargs are merged into the search body (camelCase keys preferred).
        Use ``search_kind`` for Active | Snapshot | Both (SampleSearchCriteria.Kind).
        """
        body = _sample_search_body(
            syn_instrument=syn_instrument,
            syn_technique=syn_technique,
            char_instrument=char_instrument,
            char_technique=char_technique,
            materials=materials,
            material_names=material_names,
            elements=elements,
            grown_after=grown_after,
            grown_before=grown_before,
            sample_id=sample_id,
            label=label,
            **criteria,
        )
        return self._paged_search("samples/search", body, page_size=page_size, limit=limit)

    def sample_stats(
        self,
        *,
        syn_instrument: str | None = None,
        syn_technique: str | None = None,
        char_instrument: str | None = None,
        char_technique: str | None = None,
        materials: list[int] | None = None,
        material_names: list[str] | None = None,
        elements: list[str] | None = None,
        grown_after: str | date | datetime | None = None,
        grown_before: str | date | datetime | None = None,
        sample_id: str | None = None,
        label: str | None = None,
        **criteria: Any,
    ) -> list[dict[str, Any]]:
        """
        POST /api/v{n}/sample-stat — aggregated sample statistics for the filter.

        Uses the same SampleSearchCriteria filters as :meth:`find_samples` (no paging).
        Each row includes counts plus technique / instrument / faculty / researcher /
        substrate / status / materials and characterization breakdowns.
        Requires the SampleStatistics privilege on the LiST side.
        """
        body = _sample_search_body(
            syn_instrument=syn_instrument,
            syn_technique=syn_technique,
            char_instrument=char_instrument,
            char_technique=char_technique,
            materials=materials,
            material_names=material_names,
            elements=elements,
            grown_after=grown_after,
            grown_before=grown_before,
            sample_id=sample_id,
            label=label,
            **criteria,
        )
        data = self.post("sample-stat", json=body)
        if data is None:
            return []
        if not isinstance(data, list):
            raise ValueError(f"Expected list from sample_stats, got {type(data)}")
        return data

    def query_activities(
        self,
        samples: Iterable[int | str | dict[str, Any]],
        *,
        processing_types: list[str] | None = None,
        char_techniques: list[str] | None = None,
        char_instruments: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """
        POST /api/v{n}/samples/activities/query — activities and recipes for many samples.

        Use :meth:`find_samples` for discovery, then pass the results (sample dicts or
        numeric ids). Returns one row per readable sample:
        ``{"sampleId", "sampleLabel", "activities": [...]}`` with full activity
        associations, recipes and file metadata (never file content; download via
        :meth:`file_bytes`). Unknown / unreadable samples are omitted; a sample with no
        matching activity has an empty ``activities`` list.

        At least one filter is required (else the server returns 400):

        - ``processing_types``: any of ``PREP``, ``SYN``, ``POST``
        - ``char_techniques`` / ``char_instruments``: characterization technique /
          instrument ids. Combined with AND; each instrument must belong to one of the
          techniques, otherwise the server returns 400.

        The server accepts at most 100 samples per call; larger inputs are split into
        several requests and the results concatenated.
        """
        sample_ids = list(
            dict.fromkeys(ids.sample_numeric_id(s) for s in samples)
        )
        body: dict[str, Any] = {}
        if processing_types is not None:
            body["processingTypes"] = [t.strip().upper() for t in processing_types]
        if char_techniques is not None:
            body["characterizationTechniqueIds"] = list(char_techniques)
        if char_instruments is not None:
            body["characterizationInstrumentIds"] = list(char_instruments)

        results: list[dict[str, Any]] = []
        for i in range(0, len(sample_ids), _ACTIVITY_QUERY_MAX_SAMPLES):
            chunk = sample_ids[i : i + _ACTIVITY_QUERY_MAX_SAMPLES]
            data = self.post("samples/activities/query", json={**body, "sampleIds": chunk})
            if not isinstance(data, dict):
                raise ValueError(f"Expected object from query_activities, got {type(data)}")
            rows = data.get("samples") or data.get("Samples") or []
            results.extend(row for row in rows if isinstance(row, dict))
        return results

    def create_sample(self, **fields: Any) -> dict[str, Any]:
        """
        POST /api/v{n}/samples/add-to-inventory.

        Accepts ``researcher_key`` as an alias for ``researcherKey``.
        Returns the first created sample DTO (unwraps ``samples[0]`` from the response).
        """
        body = {k: v for k, v in fields.items() if v is not None}
        if "researcher_key" in body and "researcherKey" not in body:
            body["researcherKey"] = body.pop("researcher_key")
        elif "researcher_key" in body:
            body.pop("researcher_key")
        url = self._api("samples/add-to-inventory")
        resp = self._request("POST", url, json=body)
        self._raise(resp, "POST samples/add-to-inventory")
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError(f"Expected object from create_sample, got {type(data)}")
        samples = data.get("samples") or data.get("Samples")
        if isinstance(samples, list) and samples:
            first = samples[0]
            if isinstance(first, dict):
                return first
            raise ValueError("create_sample: samples[0] is not an object")
        # Already a sample-shaped payload (no wrapper).
        if data.get("sampleLabel") is not None or data.get("SampleLabel") is not None:
            return data
        if data.get("id") is not None or data.get("ID") is not None:
            return data
        raise ValueError(f"create_sample: response has no samples[]: {data!r}")

    # -- Notes (samples and sample activities) ---------------------------------
    #
    # Same server contract for both owners: the POST is an upsert per item
    # (``id`` null/0 inserts, an existing ``id`` updates only if title, text or
    # visibility changed), notes left out are **not** deleted, and the result is
    # every note the caller may read. ``text`` is HTML that the server sanitizes,
    # so the stored text can differ from what was sent. ``visibility``: ``P``
    # (on publication), ``U`` (user/PI, default), ``I`` (internal).

    def get_sample_notes(self, sample: int | str | dict[str, Any]) -> list[dict[str, Any]]:
        """GET /api/v{n}/samples/{idOrLabel}/notes (only notes the caller may read)."""
        return self._get_notes(f"samples/{ids.sample_ref(sample)}")

    def save_sample_notes(
        self, sample: int | str | dict[str, Any], notes: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """POST /api/v{n}/samples/{idOrLabel}/notes — upsert; returns all readable notes."""
        return self._save_notes(f"samples/{ids.sample_ref(sample)}", notes)

    def add_sample_note(
        self,
        sample: int | str | dict[str, Any],
        title: str,
        text: str,
        *,
        visibility: Literal["P", "U", "I"] = "U",
    ) -> dict[str, Any]:
        """Insert one note on a sample and return it as saved."""
        return self._add_note(f"samples/{ids.sample_ref(sample)}", title, text, visibility)

    def upsert_sample_note_by_title(
        self,
        sample: int | str | dict[str, Any],
        title: str,
        text: str,
        *,
        visibility: Literal["P", "U", "I"] = "U",
    ) -> dict[str, Any]:
        """Update the sample note with this exact title, else insert it (idempotent re-runs)."""
        return self._upsert_note(f"samples/{ids.sample_ref(sample)}", title, text, visibility)

    def delete_sample_note(self, sample: int | str | dict[str, Any], note_id: int) -> None:
        """DELETE /api/v{n}/samples/{idOrLabel}/notes/{noteId}."""
        self._delete_note(f"samples/{ids.sample_ref(sample)}", note_id)

    def get_activity_notes(self, activity: int | str | dict[str, Any]) -> list[dict[str, Any]]:
        """GET /api/v{n}/sample-activities/{id}/notes (only notes the caller may read)."""
        return self._get_notes(f"sample-activities/{ids.activity_id(activity)}")

    def save_activity_notes(
        self, activity: int | str | dict[str, Any], notes: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """POST /api/v{n}/sample-activities/{id}/notes — upsert; returns all readable notes."""
        return self._save_notes(f"sample-activities/{ids.activity_id(activity)}", notes)

    def add_activity_note(
        self,
        activity: int | str | dict[str, Any],
        title: str,
        text: str,
        *,
        visibility: Literal["P", "U", "I"] = "U",
    ) -> dict[str, Any]:
        """Insert one note on a sample activity and return it as saved."""
        return self._add_note(
            f"sample-activities/{ids.activity_id(activity)}", title, text, visibility
        )

    def upsert_activity_note_by_title(
        self,
        activity: int | str | dict[str, Any],
        title: str,
        text: str,
        *,
        visibility: Literal["P", "U", "I"] = "U",
    ) -> dict[str, Any]:
        """Update the activity note with this exact title, else insert it (idempotent re-runs)."""
        return self._upsert_note(
            f"sample-activities/{ids.activity_id(activity)}", title, text, visibility
        )

    def delete_activity_note(self, activity: int | str | dict[str, Any], note_id: int) -> None:
        """DELETE /api/v{n}/sample-activities/{id}/notes/{noteId}."""
        self._delete_note(f"sample-activities/{ids.activity_id(activity)}", note_id)

    def _get_notes(self, owner: str) -> list[dict[str, Any]]:
        resp = self._request("GET", self._api(f"{owner}/notes"))
        self._raise(resp, f"GET {owner}/notes")
        return _note_list(resp.json(), f"GET {owner}/notes")

    def _save_notes(self, owner: str, notes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        resp = self._request("POST", self._api(f"{owner}/notes"), json=notes)
        self._raise(resp, f"POST {owner}/notes")
        return _note_list(resp.json(), f"POST {owner}/notes")

    def _add_note(self, owner: str, title: str, text: str, visibility: str) -> dict[str, Any]:
        # The POST does not report the new id: take the note with this title
        # whose id was not there before, else the newest one with this title.
        before = {n.get("id") for n in self._get_notes(owner)}
        saved = self._save_notes(
            owner, [{"id": None, "title": title, "text": text, "visibility": visibility}]
        )
        matches = [n for n in saved if n.get("title") == title]
        new = [n for n in matches if n.get("id") not in before]
        note = _newest_note(new or matches)
        if note is None:
            raise ValueError(f"{owner}: saved note {title!r} not found in response")
        return note

    def _upsert_note(self, owner: str, title: str, text: str, visibility: str) -> dict[str, Any]:
        # If several notes share the title, the newest one is updated.
        existing = _newest_note(n for n in self._get_notes(owner) if n.get("title") == title)
        if existing is None or not existing.get("id"):
            return self._add_note(owner, title, text, visibility)
        note_id = existing["id"]
        saved = self._save_notes(
            owner, [{"id": note_id, "title": title, "text": text, "visibility": visibility}]
        )
        for note in saved:
            if note.get("id") == note_id:
                return note
        raise ValueError(f"{owner}: note {note_id} not found in response")

    def _delete_note(self, owner: str, note_id: int) -> None:
        resp = self._request("DELETE", self._api(f"{owner}/notes/{note_id}"))
        self._raise(resp, f"DELETE {owner}/notes/{note_id}")

    # -- Data packages --------------------------------------------------------

    def get_data_package(self, id_or_doi: str | int) -> dict[str, Any]:
        """GET /api/v{n}/data-packages/{idOrDoi}."""
        ref = str(id_or_doi)
        url = self._api(f"data-packages/{ref}")
        resp = self._request("GET", url)
        self._raise(resp, f"GET data-packages/{ref}")
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError(f"Expected object from get_data_package, got {type(data)}")
        return data

    def find_data_packages(
        self,
        *,
        page_size: int = _DEFAULT_PAGE_SIZE,
        **criteria: Any,
    ) -> list[dict[str, Any]]:
        """POST /api/v{n}/data-packages/search — auto-page."""
        body = {k: v for k, v in criteria.items() if v is not None}
        return self._paged_search("data-packages/search", body, page_size=page_size)

    # -- Projects -------------------------------------------------------------

    def list_projects(self) -> list[dict[str, Any]]:
        """
        GET /api/v1/projects — every project the caller can read (v1 only).

        Includes ``category``, the PI institution class: ``R1``, ``NR1``
        (non-R1 academic), ``G`` (government), ``Ind``, ``Int``, ``O``.
        """
        data = self.get("projects", version=1)
        if not isinstance(data, list):
            raise ValueError(f"Expected list from list_projects, got {type(data)}")
        return data

    # -- Publications ---------------------------------------------------------

    def list_publications(self) -> list[dict[str, Any]]:
        """GET /api/v{n}/publications — every publication the caller can read."""
        data = self.get("publications")
        if not isinstance(data, list):
            raise ValueError(f"Expected list from list_publications, got {type(data)}")
        return data

    def get_publication(self, id_or_doi: str | int) -> dict[str, Any]:
        """GET /api/v{n}/publications/by-id-or-doi?idOrDoi=… (DOI slashes need no escaping)."""
        ref = str(id_or_doi)
        data = self.get("publications/by-id-or-doi", params={"idOrDoi": ref})
        if not isinstance(data, dict):
            raise ValueError(f"Expected object from get_publication, got {type(data)}")
        return data

    def find_publications(
        self,
        *,
        search_text: str | None = None,
        elements: Iterable[str] | None = None,
        materials: Iterable[int] | None = None,
        publication_type: str | None = None,
        science_driver: int | None = None,
        date_from: str | date | None = None,
        date_to: str | date | None = None,
        work_type: str | None = None,
        drafts_only: bool = False,
        instrument_doi: str | None = None,
        page_size: int = _DEFAULT_PAGE_SIZE,
    ) -> list[dict[str, Any]]:
        """
        POST /api/v{n}/publications/search — auto-page.

        ``publication_type`` is a code from :meth:`get_publication_types` (default data:
        ``"I"``, ``"E"``, ``"L"``); an unknown code is a 400. ``science_driver`` is an id from ``publications/science-drivers``.
        ``date_from`` / ``date_to`` are inclusive and take ``yyyy``, ``yyyy-MM`` or
        ``yyyy-MM-dd`` (or a ``date``); ``work_type`` is a Crossref work type such as
        ``"journal-article"``. ``drafts_only`` needs the publication update privilege.
        """
        body: dict[str, Any] = {
            "searchText": search_text,
            "elements": list(elements) if elements is not None else None,
            "materials": list(materials) if materials is not None else None,
            "publicationType": publication_type,
            "scienceDriver": science_driver,
            "dateFrom": date_from.isoformat() if isinstance(date_from, date) else date_from,
            "dateTo": date_to.isoformat() if isinstance(date_to, date) else date_to,
            "workType": work_type,
            "draftsOnly": drafts_only or None,
            "instrumentDoi": instrument_doi,
        }
        body = {k: v for k, v in body.items() if v is not None}
        return self._paged_search("publications/search", body, page_size=page_size)

    def lookup_doi(self, doi: str, *, include_raw: bool = False) -> dict[str, Any]:
        """
        GET /api/v{n}/publications/doi-lookup — Crossref data for a DOI as a draft (nothing is saved).

        Returns ``exists`` / ``publicationId``, ``draft`` (a create request: bibliographic
        fields, authors linked to LiST users, suggested ``highlight`` author-role codes (see
        :meth:`get_author_roles`); ``type`` unset),
        ``warnings``, and for an existing publication ``fieldDiffs`` (``field``,
        ``current``, ``proposed``, ``action`` = Apply / Report / Error, ``note``).
        Raises :class:`ListApiError` with 404 when Crossref doesn't know the DOI.
        """
        params: dict[str, Any] = {"doi": doi}
        if include_raw:
            params["includeRaw"] = "true"
        data = self.get("publications/doi-lookup", params=params)
        if not isinstance(data, dict):
            raise ValueError(f"Expected object from lookup_doi, got {type(data)}")
        return data

    def create_publication(self, request: dict[str, Any]) -> dict[str, Any]:
        """POST /api/v{n}/publications — ``request`` is a CreatePublicationRequest (``submit``: false = draft).

        ``metadataFromCrossref: true`` records metadata source Crossref, synced now (the
        :meth:`lookup_doi` draft already carries it); otherwise the source is manual.
        """
        data = self.post("publications", json=request)
        if not isinstance(data, dict):
            raise ValueError(f"Expected object from create_publication, got {type(data)}")
        return data

    def update_publication(self, request: dict[str, Any]) -> dict[str, Any]:
        """PUT /api/v{n}/publications/{id} — ``request`` is a full UpdatePublicationRequest incl. ``id``.

        ``metadataFromCrossref: true`` records metadata source Crossref, synced now. Without it the
        source becomes manual only when a Crossref field changes; the last sync time stays.
        """
        data = self.put(f"publications/{request['id']}", json=request)
        if not isinstance(data, dict):
            raise ValueError(f"Expected object from update_publication, got {type(data)}")
        return data

    def render_publication(self, request: dict[str, Any]) -> dict[str, Any]:
        """POST /api/v{n}/publications/render — server-rendered ``authors`` / ``cite`` preview."""
        data = self.post("publications/render", json=request)
        if not isinstance(data, dict):
            raise ValueError(f"Expected object from render_publication, got {type(data)}")
        return data

    def suggest_authors(
        self,
        authors: Iterable[dict[str, Any]],
        *,
        publication_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """
        POST /api/v{n}/publications/author-suggestions — match authors to LiST users, suggest ``highlight`` author-role codes.

        ``authors``: dicts with any of ``collaboratorId``, ``orcid``, ``given``, ``family``.
        Returns one suggestion per author, in order (suggestions only; a human confirms).
        ``highlight`` values are codes from :meth:`get_author_roles` (``None`` = plain).
        """
        body = {"publicationId": publication_id, "authors": list(authors)}
        data = self.post("publications/author-suggestions", json=body)
        if not isinstance(data, list):
            raise ValueError(f"Expected list from suggest_authors, got {type(data)}")
        return data

    def get_publication_types(self, *, include_usage: bool = False) -> list[dict[str, Any]]:
        """GET /api/v{n}/publications/types -> ``[{id, code, label}]`` (+ ``isUsed``).

        Facility data: the list can be empty, in which case a publication's ``type`` is
        ``None``. ``code`` is what ``type`` / ``publication_type`` take. A 404 (LiST without
        the endpoint) propagates as :class:`ListApiError`.
        """
        return self._get_code_list("publications/types", include_usage, "get_publication_types")

    def get_author_roles(self, *, include_usage: bool = False) -> list[dict[str, Any]]:
        """GET /api/v{n}/publications/author-roles -> ``[{id, code, label, style, suggestsSeniorPersonnel}]``.

        Facility data: the list can be empty, in which case ``authorList[].highlight`` is
        ``None``. ``code`` is what ``highlight`` takes; ``style`` is bold / italic / underline.
        A 404 (LiST without the endpoint) propagates as :class:`ListApiError`.
        """
        return self._get_code_list("publications/author-roles", include_usage, "get_author_roles")

    def _get_code_list(self, path: str, include_usage: bool, caller: str) -> list[dict[str, Any]]:
        params = {"includeUsage": "true"} if include_usage else None
        data = self.get(path, params=params)
        if not isinstance(data, list):
            raise ValueError(f"Expected list from {caller}, got {type(data)}")
        return data

    def get_publication_data_packages(self, id_or_doi: str | int) -> list[dict[str, Any]]:
        """GET /api/v{n}/publications/data-packages?idOrDoi=…"""
        data = self.get("publications/data-packages", params={"idOrDoi": str(id_or_doi)})
        if not isinstance(data, list):
            raise ValueError(f"Expected list from get_publication_data_packages, got {type(data)}")
        return data

    def _paged_search(
        self,
        path: str,
        body: dict[str, Any],
        *,
        page_size: int,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        start = 0
        draw = 1
        while True:
            if limit is not None and len(results) >= limit:
                break
            length = page_size if limit is None else min(page_size, limit - len(results))
            url = self._api(path)
            params = {
                "start": start,
                "length": length,
                "draw": draw,
                "sortColumn": "",
                "sortOrder": "",
            }
            resp = self._request("POST", url, params=params, json=body)
            self._raise(resp, f"POST {path}")
            payload = resp.json()
            if isinstance(payload, list):
                results.extend(row for row in payload if isinstance(row, dict))
                break
            if not isinstance(payload, dict):
                raise ValueError(f"Unexpected search response type: {type(payload)}")
            page = payload.get("data") or payload.get("Data") or []
            if not isinstance(page, list):
                raise ValueError("Search response missing data[]")
            results.extend(row for row in page if isinstance(row, dict))
            filtered = payload.get("recordsFiltered")
            if filtered is None:
                filtered = payload.get("RecordsFiltered")
            if len(page) < length:
                break
            start += len(page)
            if isinstance(filtered, int) and start >= filtered:
                break
            draw += 1
        return results if limit is None else results[:limit]

    # -- Activities -----------------------------------------------------------

    def activities(
        self,
        sample: int | str | dict[str, Any],
        *,
        kind: str | None = None,
        instrument: str | None = None,
        technique: str | None = None,
        date: str | date | datetime | None = None,
        after: str | date | datetime | None = None,
        before: str | date | datetime | None = None,
    ) -> list[dict[str, Any]]:
        """
        GET sample activities, then filter client-side.

        ``kind``: ``char`` (category CHAR), ``syn`` (type SYN), ``split`` (type DIC).
        ``instrument`` / ``technique`` match DTO fields for both syn and char.
        ``date`` matches the activity calendar day; ``after`` / ``before`` are inclusive bounds.
        """
        ref = ids.sample_ref(sample)
        params: dict[str, str] = {}
        # Server-side charTechnique filter when kind is char (optional optimization).
        if technique and (kind or "").lower() in ("char", "characterization", "c"):
            params["charTechnique"] = str(technique)

        url = self._api(f"samples/{ref}/activities")
        resp = self._request("GET", url, params=params or None)
        self._raise(resp, f"GET samples/{ref}/activities")
        data = resp.json()
        if not isinstance(data, list):
            raise ValueError(f"Expected list from activities, got {type(data)}")
        rows = [row for row in data if isinstance(row, dict)]
        return [
            row
            for row in rows
            if _activity_matches(
                row,
                kind=kind,
                instrument=instrument,
                technique=technique,
                on_date=date,
                after=after,
                before=before,
            )
        ]

    def get_sample_activities(self, sample: int | str | dict[str, Any]) -> list[dict[str, Any]]:
        """Alias: all activities for a sample (no client-side filters)."""
        return self.activities(sample)

    def get_sample_activity(self, activity: int | str | dict[str, Any]) -> dict[str, Any]:
        """GET /api/v{n}/sample-activities/{id}."""
        aid = ids.activity_id(activity)
        url = self._api(f"sample-activities/{aid}")
        resp = self._request("GET", url)
        self._raise(resp, f"GET sample-activities/{aid}")
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError(f"Expected object from get_sample_activity, got {type(data)}")
        return data

    def add_activity(
        self,
        sample: int | str | dict[str, Any],
        *,
        kind: str,
        instrument: str | None = None,
        technique: str | None = None,
        date: str | date | datetime | None = None,
        description: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """
        POST /api/v{n}/sample-activities.

        ``kind``: ``syn`` → category PROC, type SYN;
        ``char`` → category CHAR (characterizationTechnique from ``technique``).
        """
        sample_id = ids.sample_numeric_id(
            sample if isinstance(sample, dict) else self.get_sample(sample)
        )
        kind_norm = kind.strip().lower()
        body: dict[str, Any] = {"sampleId": sample_id, **fields}
        if date is not None:
            body["date"] = _as_iso(date)
        if description is not None:
            body["desc"] = description
        if kind_norm in ("syn", "synthesis", "s"):
            body.setdefault("category", "PROC")
            body.setdefault("type", "SYN")
            if instrument is not None:
                body["instrument"] = instrument
            if technique is not None:
                body["technique"] = technique
        elif kind_norm in ("char", "characterization", "c"):
            body.setdefault("category", "CHAR")
            if instrument is not None:
                body["instrument"] = instrument
            if technique is not None:
                body["characterizationTechnique"] = technique
        else:
            raise ValueError(f"add_activity kind must be 'syn' or 'char', got {kind!r}")

        body = {k: v for k, v in body.items() if v is not None}
        url = self._api("sample-activities")
        resp = self._request("POST", url, json=body)
        self._raise(resp, "POST sample-activities")
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError(f"Expected object from add_activity, got {type(data)}")
        return data

    def update_sample_activity(
        self,
        activity: int | str | dict[str, Any],
        body: dict[str, Any],
        *,
        user_has_confirmed: bool = False,
    ) -> dict[str, Any]:
        """PUT /api/v{n}/sample-activities/{id}."""
        aid = ids.activity_id(activity)
        url = self._api(f"sample-activities/{aid}")
        params = {"userHasConfirmed": "true"} if user_has_confirmed else None
        resp = self._request("PUT", url, json=body, params=params)
        self._raise(resp, f"PUT sample-activities/{aid}")
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError(f"Expected object from update_sample_activity, got {type(data)}")
        return data

    # -- Files ----------------------------------------------------------------

    def files(self, activity: int | str | dict[str, Any]) -> list[dict[str, Any]]:
        """
        File-group metadata for an activity.

        Prefer ``files`` already on an activity dict; otherwise GET file-groups.
        """
        if isinstance(activity, dict):
            nested = activity.get("files") or activity.get("Files")
            if isinstance(nested, list):
                return [row for row in nested if isinstance(row, dict)]
        return self.get_activity_file_groups(activity)

    def get_activity_file_groups(
        self, activity: int | str | dict[str, Any]
    ) -> list[dict[str, Any]]:
        """GET /api/v{n}/sample-activities/{id}/file-groups."""
        aid = ids.activity_id(activity)
        url = self._api(f"sample-activities/{aid}/file-groups")
        resp = self._request("GET", url)
        self._raise(resp, f"GET sample-activities/{aid}/file-groups")
        data = resp.json()
        if not isinstance(data, list):
            raise ValueError(f"Expected list from file-groups, got {type(data)}")
        return [row for row in data if isinstance(row, dict)]

    def file_bytes(
        self, file_or_url_or_activity: str | int | dict[str, Any]
    ) -> bytes:
        """
        Download file content into memory (small spectra / CSV).

        Accepts a download URL string, a file / file-group dict, or an activity
        id/dict (resolves the first file group via :meth:`files` then downloads).
        """
        url = self._resolve_download_url(file_or_url_or_activity)
        resp = self._request("GET", self._abs(url), timeout=300)
        self._raise(resp, f"GET file {url}")
        return resp.content

    def _resolve_download_url(
        self, file_or_url_or_activity: str | int | dict[str, Any]
    ) -> str:
        if isinstance(file_or_url_or_activity, int):
            return self._first_activity_file_url(file_or_url_or_activity)
        if isinstance(file_or_url_or_activity, dict):
            try:
                return ids.file_download_url(file_or_url_or_activity)
            except ValueError:
                return self._first_activity_file_url(file_or_url_or_activity)
        return str(file_or_url_or_activity)

    def _first_activity_file_url(
        self, activity: int | str | dict[str, Any]
    ) -> str:
        groups = self.files(activity)
        if not groups:
            raise ValueError("Activity has no files to download")
        return ids.file_download_url(groups[0])

    def file_stream(self, file_or_url: str | dict[str, Any]) -> requests.Response:
        """Open a streaming GET for a file download URL (caller reads resp.iter_content)."""
        url = (
            ids.file_download_url(file_or_url)
            if isinstance(file_or_url, dict)
            else str(file_or_url)
        )
        resp = self._session.get(self._abs(url), stream=True, timeout=300)
        self._raise(resp, f"GET file stream {url}")
        return resp

    def download(
        self,
        file_or_url: str | dict[str, Any],
        dest: str | Path,
    ) -> Path:
        """Write a file to disk; returns the destination path."""
        dest_path = Path(dest)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with self.file_stream(file_or_url) as resp, dest_path.open("wb") as fh:
            for chunk in resp.iter_content(chunk_size=1024 * 256):
                if chunk:
                    fh.write(chunk)
        return dest_path

    def upload_file(
        self,
        activity: int | str | dict[str, Any],
        source: str | Path | bytes | BinaryIO,
        *,
        filename: str | None = None,
        description: str | None = None,
        metadata: dict[str, Any] | None = None,
        visibility: str | None = None,
        source_file_ids: Iterable[int] | None = None,
        processing_method: str | None = None,
        processing_relation: str | None = None,
        folder: str | None = None,
    ) -> dict[str, Any]:
        """
        POST /api/v{n}/sample-activities/{id}/files/upload (plain attachment).

        ``folder`` is the subfolder the file came from (sample activities only; other activities answer
        400). Same rules as :meth:`upload_files`. A server without the ``Folder`` field ignores it.

        ``metadata`` becomes the file's custom metadata fields (label → value, in
        dict order). A value is stringified; pass ``{"value": ..., "type": "Number"}``
        to set the column type too. ``visibility``: ``P`` (on publication),
        ``U`` (PI only) or ``I`` (internal). Returns the file-group metadata.

        Re-uploading under an existing basename adds a version to that group; the
        ``description`` / ``visibility`` / ``metadata`` given now are applied to the
        existing group too (:meth:`update_file_metadata` changes them later).

        Processed data: ``source_file_ids`` are the ids of the files it was derived from,
        ``processing_method`` how (e.g. "peak fit in Origin 2024"), ``processing_relation`` how it relates
        to the sources: ``Conversion`` (same data, other format), ``Extraction`` (a subset) or
        ``Analysis`` (new results). The method and relation need ``source_file_ids`` (else 400).
        """
        return self._upload_multipart(
            activity,
            source,
            "files/upload",
            filename=filename,
            description=description,
            metadata=metadata,
            visibility=visibility,
            source_file_ids=source_file_ids,
            processing_method=processing_method,
            processing_relation=processing_relation,
            folder=folder,
        )

    def upload_files(
        self,
        activity: int | str | dict[str, Any],
        files: Sequence[str | Path],
        *,
        folder: str | None = None,
    ) -> list[dict[str, Any]]:
        """
        Upload up to 10 files (100 MB together) to a sample activity, optionally into ``folder``.

        Tries POST /api/v{n}/sample-activities/{id}/files/upload-many first: one request, all or none.
        A server without that route answers 404 or 405; the files are then sent one at a time through
        :meth:`upload_file` (``files/upload``, same ``Folder`` field), which is not all or none: a failure
        part-way leaves the earlier files uploaded. The route is probed once per client, later calls go
        straight to the fallback.

        ``folder`` is the subfolder the files came from (``"Analysis"``, ``"RHEED/Analysis"``), kept as the
        files' ``folder``; a name another folder already has is stored as ``<folder>_<name>``. Needs a server
        with the ``Folder`` field (older ones ignore it). Returns the file groups, in the order of ``files``.
        """
        aid = ids.activity_id(activity)
        if not self._upload_many_missing:
            with ExitStack() as stack:
                parts = [
                    ("UploadFile", (Path(f).name, stack.enter_context(Path(f).open("rb")), _guess_mime_type(Path(f).name)))
                    for f in files
                ]
                resp = self._request(
                    "POST",
                    self._api(f"sample-activities/{aid}/files/upload-many"),
                    files=parts,
                    data=[("Folder", folder)] if folder else None,
                    timeout=600,
                )
            if resp.status_code not in (404, 405):
                self._raise(resp, f"POST sample-activities/{aid}/files/upload-many")
                return resp.json()
            # 404 / 405: no such route on this server (405 when the path exists for other verbs only), or no
            # such activity. The first single upload tells them apart.
            logger.info("upload-many answered %s; uploading one file at a time", resp.status_code)
        uploaded = []
        for f in files:
            result = self.upload_file(aid, Path(f), folder=folder)
            uploaded.append(result)
            self._upload_many_missing = True  # the first single upload worked, so the activity exists
            if folder and not any(x.get("folder") for x in result.get("files") or [] if isinstance(x, dict)):
                logger.warning(
                    "Uploaded %s but the response shows no folder: this server probably ignores the Folder field "
                    "(files land on the activity itself).",
                    Path(f).name,
                )
        return uploaded

    def upload_dashboard(
        self,
        activity: int | str | dict[str, Any],
        source: str | Path | bytes | BinaryIO,
        *,
        filename: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """
        POST /api/v{n}/sample-activities/{id}/files/upload-dashboard.

        Store a self-contained HTML dashboard on a sample activity. LiST shows it
        in the activity view (not just as a download on the Files tab, which is
        all ``upload_file`` gives you). Returns the file metadata with
        ``isDashboard: True``. ``filename`` must end in ``.html`` / ``.htm``
        (``ValueError`` otherwise); it is required when ``source`` is bytes.

        - Same authorization as ``upload_file``; a submitted activity is rejected.
        - The file is stored as-is and does not touch the recipe.
        - Uploading again under the same file name adds a new version; under a
          different name the old file stays on the Files tab and the most recently
          uploaded dashboard is the one shown.
        - Sample activities only (not project or theory activities).
          ``GET api/v1/sample-activities/{id}/dashboard`` returns what LiST shows.
        - Needs a LiST build with the ``files/upload-dashboard`` route. If the
          server answers 404 for it while the activity itself exists,
          :class:`~listapi.errors.FeatureNotSupported` is raised (naming the
          server's branch and commit) instead of a bare 404.

        The HTML is displayed in a sandboxed iframe with a restrictive
        Content-Security-Policy: inline ``<script>`` / ``<style>`` work; images and
        fonts must be embedded as ``data:`` URIs; external scripts, stylesheets,
        fonts and fetch / XHR / WebSocket are blocked (bundle chart libraries
        inline), and the page cannot reach the user's LiST session or the API. A
        blank dashboard is almost always one of these.
        """
        return self._upload_multipart(
            activity,
            source,
            "files/upload-dashboard",
            filename=filename,
            description=description,
            require_html=True,
            feature="dashboard upload",
        )

    def _raise_if_route_missing(self, aid: int, route: str, feature: str) -> None:
        """A 404 on a newer route is ambiguous: no such activity, or a server build without the route.

        Look the activity up (an old, always-present route). If it exists, the build lacks the
        route: raise :class:`FeatureNotSupported` naming the build. Otherwise return and let the
        caller raise the ordinary 404.
        """
        try:
            resp = self._request("GET", self._api(f"sample-activities/{aid}"), timeout=30)
        except requests.RequestException:
            return
        if resp.status_code != 200:
            return
        info, build = self._build_description()
        raise FeatureNotSupported(
            f"This LiST server{build} has no {feature} (POST api/v{self.api_version}/"
            f"sample-activities/{aid}/{route} answered 404 although the activity exists). "
            "It needs a newer build.",
            server=info,
        )

    def _upload_multipart(
        self,
        activity: int | str | dict[str, Any],
        source: str | Path | bytes | BinaryIO,
        route: str,
        *,
        filename: str | None,
        description: str | None,
        metadata: dict[str, Any] | None = None,
        visibility: str | None = None,
        source_file_ids: Iterable[int] | None = None,
        processing_method: str | None = None,
        processing_relation: str | None = None,
        require_html: bool = False,
        feature: str | None = None,
        folder: str | None = None,
    ) -> dict[str, Any]:
        aid = ids.activity_id(activity)
        name, content = _read_upload_source(source, filename=filename)
        if require_html and not name.lower().endswith((".html", ".htm")):
            raise ValueError("dashboard must be an .html or .htm file")
        mime = _guess_mime_type(name)
        url = self._api(f"sample-activities/{aid}/{route}")
        files = {"UploadFile": (name, content, mime)}
        data: list[tuple[str, str]] = []
        if description:
            data.append(("Description", description))
        if folder:
            data.append(("Folder", folder))
        if visibility is not None:
            # Form binding parses the enum member name, not the P/U/I wire value.
            data.append(("Visibility", _VISIBILITY_FORM_NAMES[_visibility_code(visibility)]))
        # Processed data: repeated key binds a List<int>. Names follow the form's PascalCase.
        for source_id in source_file_ids or ():
            data.append(("SourceFileIds", str(int(source_id))))
        if processing_method:
            data.append(("ProcessingMethod", processing_method))
        if processing_relation:
            data.append(("ProcessingRelation", processing_relation))
        # ASP.NET binds list items from indexed keys: Fields[0].Label, Fields[0].Value, ...
        for i, field in enumerate(_metadata_fields(metadata)):
            for key, value in field.items():
                data.append((f"Fields[{i}].{key[0].upper()}{key[1:]}", str(value)))
        resp = self._request("POST", url, files=files, data=data or None, timeout=300)
        if resp.status_code == 404 and feature:
            self._raise_if_route_missing(aid, route, feature)
        self._raise(resp, f"POST sample-activities/{aid}/{route}")
        payload = resp.json()
        if not isinstance(payload, dict):
            raise ValueError(f"Expected object from {route}, got {type(payload)}")
        return payload

    def upload_activity_file(
        self,
        activity: int | str | dict[str, Any],
        filename: str,
        content: bytes,
        *,
        description: str | None = None,
        metadata: dict[str, Any] | None = None,
        visibility: str | None = None,
    ) -> dict[str, Any]:
        """Alias matching recipe_pipeline.list_client.upload_activity_file."""
        return self.upload_file(
            activity,
            content,
            filename=filename,
            description=description,
            metadata=metadata,
            visibility=visibility,
        )

    def update_file_metadata(
        self,
        activity: int | str | dict[str, Any],
        file: int | str | dict[str, Any],
        *,
        metadata: dict[str, Any] | None = None,
        description: str | None = None,
        visibility: str | None = None,
        rename_to: str | None = None,
    ) -> dict[str, Any]:
        """
        PUT /api/v{n}/sample-activities/{id}/file-groups — edit an uploaded file's metadata.

        ``file``: file-group id (int), basename (str) or a file-group dict from
        :meth:`files` / :meth:`upload_file`. ``metadata`` is merged by label:
        listed labels are set, other existing fields are kept. Arguments left as
        ``None`` are unchanged. ``rename_to`` changes the basename (needs an id).
        """
        aid = ids.activity_id(activity)
        body: dict[str, Any] = {}
        if isinstance(file, dict):
            group_id = file.get("id") if file.get("id") is not None else file.get("Id")
            if group_id is None:
                raise ValueError("file-group dict has no id")
            body["id"] = int(group_id)
        elif isinstance(file, int):
            body["id"] = file
        else:
            body["basename"] = str(file)
        if rename_to is not None:
            if "id" not in body:
                raise ValueError("rename_to needs the file-group id, not its basename")
            body["basename"] = rename_to
        if description is not None:
            body["description"] = description
        if visibility is not None:
            body["visibility"] = _visibility_code(visibility)
        if metadata:
            body["fields"] = _metadata_fields(metadata)
        url = self._api(f"sample-activities/{aid}/file-groups")
        resp = self._request("PUT", url, json=body)
        self._raise(resp, f"PUT sample-activities/{aid}/file-groups")
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError(f"Expected object from file-groups PUT, got {type(data)}")
        return data

    def delete_activity_file(
        self,
        activity: int | str | dict[str, Any],
        file_id: int,
    ) -> None:
        """DELETE /api/v{n}/sample-activities/{id}/files/{fileId}."""
        aid = ids.activity_id(activity)
        url = self._api(f"sample-activities/{aid}/files/{file_id}")
        resp = self._request("DELETE", url)
        self._raise(resp, f"DELETE sample-activities/{aid}/files/{file_id}")

    # -- Sample import (typically v1 / AllowInternalApi) ----------------------

    def list_sample_imports(
        self,
        instrument_id: str,
        *,
        filter_status: str | None = None,
        sample_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """GET /api/v1/sample-import/{instrumentId}."""
        params: dict[str, str] = {}
        if filter_status:
            params["filterStatus"] = filter_status
        if sample_id:
            params["sampleId"] = sample_id
        url = self._api(f"sample-import/{instrument_id}")
        resp = self._request("GET", url, params=params)
        self._raise(resp, f"GET sample-import/{instrument_id}")
        data = resp.json()
        if not isinstance(data, list):
            raise ValueError(f"Expected list from sample-import API, got {type(data)}")
        return data

    def patch_import_outcome(
        self,
        record_id: int,
        *,
        status: str,
        message: str,
        increment_retries: bool = False,
    ) -> None:
        """PATCH /api/v1/sample-import/{id}/outcome."""
        url = self._api(f"sample-import/{record_id}/outcome")
        body: dict[str, Any] = {"status": status, "message": message}
        if increment_retries:
            body["incrementRetries"] = True
        resp = self._request("PATCH", url, json=body)
        self._raise(resp, f"PATCH sample-import/{record_id}/outcome")

    def submit_inline_definition(
        self,
        body: str,
        *,
        content_type: str = "application/xml",
        force_update: bool = False,
        recreate_recipe: bool = False,
    ) -> dict[str, Any]:
        """POST /api/v1/sample-import — inline XML/JSON/YAML sample definition."""
        url = self._api("sample-import")
        params: dict[str, str] = {}
        if force_update:
            params["forceUpdate"] = "true"
        if recreate_recipe:
            params["recreateRecipe"] = "true"
        headers = {
            "Content-Type": content_type,
            "Accept": "application/json",
        }
        resp = self._request(
            "POST",
            url,
            data=body.encode("utf-8"),
            headers=headers,
            params=params or None,
        )
        if resp.status_code in (200, 202):
            data = resp.json()
            if not isinstance(data, dict):
                raise ValueError(f"Expected object from sample-import POST, got {type(data)}")
            return data
        self._raise(resp, "POST sample-import")
        raise AssertionError("unreachable")
    # -- Gatekeeper -----------------------------------------------------------

    def current_gatekeeper(self) -> dict[str, Any]:
        """
        ``GET gatekeepers/current`` — the Gatekeeper this API key belongs to.

        Includes synthesis/characterization instrument ids the key may push for. 404 when the key has no
        Gatekeeper.
        """
        data = self.get("gatekeepers/current")
        if not isinstance(data, dict):
            raise ValueError(f"Expected object from current_gatekeeper, got {type(data)}")
        return data

    # -- Input queue: thin aliases for the pre-``client.input`` names ---------------------------

    def push_input(self, files: Iterable[Any], metadata: Any = None) -> PushResult:
        """Alias of :meth:`listapi.input.InputNamespace.push` (``client.input.push``)."""
        return self.input.push(files, metadata)

    def get_input_item(self, item_id: int) -> dict[str, Any]:
        """Alias of ``client.input.get``."""
        return self.input.get(item_id)

    def find_input_items(
        self, *, submission_id: str | None = None, external_key: str | None = None
    ) -> list[dict[str, Any]]:
        """Alias of ``client.input.find``."""
        return self.input.find(submission_id=submission_id, external_key=external_key)

    def input_ingest_status(self) -> dict[str, Any]:
        """Alias of ``client.input.status``."""
        return self.input.status()

    def input_schema(self) -> dict[str, Any]:
        """Alias of ``client.input.schema``."""
        return self.input.schema()

    # --- Instrument history --------------------------------------------------

    def _build_description(self) -> tuple[dict[str, Any], str]:
        """``server_info()`` (``{}`` if unavailable) and `` (branch @ commit, built date)`` for messages."""
        try:
            info = self.server_info()
        except Exception:  # the message is only richer with it
            info = {}
        build = ""
        if info.get("branch") or info.get("commitHash"):
            build = (
                f" ({info.get('branch') or '?'} @ {info.get('commitHash') or '?'}"
                f", built {info.get('buildDate') or '?'})"
            )
        return info, build

    def instrument_history_supported(self) -> bool | None:
        """Does this server build have instrument history? Probes ``GET instrument-event-types`` once and caches it.

        ``True``: it has it. ``False``: the build has no instrument history (404). ``None``: could not tell
        (network error, other status); calls are then attempted anyway.
        """
        if self._instrument_history_supported is None:
            try:
                resp = self._request("GET", self._api("instrument-event-types"), timeout=30)
            except requests.RequestException:
                return None
            if resp.status_code == 200:
                self._instrument_history_supported = True
            elif resp.status_code == 404:
                self._instrument_history_supported = False
            else:
                return None
        return self._instrument_history_supported

    def _require_instrument_history(self) -> None:
        if not self.check_server or self.instrument_history_supported() is not False:
            return
        info, build = self._build_description()
        raise FeatureNotSupported(
            f"This LiST server{build} has no instrument history (GET api/v{self.api_version}/"
            "instrument-event-types answered 404). It needs a build with instrument history.",
            server=info,
        )


    def instrument_history(
        self,
        instrument: str,
        *,
        start: str | date | datetime | None = None,
        end: str | date | datetime | None = None,
        kinds: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        """
        ``GET synthesis-instruments/{instrument}/history`` — sample runs and events in an optional range.

        ``kinds``: ``SampleRun``, ``Event``, or both (default). Returns ``entries`` and ``canEditEvents``.
        """
        self._require_instrument_history()
        params: dict[str, Any] = {}
        if start is not None:
            params["from"] = _as_iso(start)
        if end is not None:
            params["to"] = _as_iso(end)
        if kinds is not None:
            params["kinds"] = list(kinds)
        data = self.get(
            f"synthesis-instruments/{quote(instrument, safe='')}/history",
            params=params or None,
        )
        if not isinstance(data, dict):
            raise ValueError(f"Expected object from instrument_history, got {type(data)}")
        return data

    def create_instrument_event(
        self,
        instrument: str,
        event: InstrumentEvent | dict[str, Any],
    ) -> dict[str, Any]:
        """
        ``POST synthesis-instruments/{instrument}/events`` — record one event (UI-style create).

        Prefer :meth:`push_instrument_events` from an instrument-side script (idempotent by external key).
        """
        body = event.to_json() if isinstance(event, InstrumentEvent) else event
        self._require_instrument_history()
        path = f"synthesis-instruments/{quote(instrument, safe='')}/events"
        data = self.post(path, json=body)
        if not isinstance(data, dict):
            raise ValueError(f"Expected object from create_instrument_event, got {type(data)}")
        return data

    def update_instrument_event(
        self,
        instrument: str,
        event_id: int,
        event: InstrumentEvent | dict[str, Any],
    ) -> dict[str, Any]:
        """
        ``PUT synthesis-instruments/{instrument}/events/{eventId}`` — change a recorded event.

        External key and API key of a pushed event are kept so the next script push still finds it.
        """
        body = event.to_json() if isinstance(event, InstrumentEvent) else event
        self._require_instrument_history()
        path = f"synthesis-instruments/{quote(instrument, safe='')}/events/{int(event_id)}"
        data = self.put(path, json=body)
        if not isinstance(data, dict):
            raise ValueError(f"Expected object from update_instrument_event, got {type(data)}")
        return data

    def push_instrument_events(
        self,
        instrument: str,
        events: Iterable[InstrumentEvent | dict[str, Any]],
        *,
        batch_size: int = MAX_EVENTS_PER_PUSH,
    ) -> InstrumentPushResult:
        """
        ``PUT synthesis-instruments/{instrument}/events`` — create or update events by external key.

        Pushing the same events again is safe: unchanged ones are reported as unchanged. Lists longer than
        ``batch_size`` (at most 1000) go in several requests; each batch is all or nothing. If LiST refuses a
        batch (422), :class:`listapi.instruments.InstrumentPushError` lists every invalid item with its index in
        ``events``; earlier batches stay saved, so fix the items and push again.

        Needs InstrumentHistory Create+Update for the instrument (Gatekeeper key or listed instruments).
        ``events`` are :class:`listapi.instruments.InstrumentEvent` or the API's JSON objects.
        """
        if not 1 <= batch_size <= MAX_EVENTS_PER_PUSH:
            raise ValueError(f"batch_size must be between 1 and {MAX_EVENTS_PER_PUSH}")
        items = [
            e.to_json(for_push=True) if isinstance(e, InstrumentEvent) else e for e in events
        ]
        self._require_instrument_history()
        path = f"synthesis-instruments/{quote(instrument, safe='')}/events"
        total = InstrumentPushResult()
        for offset in range(0, len(items), batch_size):
            resp = self._request("PUT", self._api(path), json={"events": items[offset : offset + batch_size]})
            if resp.status_code == 422:
                body = _json_or_empty(resp)
                errors = [{**e, "index": e.get("index", 0) + offset} for e in body.get("errors", [])]
                raise InstrumentPushError(
                    f"PUT {path} refused (422): {body.get('message') or resp.reason}",
                    errors,
                    status_code=422,
                    response=resp,
                )
            self._raise(resp, f"PUT {path}")
            data = resp.json()
            total.created += data.get("created", 0)
            total.updated += data.get("updated", 0)
            total.unchanged += data.get("unchanged", 0)
            total.results += [{**r, "index": r.get("index", 0) + offset} for r in data.get("results", [])]
        return total

    def delete_instrument_event(self, instrument: str, external_key: str) -> bool:
        """
        ``DELETE synthesis-instruments/{instrument}/events/by-key?externalKey=…`` — remove a pushed event.

        Returns False if there is no event with that key.
        """
        self._require_instrument_history()
        path = f"synthesis-instruments/{quote(instrument, safe='')}/events/by-key"
        resp = self._request("DELETE", self._api(path), params={"externalKey": external_key})
        if resp.status_code == 404:
            return False
        self._raise(resp, f"DELETE {path}")
        return True

    def delete_instrument_event_by_id(self, instrument: str, event_id: int) -> None:
        """``DELETE synthesis-instruments/{instrument}/events/{eventId}`` — remove by LiST id."""
        self._require_instrument_history()
        path = f"synthesis-instruments/{quote(instrument, safe='')}/events/{int(event_id)}"
        resp = self._request("DELETE", self._api(path))
        self._raise(resp, f"DELETE {path}")

    def instrument_ingest_status(self, instrument: str) -> dict[str, Any]:
        """
        ``GET synthesis-instruments/{instrument}/ingest-status`` — what has been pushed: ``eventCount``,
        ``latestEventStart``, ``latestEventChange`` (server time; null when nothing was pushed). Use it to resume
        reading a log where the last push stopped.
        """
        self._require_instrument_history()
        return self.get(f"synthesis-instruments/{quote(instrument, safe='')}/ingest-status")

    def list_instrument_event_types(self) -> list[dict[str, Any]]:
        """``GET instrument-event-types`` — configured event type ids (MAINT, BAKE, …)."""
        self._require_instrument_history()
        data = self.get("instrument-event-types")
        if not isinstance(data, list):
            raise ValueError(f"Expected list from list_instrument_event_types, got {type(data)}")
        return [row for row in data if isinstance(row, dict)]

def _json_or_empty(resp: requests.Response) -> dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _sample_search_body(
    *,
    syn_instrument: str | None = None,
    syn_technique: str | None = None,
    char_instrument: str | None = None,
    char_technique: str | None = None,
    materials: list[int] | None = None,
    material_names: list[str] | None = None,
    elements: list[str] | None = None,
    grown_after: str | date | datetime | None = None,
    grown_before: str | date | datetime | None = None,
    sample_id: str | None = None,
    label: str | None = None,
    **criteria: Any,
) -> dict[str, Any]:
    """Build SampleSearchCriteria JSON body (shared by find_samples and sample_stats)."""
    body: dict[str, Any] = {}

    if syn_instrument is not None:
        body["instrumentId"] = syn_instrument
    if syn_technique is not None:
        body["techniqueId"] = syn_technique
    if char_instrument is not None:
        body["characterizationInstrumentId"] = char_instrument
    if char_technique is not None:
        body["characterizationTechniqueId"] = char_technique

    if materials is not None:
        body["materials"] = list(materials)
    if material_names is not None:
        body["materialNames"] = list(material_names)
    if elements is not None:
        body["elements"] = list(elements)

    if grown_after is not None:
        body["grownAfter"] = _as_iso(grown_after)
    if grown_before is not None:
        body["grownBefore"] = _as_iso(grown_before)

    label_val = sample_id or label
    if label_val is not None:
        body["sampleLabel"] = label_val

    for key, value in criteria.items():
        if value is None:
            continue
        if key == "search_kind":
            body["kind"] = value
        else:
            body[key] = _as_iso(value) if isinstance(value, (date, datetime)) else value

    return body


def _as_iso(value: str | date | datetime) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _parse_day(value: str | date | datetime) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if "T" in text:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    return date.fromisoformat(text[:10])


def _activity_date(row: dict[str, Any]) -> date | None:
    raw = row.get("date") or row.get("Date")
    if raw is None:
        return None
    try:
        return _parse_day(raw)
    except ValueError:
        return None


def _note_list(data: Any, what: str) -> list[dict[str, Any]]:
    if not isinstance(data, list):
        raise ValueError(f"Expected list from {what}, got {type(data)}")
    return [row for row in data if isinstance(row, dict)]


def _newest_note(notes: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    """Note with the latest ``lastChangedDate`` (ISO strings sort chronologically)."""
    return max(notes, key=lambda n: str(n.get("lastChangedDate") or ""), default=None)


def _activity_matches(
    row: dict[str, Any],
    *,
    kind: str | None,
    instrument: str | None,
    technique: str | None,
    on_date: str | date | datetime | None,
    after: str | date | datetime | None,
    before: str | date | datetime | None,
) -> bool:
    if kind:
        kn = kind.strip().lower()
        category = str(row.get("category") or row.get("Category") or "").upper()
        typ = str(row.get("type") or row.get("Type") or "").upper()
        if kn in ("char", "characterization", "c"):
            if category != "CHAR":
                return False
        elif kn in ("syn", "synthesis", "s"):
            if typ != "SYN":
                return False
        elif kn in ("split", "dice", "dicing", "dic"):
            if typ != "DIC":
                return False
        else:
            raise ValueError(f"Unknown activity kind {kind!r} (use char, syn, or split)")

    if instrument is not None:
        inst = (
            row.get("instrument")
            or row.get("Instrument")
            or row.get("characterizationInstrumentId")
            or row.get("CharacterizationInstrumentId")
        )
        if str(inst or "") != str(instrument):
            return False

    if technique is not None:
        tech = (
            row.get("technique")
            or row.get("Technique")
            or row.get("characterizationTechnique")
            or row.get("CharacterizationTechnique")
            or row.get("charId")
        )
        if str(tech or "") != str(technique):
            return False

    act_day = _activity_date(row)
    if on_date is not None:
        if act_day is None or act_day != _parse_day(on_date):
            return False
    if after is not None:
        if act_day is None or act_day < _parse_day(after):
            return False
    if before is not None:
        if act_day is None or act_day > _parse_day(before):
            return False
    return True


def _read_upload_source(
    source: str | Path | bytes | BinaryIO,
    *,
    filename: str | None,
) -> tuple[str, bytes]:
    if isinstance(source, bytes):
        if not filename:
            raise ValueError("filename= is required when uploading bytes")
        return filename, source
    if hasattr(source, "read"):
        data = source.read()  # type: ignore[union-attr]
        if isinstance(data, str):
            data = data.encode("utf-8")
        name = filename or getattr(source, "name", None) or "upload.bin"
        return Path(str(name)).name, data
    path = Path(source)
    name = filename or path.name
    return name, path.read_bytes()


_VISIBILITY_FORM_NAMES = {"P": "OnPublication", "U": "UserPI", "I": "Internal"}


def _visibility_code(value: str) -> str:
    """Normalize ``P``/``U``/``I`` or the enum name (``UserPI``) to the one-letter code."""
    text = str(value).strip()
    if text.upper() in _VISIBILITY_FORM_NAMES:
        return text.upper()
    for code, name in _VISIBILITY_FORM_NAMES.items():
        if text.lower() == name.lower():
            return code
    raise ValueError(f"visibility must be P, U or I, got {value!r}")


def _metadata_fields(metadata: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Metadata dict → FileMetaDataFieldWriteRequest list (label, value, optional type, order)."""
    fields: list[dict[str, Any]] = []
    for order, (label, raw) in enumerate((metadata or {}).items()):
        if not str(label).strip():
            raise ValueError("metadata labels must be non-empty")
        field_type = None
        if isinstance(raw, dict):
            field_type = raw.get("type")
            raw = raw.get("value")
        field: dict[str, Any] = {"label": str(label), "value": _field_value(raw), "order": order}
        if field_type:
            field["type"] = str(field_type)
        fields.append(field)
    return fields


def _field_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def _guess_mime_type(filename: str) -> str:
    lower = filename.lower()
    if lower.endswith(".log"):
        return "text/plain"
    if lower.endswith(".csv"):
        return "text/csv"
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"
