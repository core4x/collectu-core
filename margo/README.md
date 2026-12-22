# Margo Application Package

Collectu Core as a [Margo](https://specification.margo.org) application, for installation by a Margo Workload Fleet
Manager on a Margo Workload Target that runs Compose (Docker or Podman) or Kubernetes (Helm).

| File | What it is |
|---|---|
| [`margo.yaml`](margo.yaml) | The Application Description: catalog data, the deployment profile, the parameters and how a fleet manager asks for them |
| [`compose.yaml`](compose.yaml) | The Compose component; each parameter is an environment variable that overrides the setting of the same name in `settings.ini` |
| [`chart/`](chart) | The Helm component: one pod, one persistent volume, the settings under `env` and the passwords and tokens under `secretEnv` of its values |
| [`resources/`](resources) | The icon and the description shown in the fleet manager's catalog |

The release workflow ([`.github/workflows/main.yml`](../.github/workflows/main.yml), job `margo-package`) publishes
both with every release, signed with cosign (see [SECURITY.md](../SECURITY.md#integrity-of-container-images)):

| Artifact | Repository | Tag |
|---|---|---|
| Application Package | `ghcr.io/core4x/margo/collectu-core` | The release without its `v`: `v1.91.1` is `1.91.1` |
| Compose component | `ghcr.io/core4x/margo/collectu-core-compose` | The same |
| Helm component | `ghcr.io/core4x/margo/charts/collectu-core` | The same |

Give the fleet manager the repository of the Application Package. It finds the components through `margo.yaml`, and
the image through the component it installs, pinned to the digest the release built.

The parameters of `margo.yaml`, the environment of `compose.yaml` and `chart/values.yaml` are generated together from
one table, so a setting added to `src/utils/default_settings.py` belongs in it as well. Every setting is a parameter;
four more (service type, node port, storage size and storage class) are for Kubernetes alone.

Both components report health from `/healthz` of the API, or - with the API switched off - from Collectu's process,
and allow five minutes for the first start, which clones the interface and installs the modules' requirements. The
chart uses none of the Helm features Margo rules out (`lookup`, hooks, CRDs), so the admin password is required
rather than generated: keeping a generated one across upgrades would need `lookup`.

The workflow fills in what depends on the release: the versions in `margo.yaml` and the chart, the image in
`compose.yaml` and the chart's values, the release notes from the GitHub release, and the license from
[`LICENSE.md`](../LICENSE.md). The versions in these files stay `0.0.0`.

Collectu exports its metrics and logs with OpenTelemetry to the collector of the device, which the device names with
`HTTP_OTEL_EXPORTER_OTLP_ENDPOINT` (see `src/utils/telemetry.py`). The parameter `openTelemetry` turns it off. The
Compose file passes the device's variables on, should the device set them for `docker compose` rather than for the
container.

The command `update` is not allowed in a Margo installation: the fleet manager decides which version runs, by the
image it deploys, and an update inside the container would replace the code behind its back.
