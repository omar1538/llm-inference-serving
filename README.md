# llm-inference-serving

Self-hosted LLM inference on Kubernetes: an open-weight model served on CPU with
llama.cpp, behind an authenticated gateway, with Prometheus and Grafana for
monitoring, autoscaling driven by request concurrency, and a load test to measure
what the deployment can actually handle.

No external LLM API is involved. The model weights are downloaded once and
everything runs on your own machine or server.

## Architecture

```mermaid
flowchart LR
    client([Client / Locust]) -->|"POST /v1/chat/completions"| ingress[Traefik ingress]
    ingress --> gateway[Gateway<br/>FastAPI]
    gateway -->|"one connection per request"| svc{{Service: llama}}
    svc --> l1[llama-server<br/>replica 1]
    svc -.-> l2[llama-server<br/>replica 2]
    prom[(Prometheus)] -->|scrape /metrics| gateway
    prom -->|scrape /metrics| l1
    prom -.-> l2
    grafana[Grafana] --> prom
    keda[KEDA] -->|"in-flight requests"| prom
    keda -->|"sets replica count"| svc
```

| Part | What it does |
|---|---|
| `llama-server` | Runs the model (Qwen2.5 1.5B Instruct, 4-bit GGUF) and exposes an OpenAI-compatible API. Each replica generates 4 requests at the same time. |
| Gateway (`gateway/`) | The public entry point. Checks API keys, caps `max_tokens`, refuses requests with a 429 once too many are in flight, and records latency, time to first token and token throughput. |
| Prometheus | Collects metrics from the gateway and from every model replica. Finds pods through the Kubernetes API, so new replicas are picked up automatically. |
| Grafana | One provisioned dashboard: load, latency, throughput, replica count. |
| KEDA | Reads the number of in-flight requests from Prometheus and adds or removes model replicas. |
| Locust (`loadtest/`) | Simulates users that send streaming chat requests and measures what they experience. |

## Repository layout

```
gateway/            FastAPI gateway, tests, Dockerfile
deploy/compose/     docker compose stack (no Kubernetes)
deploy/base/        Kubernetes manifests (kustomize)
deploy/overlays/    local = k3d on a laptop, small = 2-CPU server
loadtest/           Locust scenarios
docs/               server deployment guide
```

## Run it

There are three levels. Each one adds a layer on top of the previous one.

### 1. Docker Compose

Needs Docker. Starts the model, the gateway, Prometheus and Grafana on one machine.

```bash
make compose-up          # first start downloads the model, about 1.1 GB
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer change-me" -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Say hello in five words."}],"max_tokens":32}'
```

Grafana is on http://localhost:3000 (admin / admin), Prometheus on http://localhost:9090.
The key `change-me` comes from `deploy/compose/.env`.

### 2. Local Kubernetes with k3d

