{{/*
Peer model shared by every template. Returns JSON: {"peers": [...], "local": [...], "remote": [...]}.
*/}}
{{- define "tkeeper.model" -}}
{{- $root := . -}}
{{- $localIds := list -}}
{{- range .Values.localPeers }}{{ $localIds = append $localIds (int .) }}{{ end -}}
{{- $peers := list -}}
{{- $local := list -}}
{{- $remote := list -}}
{{- range .Values.cluster.peers -}}
{{- $id := int .id -}}
{{- $fullname := printf "%s-%d" $root.Values.cluster.name $id -}}
{{- $namespace := .namespace | default $root.Release.Namespace -}}
{{- $isLocal := or (empty $localIds) (has $id $localIds) -}}
{{- $internalHost := printf "%s-internal.%s.svc" $fullname $namespace -}}
{{- $internalUrl := .internalUrl | default (printf "https://%s:9090" $internalHost) -}}
{{- $coordinator := true -}}
{{- if hasKey . "coordinator" }}{{ $coordinator = .coordinator }}{{ end -}}
{{- $peer := dict
  "id" $id
  "fullname" $fullname
  "namespace" $namespace
  "local" $isLocal
  "internalUrl" $internalUrl
  "internalHost" $internalHost
  "publicHost" (printf "%s-public.%s.svc" $fullname $namespace)
  "coordinator" $coordinator
  "certificate" (.certificate | default "")
  "spkiSha256" (.spkiSha256 | default "")
  "extraSans" (.extraSans | default list)
  "internal" (.internal | default dict)
  "public" (.public | default dict)
-}}
{{- $peers = append $peers $peer -}}
{{- if $isLocal }}{{ $local = append $local $peer }}{{ else }}{{ $remote = append $remote $peer }}{{ end -}}
{{- end -}}
{{- dict "peers" $peers "local" $local "remote" $remote | toJson -}}
{{- end -}}

{{- define "tkeeper.total" -}}{{ len .Values.cluster.peers }}{{- end -}}

{{- define "tkeeper.mono" -}}{{ eq (len .Values.cluster.peers) 1 }}{{- end -}}

{{- define "tkeeper.image" -}}
{{- $tag := .Values.image.tag | default (printf "%s-%s" .Chart.AppVersion .Values.profile) -}}
{{- if .Values.image.digest -}}
{{ .Values.image.repository }}:{{ $tag }}@{{ .Values.image.digest }}
{{- else -}}
{{ .Values.image.repository }}:{{ $tag }}
{{- end -}}
{{- end -}}

{{- define "tkeeper.priorityClassName" -}}
{{- .Values.priorityClass.name | default (ternary (printf "%s-tkeeper" .Release.Name) "" .Values.priorityClass.create) -}}
{{- end -}}

{{- define "tkeeper.commonLabels" -}}
app.kubernetes.io/name: tkeeper
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
tkeeper.org/cluster: {{ .Values.cluster.name }}
{{- end -}}

{{/* Labels selecting one peer's pod. Argument: dict "root" "peer". */}}
{{- define "tkeeper.peerSelector" -}}
app.kubernetes.io/name: tkeeper
tkeeper.org/cluster: {{ .root.Values.cluster.name }}
tkeeper.org/peer: {{ .peer.id | quote }}
{{- end -}}

{{- define "tkeeper.peerLabels" -}}
{{ include "tkeeper.commonLabels" .root }}
tkeeper.org/peer: {{ .peer.id | quote }}
{{- end -}}

{{- define "tkeeper.bootSecretName" -}}
{{- .Values.bootToken.existingSecret | default (printf "%s-boot" .Values.cluster.name) -}}
{{- end -}}

{{/* DNS names of a local peer's identity certificate. Argument: peer. */}}
{{- define "tkeeper.peerSans" -}}
{{- $names := list -}}
{{- range list "internal" "public" -}}
{{- $service := printf "%s-%s" $.fullname . -}}
{{- $names = concat $names (list $service (printf "%s.%s" $service $.namespace) (printf "%s.%s.svc" $service $.namespace) (printf "%s.%s.svc.cluster.local" $service $.namespace)) -}}
{{- end -}}
{{- concat $names $.extraSans | uniq | join "," -}}
{{- end -}}

{{/* auth.jwt.claims for the selected identity provider preset. */}}
{{- define "tkeeper.jwtClaims" -}}
{{- $jwt := .Values.auth.jwt -}}
{{- if $jwt.claims -}}
{{- $jwt.claims | toJson -}}
{{- else if eq $jwt.preset "entra" -}}
{{- dict "permissions" (dict "from" (list "roles")) | toJson -}}
{{- else if eq $jwt.preset "keycloak" -}}
{{- dict "permissions" (dict "from" (list (printf "/resource_access/%s/roles" $jwt.keycloakClient))) | toJson -}}
{{- else if eq $jwt.preset "cognito" -}}
{{- dict "audience-claim" "client_id" "required" (dict "token_use" "access") "permissions" (dict "from" (list (dict "claim" "cognito:groups" "prefix" $jwt.cognitoGroupPrefix))) | toJson -}}
{{- else -}}
{}
{{- end -}}
{{- end -}}
