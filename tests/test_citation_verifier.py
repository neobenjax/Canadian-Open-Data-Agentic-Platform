"""Tests for the CAN-24 Citation Verifier.

Offline tests use small fake sources built from real WDS and Valet values (the CAN-14 GT-01,
GT-05 and GT-13 figures), so each rule is pinned to a case we have seen. The live test checks
every citation in the ground-truth benchmark against the official APIs.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from candata_agent.verifier import (
    CitationVerifier,
    CKANSource,
    Claim,
    VerdictCode,
    make_citation_verifier_node,
)
from candata_mcp.citation import (
    BilingualTitle,
    CitationEnvelope,
    CoreVerificationTuple,
    MetadataEnrichment,
)
from candata_mcp.connectors.boc_valet import Observation as ValetObservation
from candata_mcp.connectors.boc_valet import (
    ObservationSet,
    SeriesDetail,
    ValetClient,
    ValetRequestError,
)
from candata_mcp.connectors.ckan_open_canada import (
    OPEN_CANADA_LICENCE_URL,
    CKANClient,
    CKANDatasetDetail,
    CKANDataStoreResult,
    CKANFieldSchema,
    CKANNotFoundError,
    CKANRequestError,
    CKANResourceSummary,
)
from candata_mcp.connectors.statcan_wds import (
    STATCAN_WDS_BASE_URL,
    Observation,
    StatCanClient,
    StatCanFailedStatusError,
    StatCanResponseError,
    StatCanSeriesResult,
)

GROUND_TRUTH = (
    Path(__file__).resolve().parents[1]
    / "collaboration"
    / "benchmarks"
    / "gta_ground_truth_v1.json"
)

RENT_2025 = Observation("2025-01-01", 2045.0, 0, "2025-12-17T08:30", 0, 12, 0, 0)
RENT_2024 = Observation("2024-01-01", 1972.0, 0, "2025-02-04T08:30", 0, 12, 0, 0)


def rent_series(*observations: Observation, product_id: int = 34100133) -> StatCanSeriesResult:
    return StatCanSeriesResult(
        product_id=product_id,
        coordinate="125.3.3.0.0.0.0.0.0.0",
        vector_id=3823103,
        title_en="CMHC average rents",
        title_fr=None,
        frequency_code=12,
        unit=None,
        observations=observations,
        fetched_at="2026-10-28T00:00:00+00:00",
    )


def statcan_citation(
    period: str = "2025",
    *,
    table_id: str = "34-10-0133-01",
    vector_id: str = "v3823103",
    release: str | None = "2025-12-17T08:30",
    coordinate: str | None = "125.3.3.0.0.0.0.0.0.0",
) -> CitationEnvelope:
    return CitationEnvelope(
        publisher="Statistics Canada",
        core=CoreVerificationTuple(table_id, vector_id, period),
        enrichment=MetadataEnrichment(
            coordinate=coordinate,
            release_or_revision_date=release,
            bilingual_title=BilingualTitle(en="CMHC average rents", fr=None),
            canonical_url="https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=3410013301",
        ),
    )


def valet_citation(period: str = "2025-12-31") -> CitationEnvelope:
    return CitationEnvelope(
        publisher="Bank of Canada",
        core=CoreVerificationTuple("Valet", "V39079", period),
        enrichment=MetadataEnrichment(
            coordinate=None,
            release_or_revision_date=None,
            bilingual_title=BilingualTitle(en="Target for the overnight rate", fr=None),
            canonical_url="https://www.bankofcanada.ca/valet/observations/V39079",
        ),
    )


class FakeStatCan:
    def __init__(self, result: StatCanSeriesResult | Exception) -> None:
        self.result = result
        self.calls: list[tuple[str, str, str | None]] = []

    async def get_data_by_reference_period(
        self, vector_id: int | str, start: str, end: str | None = None
    ) -> StatCanSeriesResult:
        self.calls.append((str(vector_id), start, end))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class FakeValet:
    def __init__(self, result: ObservationSet | Exception) -> None:
        self.result = result

    async def get_observations(
        self, series_id: str, *, start_date: str | None = None, end_date: str | None = None
    ) -> ObservationSet:
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def policy_rate(*values: tuple[str, float | None]) -> ObservationSet:
    detail = SeriesDetail("V39079", "Target for the overnight rate", "", "daily", None, None, "")
    return ObservationSet(
        detail, tuple(ValetObservation(d, v) for d, v in values), "2026-10-28T00:00:00+00:00"
    )


RENT_2025_SERIES = rent_series(RENT_2025)
RATE_END_2025 = policy_rate(("2025-12-31", 2.25))


def verifier(
    statcan: StatCanSeriesResult | Exception = RENT_2025_SERIES,
    valet: ObservationSet | Exception = RATE_END_2025,
    ckan: CKANSource | None = None,
) -> CitationVerifier:
    return CitationVerifier(FakeStatCan(statcan), FakeValet(valet), ckan=ckan)


async def test_matching_value_and_release_is_verified() -> None:
    v = await verifier().verify_claim(Claim(statcan_citation(), 2045.0, "Toronto 2BR rent 2025"))
    assert v.code is VerdictCode.VERIFIED
    assert v.passed
    assert v.official_value == 2045.0
    assert (v.status_code, v.symbol_code) == (0, 0)


async def test_annual_period_is_queried_as_january_first() -> None:
    fake = FakeStatCan(rent_series(RENT_2025))
    await CitationVerifier(fake, FakeValet(policy_rate())).verify_claim(Claim(statcan_citation()))
    assert fake.calls == [("v3823103", "2025-01-01", "2025-01-01")]


async def test_listing_site_rent_is_a_value_mismatch() -> None:
    v = await verifier().verify_claim(Claim(statcan_citation(), 2632.0))
    assert v.code is VerdictCode.VALUE_MISMATCH
    assert "official 2045" in v.message


async def test_value_rounded_to_published_precision_passes() -> None:
    v = await verifier().verify_claim(Claim(statcan_citation(), 2045.4))
    assert v.code is VerdictCode.VERIFIED


async def test_vector_from_another_table_is_rejected() -> None:
    citation = statcan_citation(table_id="34-10-0127-01")
    v = await verifier().verify_claim(Claim(citation, 2045.0))
    assert v.code is VerdictCode.TABLE_MISMATCH
    assert "34-10-0133-01" in v.message


async def test_short_coordinate_matches_and_wrong_coordinate_fails() -> None:
    ok = await verifier().verify_claim(Claim(statcan_citation(coordinate="125.3.3"), 2045.0))
    bad = await verifier().verify_claim(Claim(statcan_citation(coordinate="132.3.3"), 2045.0))
    assert ok.code is VerdictCode.VERIFIED
    assert bad.code is VerdictCode.TABLE_MISMATCH


async def test_older_release_date_is_stale() -> None:
    revised = replace(RENT_2025, release_time="2026-01-15T08:30")
    v = await verifier(rent_series(revised)).verify_claim(Claim(statcan_citation(), 2045.0))
    assert v.code is VerdictCode.STALE_RELEASE
    assert v.official_release == "2026-01-15T08:30"


async def test_release_date_that_does_not_exist_is_flagged() -> None:
    citation = statcan_citation(release="2026-03-01T08:30")
    v = await verifier().verify_claim(Claim(citation, 2045.0))
    assert v.code is VerdictCode.RELEASE_MISMATCH


async def test_missing_official_value_is_suppressed() -> None:
    # v729961 (34-10-0143-01) has no published value for July 2025 (statusCode 1).
    gap = Observation("2025-07-01", None, 0, "2025-08-15T08:30", 0, 6, 1, 0)
    series = replace(rent_series(gap, product_id=34100143), vector_id=729961, coordinate="")
    citation = statcan_citation(
        "2025-07", table_id="34-10-0143-01", vector_id="v729961", release="2025-08-15T08:30"
    )
    v = await verifier(series).verify_claim(Claim(citation, 1500.0))
    assert v.code is VerdictCode.SUPPRESSED
    assert v.status_code == 1


async def test_range_citation_checks_the_latest_release() -> None:
    citation = statcan_citation("2024/2025", release="2025-12-17T08:30")
    v = await verifier(rent_series(RENT_2024, RENT_2025)).verify_claim(Claim(citation))
    assert v.code is VerdictCode.VERIFIED


async def test_value_claim_on_a_range_is_malformed() -> None:
    citation = statcan_citation("2024/2025")
    v = await verifier(rent_series(RENT_2024, RENT_2025)).verify_claim(Claim(citation, 2045.0))
    assert v.code is VerdictCode.MALFORMED_CITATION


async def test_a_range_claim_checks_every_value_used() -> None:
    """#116: the inputs of a computed figure are checked value by value, with one fetch."""
    citation = statcan_citation("2024/2025")
    source = FakeStatCan(rent_series(RENT_2024, RENT_2025))
    check = CitationVerifier(source, FakeValet(RATE_END_2025))

    exact = await check.verify_claim(
        Claim(citation, values={"2024-01-01": 1972.0, "2025-01-01": 2045.0})
    )
    changed = await check.verify_claim(
        Claim(citation, values={"2024-01-01": 1972.0, "2025-01-01": 2100.0})
    )
    dropped = await check.verify_claim(Claim(citation, values={"2025-01-01": 2045.0}))
    extra = await check.verify_claim(
        Claim(citation, values={"2023-01-01": 1900.0, "2024-01-01": 1972.0, "2025-01-01": 2045.0})
    )
    placeholder = await check.verify_claim(
        Claim(citation, values={"2023-01-01": None, "2024-01-01": 1972.0, "2025-01-01": 2045.0})
    )
    missing = await check.verify_claim(
        Claim(citation, values={"2024-01-01": None, "2025-01-01": 2045.0})
    )

    assert exact.code is VerdictCode.VERIFIED
    assert changed.code is VerdictCode.VALUE_MISMATCH
    assert "used 2100 for 2025-01-01, official 2045" in changed.message
    assert dropped.code is VerdictCode.VALUE_MISMATCH
    assert "2024-01-01 was not among the values used" in dropped.message
    assert extra.code is VerdictCode.VALUE_MISMATCH
    assert "2023-01-01, which has no official value" in extra.message
    # a "not available" row carried as None matches a period the publisher has no value for
    assert placeholder.code is VerdictCode.VERIFIED
    assert missing.code is VerdictCode.VALUE_MISMATCH
    assert "used no value for 2024-01-01, official 1972" in missing.message
    assert len(source.calls) == 6  # one fetch per claim, however many values it carries


