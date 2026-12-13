"""Citation Verifier node (CAN-24): check every stated figure against its official source.

Before an answer leaves the graph, each claim (a value plus its two-tier Citation Envelope)
is cross-examined against Statistics Canada WDS, Bank of Canada Valet, or Open Government
Canada CKAN:

1. Tier 1 is well formed: table ID, vector ID and reference period in the official formats.
2. The vector (or CKAN resource) belongs to the cited table/package (and coordinate, when given).
3. The official value exists for the cited period/row and is not suppressed.
4. The stated value matches the official value to the published precision.
5. The cited release date is the latest one, so a revised series or dataset is never quoted stale.

A claim with ``value=None`` checks the citation only (steps 1, 2, 3 and 5), which is how a
range citation such as ``2024-01/2025-12`` behind a computed total, or a CKAN dataset/table
citation without a row coordinate, is verified. A range claim can also carry ``values``, the
value used for each period of the range; step 4 then checks every one of them against the
official observations, with the same single fetch (#116).

The verifier talks to sources through small protocols, so tests and the LangGraph node
can pass the real connectors or fakes.
"""

from __future__ import annotations

import math
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from candata_mcp.citation import CitationEnvelope
from candata_mcp.connectors.boc_valet import TABLE_ID as VALET_TABLE_ID
from candata_mcp.connectors.boc_valet import ObservationSet, ValetError, ValetNotFoundError
from candata_mcp.connectors.ckan_open_canada import PUBLISHER as CKAN_PUBLISHER
from candata_mcp.connectors.ckan_open_canada import (
    CKANDatasetDetail,
    CKANDataStoreResult,
    CKANError,
    CKANNotFoundError,
)
from candata_mcp.connectors.statcan_wds import (
    Observation,
    StatCanError,
    StatCanFailedStatusError,
    StatCanNotFoundError,
    StatCanSeriesResult,
    format_table_id,
)

_STATCAN_TABLE = re.compile(r"^\d{2}-\d{2}-\d{4}-\d{2}$")
_STATCAN_VECTOR = re.compile(r"^v\d+$")
_VALET_SERIES = re.compile(r"^[A-Za-z0-9_.-]+$")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_CKAN_ROW_COORDINATE = re.compile(r"^\s*row\s*=\s*(\d+)\s*,\s*field\s*=\s*(.+?)\s*$")
_PERIOD = r"\d{4}(?:-\d{2}(?:-\d{2})?)?"
_PERIOD_FORMAT = re.compile(rf"^({_PERIOD})(?:/({_PERIOD}))?$")
_CKAN_PERIOD = (
    r"\d{4}(?:-\d{2}(?:-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?)?)?)?"
)
_CKAN_PERIOD_FORMAT = re.compile(rf"^({_CKAN_PERIOD})(?:/({_CKAN_PERIOD}))?$")


class StatCanSource(Protocol):
    async def get_data_by_reference_period(
        self, vector_id: int | str, start: str, end: str | None = None
    ) -> StatCanSeriesResult: ...


