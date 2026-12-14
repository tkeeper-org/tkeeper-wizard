#!/usr/bin/env bash
# The deployment package supplies steps.sh and values.yaml next to this file.
set +x
set -euo pipefail
umask 077
cd "$(dirname "$0")"

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

confirm() {
    local answer
    printf '%s [y/N] ' "$1" >&2
    IFS= read -r answer || fail 'No answer received.'
    [[ "$answer" == [yY] || "$answer" == yes ]]
}

# steps.sh declares numbered functions. Never evaluate text from the progress file.
count=0
add() {
    count=$((count + 1))
    mode[count]=$1
    probe[count]=$2
    title[count]=$3
    note[count]=$4
    gate[count]=$5
}

[[ -r steps.sh ]] || fail 'Extract the whole ZIP before running commands.sh.'
source ./steps.sh

list_steps() {
    printf '%s\n' "$package" 'bash commands.sh check      Check this cluster without installing' \
        'bash commands.sh install    Start or resume installation' \
        'bash commands.sh N          Run only step N, without saving progress' ''
    for ((i=1; i<=count; i++)); do
        printf '%2d  %-12s %s\n' "$i" "${mode[i]}" "${title[i]}"
    done
}

# Pin both clients to the context shown to the operator, including after a pause.
kubectl() { command kubectl --context "$context" "$@"; }
helm() { command helm --kube-context "$context" "$@"; }

target() {
    context=$(command kubectl config current-context)
    [[ -n "$context" ]] || fail 'Select a Kubernetes context first.'
    server=$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')
    uid=$(kubectl get namespace kube-system -o jsonpath='{.metadata.uid}')
    [[ -n "$server" && -n "$uid" ]] || fail 'Could not identify the target cluster.'
    printf '%s\nContext  %s\nServer   %s\n' "$package" "$context" "$server"
}

