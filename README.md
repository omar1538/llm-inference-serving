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
(`-u 8 -r 2 -t 2m`). `loadtest/compose_bench.sh` produces the Compose tables
below: for each thread count it restarts llama-server, times the first request,
warms up, and runs the locustfile at 1, 2, 4, 8 and 16 users.

## Results

### Setup

| | |
|---|---|
| CPU | Intel Core i7-13700H: 14 cores (6 performance + 8 efficiency), 20 logical processors |
| Memory | 23.6 GB in the laptop; Docker Desktop (WSL 2) sees 20 CPUs and 11.5 GB |
| OS | Windows 11 Pro, Docker Desktop on WSL 2 |
| Model | Qwen2.5-1.5B-Instruct, GGUF Q4_K_M, on CPU |
| Server | llama.cpp `llama-server` build b12464 (`server-b12464`), 4 parallel slots, 8192-token context |
| Gateway | `MAX_INFLIGHT` 8 (4 generating + 4 queued, then 429) |
| Load | `loadtest/compose_bench.sh`: `locustfile.py`, streaming, `max_tokens` 128, 10 prompts, each user waits 1–3 s between requests, 2 minutes per row after 3 warm-up requests |

Measured on 2026-12-02 with the Docker Compose stack (1 model replica), on mains
power, once with 2 CPU threads and once with 6 (one per performance core). Latency columns only
count requests that got an answer; a 429 takes about 20 ms and is counted
separately. Rejected users retry after 1–3 s, so the 429 share is a share of
attempts, not of people. Summaries and per-run CSVs are in
[docs/results/compose/](docs/results/compose/).

**2 threads**

| Users | Answered | Time to first token p50 / p95 | Full response p95 | Tokens / s (total) | Rejected (429) |
|---|---|---|---|---|---|
| 1 | 8 | 0.45 s / 0.63 s | 21 s | 8.4 | 0 |
| 2 | 12 | 0.61 s / 3.2 s | 25 s | 12.7 | 0 |
| 4 | 18 | 0.39 s / 1.9 s | 27 s | 17.9 | 0 |
| 8 | 24 | 18 s / 20 s | 39 s | 23.7 | 0 |
| 16 | 26 | 18 s / 23 s | 43 s | 25.0 | 459 of 485 attempts (95%) |

**6 threads**

| Users | Answered | Time to first token p50 / p95 | Full response p95 | Tokens / s (total) | Rejected (429) |
|---|---|---|---|---|---|
| 1 | 15 | 0.13 s / 0.18 s | 6.9 s | 14.8 | 0 |
| 2 | 23 | 0.16 s / 0.36 s | 9.5 s | 21.8 | 0 |
| 4 | 34 | 0.34 s / 1.3 s | 15 s | 33.2 | 0 |
| 8 | 39 | 11 s / 13 s | 26 s | 38.2 | 0 |
| 16 | 47 | 10 s / 11 s | 22 s | 46.0 | 433 of 480 attempts (90%) |

**Restart time** (first request after recreating the llama-server container,
1 output token, against a warm request of the same size; the model file was
already in the OS file cache):

| Threads | First request | Warm request |
|---|---|---|
| 2 | 1.42 s | 0.42 s |
| 6 | 0.39 s and 0.28 s (two restarts) | 0.20 s and 0.17 s |

### Findings

- **Thread count matters most.** Going from 2 to 6 threads (one per performance
  core) cut time to first token for a single user from 0.45 s to 0.13 s, full
  responses from 21 s to 6.9 s (p95), and raised total throughput at 4 users
  from 17.9 to 33.2 tokens/s.
- **One replica saturates at its 4 slots.** Up to 4 users, time to first token
  stays around a second or less. At 8 users there are more requests than
  slots, new requests wait in the queue for a free one, and time to first token jumps to 11 s (6 threads) or
  18 s (2 threads), while throughput only rises from 33 to 38 tokens/s. More
  users stop buying more output; they only buy more waiting.
- **Backpressure keeps the wait bounded.** At 16 users the gateway turns away
  90–95% of attempts in about 20 ms, and the accepted requests take no longer
  than at 8 users (time to first token 10 s vs 11 s with 6 threads). In an
  earlier run without a tight limit (`MAX_INFLIGHT` 24, 2 threads, 14 users),
  time to first token reached 40 s p50 and 56 s p95 and nobody was turned away.
