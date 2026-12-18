"""SAP rule pack helpers (spec 036, ADR-0014).

An asset "looks like SAP" when it has a `MANDT` column, or three columns named like SAP
fields (`MATNR`, `KUNNR`, `ERSDA`, ...). The `sap.*` checks are generated only on such
assets; everything else in Sahifa stays the generic catalogue. The helpers here are pure
functions on profiles and values, so the sample in `sap_sample.py` tests them without a
SAP system.
"""

from __future__ import annotations

from datetime import date

from .models import AssetProfile, ColumnProfile, LogicalType
from .semantics.codes import ISO_CURRENCY

#: SAP's "no date" in a DATS (`CHAR(8)`) field; `0` is the same value when an export
#: without quotes read the field as a whole number.
DATS_EMPTY = "00000000"

#: Column names that mark an asset as SAP data (three of them without a `MANDT` column).
SAP_FIELDS = frozenset(
    {
        "MANDT",
        "ERDAT",
        "ERNAM",
        "ERZET",
        "AEDAT",
        "AENAM",
        "ERSDA",
        "LAEDA",
        "MATNR",
        "MTART",
        "MEINS",
        "KUNNR",
        "LIFNR",
        "NAME1",
        "ORT01",
        "PSTLZ",
        "LAND1",
        "WAERS",
        "DMBTR",
        "WRBTR",
        "MENGE",
        "BUKRS",
        "WERKS",
        "VKORG",
        "VTWEG",
        "SPART",
        "BELNR",
        "GJAHR",
        "EBELN",
        "EBELP",
        "VBELN",
        "POSNR",
        "SAKNR",
        "HKONT",
        "KOSTL",
        "AUFNR",
        "BUTXT",
        "LOEKZ",
        "LOEVM",
        "KWERT",
        "NETWR",
        "NETPR",
        "BRTWR",
        "KWMENG",
    }
)

# A DATS column is found by its values; the name narrows it down when values are unclear.
DATS_NAME_HINTS = ("dat", "date", "datum", "ersda", "laeda")

#: Currency keys SAP keeps in `TCURC` although ISO 4217 no longer lists them.
SAP_LEGACY_CURRENCIES = frozenset(
    {
        "ATS",
        "BEF",
        "CYP",
        "DEM",
        "EEK",
        "ESP",
        "FIM",
        "FRF",
        "GRD",
        "HRK",
        "IEP",
        "ITL",
        "LTL",
        "LUF",
        "LVL",
        "MRO",
        "MTL",
        "NLG",
        "PTE",
        "ROL",
        "SIT",
        "SKK",
        "TRL",
    }
)
#: Every currency key the pack accepts without reading `TCURC`.
CURRENCIES = frozenset(ISO_CURRENCY) | SAP_LEGACY_CURRENCIES

#: Units of measure the pack accepts without reading `T006`: the codes SAP uses most.
SAP_UNITS = frozenset(
    {
        "ST",
        "PC",
        "KG",
        "G",
        "MG",
        "TO",
        "T",
        "M",
        "CM",
        "MM",
        "KM",
        "M2",
        "M3",
        "L",
        "ML",
        "HL",
        "H",
        "MIN",
        "S",
        "D",
        "W",
        "MON",
        "KWH",
        "MWH",
        "KW",
        "PAL",
        "KAR",
        "SET",
        "PAK",
        "BX",
        "EA",
    }
)

#: SAP key fields whose column name is followed to another asset.
SAP_KEY_FIELDS = frozenset(
    {
        "MATNR",
        "KUNNR",
        "LIFNR",
        "WERKS",
        "BUKRS",
        "EBELN",
        "VBELN",
        "SAKNR",
        "KOSTL",
        "AUFNR",
        "VKORG",
    }
)
#: Where a key column usually lives; only an asset of this name is taken when several fit.
SAP_KEY_PARENT: dict[str, str] = {
    "MATNR": "MARA",
    "KUNNR": "KNA1",
    "LIFNR": "LFA1",
    "WERKS": "T001W",
    "BUKRS": "T001",
    "EBELN": "EKKO",
    "VBELN": "VBAK",
    "SAKNR": "SKA1",
    "KOSTL": "CSKS",
    "AUFNR": "AUFK",
    "VKORG": "TVKO",
}

#: Deletion flags in SAP tables (`LOEKZ` = item, `LOEVM` = customer/vendor master record,
#: `LVORM` = material master record), any non-blank value marking a deletion or a block.
SAP_DELETION_FLAGS = frozenset({"LOEKZ", "LOEVM", "LVORM"})

CURRENCY_FIELDS = frozenset({"WAERS", "HWAER", "KWAER", "RWAER"})
AMOUNT_HINTS = (
    "AMT",
    "AMOUNT",
    "BETRAG",
    "BETR",
    "BTR",
    "WERT",
    "NETWR",
    "NETPR",
)
UNIT_FIELDS = frozenset({"MEINS", "MSEHI", "GEWEI", "VOLEH"})
QUANTITY_HINTS = ("MENGE", "QTY", "QUANTITY")


