from __future__ import annotations

import pytest

from xian_dex_automation.cli import is_loopback_host, main, validate_serve_host
from xian_dex_automation.service import ADMIN_TOKEN_ENV


@pytest.mark.parametrize("config_first", [True, False])
def test_validate_config_accepts_config_on_either_side_of_command(tmp_path, capsys, config_first):
    config = tmp_path / "custom.yaml"
    config.write_text("database_path: custom.sqlite\n", encoding="utf-8")
    option = ["--config", str(config)]
    command = ["validate-config"]

    main(option + command if config_first else command + option)

    assert f"db={tmp_path / 'custom.sqlite'}" in capsys.readouterr().out


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "[::1]"])
def test_loopback_host_detection(host: str) -> None:
    assert is_loopback_host(host)


@pytest.mark.parametrize("host", ["::1", "[::1]"])
def test_ipv6_loopback_serve_host_accepts_missing_admin_token(
    monkeypatch: pytest.MonkeyPatch,
    host: str,
) -> None:
    monkeypatch.delenv(ADMIN_TOKEN_ENV, raising=False)

    validate_serve_host(host)


def test_non_loopback_host_detection() -> None:
    assert not is_loopback_host("0.0.0.0")
    assert not is_loopback_host("192.168.1.10")


def test_non_loopback_serve_host_requires_admin_token(monkeypatch) -> None:
    monkeypatch.delenv(ADMIN_TOKEN_ENV, raising=False)

    with pytest.raises(ValueError, match=ADMIN_TOKEN_ENV):
        validate_serve_host("0.0.0.0")


def test_non_loopback_serve_host_accepts_admin_token(monkeypatch) -> None:
    monkeypatch.setenv(ADMIN_TOKEN_ENV, "test-token")

    validate_serve_host("0.0.0.0")


@pytest.mark.parametrize("command", ["validate-config", "run-worker", "serve"])
@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (None, "No such file"),
        ("rules: [", "expected"),
        ("- rules", "dictionary"),
        ("rules: null", "rules"),
        ("network: {rpc_url: ''}", "network.rpc_url"),
    ],
)
def test_an_unusable_config_file_is_named_without_a_traceback(
    tmp_path, capsys, command, text, reason
):
    config = tmp_path / "broken.yaml"
    if text is not None:
        config.write_text(text, encoding="utf-8")

    with pytest.raises(SystemExit) as stopped:
        main(["--config", str(config), command])

    assert stopped.value.code == 2
    message = capsys.readouterr().err
    assert str(config) in message
    assert reason in message
