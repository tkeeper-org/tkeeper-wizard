{{- define "tkeeper.credentials" -}}
{{- $releaseNs := .Release.Namespace -}}
{{- $peerNs := include "tkeeper.peerNamespaces" . | fromJsonArray -}}
{{- $bundledPostgres := eq (include "tkeeper.bundledPostgres" .) "true" -}}
{{- $secrets := list -}}
{{- if not .Values.bootToken.existingSecret -}}
{{- $secrets = append $secrets (dict "name" (include "tkeeper.bootSecretName" .) "namespaces" $peerNs "keys" (dict .Values.bootToken.key (dict "random" 48))) -}}
{{- end -}}
{{- if not .Values.hub.oci.existingSecret -}}
{{- $secrets = append $secrets (dict "name" (include "tkeeper.ociSecretName" .) "namespaces" (append $peerNs $releaseNs | uniq) "keys" (dict "username" (dict "value" "tkeeper-keeper") "password" (dict "random" 40))) -}}
{{- end -}}
{{- if $bundledPostgres -}}
{{- $secrets = append $secrets (dict "name" (include "tkeeper.postgresName" .) "namespaces" (list $releaseNs) "keys" (dict "superuser-password" (dict "random" 40) "hub-password" (dict "random" 40) "keycloak-password" (dict "random" 40))) -}}
{{- end -}}
{{- if .Values.keycloak.enabled -}}
{{- $secrets = append $secrets (dict "name" (printf "%s-admin" (include "tkeeper.keycloakName" .)) "namespaces" (list $releaseNs) "keys" (dict "username" (dict "value" "admin") "password" (dict "random" 32))) -}}
{{- end -}}

{{- $identities := list (dict "name" (printf "%s-tls" (include "tkeeper.hubName" .)) "namespace" $releaseNs "commonName" (include "tkeeper.hubName" .) "sans" (include "tkeeper.serviceSans" (dict "root" . "name" (include "tkeeper.hubName" .)) | fromJsonArray) "trustName" "hub") -}}
{{- if .Values.keycloak.enabled -}}
{{- $identities = append $identities (dict "name" (printf "%s-tls" (include "tkeeper.keycloakName" .)) "namespace" $releaseNs "commonName" (include "tkeeper.keycloakName" .) "sans" (include "tkeeper.serviceSans" (dict "root" . "name" (include "tkeeper.keycloakName" .)) | fromJsonArray) "trustName" "keycloak") -}}
{{- end -}}
{{- if $bundledPostgres -}}
{{- $identities = append $identities (dict "name" (printf "%s-tls" (include "tkeeper.postgresName" .)) "namespace" $releaseNs "commonName" (include "tkeeper.postgresName" .) "sans" (include "tkeeper.serviceSans" (dict "root" . "name" (include "tkeeper.postgresName" .)) | fromJsonArray) "trustName" "postgres") -}}
{{- end -}}

{{- dict "secrets" $secrets "identities" $identities | toJson -}}
{{- end -}}
