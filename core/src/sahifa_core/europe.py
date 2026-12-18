"""The European rule pack's helpers (spec 037, ADR-0019).

The pack checks three kinds of value that are common in European data and whose shape or check
digit an ordinary pattern cannot judge: postcodes of a known country, VAT identification numbers
per country (format and, where the country's number has one, its check digit) and three national
identification numbers whose check digit is published (Germany's Steuer-ID, the Netherlands' BSN
and Belgium's national number). Everything here is a pure function on one value or a profile, so
the sample in `europe_sample.py` tests it without real data.

No lookup against VIES or any other registry happens: a check digit finds a typo, it does not
say whether a number is registered.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from . import semantics
from .models import AssetProfile, ColumnProfile, LogicalType

#: A column of values that belong together belongs to one country; a check is kept only when at
#: least this share of its non-blank values is valid (the check is dropped otherwise, as a weak
#: guess is for an inferred foreign key).
KEEP_SHARE = 0.8

_STRIP = re.compile(r"[\s.\-/]")
_POSTCODE_STRIP = re.compile(r"[\s\-]")


def _digits(s: str) -> bool:
    return s.isascii() and s.isdigit()


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _iso7064_mod11_10(digits: str) -> int:
    """The check digit of ISO 7064 MOD 11,10 (German VAT ID and Steuer-ID)."""
    product = 10
    for ch in digits:
        total = (int(ch) + product) % 10
        if total == 0:
            total = 10
        product = (2 * total) % 11
    check = 11 - product
    return 0 if check == 10 else check


# --- VAT identification numbers --------------------------------------------------------------

# Each function takes the part after the two-letter country prefix, cleaned of separators and
# upper-cased. A country whose number has no check digit the pack trusts is not listed: its
# format alone is `sah.semantic_format`'s job (`eu_vat`, check 5).


def _vat_at(d: str) -> bool:
    if len(d) != 9 or d[0] != "U" or not _digits(d[1:]):
        return False
    total = 0
    for i, ch in enumerate(d[1:8]):
        n = int(ch) * (1 if i % 2 == 0 else 2)
        total += n if n < 10 else n - 9
    return (96 - total) % 10 == int(d[8])


def _vat_be(d: str) -> bool:
    if len(d) != 10 or not _digits(d) or d[0] not in "01" or int(d) == 0:
        return False
    return (int(d[:8]) + int(d[8:])) % 97 == 0


def _vat_de(d: str) -> bool:
    return len(d) == 9 and _digits(d) and d[0] != "0" and _iso7064_mod11_10(d[:8]) == int(d[8])


def _vat_dk(d: str) -> bool:
    if len(d) != 8 or not _digits(d) or d[0] == "0":
        return False
    weights = (2, 7, 6, 5, 4, 3, 2, 1)
    return sum(int(ch) * w for ch, w in zip(d, weights, strict=True)) % 11 == 0


_ES_LETTERS = "TRWAGMYFPDXBNJZSQVHLCKE"


def _vat_es(d: str) -> bool:
    if len(d) != 9 or not d.isascii():
        return False
    upper = d.upper()
    if _digits(upper[:8]) and upper[8] in _ES_LETTERS:
        return _ES_LETTERS[int(upper[:8]) % 23] == upper[8]
    if upper[0] in "XYZ" and _digits(upper[1:8]) and upper[8] in _ES_LETTERS:
        n = int({"X": "0", "Y": "1", "Z": "2"}[upper[0]] + upper[1:8])
        return _ES_LETTERS[n % 23] == upper[8]
    if upper[0] in "KLM" and _digits(upper[1:8]) and upper[8] in _ES_LETTERS:
        return _ES_LETTERS[int(upper[1:8]) % 23] == upper[8]
    if upper[0] in "ABCDEFGHJNPQRSUVW" and _digits(upper[1:8]):
        for c in range(10):
            if _luhn(upper[1:8] + str(c)):
                return upper[8] in (str(c), "JABCDEFGHI"[c])
        return False
    return False


def _vat_fi(d: str) -> bool:
    if len(d) != 8 or not _digits(d):
        return False
    weights = (7, 9, 10, 5, 8, 4, 2)
    r = sum(int(ch) * w for ch, w in zip(d[:7], weights, strict=True)) % 11
    if r == 1:
        return False
    return (0 if r == 0 else 11 - r) == int(d[7])


_FR_ALPHABET = "0123456789ABCDEFGHJKLMNPQRSTUVWXYZ"


def _vat_fr(d: str) -> bool:
    key, rest = d[:2], d[2:]
    if len(d) != 11 or not _digits(rest) or any(ch not in _FR_ALPHABET for ch in key):
        return False
    if rest[:3] != "000" and not _luhn(rest):
        return False
    if _digits(key):
        return int(key) == int(rest + "12") % 97
    if _digits(key[0]):
        check = _FR_ALPHABET.index(key[0]) * 24 + _FR_ALPHABET.index(key[1]) - 10
    else:
        check = _FR_ALPHABET.index(key[0]) * 34 + _FR_ALPHABET.index(key[1]) - 100
    return (int(rest) + 1 + check // 11) % 11 == check % 11


def _vat_it(d: str) -> bool:
    if len(d) != 11 or not _digits(d) or d[:7] == "0000000":
        return False
    province = d[7:10]
    if not ("001" <= province <= "100" or province in ("120", "121", "888", "999")):
        return False
    return _luhn(d)


def _vat_lu(d: str) -> bool:
    return len(d) == 8 and _digits(d) and int(d[:6]) % 89 == int(d[6:])


def _vat_pl(d: str) -> bool:
    if len(d) != 10 or not _digits(d):
        return False
    weights = (6, 5, 7, 2, 3, 4, 5, 6, 7)
    return sum(int(ch) * w for ch, w in zip(d[:9], weights, strict=True)) % 11 == int(d[9])


def _vat_pt(d: str) -> bool:
    if len(d) != 9 or not _digits(d) or d[0] == "0":
        return False
    total = sum(int(ch) * w for ch, w in zip(d[:8], range(9, 1, -1), strict=True))
    check = 11 - total % 11
    return (0 if check >= 10 else check) == int(d[8])


def _vat_se(d: str) -> bool:
    return len(d) == 12 and _digits(d) and d[10:] == "01" and _luhn(d[:10])


#: Countries whose VAT number has a check digit the pack verifies (after the country prefix).
VAT_CHECK: dict[str, Callable[[str], bool]] = {
    "AT": _vat_at,
    "BE": _vat_be,
    "DE": _vat_de,
    "DK": _vat_dk,
    "ES": _vat_es,
    "FI": _vat_fi,
    "FR": _vat_fr,
    "IT": _vat_it,
    "LU": _vat_lu,
    "PL": _vat_pl,
    "PT": _vat_pt,
    "SE": _vat_se,
}

#: Column names (split into words) that name a VAT column. Substring matching would read
#: "derivative" as a VAT column, so words are compared whole or by prefix.
_VAT_WORDS = frozenset(
    {
        "vat",
        "vatid",
        "vatnumber",
        "vatno",
        "vatnr",
        "ust",
        "ustid",
        "ustidnr",
        "ustnr",
        "mwst",
        "tva",
        "tvaintra",
        "tvanummer",
        "btw",
        "btwnummer",
        "moms",
        "momsnr",
        "alv",
        "iva",
        "nif",
        "nip",
        "pvm",
        "partitaiva",
        "codiceiva",
        "numtva",
    }
)
_VAT_PREFIXES = ("vat", "ust", "tva", "btw", "moms", "partita")


def _words(name: str) -> list[str]:
    return [w for w in re.split(r"[^a-z0-9]+", name.lower()) if w]


def is_vat_column(col: ColumnProfile) -> bool:
    """A column that holds VAT identification numbers: by its inferred type or its name."""
    if col.logical_type != LogicalType.TEXT:
        return False
    if col.semantic_type == "eu_vat":
        return True
    return any(w in _VAT_WORDS or w.startswith(_VAT_PREFIXES) for w in _words(col.name))


def vat_ok(value: str) -> bool:
    """Whether `value` is a VAT number of a known country, with a valid check digit when the
    country's number has one. The format alone is required for countries without one."""
    s = _STRIP.sub("", value).upper()
    if len(s) < 5:
        return False
    prefix, rest = s[:2], s[2:]
    pattern = semantics.EU_VAT.get(prefix)
    if pattern is None or not pattern.match(rest):
        return False
    check = VAT_CHECK.get(prefix)
    return check(rest) if check is not None else True


