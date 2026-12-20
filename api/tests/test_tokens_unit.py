"""API tokens and score badges without a database (spec 046): minting, hashing, the bearer
header, the badge's text, colour and SVG."""

from __future__ import annotations

import hashlib
import logging
import math

import pytest
from pydantic import ValidationError

from sahifa.logging import TokenQueryFilter, redact_access_tokens
from sahifa.schemas import ApiTokenIn
from sahifa.services.tokens import (
    PREFIX,
    SHOWN_PREFIX,
    badge_colour,
    badge_svg,
    badge_text,
    hash_token,
    new_api_token,
    token_of,
)


def test_new_api_token_has_the_prefix_and_is_unique() -> None:
    token, shown = new_api_token()
    assert token.startswith(PREFIX)
    assert len(token) == len(PREFIX) + 43
    assert shown == token[:SHOWN_PREFIX] == token[:12]
    assert PREFIX not in shown.replace(PREFIX, "", 1)  # only the leading prefix occurrence
    other, other_shown = new_api_token()
    assert token != other and shown != other_shown


def test_hash_token_is_the_sha256_digest() -> None:
    token, _ = new_api_token()
    assert hash_token(token) == hashlib.sha256(token.encode()).digest()
    assert len(hash_token(token)) == 32
    assert hash_token(token) != token.encode()


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("Bearer abc123", "abc123"),
        ("bearer abc123", "abc123"),
        ("BEARER abc123", "abc123"),
        ("Bearer   abc123  ", "abc123"),
        ("Basic abc123", None),
        ("Bearer", None),
        ("Bearer   ", None),
        ("", None),
        (None, None),
    ],
)
def test_token_of_reads_a_bearer_header(header: str | None, expected: str | None) -> None:
    assert token_of(header) == expected


def test_badge_text_formats_the_score_and_the_empty_cases() -> None:
    assert badge_text(87.46, scanned=True) == "87.5"
    assert badge_text(80.0, scanned=True) == "80.0"
    assert badge_text(0.0, scanned=True) == "0.0"
    assert badge_text(None, scanned=True) == "no score"
    assert badge_text(87.0, scanned=False) == "no scan"
    assert badge_text(None, scanned=False) == "no scan"
    assert badge_text(math.nan, scanned=True) == "no score"


def test_badge_colour_follows_the_thresholds() -> None:
    assert badge_colour(100.0) == "#1a7f37"
    assert badge_colour(80.0) == "#1a7f37"
    assert badge_colour(79.9) == "#bf8700"
    assert badge_colour(60.0) == "#bf8700"
    assert badge_colour(59.9) == "#cf222e"
    assert badge_colour(0.0) == "#cf222e"
    assert badge_colour(None) == "#6e7781"
    assert badge_colour(math.nan) == "#6e7781"


def test_badge_svg_carries_the_value_and_its_colour() -> None:
    svg = badge_svg("87.5", badge_colour(87.5))
    assert svg.startswith("<svg ")
    assert 'xmlns="http://www.w3.org/2000/svg"' in svg
    assert 'width="130"' in svg and 'height="20"' in svg
    assert ">sahifa<" in svg and ">87.5<" in svg
    assert "#1a7f37" in svg and "#bf8700" not in svg
    assert "<title>" in svg and "87.5" in svg


def test_badge_svg_escapes_its_text() -> None:
    svg = badge_svg("<script>&", "#6e7781")
    assert "<script>" not in svg
    assert "&lt;script&gt;&amp;" in svg


def test_access_log_filter_redacts_the_token_in_the_query() -> None:
    """The badge's token travels in the query; uvicorn's access line must not keep it."""
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        "%s - %s",
        ("1.2.3.4:5", "GET", "/api/badges/x.svg?token=sfh_secret&a=1", "1.1", 200),
        None,
    )
    assert TokenQueryFilter().filter(record)
    assert record.args == (
        "1.2.3.4:5",
        "GET",
        "/api/badges/x.svg?token=<redacted>&a=1",
        "1.1",
        200,
    )


def test_access_log_filter_leaves_other_lines_alone() -> None:
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        "%s - %s",
        ("1.2.3.4:5", "GET", "/api/scans?limit=5", "1.1", 200),
        None,
    )
    assert TokenQueryFilter().filter(record)
    assert isinstance(record.args, tuple)
    assert record.args[2] == "/api/scans?limit=5"


def test_access_log_filter_redacts_a_percent_encoded_token_name() -> None:
    """FastAPI reads `?%74oken=…` as `token`; the access line must redact it as well."""
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        "%s - %s",
        ("1.2.3.4:5", "GET", "/api/badges/x.svg?%74oken=sfh_secret&a=1", "1.1", 200),
        None,
    )
    assert TokenQueryFilter().filter(record)
    assert isinstance(record.args, tuple)
    assert record.args[2] == "/api/badges/x.svg?%74oken=<redacted>&a=1"


def test_redact_access_tokens_installs_the_filter_once() -> None:
    access = logging.getLogger("uvicorn.access")
    redact_access_tokens()
    redact_access_tokens()
    installed = [f for f in access.filters if isinstance(f, TokenQueryFilter)]
    assert len(installed) == 1


def test_api_token_in_trims_the_name_before_it_validates() -> None:
    assert ApiTokenIn(name="  CI job  ").name == "CI job"
    assert ApiTokenIn(name=" " + "x" * 100 + " ").name == "x" * 100
    with pytest.raises(ValidationError):
        ApiTokenIn(name="   ")
    with pytest.raises(ValidationError):
        ApiTokenIn(name="x" * 101)
