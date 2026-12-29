from __future__ import annotations

import pytest

from pipx.redact import has_rejected_url_credentials, has_url_credentials, redact_url_credentials


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(
            "pip --index-url https://alice:s3cr3t@host/simple",
            "pip --index-url https://****:****@host/simple",
            id="user-and-password",
        ),
        pytest.param(
            "-ihttps://example.invalid?token=fixture", "-ihttps://example.invalid?token=****", id="attached-index"
        ),
        pytest.param("pip git+https://t0ken@host/repo.git", "pip git+https://****@host/repo.git", id="token"),
        pytest.param("pip foo @ https://host/a@b.whl", "pip foo @ https://host/a@b.whl", id="no-credentials"),
        pytest.param("https://host?x=a@b", "https://host?x=a@b", id="at-in-query"),
        pytest.param("https://host#egg=x@1", "https://host#egg=x@1", id="at-in-fragment"),
        pytest.param(
            "https://host/callback#access_token=placeholder&token_type=bearer",
            "https://host/callback#access_token=****&token_type=bearer",
            id="fragment-token",
        ),
        pytest.param("https://host/pkg#sha256=abc123", "https://host/pkg#sha256=abc123", id="fragment-hash"),
        pytest.param(
            "'https://host/pkg#token=one', https://host/pkg#sha256=abc123",
            "'https://host/pkg#token=****', https://host/pkg#sha256=abc123",
            id="quoted-fragment-before-comma",
        ),
        pytest.param(
            "https://host/simple?token=one#access_token=two",
            "https://host/simple?token=****#access_token=****",
            id="query-and-fragment-tokens",
        ),
        pytest.param(
            "https://host/simple?name=example&private_token=placeholder&sort=asc#section",
            "https://host/simple?name=example&private_token=****&sort=asc#section",
            id="query-token",
        ),
        pytest.param(
            "https://host?access%5Ftoken=first&X-Amz-Signature=second&token=",
            "https://host?access%5Ftoken=****&X-Amz-Signature=****&token=",
            id="encoded-and-signed-query",
        ),
        pytest.param(
            "https://host?keep=sample;token=part;more&order=asc",
            "https://host?keep=sample;token=****&order=asc",
            id="semicolon-in-query-secret",
        ),
        pytest.param(
            "https://user:blank/part@example.invalid/simple",
            "https://****:****@example.invalid/simple",
            id="slash-in-password",
        ),
        pytest.param(
            "https://user:blank?part@example.invalid/simple",
            "https://****:****@example.invalid/simple",
            id="question-mark-in-password",
        ),
        pytest.param(
            "https://user:blank#part@example.invalid:8443/simple",
            "https://****:****@example.invalid:8443/simple",
            id="hash-in-password",
        ),
        pytest.param(
            "https://example.invalid:8443/file@tag",
            "https://example.invalid:8443/file@tag",
            id="port-and-at-in-path",
        ),
        pytest.param(
            "'https://user:example@host?token=value' https://host?filter=ordinary",
            "'https://****:****@host?token=****' https://host?filter=ordinary",
            id="combined-userinfo-and-query",
        ),
        pytest.param(
            "'https://example.invalid:' 'https://files.example.invalid/wheel@stable'",
            "'https://example.invalid:' 'https://files.example.invalid/wheel@stable'",
            id="quoted-urls-with-empty-port",
        ),
        pytest.param(
            "https://user:blank/other@text part@example.invalid/file",
            "https://****:****@example.invalid/file",
            id="multiple-unescaped-password-characters",
        ),
        pytest.param(
            "https://user:blank@example.invalid/wheel@latest",
            "https://****:****@example.invalid/wheel@latest",
            id="userinfo-and-at-in-path",
        ),
        pytest.param(
            "https://host?token=blank,https://host?order=asc",
            "https://host?token=****,https://host?order=asc",
            id="comma-separated-urls",
        ),
        pytest.param(
            "https://host?token=blank, https://host?order=asc",
            "https://host?token=****, https://host?order=asc",
            id="comma-and-space-separated-urls",
        ),
        pytest.param(
            "https://host/s'o?token=one'two&order=asc",
            "https://host/s'o?token=****&order=asc",
            id="literal-apostrophe-in-url",
        ),
        pytest.param(
            "https://host?next=https://mirror.invalid/path&token=placeholder",
            "https://host?next=https://mirror.invalid/path&token=****",
            id="url-valued-query-field",
        ),
        pytest.param(
            "https://user:blank/part@[::ffff:192.0.2.1]/simple",
            "https://****:****@[::ffff:192.0.2.1]/simple",
            id="mixed-address-host",
        ),
        pytest.param("https://u:p@w@host/x", "https://****:****@host/x", id="unescaped-at-in-password"),
        pytest.param("https://t0ken:@host/simple", "https://****:****@host/simple", id="token-with-empty-password"),
        pytest.param(
            "git+https://t0ken:x-oauth-basic@host/repo.git",
            "git+https://****:****@host/repo.git",
            id="token-with-placeholder-password",
        ),
        pytest.param("git+ssh://git@github.com/a/b", "git+ssh://****@github.com/a/b", id="bare-user"),
        pytest.param(
            "https://alice:correct horse@host/simple", "https://****:****@host/simple", id="space-in-password"
        ),
        pytest.param("https://alice:correct\thorse@host/simple", "https://****:****@host/simple", id="tab-in-password"),
        pytest.param("see https://host\nfetching foo@1.0/x", "see https://host\nfetching foo@1.0/x", id="line-break"),
        pytest.param(
            "--index-url https://t0ken@host --trusted-host x:y@z",
            "--index-url https://****@z",
            id="token-then-later-colon-and-at",
        ),
        pytest.param(
            "--index-url https://a:b@one/s --extra-index-url https://c@two/s",
            "--index-url https://****:****@one/s --extra-index-url https://****@two/s",
            id="two-urls",
        ),
    ],
)
def test_redact_url_credentials_masks_userinfo(text: str, expected: str) -> None:
    assert redact_url_credentials(text) == expected