async def test_range_values_use_published_precision_for_valet() -> None:
    detail = SeriesDetail("V39079", "Target for the overnight rate", "", "daily", None, None, "")
    published = ObservationSet(
        detail,
        (ValetObservation("2025-12-10", 2.25, 2), ValetObservation("2025-12-31", 2.25, 2)),
        "2026-10-28T00:00:00+00:00",
    )
    citation = valet_citation("2025-12-10/2025-12-31")
    near = await verifier(valet=published).verify_claim(
        Claim(citation, values={"2025-12-10": 2.25, "2025-12-31": 2.254})
    )
    off = await verifier(valet=published).verify_claim(
        Claim(citation, values={"2025-12-10": 2.25, "2025-12-31": 2.5})
    )
    assert near.code is VerdictCode.VERIFIED
    assert off.code is VerdictCode.VALUE_MISMATCH


async def test_a_claim_cannot_state_one_value_and_range_values() -> None:
    both = Claim(statcan_citation(), 2045.0, values={"2025-01-01": 2045.0})
    v = await verifier().verify_claim(both)
    assert v.code is VerdictCode.MALFORMED_CITATION


@pytest.mark.parametrize(
    ("citation", "fragment"),
    [
        (statcan_citation(vector_id="3823103"), "vNNN"),
        (statcan_citation(table_id="34100133"), "NN-NN-NNNN-NN"),
        (statcan_citation("Oct 2025"), "reference_period"),
        (statcan_citation(release=None), "release_or_revision_date"),
        (statcan_citation(vector_id="v0x"), "vNNN"),
    ],
)
async def test_malformed_citations_never_reach_the_source(
    citation: CitationEnvelope, fragment: str
) -> None:
    fake = FakeStatCan(rent_series(RENT_2025))
    v = await CitationVerifier(fake, FakeValet(policy_rate())).verify_claim(Claim(citation, 1.0))
    assert v.code is VerdictCode.MALFORMED_CITATION
    assert fragment in v.message
    assert fake.calls == []


