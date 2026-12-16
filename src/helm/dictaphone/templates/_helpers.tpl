{{/*
Expand the name of the chart.
*/}}
{{- define "dictaphone.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "dictaphone.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "dictaphone.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
dictaphone.labels
*/}}
{{- define "dictaphone.labels" -}}
helm.sh/chart: {{ include "dictaphone.chart" . }}
{{ include "dictaphone.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "dictaphone.selectorLabels" -}}
app.kubernetes.io/name: {{ include "dictaphone.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
transform dictionnary of environment variables
Usage : {{ include "dictaphone.env.transformDict" .Values.envVars }}

Example:
envVars:
  # Using simple strings as env vars
  ENV_VAR_NAME: "envVar value"
  # Using a value from a configMap
  ENV_VAR_FROM_CM:
    configMapKeyRef:
      name: cm-name
      key: "key_in_cm"
  # Using a value from a secret
  ENV_VAR_FROM_SECRET:
    secretKeyRef:
      name: secret-name
      key: "key_in_secret"
*/}}
{{- define "dictaphone.env.transformDict" -}}
{{- range $key, $value := . }}
- name: {{ $key | quote }}
{{- if $value | kindIs "map" }}
  valueFrom: {{ $value | toYaml | nindent 4 }}
{{- else }}
  value: {{ $value | quote }}
{{- end }}
{{- end }}
{{- end }}


{{/*
dictaphone env vars
*/}}
{{- define "dictaphone.common.env" -}}
{{- $topLevelScope := index . 0 -}}
{{- $workerScope := index . 1 -}}
{{- include "dictaphone.env.transformDict" $workerScope.envVars -}}
{{- end }}

{{/*
Common labels

Requires array with top level scope and component name
*/}}
{{- define "dictaphone.common.labels" -}}
{{- $topLevelScope := index . 0 -}}
{{- $component := index . 1 -}}
{{- include "dictaphone.labels" $topLevelScope }}
app.kubernetes.io/component: {{ $component }}
{{- end }}

{{/*
Common selector labels

Requires array with top level scope and component name
*/}}
{{- define "dictaphone.common.selectorLabels" -}}
{{- $topLevelScope := index . 0 -}}
{{- $component := index . 1 -}}
{{- include "dictaphone.selectorLabels" $topLevelScope }}
app.kubernetes.io/component: {{ $component }}
{{- end }}

{{/*
Full name for the backend

Requires top level scope
*/}}
{{- define "dictaphone.backend.fullname" -}}
{{ include "dictaphone.fullname" . }}-backend
{{- end }}

{{/* Preserve workload identity when the release and worker names exceed 63 characters. */}}
{{- define "dictaphone.transcription.fullname" -}}
{{- $name := printf "%s-%s" (include "dictaphone.fullname" (index . 0)) (index . 1) -}}
{{- if gt (len $name) 63 -}}
{{- printf "%s-%s" ($name | trunc 54 | trimSuffix "-") ($name | sha256sum | trunc 8) -}}
{{- else -}}
{{- $name -}}
{{- end -}}
{{- end }}

{{/*
Full name for the frontend

Requires top level scope
*/}}
{{- define "dictaphone.frontend.fullname" -}}
{{ include "dictaphone.fullname" . }}-frontend
{{- end }}

{{/*
Full name for the Posthog

Requires top level scope
*/}}
{{- define "dictaphone.posthog.fullname" -}}
{{ include "dictaphone.fullname" . }}-posthog
{{- end }}


{{/*
Full name for the Celery Backend

Requires top level scope
*/}}
{{- define "dictaphone.celeryBackend.fullname" -}}
{{ include "dictaphone.fullname" . }}-celery-backend
{{- end }}

{{/*
Full name for the audio extraction worker

Requires top level scope
*/}}
{{- define "dictaphone.audioExtractor.fullname" -}}
{{ include "dictaphone.fullname" . }}-audio-extractor
{{- end }}

{{/*
Full name for a media files service or ingress.

Requires a dict with the top-level fullname and the media files entry name.
The default entry keeps the names used before media files became configurable
as a list, while additional entries get a stable name-specific suffix.
*/}}
{{- define "dictaphone.mediaFiles.fullname" -}}
{{- $name := required "a name is required for every media files entry" .name | lower | replace "_" "-" -}}
{{- if eq $name "default" -}}
{{- printf "%s-media-files" .fullname | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-media-files-%s" .fullname $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end }}

{{/*
Usage : {{ include "dictaphone.secret.dockerconfigjson.name" (dict "fullname" (include "dictaphone.fullname" .) "imageCredentials" .Values.images.credentials) }}
*/}}
{{- define "dictaphone.secret.dockerconfigjson.name" }}
{{- if (default (dict) .imageCredentials).name }}{{ .imageCredentials.name }}{{ else }}{{ .fullname | trunc 63 | trimSuffix "-" }}-dockerconfig{{ end -}}
{{- end }}

{{/*
Usage : {{ include "dictaphone.secret.dockerconfigjson" (dict "fullname" (include "dictaphone.fullname" .) "imageCredentials" .Values.images.credentials) }}
*/}}
{{- define "dictaphone.secret.dockerconfigjson" }}
{{- if .imageCredentials -}}
apiVersion: v1
kind: Secret
metadata:
  name: {{ template "dictaphone.secret.dockerconfigjson.name" (dict "fullname" .fullname "imageCredentials" .imageCredentials) }}
  annotations:
    "helm.sh/hook": pre-install,pre-upgrade
    "helm.sh/hook-weight": "-5"
    "helm.sh/hook-delete-policy": before-hook-creation
type: kubernetes.io/dockerconfigjson
data:
  .dockerconfigjson: {{ template "dictaphone.secret.dockerconfigjson.data" .imageCredentials }}
{{- end -}}
{{- end }}

{{- define "dictaphone.s3Gateway.fullname" -}}
{{- printf "%s-s3-gateway" (include "dictaphone.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Render backend Job sidecars as restartable init containers. */}}
{{- define "dictaphone.backend.jobSidecars" -}}
{{- $sidecars := list -}}
{{- range . -}}
{{- $sidecars = append $sidecars (set (deepCopy .) "restartPolicy" "Always") -}}
{{- end -}}
{{- toYaml $sidecars -}}
{{- end -}}
