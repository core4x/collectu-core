"""
Writes the settings of Collectu Core into the Margo package from one table, so all three name the same settings:

- the parameters and the configuration form of margo.yaml, from `parameters:` to its end,
- the environment of compose.yaml,
- chart/values.yaml.

Add a setting of src/utils/default_settings.py to the table below and run `python margo/generate.py`. Standard library
only.
"""
import pathlib
import re

root = str(pathlib.Path(__file__).resolve().parent.parent)
# (parameter, variable, default, schema, name, description)
S = {
 "General": [
  ("appDescription", "APP_DESCRIPTION", None, "optionalText", "App Description", "The description of this app - its ISA-95 control module level, e.g. the machine. The host name if empty."),
  ("config", "CONFIG", "configuration.yml", "requiredText", "Configuration File", "The file path of the configuration to load."),
  ("autoStart", "AUTO_START", 1, "onOff", "Auto Start", "1 loads the configuration file on start-up."),
  ("autoInstall", "AUTO_INSTALL", 1, "onOff", "Auto Install", "1 installs the third party requirements of modules automatically."),
  ("initialDownload", "INITIAL_DOWNLOAD", 1, "onOff", "Initial Download", "1 downloads modules from the Collectu Hub during the first start."),
  ("autoDownload", "AUTO_DOWNLOAD", 1, "onOff", "Auto Download", "1 downloads modules that do not exist locally."),
  ("packageInstaller", "PACKAGE_INSTALLER", "uv", "packageInstaller", "Package Installer", "What installs third party requirements: uv, with pip as its fallback, or pip alone."),
 ],
 "Location (ISA-95)": [
  ("enterprise", "ENTERPRISE", None, "optionalText", "Enterprise", "The enterprise. Only needed if this app does not report to the Collectu Hub. Every level left empty is omitted from the hierarchy path."),
  ("site", "SITE", None, "optionalText", "Site", "The site, e.g. the plant or location."),
  ("area", "AREA", None, "optionalText", "Area", "The area within the site."),
  ("workCenter", "WORK_CENTER", None, "optionalText", "Work Center", "The work center, e.g. a production line or cell."),
  ("workUnit", "WORK_UNIT", None, "optionalText", "Work Unit", "The work unit, e.g. the machine."),
  ("equipmentModule", "EQUIPMENT_MODULE", None, "optionalText", "Equipment Module", "The equipment module, e.g. a functional unit of the machine."),
 ],
 "API and User Interface": [
  ("api", "API", 1, "onOff", "API", "1 starts the API."),
  ("apiHost", "API_HOST", "0.0.0.0", "requiredText", "API Host", "The address the API listens on inside the container. Keep 0.0.0.0 to reach it through the port."),
  ("apiPort", "API_PORT", 8181, "port", "API Port", "The port of the API and the user interface."),
  ("apiAuthentication", "API_AUTHENTICATION", 1, "onOff", "Authentication", "1 requires a login for the API and the user interface."),
  ("frontend", "FRONTEND", 1, "onOff", "User Interface", "1 serves the user interface from the API, on its port."),
  ("mcp", "MCP", 0, "onOff", "MCP Server", "1 starts the MCP server. Requires the API."),
 ],
 "Local Users": [
  ("localAdminUsername", "LOCAL_ADMIN_USERNAME", "admin", "requiredText", "Admin Username", "The name of the local admin."),
  ("localAdminPassword", "LOCAL_ADMIN_PASSWORD", None, "requiredPassword", "Admin Password", "The password of the local admin."),
  ("localViewerUsername", "LOCAL_VIEWER_USERNAME", "viewer", "requiredText", "Viewer Username", "The name of the local read-only user, who may view and use input forms, nothing else."),
  ("localViewerPassword", "LOCAL_VIEWER_PASSWORD", None, "optionalPassword", "Viewer Password", "The password of the local read-only user. The user exists only once it is set."),
 ],
 "Collectu Hub and Motherships": [
  ("hubApiAccessToken", "HUB_API_ACCESS_TOKEN", None, "optionalText", "API Access Token", "The API access token of your profile on collectu.de, for downloading modules and, if enabled below, reporting."),
  ("gitAccessToken", "GIT_ACCESS_TOKEN", None, "optionalSecret", "Git Access Token", "Your Git access token from collectu.de, base64-encoded. Required to download the API and the user interface."),
  ("reportToHub", "REPORT_TO_HUB", 1, "onOff", "Report to the Hub", "1 sends the status, logs and installed packages of this app to the Collectu Hub on collectu.de and accepts its tasks, 0 sends nothing. Takes effect only with an API access token."),
  ("motherships", "MOTHERSHIPS", "[]", "jsonList", "Motherships", "The addresses of the motherships to report to, as a JSON list, e.g. [\"http://10.0.0.5:8181\"]."),
 ],
 "Kubernetes": [
  ("serviceType", "helm:service.type", "ClusterIP", "serviceType", "Service Type", "How the API and the user interface are reached in Kubernetes: ClusterIP within the cluster only, NodePort on a port of every node, LoadBalancer by an external address."),
  ("nodePort", "helm:service.nodePort", None, "nodePort", "Node Port", "The node port for the service type NodePort (30000-32767). Assigned by Kubernetes if empty."),
  ("storageSize", "helm:persistence.size", "10Gi", "storageSize", "Storage Size", "The size of the volume for configuration, logs, data and modules, e.g. 10Gi."),
  ("storageClass", "helm:persistence.storageClass", None, "optionalText", "Storage Class", "The storage class of the volume. The cluster's default if empty."),
 ],
 "Monitoring": [
  ("openTelemetry", "OPENTELEMETRY", "auto", "openTelemetry", "OpenTelemetry", "Export the metrics and logs of this app with OpenTelemetry (OTLP/HTTP) to the collector of the device: auto exports once the device names one, 1 as well, 0 never."),
  ("openTelemetryLogLevel", "OPENTELEMETRY_LOG_LEVEL", "INFO", "logLevel", "Exported Log Level", "The level from which on log records are exported with OpenTelemetry."),
 ],
 "Advanced": [
  ("customModuleFolder", "CUSTOM_MODULE_FOLDER", None, "moduleFolder", "Custom Module Folder", "The name of your own module folder, next to the downloaded modules. Letters, digits and underscores; empty for none."),
  ("runAsRoot", "RUN_AS_ROOT", 0, "onOff", "Run as Root", "1 runs the app as root instead of an unprivileged user, e.g. for access to USB or serial devices of the host."),
 ],
}
SCHEMA = """  schema:
    - name: optionalText
      dataType: string
      maxLength: 200
      allowEmpty: true
    - name: requiredText
      dataType: string
      maxLength: 200
      allowEmpty: false
    - name: optionalPassword
      dataType: string
      maxLength: 200
      allowEmpty: true
    - name: requiredPassword
      dataType: string
      minLength: 8
      maxLength: 200
      allowEmpty: false
    - name: optionalSecret
      dataType: string
      allowEmpty: true
    - name: port
      dataType: integer
      minValue: 1
      maxValue: 65535
      allowEmpty: false
    - name: onOff
      dataType: integer
      minValue: 0
      maxValue: 1
      allowEmpty: false
    - name: openTelemetry
      dataType: string
      allowEmpty: false
      options: ["auto", "1", "0"]
    - name: logLevel
      dataType: string
      allowEmpty: false
      options: ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
    - name: packageInstaller
      dataType: string
      allowEmpty: false
      options: ["uv", "pip"]
    - name: moduleFolder
      dataType: string
      maxLength: 100
      allowEmpty: true
      regexMatch: ^[A-Za-z_][A-Za-z0-9_]*$
    - name: serviceType
      dataType: string
      allowEmpty: false
      options: ["ClusterIP", "NodePort", "LoadBalancer"]
    - name: nodePort
      dataType: integer
      minValue: 30000
      maxValue: 32767
      allowEmpty: true
    - name: storageSize
      dataType: string
      allowEmpty: false
      regexMatch: ^[0-9]+(Mi|Gi|Ti)$
    - name: jsonList
      dataType: string
      allowEmpty: false
      regexMatch: ^\\[.*\\]$
"""