async def test_unknown_vector_is_not_found_but_an_outage_is_unavailable() -> None:
    missing = StatCanFailedStatusError("WDS call failed for vector v1: Vector does not exist")
    outage = StatCanResponseError("response from https://… is not valid JSON")
    v_missing = await verifier(missing).verify_claim(Claim(statcan_citation(), 2045.0))
    v_outage = await verifier(outage).verify_claim(Claim(statcan_citation(), 2045.0))
    assert v_missing.code is VerdictCode.NOT_FOUND
    assert v_outage.code is VerdictCode.SOURCE_UNAVAILABLE
    assert not v_outage.passed


async def test_not_found_comes_from_the_exception_type_not_its_message() -> None:
    # BEN-47: a broken payload whose text happens to say "WDS call failed" is an outage.
    lookalike = StatCanResponseError("WDS call failed: upstream returned garbage")
    v = await verifier(lookalike).verify_claim(Claim(statcan_citation(), 2045.0))
    assert v.code is VerdictCode.SOURCE_UNAVAILABLE


@respx.mock
async def test_client_raises_typed_error_for_failed_status_and_verifier_says_not_found() -> None:
    # BEN-47: WDS answers an unknown vector with 200 and status FAILED.
    body = [{"status": "FAILED", "object": "Vector does not exist"}]
    respx.get(f"{STATCAN_WDS_BASE_URL}/getDataFromVectorByReferencePeriodRange").mock(
        return_value=httpx.Response(200, json=body)
    )
    async with StatCanClient(backoff=0) as client:
        with pytest.raises(StatCanFailedStatusError):
            await client.get_data_by_reference_period(1, "2025-01-01", "2025-01-01")
        v = await CitationVerifier(client, FakeValet(policy_rate())).verify_claim(
            Claim(statcan_citation(vector_id="v1"), 2045.0)
        )
    assert v.code is VerdictCode.NOT_FOUND


