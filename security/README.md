# Release Signing Keys

For maintainers of Collectu Core. How a Core checks a release before it installs it is described in
[Integrity of Updates](../SECURITY.md#integrity-of-updates); this file is about the keys that sign the releases.
[`allowed_signers`](allowed_signers) lists them, and the release workflow
([`.github/workflows/main.yml`](../.github/workflows/main.yml)) signs every release tag with one of them.

## Release key handling

The private key is the secret `RELEASE_SIGNING_KEY` of the GitHub environment `release`, whose required reviewers have
to approve a release before it can be signed. Without reviewers, anybody who can push to `main` gets a release signed.
Set "Prevent self-review", switch "Allow administrators to bypass" off, and allow deployments from `main` only. The
workflow refuses to tag with a key that is not in `security/allowed_signers`.

Keep a second, offline **recovery key** in `security/allowed_signers` as well, on a hardware token or in a safe, and
never in CI. It is what signs the rotation if the release key is lost or leaked. A Core trusts only the keys of the
version it runs, so without a second key, a lost release key means updating every Core by hand.

Publish the fingerprints of the trusted keys somewhere independent of GitHub, for example on collectu.de, so a release
can be checked by hand even when the repository itself is in doubt (`ssh-keygen -lf <key>.pub`).

## Planned rotation

1. Generate the new key: `ssh-keygen -t ed25519 -C "collectu-core release signing <year>" -f <name> -N ""`.
2. Add it to `security/allowed_signers` next to the old one, and release. The commit needs a type that makes a release
   (`fix:`, `feat:`). That release is signed with the old key.
3. Switch `RELEASE_SIGNING_KEY` to the new key. From the next release on, the new key signs.
4. Remove the old key from `security/allowed_signers` in a release signed with the new one, and destroy the old key.

There is no need to wait for the fleet in between. A Core that missed step 2 passes that release on its way to the
newest one and picks up the new key there.

## Lost release key

Sign a release with the recovery key that replaces the lost key with a new one, then continue from step 3 of the
[planned rotation](#planned-rotation).

## Leaked release key

Whoever has it can sign releases that every Core still trusting the key accepts, so act at once.

1. Sign a release with the recovery key, or with the leaked key if there is no recovery key, that removes the leaked
   key and adds a new one. Every Core that has passed this release refuses the leaked key from then on, even in the
   same update that installs a later release.
2. Switch `RELEASE_SIGNING_KEY` to the new key, and check GitHub's audit log and the releases for any you did not make.
3. A Core that installed a release you did not make has to be reinstalled by hand: clone it again, and verify the
   release tag with `git verify-tag` against fingerprints obtained independently of GitHub.

A Core that has not reached the revoking release yet still trusts the leaked key, and the walk cannot change that. A
release signed with it that is numbered *after* the revocation is refused on the way. One numbered *before* it is
accepted, like any release a Core trusts.