# --- postcodes -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Postcode:
    label: str
    ok: Callable[[str], bool]


def _four(s: str, lo: int, hi: int) -> bool:
    return _digits(s) and len(s) == 4 and lo <= int(s) <= hi


def _five(s: str, lo: int, hi: int) -> bool:
    return _digits(s) and len(s) == 5 and lo <= int(s) <= hi


def _postcode_fr(s: str) -> bool:
    if s[:2] in ("2A", "2B"):
        return len(s) == 5 and _digits(s[2:])
    # 01000–95999 metropolitan, 97100–98899 the overseas departments and collectivities and
    # Monaco's 98000: every assigned French postcode is a five-digit number from 01000 on.
    return _five(s, 1000, 99999)


def _postcode_nl(s: str) -> bool:
    return bool(re.fullmatch(r"[1-9][0-9]{3}[A-Z]{2}", s))


def _postcode_pt(s: str) -> bool:
    return bool(re.fullmatch(r"[1-9][0-9]{6}", s))


#: European postcodes the pack knows, after spaces and dashes are removed and the value is
#: upper-cased. Ranges are those of the national postal operator, as far as the pack states them.
POSTCODES: dict[str, Postcode] = {
    "AT": Postcode("Austrian postcode (4 digits, 1010–9999)", lambda s: _four(s, 1010, 9999)),
    "BE": Postcode("Belgian postcode (4 digits, 1000–9999)", lambda s: _four(s, 1000, 9999)),
    "CH": Postcode("Swiss postcode (4 digits, 1000–9699)", lambda s: _four(s, 1000, 9699)),
    "CZ": Postcode("Czech postcode (5 digits, 100 00–99 999)", lambda s: _five(s, 10000, 99999)),
    "DE": Postcode("German postcode (5 digits, 01001–99998)", lambda s: _five(s, 1001, 99998)),
    "DK": Postcode("Danish postcode (4 digits, 1000–9999)", lambda s: _four(s, 1000, 9999)),
    "ES": Postcode("Spanish postcode (5 digits, 01000–52999)", lambda s: _five(s, 1000, 52999)),
    "FI": Postcode("Finnish postcode (5 digits, 00100–99999)", lambda s: _five(s, 100, 99999)),
    "FR": Postcode("French postcode (5 digits, or 2A/2B and 3 digits)", _postcode_fr),
    "IT": Postcode("Italian postcode (5 digits, 00010–98168)", lambda s: _five(s, 10, 98168)),
    "LU": Postcode("Luxembourg postcode (4 digits, 1000–9999)", lambda s: _four(s, 1000, 9999)),
    "NL": Postcode("Dutch postcode (4 digits and 2 letters)", _postcode_nl),
    "NO": Postcode("Norwegian postcode (4 digits, 0001–9999)", lambda s: _four(s, 1, 9999)),
    "PL": Postcode("Polish postcode (5 digits, 00001–99999)", lambda s: _five(s, 1, 99999)),
    "PT": Postcode("Portuguese postcode (4 digits and 3 digits)", _postcode_pt),
    "SE": Postcode("Swedish postcode (5 digits, 10000–99999)", lambda s: _five(s, 10000, 99999)),
}