@pytest.mark.parametrize(
    "cited",
    [
        "2025-12-17T08:30:00",  # seconds added
        "2025-12-17",  # date only, same day
        "2025-12-17T13:30:00+00:00",  # UTC; 08:30 Eastern in December
    ],
)
async def test_equivalent_release_forms_are_verified(cited: str) -> None:
    # BEN-46: as raw strings each of these differs from "2025-12-17T08:30", and
    # "2025-12-17" sorts before it, which made a same-day citation look stale.
    v = await verifier().verify_claim(Claim(statcan_citation(release=cited), 2045.0))
    assert v.code is VerdictCode.VERIFIED, v.message


async def test_date_only_release_from_an_earlier_day_is_stale() -> None:
    v = await verifier().verify_claim(Claim(statcan_citation(release="2025-02-04"), 2045.0))
    assert v.code is VerdictCode.STALE_RELEASE


async def test_later_release_with_different_format_is_a_mismatch_not_stale() -> None:
    v = await verifier().verify_claim(
        Claim(statcan_citation(release="2026-03-01T08:30:00"), 2045.0)
    )
    assert v.code is VerdictCode.RELEASE_MISMATCH


async def test_unparseable_release_date_is_malformed_before_any_request() -> None:
    fake = FakeStatCan(RENT_2025_SERIES)
    citation = statcan_citation(release="17 Dec 2025")
    v = await CitationVerifier(fake, FakeValet(policy_rate())).verify_claim(Claim(citation, 1.0))
    assert v.code is VerdictCode.MALFORMED_CITATION
    assert "release_or_revision_date" in v.message
    assert fake.calls == []


async def test_latest_release_is_chosen_by_time_not_by_string() -> None:
    # "2025-12-17T08:30" sorts after "2025-12-17T08:30:00+00:00" as text, but the UTC
    # release (03:30 Eastern) is earlier; the citation must match the true latest one.
    earlier = replace(RENT_2024, release_time="2025-12-17T08:30:00+00:00")
    series = rent_series(earlier, RENT_2025)
    v = await verifier(series).verify_claim(Claim(statcan_citation("2024/2025")))
    assert v.code is VerdictCode.VERIFIED, v.message


async def test_valet_policy_rate_is_verified_without_a_release_date() -> None:
    v = await verifier().verify_claim(Claim(valet_citation(), 2.25, "BoC rate, end of 2025"))
    assert v.code is VerdictCode.VERIFIED


