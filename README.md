<h1 style="text-align: center;">
  Collectu
</h1>

Collectu is an open and Python-based no-code platform for fast and flexible data collection, combination, processing, 
analysis, visualization, and storage. From various data sources to different target systems. 
Collectu ships with a lot of game-changing advantages and is based on a modular architecture, 
which makes it easily adjustable and extendable.

> Visit [collectu.de](https://collectu.de) for further information.

--------

## Quick Start Guide

Collectu can be run directly with Python or as a container.
Please check [collectu.de/docs](https://collectu.de/docs) for detailed information.

### Python Execution

**Prerequisites:** Python 3.11 or newer (installed with the PATH option) and Git.

1. Clone the repository:

   ```bash
   git clone https://github.com/core4x/collectu-core.git
   ```

2. Run the installation script:
   - **Windows:** double-click `bin\windows\install_local.bat`
   - **Linux:** `sudo chmod +x bin/linux/install_local.sh && sudo bin/linux/install_local.sh`

3. Sign in on [collectu.de](https://collectu.de), generate an API access token, and download it
   to the root directory (`/collectu-core`). If you have a subscription, also download your
   Git access token to the root directory.

4. Adjust the settings in `settings.ini` if needed. The installation script created the file with the
   defaults in the root directory. If `local_admin_password` stays empty, the first start generates
   a password and writes it there.

5. Start the application:
   - **Windows:** double-click `bin\windows\start_local.bat`
   - **Linux:** `sudo chmod +x bin/linux/start_local.sh && sudo bin/linux/start_local.sh`

   > Closing the terminal stops the application. For background execution, use the
   > `start_local_background` scripts.

<details>
<summary>Manual installation (without the install scripts)</summary>

```bash
git clone https://github.com/core4x/collectu-core.git
cd collectu-core

# Create and activate a virtual environment
python -m venv venv
venv\Scripts\activate        # Windows
source venv/bin/activate     # Linux

# Install dependencies
pip install -r src/requirements.txt

# Create settings.ini with the defaults, and adjust it if needed
python src/create_settings.py
```

Sign in and save your API access token (and Git access token, if subscribed) to the root
directory. 
Then start the application:

```bash
python src/main.py
```

</details>

### Container Execution

**Prerequisites:** Docker (and Docker Compose) installed. Any OCI-compatible runtime
(e.g. Podman) works as well.

**Docker Compose (recommended):** create a `compose.yaml`:

```yaml
services:
  collectu:
    image: ghcr.io/core4x/collectu-core:latest
    container_name: collectu-core
    restart: unless-stopped
    ports:
      - "8181:8181"   # API and user interface
    # Healthy means the api answers - or, with API=0, that Collectu still runs. `$$` hands the variables
    # to the shell in the container. The start period covers the first start (downloads and installs).
    healthcheck:
      test: ["CMD-SHELL", "if [ \"$${API:-1}\" = 0 ]; then ps -o comm= 1 | grep -q python; else curl -sf \"http://localhost:$${API_PORT:-8181}/healthz\"; fi"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 5m
    environment:  # Overwrites the settings.ini variables.
      # - RUN_AS_ROOT=1  # Run as root instead of appuser. Useful when host device access (e.g. USB ports) is required.
      # - ENTERPRISE=  # Only needed if this app does not report to the hub.
      # - SITE=Stuttgart
      # - AREA=Assembly
      # - WORK_CENTER=Line 1
      # - WORK_UNIT=Press 3
      # - EQUIPMENT_MODULE=Hydraulics
      # - APP_ID=<uuid>  # The id this app is known by at the hub. Generated on the first start and kept in ./data.
      - APP_DESCRIPTION=core1  # The name of the app.
      - CONFIG=configuration.yml  # The filepath to the configuration file.
      - AUTO_START=1  # Load configuration file on start-up.
      - AUTO_INSTALL=1  # Automatically install third party requirements.
      # - PACKAGE_INSTALLER=pip  # Install them with pip alone, instead of uv with pip as its fallback.
      - INITIAL_DOWNLOAD=1  # Automatically download modules from hub during first start.
      - AUTO_DOWNLOAD=1  # Automatically download modules if they do not exist locally.
      - API=1  # Start the api.
      - API_HOST=0.0.0.0  # Host address of the api.
      - API_PORT=8181  # Port of the api.
      - API_AUTHENTICATION=1  # Is authentication required for the local api and frontend.
      - LOCAL_ADMIN_USERNAME=admin  # The local admin username.
      # - LOCAL_ADMIN_PASSWORD=  # The local admin password, a default password is generated on start-up.
      - LOCAL_VIEWER_USERNAME=viewer  # The local read-only user: may view and use input forms, nothing else.
      # - LOCAL_VIEWER_PASSWORD=  # The local viewer password. The local viewer exists only once it is set.
      - MCP=0  # Enable the MCP server - the API has to be enabled.
      - FRONTEND=1  # Serve the user interface from the api, on API_PORT.
      - MOTHERSHIPS=[]  # The host addresses of the motherships to report to.
      # - HUB_API_ACCESS_TOKEN=<token>  # The api access token of the hub profile collectu.de.
      - REPORT_TO_HUB=1  # Shall this app report and receive tasks from the hub collectu.de.
      # - GIT_ACCESS_TOKEN=<base64>  # Your git access token, base64-encoded - instead of the file below.
      # - CUSTOM_MODULE_FOLDER=custom  # Your own module folder in src/modules - mount it below.
      # - OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318  # Export metrics and logs with OpenTelemetry (see Settings).
      - GIT_DISCOVERY_ACROSS_FILESYSTEM=1  # Required by third party package (GitPython) to access the local repository.
    volumes:
      - './configuration:/collectu-core/configuration'
      - './logs:/collectu-core/logs'
      - './data:/collectu-core/data'
      - './modules/inputs:/collectu-core/src/modules/inputs'
      - './modules/outputs:/collectu-core/src/modules/outputs'
      - './modules/processors:/collectu-core/src/modules/processors'
      - './git_access_token.txt:/collectu-core/git_access_token.txt'  # Delete this, if not used.
      - './api_access_token.txt:/collectu-core/api_access_token.txt'  # Delete this, if specified as env var.
      # - './modules/custom:/collectu-core/src/modules/custom'  # Your own modules, with CUSTOM_MODULE_FOLDER=custom.
```

> **Keep the `./data` volume.** The id this app is known by at the hub (`app_id`) is generated on the first start
> and kept there, in `data/app_id`. A container that is recreated without it - or started with `docker run` and no
> volume - comes back as a new app and registers at the hub a second time. Setting `APP_ID` yourself does the same
> job.

Generate an API access token in your user dashboard on [collectu.de](https://collectu.de),
enter it in the compose file (or mount it as a file, see below), and start:

```bash
docker compose up
```

### First Steps

Open the user interface at [http://localhost:8181](http://localhost:8181) and log in. 
Create your first pipeline by adding a `random_1` input module and a `logger_1`
output module, connecting them, and saving and executing the configuration — the generated
random data appears in the console. See
[First Steps](https://collectu.de/docs) in the documentation for details.

> **Security note:** before production use, follow the secure commissioning steps in the
> [Instructions for Secure Use](#instructions-for-secure-use) below.

## License

Collectu-core is licensed under the terms of the [Collectu Core License](LICENSE.md): the Sustainable Use License 1.0 with additional permissions of Collectu GmbH.

The collectu interfaces (frontend and api) are licensed under the terms of the [Collectu Enterprise License](https://collectu.de/en/enterprise-license).

--------

## Product Information (EU Cyber Resilience Act, Annex II)

### Manufacturer

| |                                                                |
|---|----------------------------------------------------------------|
| Manufacturer | Collectu GmbH                                                  |
| Postal address | Seidenstr. 36, 70174 Stuttgart, Germany                        |
| E-mail | security@collectu.de |
| Website | [https://collectu.de](https://collectu.de)                     |

### Product Identification

| | |
|---|---|
| Product name | Collectu Core (`collectu-core`) |
| Product type | Software – no-code data collection, processing, analysis, visualization, and storage platform |
| Version | See the [GitHub releases](https://github.com/core4x/collectu-core/releases) and git tags of this repository. |
| Unique identification | Repository: [github.com/core4x/collectu-core](https://github.com/core4x/collectu-core); each installation has a persistent `app_id` (UUID) kept in `data/app_id`. |

### Single Point of Contact for Vulnerabilities

Vulnerabilities can be reported to **security@collectu.de**.
The coordinated vulnerability disclosure policy is described in [SECURITY.md](SECURITY.md).

### Intended Purpose, Main Functions and Security Environment

Collectu is intended to collect, combine, process, analyze, visualize, and store data
from various data sources (e.g. industrial devices, protocols, APIs, files, databases)
and forward it to different target systems. Its main functions are:

- Modular input, processing, and output modules configured via YAML or the no-code frontend
- A REST API and a web user interface, both on one port (default `8181`), for configuration and operation
- Optional connection to the Collectu Hub for downloading modules and reporting app status
- Optional remote control by "motherships" via a configurable command allowlist

**Intended security environment:** Collectu is intended to be operated inside a trusted,
access-controlled network (e.g. a company LAN, OT network segment, or behind a VPN/reverse proxy).
It is **not** intended to be exposed directly to the public internet without additional
protection (TLS termination, network-level access control, enabled authentication).

**Security properties:**

- Optional API/frontend authentication with local user management (`api_authentication` in `settings.ini`)
- Hub accounts act on the local API/frontend with the permissions they hold at the hub: the roles of their
  organization membership, or the scopes of their api access token
- Hub accounts sign in by approving the sign-in on the hub ("Sign in with Collectu"): their password is typed only
  on the hub, over TLS, and never sent to the app. The local admin and the optional local viewer are the only accounts
  that sign in with a password on the app itself
- A local viewer (`local_viewer_username` / `local_viewer_password` in `settings.ini`) gives read-only access without
  the hub: it may view the app and use its input forms, but not command or change it, and it does not reach the hub
- Configurable allowlist of remotely executable commands (`allowed_commands` in `settings.ini`)
- Updates are only applied from the official git repository, when a user triggers them or - opt-in, per app - when
  the Collectu Hub sends them automatically (see below), and only releases whose signature the Core has verified are
  installed (see [SECURITY.md](SECURITY.md#integrity-of-updates))
- A Software Bill of Materials (SBOM) is published with every release (see below)

### Known or Foreseeable Circumstances Leading to Cybersecurity Risks

The following uses are foreseeable misuse or risk-relevant circumstances and must be avoided or consciously managed:

- **Operating the API/frontend without authentication** (`api_authentication = 0`) in a network
  that is not fully trusted. Enable authentication and change the default admin credentials before use.
- **Exposing the API or frontend directly to the internet.** By default both bind to `0.0.0.0`
  (all interfaces) without TLS. Use a reverse proxy with TLS and restrict the bind address or firewall the ports.
- **Automatic download and installation of modules and third-party requirements from the Collectu Hub**
  (`auto_install`, `auto_download`, `initial_download` in `settings.ini`). Downloaded modules are executable
  Python code. Only use modules from trusted sources, or disable these options in restricted environments.
- **Custom and user-provided modules** run with the privileges of the Collectu process. Review custom modules
  before deployment and run Collectu under a least-privilege account or container.
- **Remote commands from motherships/hub** (`allowed_commands`). Restrict this list to the minimum needed;
  an overly permissive list allows remote restart, reconfiguration, or updates of the application.
- **Storing secrets in configuration files.** `settings.ini` and `configuration.yml` may contain credentials
  and tokens; protect them with file-system permissions and keep them out of backups accessible to third parties.

### EU Declaration of Conformity

Please request via security@collectu.de

### Technical Security Support and Support Period

Security support (vulnerability handling and security updates) is provided by Collectu GmbH
via the update mechanism described in [SECURITY.md](SECURITY.md). Security fixes are delivered
for the latest released version on the `main` branch of this repository.

End date of the security support period: At least 5 years from now on

### Instructions for Secure Use

Detailed instructions are available at [collectu.de/docs](https://collectu.de/docs). In summary:

**Secure commissioning (initial start-up):**

1. Change the default local admin credentials (`local_admin_username` / `local_admin_password` in `settings.ini`).
   The installation creates `settings.ini` with the defaults. Every start adds the settings a new version brings, and
   leaves the existing ones as they are.
   For people who only watch the machine, set a local viewer password (`local_viewer_password`) instead of sharing them.
2. Enable authentication: set `api_authentication = 1`.
3. Restrict network exposure: set `api_host` to a specific interface or firewall port `8181`;
   place a TLS-terminating reverse proxy in front for remote access.
4. Reduce `allowed_commands` to the minimum required set.
5. In restricted environments, disable automatic module/requirement downloads
   (`auto_install = 0`, `auto_download = 0`, `initial_download = 0`).
6. Restrict file-system permissions on `settings.ini`, `configuration.yml`, and API token files.

**How changes to the product can affect data security:** Installing or updating modules,
changing `settings.ini` (especially authentication, bind addresses, and command allowlists),
and loading configurations from the hub change the code that is executed and the data that is
processed or transmitted. Review such changes before applying them in production.

**Installing security updates:** Updates (including security updates) are obtained from this
git repository. Trigger an update via the frontend/API `update` command or by running
`python src/main.py --update` in the installation directory. The application installs the newest
release whose signature it has verified and restarts automatically. A plain `git pull` installs
whatever the branch points to, without that check. Docker users pull the latest image and recreate
the container. See [SECURITY.md](SECURITY.md#integrity-of-updates).

`settings.ini` and the token files are not touched by an update. Your own changes to other files are
put back afterwards; the log names those which do not fit the new version, and `git stash list` still
has them. If an update can not be installed, the installed version stays. If only the user interface
could not be updated, trigger the update again: it updates an outdated interface even if the
application itself is up to date.

**Automatic security updates:** Automatic product updates are opt-in and off by default. With
`Auto-update` switched on in an app's settings on the Collectu Hub (`Account` → `Apps`), the Hub
sends the app an `update` command on every push to the Collectu Core repository; the app installs
the newest signed release, if it does not run it yet, and restarts, which interrupts its running
pipeline for the time of the restart. Opt out by switching `Auto-update` off for the app, or by
removing `update` from `allowed_commands` in `settings.ini`, which refuses every remote update.
The automatic download of *modules and third-party requirements* from the hub can be disabled
with `auto_install = 0`, `auto_download = 0`, and `initial_download = 0` in `settings.ini`.

**Secure decommissioning and removal of user data:**

1. Stop the application (or stop and remove the Docker container).
2. Revoke/delete API access tokens from the Collectu Hub associated with the installation.
3. Delete the installation directory, including `settings.ini`, `configuration.yml`,
   log files, and any locally stored data/reports (for Docker: remove the associated volumes).
4. Remove any data written by output modules to external target systems according to the
   policies of those systems.

### Information for Integrators

If Collectu is integrated into another product with digital elements, the integrator can use
the following to fulfil the essential requirements of CRA Annex I and the technical
documentation requirements of Annex VII:

- This section and [SECURITY.md](SECURITY.md) (vulnerability handling, support, secure configuration)
- The SBOM (see below) for the software composition of the product
- The source code and the [release notes](https://github.com/core4x/collectu-core/releases) for
  change tracking

### Software Bill of Materials (SBOM)

SBOMs in CycloneDX (JSON) format are produced by the release workflow and published with every
release, so nothing has to be generated on an installation:

- `sbom.cdx.json`, attached to each GitHub release: what Collectu Core declares. The
  `src/interface` submodule has no releases of its own and commits its equivalents instead:
  `src/interface/sbom.cdx.json` for its API and `src/interface/sbom.frontend.cdx.json` for the
  user interface bundle.
- `sbom.container.cdx.json`, attached to each GitHub release: the published container image as
  built, including its operating system packages.

The published image additionally carries an SPDX SBOM and a provenance attestation on its
manifest. See [SECURITY.md](SECURITY.md#software-bill-of-materials-sbom) for how to read them
and for what an SBOM can and cannot tell you about a particular device.
