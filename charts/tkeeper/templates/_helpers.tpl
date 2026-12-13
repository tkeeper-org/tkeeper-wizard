{{/* Fixed setups: solo 1 of 1, cluster 2 of 3, federation 3 of 4 with organizations a (peers 1, 2) and b (peers 3, 4). */}}
{{- define "tkeeper.shape" -}}
{{- get (dict "solo" (dict "threshold" 1 "total" 1) "cluster" (dict "threshold" 2 "total" 3)
  "federation" (dict "threshold" 3 "total" 4)) .Values.setup | default (dict "threshold" 0 "total" 0) | toJson -}}
{{- end -}}

{{- define "tkeeper.threshold" -}}{{ (include "tkeeper.shape" . | fromJson).threshold }}{{- end -}}

{{/* Peer entries: cluster.peers, or bare ids when it is empty. */}}
{{- define "tkeeper.peerEntries" -}}
{{- $entries := .Values.cluster.peers -}}
{{- if empty $entries -}}
{{- $total := int (include "tkeeper.shape" . | fromJson).total -}}
{{- range $index := until $total }}{{ $entries = append $entries (dict "id" (add1 $index)) }}{{ end -}}
{{- end -}}
{{- $entries | toJson -}}
{{- end -}}

{{/*
Peer model shared by every template. Returns JSON: {"peers": [...], "local": [...], "remote": [...]}.
*/}}
{{- define "tkeeper.model" -}}
{{- $root := . -}}
{{- $recoveryIds := list -}}
{{- range .Values.recoveryPeers }}{{ $recoveryIds = append $recoveryIds (int .) }}{{ end -}}
{{- $localIds := list -}}
{{- if eq .Values.setup "federation" -}}
{{- $localIds = get (dict "a" (list 1 2) "b" (list 3 4)) (.Values.party | toString) | default (list 0) -}}
{{- end -}}
{{- $initiators := list -}}
{{- range .Values.cluster.initiators }}{{ $initiators = append $initiators (int .) }}{{ end -}}
{{- $peers := list -}}
{{- $local := list -}}
{{- $remote := list -}}
{{- range include "tkeeper.peerEntries" . | fromJsonArray -}}
{{- $id := int .id -}}
{{- $fullname := printf "%s-%d" $root.Values.cluster.name $id -}}
{{- $namespace := .namespace | default $root.Release.Namespace -}}
{{- $isLocal := or (empty $localIds) (has $id $localIds) -}}
{{- $internalHost := printf "%s-internal.%s.svc" $fullname $namespace -}}
{{- $publicHost := printf "%s-public.%s.svc" $fullname $namespace -}}
{{- $peer := dict
  "id" $id
  "fullname" $fullname
  "namespace" $namespace
  "local" $isLocal
  "recovery" (has $id $recoveryIds)
  "initiator" (or (empty $initiators) (has $id $initiators))
  "internalUrl" (ternary (printf "https://%s:9090" $internalHost) (.internalUrl | default "") $isLocal)
  "internalHost" $internalHost
  "publicUrl" (ternary (printf "https://%s:8080" $publicHost) (.publicUrl | default "") $isLocal)
  "publicHost" $publicHost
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

{{- define "tkeeper.mono" -}}{{ eq .Values.setup "solo" }}{{- end -}}

{{/* Namespaces of the peers this release installs, unique. Returns JSON list. */}}
{{- define "tkeeper.peerNamespaces" -}}
{{- $model := include "tkeeper.model" . | fromJson -}}
{{- $namespaces := list -}}
{{- range $model.local }}{{ $namespaces = append $namespaces .namespace }}{{ end -}}
{{- uniq $namespaces | toJson -}}
{{- end -}}

{{- define "tkeeper.imageRef" -}}
{{- $ref := printf "%s:%s" .image.repository .image.tag -}}
{{- $published := get (.root.Files.Get "files/images.json" | fromJson) $ref -}}
{{- $digest := .image.digest | default $published -}}
{{- if and $published (ne $published $digest) -}}
{{- fail (printf "%s.digest differs from the published digest of %s" .field $ref) -}}
{{- end -}}
{{- if and (not .root.Values.evaluation) (or (not $digest) (regexMatch "^sha256:0+$" $digest)) -}}
{{- fail (printf "%s.digest is required for %s" .field $ref) -}}
{{- end -}}
{{ $ref }}{{ with $digest }}@{{ . }}{{ end }}
{{- end -}}

{{- define "tkeeper.image" -}}
{{- $image := deepCopy .Values.image -}}
{{- $repository := printf "quay.io/tkeeper/keeper-%s" .Values.edition -}}
{{- if and (hasPrefix "quay.io/tkeeper/keeper-" $image.repository) (ne $image.repository $repository) -}}
{{- fail "image.repository must match edition. Use recoveryPeers for maintenance" -}}
{{- end -}}
{{- $_ := set $image "repository" ($image.repository | default $repository) -}}
{{- $_ := set $image "tag" ($image.tag | default .Chart.AppVersion) -}}
{{- include "tkeeper.imageRef" (dict "root" . "field" "image" "image" $image) -}}
{{- end -}}

{{- define "tkeeper.recoveryImage" -}}
{{- $image := dict "repository" "quay.io/tkeeper/keeper-recovery" "tag" .Chart.AppVersion -}}
{{- include "tkeeper.imageRef" (dict "root" . "field" "recovery" "image" $image) -}}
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

{{/* Labels selecting a supporting component: hub, keycloak, postgres or setup. Argument: dict "root" "component". */}}
{{- define "tkeeper.componentSelector" -}}
app.kubernetes.io/name: tkeeper
tkeeper.org/cluster: {{ .root.Values.cluster.name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- define "tkeeper.componentLabels" -}}
{{ include "tkeeper.commonLabels" .root }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{/*
Pod securityContext. OpenShift assigns user and group ids itself. Argument: dict "root" "gid" and
optionally "uid"; without it each container runs as its image's numeric user.
*/}}
{{- define "tkeeper.podSecurityContext" -}}
runAsNonRoot: true
{{- if not (eq (include "tkeeper.openshift" .root) "true") }}
{{- with .uid }}
runAsUser: {{ . }}
runAsGroup: {{ $.gid }}
{{- end }}
fsGroup: {{ .gid }}
fsGroupChangePolicy: OnRootMismatch
{{- end }}
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{- define "tkeeper.openshift" -}}
{{- if eq (toString .Values.openshift) "auto" -}}
{{ .Capabilities.APIVersions.Has "security.openshift.io/v1" }}
{{- else -}}
{{ eq (toString .Values.openshift) "true" }}
{{- end -}}
{{- end -}}

{{- define "tkeeper.containerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: [ALL]
{{- end -}}

{{/* --- secrets and identities made by the setup Job */}}

{{- define "tkeeper.bootSecretName" -}}
{{- .Values.bootToken.existingSecret | default (printf "%s-boot" .Values.cluster.name) -}}
{{- end -}}

{{- define "tkeeper.ociSecretName" -}}
{{- .Values.hub.oci.existingSecret | default (printf "%s-oci-pull" .Values.cluster.name) -}}
{{- end -}}

{{/* ConfigMap with the certificates of the internal identities (Hub, Keycloak, Postgres), in every namespace that trusts them. */}}
{{- define "tkeeper.internalTrustName" -}}{{ .Values.cluster.name }}-internal-trust{{- end -}}

{{/* --- Hub, Keycloak and Postgres addresses */}}

{{- define "tkeeper.hubName" -}}{{ .Values.cluster.name }}-hub{{- end -}}
{{- define "tkeeper.keycloakName" -}}{{ .Values.cluster.name }}-keycloak{{- end -}}
{{- define "tkeeper.postgresName" -}}{{ .Values.cluster.name }}-postgres{{- end -}}

{{- define "tkeeper.hubService" -}}{{ include "tkeeper.hubName" . }}.{{ .Release.Namespace }}.svc{{- end -}}
{{- define "tkeeper.keycloakService" -}}{{ include "tkeeper.keycloakName" . }}.{{ .Release.Namespace }}.svc{{- end -}}
{{- define "tkeeper.postgresService" -}}{{ include "tkeeper.postgresName" . }}.{{ .Release.Namespace }}.svc{{- end -}}

{{- define "tkeeper.bundledPostgres" -}}
{{- or (empty .Values.hub.database.url) .Values.keycloak.enabled -}}
{{- end -}}

{{/* Origin people use for Hub: the public host, or the port-forwarded evaluation port. */}}
{{- define "tkeeper.hubOrigin" -}}
{{- if .Values.hub.host -}}
https://{{ .Values.hub.host }}
{{- else -}}
http://localhost:4174
{{- end -}}
{{- end -}}

{{/* host[:port] of Hub's authority registry, as keepers see it and as authority references keep it. */}}
{{- define "tkeeper.ociAuthority" -}}
{{- if .Values.hub.oci.host -}}
{{ .Values.hub.oci.host }}
{{- else -}}
{{ include "tkeeper.hubService" . }}:8443
{{- end -}}
{{- end -}}

{{- define "tkeeper.keycloakOrigin" -}}
{{- if .Values.keycloak.host -}}
https://{{ .Values.keycloak.host }}
{{- else -}}
http://localhost:8180
{{- end -}}
{{- end -}}

{{/* Hosts the edge routes, as a JSON list. */}}
{{- define "tkeeper.publicHosts" -}}
{{- $hosts := list -}}
{{- with .Values.hub.host }}{{ $hosts = append $hosts . }}{{ end -}}
{{- with .Values.hub.oci.host }}{{ $hosts = append $hosts . }}{{ end -}}
{{- if and .Values.keycloak.enabled .Values.keycloak.host }}{{ $hosts = append $hosts .Values.keycloak.host }}{{ end -}}
{{- $hosts | toJson -}}
{{- end -}}

{{/* Namespace of the public certificate: the first Gateway's, or the release namespace for Ingress. */}}
{{- define "tkeeper.certificateNamespace" -}}
{{- if eq .Values.edge.type "gateway" -}}
{{- (first .Values.edge.gateway.parentRefs).namespace | default .Release.Namespace -}}
{{- else -}}
{{- .Release.Namespace -}}
{{- end -}}
{{- end -}}

{{/* DNS names of a supporting component's internal certificate. Argument: dict "root" "name". */}}
{{- define "tkeeper.serviceSans" -}}
{{- $ns := .root.Release.Namespace -}}
{{- list .name (printf "%s.%s" .name $ns) (printf "%s.%s.svc" .name $ns) (printf "%s.%s.svc.cluster.local" .name $ns) | toJson -}}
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

{{/* --- identity providers */}}

{{/*
Every issuer keepers accept, in the order of auth.issuers. Keepers of one cluster must all get the
same list, so subjects and limits agree on every peer. The bundled Keycloak takes the place of an
entry with `bundled: true`, or comes first. Exactly one entry is `hub`: the issuer people sign in
to this Hub with. Returns JSON: {"issuers": [...]}.
Each entry: issuer, preset, keycloakClient, jwksUrl, discoveryUrl, audience, subjectPrefix, limit,
requiredClaims, claims (keeper auth.jwt claims block), first, hub, bundled, where (for messages).
*/}}
{{- define "tkeeper.issuers" -}}
{{- $root := . -}}
{{- $bundled := dict -}}
{{- if .Values.keycloak.enabled -}}
{{- $realm := .Values.keycloak.realm -}}
{{- $internal := printf "https://%s:8443/realms/%s" (include "tkeeper.keycloakService" .) $realm -}}
{{- $bundled = dict
  "issuer" (printf "%s/realms/%s" (include "tkeeper.keycloakOrigin" .) $realm)
  "preset" "keycloak"
  "keycloakClient" "tkeeper"
  "jwksUrl" (printf "%s/protocol/openid-connect/certs" $internal)
  "discoveryUrl" $internal
  "audience" "tkeeper" -}}
{{- end -}}
{{- $entries := list -}}
{{- $placed := false -}}
{{- range $index, $entry := .Values.auth.issuers -}}
{{- $where := printf "auth.issuers[%d]" $index -}}
{{- if and .bundled $root.Values.keycloak.enabled -}}
{{- $entries = append $entries (merge (dict "bundled" true "where" $where) (pick . "subjectPrefix" "limit" "requiredClaims") $bundled) -}}
{{- $placed = true -}}
{{- else -}}
{{- $entries = append $entries (merge (dict "bundled" (.bundled | default false) "where" $where) .) -}}
{{- end -}}
{{- end -}}
{{- if and .Values.keycloak.enabled (not $placed) -}}
{{- $entries = prepend $entries (merge (dict "bundled" true "where" "the bundled Keycloak issuer") $bundled) -}}
{{- end -}}
{{- $hubIssuer := .Values.auth.hubIssuer | default "" -}}
{{- if not $hubIssuer -}}
{{- range $entries }}{{ if and .bundled (not $hubIssuer) }}{{ $hubIssuer = .issuer }}{{ end }}{{ end -}}
{{- end -}}
{{- if and (not $hubIssuer) $entries -}}
{{- $hubIssuer = (first $entries).issuer | default "" -}}
{{- end -}}
{{- $issuers := list -}}
{{- range $index, $entry := $entries -}}
{{- $preset := $entry.preset | default "custom" -}}
{{- $claims := dict -}}
{{- if $entry.claims -}}
{{- $claims = deepCopy $entry.claims -}}
{{- else if eq $preset "entra" -}}
{{- $claims = dict "permissions" (dict "from" (list "roles")) -}}
{{- else if eq $preset "keycloak" -}}
{{- $claims = dict "permissions" (dict "from" (list (printf "/resource_access/%s/roles" ($entry.keycloakClient | default "")))) -}}
{{- else if eq $preset "cognito" -}}
{{- $claims = dict "audience-claim" "client_id" "required" (dict "token_use" "access") "permissions" (dict "from" (list (dict "claim" "cognito:groups" "prefix" ($entry.cognitoGroupPrefix | default "")))) -}}
{{- end -}}
{{- with $entry.requiredClaims }}{{ $_ := set $claims "required" (merge (deepCopy .) ($claims.required | default dict)) }}{{ end -}}
{{- with $entry.limit -}}
{{- $permissions := $claims.permissions | default dict -}}
{{- $_ := set $permissions "limit" . -}}
{{- $_ := set $claims "permissions" $permissions -}}
{{- end -}}
{{- $issuers = append $issuers (dict
  "issuer" ($entry.issuer | default "")
  "preset" $preset
  "keycloakClient" ($entry.keycloakClient | default "")
  "jwksUrl" ($entry.jwksUrl | default "")
  "discoveryUrl" ($entry.discoveryUrl | default $entry.issuer | default "")
  "audience" ($entry.audience | default "tkeeper")
  "subjectPrefix" ($entry.subjectPrefix | default "")
  "limit" ($entry.limit | default list)
  "requiredClaims" ($entry.requiredClaims | default dict)
  "claims" $claims
  "first" (eq $index 0)
  "hub" (eq ($entry.issuer | default "") $hubIssuer)
  "bundled" $entry.bundled
  "where" $entry.where) -}}
{{- end -}}
{{- dict "issuers" $issuers "hubIssuer" $hubIssuer | toJson -}}
{{- end -}}

{{/* True when a keeper or Hub connection leaves the cluster: an external issuer or registry. */}}
{{- define "tkeeper.needsInternet" -}}
{{- $external := .Values.networkPolicy.egress.internet.always -}}
{{- range (include "tkeeper.issuers" . | fromJson).issuers }}{{ if not .bundled }}{{ $external = true }}{{ end }}{{ end -}}
{{- if or .Values.oras.allowedRegistries .Values.hub.oci.host }}{{ $external = true }}{{ end -}}
{{- $external -}}
{{- end -}}

{{- define "tkeeper.waitService" -}}
{{- $target := include "tkeeper.postgresService" .root -}}
{{- if .keycloak -}}
{{- $target = printf "https://%s:8443/realms/%s/protocol/openid-connect/certs" (include "tkeeper.keycloakService" .root) .root.Values.keycloak.realm -}}
{{- end -}}
- name: wait-{{ ternary "keycloak" "postgres" .keycloak }}
  image: {{ include "tkeeper.imageRef" (dict "root" .root "field" "toolsImage" "image" .root.Values.toolsImage) }}
  imagePullPolicy: {{ .root.Values.toolsImage.pullPolicy }}
  command: ["python3", "-I", "-c", {{ .root.Files.Get "files/wait-service.py" | toJson }}, {{ $target | quote }}]
  securityContext:
    {{- include "tkeeper.containerSecurityContext" .root | nindent 4 }}
    {{- if ne (include "tkeeper.openshift" .root) "true" }}
    runAsUser: 185
    {{- end }}
  resources:
    requests: { cpu: 50m, memory: 64Mi }
    limits: { cpu: 50m, memory: 64Mi }
  {{- if .keycloak }}
  volumeMounts:
    - { name: internal-trust, mountPath: /etc/tkeeper/services, readOnly: true }
  {{- end }}
{{- end -}}

{{- define "tkeeper.milliseconds" -}}
{{- $unit := regexFind "[a-z]+$" . -}}
{{- $factor := get (dict "ms" 1 "s" 1000 "m" 60000 "h" 3600000 "d" 86400000) $unit -}}
{{- $amount := int (trimSuffix $unit .) -}}
{{- if or (lt $amount 1) (gt $amount 604800000) -}}
{{- fail "JWKS durations must be positive and at most seven days" -}}
{{- end -}}
{{- mul $amount $factor -}}
{{- end -}}
