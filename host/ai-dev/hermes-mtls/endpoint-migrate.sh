#!/usr/bin/env bash
# Run under the existing trusted owner kubecontext. No credential bootstrap.
set -euo pipefail
umask 077
[[ $# == 1 && $1 =~ ^(dry-run|migrate|check|replace-missing)$ ]]
: "${HOMELAB_CONTEXT:?}" "${HOMELAB_API:?}" "${ORIGINAL_RECEIPT:?}" "${NEW_RECEIPT_DIR:?}"
old=$(realpath -- "$ORIGINAL_RECEIPT")
[[ -f "$old" && "$NEW_RECEIPT_DIR" = /* && "$(dirname "$old")" != "$NEW_RECEIPT_DIR" ]]
k=(kubectl --context "$HOMELAB_CONTEXT" --request-timeout=10s)
[[ $("${k[@]}" config view --minify -o jsonpath='{.clusters[0].cluster.server}') == "$HOMELAB_API" ]]
ns=hermes-webapp
name=hermes-webapp-ai-dev
obj=endpointslice.discovery.k8s.io/$name
url=/apis/discovery.k8s.io/v1/namespaces/$ns/endpointslices/$name
orig=$(jq -er --arg ctx "$HOMELAB_CONTEXT" --arg api "$HOMELAB_API" --arg path "$url" 'select(.context==$ctx and .api==$api and .object==$path) | .uid | select(type=="string" and length>0)' "$old")
old_hash=$(sha256sum < "$old" | cut -d' ' -f1)
get() { "${k[@]}" -n "$ns" get "$obj" -o json; }
projection='(.apiVersion=="discovery.k8s.io/v1" and .kind=="EndpointSlice" and .metadata.name=="hermes-webapp-ai-dev" and .metadata.namespace=="hermes-webapp" and .addressType=="IPv4" and .metadata.labels["kubernetes.io/service-name"]=="hermes-webapp" and .metadata.labels["endpointslice.kubernetes.io/managed-by"]=="homelab-gitops" and .metadata.deletionTimestamp==null and .endpoints==[{addresses:["192.168.122.10"],conditions:{ready:true}}])'
shape() { jq -e --arg n "$1" --argjson p "$2" --arg uid "$3" "$projection and .ports==[{name:\$n,port:\$p,protocol:\"TCP\"}] and (\$uid==\"\" or .metadata.uid==\$uid)" >/dev/null; }
receipt() {
  local uid=$1
  jq -n --arg api "$HOMELAB_API" --arg ctx "$HOMELAB_CONTEXT" --arg obj "$url" --arg uid "$uid" --arg orig "$orig" --arg base "$old_hash" \
    '{api:$api,context:$ctx,object:$obj,uid:$uid,priorUid:$orig,priorReceiptSHA256:$base,endpointPort:9443}' > "$NEW_RECEIPT_DIR/receipt.json"
}
if [[ $1 == check ]]; then
  readback_uid=$(jq -er --arg api "$HOMELAB_API" --arg ctx "$HOMELAB_CONTEXT" --arg obj "$url" --arg base "$old_hash" --arg p "$orig" 'select(.api==$api and .context==$ctx and .object==$obj and .priorReceiptSHA256==$base and .priorUid==$p and .endpointPort==9443) | .uid | select(type=="string" and length>0)' "$NEW_RECEIPT_DIR/receipt.json")
  get | shape https 9443 "$readback_uid"; printf 'PASS: live TLS endpoint UID=%s\n' "$readback_uid"; exit
fi
if [[ $1 == replace-missing ]]; then
  : "${APPROVE_NEW_UID:?Explicit owner approval is required for a replacement}"
  [[ "$APPROVE_NEW_UID" == yes ]]
  [[ -z $("${k[@]}" -n "$ns" get "$obj" --ignore-not-found -o name) ]]
  manifest="$(dirname -- "$0")/endpoint-tls.yaml"
  [[ $(sha256sum < "$manifest" | cut -d' ' -f1) == b53a963e00dd5a96217cc8bd5be3cee8a15eb3007bcf46e3a8eef546c2cffa91 ]]
  "${k[@]}" -n "$ns" create --dry-run=server -f "$manifest" -o json | shape https 9443 ''
  mkdir -m 700 -- "$NEW_RECEIPT_DIR"
  "${k[@]}" -n "$ns" create -f "$manifest" -o json > "$NEW_RECEIPT_DIR/mutation.json"
  uid=$(jq -er '.metadata.uid | select(type=="string" and length>0)' "$NEW_RECEIPT_DIR/mutation.json")
  [[ "$uid" != "$orig" ]]
  receipt "$uid"
  shape https 9443 "$uid" < "$NEW_RECEIPT_DIR/mutation.json"
  get | shape https 9443 "$uid"
  printf 'PASS: replacement TLS endpoint UID=%s (original receipt preserved)\n' "$uid"; exit
fi
live=$(get)
shape http 9120 "$orig" <<< "$live"
rv=$(jq -er '.metadata.resourceVersion | select(type=="string" and length>0)' <<< "$live")
patch=$(jq -nc --arg u "$orig" --arg r "$rv" '[
  {op:"test",path:"/metadata/uid",value:$u},{op:"test",path:"/metadata/resourceVersion",value:$r},
  {op:"test",path:"/ports",value:[{name:"http",port:9120,protocol:"TCP"}]},
  {op:"replace",path:"/ports",value:[{name:"https",port:9443,protocol:"TCP"}]}]')
"${k[@]}" -n "$ns" patch "$obj" --dry-run=server --type=json -p "$patch" -o json | shape https 9443 "$orig"
get | shape http 9120 "$orig"
if [[ $1 == dry-run ]]; then printf 'PASS: server dry-run; original UID still has old port\n'; exit; fi
mkdir -m 700 -- "$NEW_RECEIPT_DIR"
"${k[@]}" -n "$ns" patch "$obj" --type=json -p "$patch" -o json > "$NEW_RECEIPT_DIR/mutation.json"
receipt "$orig"
shape https 9443 "$orig" < "$NEW_RECEIPT_DIR/mutation.json"
get | shape https 9443 "$orig"
printf 'PASS: changed endpoint in place, UID=%s (original receipt preserved)\n' "$orig"
