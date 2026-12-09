from __future__ import annotations

import json

from sahifa_core.cli import main


def test_scan_json(shop, capsys) -> None:  # type: ignore[no-untyped-def]
    assert main(["scan", str(shop), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["findings"] and report["score"]["overall"] is not None


def test_usage_error(tmp_path, capsys) -> None:  # type: ignore[no-untyped-def]
    assert main(["scan", str(tmp_path / "missing")]) == 2


def test_checks_lists_catalogue(capsys) -> None:  # type: ignore[no-untyped-def]
    assert main(["checks"]) == 0
    assert "sah.foreign_key" in capsys.readouterr().out


def test_pretty_names_where_failing_rows_cluster() -> None:
    """Spec 031: the explanation is a line of its own under the finding it belongs to."""
    from sahifa_core.cli import pretty

    finding = {
        "severity": "high",
        "summary": "10 of 1,000 values are not valid IBANs.",
        "check_type": "sah.x",
    }
    explained = {
        **finding,
        "explanation": {"text": "100.0 % of the failing rows (10 of 10) have country = FR; …"},
    }
    report = {
        "source": {"label": "shop", "kind": "duckdb"},
        "stats": {"assets": 1, "columns": 2, "checks_active": 3, "checks_proposed": 0, "duration_s": 0.1},
        "score": {"overall": 99.0, "low": 98.0, "high": 100.0, "dimensions": {}},
        "findings": [explained, {**finding, "explanation": None}, finding],
        "health": [],
    }
    lines = pretty(report).splitlines()
    at = next(i for i, line in enumerate(lines) if "not valid IBANs" in line)
    assert lines[at + 1].strip() == "100.0 % of the failing rows (10 of 10) have country = FR; …"
    assert sum("of the failing rows" in line for line in lines) == 1