- **Restarts are cheap once the model is on disk.** Recreating the container
  costs well under 2 s on the first request. The one-time download of the
  model (1.12 GB) is not included.
- **Caveats.** Each row is one 2-minute run with 8–47 answered requests, so the
  p95 values are rough. The 6-thread, 16-user row was run separately after
  Docker Desktop restarted; its higher throughput than the 8-user row
  (46.0 vs 38.2 tokens/s) was not investigated further. Runs on a laptop are
  sensitive to temperature and background load.
- Spreading this load over more replicas is the job of the autoscaler; see
  [How autoscaling works](#how-autoscaling-works).

### Kubernetes: autoscaling

Same laptop, on mains power, local k3d cluster (k3s v1.35.5, KEDA 2.21.0),
`deploy/overlays/local`. Each llama-server replica has 2 threads, a 2-CPU limit
and 4 slots; KEDA keeps between 1 and 2 replicas; the gateway allows 24 requests
in flight. The load is `loadtest/ramp.py`: 2 users for 1 minute, 6 for 2
minutes, 14 for 4 minutes, then 2 for 3 minutes, sent from a container on the
cluster's Docker network. A small script recorded the in-flight count, KEDA's
input and the llama pods every 5–7 s. Data:
[docs/results/k8s/](docs/results/k8s/).

![In-flight requests and ready replicas during run 4](docs/images/autoscaling.png)

Two runs on 2026-12-03 scaled 1 → 2 → 1:

| Run | Answered | Failed | Time to first token p50 / p95 | Full response p95 | Tokens / s (total) |
|---|---|---|---|---|---|
| 1 (before the scale-down fix) | 147 | 16: 12 no response, 2 HTTP 503, 2 cut off when the test stopped | 3.8 s / 35 s | 55 s | 27.1 |
| 4 (after it) | 125 | 9: no response | 6.0 s / 39 s | 68 s | 23.7 |

| Step | Run 1 | Run 4 |
|---|---|---|
| KEDA input passes 4 → second pod created | 11 s | not measurable (clock jump) |
| Second pod created → ready | 6 s | 6 s |
| KEDA input falls below 4 → second pod stopping | 118 s | 125 s |

- **Scaling follows concurrency.** The second replica was added when the
  6-user stage pushed the 30-second average of in-flight requests above 4, and
  removed once it had stayed below 4 for the configured 120 s.
- **A new replica is ready in about 6 s**, because the model file is already on
  the shared volume. Rolling out a llama-server configuration change took 5.5 s
  for the same reason.
- **Scale-down used to break running answers.** In run 1 the removed pod
  stopped while it was still generating, and the gateway logged 2 broken
  backend streams. A `preStop` hook now waits until llama-server reports no
  running or queued request (at most 110 s) before it stops; in run 4 the
  gateway logged no broken stream.
- **Not comparable with the Compose tables.** The ramp spends 4 of its 10
  minutes at 14 users, above the 8 slots of two replicas, so its latency
  percentiles mix very different load levels.
- **The test machine's clock disturbed both runs.** The Windows clock was
  2.5 minutes fast and never synchronized (`w32tm` source "Local CMOS Clock").
  The VM under Docker Desktop keeps correct time, and Hyper-V kept pushing the
  host time into it, so the VM clock jumped back and forth by 2.5 minutes every
  few seconds (`Time jumped backwards` in the kernel log). Kubernetes marked
  the node `NotReady` at least once around run 4, and Prometheus dropped
  samples, so KEDA's input read 0 twice under full load (visible in the chart;
  the 120 s scale-down window absorbed both). The "no response" failures
  happened in the same period; I have not proven which mechanism cut each of
  them. Because of the jumps, the chart uses sample numbers instead of times,
  and there is no Grafana screenshot of these runs: Prometheus kept only part
  of the data.
- **Discarded runs.** Run 2 was interrupted by the laptop going into standby,
  and run 3 ran on battery (16 failed, time to first token p95 67 s). Neither
  is used here.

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
- **Laptop numbers.** The results come from one laptop running Docker Desktop
  on Windows. They show how the system behaves, not what a server would reach.
  The Kubernetes runs were also disturbed by the host clock (see above). A
  rerun on a machine with a synchronized clock has not been done yet.
- **Model-server image pinned.** `llama.cpp:server-b12464` is the build the
  numbers were measured with. Updating it means measuring again.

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
