"""Error tracking without the database (spec 052): redaction, paths, frames and fingerprints."""

from __future__ import annotations

from sahifa.services.errors import (
    describe,
    fingerprint,
    frames_of,
    location_of,
    normalise_path,
    redact,
)


def test_message_is_redacted() -> None:
    text = "call failed?token=abc123&key=zzz&other=kept password=hunter2 secret=s3cr3t"
    red = redact(text)
    for leaked in ("abc123", "zzz", "hunter2", "s3cr3t"):
        assert leaked not in red
    assert "other=kept" in red
    assert red.count("<redacted>") == 4
    # A percent-encoded parameter name is the same name (spec 046).
    assert redact("GET /api/badges/x.svg?%74oken=abc123") == "GET /api/badges/x.svg?%74oken=<redacted>"


def test_path_is_normalised() -> None:
    ident = "3f2c1a9e-2b44-4d7a-9a1e-2c3d4e5f6a7b"
    assert normalise_path(f"/api/scans/{ident}/report?token=abc#frag") == "/api/scans/{id}/report"
    assert normalise_path("/api/checks/deadbeef01/lock") == "/api/checks/{id}/lock"
    assert normalise_path("/api/errors") == "/api/errors"


def _captured(exc_type: type[BaseException] = ValueError) -> BaseException:
    try:
        raise exc_type("the disk said no")
    except BaseException as e:
        return e


def test_location_and_frames_name_the_app_frames() -> None:
    exc = _captured()
    frames = frames_of(exc)
    # Innermost first, file and line only: no source line text.
    assert frames and all(":" in f and "raise" not in f for f in frames)
    assert frames[0].startswith("test_errors_unit.py:")
    fields = describe(exc)
    assert fields["error_type"] == "ValueError"
    assert fields["message"] == "the disk said no"
    assert fields["location"] == "unknown"

    from sahifa.services import errors as module

    try:
        module.normalise_path(None)  # type: ignore[arg-type]
    except AttributeError as e:
        location = location_of(e)
        described = describe(e)
    assert location.startswith("services/errors.py:")
    assert described["error_type"] == "AttributeError"
    assert described["frames"].splitlines()[0].startswith("services/errors.py:")


def test_fingerprint_groups_one_cause() -> None:
    a = fingerprint("api", "ValueError", "services/scans.py:10", None)
    assert a == fingerprint("api", "ValueError", "services/scans.py:10", None)
    assert a != fingerprint("api", "ValueError", "services/scans.py:11", None)
    assert a != fingerprint("job", "ValueError", "services/scans.py:10", None)
    assert a != fingerprint("api", "ValueError", "services/scans.py:10", "reap")
    assert len(a) == 64
