# Troubleshooting

Problems met while building and running the experiment, and their fixes.

### Pods stay at 1/1 after enabling injection

The `istio-injection` label only applies to newly created pods. Delete the
pods and wait for them to be Ready:

```bash
kubectl delete pods --all -n default
kubectl wait --for=condition=Ready pods --all -n default --timeout=420s
```

### The Locust pod cannot reach the application

Check that the service name resolves from inside the cluster:

```bash
kubectl run -n loadtest tmp --rm -it --image=busybox --restart=Never -- \
  wget -qO- http://productpage.default.svc.cluster.local:9080/productpage | head
```

### Results are implausibly slow at high concurrency

Check whether load was driven through `kubectl port-forward`. It tunnels all
traffic through a single user-space proxy on the client machine and becomes
the bottleneck well before 500 users. Use the in-cluster generator in
`run_experiment.sh` instead.

### Pods revert to an unexpected state mid-experiment

ArgoCD self-heal is undoing an imperative change to a Deployment. Recycle
pods by deleting them rather than editing the Deployment or using
`kubectl rollout restart`.

### ImagePullBackOff on the Locust pod

Pin `LOCUST_IMAGE` to a tag that exists:

```bash
LOCUST_IMAGE=locustio/locust:2.32.4 ./run_experiment.sh
```

### `kubectl top` reports nothing

`metrics-server` was not working on the cluster used here, so
`generator_top.txt` may only contain a note. Use Grafana (container CPU from
cAdvisor via Prometheus) to confirm the generator was not saturated.

### No raw samples for a run

The driver warns `NO RAW SAMPLES` and saves the last 40 lines of the pod log
to `pod_logs.txt` in that run's folder. The usual causes are a Locust image
that fails to start or a run that never wrote its `DONE` marker before the
deadline.
