#!/usr/bin/env bash
#
# Automated experiment driver for:
#   "The Impact of Istio Service Mesh on P99 Inter-Service Latency in
#    GitOps Deployed Kubernetes Microservices Under Increasing Load"
#
# Runs the full matrix:  {mesh off, mesh on} x {100, 250, 500 users} x N repeats
#
# The load generator runs INSIDE the cluster, in its own namespace with sidecar
# injection disabled, and targets productpage.default.svc.cluster.local:9080.
# This removes `kubectl port-forward` and the laptop's network path from the
# measurement, so what is measured is in-cluster inter-service latency.
#
# Usage:
#   chmod +x run_experiment.sh
#   ./run_experiment.sh                       # full matrix, 3 repeats
#   USERS_LIST="250 500" ./run_experiment.sh  # only the new load levels
#   REPEATS=1 ./run_experiment.sh             # quick smoke test first
#
set -euo pipefail

# ---------------------------------------------------------------- configuration
APP_NS="${APP_NS:-default}"            # namespace Bookinfo is deployed in
LOAD_NS="${LOAD_NS:-loadtest}"         # namespace for the generator (no sidecar)
TARGET_HOST="${TARGET_HOST:-http://productpage.${APP_NS}.svc.cluster.local:9080}"

USERS_LIST="${USERS_LIST:-100 250 500}"
MESH_STATES="${MESH_STATES:-off on}"
REPEATS="${REPEATS:-3}"

SPAWN_RATE="${SPAWN_RATE:-10}"         # users spawned per second
RAMP_PAD="${RAMP_PAD:-30}"             # seconds of ramp-up discarded in analysis
STEADY="${STEADY:-180}"                # seconds of steady-state measurement

LOCUST_IMAGE="${LOCUST_IMAGE:-locustio/locust:latest}"
OUTDIR="${OUTDIR:-results}"

RUN_TIME=$(( RAMP_PAD + STEADY ))

# ---------------------------------------------------------------------- helpers
log() { printf '\n\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[warn]\033[0m %s\n' "$*"; }

require() {
  command -v "$1" >/dev/null 2>&1 || { echo "missing required command: $1" >&2; exit 1; }
}

# Flip sidecar injection for the application namespace and recycle the pods.
#
# NOTE: pods are deleted rather than `kubectl rollout restart`-ed on purpose.
# A rollout restart stamps an annotation onto the Deployment pod template,
# which ArgoCD auto-sync sees as drift and may revert mid-experiment. Deleting
# pods leaves the declared manifest untouched, so the GitOps desired state and
# the live state stay in agreement.
set_mesh() {
  local state="$1" label
  case "$state" in
    on)  label="enabled"  ;;
    off) label="disabled" ;;
    *)   echo "unknown mesh state: $state" >&2; exit 1 ;;
  esac

  log "Setting istio-injection=${label} on namespace ${APP_NS}"
  kubectl label namespace "$APP_NS" "istio-injection=${label}" --overwrite

  log "Recycling Bookinfo pods"
  kubectl delete pods --all -n "$APP_NS" --wait=false >/dev/null
  sleep 10
  kubectl wait --for=condition=Ready pods --all -n "$APP_NS" --timeout=420s

  # Settle time: let Envoy finish its first xDS sync and the JVM/Python
  # workers warm up before any traffic is applied.
  log "Settling for 60s"
  sleep 60

  log "Pod state after mesh=${state} (expect 2/2 when on, 1/1 when off)"
  kubectl get pods -n "$APP_NS" -o wide
}