Needs Docker, [k3d](https://k3d.io), kubectl and make. Use a machine with at least
4 CPU cores available to Docker.

```bash
make cluster     # single-node k3s cluster inside Docker
make image       # build the gateway image and load it into the cluster
make keda        # install the autoscaler
make secrets     # generate the API key and the Grafana password
make deploy      # deploy everything and wait for the model to load
make smoke       # one request through the ingress
```

Then, in separate terminals:

```bash
make grafana     # dashboard on http://localhost:3000
make watch       # live view of replicas and the autoscaler
make loadtest    # 10-minute stepped load test
```

### 3. A real server

See [docs/deploy-server.md](docs/deploy-server.md). The same manifests run on any
Linux server with k3s. `deploy/overlays/small` fits a 2-CPU machine.

## Using the API

The gateway accepts the OpenAI chat completions format, so the official client works:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8080/v1", api_key="<your key>")
stream = client.chat.completions.create(
    model="qwen2.5-1.5b-instruct",
    messages=[{"role": "user", "content": "Explain what a load balancer does."}],
    stream=True,
)
for chunk in stream:
    print(chunk.choices[0].delta.content or "", end="")
```

## How autoscaling works

CPU usage is the usual autoscaling signal, and it is useless here: a model running
on CPU uses all of its cores from the first request, whether one user is waiting
or twenty.

What changes with load is how many requests are in flight. One replica generates 4
requests in parallel and queues the rest, so once more than 4 are in flight users
start to wait. The gateway exports that number as `gateway_inflight_requests`, and
KEDA keeps

```
replicas = ceil(in-flight requests / 4)
```

between 1 and `maxReplicaCount`. Scale-up is immediate, scale-down waits for two
quiet minutes. The rule lives in [deploy/base/autoscaling.yaml](deploy/base/autoscaling.yaml).

When demand exceeds what the maximum number of replicas can queue (`MAX_INFLIGHT`),
the gateway answers 429 with a `Retry-After` header instead of letting latency grow
without limit.

## Load testing

```bash
make loadtest
# or directly, against any deployment:
LLM_API_KEY=<key> locust -f loadtest/ramp.py --host http://<server> --headless
```

The default scenario runs 2, then 6, then 14, then 2 simulated users. It reports
time to first token, full response time, tokens per second and the share of
requests rejected with 429, and writes CSV and HTML reports to `loadtest/results/`.

`loadtest/locustfile.py` can also be run on its own with a fixed number of users
(`-u 8 -r 2 -t 2m`).

## Results

Measured on 2026-11-19 with the Docker Compose stack: Intel Core i7-13700H
(14 cores / 20 threads), Docker Desktop on Windows 11 with ~11.5 GB for Docker.
Model: Qwen2.5-1.5B-Instruct Q4_K_M on CPU, 1 llama-server replica, 4 parallel
slots, 8 CPU threads (`LLAMA_THREADS=8`), `max_tokens` 128, `MAX_INFLIGHT` 8.
Each scenario ran for 2 minutes (`locustfile.py`, `-u N -t 2m`); the raw reports
are written to `loadtest/results/`, which is gitignored. Latency columns only
count requests that got an answer.

| Scenario | Replicas | Time to first token p50 / p95 | Full response p95 | Tokens / s | Rejected (429) |
|---|---|---|---|---|---|
| 2 users | 1 | 0.23 s / 1.1 s | 9.8 s | 25.5 | 0 |
| 6 users | 1 | 4.2 s / 9.4 s | 23 s | 36.3 | 0 |
| 14 users | 1 | 14 s / 18 s | 32 s | 30.9 | 319 of 353 attempts |

What the numbers show:

- One replica tops out at roughly 30–36 generated tokens per second in total.
  With 2 users, each answer streams at about 16 tokens/s and the first word
  appears in a quarter of a second.
- At 6 users there are more requests than slots (4), so some wait in the queue
  and time to first token rises to several seconds.
- At 14 users the gateway's limit kicks in: once 8 requests are running or
  queued, new ones get a 429 in about 20 ms instead of waiting. The requests
  that are accepted still finish in about 30 s. Without the limit (an earlier
  run with `MAX_INFLIGHT` 24 and 2 threads), time to first token at 14 users
  reached 40 s p50 and 56 s p95, with nobody turned away. Rejected users retry
  after 1–3 s, so the 429 count is attempts, not people.
- Each run completed 26–37 requests, so the p95 values are rough.
- Spreading this load over more replicas is the job of the autoscaler; see
  [How autoscaling works](#how-autoscaling-works).

## Design notes

- **Concurrency-based scaling.** Explained above. The threshold equals the number
  of parallel slots per replica, so "one more replica" means "one more set of slots".
- **No keep-alive between gateway and model.** A Kubernetes Service balances per
  TCP connection, not per request. With pooled connections, a replica added by the
  autoscaler would receive no traffic. The gateway opens one connection per
  request; the cost is about a millisecond against seconds of generation.
- **Backpressure at the gateway.** A bounded number of in-flight requests and a
  fast 429 beyond it keep waiting time predictable.
- **Client disconnects free the slot.** If a client goes away mid-answer, the
  gateway closes the backend connection and llama-server stops generating.
- **Usage accounting without changing the stream.** The gateway asks the backend
  for token usage on every streaming request and removes that chunk again when
  the client did not ask for it.
- **Model on a shared volume.** The first pod downloads the weights; pods added
  later mount the same volume and are ready in seconds instead of minutes.
- **Prometheus scoped to its namespace.** It can list pods in `llm-serving` and
  nothing else in the cluster.

## Limits

- **Single node.** All replicas share the CPUs of one machine. The autoscaling
  loop is real, but a second replica only adds capacity if the node has idle
  cores for it. Real elasticity needs more nodes.
- **HTTP only.** There is no TLS, so the API key crosses the network in clear
  text. A public deployment needs a domain and a certificate in front.
- **Random load balancing.** The Service picks a replica at random, not the least
  busy one.
- **One gateway replica.** The in-flight counter lives in the gateway process.
- **Rolling model-server image tag.** `ghcr.io/ggml-org/llama.cpp:server` moves.
  Pin a build before comparing numbers across runs.

## Development

```bash
make test    # gateway tests, run against a mock model server over real sockets
make lint
```

CI (GitHub Actions) runs the linter, the tests, a short load-test run against the
mock backend, validates all Kubernetes manifests, and publishes the gateway image
for amd64 and arm64.

## License

MIT. The model weights are downloaded from Hugging Face and have their own
license (see the model card).