class ValetSource(Protocol):
    async def get_observations(
        self,
        series_id: str,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> ObservationSet: ...


class CKANSource(Protocol):
    async def get_dataset(self, package_id: str) -> CKANDatasetDetail: ...

    async def query_datastore(
        self,
        resource_id: str,
        *,
        package_id: str | None = None,
        q: str | None = None,
        filters: Mapping[str, Any] | None = None,
        fields: Sequence[str] | None = None,
        sort: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> CKANDataStoreResult: ...


class VerdictCode(StrEnum):
    """Outcome of checking one claim. Only ``VERIFIED`` lets an answer through."""

    VERIFIED = "verified"
    MALFORMED_CITATION = "malformed_citation"
    NOT_FOUND = "not_found"
    TABLE_MISMATCH = "table_mismatch"
    PERIOD_NOT_FOUND = "period_not_found"
    SUPPRESSED = "suppressed"
    VALUE_MISMATCH = "value_mismatch"
    STALE_RELEASE = "stale_release"
    RELEASE_MISMATCH = "release_mismatch"
    SOURCE_UNAVAILABLE = "source_unavailable"


@dataclass(frozen=True, slots=True)
class Claim:
    """One figure the agent intends to state, with the citation it will give for it."""

    citation: CitationEnvelope
    value: float | None = None
    label: str = ""
    # The value used for each period of a range citation (#116): the inputs of a computed
    # figure. Every official observation in the range must appear here with a matching value.
    values: Mapping[str, float | None] | None = None


@dataclass(frozen=True, slots=True)
class ClaimVerdict:
    claim: Claim
    code: VerdictCode
    message: str
    official_value: float | None = None
    official_release: str | None = None
    # StatCan quality flags on the official point, passed through so the answer can say
    # "use with caution" without failing it (guardrail 6).
    status_code: int | None = None
    symbol_code: int | None = None

    @property
    def passed(self) -> bool:
        return self.code is VerdictCode.VERIFIED


@dataclass(frozen=True, slots=True)
class VerificationReport:
    verdicts: tuple[ClaimVerdict, ...] = field(default_factory=tuple)

    @property
    def passed(self) -> bool:
        return all(v.passed for v in self.verdicts)

    @property
    def failures(self) -> tuple[ClaimVerdict, ...]:
        return tuple(v for v in self.verdicts if not v.passed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "verdicts": [
                {**asdict(v), "code": v.code.value, "passed": v.passed} for v in self.verdicts
            ],
        }


class CitationVerifier:
    """Checks claims against official sources. Network errors never pass a claim."""

    def __init__(
        self,
        statcan: StatCanSource,
        valet: ValetSource,
        ckan: CKANSource | None = None,
    ) -> None:
        self._statcan = statcan
        self._valet = valet
        self._ckan = ckan

    async def verify(self, claims: Sequence[Claim]) -> VerificationReport:
        return VerificationReport(tuple([await self.verify_claim(c) for c in claims]))

    async def verify_claim(self, claim: Claim) -> ClaimVerdict:
        problem = _format_problem(claim)
        if problem:
            return ClaimVerdict(claim, VerdictCode.MALFORMED_CITATION, problem)
        if claim.citation.core.table_id == VALET_TABLE_ID:
            return await self._verify_valet(claim)
        if _is_ckan_citation(claim.citation):
            return await self._verify_ckan(claim)
        return await self._verify_statcan(claim)

    async def _verify_statcan(self, claim: Claim) -> ClaimVerdict:
        core, enrichment = claim.citation.core, claim.citation.enrichment
        period = core.reference_period
        if period is None:  # _format_problem rejects this; kept explicit because -O strips asserts
            return ClaimVerdict(claim, VerdictCode.MALFORMED_CITATION, "no reference_period")
        start, end = _period_bounds(period)
        try:
            series = await self._statcan.get_data_by_reference_period(
                core.vector_id, _wds_date(start), _wds_date(end)
            )
        except (StatCanNotFoundError, StatCanFailedStatusError) as exc:
            # WDS answers an unknown vector with status FAILED inside a 200 response.
            return ClaimVerdict(claim, VerdictCode.NOT_FOUND, f"{core.vector_id}: {exc}")
        except StatCanError as exc:
            return _unavailable(claim, exc)

        actual_table = format_table_id(series.product_id)
        if actual_table != core.table_id:
            return ClaimVerdict(
                claim,
                VerdictCode.TABLE_MISMATCH,
                f"{core.vector_id} belongs to table {actual_table}, not {core.table_id}",
            )
        if (
            enrichment.coordinate
            and series.coordinate
            and _coord(enrichment.coordinate) != _coord(series.coordinate)
        ):
            return ClaimVerdict(
                claim,
                VerdictCode.TABLE_MISMATCH,
                f"{core.vector_id} has coordinate {series.coordinate}, not {enrichment.coordinate}",
            )
        if not series.observations:
            return ClaimVerdict(
                claim,
                VerdictCode.PERIOD_NOT_FOUND,
                f"no observation for {core.vector_id} in {core.reference_period}",
            )

        latest = max(series.observations, key=_release_key)
        flags = {"status_code": latest.status_code, "symbol_code": latest.symbol_code}
        missing = [o.ref_per for o in series.observations if o.value is None]
        if missing:
            return ClaimVerdict(
                claim,
                VerdictCode.SUPPRESSED,
                f"no published value for {core.vector_id} at {', '.join(missing)} "
                "(suppressed or not available)",
                official_release=latest.release_time,
                **flags,
            )

        if claim.values is not None:
            official = {
                o.ref_per: (value, o.decimals if o.decimals is not None else 0)
                for o in series.observations
                if (value := o.value) is not None
            }
            problem = _values_problem(claim.values, official)
            if problem:
                return ClaimVerdict(
                    claim,
                    VerdictCode.VALUE_MISMATCH,
                    f"{core.vector_id} in {core.reference_period}: {problem}",
                    official_release=latest.release_time,
                    **flags,
                )

        official_value: float | None = None
        if claim.value is not None:
            if len(series.observations) != 1:
                return ClaimVerdict(
                    claim,
                    VerdictCode.MALFORMED_CITATION,
                    "a value claim needs a single reference period; cite the inputs of a "
                    "computed figure instead",
                )
            point = series.observations[0]
            official_value = point.value
            if official_value is None:  # unreachable after the SUPPRESSED check; -O safe
                return ClaimVerdict(claim, VerdictCode.SUPPRESSED, "no published value")
            tolerance = 0.5 * 10 ** -(point.decimals if point.decimals is not None else 0)
            if not math.isclose(claim.value, official_value, abs_tol=tolerance + 1e-9):
                return ClaimVerdict(
                    claim,
                    VerdictCode.VALUE_MISMATCH,
                    f"stated {claim.value:g}, official {official_value:g} for "
                    f"{core.vector_id} at {core.reference_period}",
                    official_value=official_value,
                    official_release=point.release_time,
                    **flags,
                )

        release = latest.release_time
        cited = enrichment.release_or_revision_date
        same, stale = _compare_release(cited, release)
        if not same:
            return ClaimVerdict(
                claim,
                VerdictCode.STALE_RELEASE if stale else VerdictCode.RELEASE_MISMATCH,
                f"cited release {cited}, official release {release} for {core.vector_id} "
                f"at {core.reference_period}"
                + ("; the series was revised or re-released since" if stale else ""),
                official_value=official_value,
                official_release=release,
                **flags,
            )
        return ClaimVerdict(
            claim,
            VerdictCode.VERIFIED,
            f"{core.vector_id} at {core.reference_period} matches the official release",
            official_value=official_value,
            official_release=release,
            **flags,
        )

    async def _verify_valet(self, claim: Claim) -> ClaimVerdict:
        core = claim.citation.core
        period = core.reference_period
        if period is None:  # _format_problem rejects this; kept explicit because -O strips asserts
            return ClaimVerdict(claim, VerdictCode.MALFORMED_CITATION, "no reference_period")
        start, end = _period_bounds(period)
        try:
            obs = await self._valet.get_observations(
                core.vector_id, start_date=_first_day(start), end_date=_last_day(end)
            )
        except ValetNotFoundError as exc:
            return ClaimVerdict(claim, VerdictCode.NOT_FOUND, f"{core.vector_id}: {exc}")
        except ValetError as exc:
            return _unavailable(claim, exc)

        if not obs.observations:
            return ClaimVerdict(
                claim,
                VerdictCode.PERIOD_NOT_FOUND,
                f"no observation for {core.vector_id} in {core.reference_period}",
            )
        missing = [o.date for o in obs.observations if o.value is None]
        if missing:
            return ClaimVerdict(
                claim,
                VerdictCode.SUPPRESSED,
                f"no published value for {core.vector_id} at {', '.join(missing)}",
            )

        if claim.values is not None:
            official = {
                o.date: (value, o.decimals if o.decimals is not None else _decimals(value))
                for o in obs.observations
                if (value := o.value) is not None
            }
            problem = _values_problem(claim.values, official)
            if problem:
                return ClaimVerdict(
                    claim,
                    VerdictCode.VALUE_MISMATCH,
                    f"{core.vector_id} in {core.reference_period}: {problem}",
                )

        official_value: float | None = None
        if claim.value is not None:
            if len(obs.observations) != 1:
                return ClaimVerdict(
                    claim,
                    VerdictCode.MALFORMED_CITATION,
                    "a value claim needs a single observation date; cite the inputs of a "
                    "computed figure instead",
                )
            point = obs.observations[0]
            official_value = point.value
            if official_value is None:  # unreachable after the SUPPRESSED check; -O safe
                return ClaimVerdict(claim, VerdictCode.SUPPRESSED, "no published value")
            # Precision comes from the raw payload ("3.00" is two decimals); repr(float) would
            # read 3.0 and loosen the tolerance tenfold. Fall back only when it is unknown.
            places = point.decimals if point.decimals is not None else _decimals(official_value)
            tolerance = 0.5 * 10**-places
            if not math.isclose(claim.value, official_value, abs_tol=tolerance + 1e-9):
                return ClaimVerdict(
                    claim,
                    VerdictCode.VALUE_MISMATCH,
                    f"stated {claim.value:g}, official {official_value:g} for "
                    f"{core.vector_id} at {core.reference_period}",
                    official_value=official_value,
                )
        # Valet publishes no release or revision date, so there is nothing to compare.
        return ClaimVerdict(
            claim,
            VerdictCode.VERIFIED,
            f"{core.vector_id} at {core.reference_period} matches Bank of Canada Valet",
            official_value=official_value,
        )

    async def _verify_ckan(self, claim: Claim) -> ClaimVerdict:
        if self._ckan is None:
            return ClaimVerdict(
                claim,
                VerdictCode.SOURCE_UNAVAILABLE,
                "no CKAN source is configured to verify Open Government Canada citations",
            )
        core, enrichment = claim.citation.core, claim.citation.enrichment
        try:
            detail = await self._ckan.get_dataset(core.table_id)
        except CKANNotFoundError as exc:
            return ClaimVerdict(claim, VerdictCode.NOT_FOUND, f"{core.table_id}: {exc}")
        except CKANError as exc:
            return _unavailable(claim, exc)

        if detail.package_id != core.table_id:
            return ClaimVerdict(
                claim,
                VerdictCode.TABLE_MISMATCH,
                f"package {core.table_id} resolved to {detail.package_id}",
            )

        is_package_citation = core.vector_id == core.table_id
        resource = None
        if not is_package_citation:
            resource = next((r for r in detail.resources if r.resource_id == core.vector_id), None)
            if resource is None:
                return ClaimVerdict(
                    claim,
                    VerdictCode.TABLE_MISMATCH,
                    f"resource {core.vector_id} does not belong to package {core.table_id}",
                )

        release = detail.metadata_modified
        official_value: float | None = None
        if claim.value is not None:
            if is_package_citation or resource is None:
                return ClaimVerdict(
                    claim,
                    VerdictCode.MALFORMED_CITATION,
                    "a CKAN value claim cannot be verified against a package-level citation; "
                    "cite a DataStore resource with coordinate 'row=<_id>, field=<column>', "
                    "or use value=None for metadata verification",
                    official_release=release,
                )
            row_coord = _parse_ckan_row_coordinate(enrichment.coordinate)
            if row_coord is None:
                return ClaimVerdict(
                    claim,
                    VerdictCode.MALFORMED_CITATION,
                    "CKAN citation does not identify a DataStore row and field in coordinate "
                    "(expected 'row=<_id>, field=<column>'); cite with value=None for "
                    "table-level verification",
                    official_release=release,
                )
            if not resource.datastore_active:
                return ClaimVerdict(
                    claim,
                    VerdictCode.NOT_FOUND,
                    f"resource {core.vector_id} does not have an active CKAN DataStore",
                    official_release=release,
                )
            row_id, field_name = row_coord
            try:
                ds = await self._ckan.query_datastore(
                    core.vector_id,
                    package_id=core.table_id,
                    filters={"_id": row_id},
                    limit=2,
                )
            except CKANNotFoundError as exc:
                return ClaimVerdict(
                    claim,
                    VerdictCode.NOT_FOUND,
                    f"{core.vector_id}: {exc}",
                    official_release=release,
                )
            except CKANError as exc:
                return _unavailable(claim, exc)

            if not ds.records:
                return ClaimVerdict(
                    claim,
                    VerdictCode.NOT_FOUND,
                    f"row _id={row_id} not found in CKAN DataStore resource {core.vector_id}",
                    official_release=release,
                )
            if len(ds.records) != 1:
                return ClaimVerdict(
                    claim,
                    VerdictCode.MALFORMED_CITATION,
                    f"row _id={row_id} matched multiple records in resource {core.vector_id}",
                    official_release=release,
                )
            record = ds.records[0]
            if field_name not in record:
                return ClaimVerdict(
                    claim,
                    VerdictCode.NOT_FOUND,
                    f"field {field_name!r} not found in CKAN DataStore resource {core.vector_id}",
                    official_release=release,
                )
            raw = record[field_name]
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                return ClaimVerdict(
                    claim,
                    VerdictCode.SUPPRESSED,
                    f"no published value for {core.vector_id} at row={row_id}, field={field_name}",
                    official_release=release,
                )
            parsed = _parse_ckan_number(raw)
            if parsed is None:
                return ClaimVerdict(
                    claim,
                    VerdictCode.VALUE_MISMATCH,
                    f"official value {raw!r} for {core.vector_id} at row={row_id}, "
                    f"field={field_name} is not numeric",
                    official_release=release,
                )
            official_value, places = parsed
            tolerance = 0.5 * 10**-places
            if not math.isclose(claim.value, official_value, abs_tol=tolerance + 1e-9):
                return ClaimVerdict(
                    claim,
                    VerdictCode.VALUE_MISMATCH,
                    f"stated {claim.value:g}, official {official_value:g} for "
                    f"{core.vector_id} at row={row_id}, field={field_name}",
                    official_value=official_value,
                    official_release=release,
                )

        target = (
            f"package {core.table_id}"
            if is_package_citation
            else f"resource {core.vector_id} in package {core.table_id}"
        )
        if not release:
            return ClaimVerdict(
                claim,
                VerdictCode.VERIFIED,
                f"{target} matches Open Government Canada CKAN; "
                "release date not checked: no metadata_modified published",
                official_value=official_value,
                official_release=release,
            )

        cited = enrichment.release_or_revision_date
        same, stale = _compare_release(cited, release)
        if not same:
            return ClaimVerdict(
                claim,
                VerdictCode.STALE_RELEASE if stale else VerdictCode.RELEASE_MISMATCH,
                f"cited release {cited}, official release {release} for {core.vector_id} "
                f"in package {core.table_id}"
                + ("; the dataset was modified since (package metadata or data)" if stale else ""),
                official_value=official_value,
                official_release=release,
            )
        return ClaimVerdict(
            claim,
            VerdictCode.VERIFIED,
            f"{target} matches Open Government Canada CKAN",
            official_value=official_value,
            official_release=release,
        )


def make_citation_verifier_node(
    verifier: CitationVerifier,
) -> Callable[[Any], Awaitable[dict[str, Any]]]:
    """LangGraph node: reads ``claims`` from the state and writes ``verification``.

    Works with a dict state or an attribute-style (Pydantic) state, so it can be wired
    before the CAN-21 ``AgentState`` settles. Downstream, a failed report should route back
    to the Data Analyst or to a HITL interrupt, never to the final answer.
    """

    async def citation_verifier(state: object) -> dict[str, Any]:
        raw: object = (
            cast(Mapping[str, object], state).get("claims", ())
            if isinstance(state, Mapping)
            else getattr(state, "claims", ())
        )
        items: Sequence[object] = cast(Sequence[object], raw) if isinstance(raw, Sequence) else ()
        claims = [c for c in items if isinstance(c, Claim)]
        report = await verifier.verify(claims)
        return {"verification": report}

    return citation_verifier


def _is_ckan_citation(citation: CitationEnvelope) -> bool:
    if citation.core.table_id == VALET_TABLE_ID:
        return False
    publisher = citation.publisher.strip()
    if publisher == CKAN_PUBLISHER or publisher.startswith(f"{CKAN_PUBLISHER} /"):
        return True
    return _UUID.match(citation.core.table_id) is not None


def _parse_ckan_row_coordinate(coordinate: str | None) -> tuple[int, str] | None:
    if not coordinate:
        return None
    match = _CKAN_ROW_COORDINATE.match(coordinate)
    if match is None:
        return None
    return int(match.group(1)), match.group(2)


def _parse_ckan_number(raw: object) -> tuple[float, int] | None:
    """Parse a DataStore cell as ``(value, decimal_places)`` or return ``None``."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return float(raw), 0
    if isinstance(raw, float):
        if math.isnan(raw) or math.isinf(raw):
            return None
        return raw, _decimals(raw)
    if isinstance(raw, str):
        text = raw.strip()
        try:
            value = float(text)
        except ValueError:
            return None
        if math.isnan(value) or math.isinf(value):
            return None
        if "." in text and "e" not in text.lower():
            return value, len(text.split(".")[1])
        return value, 0
    return None


def _values_problem(
    stated: Mapping[str, float | None], official: Mapping[str, tuple[float, int]]
) -> str | None:
    """Why the values used for a range differ from the official ones, or None if they match.

    Each official value is compared at its published precision, like a single value claim.
    An official value that was not used fails, and so does a value used for a period with no
    official value. A period carried with no value (a "not available" or suppressed row) passes
    when the publisher has no value for it either.
    """
    unused = sorted(official.keys() - stated.keys())
    if unused:
        return f"the official value for {unused[0]} was not among the values used"
    for period in sorted(stated):
        used = stated[period]
        if period not in official:
            if used is None:
                continue
            return f"a value was used for {period}, which has no official value in this range"
        value, places = official[period]
        tolerance = 0.5 * 10**-places
        if used is None or not math.isclose(used, value, abs_tol=tolerance + 1e-9):
            shown = "no value" if used is None else f"{used:g}"
            return f"used {shown} for {period}, official {value:g}"
    return None


def _format_problem(claim: Claim) -> str | None:
    core = claim.citation.core
    if claim.value is not None and claim.values is not None:
        return "a claim states either one value or the values for a range, not both"
    period = core.reference_period
    if _is_ckan_citation(claim.citation):
        if period is not None and _CKAN_PERIOD_FORMAT.match(period) is None:
            return f"reference_period {period!r} is not an ISO date, timestamp, or start/end range"
        if not _UUID.match(core.table_id):
            return f"CKAN table_id {core.table_id!r} is not a valid UUID"
        if not _UUID.match(core.vector_id):
            return f"CKAN vector_id {core.vector_id!r} is not a valid UUID"
        cited_release = claim.citation.enrichment.release_or_revision_date
        if cited_release is not None and _release_instant(cited_release) is None:
            return f"release_or_revision_date {cited_release!r} is not an ISO date or date-time"
        return None
    if period is None or _PERIOD_FORMAT.match(period) is None:
        return f"reference_period {period!r} is not YYYY, YYYY-MM or YYYY-MM-DD"
    if core.table_id == VALET_TABLE_ID:
        if not _VALET_SERIES.match(core.vector_id):
            return f"Valet series {core.vector_id!r} is not a valid series name"
        return None
    if not _STATCAN_TABLE.match(core.table_id):
        return f"table_id {core.table_id!r} is not in NN-NN-NNNN-NN form"
    if not _STATCAN_VECTOR.match(core.vector_id):
        return f"vector_id {core.vector_id!r} is not in vNNN form"
    cited_release = claim.citation.enrichment.release_or_revision_date
    if not cited_release:
        return "Statistics Canada citations need release_or_revision_date"
    if _release_instant(cited_release) is None:
        return f"release_or_revision_date {cited_release!r} is not an ISO date or date-time"
    return None


def _release_instant(text: str) -> datetime | None:
    """Parse a release time as a naive Eastern Time datetime (AGENTS.md §6 and §8).

    WDS publishes ``releaseTime`` as naive ET (``2025-12-17T08:30``); a cited date may add
    seconds, drop the time, or carry an offset. Comparing the raw strings would order
    ``2025-12-17`` before ``2025-12-17T08:30`` and call ``...T08:30:00`` a different release.
    Returns None when the text is not ISO 8601, or carries an offset and the time zone data
    is missing, so the caller fails the claim instead of guessing.
    """
    try:
        moment = datetime.fromisoformat(text.strip())
    except ValueError:
        return None
    if moment.tzinfo is None:
        return moment
    try:
        eastern = ZoneInfo("America/Toronto")
    except ZoneInfoNotFoundError:
        return None
    return moment.astimezone(eastern).replace(tzinfo=None)


def _compare_release(cited: str | None, official: str | None) -> tuple[bool, bool]:
    """Return ``(same, stale)`` for a cited release against the official one.

    A cited date without a time matches any official release on that day. An official
    release time that cannot be parsed never matches, so the claim cannot pass on it.
    """
    if not official:
        return True, False
    official_at = _release_instant(official)
    cited_at = _release_instant(cited) if cited else None
    if official_at is None or cited_at is None:
        return False, False
    if cited is not None and "T" not in cited.strip():
        same_day = cited_at.date() == official_at.date()
        return same_day, (not same_day) and cited_at.date() < official_at.date()
    return cited_at == official_at, cited_at < official_at


def _release_key(observation: Observation) -> datetime:
    """Order observations by release time, parsed, with unknown times first."""
    parsed = _release_instant(observation.release_time) if observation.release_time else None
    return parsed or datetime.min


def _period_bounds(reference_period: str) -> tuple[str, str]:
    start, _, end = reference_period.partition("/")
    return start, end or start


def _wds_date(period: str) -> str:
    """WDS keys annual points on January 1 and monthly points on the first of the month."""
    return {4: f"{period}-01-01", 7: f"{period}-01"}.get(len(period), period)


def _first_day(period: str) -> str:
    return _wds_date(period)


def _last_day(period: str) -> str:
    if len(period) == 4:
        return f"{period}-12-31"
    if len(period) == 7:
        year, month = int(period[:4]), int(period[5:7])
        first_of_next = date(year + month // 12, month % 12 + 1, 1)
        return (first_of_next - timedelta(days=1)).isoformat()
    return period


def _coord(coordinate: str) -> tuple[str, ...]:
    """Compare coordinates without trailing zero members: 125.3.3 == 125.3.3.0.0.0.0.0.0.0."""
    parts = coordinate.split(".")
    while parts and parts[-1] == "0":
        parts.pop()
    return tuple(parts)


def _decimals(value: float) -> int:
    text = repr(value)
    return len(text.split(".")[1]) if "." in text and "e" not in text else 0


def _unavailable(claim: Claim, exc: Exception) -> ClaimVerdict:
    return ClaimVerdict(
        claim,
        VerdictCode.SOURCE_UNAVAILABLE,
        f"could not reach the official source, so the claim is unverified: {exc}",
    )
