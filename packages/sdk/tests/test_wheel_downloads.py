"""Downloading a wheel, against a fake package index: no test here reaches the network."""

import hashlib
import http.client
import io
import socket
import ssl
import urllib.error
from collections.abc import Sequence
from email.message import Message
from pathlib import Path

import pytest

from cliquet import wheels as wheels_module
from cliquet.wheels import Wheel, WheelError, Wheels, WheelUnavailable


def _flaky_index(
    monkeypatch: pytest.MonkeyPatch, failures: Sequence[Exception | bytes], content: bytes
) -> list[str]:
    """Make the index fail with each of `failures` in turn, an error or an answer cut short,
    then answer `content`, and give the list of the URLs asked for. Nothing reaches the
    network."""
    asked: list[str] = []

    def urlopen(url: str, timeout: float) -> io.BytesIO:
        asked.append(url)
        answer = failures[len(asked) - 1] if len(asked) <= len(failures) else content
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(answer)

    monkeypatch.setattr(wheels_module.urllib.request, "urlopen", urlopen)
    return asked


def _wheel_of(content: bytes) -> Wheel:
    sha256 = hashlib.sha256(content).hexdigest()
    url = f"{wheels_module.WHEEL_HOST}packages/x-1-py3-none-any.whl"
    return Wheel("x-1-py3-none-any.whl", url, sha256, len(content))


def test_a_download_the_index_dropped_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"a wheel"
    dropped = urllib.error.URLError(ssl.SSLEOFError(8, "UNEXPECTED_EOF_WHILE_READING"))
    asked = _flaky_index(monkeypatch, [dropped, http.client.IncompleteRead(b"a wh")], content)
    found = Wheels(tmp_path / "cache", retry_delays=(0, 0)).path(_wheel_of(content))
    assert found.read_bytes() == content
    assert len(asked) == 3
    assert [path.name for path in (tmp_path / "cache").rglob("*.part")] == []


def test_a_download_that_keeps_failing_says_so_after_its_tries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"a wheel"
    reset = urllib.error.URLError(ConnectionResetError("reset"))
    asked = _flaky_index(monkeypatch, [reset] * 3, content)
    wheels = Wheels(tmp_path / "cache", retry_delays=(0, 0))
    with pytest.raises(WheelUnavailable, match=r"can't be downloaded: .*reset"):
        wheels.path(_wheel_of(content))
    assert len(asked) == 3
    assert not any(path.is_file() for path in (tmp_path / "cache").rglob("*"))


def test_a_download_cut_short_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"a wheel"
    asked = _flaky_index(monkeypatch, [b"a wh"], content)
    found = Wheels(tmp_path / "cache", retry_delays=(0, 0)).path(_wheel_of(content))
    assert found.read_bytes() == content
    assert len(asked) == 2


def test_a_download_cut_short_each_time_says_so_rather_than_blame_the_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"a wheel"
    asked = _flaky_index(monkeypatch, [b"a wh"] * 3, content)
    with pytest.raises(WheelUnavailable, match=r"can't be downloaded: .* after 4 of 7 bytes"):
        Wheels(tmp_path / "cache", retry_delays=(0, 0)).path(_wheel_of(content))
    assert len(asked) == 3
    # A whole file with another content is still the wheel's own problem.
    _flaky_index(monkeypatch, [], b"a whale")
    with pytest.raises(WheelError, match="doesn't match its hash"):
        Wheels(tmp_path / "cache").path(_wheel_of(content))


def test_a_wheel_the_index_hasn_t_got_is_not_asked_for_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"a wheel"
    wheel = _wheel_of(content)
    missing = urllib.error.HTTPError(wheel.url, 404, "Not Found", Message(), None)
    asked = _flaky_index(monkeypatch, [missing], content)
    with pytest.raises(WheelUnavailable, match="404"):
        Wheels(tmp_path / "cache", retry_delays=(0, 0)).path(wheel)
    assert len(asked) == 1


def test_a_name_the_resolver_couldn_t_look_up_just_then_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"a wheel"
    busy = urllib.error.URLError(socket.gaierror(socket.EAI_AGAIN, "Temporary failure"))
    asked = _flaky_index(monkeypatch, [busy], content)
    found = Wheels(tmp_path / "cache", retry_delays=(0,)).path(_wheel_of(content))
    assert found.read_bytes() == content
    assert len(asked) == 2


def test_a_name_that_doesn_t_resolve_is_not_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unknown = urllib.error.URLError(socket.gaierror(socket.EAI_NONAME, "Name not known"))
    asked = _flaky_index(monkeypatch, [unknown], b"a wheel")
    with pytest.raises(WheelUnavailable, match="Name not known"):
        Wheels(tmp_path / "cache", retry_delays=(0, 0)).path(_wheel_of(b"a wheel"))
    assert len(asked) == 1


def test_an_answer_tried_again_is_closed_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"a wheel"
    wheel = _wheel_of(content)
    busy = urllib.error.HTTPError(wheel.url, 503, "Busy", Message(), io.BytesIO(b"busy"))
    _flaky_index(monkeypatch, [busy], content)
    Wheels(tmp_path / "cache", retry_delays=(0,)).path(wheel)
    assert busy.fp is None or busy.fp.closed


def test_a_wheel_dropped_from_the_cache_just_then_is_downloaded_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"a wheel"
    asked = _flaky_index(monkeypatch, [], content)
    wheels = Wheels(tmp_path / "cache")
    kept, mark_used = wheels.path(_wheel_of(content)), wheels_module.os.utime

    def dropped_first(path: Path) -> None:
        # As another thread does, which makes room for its own wheel.
        kept.unlink()
        mark_used(path)

    monkeypatch.setattr(wheels_module.os, "utime", dropped_first)
    assert wheels.path(_wheel_of(content)).read_bytes() == content
    assert len(asked) == 2


def test_a_wheel_the_cache_can_t_keep_is_said_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"a wheel"
    _flaky_index(monkeypatch, [], content)

    def full(source: object, target: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(wheels_module.os, "replace", full)
    with pytest.raises(WheelUnavailable, match=r"can't be kept: .*No space left"):
        Wheels(tmp_path / "cache").path(_wheel_of(content))
    assert not any(path.is_file() for path in (tmp_path / "cache").rglob("*"))