#: Column names that name a postcode column, also without a country in the name.
_POSTCODE_WORDS = frozenset(
    {
        "plz",
        "postcode",
        "postleitzahl",
        "zip",
        "postal",
        "cp",
        "cap",
        "psc",
        "postnummer",
        "postinumero",
        "irszam",
        "postalcode",
    }
)
_POSTCODE_PREFIXES = ("postcode", "postleitzahl", "postal", "code_postal", "codigo_postal")

#: A name that names one country's postcode and no other's.
_POSTCODE_NAMES: dict[str, str] = {
    "plz": "DE",
    "postleitzahl": "DE",
    "code_postal": "FR",
    "code_postal_fr": "FR",
    "codice_postale": "IT",
    "cap": "IT",
    "psc": "CZ",
    "postinumero": "FI",
    "codigo_postal": "ES",
    "kod_pocztowy": "PL",
}

_COUNTRY_WORDS = frozenset({"country", "land", "nation", "ctry", "pays", "paese", "landcode"})


def is_postcode_column(col: ColumnProfile) -> bool:
    """A column that may hold postcodes: a text or whole-number column whose name or inferred
    type says postcode. A number read as an integer is checked with its digits as stored."""
    if col.logical_type not in (LogicalType.TEXT, LogicalType.INTEGER):
        return False
    if col.semantic_type == "postcode_de":
        return True
    words = _words(col.name)
    if any(w in _POSTCODE_WORDS or w.startswith(_POSTCODE_PREFIXES) for w in words):
        return True
    return col.name.lower() in _POSTCODE_NAMES


