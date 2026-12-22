# Example Kubernetes deployment

Example manifests for a single-replica deployment of `offer-watcher`.

Image: build and push your own image and update `deployment.yaml` accordingly
(`ghcr.io/your-org/offer-watcher:latest` is a placeholder).

The image runs `watcher serve --roles all`, which applies Alembic migrations
to the configured database on startup before starting the scraper, reviewer,
notifier and web workers. The deployment uses `Recreate` so only one process
ticks/claims offers at a time.

## Apply

```bash
kubectl apply -f deploy/k8s/namespace.yaml
kubectl apply -f deploy/k8s/configmap.yaml

# Copy example-values.yaml and replace the placeholder values with real secrets.
kubectl apply -f deploy/k8s/example-values.yaml

kubectl apply -f deploy/k8s/deployment.yaml
kubectl apply -f deploy/k8s/service.yaml
kubectl apply -f deploy/k8s/ingress.yaml
kubectl apply -f deploy/k8s/servicemonitor.yaml   # optional (Prometheus Operator)
```

`configmap.yaml` contains example `app.yaml` and `lego-vintage.yaml` payloads
(disabled watcher with a dry-run notifier). Adjust them for your deployment and
set the LiteLLM base URL, watcher queries, AI models and Slack channel.

History UI: `offers.example.com` (adjust host/TLS in `ingress.yaml`).
Metrics: `/metrics` on service port 80; probes `/healthz`, `/readyz`.

## Post-deploy checks

```bash
kubectl -n offer-watcher rollout status deploy/offer-watcher
kubectl -n offer-watcher logs deploy/offer-watcher -f
kubectl -n offer-watcher port-forward svc/offer-watcher 8000:80 &
curl -s http://127.0.0.1:8000/healthz
curl -s http://127.0.0.1:8000/readyz
curl -s http://127.0.0.1:8000/metrics | grep -E 'watcher_(scrapes_total|queue_depth|review_verdicts_total|notifications_total)'
```
