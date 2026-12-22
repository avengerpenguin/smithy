from unittest.mock import DEFAULT, patch

import pytest

import seed_backlog


def test_get_github_client_uses_keychain_token() -> None:
    with (
        patch.multiple(
            seed_backlog, Github=DEFAULT, GithubIntegration=DEFAULT
        ) as clients,
        patch.object(
            seed_backlog.keyring, "get_password", return_value="test-token"
        ) as get_password,
        patch.object(seed_backlog.getpass, "getuser", return_value="test-user"),
        patch.object(seed_backlog.Auth, "Token") as token_auth,
    ):
        client = seed_backlog.get_github_client()

    get_password.assert_called_once_with("GITHUB_TOKEN", "test-user")
    token_auth.assert_called_once_with("test-token")
    clients["Github"].assert_called_once_with(auth=token_auth.return_value)
    assert client is clients["Github"].return_value


@pytest.mark.parametrize("token", [None, ""])
def test_get_github_client_fails_when_keychain_token_is_missing(
    token: str | None,
) -> None:
    with (
        patch.multiple(
            seed_backlog, Github=DEFAULT, GithubIntegration=DEFAULT
        ) as clients,
        patch.object(seed_backlog.keyring, "get_password", return_value=token),
        patch.object(seed_backlog.getpass, "getuser", return_value="test-user"),
        patch.object(seed_backlog.Auth, "Token") as token_auth,
        pytest.raises(SystemExit, match="security add-generic-password -a test-user"),
    ):
        seed_backlog.get_github_client()

    token_auth.assert_not_called()
    clients["Github"].assert_not_called()