def postcode_ok(country: str, value: str) -> bool:
    fmt = POSTCODES.get(country)
    return fmt is not None and fmt.ok(_POSTCODE_STRIP.sub("", value).upper())


def looks_like_postcode(value: str) -> bool:
    """Whether `value` has the shape of a postcode of any country the pack knows — not
    necessarily the column's own: a `plz` column of Dutch postcodes is a column of postcodes
    that fail the German rule."""
    s = _POSTCODE_STRIP.sub("", value).upper()
    return any(fmt.ok(s) for fmt in POSTCODES.values())


def postcode_column_holds_postcodes(col: ColumnProfile) -> bool:
    """Whether at least four in five of the column's seen values look like a postcode of some
    known country (counted by frequency). A name alone is not evidence that a column holds
    postcodes: `cap` with "Large" and `postal_address` with full addresses get no check. A
    column with no seen values keeps the check the name asks for."""
    seen = [(v.value or "", v.count) for v in col.top if not v.masked and (v.value or "").strip()]
    total = sum(c for _v, c in seen)
    if total == 0:
        return True
    return sum(c for v, c in seen if looks_like_postcode(v)) / total >= KEEP_SHARE


def country_column(asset: AssetProfile) -> ColumnProfile | None:
    for col in asset.columns:
        if col.semantic_type == "iso_country":
            return col
        if any(w in _COUNTRY_WORDS for w in _words(col.name)) and col.logical_type == LogicalType.TEXT:
            return col
    return None


def _country_of(asset: AssetProfile) -> str | None:
    """The one country of the asset's country column, when its values name a single one."""
    col = country_column(asset)
    if col is None or not col.top:
        return None
    values = {
        (v.value or "").strip().upper()
        for v in col.top
        if v.value is not None and not v.masked and (v.value or "").strip()
    }
    if len(values) == 1:
        country = next(iter(values))
        if country in POSTCODES:
            return country
    return None


def postcode_country(col: ColumnProfile, asset: AssetProfile) -> str | None:
    """The country whose postcode format applies to this column, or None when the country is
    not named: a postcode's digits alone do not say which country's format they follow. A name
    that names a country (`code_postal`, `postcode_de`, or a country code as the name's last
    word: `postcode_pl`, `plz_at`) comes before the asset's country column, which comes
    before the inferred type, which may be `postcode_de` for any five-digit postcode column
    (`sah.semantic_format`'s guess)."""
    lowered = col.name.lower()
    words = _words(col.name)
    if lowered in _POSTCODE_NAMES:
        return _POSTCODE_NAMES[lowered]
    for name, country in _POSTCODE_NAMES.items():
        if "_" in name and name in lowered:
            return country
    # Only the last word: `at`, `de`, `it`, `no` are ordinary words inside a name
    # (`zip_at_checkout`, `no_postcode`), a country code after the postcode word is one.
    if words and len(words[-1]) == 2 and words[-1].upper() in POSTCODES:
        return words[-1].upper()
    asset_country: str | None = _country_of(asset)
    if asset_country is not None:
        return asset_country
    if col.semantic_type == "postcode_de":
        return "DE"
    return None


