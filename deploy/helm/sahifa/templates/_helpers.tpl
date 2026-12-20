{{/* Names, labels and the image references of the Sahifa chart. */}}

{{- define "sahifa.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "sahifa.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "sahifa.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
app.kubernetes.io/name: {{ include "sahifa.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/* Call with (dict "root" . "component" "api"); the selector labels of one component. */}}
{{- define "sahifa.selectorLabels" -}}
app.kubernetes.io/name: {{ include "sahifa.name" .root }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{/* No appVersion default: the chart passes the database password as
SAHIFA_DATABASE_PASSWORD, which published images up to v0.1.0 do not read (spec 048). A
default install must name an image that does. */}}
{{- define "sahifa.apiImage" -}}
{{- if .Values.api.digest -}}
{{ .Values.api.repository }}@{{ .Values.api.digest }}
{{- else if .Values.api.tag -}}
{{ .Values.api.repository }}:{{ .Values.api.tag }}
{{- else -}}
{{ fail "api.tag or api.digest is required: the chart passes the database password as SAHIFA_DATABASE_PASSWORD, which published images up to v0.1.0 do not read. Name an image that includes it (spec 048)." }}
{{- end -}}
{{- end -}}

{{- define "sahifa.webImage" -}}
{{- if .Values.web.digest -}}
{{ .Values.web.repository }}@{{ .Values.web.digest }}
{{- else if .Values.web.tag -}}
{{ .Values.web.repository }}:{{ .Values.web.tag }}
{{- else -}}
{{ fail "web.tag or web.digest is required: name the web image of the same release as the api." }}
{{- end -}}
{{- end -}}

{{- define "sahifa.secretName" -}}
{{- required "existingSecret is required: name a Secret holding the environment of deploy/.env.example (SAHIFA_PUBLIC_URL, SAHIFA_SESSION_SECRET, ...)" .Values.existingSecret -}}
{{- end -}}

{{/* The database env of the api and the workers when the database runs in this release. The
URL carries no password and no $(VAR): the password arrives as SAHIFA_DATABASE_PASSWORD and the
app percent-encodes it into the URL (spec 048). Without the bundled database the Secret
supplies SAHIFA_DATABASE_URL through envFrom. */}}
{{- define "sahifa.databaseEnv" -}}
{{- if .Values.postgres.enabled }}
- name: SAHIFA_DATABASE_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "sahifa.secretName" . }}
      key: POSTGRES_PASSWORD
- name: SAHIFA_DATABASE_URL
  value: {{ printf "postgresql+psycopg://sahifa@%s-postgres:5432/sahifa" (include "sahifa.fullname" .) | quote }}
{{- end }}
{{- end -}}

{{/* /data/uploads on the api and the workers: one claim when named (ReadWriteMany to reach
pods on several nodes), else an emptyDir private to each pod. */}}
{{- define "sahifa.uploadsVolume" -}}
- name: uploads
{{- if .Values.uploads.existingClaim }}
  persistentVolumeClaim:
    claimName: {{ .Values.uploads.existingClaim }}
{{- else }}
  emptyDir:
    sizeLimit: {{ .Values.uploads.sizeLimit | quote }}
{{- end }}
{{- end -}}

{{- define "sahifa.uploadsMount" -}}
- name: uploads
  mountPath: /data/uploads
{{- end -}}
