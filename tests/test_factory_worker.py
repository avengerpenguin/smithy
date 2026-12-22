from unittest.mock import DEFAULT, patch

import pytest

import factory_worker


def _set_secret_files(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    app_id: str,
    installation_id: str,
    private_key: str,
) -> None:
    secrets = {
        "GITHUB_APP_ID_FILE": ("github_app_id", app_id),
        "GITHUB_INSTALLATION_ID_FILE": ("github_installation_id", installation_id),
        "GITHUB_PRIVATE_KEY_FILE": ("github_private_key", private_key),
    }
    for variable, (filename, value) in secrets.items():
        path = tmp_path / filename
        path.write_text(value, encoding="utf-8")
        monkeypatch.setenv(variable, str(path))


def test_load_github_app_credentials_reads_configured_files(
    monkeypatch, tmp_path
) -> None:
    private_key = "-----BEGIN PRIVATE KEY-----\nsecret\n-----END PRIVATE KEY-----\n"
    _set_secret_files(monkeypatch, tmp_path, "123\n", "456\n", private_key)

    assert factory_worker.load_github_app_credentials() == (
        123,
        456,
        private_key.rstrip(),
    )


def test_load_github_app_credentials_uses_default_secret_paths(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.delenv("GITHUB_APP_ID_FILE", raising=False)
    monkeypatch.delenv("GITHUB_INSTALLATION_ID_FILE", raising=False)
    monkeypatch.delenv("GITHUB_PRIVATE_KEY_FILE", raising=False)
    for name, value in {
        "github_app_id": "123",
        "github_installation_id": "456",
        "github_private_key": "private-key",
    }.items():
        path = tmp_path / name
        path.write_text(value, encoding="utf-8")

    with patch.object(factory_worker, "SECRET_DIR", tmp_path):
        assert factory_worker.load_github_app_credentials() == (123, 456, "private-key")


@pytest.mark.parametrize("value", [None, "", "   "])
def test_load_github_app_credentials_rejects_empty_secret(
    monkeypatch, tmp_path, value
) -> None:
    _set_secret_files(monkeypatch, tmp_path, "123", "456", "private-key")
    private_key_path = tmp_path / "github_private_key"
    if value is None:
        private_key_path.unlink()
    else:
        private_key_path.write_text(value, encoding="utf-8")

    with pytest.raises(SystemExit, match="GITHUB_PRIVATE_KEY"):
        factory_worker.load_github_app_credentials()


@pytest.mark.parametrize(
    ("variable", "secret_name", "value"),
    [
        ("GITHUB_APP_ID_FILE", "GITHUB_APP_ID", "not-an-id"),
        ("GITHUB_INSTALLATION_ID_FILE", "GITHUB_INSTALLATION_ID", "12x"),
    ],
)
def test_load_github_app_credentials_rejects_invalid_ids(
    monkeypatch, tmp_path, variable, secret_name, value
) -> None:
    _set_secret_files(monkeypatch, tmp_path, "123", "456", "private-key")
    path = tmp_path / variable.removesuffix("_FILE").lower()
    path.write_text(value, encoding="utf-8")

    with pytest.raises(SystemExit, match=secret_name):
        factory_worker.load_github_app_credentials()


def test_load_github_app_credentials_does_not_echo_secret_on_read_error(
    monkeypatch, tmp_path
) -> None:
    _set_secret_files(monkeypatch, tmp_path, "123", "456", "private-key")
    secret_path = tmp_path / "github_private_key"
    secret_path.unlink()
    secret_path.mkdir()

    with pytest.raises(SystemExit, match="GITHUB_PRIVATE_KEY") as error:
        factory_worker.load_github_app_credentials()

    assert "private-key" not in str(error.value)


def test_get_github_client_authenticates_with_docker_secrets(
    monkeypatch, tmp_path
) -> None:
    private_key = "-----BEGIN PRIVATE KEY-----\nsecret\n-----END PRIVATE KEY-----"
    _set_secret_files(monkeypatch, tmp_path, "123", "456", private_key)
    with (
        patch.multiple(
            factory_worker, Github=DEFAULT, GithubIntegration=DEFAULT
        ) as clients,
        patch.object(factory_worker.Auth, "AppAuth") as app_auth,
    ):
        gh, token = factory_worker.get_github_client()

    app_auth.assert_called_once_with(123, private_key)
    clients["GithubIntegration"].assert_called_once_with(auth=app_auth.return_value)
    integration = clients["GithubIntegration"].return_value
    integration.get_github_for_installation.assert_called_once_with(456)
    integration.get_access_token.assert_called_once_with(456)
    assert gh is integration.get_github_for_installation.return_value
    assert token == integration.get_access_token.return_value.token
