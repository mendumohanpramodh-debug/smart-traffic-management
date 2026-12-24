{{/*
Expand the name of the chart.
*/}}
{{- define "smart-traffic.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "smart-traffic.fullname" -}}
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
{{- define "smart-traffic.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "smart-traffic.labels" -}}
helm.sh/chart: {{ include "smart-traffic.chart" . }}
{{ include "smart-traffic.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "smart-traffic.selectorLabels" -}}
app.kubernetes.io/name: {{ include "smart-traffic.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Create the name of the service account to use
*/}}
{{- define "smart-traffic.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "smart-traffic.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Create the name of the ConfigMap to use
*/}}
{{- define "smart-traffic.configMapName" -}}
{{- printf "%s-config" (include "smart-traffic.fullname" .) | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create the name of the Secret to use
*/}}
{{- define "smart-traffic.secretName" -}}
{{- if .Values.secrets.existingSecret }}
{{- .Values.secrets.existingSecret }}
{{- else }}
{{- printf "%s-secret" (include "smart-traffic.fullname" .) | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}

{{/*
Create a PVC name for a given persistence component (data, uploads, output).
Usage: include "smart-traffic.pvcName" (dict "context" . "name" "data")
*/}}
{{- define "smart-traffic.pvcName" -}}
{{- $pvc := index .context.Values.persistence .name }}
{{- if $pvc.existingClaim }}
{{- $pvc.existingClaim }}
{{- else }}
{{- printf "%s-%s" (include "smart-traffic.fullname" .context) .name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
