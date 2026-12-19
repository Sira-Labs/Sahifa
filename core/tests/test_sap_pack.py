"""The SAP rule pack (spec 036): detection, the checks on the synthetic SAP sample, the clean
twin's silence, `TCURC` and `T006`, deletion flags as store health, and contract parameters."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from sahifa_core import contract, sap
from sahifa_core.checks import BY_TYPE, CATALOGUE
from sahifa_core.errors import UsageError
from sahifa_core.models import AssetProfile, AssetReport, CheckSpec, CheckStatus, ScanReport
from sahifa_core.sap_sample import MIN_ROWS, sap_tables, write_sap_sample
from sahifa_core.scan import ScanOptions, run_scan

NOW = datetime(2026, 10, 2, 6, 0, tzinfo=UTC)

SAP_TYPES = {
    "sap.dats_valid",
    "sap.alpha_conversion",
    "sap.currency_reference",
    "sap.unit_reference",
    "sap.client_consistency",
}


@pytest.fixture(scope="session")
def sap_report(tmp_path_factory: pytest.TempPathFactory) -> ScanReport:
    d = tmp_path_factory.mktemp("sap_faulty")
    write_sap_sample(d)
    return run_scan(str(d), ScanOptions(sample_rows=0, now=NOW))


@pytest.fixture(scope="session")
def sap_clean_report(tmp_path_factory: pytest.TempPathFactory) -> ScanReport:
    d = tmp_path_factory.mktemp("sap_clean")
    write_sap_sample(d, clean=True)
    return run_scan(str(d), ScanOptions(sample_rows=0, now=NOW))


def sap_findings(report: ScanReport) -> dict[tuple[str, str | None], int]:
    return {(f.asset, f.column): f.failed for f in report.findings if f.check_type in SAP_TYPES}


def result_of(report: ScanReport, check_type: str, asset: str, column: str | None = None):  # type: ignore[no-untyped-def]
    return next(
        r
        for a in report.assets
        if a.ref.label == asset
        for r in a.checks
        if r.spec.type == check_type
        and (column is None or (r.spec.column or ", ".join(r.spec.columns)) == column)
    )


def test_the_pack_is_five_rule_checks_of_r2() -> None:
    assert {c.type for c in CATALOGUE if c.pack == "sap"} == SAP_TYPES
    for t in SAP_TYPES:
        check = BY_TYPE[t]
        assert check.generated and check.release == "R2" and check.kind == "rule"


def test_detection_needs_mandt_or_three_sap_fields(sap_clean_report: ScanReport) -> None:
    assets = {a.ref.name: a for a in sap_clean_report.assets}

    def profile(asset: AssetReport) -> AssetProfile:
        return AssetProfile(ref=asset.ref, columns=[c.profile for c in asset.columns])

    assert sap.looks_like_sap(profile(assets["BSEG"]))
    assert sap.looks_like_sap(profile(assets["MARA"]))
    # TCURC and T006 have no MANDT and too few SAP field names; the pack ignores them.
    assert not sap.looks_like_sap(profile(assets["TCURC"]))
    assert not sap.looks_like_sap(profile(assets["T006"]))
    assert not [
        c for c in sap_clean_report.checks if c.type in SAP_TYPES and c.asset.name in ("TCURC", "T006")
    ]


def test_the_generic_shop_gets_no_sap_check(shop_report: ScanReport) -> None:
    assert not [c for c in shop_report.checks if c.type in SAP_TYPES]


def test_the_pack_fires_on_the_sap_sample(sap_report: ScanReport) -> None:
    by_type: dict[str, dict[tuple[str, str | None], int]] = {}
    for f in sap_report.findings:
        if f.check_type in SAP_TYPES:
            by_type.setdefault(f.check_type, {})[(f.asset, f.column)] = f.failed
    assert by_type == {
        "sap.dats_valid": {("MARA", "ERSDA"): 2},
        "sap.alpha_conversion": {("BSEG", "BELNR"): 1},
        "sap.currency_reference": {("BSEG", "DMBTR, WAERS"): 2},
        "sap.unit_reference": {("BSEG", "MENGE, MEINS"): 2},
        "sap.client_consistency": {("KNA1", "MANDT"): 1, ("BSEG", "KUNNR"): 2},
    }


def test_clean_sap_sample_is_silent(sap_clean_report: ScanReport) -> None:
    assert sap_clean_report.findings == []
    assert not [h for h in sap_clean_report.health if h.type == "sap.deletion_flag_share"]
    # The pack did run: every one of its checks was evaluated, and none failed.
    results = [r for a in sap_clean_report.assets for r in a.checks if r.spec.type in SAP_TYPES]
    assert {r.spec.type for r in results} == SAP_TYPES
    assert all(r.evaluated > 0 and r.failed == 0 for r in results)
    assert result_of(sap_clean_report, "sap.currency_reference", "BSEG").failed == 0
    assert result_of(sap_clean_report, "sap.client_consistency", "BSEG", "KUNNR").failed == 0


def test_sap_findings_explain_themselves(sap_report: ScanReport) -> None:
    for f in sap_report.findings:
        if f.check_type not in SAP_TYPES:
            continue
        assert f.summary and f.next_step and f.failed > 0
        assert f.examples, f"{f.check_type} {f.column} has no examples"
    dats = next(f for f in sap_report.findings if f.check_type == "sap.dats_valid")
    assert {e.value for e in dats.examples} == {"20260230", "20261332"}
    alpha = next(f for f in sap_report.findings if f.check_type == "sap.alpha_conversion")
    assert [e.value for e in alpha.examples] == ["4711"]


def test_zero_date_is_empty_not_invalid(tmp_path: Path) -> None:
    rows = ["100,000000000000001000,20260115"] * 8
    rows += ["100,000000000000001001,00000000", "100,000000000000001002,20261332"]
    (tmp_path / "MARA.csv").write_text("MANDT,MATNR,ERSDA\n" + "\n".join(rows) + "\n")
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "sap.dats_valid", "MARA", "ERSDA")
    assert result.evaluated == 9  # the 00000000 row is not in the domain
    assert result.failed == 1
    assert [e.value for e in result.examples] == ["20261332"]
    assert not result.truncated  # every grouped value was read; nothing was cut off


def test_zero_date_read_as_a_number_is_empty_not_invalid(tmp_path: Path) -> None:
    # Without quotes the export may have read DATS as an integer: 00000000 arrives as 0.
    rows = ["100,20260115"] * 8 + ["100,0", "100,20261332"]
    (tmp_path / "MARA.csv").write_text("MANDT,ERSDA\n" + "\n".join(rows) + "\n")
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "sap.dats_valid", "MARA", "ERSDA")
    assert result.evaluated == 9  # the 0 row is not in the domain
    assert result.failed == 1
    assert [e.value for e in result.examples] == ["20261332"]


def test_zero_in_a_text_dats_column_is_invalid(tmp_path: Path) -> None:
    # With a 00000000 in the column the export keeps it text: `0` is then a value, not "no date".
    rows = ["100,20260115"] * 8 + ["100,00000000", "100,0", "100,20261332"]
    (tmp_path / "MARA.csv").write_text("MANDT,ERSDA\n" + "\n".join(rows) + "\n")
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "sap.dats_valid", "MARA", "ERSDA")
    assert result.spec.params == {"numeric": False}
    assert result.evaluated == 10  # only 00000000 is out of the domain; 0 and the bad date are in
    assert result.failed == 2
    assert {e.value for e in result.examples} == {"0", "20261332"}


def test_currency_keys_are_read_from_tcurc(tmp_path: Path) -> None:
    (tmp_path / "TCURC.csv").write_text("WAERS,ISOCD\nZ01,Z01\nZ02,Z02\n")
    rows = ["100,Z01,12.50"] * 5 + ["100,Z02,99.00"] * 4 + ["100,QQQ,7.00"]
    (tmp_path / "BSEG.csv").write_text("MANDT,WAERS,DMBTR\n" + "\n".join(rows) + "\n")
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "sap.currency_reference", "BSEG")
    assert result.evaluated == 10
    assert result.failed == 1  # Z01 and Z02 are valid: TCURC was read; QQQ is not


def test_waers_is_the_key_when_two_currency_keys_exist(tmp_path: Path) -> None:
    rows = ["100,EUR,USD,12.50"] * 10
    (tmp_path / "BSEG.csv").write_text("MANDT,HWAER,WAERS,DMBTR\n" + "\n".join(rows) + "\n")
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "sap.currency_reference", "BSEG")
    assert result.spec.columns == ["DMBTR", "WAERS"]  # one key column per asset: WAERS first


def test_meins_is_the_key_when_several_unit_keys_exist(tmp_path: Path) -> None:
    rows = ["100,0.5,ST,12"] * 10
    (tmp_path / "BSEG.csv").write_text("MANDT,GEWEI,MEINS,MENGE\n" + "\n".join(rows) + "\n")
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "sap.unit_reference", "BSEG")
    assert result.spec.columns == ["MENGE", "MEINS"]  # MEINS where the asset has it, else the first


def test_alpha_width_comes_from_all_rows_not_the_shown_top(tmp_path: Path) -> None:
    # 20 short values, two rows each (the shown top), and 120 unique padded keys of 18 characters:
    # the most frequent length over all rows is 18, although the top holds only the short ones.
    short = [f"00{i:02d}" for i in range(11, 31)]
    padded = [f"{1000 + i:018d}" for i in range(120)]
    rows = [f"100,{v}" for v in short] * 2 + [f"100,{v}" for v in padded]
    (tmp_path / "BSEG.csv").write_text("MANDT,BELNR\n" + "\n".join(rows) + "\n")
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "sap.alpha_conversion", "BSEG", "BELNR")
    assert result.spec.params == {"width": 18}
    assert result.evaluated == 160
    assert result.failed == 40
    assert {e.value for e in result.examples} <= set(short)


def test_space_padded_alpha_keys_are_measured_after_trim() -> None:
    """A space-padded ALPHA key (" 0000000001") is 10 characters: the width and fail() SQL
    measure the trimmed key, as the domain does. A saved width check once measured the padding."""
    from sahifa_core.checks.base import Context
    from sahifa_core.checks.sap_pack import AlphaConversion
    from sahifa_core.models import AssetRef, Dimension, Severity
    from sahifa_core.sql import DuckDBDialect

    class _Src:
        dialect = DuckDBDialect()

    ctx = Context(asset=None, assets={}, src=_Src(), rel=None, scan_time=NOW)  # type: ignore[arg-type]
    spec = CheckSpec(
        id="k1",
        type="sap.alpha_conversion",
        asset=AssetRef(name="BSEG"),
        column="BELNR",
        params={"width": 10},
        dimension=Dimension.VALIDITY,
        severity=Severity.MEDIUM,
        kind="manual",
        status=CheckStatus.ACTIVE,
    )
    check = AlphaConversion()
    assert "trim(" in check.domain(spec, ctx)
    assert check.fail(spec, ctx) == (
        'length(trim(CAST(s."BELNR" AS VARCHAR))) <> 10 '
        "AND ltrim(trim(CAST(s.\"BELNR\" AS VARCHAR)), '0') <> ''"
    )


def test_clients_are_a_tenth_of_all_rows(tmp_path: Path) -> None:
    # 21 clients over 31 rows: the shown top holds only 20 of them, the tenth is of all rows.
    rows = ["A"] * 8 + ["B"] * 3 + ["C"] * 2 + [f"Z{i:02d}" for i in range(1, 19)]
    (tmp_path / "MARA.csv").write_text(
        "MANDT,MATNR\n" + "\n".join(f"{m},000000000000001000" for m in rows) + "\n"
    )
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "sap.client_consistency", "MARA", "MANDT")
    assert result.spec.params == {"clients": ["A"]}  # 3 of 31 is under a tenth of the rows
    assert result.evaluated == 31
    assert result.failed == 23


def test_a_parent_holding_several_clients_is_still_a_candidate(tmp_path: Path) -> None:
    # The same customer key exists in both clients: distinct == non_null fails in the profile,
    # but the named parent (KNA1) is still the reference the name points at.
    kna1 = ["100,0000000001", "200,0000000001", "100,0000000002", "200,0000000002"]
    (tmp_path / "KNA1.csv").write_text("MANDT,KUNNR\n" + "\n".join(kna1) + "\n")
    bseg = ["100,0000000001"] * 5 + ["200,0000000002"] * 5
    (tmp_path / "BSEG.csv").write_text("MANDT,KUNNR\n" + "\n".join(bseg) + "\n")
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "sap.client_consistency", "BSEG", "KUNNR")
    assert result.evaluated == 10
    assert result.failed == 0


def test_a_space_padded_reference_key_still_matches(tmp_path: Path) -> None:
    # The SAP GUI pads ALPHA keys with spaces: the padded key is a reference and joins trimmed.
    kna1 = ["100,0000000001"] * 10
    (tmp_path / "KNA1.csv").write_text("MANDT,KUNNR\n" + "\n".join(kna1) + "\n")
    bseg = ["100, 0000000001"] * 10 + ["100, 0000000000 ", "100,0000000009"]
    (tmp_path / "BSEG.csv").write_text("MANDT,KUNNR\n" + "\n".join(bseg) + "\n")
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "sap.client_consistency", "BSEG", "KUNNR")
    assert result.evaluated == 11  # the zero-padded initial value is no reference
    assert result.failed == 1  # only 0000000009 is unknown


def test_the_sample_refuses_too_few_rows() -> None:
    with pytest.raises(UsageError):
        sap_tables(rows=3)


def test_the_minimum_sample_still_finds_every_planted_fault(tmp_path: Path) -> None:
    # At 20 rows the two KUNNR misses are still 90 % matches (both guesses kept) and BELNR
    # holds ten values (the ALPHA check applies). A smaller sample would omit documented
    # findings; MIN_ROWS is that boundary.
    assert MIN_ROWS == 20
    with pytest.raises(UsageError):
        sap_tables(rows=MIN_ROWS - 1)
    write_sap_sample(tmp_path, rows=MIN_ROWS)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    found = {
        (f.check_type, f.asset, f.column): f.failed for f in report.findings if f.check_type in SAP_TYPES
    }
    assert found == {
        ("sap.dats_valid", "MARA", "ERSDA"): 2,
        ("sap.alpha_conversion", "BSEG", "BELNR"): 1,
        ("sap.currency_reference", "BSEG", "DMBTR, WAERS"): 2,
        ("sap.unit_reference", "BSEG", "MENGE, MEINS"): 2,
        ("sap.client_consistency", "KNA1", "MANDT"): 1,
        ("sap.client_consistency", "BSEG", "KUNNR"): 2,
    }


def test_the_planted_orphan_is_no_generated_customer() -> None:
    # A fixed orphan key would collide with a generated customer once the sample grows past
    # it and the planted orphan fault would silently disappear; the orphan is derived from
    # the generated key range instead.
    for rows in (MIN_ROWS, 300, 40_000):
        tables = {name: table for name, _header, table in sap_tables(rows=rows)}
        keys = {row[1] for row in tables["KNA1"]}
        orphan = tables["BSEG"][6][8]
        assert orphan not in keys, rows


def test_a_cut_off_grouped_read_is_marked_truncated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The grouped read stops at MAX_GROUPS groups: the zero date is the check's domain, not a
    # value left unread, but a value the grouped read never saw must still be flagged.
    rows = ["100,000000000000001000,20260115"] * 8
    rows += ["100,000000000000001001,00000000", "100,000000000000001002,20261332"]
    (tmp_path / "MARA.csv").write_text("MANDT,MATNR,ERSDA\n" + "\n".join(rows) + "\n")
    # `Context.grouped` reads the one in `checks.base`; `scan` keeps its own import for the
    # explanation's failing values.
    monkeypatch.setattr("sahifa_core.checks.base.MAX_GROUPS", 2)
    monkeypatch.setattr("sahifa_core.scan.MAX_GROUPS", 2)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "sap.dats_valid", "MARA", "ERSDA")
    assert result.evaluated == 8  # the two groups read: the valid dates and the zero date
    assert result.truncated  # the invalid date was in a group that was cut off


def test_unit_keys_are_read_from_t006(tmp_path: Path) -> None:
    write_sap_sample(tmp_path, clean=True)
    clean = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    assert result_of(clean, "sap.unit_reference", "BSEG").failed == 0
    # Without T006 the sample's own unit ZST is unknown: the lookup is what kept it clean.
    (tmp_path / "T006.csv").unlink()
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    result = result_of(report, "sap.unit_reference", "BSEG")
    assert 0 < result.failed < result.evaluated


def test_a_reference_guess_without_evidence_is_dropped(tmp_path: Path) -> None:
    write_sap_sample(tmp_path, clean=True)
    # KNA1 holds other customer numbers than BSEG refers to: the guess is kept only at 90 %.
    rows = (tmp_path / "KNA1.csv").read_text().splitlines()
    header = rows[0]
    changed = [header]
    for line in rows[1:]:
        parts = line.split(",")
        parts[1] = f"{int(parts[1]) + 5000:010d}"
        changed.append(",".join(parts))
    (tmp_path / "KNA1.csv").write_text("\n".join(changed) + "\n")
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    assert "sap.client_consistency" not in {
        r.spec.type
        for a in report.assets
        for r in a.checks
        if a.ref.name == "BSEG" and r.spec.column == "KUNNR"
    }


def test_deletion_flags_are_store_health(tmp_path: Path) -> None:
    write_sap_sample(tmp_path, clean=True, deletion_flags=True)
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    items = [h for h in report.health if h.type == "sap.deletion_flag_share"]
    assert len(items) == 1
    assert (items[0].asset, items[0].column) == ("MARA", "LVORM")
    assert "2 of 75" in items[0].summary
    assert report.findings == []


def test_a_zero_one_flag_column_is_no_dats_column(tmp_path: Path) -> None:
    # `updated`, `counter` (all zero) and `validated`: 0/1 flag columns of an SAP staging table.
    # `0` was taken as the empty date, so every 1 became an invalid date at 100 %.
    rows = [f"100,{i:018d},{1 if i % 10 == 0 else 0},0,{1 if i % 8 == 0 else 0}" for i in range(200)]
    (tmp_path / "ZTAB.csv").write_text("MANDT,MATNR,updated,counter,validated\n" + "\n".join(rows) + "\n")
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    assert not [r for a in report.assets for r in a.checks if r.spec.type == "sap.dats_valid"]
    assert not [f for f in report.findings if f.check_type == "sap.dats_valid"]


def test_a_master_table_is_not_the_child_of_its_only_neighbour(tmp_path: Path) -> None:
    mara = [f"100,{1000 + i:018d}" for i in range(200)]
    makt = [f"100,{1000 + i:018d}" for i in range(190)]
    (tmp_path / "MARA.csv").write_text("MANDT,MATNR\n" + "\n".join(mara) + "\n")
    (tmp_path / "MAKT.csv").write_text("MANDT,MATNR\n" + "\n".join(makt) + "\n")
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    # MARA is the named parent of MATNR: its key does not refer to MAKT, the text table.
    assert not [
        r
        for a in report.assets
        if a.ref.name == "MARA"
        for r in a.checks
        if r.spec.type == "sap.client_consistency" and r.spec.column == "MATNR"
    ]


def test_a_decimal_text_column_is_no_alpha_key(tmp_path: Path) -> None:
    values = ["1.5", "2.5", "-3.25", "1e5", '"12,5"', "007"] * 3
    rows = [f"100,{v}" for v in values]
    (tmp_path / "BSEG.csv").write_text("MANDT,BELNR\n" + "\n".join(rows) + "\n")
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    assert not [r for a in report.assets for r in a.checks if r.spec.type == "sap.alpha_conversion"]


def test_a_deletion_flag_other_than_x_counts(tmp_path: Path) -> None:
    # EKPO-LOEKZ is `L` for deleted, `S` for blocked: any non-blank value is a flag.
    rows = [f"100,{i:018d},{'L' if i % 10 == 0 else ''}" for i in range(100)]
    rows[-1] = f"100,{99:018d},X"
    (tmp_path / "MARA.csv").write_text("MANDT,MATNR,LOEKZ\n" + "\n".join(rows) + "\n")
    report = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    items = [h for h in report.health if h.type == "sap.deletion_flag_share"]
    assert len(items) == 1
    assert (items[0].asset, items[0].column) == ("MARA", "LOEKZ")
    assert "11 of 100" in items[0].summary


def test_pack_parameters_have_a_contract_form(sap_report: ScanReport) -> None:
    for s in sap_report.checks:
        if s.type in SAP_TYPES:
            assert contract.params_problem(s.type, contract.clean_params(s.params)) is None, s


def test_sap_contracts_round_trip(sap_report: ScanReport) -> None:
    # A contract Sahifa exports for an SAP asset is imported back without a skipped rule; the
    # two reference checks name two columns, as `sah.column_order` does.
    docs = [contract.load_yaml(contract.dump_yaml(d)) for d in contract.contracts_of(sap_report).values()]
    assets = {
        a.ref.label: (
            a.ref,
            [
                contract.ContractColumn(
                    c.profile.name,
                    c.profile.physical_type,
                    c.profile.logical_type.value,
                    c.profile.semantic_type,
                    c.profile.role.value == "key",
                )
                for c in a.columns
            ],
        )
        for a in sap_report.assets
    }
    saved, skipped = contract.saved_from_contracts(docs, assets)
    assert skipped == []
    types = {s.type for v in saved.values() for s in v}
    assert {"sap.currency_reference", "sap.unit_reference"} <= types


def test_a_missing_parent_is_unevaluated(tmp_path: Path) -> None:
    write_sap_sample(tmp_path, clean=True)
    first = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW))
    saved: dict[str, list] = {}
    for s in first.checks:
        if s.type in SAP_TYPES:
            saved.setdefault(s.asset.label, []).append(s.model_copy(update={"status": CheckStatus.LOCKED}))
    (tmp_path / "KNA1.csv").unlink()
    again = run_scan(str(tmp_path), ScanOptions(sample_rows=0, now=NOW), saved=saved)
    bseg = next(a for a in again.assets if a.ref.name == "BSEG")
    assert bseg.error is None
    assert any(u.reason == "parent_missing" and u.spec.column == "KUNNR" for u in bseg.unevaluated)
