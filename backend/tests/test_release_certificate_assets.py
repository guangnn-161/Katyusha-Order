from pathlib import Path

from app.update import signing


def test_certifi_public_ca_bundle_is_allowed_but_other_pem_files_are_rejected(tmp_path: Path):
    ca = tmp_path / "_internal" / "certifi" / "cacert.pem"
    ca.parent.mkdir(parents=True)
    ca.write_text("public CA certificates")
    assert signing.validate_release_tree(tmp_path) == (True, "ok")

    private = tmp_path / "private.pem"
    private.write_text("private material")
    ok, message = signing.validate_release_tree(tmp_path)
    assert not ok
    assert "forbidden runtime/private suffix" in message


def test_generated_sdk_schema_names_are_allowed_only_in_internal_dependency_tree(tmp_path: Path):
    generated = tmp_path / "_internal" / "openai" / "domain_secret.py"
    generated.parent.mkdir(parents=True)
    generated.write_text("class DomainSecret: pass")
    assert signing.validate_release_tree(tmp_path) == (True, "ok")

    leaked = tmp_path / "support_secret.py"
    leaked.write_text("secret = 'value'")
    ok, message = signing.validate_release_tree(tmp_path)
    assert not ok
    assert "credential-like filename" in message
