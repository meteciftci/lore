import pytest

from lore.core.privacy import PrivacyError


@pytest.mark.parametrize(
    ("content", "label"),
    [
        (
            "-----BEGIN OPENSSH PRIVATE KEY-----\nfictional\n-----END OPENSSH PRIVATE KEY-----",
            "private key",
        ),
        ("token ghp_" + "a" * 36, "API token"),
        ("token sk-proj-" + "b" * 32, "API token"),
        ("Cookie: sessionid=" + "x" * 24, "session cookie"),
        ("-----BEGIN PGP PRIVATE KEY BLOCK-----", "private key"),
        ("Authorization: Bearer opaque-fictional-credential", "Bearer token"),
        ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmaWN0aW9uIn0.fake", "Bearer token"),
        ("JWT example eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmaWN0aW9uIn0.fake", "JWT"),
        ("A bare token in a note: abc.def.ghi", "JWT"),
        ("password: hunter2hunter2", "credential assignment"),
        ("passwd=abcdefgh", "credential assignment"),
        ("secret: abcdefgh", "credential assignment"),
        ('api_key = "abcdefgh"', "credential assignment"),
        ("apikey: abcdefgh", "credential assignment"),
        ("TOKEN=abcdefgh", "credential assignment"),
        ("<PRIVATE>fictional detail</PRIVATE>", "cannot contain"),
        ("<secret class='hidden'>fictional detail</secret>", "cannot contain"),
    ],
)
def test_filter_rejects_bad_content_and_preserves_previous_write(service, content, label):
    note = service.create_note("Fictional note", content="ordinary")
    with pytest.raises(PrivacyError, match=label):
        service.create_note("Forbidden", content=content)
    with pytest.raises(PrivacyError, match=label):
        service.update_note(note.id, expected_revision=note.revision, content=content)
    assert service.store.read(note.path) == note


def test_safe_content_and_private_blocks(service):
    note = service.create_note(
        "Fictional notes",
        content="Private key rotation, sessionid=example, <privateer>, <secretary>, and ghp_demo.",
    )
    assert service.search("rotation")[0]["id"] == note.id
    private = service.create_note(
        "Personal",
        content="<private>fictionalpref</private>",
        visibility="private",
    )
    assert service.read(private.id) == private
    assert not service.search("fictionalpref")
    with pytest.raises(PrivacyError, match="cannot contain"):
        service.update_note(private.id, expected_revision=private.revision, visibility="normal")
    with pytest.raises(PrivacyError, match="API token"):
        service.create_note("Private", visibility="private", source="gho_" + "z" * 36)


@pytest.mark.parametrize(
    "content", ["parola yenileme politikası", "token budget", 'token="1234567"']
)
def test_secret_filter_allows_normal_prose_and_short_values(service, content):
    assert service.create_note("Fictional note", content=content).content == content


def test_external_private_edit_removes_previous_search_text(service):
    note = service.create_note("Example", content="visiblephrase")
    assert service.search("visiblephrase")
    path = service.store.root / note.path
    path.write_bytes(path.read_bytes().replace(b"visibility: normal", b"visibility: private"))
    service.index.reconcile()
    assert not service.search("visiblephrase")
    assert b"visiblephrase" in path.read_bytes()