@pytest.mark.parametrize(
    ("text", "expected_detected", "expected_rejected"),
    [
        pytest.param("git+ssh://git@github.com/psf/black", True, False, id="git-ssh-user"),
        pytest.param("ssh://git@github.com/psf/black", True, False, id="bare-ssh-user"),
        pytest.param("hg+ssh://alice@example.org/repo", True, False, id="hg-ssh-user"),
        pytest.param("svn+ssh://alice@example.org/repo", True, False, id="svn-ssh-user"),
        pytest.param("bzr+ssh://alice@example.org/repo", True, False, id="bzr-ssh-user"),
        pytest.param("demo @ git+ssh://git@github.com/psf/black#egg=demo", True, False, id="pep508-git-ssh"),
        pytest.param("-egit+ssh://git@github.com/psf/black", True, False, id="editable-git-ssh"),
        pytest.param("git+ssh://git:secret@github.com/psf/black", True, True, id="ssh-password"),
        pytest.param("git+ssh://:secret@github.com/psf/black", True, True, id="ssh-empty-user-password"),
        pytest.param("git+ssh://git%3Asecret@github.com/psf/black", True, True, id="ssh-encoded-colon"),
        pytest.param("git+ssh://git@github.com/psf/black?token=secret", True, True, id="ssh-query-token"),
        pytest.param("git+ssh://git@github.com/psf/black#token=secret", True, True, id="ssh-fragment-token"),
        pytest.param("git+https://token@github.com/psf/black", True, True, id="https-token"),
        pytest.param("https://user:secret@example.invalid/simple/", True, True, id="https-user-password"),
        pytest.param("git+ssh://github.com/psf/black", False, False, id="ssh-without-user"),
    ],
)
def test_has_rejected_url_credentials_allows_passwordless_ssh_username(
    text: str, expected_detected: bool, expected_rejected: bool
) -> None:
    assert (has_url_credentials(text), has_rejected_url_credentials(text)) == (
        expected_detected,
        expected_rejected,
    )
