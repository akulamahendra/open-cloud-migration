{{/* Names and labels. */}}
{{- define "ocm.name" -}}
{{- .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "ocm.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "ocm.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | quote }}
app.kubernetes.io/name: {{ include "ocm.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{/* Selector labels; call with (dict "ctx" $ "component" "api"). */}}
{{- define "ocm.selectorLabels" -}}
app.kubernetes.io/name: {{ include "ocm.name" .ctx }}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- define "ocm.image" -}}
{{- printf "%s:%s" .Values.image.repository (.Values.image.tag | default .Chart.AppVersion) -}}
{{- end -}}

{{- define "ocm.secretName" -}}
{{- .Values.secrets.name | default (printf "%s-secrets" (include "ocm.fullname" .)) -}}
{{- end -}}

{{- define "ocm.databaseUrl" -}}
{{- if .Values.postgresql.url -}}
{{- .Values.postgresql.url -}}
{{- else -}}
{{- printf "postgresql+psycopg://%s@%s-postgres:5432/%s" .Values.postgresql.user (include "ocm.fullname" .) .Values.postgresql.database -}}
{{- end -}}
{{- end -}}

{{- define "ocm.redisUrl" -}}
{{- if .Values.redis.url -}}
{{- .Values.redis.url -}}
{{- else -}}
{{- printf "redis://%s-redis:6379/0" (include "ocm.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/* Environment shared by api, worker, beat, and the migration init container (Req 27.3).
Passwords are not in the URLs; ocm.config inserts them from the mounted secret files. */}}
{{- define "ocm.appEnv" -}}
- name: OCM_DATABASE_URL
  value: {{ include "ocm.databaseUrl" . | quote }}
- name: OCM_REDIS_URL
  value: {{ include "ocm.redisUrl" . | quote }}
- name: OCM_SECRETS_DIR
  value: /var/lib/ocm/secrets
{{- if .Values.pools }}
- name: OCM_SPLIT_QUEUES
  value: "true"
{{- end }}
{{- range $name, $value := .Values.env }}
- name: {{ $name }}
  value: {{ $value | quote }}
{{- end }}
{{- end -}}

{{/* Secret files, readable by the pod's fsGroup only. */}}
{{- define "ocm.secretVolume" -}}
- name: secrets
  secret:
    secretName: {{ include "ocm.secretName" . }}
    defaultMode: 0440
{{- end -}}

{{- define "ocm.secretMount" -}}
- name: secrets
  mountPath: /var/lib/ocm/secrets
  readOnly: true
- name: tmp
  mountPath: /tmp
{{- end -}}

{{- define "ocm.podScheduling" -}}
{{- with .Values.nodeSelector }}
nodeSelector:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.tolerations }}
tolerations:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.affinity }}
affinity:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}