VALUES = """# The values of the Helm component of the Margo Application Package (../margo.yaml). Generated
# together with margo.yaml and compose.yaml from one table, so the three name the same settings.
#
# The release workflow (job margo-package) sets image.tag and image.digest to the image it built.
image:
  repository: ghcr.io/core4x/collectu-core
  tag: latest
  digest: ""
  pullPolicy: IfNotPresent

imagePullSecrets: []

# Collectu's settings, as the environment variables that override settings.ini. An empty value is
# left out, and Collectu falls back to settings.ini.
env:
{env}

# The passwords and tokens, kept in a Secret. LOCAL_ADMIN_PASSWORD is required.
secretEnv:
{secret}

service:
  type: {service_type}
  # For the type NodePort only: 30000-32767, or empty for one Kubernetes assigns.
  nodePort: {node_port}

persistence:
  size: {size}
  # The cluster's default storage class if empty.
  storageClass: {storage_class}
  # An existing claim to use instead of one of the release's own.
  existingClaim: ""

resources: {{}}
podSecurityContext: {{}}
nodeSelector: {{}}
tolerations: []
affinity: {{}}
"""
def q(v):  # YAML scalar for a default
    return str(v) if isinstance(v, int) else '"' + v.replace('"', '\\"') + '"'
SECRETS = {"LOCAL_ADMIN_PASSWORD", "LOCAL_VIEWER_PASSWORD", "HUB_API_ACCESS_TOKEN", "GIT_ACCESS_TOKEN"}
COMPOSE, CHART = "collectu-core", "collectu-core-chart"
p, c = ["parameters:"], ["configuration:", "  sections:"]
env, values_env, values_secret, helm_only = [], [], [], {}
for section, rows in S.items():
    c += [f"    - name: {section}", "      settings:"]
    for par, var, default, schema, name, desc in rows:
        p.append(f"  {par}:")
        if default is not None:
            p.append(f"    value: {q(default)}")
        p.append("    targets:")
        if var.startswith("helm:"):
            pointer = var[5:]
            helm_only[pointer] = default
        else:
            p += [f"      - pointer: {var}", f'        components: ["{COMPOSE}"]']
            env.append(f"      {var}: ${{{var}:-{'' if default is None else default}}}")
            pointer = ("secretEnv." if var in SECRETS else "env.") + var
            line = f"  {var}: {q('' if default is None else str(default))}  # {desc}"
            (values_secret if var in SECRETS else values_env).append(line)
        p += [f"      - pointer: {pointer}", f'        components: ["{CHART}"]']
        c += [f"        - parameter: {par}", f"          name: {name}", f"          description: {q(desc)}", f"          schema: {schema}"]
desc_path = root + "/margo/margo.yaml"
text = open(desc_path, encoding="utf-8").read()
text = text[:text.index("\nparameters:") + 1] + "\n".join(p) + "\n\n" + "\n".join(c) + "\n" + SCHEMA
open(desc_path, "w", encoding="utf-8", newline="\n").write(text)
comp_path = root + "/margo/compose.yaml"
comp = open(comp_path, encoding="utf-8").read()
comp = re.sub(r"(    environment:\n)(?:      [A-Z_]+: \$\{[^\n]*\n)+", lambda m: m.group(1) + "\n".join(env) + "\n", comp)
open(comp_path, "w", encoding="utf-8", newline="\n").write(comp)
def hv(v):
    return '""' if v is None else (str(v) if isinstance(v, int) else q(v))
values = VALUES.format(env="\n".join(values_env), secret="\n".join(values_secret),
                       service_type=hv(helm_only["service.type"]), node_port=hv(helm_only["service.nodePort"]),
                       size=hv(helm_only["persistence.size"]), storage_class=hv(helm_only["persistence.storageClass"]))
open(root + "/margo/chart/values.yaml", "w", encoding="utf-8", newline="\n").write(values)
print(len(env), "settings,", len(helm_only), "kubernetes-only parameters")
