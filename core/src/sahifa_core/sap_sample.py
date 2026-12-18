"""A synthetic SAP sample (spec 036): an anonymised, S/4HANA-like extract as CSV files.

Nothing here comes from a real SAP system. `write_sap_sample(directory, clean=False)` writes
tables with the faults the `sap.*` checks are meant to find (an invalid DATS date, a key
without its leading zeros, amounts and quantities without a currency or unit, a row of another
client, a reference that only exists in another client and an orphan reference);
`clean=True` writes the same tables without them. `TCURC` and `T006` are part of the sample so
the checks' lookup of the SAP currency and unit tables is exercised.
"""

from __future__ import annotations

import csv
import random
from datetime import date, timedelta
from pathlib import Path

from .errors import UsageError

#: `BSEG` rows the sample's faults need to be found, not only planted: at 20 rows the two
#: `KUNNR` misses still leave a 90 % match (the reference guess is kept) and `BELNR` has
#: ten values (the ALPHA check applies). A smaller sample drops documented findings.
MIN_ROWS = 20

MANDT = "100"
START = date(2019, 1, 1)
END = date(2025, 12, 31)

FIRST = [
    "Anna",
    "Ben",
    "Clara",
    "David",
    "Elif",
    "Farid",
    "Greta",
    "Hamza",
    "Ines",
    "Jonas",
    "Karim",
    "Lea",
    "Maryam",
    "Noah",
    "Omar",
    "Paula",
    "Rania",
    "Samir",
    "Tara",
    "Yusuf",
]
LAST = [
    "Schmidt",
    "Yilmaz",
    "Weber",
    "Haddad",
    "Fischer",
    "Rahman",
    "Wagner",
    "Becker",
    "Hoffmann",
    "Aziz",
    "Koch",
    "Richter",
    "Klein",
    "Nowak",
    "Silva",
    "Berger",
    "Lange",
    "Duman",
    "Vetter",
    "Krause",
]
CITIES = [
    "Berlin",
    "Hamburg",
    "Munich",
    "Cologne",
    "Frankfurt",
    "Stuttgart",
    "Leipzig",
    "Dresden",
    "Vienna",
    "Zurich",
]
LANDS = ["DE", "DE", "DE", "AT", "CH", "FR", "NL"]
COMPANIES = [("1000", "North Ltd"), ("2000", "South Ltd"), ("3000", "West Ltd"), ("4000", "East Ltd")]
PLANTS = [
    ("1001", "Berlin"),
    ("1002", "Hamburg"),
    ("1003", "Munich"),
    ("1004", "Cologne"),
    ("1005", "Vienna"),
    ("1006", "Zurich"),
]
CURRENCIES = ["EUR", "EUR", "EUR", "USD", "GBP", "CHF", "JPY", "PLN", "SEK", "DKK"]
UNITS = ["ST", "ST", "ST", "KG", "L", "M", "M2", "H"]
MATERIAL_TYPES = ["FERT", "HALB", "ROH"]
#: `T006` of the sample; `ZST` is a unit only `T006` knows, so the lookup is tested.
T006_UNITS = [
    ("ST", "CNT"),
    ("KG", "MASS"),
    ("G", "MASS"),
    ("L", "VOLU"),
    ("M", "LENG"),
    ("M2", "AREA"),
    ("M3", "VOLU"),
    ("H", "TIME"),
    ("MIN", "TIME"),
    ("KWH", "ENER"),
    ("TO", "MASS"),
    ("ZST", "CNT"),
]

Table = tuple[str, list[str], list[list[str]]]


