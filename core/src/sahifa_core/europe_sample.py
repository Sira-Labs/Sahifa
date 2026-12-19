"""A synthetic European sample (spec 037): anonymised CSVs with postcodes, VAT IDs and national
identification numbers, for the `eu.*` checks.

Nothing here comes from real people or companies: every name, number and postcode is written
from a seeded random generator. `write_european_sample(directory, clean=False)` writes four
tables whose faults the checks are meant to find (postcodes of another country, VAT IDs and
national numbers with a wrong check digit); `clean=True` writes the same tables without them.
"""

from __future__ import annotations

import calendar
import csv
import random
from collections.abc import Callable
from pathlib import Path

from . import europe
from .errors import UsageError

#: Rows the sample's faults need: each table's first rows hold them. Ten is the smallest count
#: that keeps the evidence rule (four in five valid) for the broken VAT and national-ID columns.
MIN_ROWS = 10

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
DE_CITIES = ["Berlin", "Hamburg", "Munich", "Cologne", "Frankfurt", "Stuttgart", "Leipzig", "Dresden"]
NL_CITIES = ["Amsterdam", "Rotterdam", "Utrecht", "Eindhoven", "Groningen", "Leiden"]
FR_CITIES = ["Paris", "Lyon", "Marseille", "Toulouse", "Nantes", "Lille"]
#: The countries of the mixed table; each VAT number there is valid for its own country.
VAT_COUNTRIES = ["AT", "BE", "IT", "ES", "PL", "PT", "SE", "DK", "FI", "LU"]

Table = tuple[str, list[str], list[list[str]]]