async def test_valet_tolerance_uses_published_decimals() -> None:
    # BEN-48: Valet published "3.00". repr(3.0) reads one decimal and would accept 3.04.
    detail = SeriesDetail("V39079", "Target for the overnight rate", "", "daily", None, None, "")
    published = ObservationSet(
        detail, (ValetObservation("2025-12-31", 3.0, 2),), "2026-10-28T00:00:00+00:00"
    )
    near = await verifier(valet=published).verify_claim(Claim(valet_citation(), 3.004))
    off = await verifier(valet=published).verify_claim(Claim(valet_citation(), 3.04))
    assert near.code is VerdictCode.VERIFIED
    assert off.code is VerdictCode.VALUE_MISMATCH


async def test_valet_wrong_rate_and_outage() -> None:
    wrong = await verifier().verify_claim(Claim(valet_citation(), 2.5))
    down = await verifier(valet=ValetRequestError("timeout")).verify_claim(
        Claim(valet_citation(), 2.25)
    )
    assert wrong.code is VerdictCode.VALUE_MISMATCH
    assert down.code is VerdictCode.SOURCE_UNAVAILABLE


async def test_report_passes_only_when_every_claim_passes() -> None:
    report = await verifier().verify(
        [Claim(statcan_citation(), 2045.0), Claim(statcan_citation(), 2632.0)]
    )
    assert not report.passed
    assert [f.code for f in report.failures] == [VerdictCode.VALUE_MISMATCH]
    payload = json.loads(json.dumps(report.to_dict()))
    assert payload["passed"] is False
    assert payload["verdicts"][1]["code"] == "value_mismatch"


async def test_node_reads_claims_from_dict_or_attribute_state() -> None:
    node = make_citation_verifier_node(verifier())
    claim = Claim(statcan_citation(), 2045.0)

    class State:
        claims = (claim, "not a claim")

    from_dict = await node({"claims": [claim]})
    from_attr = await node(State())
    assert from_dict["verification"].passed
    assert len(from_attr["verification"].verdicts) == 1


@respx.mock
async def test_client_fetches_a_vector_by_reference_period() -> None:
    point = {
        "refPer": "2025-01-01",
        "value": 2045.0,
        "decimals": 0,
        "scalarFactorCode": 0,
        "symbolCode": 0,
        "statusCode": 0,
        "releaseTime": "2025-12-17T08:30",
        "frequencyCode": 12,
    }
    body: list[dict[str, Any]] = [
        {
            "status": "SUCCESS",
            "object": {
                "productId": 34100133,
                "coordinate": "125.3.3.0.0.0.0.0.0.0",
                "vectorId": 3823103,
                "vectorDataPoint": [point],
            },
        }
    ]
    route = respx.get(f"{STATCAN_WDS_BASE_URL}/getDataFromVectorByReferencePeriodRange").mock(
        return_value=httpx.Response(200, json=body)
    )
    meta = {
        "status": "SUCCESS",
        "object": {
            "productId": "34100133",
            "cubeTitleEn": "CMHC average rents",
            "frequencyCode": 12,
            "dimension": [],
        },
    }
    respx.post(f"{STATCAN_WDS_BASE_URL}/getCubeMetadata").mock(
        return_value=httpx.Response(200, json=[meta])
    )
    async with StatCanClient() as client:
        result = await client.get_data_by_reference_period("v3823103", "2025-01-01")
    params = route.calls.last.request.url.params
    assert params["vectorIds"] == '"3823103"'
    assert params["startRefPeriod"] == params["endReferencePeriod"] == "2025-01-01"
    assert result.product_id == 34100133
    assert result.observations[0].value == 2045.0


