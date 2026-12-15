{{/* The name of every object of a release. */}}
{{- define "collectu-core.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "collectu-core.selectorLabels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "collectu-core.labels" -}}
{{ include "collectu-core.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
{{- end -}}

{{/* The image, pinned to its digest when the release workflow set one. */}}
{{- define "collectu-core.image" -}}
{{- if .Values.image.digest -}}
{{ .Values.image.repository }}:{{ .Values.image.tag }}@{{ .Values.image.digest }}
{{- else -}}
{{ .Values.image.repository }}:{{ .Values.image.tag }}
{{- end -}}
{{- end -}}

{{/* The port of the API and the user interface. */}}
{{- define "collectu-core.port" -}}
{{- .Values.env.API_PORT | default 8181 | int -}}
{{- end -}}

{{/*
Whether the API runs: on unless API is 0. Compared as text, since `--set env.API=0` makes it the
number 0 - which `default` would take for unset.
*/}}
{{- define "collectu-core.api" -}}
{{- if eq (toString .Values.env.API) "0" -}}false{{- else -}}true{{- end -}}
{{- end -}}

{{/*
The custom module folder, mounted on a placeholder name while none is set, as in compose.yaml. It
is imported as the package `modules.<name>`, so only an identifier is a valid name - which also
keeps the mount path inside the modules.
*/}}
{{- define "collectu-core.customModuleFolder" -}}
{{- $folder := toString (.Values.env.CUSTOM_MODULE_FOLDER | default "") -}}
{{- if and $folder (not (regexMatch "^[A-Za-z_][A-Za-z0-9_]*$" $folder)) -}}
{{- fail (printf "env.CUSTOM_MODULE_FOLDER '%s' is no valid folder name: letters, digits and underscores, not starting with a digit." $folder) -}}
{{- end -}}
{{- $folder | default "custom" -}}
{{- end -}}
