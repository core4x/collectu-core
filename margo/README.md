# Margo Application Package

Collectu Core as a [Margo](https://specification.margo.org) application, for installation by a Margo Workload Fleet
Manager on a Margo Workload Target that runs Compose (Docker or Podman).

| File | What it is |
|---|---|
| [`margo.yaml`](margo.yaml) | The Application Description: catalog data, the deployment profile, the parameters and how a fleet manager asks for them |
| [`compose.yaml`](compose.yaml) | The Compose component; each parameter is an environment variable that overrides the setting of the same name in `settings.ini` |
| [`resources/`](resources) | The icon and the description shown in the fleet manager's catalog |

The release workflow ([`.github/workflows/main.yml`](../.github/workflows/main.yml), job `margo-package`) publishes
both with every release, signed with cosign (see [SECURITY.md](../SECURITY.md#integrity-of-container-images)):

| Artifact | Repository | Tag |
|---|---|---|
| Application Package | `ghcr.io/core4x/margo/collectu-core` | The release without its `v`: `v1.91.1` is `1.91.1` |
| Compose component | `ghcr.io/core4x/margo/collectu-core-compose` | The same |

Give the fleet manager the repository of the Application Package. It finds the Compose component through
`margo.yaml`, and the image through the Compose component, pinned to the digest the release built.

The workflow fills in what depends on the release: the version in `margo.yaml`, the image in `compose.yaml`, the
release notes from the GitHub release, and the license from [`LICENSE.md`](../LICENSE.md). The versions in these
files stay `0.0.0`.

The command `update` is not allowed in a Margo installation: the fleet manager decides which version runs, by the
image it deploys, and an update inside the container would replace the code behind its back.