@pytest.mark.live
async def test_every_ground_truth_citation_verifies_against_official_sources() -> None:
    questions = json.loads(GROUND_TRUTH.read_text(encoding="utf-8"))["questions"]
    claims = [
        Claim(
            CitationEnvelope(
                publisher=c["publisher"],
                core=CoreVerificationTuple(**c["core"]),
                enrichment=MetadataEnrichment(
                    coordinate=c["enrichment"]["coordinate"],
                    release_or_revision_date=c["enrichment"]["release_or_revision_date"],
                    bilingual_title=BilingualTitle(**c["enrichment"]["bilingual_title"]),
                    canonical_url=c["enrichment"]["canonical_url"],
                ),
            ),
            label=q["id"],
        )
        for q in questions
        for c in q["citations"]
    ]
    # GT-01 cites the 2024 then the 2025 rent; check the values too, not only the citations.
    gt01 = [c for c in claims if c.label == "GT-01"]
    claims += [replace(gt01[0], value=1972.0), replace(gt01[1], value=2045.0)]
    async with StatCanClient() as statcan, ValetClient() as valet:
        report = await CitationVerifier(statcan, valet).verify(claims)
    failures = [(f.claim.label, f.code.value, f.message) for f in report.failures]
    assert report.passed, failures


# ---------------------------------------------------------------------------
# Open Government Canada (CKAN) verification (Issue #53)
# ---------------------------------------------------------------------------

CKAN_PKG_ID = "11111111-2222-4333-8444-555555555555"
CKAN_RES_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
CKAN_OTHER_RES_ID = "99999999-8888-4777-8666-555555555555"


def ckan_dataset(
    *,
    package_id: str = CKAN_PKG_ID,
    resource_id: str = CKAN_RES_ID,
    metadata_modified: str | None = "2025-11-01T14:30:00",
    datastore_active: bool = True,
) -> CKANDatasetDetail:
    return CKANDatasetDetail(
        package_id=package_id,
        name="canadian-climate-normals",
        title_en="Canadian Climate Normals",
        title_fr="Normales climatiques canadiennes",
        notes_en="Historical climate observations.",
        notes_fr=None,
        organization_en="Environment and Climate Change Canada",
        organization_fr=None,
        metadata_modified=metadata_modified,
        time_period_coverage_start="1991-01-01",
        time_period_coverage_end="2020-12-31",
        license_title="Open Government Licence - Canada",
        license_url=OPEN_CANADA_LICENCE_URL,
        resources=(
            CKANResourceSummary(
                resource_id=resource_id,
                name_en="1991-2020 Normals Table",
                name_fr=None,
                format="CSV",
                datastore_active=datastore_active,
                url=f"https://open.canada.ca/data/dataset/{package_id}/resource/{resource_id}",
                last_modified=metadata_modified,
                size=1024,
            ),
        ),
        fetched_at="2026-10-28T00:00:00+00:00",
    )


def ckan_datastore_result(
    *,
    package_id: str = CKAN_PKG_ID,
    resource_id: str = CKAN_RES_ID,
    records: tuple[dict[str, Any], ...] = (
        {"_id": 1, "station_name": "TORONTO INTL A", "annual_mean_temp": "9.40"},
    ),
    metadata_modified: str | None = "2025-11-01T14:30:00",
) -> CKANDataStoreResult:
    return CKANDataStoreResult(
        resource_id=resource_id,
        package_id=package_id,
        title_en="Canadian Climate Normals",
        title_fr="Normales climatiques canadiennes",
        publisher_en="Open Government Canada / Environment and Climate Change Canada",
        fields=(
            CKANFieldSchema("_id", "int"),
            CKANFieldSchema("station_name", "text"),
            CKANFieldSchema("annual_mean_temp", "numeric"),
        ),
        records=records,
        total_records=len(records),
        release_or_revision_date=metadata_modified,
        fetched_at="2026-10-28T00:00:00+00:00",
    )


class FakeCKAN:
    def __init__(
        self,
        dataset: CKANDatasetDetail | Exception | None = None,
        datastore: CKANDataStoreResult | Exception | None = None,
    ) -> None:
        self.dataset = dataset if dataset is not None else ckan_dataset()
        self.datastore = datastore if datastore is not None else ckan_datastore_result()
        self.dataset_calls: list[str] = []
        self.datastore_calls: list[tuple[str, Mapping[str, Any] | None]] = []

    async def get_dataset(self, package_id: str) -> CKANDatasetDetail:
        self.dataset_calls.append(package_id)
        if isinstance(self.dataset, Exception):
            raise self.dataset
        return self.dataset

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
    ) -> CKANDataStoreResult:
        del package_id, q, fields, sort, limit, offset
        self.datastore_calls.append((resource_id, filters))
        if isinstance(self.datastore, Exception):
            raise self.datastore
        return self.datastore


