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


def test_quoted_secret_values_are_redacted() -> None:
    text = """connect failed password="hunter2" token='abc123' secret="unclosed phrase other=kept"""
    red = redact(text)
    for leaked in ("hunter2", "abc123", "unclosed phrase"):
        assert leaked not in red
    assert red.count("<redacted>") == 3
    assert red == "connect failed password=<redacted> token=<redacted> secret=<redacted>"


def test_bracket_parameter_names_are_redacted() -> None:
    assert redact("POST /api/x?api[token]=abc123&page=1") == "POST /api/x?api[token]=<redacted>&page=1"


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


def _deep(depth: int) -> None:
    if depth == 0:
        raise ValueError("deep")
    _deep(depth - 1)


def test_frames_keep_the_innermost_twenty() -> None:
    raise_line = _deep.__code__.co_firstlineno + 2
    call_line = raise_line + 1
    try:
        _deep(30)
    except ValueError as e:
        frames = frames_of(e)
    assert len(frames) == 20
    # Innermost first: the raise site is kept, the outermost recursion frames are dropped.
    assert frames[0].endswith(f":{raise_line}")
    assert frames[-1].endswith(f":{call_line}")


def test_fingerprint_groups_one_cause() -> None:
    a = fingerprint("api", "ValueError", "services/scans.py:10", None)
    assert a == fingerprint("api", "ValueError", "services/scans.py:10", None)
    assert a != fingerprint("api", "ValueError", "services/scans.py:11", None)
    assert a != fingerprint("job", "ValueError", "services/scans.py:10", None)
    assert a != fingerprint("api", "ValueError", "services/scans.py:10", "reap")
    assert a != fingerprint("api", "ValueError", "core/checks/rules.py:5", None)
    assert len(a) == 64


def _core_raise() -> BaseException:
    """An exception raised by a frame whose file is the core package (as an installed core is)."""
    source = "def fail():\n    raise ValueError('core said no')\n"
    code = compile(source, "/srv/sahifa/core/src/sahifa_core/checks/rules.py", "exec")
    space: dict[str, object] = {"__name__": "sahifa_core.checks.rules"}
    exec(code, space)
    try:
        fail = space["fail"]
        assert callable(fail)
        fail()
    except ValueError as e:
        return e
    raise AssertionError("unreachable")


def test_core_frames_are_named_like_the_api_frames() -> None:
    exc = _core_raise()
    fields = describe(exc)
    assert fields["location"] == "core/checks/rules.py:2"
    assert fields["frames"].splitlines()[0] == "core/checks/rules.py:2"
    assert frames_of(exc)[0].startswith("core/checks/rules.py:")


def _library_raise(path: str, module: str) -> BaseException:
    source = "def fail():\n    raise ValueError('the library said no')\n"
    code = compile(source, path, "exec")
    space: dict[str, object] = {"__name__": module}
    exec(code, space)
    try:
        fail = space["fail"]
        assert callable(fail)
        fail()
    except ValueError as e:
        return e
    raise AssertionError("unreachable")


def test_library_frames_in_a_checkout_named_sahifa_are_not_app_code() -> None:
    """A checkout directory called `sahifa` (with a virtualenv under it) must not make a
    library frame Sahifa code: the module name decides, not the path."""
    path = "/home/dev/sahifa/api/.venv/lib/python3.12/site-packages/httpx/_client.py"
    exc = _library_raise(path, "httpx._client")
    assert location_of(exc) == "unknown"
    assert frames_of(exc)[0].startswith("_client.py:")
    assert describe(exc)["location"] == "unknown"


def test_quoted_values_in_a_message_are_redacted() -> None:
    """Driver errors quote a bad value back; `KeyError` is its key's repr. Neither is stored."""
    driver = Exception('invalid input syntax for type uuid: "0f8d6a1e-not-a-uuid"')
    fields = describe(driver)
    assert "0f8d6a1e" not in fields["message"]
    assert fields["message"] == "invalid input syntax for type uuid: <redacted>"
    quoted = describe(KeyError("a scanned serial number"))
    assert quoted["message"] == "KeyError"
    plain = describe(RuntimeError("the disk said no"))
    assert plain["message"] == "the disk said no"