# Launch one Locust run as a pod, wait for it, copy the CSVs out, delete the pod.
run_one() {
  local mesh="$1" users="$2" rep="$3"
  local tag="mesh-${mesh}_users-${users}_run-${rep}"
  local pod="locust-${mesh}-${users}-${rep}"
  local dest="${OUTDIR}/${tag}"

  mkdir -p "$dest"
  log "RUN ${tag}  (${users} users, ramp ${SPAWN_RATE}/s, ${RUN_TIME}s total)"

  kubectl delete pod "$pod" -n "$LOAD_NS" --ignore-not-found >/dev/null 2>&1

  cat <<YAML | kubectl apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata:
  name: ${pod}
  namespace: ${LOAD_NS}
  annotations:
    sidecar.istio.io/inject: "false"
  labels:
    role: load-generator
spec:
  restartPolicy: Never
  containers:
    - name: locust
      image: ${LOCUST_IMAGE}
      workingDir: /results
      env:
        - name: RAW_CSV
          value: /results/raw_response_times.csv
      command: ["/bin/sh", "-c"]
      args:
        - |
          locust --version > /results/locust_version.txt 2>&1
          locust \
            -f /mnt/locust/locustfile.py \
            --headless \
            --host '${TARGET_HOST}' \
            --users ${users} \
            --spawn-rate ${SPAWN_RATE} \
            --run-time ${RUN_TIME}s \
            --csv /results/locust \
            --csv-full-history \
            --only-summary \
            --exit-code-on-error 0 \
            > /results/locust_stdout.log 2>&1
          echo "locust exited $?" >> /results/locust_stdout.log
          # Signal completion, then stay alive so the driver can read the
          # files out. kubectl cannot read from a terminated container, so the
          # pod must remain Running until retrieval finishes.
          touch /results/DONE
          sleep 3600
      resources:
        requests:
          cpu: "800m"
          memory: "1Gi"
        limits:
          cpu: "1500m"
          memory: "2Gi"
      volumeMounts:
        - name: locustfile
          mountPath: /mnt/locust
        - name: results
          mountPath: /results
  volumes:
    - name: locustfile
      configMap:
        name: locustfile
    - name: results
      emptyDir: {}
YAML

  kubectl wait --for=condition=Ready "pod/${pod}" -n "$LOAD_NS" --timeout=180s >/dev/null

  # Wait for the DONE marker written by the container once Locust exits.
  local deadline=$(( RUN_TIME + 240 ))
  local waited=0 done_flag="no"
  while [ "$waited" -lt "$deadline" ]; do
    if kubectl exec "$pod" -n "$LOAD_NS" -- test -f /results/DONE >/dev/null 2>&1; then
      done_flag="yes"; break
    fi
    sleep 10
    waited=$(( waited + 10 ))
  done
  log "pod ${pod} run finished in ~${waited}s (done=${done_flag})"
  [ "$done_flag" = "no" ] && warn "DONE marker never appeared for ${pod}"

  # Read each file out with `cat` over exec. This avoids `kubectl cp`, which
  # needs tar in the image AND a container that is still running; the previous
  # version copied after the pod had terminated and silently retrieved nothing.
  for f in raw_response_times.csv locust_stats.csv locust_stats_history.csv \
           locust_failures.csv locust_version.txt locust_stdout.log; do
    if kubectl exec "$pod" -n "$LOAD_NS" -- test -f "/results/${f}" >/dev/null 2>&1; then
      kubectl exec "$pod" -n "$LOAD_NS" -- cat "/results/${f}" > "${dest}/${f}" 2>/dev/null \
        && echo "    retrieved ${f} ($(wc -l < "${dest}/${f}" | tr -d ' ') lines)" \
        || warn "read failed: ${f}"
    else
      warn "${f} not present in pod"
    fi
  done

  # Fail loudly rather than silently producing an unusable results tree.
  if [ ! -s "${dest}/raw_response_times.csv" ]; then
    warn "NO RAW SAMPLES for ${tag} -- check ${dest}/locust_stdout.log"
    kubectl logs "$pod" -n "$LOAD_NS" --tail=40 > "${dest}/pod_logs.txt" 2>&1 || true
  fi

  # Record the resource footprint of the generator so that a saturated
  # generator can be ruled out as the cause of any latency increase.
  kubectl top pod "$pod" -n "$LOAD_NS" > "${dest}/generator_top.txt" 2>&1 || \
    echo "kubectl top unavailable; use Grafana for generator CPU" > "${dest}/generator_top.txt"
  kubectl top pods -n "$APP_NS" > "${dest}/app_top.txt" 2>/dev/null || true
  kubectl get pods -n "$APP_NS" -o wide > "${dest}/app_pods.txt" 2>/dev/null || true

  kubectl delete pod "$pod" -n "$LOAD_NS" --wait=false >/dev/null 2>&1 || true

  # Cool-down so queues drain before the next run starts.
  sleep 45
}

# ------------------------------------------------------------------------- main
require kubectl

log "Pre-flight"
kubectl cluster-info | head -3
kubectl get nodes -o wide
kubectl get pods -n "$APP_NS"

log "Preparing load-generator namespace ${LOAD_NS} (injection disabled)"
kubectl create namespace "$LOAD_NS" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
kubectl label namespace "$LOAD_NS" istio-injection=disabled --overwrite >/dev/null

log "Publishing locustfile.py as a ConfigMap"
[ -f locustfile.py ] || { echo "locustfile.py not found in $(pwd)" >&2; exit 1; }
kubectl create configmap locustfile \
  --from-file=locustfile.py=locustfile.py \
  -n "$LOAD_NS" --dry-run=client -o yaml | kubectl apply -f - >/dev/null

mkdir -p "$OUTDIR"

# Capture the environment once, for the Implementation section of the report.
{
  echo "timestamp: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "kubectl version:"; kubectl version 2>/dev/null || true
  echo "istioctl version:"; istioctl version 2>/dev/null || echo "istioctl not on PATH"
  echo "nodes:"; kubectl get nodes -o wide 2>/dev/null
  echo "argocd apps:"; kubectl get applications -n argocd 2>/dev/null || true
  echo "config: users=[${USERS_LIST}] repeats=${REPEATS} spawn=${SPAWN_RATE}/s"
  echo "        ramp_pad=${RAMP_PAD}s steady=${STEADY}s run_time=${RUN_TIME}s"
  echo "        target=${TARGET_HOST} image=${LOCUST_IMAGE}"
} > "${OUTDIR}/environment.txt"

for mesh in $MESH_STATES; do
  set_mesh "$mesh"
  for users in $USERS_LIST; do
    for rep in $(seq 1 "$REPEATS"); do
      run_one "$mesh" "$users" "$rep"
    done
  done
done

log "Done. Results in ${OUTDIR}/"
find "$OUTDIR" -name 'raw_response_times.csv' | sort