def _write(directory: Path, table: Table) -> None:
    name, header, rows = table
    with (directory / f"{name}.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def _valid(make: Callable[[int], str], tries: int) -> str:
    """The first of `tries` candidates that `make` marks valid with `europe.vat_ok`."""
    for i in range(tries):
        value = make(i)
        if europe.vat_ok(value):
            return value
    raise UsageError("the sample could not build a valid number")


def _vat(rng: random.Random, country: str) -> str:
    """A valid VAT number of `country` with random digits."""
    if country == "DE":
        body = str(rng.randint(1, 9)) + "".join(str(rng.randint(0, 9)) for _ in range(7))
        return _valid(lambda c: f"DE{body}{c}", 10)
    if country == "AT":
        body = "".join(str(rng.randint(0, 9)) for _ in range(7))
        return _valid(lambda c: f"ATU{body}{c}", 10)
    if country == "BE":
        body = "0" + "".join(str(rng.randint(0, 9)) for _ in range(7))
        return _valid(lambda c: f"BE{body}{c:02d}", 100)
    if country == "DK":
        for _ in range(50):
            body = str(rng.randint(1, 9)) + "".join(str(rng.randint(0, 9)) for _ in range(6))
            for c in range(10):
                if europe.vat_ok(f"DK{body}{c}"):
                    return f"DK{body}{c}"
        raise UsageError("the sample could not build a valid Danish VAT number")
    if country == "FI":
        for _ in range(50):
            body = "".join(str(rng.randint(0, 9)) for _ in range(7))
            for c in range(10):
                if europe.vat_ok(f"FI{body}{c}"):
                    return f"FI{body}{c}"
        raise UsageError("the sample could not build a valid Finnish VAT number")
    if country == "FR":
        prefix = "".join(str(rng.randint(0, 9)) for _ in range(8))
        for last in range(10):
            for key in range(100):
                value = f"FR{key:02d}{prefix}{last}"
                if europe.vat_ok(value):
                    return value
        raise UsageError("the sample could not build a valid French VAT number")
    if country == "IT":
        body = str(rng.randint(1, 9)) + "".join(str(rng.randint(0, 9)) for _ in range(6))
        province = f"{rng.randint(1, 100):03d}"
        return _valid(lambda c: f"IT{body}{province}{c}", 10)
    if country == "ES":
        digits = "".join(str(rng.randint(0, 9)) for _ in range(8))
        letters = "TRWAGMYFPDXBNJZSQVHLCKE"
        return _valid(lambda c: f"ES{digits}{letters[c]}", 26)
    if country == "PL":
        for _ in range(50):
            body = "".join(str(rng.randint(0, 9)) for _ in range(9))
            for c in range(10):
                if europe.vat_ok(f"PL{body}{c}"):
                    return f"PL{body}{c}"
        raise UsageError("the sample could not build a valid Polish VAT number")
    if country == "PT":
        body = str(rng.randint(1, 9)) + "".join(str(rng.randint(0, 9)) for _ in range(7))
        return _valid(lambda c: f"PT{body}{c}", 10)
    if country == "SE":
        body = "".join(str(rng.randint(0, 9)) for _ in range(9))
        return _valid(lambda c: f"SE{body}{c}01", 10)
    if country == "LU":
        body = "".join(str(rng.randint(0, 9)) for _ in range(6))
        return _valid(lambda c: f"LU{body}{c:02d}", 100)
    raise UsageError(f"no VAT numbers for {country}")


def _vat_nl(rng: random.Random) -> str:
    """A Dutch VAT number: 9 digits, B and 2 digits (format only; see ADR-0019)."""
    return f"NL{rng.randint(100000000, 999999999)}B{rng.randint(1, 99):02d}"


def _steuer_id(rng: random.Random) -> str:
    while True:
        digits = rng.sample("0123456789", 9)
        if digits[0] == "0":
            continue
        first = [*digits, rng.choice(digits)]
        rng.shuffle(first)
        if first[0] == "0":
            continue
        body = "".join(first)
        for c in range(10):
            if europe.national_id_ok("de_steuer_id", f"{body}{c}"):
                return f"{body}{c}"
    raise UsageError("the sample could not build a valid Steuer-ID")


def _bsn(rng: random.Random) -> str:
    while True:
        body = str(rng.randint(1, 9)) + "".join(str(rng.randint(0, 9)) for _ in range(7))
        for c in range(10):
            if europe.national_id_ok("nl_bsn", f"{body}{c}"):
                return f"{body}{c}"
    raise UsageError("the sample could not build a valid BSN")


def _be_national_number(rng: random.Random) -> str:
    while True:
        year, month = rng.randint(1950, 2005), rng.randint(1, 12)
        day = rng.randint(1, calendar.monthrange(year, month)[1])
        base = f"{year % 100:02d}{month:02d}{day:02d}{rng.randint(1, 999):03d}"
        value = f"{base}{97 - int(base) % 97:02d}"
        if europe.national_id_ok("be_national_number", value):
            return value
    raise UsageError("the sample could not build a valid Belgian national number")


def _break_last(value: str, rng: random.Random) -> str:
    """The same number with its last character changed: the check digit no longer fits."""
    last = value[-1]
    other = next(str(d) for d in range(10) if str(d) != last)
    return value[:-1] + other


def _postcode_de(rng: random.Random) -> str:
    return f"{rng.randint(1001, 99998):05d}"


def _postcode_nl(rng: random.Random) -> str:
    letters = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    return f"{rng.randint(1000, 9999)} {rng.choice(letters)}{rng.choice(letters)}"


def _postcode_fr(rng: random.Random) -> str:
    return f"{rng.randint(1000, 95999):05d}"


def european_tables(*, rows: int = 300, seed: int = 7, clean: bool = False) -> list[Table]:
    """The tables of the sample as `(name, header, rows)`; `rows` is the number of rows of each
    customer table (at least `MIN_ROWS`)."""
    if rows < MIN_ROWS:
        raise UsageError(f"the sample needs at least {MIN_ROWS} rows")
    rng = random.Random(seed)

    customers_de: list[list[str]] = []
    for i in range(rows):
        customers_de.append(
            [
                str(i + 1),
                f"{rng.choice(FIRST)} {rng.choice(LAST)}",
                rng.choice(DE_CITIES),
                "DE",
                _postcode_de(rng),
                _vat(rng, "DE"),
                _steuer_id(rng),
            ]
        )
    customers_nl: list[list[str]] = []
    for i in range(rows):
        customers_nl.append(
            [
                str(i + 1),
                f"{rng.choice(FIRST)} {rng.choice(LAST)}",
                rng.choice(NL_CITIES),
                "NL",
                _postcode_nl(rng),
                _vat_nl(rng),
                _bsn(rng),
            ]
        )
    clients_fr: list[list[str]] = []
    for i in range(rows):
        clients_fr.append(
            [
                str(i + 1),
                f"{rng.choice(FIRST)} {rng.choice(LAST)}",
                rng.choice(FR_CITIES),
                "FR",
                _postcode_fr(rng),
                _vat(rng, "FR"),
            ]
        )
    companies: list[list[str]] = []
    for i in range(rows):
        country = rng.choice(VAT_COUNTRIES)
        companies.append(
            [
                str(i + 1),
                f"{rng.choice(LAST)} {country} Ltd",
                country,
                _vat(rng, country),
            ]
        )

    if not clean:
        customers_de[0][4] = "1234"  # four digits: no German postcode
        customers_de[1][4] = "00000"  # below 01001
        customers_de[0][5] = _break_last(customers_de[0][5], rng)  # wrong check digit
        customers_de[1][5] = "DE12345"  # too short
        customers_de[0][6] = _break_last(customers_de[0][6], rng)  # wrong check digit
        customers_nl[0][4] = "12345"  # five digits: no Dutch postcode
        customers_nl[0][5] = "NL12345678B01"  # eight digits: no Dutch VAT number
        customers_nl[0][6] = _break_last(customers_nl[0][6], rng)  # wrong check digit
        clients_fr[0][4] = "7500"  # four digits: no French postcode
        clients_fr[0][5] = _break_last(clients_fr[0][5], rng)  # wrong key or check digit
        companies[0][3] = _break_last(companies[0][3], rng)  # wrong check digit

    return [
        (
            "customers_de",
            ["id", "name", "city", "country", "postcode", "vat_id", "steuer_id"],
            customers_de,
        ),
        (
            "customers_nl",
            ["id", "name", "city", "country", "postcode", "vat_id", "bsn"],
            customers_nl,
        ),
        ("clients_fr", ["id", "name", "city", "pays", "code_postal", "tva_intra"], clients_fr),
        ("companies", ["id", "name", "country", "vat_id"], companies),
    ]


def write_european_sample(directory: Path, *, rows: int = 300, seed: int = 7, clean: bool = False) -> None:
    """Write the sample's CSV files into `directory` (created when missing)."""
    directory.mkdir(parents=True, exist_ok=True)
    for table in european_tables(rows=rows, seed=seed, clean=clean):
        _write(directory, table)