# --- national identification numbers ---------------------------------------------------------

# Three numbers whose check digit is published and stable. Others (France's NIR, Austria's
# SVNr, ...) are not checked until the owner decides on their lawful basis (ADR-0019).


def _id_de_steuer_id(d: str) -> bool:
    if len(d) != 11 or not _digits(d) or d[0] == "0":
        return False
    counts: dict[str, int] = {}
    for ch in d[:10]:
        counts[ch] = counts.get(ch, 0) + 1
    repeated = [c for c in counts.values() if c > 1]
    if len(repeated) != 1 or repeated[0] not in (2, 3):
        return False
    return _iso7064_mod11_10(d[:10]) == int(d[10])


def _id_nl_bsn(d: str) -> bool:
    if len(d) != 9 or not _digits(d) or int(d) == 0:
        return False
    return (sum((9 - i) * int(ch) for i, ch in enumerate(d[:8])) - int(d[8])) % 11 == 0


def _id_be_national_number(d: str) -> bool:
    if len(d) != 11 or not _digits(d) or int(d) == 0:
        return False
    month = int(d[2:4])
    # 0-12 a National Register number; 21-32 and 41-52 BIS numbers (month + 20 or + 40).
    if not (month <= 12 or 21 <= month <= 32 or 41 <= month <= 52):
        return False
    if 97 - int(d[:9]) % 97 == int(d[9:]):
        return True
    # Numbers of people born from 2000 on are checked with a leading 2.
    year = int(d[:2]) + 2000
    return year <= _this_year() and 97 - int("2" + d[:9]) % 97 == int(d[9:])


def _this_year() -> int:
    return date.today().year


@dataclass(frozen=True)
class NationalId:
    country: str
    label: str
    ok: Callable[[str], bool]


NATIONAL_IDS: dict[str, NationalId] = {
    "de_steuer_id": NationalId("DE", "German tax ID (Steuer-ID)", _id_de_steuer_id),
    "nl_bsn": NationalId("NL", "Dutch citizen service number (BSN)", _id_nl_bsn),
    "be_national_number": NationalId("BE", "Belgian national number", _id_be_national_number),
}

#: Names of a national ID column, with underscores removed, so `steuer_id` and `steuerid` match.
_NATIONAL_ID_NAMES: dict[str, tuple[str, ...]] = {
    "de_steuer_id": (
        "steuerid",
        "steueridentifikationsnummer",
        "steuerlicheidentifikationsnummer",
        "idnr",
    ),
    "nl_bsn": ("bsn", "burgerservicenummer"),
    "be_national_number": (
        "rijksregisternummer",
        "nationaalnummer",
        "registrenational",
        "niss",
        "insz",
    ),
}


def national_id_kind(col: ColumnProfile) -> str | None:
    """Which national ID a column holds, by its name; None when the name says nothing. A
    number read as an integer is checked with the digits as stored: an identifier whose
    leading zero was lost fails, as it would in any join on the value."""
    if col.logical_type not in (LogicalType.TEXT, LogicalType.INTEGER):
        return None
    flat = "".join(_words(col.name))
    for kind, hints in _NATIONAL_ID_NAMES.items():
        if any(hint in flat for hint in hints):
            return kind
    return None


def national_id_ok(kind: str, value: str) -> bool:
    entry = NATIONAL_IDS.get(kind)
    return entry is not None and entry.ok(_STRIP.sub("", value))