def _write(directory: Path, table: Table) -> None:
    name, header, rows = table
    with (directory / f"{name}.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def sap_tables(
    *, rows: int = 300, seed: int = 7, clean: bool = False, deletion_flags: bool = False
) -> list[Table]:
    """The tables of the sample as `(name, header, rows)`; `rows` is the number of `BSEG` rows
    (at least `MIN_ROWS`)."""
    if rows < MIN_ROWS:
        raise UsageError(f"the sample needs at least {MIN_ROWS} BSEG rows")
    rng = random.Random(seed)
    span = (END - START).days
    materials = [
        (
            f"{1000 + i:018d}",
            rng.choice(MATERIAL_TYPES),
            rng.choice(UNITS),
            (START + timedelta(days=rng.randint(0, span))).strftime("%Y%m%d"),
        )
        for i in range(max(12, rows // 4))
    ]
    customers = [
        [
            MANDT,
            f"{10 + i:010d}",
            f"{FIRST[i % len(FIRST)]} {LAST[(i // len(FIRST)) % len(LAST)]}",
            rng.choice(LANDS),
            rng.choice(CITIES),
            f"{rng.randint(10000, 99999)}",
        ]
        for i in range(max(20, rows // 4))
    ]
    mara_header = ["MANDT", "MATNR", "MTART", "MEINS", "ERSDA"]
    mara = [[MANDT, matnr, mtart, meins, ersda] for matnr, mtart, meins, ersda in materials]
    if deletion_flags:
        mara_header.append("LVORM")
        for i, row in enumerate(mara):
            row.append("X" if i < 2 else "")
    marc: list[list[str]] = []
    for matnr, _, _, _ in materials:
        plants = rng.sample([code for code, _ in PLANTS], rng.choice([1, 2]))
        marc += [[MANDT, matnr, plant] for plant in sorted(plants)]
    bseg = [
        [
            MANDT,
            rng.choice([code for code, _ in COMPANIES]),
            f"{i + 1:010d}",
            "2026",
            rng.choice(CURRENCIES),
            f"{rng.uniform(10, 5000):.2f}",
            str(rng.randint(1, 100)),
            rng.choice([*UNITS, "ZST"]),
            rng.choice(customers[:-1])[1],
            rng.choice(materials)[0],
        ]
        for i in range(rows)
    ]
    if not clean:
        mara[0][4] = "20261332"  # month 13
        mara[1][4] = "20260230"  # 30 February
        bseg[0][2] = "4711"  # leading zeros stripped
        bseg[1][4] = ""  # amount without a currency key
        bseg[2][4] = "XYZ"  # not a currency of ISO 4217 or TCURC
        bseg[3][7] = ""  # quantity without a unit
        bseg[4][7] = "QQQ"  # not a unit of T006
        customers[-1][0] = "200"  # a row of another client
        bseg[5][8] = customers[-1][1]  # refers to that customer, who lives in client 200
        bseg[6][8] = f"{10 + len(customers):010d}"  # refers to no customer at all
    return [
        ("MARA", mara_header, mara),
        ("MARC", ["MANDT", "MATNR", "WERKS"], marc),
        ("T001", ["MANDT", "BUKRS", "BUTXT"], [[MANDT, code, name] for code, name in COMPANIES]),
        ("T001W", ["MANDT", "WERKS", "NAME1"], [[MANDT, code, name] for code, name in PLANTS]),
        (
            "KNA1",
            ["MANDT", "KUNNR", "NAME1", "LAND1", "ORT01", "PSTLZ"],
            customers,
        ),
        ("TCURC", ["WAERS", "ISOCD"], [[c, c] for c in sorted(set(CURRENCIES))]),
        ("T006", ["MSEHI", "DIMID"], [[unit, dim] for unit, dim in T006_UNITS]),
        (
            "BSEG",
            ["MANDT", "BUKRS", "BELNR", "GJAHR", "WAERS", "DMBTR", "MENGE", "MEINS", "KUNNR", "MATNR"],
            bseg,
        ),
    ]


def write_sap_sample(
    directory: Path,
    *,
    rows: int = 300,
    seed: int = 7,
    clean: bool = False,
    deletion_flags: bool = False,
) -> None:
    """Write the sample's CSV files into `directory` (created when missing)."""
    directory.mkdir(parents=True, exist_ok=True)
    for table in sap_tables(rows=rows, seed=seed, clean=clean, deletion_flags=deletion_flags):
        _write(directory, table)
