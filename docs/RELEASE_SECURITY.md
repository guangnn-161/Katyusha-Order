# ACE Studio release security and signing identity

ACE Studio releases use one established maintainer-owned Ed25519 identity. The key pair lives outside the repository:

```text
~/.ace_studio_keys/ace_ed25519.key
~/.ace_studio_keys/ace_ed25519.pub
```

The build refuses to sign when either file is absent, when the public key does not match the private seed, or when an alternate key ID is requested. Automatic signing-key generation and replacement are disabled so routine builds cannot accidentally change the update identity.

The private seed must never be copied into the repository, a source ZIP, PyInstaller directory, release ZIP, support bundle or shared backup. Only the matching public record in `trusted_release_keys.json` belongs in distributed source and executable releases.

## Build clean source packages

```bash
python package.py source --out ACE-Studio-Source.zip
python package.py scan .
```

The source builder rejects databases, WAL/SHM files, sessions, logs, `.env`, bearer-token files, private keys, dependency caches and research runtime state.

## Build signed frozen releases

After the frontend production build and backend tests pass:

```bash
python package.py build --version X.Y.Z --sequence <monotonic-number>
python package.py verify ACE-Studio-pyi-<platform>.zip
```

Signing verifies the user-folder key pair against the independently distributed public trust record. Release metadata carries the derived `key_id`, semantic version, monotonically increasing sequence, timestamp and signed manifest digest.

## Updater guarantees

The updater verifies the pinned key ID, signature, manifest digest, every signed file hash, release sequence and version. It rejects downgrade or replay attempts, unsafe ZIP paths, forbidden runtime/private-state files, untrusted keys and incomplete manifests. Before replacing an installation it creates a rollback snapshot; Settings exposes rollback status and recovery.