def looks_like_sap(asset: AssetProfile) -> bool:
    """Whether the asset's column names look like an SAP table (ADR-0014)."""
    names = {c.name.upper() for c in asset.columns}
    return "MANDT" in names or len(names & SAP_FIELDS) >= 3


def mandt_column(asset: AssetProfile) -> ColumnProfile | None:
    return next((c for c in asset.columns if c.name.upper() == "MANDT"), None)


def is_empty_dats(value: str, *, numeric: bool = True) -> bool:
    """SAP's "no date": `00000000`, or `0` when the field was read as a number (`numeric`).
    In a text column `0` is a value of its own and not an empty date."""
    return value == DATS_EMPTY or (numeric and value == "0")


def is_dats_value(value: str) -> bool:
    """A valid `YYYYMMDD` date (the value of a DATS field)."""
    if len(value) != 8 or not value.isascii() or not value.isdigit():
        return False
    try:
        date(int(value[:4]), int(value[4:6]), int(value[6:]))
    except ValueError:
        return False
    return True


def is_dats_column(col: ColumnProfile) -> bool:
    """A `CHAR(8)` date field: its values are `YYYYMMDD` dates, mostly, and `00000000`.
    An export without quotes may have been read as a whole number (`INTEGER`), which keeps
    the eight digits; a `00000000` in the column keeps it text, since the zeros matter.
    At least one top value must be a real date: a 0/1 flag column (`updated`, `validated`) or
    an all-zero counter holds no date, however its name reads, and `0` is an empty date only
    in a whole-number column."""
    if col.logical_type not in (LogicalType.TEXT, LogicalType.INTEGER) or col.non_null == 0:
        return False
    if not col.top:
        return False
    numeric = col.logical_type == LogicalType.INTEGER
    values = [(v.value, v.count) for v in col.top if v.value is not None and not v.masked]
    counts = sum(count for _, count in values)
    if counts == 0:
        return False
    if not any(is_dats_value(value) for value, _ in values):
        return False
    good = sum(
        count for value, count in values if is_dats_value(value) or is_empty_dats(value, numeric=numeric)
    )
    if good < 0.8 * counts:
        return False
    name = col.name.lower()
    return good == counts or any(h in name for h in DATS_NAME_HINTS)


def is_currency_key(name: str) -> bool:
    upper = name.upper()
    return upper in CURRENCY_FIELDS or upper.endswith("WAERS")


def is_amount_column(col: ColumnProfile) -> bool:
    if not col.logical_type.is_numeric:
        return False
    upper = col.name.upper()
    return any(h in upper for h in AMOUNT_HINTS)


def is_unit_key(name: str) -> bool:
    return name.upper() in UNIT_FIELDS


def is_quantity_column(col: ColumnProfile) -> bool:
    if not col.logical_type.is_numeric:
        return False
    upper = col.name.upper()
    return any(h in upper for h in QUANTITY_HINTS)


def reference_table(
    ctx_assets: dict[str, AssetProfile], name: str, columns: tuple[str, ...]
) -> tuple[AssetProfile, ColumnProfile] | None:
    """An SAP table of the scan (`TCURC`, `T006`) and its code column, when the source has it."""
    for asset in ctx_assets.values():
        if asset.error or asset.ref.name.upper() != name.upper():
            continue
        for col in asset.columns:
            if col.name.upper() in columns:
                return asset, col
    return None


def key_parent(
    asset: AssetProfile, name: str, assets: dict[str, AssetProfile]
) -> tuple[AssetProfile, ColumnProfile] | None:
    """The asset a key column with this name refers to: another asset of the scan that has the
    column and holds distinct values only (on the sample), with a `MANDT` column. The name map
    `SAP_KEY_PARENT` decides between several candidates; one candidate is taken as it is.
    A named parent is taken even when its keys repeat across clients (the normal case of an
    extract with more than one `MANDT`): the 90 % match still decides whether the guess holds."""
    upper = name.upper()
    if upper not in SAP_KEY_FIELDS:
        return None
    preferred = SAP_KEY_PARENT.get(upper)
    if preferred is not None and asset.ref.name.upper() == preferred:
        return None  # the master table itself: its key does not refer to its neighbours
    candidates: list[tuple[AssetProfile, ColumnProfile]] = []
    named: tuple[AssetProfile, ColumnProfile] | None = None
    for other in assets.values():
        if other is asset or other.error or mandt_column(other) is None:
            continue
        col = next((c for c in other.columns if c.name.upper() == upper), None)
        if col is None or col.non_null == 0:
            continue
        if col.distinct != col.non_null:
            if preferred is not None and other.ref.name.upper() == preferred:
                named = (other, col)
            continue
        candidates.append((other, col))
    for other, col in candidates:
        if preferred is not None and other.ref.name.upper() == preferred:
            return other, col
    if named is not None:
        return named
    return candidates[0] if len(candidates) == 1 else None