async def test_ckan_valid_package_citation_passes() -> None:
    fake = FakeCKAN()
    citation = ckan_dataset().citation()
    v = await verifier(ckan=fake).verify_claim(Claim(citation, label="climate-pkg"))
    assert v.code is VerdictCode.VERIFIED, v.message
    assert v.passed
    assert v.official_release == "2025-11-01T14:30:00"
    assert fake.dataset_calls == [CKAN_PKG_ID]
    assert fake.datastore_calls == []


async def test_ckan_timestamp_coverage_period_passes() -> None:
    # open.canada.ca often stores time_period_coverage_start/end with "00:00:00" timestamps.
    detail = replace(
        ckan_dataset(),
        time_period_coverage_start="1988-01-01 00:00:00",
        time_period_coverage_end="2018-01-01 00:00:00",
    )
    fake = FakeCKAN(dataset=detail)
    v = await verifier(ckan=fake).verify_claim(Claim(detail.citation()))
    assert v.code is VerdictCode.VERIFIED, v.message


async def test_ckan_valid_resource_citation_passes() -> None:
    fake = FakeCKAN()
    citation = ckan_datastore_result().citation()
    assert citation.core.reference_period is None  # no time_period_coverage supplied
    v = await verifier(ckan=fake).verify_claim(Claim(citation, label="climate-res"))
    assert v.code is VerdictCode.VERIFIED, v.message
    assert v.passed
    assert fake.dataset_calls == [CKAN_PKG_ID]
    assert fake.datastore_calls == []


async def test_ckan_resource_value_claim_with_row_coordinate_passes() -> None:
    fake = FakeCKAN()
    base = ckan_datastore_result().citation()
    citation = replace(
        base,
        enrichment=replace(base.enrichment, coordinate="row=1, field=annual_mean_temp"),
    )
    v = await verifier(ckan=fake).verify_claim(Claim(citation, 9.4))
    assert v.code is VerdictCode.VERIFIED, v.message
    assert v.official_value == 9.4
    assert fake.datastore_calls == [(CKAN_RES_ID, {"_id": 1})]


async def test_ckan_wrong_resource_for_package_is_table_mismatch() -> None:
    fake = FakeCKAN()
    base = ckan_datastore_result(resource_id=CKAN_OTHER_RES_ID).citation()
    v = await verifier(ckan=fake).verify_claim(Claim(base))
    assert v.code is VerdictCode.TABLE_MISMATCH
    assert CKAN_OTHER_RES_ID in v.message
    assert CKAN_PKG_ID in v.message


async def test_ckan_stale_release_date_is_flagged() -> None:
    fake = FakeCKAN(dataset=ckan_dataset(metadata_modified="2026-02-01T09:00:00"))
    citation = ckan_dataset(metadata_modified="2025-11-01T14:30:00").citation()
    v = await verifier(ckan=fake).verify_claim(Claim(citation))
    assert v.code is VerdictCode.STALE_RELEASE
    assert v.official_release == "2026-02-01T09:00:00"
    assert "the dataset was modified since (package metadata or data)" in v.message


async def test_ckan_package_without_metadata_modified_notes_release_not_checked() -> None:
    detail = ckan_dataset(metadata_modified=None)
    fake = FakeCKAN(dataset=detail)
    v = await verifier(ckan=fake).verify_claim(Claim(detail.citation()))
    assert v.code is VerdictCode.VERIFIED, v.message
    assert v.passed
    assert v.official_release is None
    assert "release date not checked" in v.message
    assert "metadata_modified" in v.message


async def test_ckan_resource_without_metadata_modified_notes_release_not_checked() -> None:
    fake = FakeCKAN(
        dataset=ckan_dataset(metadata_modified=None),
        datastore=ckan_datastore_result(metadata_modified=None),
    )
    citation = ckan_datastore_result(metadata_modified=None).citation()
    v = await verifier(ckan=fake).verify_claim(Claim(citation))
    assert v.code is VerdictCode.VERIFIED, v.message
    assert v.passed
    assert v.official_release is None
    assert "release date not checked" in v.message
    assert "metadata_modified" in v.message

    row_citation = replace(
        citation,
        enrichment=replace(citation.enrichment, coordinate="row=1, field=annual_mean_temp"),
    )
    v_val = await verifier(ckan=fake).verify_claim(Claim(row_citation, 9.4))
    assert v_val.code is VerdictCode.VERIFIED, v_val.message
    assert v_val.official_value == 9.4
    assert "release date not checked" in v_val.message


