"""The European rule pack (spec 037): the checks on the synthetic sample, the clean twin's
silence, the evidence rule, masking, country detection, and the check-digit vectors."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from sahifa_core import contract, europe
from sahifa_core.checks import BY_TYPE, CATALOGUE
from sahifa_core.europe_sample import MIN_ROWS, european_tables, write_european_sample
from sahifa_core.models import (
    AssetProfile,
    AssetRef,
    CheckSpec,
    CheckStatus,
    ColumnProfile,
    Dimension,
    LogicalType,
    ScanReport,
    Severity,
)
from sahifa_core.profile import mask_personal
from sahifa_core.scan import ScanOptions, run_scan

NOW = datetime(2026, 10, 2, 6, 0, tzinfo=UTC)

EU_TYPES = {
    "eu.postcode",
    "eu.vat_id",
    "eu.national_id",
}


@pytest.fixture(scope="session")
def eu_report(tmp_path_factory: pytest.TempPathFactory) -> ScanReport:
    d = tmp_path_factory.mktemp("eu_faulty")
    write_european_sample(d)
    return run_scan(str(d), ScanOptions(sample_rows=0, now=NOW))


@pytest.fixture(scope="session")
def eu_clean_report(tmp_path_factory: pytest.TempPathFactory) -> ScanReport:
    d = tmp_path_factory.mktemp("eu_clean")
    write_european_sample(d, clean=True)
    return run_scan(str(d), ScanOptions(sample_rows=0, now=NOW))


def result_of(report: ScanReport, check_type: str, asset: str, column: str | None = None):  # type: ignore[no-untyped-def]
    return next(
        r
        for a in report.assets
        if a.ref.label == asset
        for r in a.checks
        if r.spec.type == check_type
        and (column is None or (r.spec.column or ", ".join(r.spec.columns)) == column)
    )


def text_asset(name: str, semantic: str | None = None) -> AssetProfile:
    col = ColumnProfile(
        name=name,
        position=1,
        physical_type="VARCHAR",
        logical_type=LogicalType.TEXT,
        semantic_type=semantic,
    )
    return AssetProfile(ref=AssetRef(name="shops"), columns=[col])


def write_csv(directory: Path, name: str, header: list[str], rows: list[list[str]]) -> None:
    lines = [",".join(header)] + [",".join(r) for r in rows]
    (directory / f"{name}.csv").write_text("\n".join(lines) + "\n")


def test_the_pack_is_three_rule_checks_of_r2() -> None:
    assert {c.type for c in CATALOGUE if c.pack == "eu"} == EU_TYPES
    for t in EU_TYPES:
        check = BY_TYPE[t]
        assert check.generated and check.release == "R2" and check.kind == "rule"
    assert BY_TYPE["eu.vat_id"].personal and BY_TYPE["eu.national_id"].personal
    assert not BY_TYPE["eu.postcode"].personal


def test_the_generic_shop_gets_no_eu_check(shop_report: ScanReport) -> None:
    assert not [s for s in shop_report.checks if s.type in EU_TYPES]


def test_the_pack_fires_on_the_european_sample(eu_report: ScanReport) -> None:
    by_type: dict[str, dict[tuple[str, str | None], int]] = {}
    for f in eu_report.findings:
        if f.check_type in EU_TYPES:
            by_type.setdefault(f.check_type, {})[(f.asset, f.column)] = f.failed
    assert by_type == {
        "eu.postcode": {
            ("customers_de", "postcode"): 2,
            ("customers_nl", "postcode"): 1,
            ("clients_fr", "code_postal"): 1,
        },
        "eu.vat_id": {
            ("customers_de", "vat_id"): 2,
            ("customers_nl", "vat_id"): 1,
            ("clients_fr", "tva_intra"): 1,
            ("companies", "vat_id"): 1,
        },
        "eu.national_id": {
            ("customers_de", "steuer_id"): 1,
            ("customers_nl", "bsn"): 1,
        },
    }


def test_clean_european_sample_is_silent(eu_clean_report: ScanReport) -> None:
    assert eu_clean_report.findings == []
    results = [r for a in eu_clean_report.assets for r in a.checks if r.spec.type in EU_TYPES]
    assert {r.spec.type for r in results} == EU_TYPES
    assert all(r.evaluated == 300 and r.failed == 0 and r.passed for r in results)


def test_eu_findings_explain_themselves(eu_report: ScanReport) -> None:
    for f in eu_report.findings:
        if f.check_type not in EU_TYPES:
            continue
        assert f.summary and f.next_step and f.examples
        assert f.failed > 0 and f.evaluated >= f.failed


def test_personal_pack_examples_are_masked(eu_report: ScanReport) -> None:
    vat = result_of(eu_report, "eu.vat_id", "customers_de", "vat_id")
    assert vat.examples and all(e.masked and "•" in (e.value or "") for e in vat.examples)
    steuer = result_of(eu_report, "eu.national_id", "customers_de", "steuer_id")
    assert steuer.examples and all(e.masked and "•" in (e.value or "") for e in steuer.examples)
    # A postcode is not personal data: the failing value is shown.
    postcode = result_of(eu_report, "eu.postcode", "customers_de", "postcode")
    assert {e.value for e in postcode.examples} == {"1234", "00000"}
    assert not any(e.masked for e in postcode.examples)


#: The sample's columns that hold VAT IDs or national numbers, and the columns a pack check keeps.
PERSONAL_COLUMNS = (
    ("customers_de", "vat_id"),
    ("customers_de", "steuer_id"),
    ("customers_nl", "vat_id"),
    ("customers_nl", "bsn"),
    ("clients_fr", "tva_intra"),
    ("companies", "vat_id"),
)


def test_no_value_of_a_personal_pack_column_is_in_the_report(eu_report: ScanReport) -> None:
    # ADR-0019: no value is ever shown. `Check.personal` cannot only mask the examples of the
    # pack's own result: the column profile is part of the report too, and a national number
    # read as an integer has no personal semantic type (its top values, min and max were raw).
    # The search is unquoted: an integer's value appears as `102694461.0` in the JSON.
    tables = {name: (header, rows) for name, header, rows in european_tables()}
    dump = eu_report.model_dump_json()
    for table, column in PERSONAL_COLUMNS:
        header, rows = tables[table]
        i = header.index(column)
        raw = {r[i] for r in rows if r[i]}
        shown = sorted(v for v in raw if v in dump)
        assert not shown, f"{table}.{column}: {len(shown)} raw values in the report, e.g. {shown[:3]}"
        asset = next(a for a in eu_report.assets if a.ref.name == table)
        prof = next(c.profile for c in asset.columns if c.profile.name == column)
        assert prof.top and all(t.masked and "•" in (t.value or "") for t in prof.top), column
        assert prof.min is None and prof.max is None and prof.mean is None and prof.quantiles is None, column


def test_the_country_of_a_postcode_comes_from_the_name() -> None:
    def country(name: str, semantic: str | None = None) -> str | None:
        asset = text_asset(name, semantic)
        return europe.postcode_country(asset.columns[0], asset)

    assert country("postcode_de") == "DE"
    assert country("plz") == "DE"
    assert country("code_postal") == "FR"
    assert country("postcode_pl") == "PL"
    assert country("postcode") is None  # no country named, no country column
    assert country("postcode", "postcode_de") == "DE"


def test_the_country_of_a_postcode_comes_from_the_country_column(
    eu_clean_report: ScanReport,
) -> None:
    asset = next(a for a in eu_clean_report.assets if a.ref.name == "customers_nl")
    profile = AssetProfile(ref=asset.ref, columns=[c.profile for c in asset.columns])
    postcode = profile.column("postcode")
    assert postcode is not None
    assert europe.postcode_country(postcode, profile) == "NL"


def test_a_postcode_column_with_a_country_in_the_name(tmp_path: Path) -> None:
    rows = [[str(i), "00-950" if i % 2 else "00950"] for i in range(1, 21)]
    rows.append(["21", "1234"])
    write_csv(tmp_path, "shops", ["id", "postcode_pl"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "eu.postcode", "shops", "postcode_pl")
    assert result.spec.params == {"country": "PL"}
    assert result.evaluated == 21 and result.failed == 1


def test_no_postcode_check_when_the_country_is_not_named(tmp_path: Path) -> None:
    write_csv(tmp_path, "shops", ["id", "postcode"], [[str(i), "10115"] for i in range(1, 21)])
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    assert not [s for s in report.checks if s.type == "eu.postcode"]


def test_a_postcode_named_column_of_words_gets_no_check(tmp_path: Path) -> None:
    # `cap` names Italy's postcode, but the values are words: a name alone is not evidence that
    # the column holds postcodes.
    rows = [[str(i), word] for i, word in enumerate(["Large", "Mid", "Small"] * 7, start=1)]
    write_csv(tmp_path, "shops", ["id", "cap"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    assert not [s for s in report.checks if s.type == "eu.postcode"]
    assert not [f for f in report.findings if f.check_type == "eu.postcode"]


def test_a_postal_address_column_gets_no_postcode_check(tmp_path: Path) -> None:
    # `postal_address` starts with `postal`, and the country column names DE, but the values
    # are addresses, not postcodes.
    rows = [[str(i), "DE", f"Hauptstrasse {i} 10115 Berlin"] for i in range(1, 21)]
    write_csv(tmp_path, "shops", ["id", "country", "postal_address"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    assert not [s for s in report.checks if s.type == "eu.postcode"]


def test_a_postcode_column_of_another_country_is_still_checked(tmp_path: Path) -> None:
    # A `plz` column of Dutch postcodes looks like postcodes, just not German ones: the check
    # stays and reports them against the named country's rule.
    rows = [[str(i), f"{1000 + i} AB"] for i in range(1, 21)]
    write_csv(tmp_path, "shops", ["id", "plz"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "eu.postcode", "shops", "plz")
    assert result.spec.params == {"country": "DE"}
    assert result.evaluated == 20 and result.failed == 20


def test_the_minimum_sample_is_ten_rows_and_reports_its_vat_and_national_faults(
    tmp_path: Path,
) -> None:
    # With four rows the evidence rule drops the broken VAT and national-ID columns (three of
    # four valid is below four in five); ten is the smallest row count that keeps them.
    assert MIN_ROWS == 10
    write_european_sample(tmp_path, rows=MIN_ROWS)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    failed = {
        (f.check_type, f.asset, f.column): f.failed
        for f in report.findings
        if f.check_type in ("eu.vat_id", "eu.national_id")
    }
    assert failed == {
        ("eu.vat_id", "customers_de", "vat_id"): 2,
        ("eu.vat_id", "customers_nl", "vat_id"): 1,
        ("eu.vat_id", "clients_fr", "tva_intra"): 1,
        ("eu.vat_id", "companies", "vat_id"): 1,
        ("eu.national_id", "customers_de", "steuer_id"): 1,
        ("eu.national_id", "customers_nl", "bsn"): 1,
    }


def test_a_column_of_random_vat_numbers_is_dropped(tmp_path: Path) -> None:
    # The format is right (DE and nine digits) but at most a few check digits pass: not a VAT
    # column (the demo shop's `vat_id` is such a column and must stay without a pack finding).
    rows = [[str(i), f"DE{100000000 + i * 7919}"] for i in range(1, 21)]
    write_csv(tmp_path, "invoices", ["id", "vat_id"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    assert not [s for s in report.checks if s.type == "eu.vat_id"]
    assert not [f for f in report.findings if f.check_type == "eu.vat_id"]


def test_a_vat_column_with_some_typos_is_kept(tmp_path: Path) -> None:
    valid = ["DE136695976", "DE786999039", "DE811907980"]
    rows = [[str(i + 1), n] for i, n in enumerate(valid * 7)]
    rows.append(["99", "DE136695977"])  # wrong check digit
    write_csv(tmp_path, "invoices", ["id", "vat_id"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "eu.vat_id", "invoices", "vat_id")
    assert result.evaluated == 22 and result.failed == 1


def test_a_national_id_read_as_an_integer(tmp_path: Path) -> None:
    rows = [[str(i), bsn] for i, bsn in enumerate(["486398614", "111222333", "123456782"] * 7, start=1)]
    write_csv(tmp_path, "people", ["id", "bsn"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    bsn = next(c.profile for a in report.assets for c in a.columns if c.profile.name == "bsn")
    assert bsn.logical_type.value == "integer"
    result = result_of(report, "eu.national_id", "people", "bsn")
    assert result.spec.params == {"kind": "nl_bsn"}
    assert result.evaluated == 21 and result.failed == 0


def test_a_repeated_national_id_is_not_the_columns_mean(tmp_path: Path) -> None:
    # A national number read as an integer keeps its check, so the column is personal: its
    # mean is the number itself when every row carries the same one.
    rows = [[str(i), "486398614"] for i in range(1, 21)]
    write_csv(tmp_path, "people", ["id", "bsn"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    bsn = next(c.profile for a in report.assets for c in a.columns if c.profile.name == "bsn")
    assert bsn.mean is None
    assert "486398614" not in report.model_dump_json()


def test_a_failed_evaluation_withholds_the_profile_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Checks that cannot run leave the asset with an error; nothing knows any more which of
    # its columns are personal, so no value of its profile is reported.
    import sahifa_core.scan as scan_module
    from sahifa_core.checks import Context
    from sahifa_core.errors import SahifaError

    rows = [[str(i), "486398614", "12053"] for i in range(1, 21)]
    write_csv(tmp_path, "people", ["id", "bsn", "postcode"], rows)
    real = scan_module.grouped_values

    def fail_for_bsn(ctx: Context, column: str) -> list[tuple[str, int]]:
        if column == "bsn":
            raise SahifaError("the source could not read the column")
        return real(ctx, column)

    monkeypatch.setattr(scan_module, "grouped_values", fail_for_bsn)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    asset = next(a for a in report.assets if a.ref.name == "people")
    assert asset.error
    dump = report.model_dump_json()
    assert "486398614" not in dump
    prof = next(c.profile for c in asset.columns if c.profile.name == "bsn")
    assert prof.top and all(t.masked and "•" in (t.value or "") for t in prof.top)
    assert prof.min is None and prof.max is None and prof.mean is None and prof.quantiles is None


def test_pack_parameters_have_a_contract_form(eu_report: ScanReport) -> None:
    for s in eu_report.checks:
        if s.type in EU_TYPES:
            assert contract.params_problem(s.type, contract.clean_params(s.params)) is None, s
    assert contract.params_problem("eu.postcode", {"country": "XX"}) is not None
    assert contract.params_problem("eu.national_id", {"kind": "fr_nir"}) is not None


def test_a_word_that_merely_contains_vat_is_no_vat_column() -> None:
    derivative = text_asset("derivative")
    assert not europe.is_vat_column(derivative.columns[0])
    vat = text_asset("vat_id")
    assert europe.is_vat_column(vat.columns[0])


@pytest.mark.parametrize(
    "value,ok",
    [
        ("DE136695976", True),
        ("DE 136 695 976", True),
        ("de136695976", True),
        ("DE136695978", False),
        ("DE12345", False),
        ("ATU02607884", True),
        ("ATU02607880", False),
        ("BE0465228133", True),
        ("BE0465228130", False),
        ("DK98130594", True),
        ("DK98130590", False),
        ("ES30355357A", True),
        ("ES303553570", False),
        ("FI55236862", True),
        ("FI55236860", False),
        ("FR04556584316", True),
        ("FR04556584310", False),
        ("IT60444860757", True),
        ("IT60444860750", False),
        ("LU62155063", True),
        ("LU62155060", False),
        ("PL3603987904", True),
        ("PL3603987900", False),
        ("PT415658764", True),
        ("PT415658760", False),
        ("SE892053781101", True),
        ("SE892053781100", False),
        ("NL864772545B80", True),  # the Netherlands: format only (ADR-0019)
        ("NL12345678B01", False),
        ("US123456789", False),
    ],
)
def test_vat_numbers_are_checked_by_country(value: str, ok: bool) -> None:
    assert europe.vat_ok(value) is ok


@pytest.mark.parametrize(
    "kind,value,ok",
    [
        ("de_steuer_id", "36574261809", True),
        ("de_steuer_id", "98415238701", True),
        ("de_steuer_id", "36574261890", False),
        ("de_steuer_id", "36554266806", False),  # the repeat rule of the Steuer-ID
        ("nl_bsn", "486398614", True),
        ("nl_bsn", "111222333", True),
        ("nl_bsn", "486398610", False),
        ("be_national_number", "95051709468", True),
        ("be_national_number", "85073003328", True),
        ("be_national_number", "85490100160", True),  # a BIS number: month 49
        ("be_national_number", "90250100194", True),  # a BIS number: month 25
        ("be_national_number", "04200001218", True),  # a BIS number with an unknown month (20)
        ("be_national_number", "74004001251", True),  # a BIS number with an unknown month (40)
        ("be_national_number", "90130100110", False),  # month 13 is neither a month nor a BIS one
        ("be_national_number", "95051709460", False),
    ],
)
def test_national_ids_are_checked_by_their_check_digit(kind: str, value: str, ok: bool) -> None:
    assert europe.national_id_ok(kind, value) is ok


@pytest.mark.parametrize(
    "country,value,ok",
    [
        ("DE", "10115", True),
        ("DE", "01067", True),
        ("DE", "00000", False),
        ("DE", "1234", False),
        ("AT", "1010", True),
        ("AT", "999", False),
        ("NL", "1234AB", True),
        ("NL", "1234 AB", True),
        ("NL", "12345", False),
        ("FR", "75008", True),
        ("FR", "20000", True),
        ("FR", "2A004", False),  # 2A/2B are department codes; Corsican postcodes are 20xxx
        ("FR", "7500", False),
        ("DK", "0800", True),  # Høje Taastrup
        ("DK", "1000", True),
        ("PL", "00-950", True),
        ("PL", "1234", False),
        ("PT", "1000-001", True),
        ("PT", "10000", False),
    ],
)
def test_postcodes_are_checked_by_country(country: str, value: str, ok: bool) -> None:
    assert europe.postcode_ok(country, value) is ok


@pytest.mark.parametrize(
    "value",
    ["97100", "97200", "97400", "97600", "98000", "01000"],
)
def test_french_overseas_postcodes_are_valid(value: str) -> None:
    # Guadeloupe, Martinique, Réunion, Mayotte, Monaco and a metropolitan code with a leading
    # zero: all assigned French postcodes, none inside 1000–95999.
    assert europe.postcode_ok("FR", value)


def test_a_personal_pack_column_is_never_a_segment_column(tmp_path: Path) -> None:
    # A column whose name says national number is personal even when the check on it is not
    # what carries the finding: a segment explanation must not print one of its values.
    bsns = ["486398614", "111222333", "123456782", "950517094"]
    rows = [[str(i), bsn, "DE", "1011" if bsn == bsns[0] else "10115"] for i, bsn in enumerate(bsns * 10)]
    write_csv(tmp_path, "people", ["id", "bsn", "country", "postcode"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    finding = next(f for f in report.findings if f.check_type == "eu.postcode")
    text = finding.explanation.text if finding.explanation else ""
    assert "bsn" not in text
    dump = report.model_dump_json()
    assert not [b for b in bsns if b in dump], "a BSN is in the report"


def test_a_dropped_pack_candidate_still_masks_its_column(tmp_path: Path) -> None:
    # The evidence rule drops a national-ID check whose values mostly fail the check digit.
    # The column's name still says national number, so its profile must not show the values.
    bad = ["36574261800", "98415238700"]
    rows = [[str(i), n] for i, n in enumerate(bad * 10, start=1)]
    write_csv(tmp_path, "people", ["id", "steuer_id"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    assert not [s for s in report.checks if s.type == "eu.national_id"]
    assert "36574261800" not in report.model_dump_json()
    prof = next(c.profile for a in report.assets for c in a.columns if c.profile.name == "steuer_id")
    assert prof.top and all(t.masked and "•" in (t.value or "") for t in prof.top)
    assert prof.min is None and prof.max is None and prof.mean is None and prof.quantiles is None


def test_a_postcode_read_as_a_whole_number_is_checked(tmp_path: Path) -> None:
    # `code_postal` without a leading zero is read as INTEGER by a file source; the check
    # applies to the digits as stored, as the national-ID check does.
    rows = [[str(i), "FR", "75008"] for i in range(1, 20)]
    rows.append(["20", "FR", "7500"])
    write_csv(tmp_path, "clients", ["id", "pays", "code_postal"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    postcode = next(c.profile for a in report.assets for c in a.columns if c.profile.name == "code_postal")
    assert postcode.logical_type.value == "integer"
    result = result_of(report, "eu.postcode", "clients", "code_postal")
    assert result.spec.params == {"country": "FR"}
    assert result.evaluated == 20 and result.failed == 1


def test_a_country_word_in_the_middle_of_a_name_is_not_the_country(tmp_path: Path) -> None:
    # `at` is an English word: `zip_at_checkout` holds German postcodes in a German table.
    rows = [[str(i), "DE", f"{10115 + i}"] for i in range(1, 21)]
    write_csv(tmp_path, "shops", ["id", "country", "zip_at_checkout"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "eu.postcode", "shops", "zip_at_checkout")
    assert result.spec.params == {"country": "DE"}
    assert result.failed == 0


def test_the_country_column_beats_the_inferred_postcode_type(tmp_path: Path) -> None:
    # Five-digit Italian postcodes look German to `sah.semantic_format` (country `IT` is in the
    # table): the pack must follow the table's country, not the inferred type.
    rows = [[str(i), "IT", "20100"] for i in range(1, 18)]
    rows += [["18", "IT", "00118"], ["19", "IT", "90100"], ["20", "IT", "40100"]]
    write_csv(tmp_path, "shops", ["id", "country", "postcode"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    postcode = next(c.profile for a in report.assets for c in a.columns if c.profile.name == "postcode")
    assert postcode.semantic_type == "postcode_de"
    result = result_of(report, "eu.postcode", "shops", "postcode")
    assert result.spec.params == {"country": "IT"}
    assert result.failed == 0


@pytest.mark.parametrize(
    "name,kind",
    [
        ("bsn", "nl_bsn"),
        ("burgerservicenummer", "nl_bsn"),
        ("burger_service_nummer", "nl_bsn"),
        ("steuer_id", "de_steuer_id"),
        ("steuerid", "de_steuer_id"),
        ("steuer_idnr", "de_steuer_id"),
        ("idnr", "de_steuer_id"),
        ("insz", "be_national_number"),
        ("niss", "be_national_number"),
        ("rijksregisternummer", "be_national_number"),
    ],
)
def test_national_id_names_match_as_words_or_the_whole_name(name: str, kind: str) -> None:
    assert europe.national_id_kind(text_asset(name).columns[0]) == kind


@pytest.mark.parametrize(
    "name",
    [
        "kunden_id_nr",
        "order_id_nr",
        "valid_nr",
        "paid_nr",
        "obs_num",
        "jobs_name",
        "jobs_nr",
        "abs_net",
        "subsnapshot",
        "insza",
        "tabs_name",
        "tennis_score",
        "admin_issue",
        # `idnr` is a plain "ID number" unless it is the whole name or beside `steuer`.
        "kunden_idnr",
        "artikel_idnr",
        "ust_idnr",
    ],
)
def test_a_word_that_only_contains_a_national_id_hint_is_no_national_id_column(name: str) -> None:
    assert europe.national_id_kind(text_asset(name).columns[0]) is None


@pytest.mark.parametrize(
    "name",
    [
        "vat",
        "vat_id",
        "vat_number",
        "vatcode",
        "ust_idnr",
        "ust_id_nr",
        "tva_intra",
        "btw_nummer",
        "partita_iva",
        "codice_iva",
        "nif",
        "num_tva",
    ],
)
def test_vat_column_names_are_whole_identifiers(name: str) -> None:
    assert europe.is_vat_column(text_asset(name).columns[0])


@pytest.mark.parametrize(
    "name",
    [
        "vat_status",
        "vat_rate",
        "tva_rate",
        "taux_tva",
        "mwst_satz",
        "iva_amount",
        "alv_prosentti",
        "vatican_city",
        "vatican",
        "ustensile",
        "momsen",
        "derivative",
        # Qualifiers need `iva`: a plain `codice` ("code") or `partita` ("item") is no VAT column.
        "codice",
        "partita",
    ],
)
def test_a_plain_word_is_no_vat_column(name: str) -> None:
    assert not europe.is_vat_column(text_asset(name).columns[0])


def test_other_checks_on_a_personal_column_show_no_value(tmp_path: Path) -> None:
    # `Check.personal` used to mask only the pack's own result. Every check on the column is
    # masked now: `sah.whitespace` is a generic finding on a personal column and shows no value.
    valid = ["DE136695976", "DE786999039", "DE811907980"]
    rows = [[str(i), n] for i, n in enumerate([v for v in valid for _ in range(10)], start=1)]
    rows += [[str(30 + i), v + "  "] for i, v in enumerate(valid, start=1)]
    write_csv(tmp_path, "invoices", ["id", "vat_id"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    dump = report.model_dump_json()
    assert not [v for v in valid if v in dump], "a VAT ID is in the report"
    whitespace = result_of(report, "sah.whitespace", "invoices", "vat_id")
    assert whitespace.examples and all(e.masked for e in whitespace.examples)
    generated = {s.type for s in report.checks if s.column == "vat_id"}
    assert not generated & {
        "sah.range",
        "sah.outliers",
        "sah.distribution_shift",
        "sah.accepted_values",
    }


def test_a_numeric_personal_column_gets_no_value_carrying_check(tmp_path: Path) -> None:
    # A BSN read as an integer: `sah.outliers` used to report its median and a failing value,
    # and `sah.range` / `sah.distribution_shift` / the mean anomaly carried min, max, mean and
    # quantiles in their parameters.
    bsns = ["486398614", "111222333", "123456782"]
    rows = [[str(i), bsns[i % 3]] for i in range(1, 121)]
    write_csv(tmp_path, "people", ["id", "bsn"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    dump = report.model_dump_json()
    assert not [b for b in bsns if b in dump], "a BSN is in the report"
    types = {s.type for s in report.checks if s.column == "bsn"}
    assert not types & {"sah.range", "sah.outliers", "sah.distribution_shift"}
    assert not [
        s for s in report.checks if s.type == "sah.metric_anomaly" and s.params.get("measure") == "mean"
    ]
    assert "eu.national_id" in types


def test_a_retired_pack_check_does_not_unmask_the_column(tmp_path: Path) -> None:
    # The owner retiring a noisy check has not said the numbers may be printed: the column is
    # personal by its name, before reconcile.
    bsns = ["486398614", "111222333", "123456782"]
    rows = [[str(i), bsns[i % 3]] for i in range(1, 61)]
    write_csv(tmp_path, "people", ["id", "bsn"], rows)
    first = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    spec = next(s for s in first.checks if s.type == "eu.national_id")
    retired = spec.model_copy(update={"status": CheckStatus.RETIRED})
    second = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW), saved={"people": [retired]})
    assert not [s for s in second.checks if s.type == "eu.national_id"]
    dump = second.model_dump_json()
    assert not [b for b in bsns if b in dump], "a BSN is in the report after retiring the check"
    prof = next(c.profile for a in second.assets for c in a.columns if c.profile.name == "bsn")
    assert prof.top and all(t.masked and "•" in (t.value or "") for t in prof.top)
    assert prof.min is None and prof.max is None and prof.mean is None and prof.quantiles is None


def test_a_plain_column_named_like_a_vat_word_is_not_masked(tmp_path: Path) -> None:
    # `vat_status` is an ordinary category column, not personal: its top values stay visible.
    values = ["registered", "exempt", "reverse_charge"]
    rows = [[str(i), values[i % 3]] for i in range(1, 31)]
    write_csv(tmp_path, "companies", ["id", "vat_status"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    assert not [s for s in report.checks if s.type in EU_TYPES]
    prof = next(c.profile for a in report.assets for c in a.columns if c.profile.name == "vat_status")
    assert prof.top and not any(t.masked for t in prof.top)
    assert {t.value for t in prof.top} == set(values)


def test_the_country_column_of_a_table_beats_the_postcode_word_in_the_name(tmp_path: Path) -> None:
    # `plz` is the word in Austria and Switzerland too: a table that says AT is Austrian.
    rows = [[str(i), "AT", f"{1010 + i % 20}"] for i in range(1, 21)]
    write_csv(tmp_path, "shops", ["id", "country", "plz"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "eu.postcode", "shops", "plz")
    assert result.spec.params == {"country": "AT"}
    assert result.failed == 0


def test_a_postcode_column_with_the_country_as_its_last_word(tmp_path: Path) -> None:
    # `code_postal_be` is a Belgian code, not a French one: the last word wins over `code_postal`.
    rows = [[str(i), f"{1000 + i}"] for i in range(1, 21)]
    write_csv(tmp_path, "shops", ["id", "code_postal_be"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "eu.postcode", "shops", "code_postal_be")
    assert result.spec.params == {"country": "BE"}
    assert result.failed == 0


def test_a_country_column_outside_the_pack_means_no_postcode_check(tmp_path: Path) -> None:
    # The table says US: the inferred `postcode_de` must not turn a US zip into a German
    # postcode and count one fault twice (`sah.semantic_format` already checks the format).
    rows = [[str(i), "US", "10010"] for i in range(1, 20)]
    rows.append(["20", "US", "K1A0B1"])  # makes the column text; one non-German code
    write_csv(tmp_path, "shops", ["id", "country", "zip"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    zip_col = next(c.profile for a in report.assets for c in a.columns if c.profile.name == "zip")
    assert zip_col.semantic_type == "postcode_de"
    assert not [s for s in report.checks if s.type == "eu.postcode"]
    assert not [f for f in report.findings if f.check_type == "eu.postcode"]
    assert [s for s in report.checks if s.type == "sah.semantic_format" and s.column == "zip"]


def test_a_country_column_in_three_letters_is_read(tmp_path: Path) -> None:
    rows = [[str(i), "DEU", "10115"] for i in range(1, 21)]
    write_csv(tmp_path, "shops", ["id", "country", "postcode"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "eu.postcode", "shops", "postcode")
    assert result.spec.params == {"country": "DE"}
    assert result.failed == 0


def test_mask_personal_drops_a_temporal_columns_newest_date() -> None:
    # `newest` is the raw maximum date of a temporal column. `mask_personal` dropped min, max,
    # mean and quantiles but left `newest`, so the failed-asset path and the declared-personal
    # path still printed the newest date of a personal column.
    col = ColumnProfile(
        name="birth_date",
        position=1,
        physical_type="DATE",
        logical_type=LogicalType.DATE,
        min="1900-01-01",
        max="2026-10-01",
        newest="2026-10-01",
    )
    prof = AssetProfile(ref=AssetRef(name="people"), columns=[col])
    mask_personal(prof, {"birth_date"})
    assert col.newest is None
    assert col.min is None and col.max is None


def test_a_saved_value_carrying_check_on_a_personal_column_is_not_evaluated(tmp_path: Path) -> None:
    # A locked `sah.range` saved before the column was known to be personal carries its min and
    # max in `params`, and counting rows against them reveals whether a value is present.
    bsns = ["486398614", "111222333", "123456782"]
    rows = [[str(i), bsns[i % 3]] for i in range(1, 121)]
    write_csv(tmp_path, "people", ["id", "bsn"], rows)
    first = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    ref = first.assets[0].ref
    saved = CheckSpec(
        id=f"sah.range:{ref.label}:bsn",
        type="sah.range",
        asset=ref,
        column="bsn",
        params={"min": 111222333, "max": 486398614},
        dimension=Dimension.ACCURACY,
        severity=Severity.HIGH,
        kind="baseline",
        status=CheckStatus.LOCKED,
    )
    second = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW), saved={ref.label: [saved]})
    asset = next(a for a in second.assets if a.ref.label == ref.label)
    held = [u for u in asset.unevaluated if u.spec.id == saved.id]
    assert held and held[0].reason == "personal_column"
    assert held[0].spec.params == {}
    reported = [s for s in second.checks if s.id == saved.id]
    assert reported and reported[0].params == {}
    assert not [r for r in asset.checks if r.spec.id == saved.id]
    dump = second.model_dump_json()
    assert "111222333" not in dump and "486398614" not in dump


def test_a_column_order_pair_of_national_ids_masks_its_examples(tmp_path: Path) -> None:
    # `sah.column_order` sets `columns` and no `column`; its failing example joins both raw
    # values. Both columns are BSN-named, so the pair is personal and its example is masked.
    rows = [[str(i), "486398614", "111222333"] for i in range(1, 31)]
    write_csv(tmp_path, "orders", ["id", "start_bsn", "end_bsn"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "sah.column_order", "orders", "start_bsn, end_bsn")
    assert result.failed == 30
    assert result.examples and all(e.masked for e in result.examples)
    dump = report.model_dump_json()
    assert "486398614" not in dump and "111222333" not in dump


def test_a_postcode_gate_counts_all_values_not_only_the_top_twenty(tmp_path: Path) -> None:
    # 20 postcodes twice each and 61 addresses once: `col.top` holds only the 20 postcodes and
    # the gate saw 100 % postcodes; four in five of all 101 values must decide.
    rows: list[list[str]] = []
    for i in range(1, 21):
        for _ in range(2):
            rows.append([str(len(rows) + 1), f"{10115 + i}"])
    for i in range(1, 62):
        rows.append([str(len(rows) + 1), f"Hauptstrasse {i} Berlin"])
    write_csv(tmp_path, "shops", ["id", "plz"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    assert not [s for s in report.checks if s.type == "eu.postcode"]


def test_a_country_column_with_two_countries_gives_no_inferred_postcode_fallback(
    tmp_path: Path,
) -> None:
    # `postcode_de` is the inferred type for any five-digit column; a country column that names
    # DE and IT is ambiguous, and an Italian 00118 is no German postcode.
    rows: list[list[str]] = []
    for k in range(10):
        rows.append([str(len(rows) + 1), "DE", f"010{67 + k}"])
        rows.append([str(len(rows) + 1), "IT", str(20100 + k)])
    write_csv(tmp_path, "shops", ["id", "country", "zip"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    zip_col = next(c.profile for a in report.assets for c in a.columns if c.profile.name == "zip")
    assert zip_col.semantic_type == "postcode_de"
    assert not [s for s in report.checks if s.type == "eu.postcode"]


def test_an_integer_column_named_cap_or_cp_is_no_postcode_column(tmp_path: Path) -> None:
    # `credit_cap`, `market_cap` and `cp` (cost price) are ordinary whole-number columns: the
    # short postcode words `cap` and `cp` name a postcode on a text column only.
    values = [1000, 2500, 5000, 7500, 15000, 20000, 50000]
    rows = [
        [
            str(i),
            "DE",
            str(values[i % len(values)]),
            str(values[i % len(values)] * 100),
            str(values[i % len(values)]),
        ]
        for i in range(1, 31)
    ]
    write_csv(tmp_path, "kunden", ["id", "country", "credit_cap", "market_cap", "cp"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    assert not [s for s in report.checks if s.type == "eu.postcode"]
    assert not [f for f in report.findings if f.check_type == "eu.postcode"]


def test_a_postcode_word_with_no_is_not_norway(tmp_path: Path) -> None:
    # `postal_no` is "postal number", not Norway: the table's country column decides.
    rows = [[str(i), "DE", f"{10115 + i % 20}"] for i in range(1, 21)]
    write_csv(tmp_path, "kunden", ["id", "country", "postal_no"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "eu.postcode", "kunden", "postal_no")
    assert result.spec.params == {"country": "DE"}
    assert result.failed == 0


def test_a_postcode_word_in_a_table_of_several_countries_gets_no_check(tmp_path: Path) -> None:
    # `plz` is German, Austrian and Swiss: a country column that names three countries gives
    # no check rather than judging every Austrian and Swiss row by the German rule.
    countries = ["DE", "AT", "CH"]
    rows = [[str(i), countries[i % 3], f"{1010 + i}"] for i in range(1, 61)]
    write_csv(tmp_path, "kunden", ["id", "land", "plz"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    assert not [s for s in report.checks if s.type == "eu.postcode"]


def test_a_postcode_named_for_a_country_outside_the_pack_gets_no_check(tmp_path: Path) -> None:
    # `code_postal_us` names the United States: no German fallback, even beside a DE table.
    rows = [[str(i), "DE", "10010"] for i in range(1, 21)]
    write_csv(tmp_path, "shops", ["id", "country", "code_postal_us"], rows)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    assert not [s for s in report.checks if s.type == "eu.postcode"]


def test_a_manual_value_check_on_a_national_id_column_is_not_evaluated(tmp_path: Path) -> None:
    # A national number has no semantic type; the name-based personal set holds for a
    # hand-written check too (spec 037 behaviour 4).
    bsns = ["486398614", "111222333", "123456782"]
    rows = [[str(i), bsns[i % 3]] for i in range(1, 31)]
    write_csv(tmp_path, "people", ["id", "bsn"], rows)
    first = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    ref = first.assets[0].ref
    saved = CheckSpec(
        id=f"sah.pattern:{ref.label}:bsn",
        type="sah.pattern",
        asset=ref,
        column="bsn",
        params={"patterns": ["[0-9]{9}"]},
        dimension=Dimension.VALIDITY,
        severity=Severity.MEDIUM,
        kind="manual",
        status=CheckStatus.ACTIVE,
        origin="manual",
    )
    second = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW), saved={ref.label: [saved]})
    asset = next(a for a in second.assets if a.ref.label == ref.label)
    held = [u for u in asset.unevaluated if u.spec.id == saved.id]
    assert held and held[0].reason == "personal_column"
    assert not [r for r in asset.checks if r.spec.id == saved.id]


@pytest.mark.parametrize(
    ("header", "column", "check_type", "params"),
    [
        (
            "bsn",  # name-based personal column (spec 037 behaviour 4)
            "bsn",
            "sah.pattern",
            {"patterns": ["999999999"]},
        ),
        (
            "email",  # semantic type `email` is personal (spec 033 behaviour 4)
            "email",
            "sah.accepted_values",
            {"values": ["a@example.org"]},
        ),
    ],
)
def test_a_suggested_value_check_on_a_personal_column_is_not_evaluated(
    tmp_path: Path, header: str, column: str, check_type: str, params: dict[str, list[str]]
) -> None:
    # A proposal from the model (`origin="suggested"`, spec 040) is evaluated while only
    # `proposed`; a value check on it would count rows against values the model wrote
    # before anyone approved the check, so it is withheld like a manual one.
    values = (
        ["486398614", "111222333", "123456782"]
        if header == "bsn"
        else ["a@example.org", "b@example.org", "c@example.org"]
    )
    rows = [[str(i), values[i % 3]] for i in range(1, 31)]
    write_csv(tmp_path, "people", ["id", header], rows)
    first = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    ref = first.assets[0].ref
    saved = CheckSpec(
        id=f"{check_type}:{ref.label}:{column}",
        type=check_type,
        asset=ref,
        column=column,
        params=params,
        dimension=Dimension.VALIDITY,
        severity=Severity.MEDIUM,
        kind="manual",
        status=CheckStatus.PROPOSED,
        origin="suggested",
    )
    second = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW), saved={ref.label: [saved]})
    asset = next(a for a in second.assets if a.ref.label == ref.label)
    held = [u for u in asset.unevaluated if u.spec.id == saved.id]
    assert held and held[0].reason == "personal_column"
    assert not [r for r in asset.checks if r.spec.id == saved.id]


def test_a_custom_rule_that_names_a_national_id_value_is_not_evaluated(tmp_path: Path) -> None:
    bsns = ["486398614", "111222333", "123456782"]
    rows = [[str(i), bsns[i % 3]] for i in range(1, 31)]
    write_csv(tmp_path, "people", ["id", "bsn"], rows)
    first = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    ref = first.assets[0].ref
    rule = CheckSpec(
        id=f"sah.custom_sql:{ref.label}:A bsn that is in the table",
        type="sah.custom_sql",
        asset=ref,
        params={"name": "A bsn that is in the table", "sql": "bsn = 486398614"},
        dimension=Dimension.CONSISTENCY,
        severity=Severity.HIGH,
        kind="rule",
        status=CheckStatus.ACTIVE,
        origin="manual",
    )
    second = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW), saved={ref.label: [rule]})
    asset = next(a for a in second.assets if a.ref.label == ref.label)
    held = [u for u in asset.unevaluated if u.spec.id == rule.id]
    assert held and held[0].reason == "personal_column"
    assert not [r for r in asset.checks if r.spec.id == rule.id]


def test_a_contract_value_check_on_a_national_id_column_is_not_imported() -> None:
    asset = AssetRef(name="people", kind="table")
    columns = [
        contract.ContractColumn("id", "BIGINT", "integer", key=True),
        contract.ContractColumn("bsn", "VARCHAR", "text"),
    ]
    check = CheckSpec(
        id="sah.accepted_values:people:bsn",
        type="sah.accepted_values",
        asset=asset,
        column="bsn",
        params={"values": ["486398614"]},
        dimension=Dimension.VALIDITY,
        severity=Severity.HIGH,
        kind="rule",
        status=CheckStatus.ACTIVE,
    )
    doc = contract.export_contract(asset, columns, [check], contract_id="x")
    out = contract.import_contract(doc, asset, columns=columns)
    assert not [s for s in out.specs if s.column == "bsn"]
    assert any("personal column" in s.reason for s in out.skipped)