# A failed lookup is an error. Only a successful empty result means absent.
inspect() {
    local value
    skip=false
    reuse=''
    case "$1" in
        namespace/*|csidriver/*)
            value=$(kubectl get "$1" --ignore-not-found -o name)
            if [[ -n "$value" ]]; then
                printf 'Already present · %s\n' "$value"
                skip=true
            fi ;;
        tls-files)
            [[ -s hub.crt && -s hub.key ]] || fail 'Put your certificate chain in hub.crt and its private key in hub.key in this folder.' ;;
        gateway-api)
            value=$(kubectl get crd gateways.gateway.networking.k8s.io --ignore-not-found \
                -o 'jsonpath={.metadata.annotations.gateway\.networking\.k8s\.io/bundle-version}{" "}{.metadata.name}')
            gateway_api=true
            if [[ -n "$value" ]]; then
                [[ "$value" =~ ^v?1\.([0-9]+)\. ]] && (( BASH_REMATCH[1] >= 6 )) ||
                    fail "Check the installed Gateway API version ($value). Envoy needs v1.6 or later."
                printf 'Keeping Gateway API %s. Only Envoy CRDs will be applied.\n' "${value%% *}"
                gateway_api=false
            fi ;;
        envoy|cert-manager)
            local ns=envoy-gateway-system name=envoy-gateway
            if [[ "$1" == cert-manager ]]; then ns=cert-manager; name=cert-manager; fi
            value=$(kubectl get deployment "$name" -n "$ns" --ignore-not-found -o name)
            if [[ -n "$value" ]]; then
                reuse="$ns/$name"
                printf 'Found %s. Verify compatibility before reusing it.\n' "$reuse"
            fi ;;
        eks-wait)
            value=$(kubectl get nodes -l tkeeper.org/pool=keeper -o name)
            if [[ -n "$value" ]]; then
                local managed
                managed=$(kubectl get nodes -l eks.amazonaws.com/nodegroup=tkeeper-keeper -o name)
                if [[ -z "$managed" ]]; then skip=true; fi
            fi ;;
        pool)
            value=$(kubectl get nodes -l tkeeper.org/pool=keeper -o name)
            if [[ -n "$value" ]]; then
                reuse="keeper pool ($value)"
                printf 'Found %s. Check capacity, zones and taints.\n' "$reuse"
            fi ;;
        ''|ask|exchange|dns) ;;
        *) fail "Unknown prerequisite check: $1" ;;
    esac
}

preflight() {
    local tool i installed
    for tool in "${tools[@]}"; do
        type -P "$tool" >/dev/null || fail "Install $tool and try again."
    done
    [[ -s values.yaml ]] || fail 'Missing values.yaml. Extract the whole ZIP.'
    target
    load_progress
    helm version --short
    kubectl auth can-i create deployments.apps -n "$namespace" --quiet ||
        fail "Check permission to create deployments in $namespace."
    if [[ ! -f "$progress" ]]; then
        installed=$(helm list -n "$namespace" --short --filter "^$release$")
        [[ -z "$installed" ]] || fail "Release $release already exists in $namespace. Use the original package or the upgrade instructions."
    fi
    preview >/dev/null
    for ((i=next; i<=count; i++)); do
        [[ "${mode[i]}" == install ]] || continue
        inspect "${probe[i]}"
    done
    printf 'Checked tools, cluster access and chart values.\n'
}

progress=.tkeeper-progress
load_progress() {
    identity=$({ printf '%s\n' "$context" "$server" "$uid"; cat steps.sh; } | cksum)
    next=1
    if [[ -f "$progress" ]]; then
        local saved
        { IFS= read -r saved && IFS= read -r next && IFS= read -r previous; } < "$progress" ||
            fail 'Cannot read installation progress. Check the original package.'
        [[ "$saved" == "$identity" ]] || fail 'The cluster, context or plan changed. Resume in the original folder and context.'
        [[ "$next" =~ ^[1-9][0-9]*$ ]] && (( next <= count + 1 )) || fail 'Invalid installation progress.'
    fi
}

save_progress() {
    local tmp checksum
    checksum=$(cksum < values.yaml)
    tmp=$(mktemp .tkeeper-progress.XXXXXX)
    printf '%s\n%s\n%s\n' "$identity" "$1" "$checksum" > "$tmp"
    mv -f "$tmp" "$progress"
    previous=$checksum
}

execute() {
    local n=$1
    printf '\n[%s] %s\n' "$n" "${title[n]}"
    if [[ -n "${note[n]}" ]]; then printf '%s\n' "${note[n]}"; fi
    inspect "${probe[n]}"
    if [[ "${probe[n]}" == dns ]]; then
        "step_$n"
        printf '\n'
    fi
    if [[ -n "${gate[n]}" ]]; then
        printf '%s\n' "${gate[n]}"
        confirm 'Ready to continue?' || fail 'Paused.'
    fi
    if [[ "$skip" == true || "${probe[n]}" == dns ]]; then return; fi
    if [[ -n "$reuse" ]]; then
        confirm "Reuse $reuse and skip this step?" || fail 'Stopped. Check the existing installation before continuing.'
        return
    fi
    if [[ "${probe[n]}" == ask ]] && confirm 'Skip this step because it is already configured?'; then return; fi
    if [[ "${probe[n]}" == exchange ]]; then
        [[ -z "${previous:-}" || "$(cksum < values.yaml)" != "$previous" ]] ||
            fail 'Replace values.yaml with the file from /deploy/exchange before retrying.'
    fi
    "step_$n"
}

finish() {
    local i
    printf '\nInstallation steps complete.\n'
    for ((i=1; i<=count; i++)); do
        if [[ "${mode[i]}" == terminal ]]; then
            printf 'Keep running in a separate terminal · bash commands.sh %s\n' "$i"
        fi
    done
    printf '\n%s\n' "$handoff"
}

unlock() {
    rmdir .tkeeper-lock
    if [[ -n "${running:-}" ]]; then
        printf 'Stopped at step %s. Check its result, then rerun bash commands.sh install.\n' "$running" >&2
    fi
}

install() {
    local n
    mkdir .tkeeper-lock 2>/dev/null || fail 'Installation locked. Check for another installer before removing .tkeeper-lock.'
    trap unlock EXIT
    running=''
    preflight
    if (( next > count )); then finish; return; fi
    confirm "Continue from step $next on $context? Review cloud costs and permissions in checklist.md first." || fail 'Cancelled.'
    if [[ ! -f "$progress" ]]; then save_progress 1; fi
    for ((n=next; n<=count; n++)); do
        case "${mode[n]}" in
            install)
                running=$n
                execute "$n" ;;
            optional) printf 'Optional · bash commands.sh %s · %s\n' "$n" "${title[n]}" ;;
            terminal|maintenance) break ;;
            *) fail "Unknown step type: ${mode[n]}" ;;
        esac
        save_progress "$((n + 1))"
        running=''
    done
    save_progress "$((count + 1))"
    finish
}

case "${1:-}" in
    ''|list) list_steps ;;
    check) preflight ;;
    install) install ;;
    *)
        [[ "$1" =~ ^[1-9][0-9]*$ ]] && (( $1 <= count )) || fail 'Use check, install, list or a step number.'
        context=$(command kubectl config current-context)
        execute "$1" ;;
esac