async def test_ckan_value_mismatch_is_flagged() -> None:
    fake = FakeCKAN()
    base = ckan_datastore_result().citation()
    citation = replace(
        base,
        enrichment=replace(base.enrichment, coordinate="row=1, field=annual_mean_temp"),
    )
    v = await verifier(ckan=fake).verify_claim(Claim(citation, 12.5))
    assert v.code is VerdictCode.VALUE_MISMATCH
    assert v.official_value == 9.4
    assert "9.4" in v.message


async def test_ckan_value_claim_without_row_coordinate_is_not_value_checkable() -> None:
    fake = FakeCKAN()
    # Default connector coordinate is "DataStore (1 rows)", which cannot identify a row.
    citation = ckan_datastore_result().citation()
    v = await verifier(ckan=fake).verify_claim(Claim(citation, 9.4))
    assert v.code is VerdictCode.MALFORMED_CITATION
    assert "row=<_id>, field=<column>" in v.message
    assert fake.datastore_calls == []


async def test_ckan_citation_without_configured_source_reports_unavailable() -> None:
    citation = ckan_dataset().citation()
    v = await verifier(ckan=None).verify_claim(Claim(citation))
    assert v.code is VerdictCode.SOURCE_UNAVAILABLE
    assert "no CKAN source is configured" in v.message
    assert not v.passed


async def test_ckan_not_found_and_outage_are_distinguished() -> None:
    citation = ckan_dataset().citation()
    v_missing = await verifier(
        ckan=FakeCKAN(dataset=CKANNotFoundError(404, "Not found"))
    ).verify_claim(Claim(citation))
    v_outage = await verifier(ckan=FakeCKAN(dataset=CKANRequestError("timeout"))).verify_claim(
        Claim(citation)
    )
    assert v_missing.code is VerdictCode.NOT_FOUND
    assert v_outage.code is VerdictCode.SOURCE_UNAVAILABLE


async def test_ckan_malformed_uuid_never_reaches_source() -> None:
    fake = FakeCKAN()
    bad = CitationEnvelope(
        publisher="Open Government Canada",
        core=CoreVerificationTuple("not-a-uuid", CKAN_RES_ID, None),
        enrichment=MetadataEnrichment(
            coordinate=None,
            release_or_revision_date="2025-11-01T14:30:00",
            bilingual_title=BilingualTitle(en="Test", fr=None),
            canonical_url="https://open.canada.ca/data/en/dataset/not-a-uuid",
        ),
    )
    v = await verifier(ckan=fake).verify_claim(Claim(bad))
    assert v.code is VerdictCode.MALFORMED_CITATION
    assert "UUID" in v.message
    assert fake.dataset_calls == []


@pytest.mark.live
async def test_live_ckan_datastore_citation_verifies_end_to_end() -> None:
    async with CKANClient() as ckan:
        found = await ckan.search_datasets("population", datastore_only=True, limit=5)
        assert found.datasets, "expected at least one DataStore dataset for 'population'"
        dataset = found.datasets[0]
        resource_id = dataset.datastore_resource_ids[0]
        ds = await ckan.query_datastore(resource_id, package_id=dataset.package_id, limit=1)
        citation = ds.citation()

        ver = CitationVerifier(FakeStatCan(RENT_2025_SERIES), FakeValet(RATE_END_2025), ckan=ckan)
        meta_verdict = await ver.verify_claim(Claim(citation, label="live-ckan-resource"))
        assert meta_verdict.code is VerdictCode.VERIFIED, meta_verdict.message

        if ds.records and "_id" in ds.records[0]:
            row_id = int(ds.records[0]["_id"])
            row_citation = replace(
                citation,
                enrichment=replace(citation.enrichment, coordinate=f"row={row_id}, field=_id"),
            )
            value_verdict = await ver.verify_claim(
                Claim(row_citation, float(row_id), label="live-ckan-row-value")
            )
            assert value_verdict.code is VerdictCode.VERIFIED, value_verdict.message
            assert value_verdict.official_value == float(row_id)
