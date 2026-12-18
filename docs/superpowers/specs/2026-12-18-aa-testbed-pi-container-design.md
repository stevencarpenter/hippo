# A/A test bed: pi in an OrbStack container

Status: accepted by the owner on 2026-12-18, except the spend caps.

## Goal

The A/A and agent-benefit studies need one agent harness that can run every model route the owner pays for or runs locally:

- local oMLX models,
- a ChatGPT plan or OpenAI API credits,
- Claude API credits, and the Claude plan if the owner approves it,
- OpenRouter models, such as DeepSeek v4.1 flash.

The test bed must belong to hippo alone, apart from the owner's personal pi setup, and a later run must be able to rebuild it exactly. The smallest design that meets this goal runs pi inside a container on OrbStack, behind the existing request relay.

## Why the Codex harness does not meet the goal

1. The Codex CLI sends only the OpenAI Responses format. Claude and OpenRouter need a translation layer, and a translation layer changes what the study measures.
2. The ChatGPT credits for the OAuth route are used up (owner, 2026-12-18).
3. The macOS sandbox profile caused 3 launch defects (#368), and `git` still fails inside it because the profile denies `/Users`.

## Facts this design rests on

Each fact was measured on 2026-12-18 on the owner's machine unless a line says otherwise.

| Fact | Evidence |
|---|---|
| OrbStack 2.2.5 is the Docker engine, context `orbstack`, engine 29.8.2, linux/arm64. | `orb version`, `docker context ls`, `docker version` |
| oMLX listens on `127.0.0.1:42069` only. A container on the default bridge still reaches it at `host.orb.internal:42069` and at `host.docker.internal:42069` (HTTP 200 on `/v1/models/status`). | `lsof`, `curl` from `curlimages/curl` |
| A container on a `docker network create --internal` network reaches neither the internet nor `host.orb.internal`. A container with `--network none` reaches neither. | `curl` timeouts, exit 28 |
| pi 1.10.0 isolates its configuration with `--agent-dir`. It has `--mode json`, `-p`, `--no-extensions`, `--no-skills`, `--no-context-files`, `--no-prompt-templates`, `--offline`, `--tools` and `--thinking`. | `pi --help` |
| A pi `models.json` provider takes a `baseUrl`, an `api` (`openai-responses`, `openai-completions`, `anthropic-messages`), an `apiKey` and `headers`. | pi docs `models-configuration.md` |
| pi JSON mode reports usage per assistant message: `input`, `output`, `cacheRead`, `cacheWrite`, `totalTokens` and `cost`. | pi docs `json.md` |
| The pi subscription table lists the ChatGPT plan (`openai`, `openai-codex`) and no Claude plan. The pi container doc shows a Claude Pro or Max token through `ANTHROPIC_OAUTH_TOKEN`. | pi docs `subscriptions.md`, `containerization.md` |
| The hippo MCP `agent_query` tool embeds the query through `InferenceClient`, so the treatment arm needs an embeddings endpoint. | `brain/src/hippo_brain/mcp.py` |

## Design

### Components

1. **Test bed image.** One arm64 image, built from a Dockerfile in the repo and pinned by digest. It holds Node.js, a pinned pi version, `git`, `ripgrep`, Python and the `hippo_brain` package at the commit under test. It holds no credential.
2. **Relay container.** It runs the existing `hippo_brain` relay from the same image. It is the only container with an outside network. It holds the real credentials, reserves and settles each request in the request budget, and enforces a host allowlist for each route.
3. **Agent container.** One fresh container for each run, from the pinned image. It is attached only to the internal test bed network, so the relay is the only address it can reach.
4. **Checker container.** One fresh container for each check, with `--network none` and the run repo mounted read-only. It holds the withheld tests. The agent container never sees them. The checker runs the hidden tests under bubblewrap, and Docker's default seccomp profile refuses the user namespaces that bubblewrap needs (measured). So the checker container uses `testbed/checker-seccomp.json`: the Moby default profile (upstream sha256 `3320527d4568265ac97a077609b1bfd4cfd0d789eeb9239b7e094b1526675406`) plus one rule that allows `clone`, `mount`, `pivot_root`, `setns`, `umount2` and `unshare`. The AppArmor profile stays the default.
5. **Host controller.** The cohort runner on macOS. It builds the spec, starts and stops the containers, writes the run records and the ledger, and never runs agent code.

### Networks on OrbStack

| Network | Members | Reaches |
|---|---|---|
| `hippo-testbed-<cohort>`, created with `--internal` | relay, agent containers | Only each other |
| OrbStack default bridge | relay | oMLX at `host.orb.internal:42069`, the allowlisted provider hosts |
| none | checker containers | Nothing |

The relay is the single exit. A test asserts that the agent container cannot reach `host.orb.internal`, the internet or another run's container.

### Routes and credentials

The relay keeps each credential. The agent container gets only the relay URL and a secret for its run, which the relay maps to the route.

| Route | pi `api` | Relay upstream | Credential source on the host | Default |
|---|---|---|---|---|
| Local oMLX | `openai-responses` | `http://host.orb.internal:42069/v1/responses` | None | On |
| ChatGPT plan | `openai-responses` (Codex backend) | The fixed Codex Responses URL | `pi auth print-bearer-token --provider openai-codex` with the test bed agent dir | Off until the owner has credits |
| OpenAI API credits | `openai-responses` | `https://api.openai.com/v1/responses` | Keychain item | Off |
| Claude API credits | `anthropic-messages` | `https://api.anthropic.com/v1/messages` | Keychain item for a Console API key | Off until the probe |
| Claude plan | `anthropic-messages` | `https://api.anthropic.com/v1/messages` | `ANTHROPIC_OAUTH_TOKEN` from `claude setup-token` | Off, owner decision 1 |
| OpenRouter | `openai-completions` | `https://openrouter.ai/api/v1/chat/completions` | Keychain item | Off until the probe |

The test bed agent dir on the host is `~/.config/hippo-testbed/pi-agent`. It is separate from `~/.pi/agent`. The controller reads a keychain item with `security find-generic-password` and writes it to a 0600 file that only the relay container mounts. No credential enters the image, the agent container, a log or the spec.

### pi inside the agent container

The image holds a fixed agent dir at `/opt/testbed/pi-agent`, with `settings.json` and a `models.json` that defines one provider for each route. Each provider points at the relay, reads its key from `$HIPPO_RUN_KEY`, and sends the run key in the `x-hippo-request-key` header.

The controller starts pi with one command:

```
pi --agent-dir /opt/testbed/pi-agent --session-dir /run/out/session \
   --mode json -p --offline \
   --no-extensions --no-skills --no-context-files --no-prompt-templates --no-themes \
   --tools read,bash,edit,write[,mcp__hippo__*] \
   --model <route>/<model> --thinking <level> \
   @/run/task/original-task.txt
```

The flags remove every input that is not part of the task, so 2 runs of one task differ only by the model's sampling. The JSON stream goes to `/run/out/events.jsonl`. The session file stays for review.

### Container limits

Each agent container runs with `--read-only`, size-limited `tmpfs` mounts for `/tmp` and the home, a non-root user, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--pids-limit`, `--memory` and `--cpus`. The run repo is the only read-write bind mount. The host streams each container's stdout and stderr to files and kills the container past 64 MiB of output or past its time limit. The run record then has no usage. OrbStack serves bind mounts through VirtioFS, so the mount does not slow `git` or the tests (inferred, to measure in phase 1).

### Request budget and spend

1. The relay keeps the current reservation and settlement journal for every route.
2. The relay parses usage in 3 formats: Responses, Anthropic Messages and Chat Completions.
3. A paid route also has a spend cap in US dollars for each cohort, from `per_run_usd` and `max_total_usd` in its cohort entry. The relay settles the cost from the provider's reported usage and a price table that the spec pins. It refuses a request whose reservation can exceed the cap.
4. The controller compares the relay totals with the pi JSON usage for each run. A difference larger than the rounding of one request fails the run as an infrastructure fault.

### The hippo treatment arm

1. The treatment arm adds `mcp__hippo__*` to `--tools`. pi starts `hippo-mcp` inside the agent container over stdio.
2. `hippo-mcp` reads a private copy of a fixed snapshot database that the controller builds for the study. The live database in `~/.local/share/hippo` is never mounted.
3. `hippo-mcp` sends its query embeddings to the relay. The relay forwards `/v1/embeddings` only to oMLX and records the calls apart from the model requests.

### Run record

Each run record adds the fields that rebuild the run:

- the image digest, the pi version and the sha256 of the agent dir,
- the route, the requested model, the model that the provider reported and the thinking level,
- the relay version, the task hash and the checker hash,
- the OrbStack and Docker engine versions.

## What carries over

| Carries over | Retires after the switch |
|---|---|
| The 4 task families and the checkers (#369) | The Codex `app-server` driver and the `config.toml` generation |
| Cohort admission, the ledger and the request budget | The macOS sandbox profile (#368) |
| The relay, with 2 more upstream formats | The config-unchanged check and the trust entry (#368) |
| `agent_benefit_aa_noise` | The loopback-only fixture rule |

## Phases

Each phase ends in a check. A phase starts only after the check before it passes.

1. **Image and local route without the relay.** Build the image. Run pi on one A/A task against oMLX through `host.orb.internal`. Check: the JSON stream ends with `agent_settled`, and the checker container passes the run.
2. **Relay container and network isolation.** Put the relay on the internal network and route the local model through it. Check: the budget journal settles each request, and the isolation test passes.
3. **Paid route probes.** After owner approval, send 1 request on each approved paid route. Check: the relay settles the usage and the cost, and the agent container never holds the key.
4. **Treatment arm.** Add `hippo-mcp` with a snapshot database and embeddings through the relay. Check: one treatment run calls `agent_query` and gets results.
5. **Cohort runner switch.** Admission and the ledger read the new run record. Run one local A/A cohort. Check: the cohort completes, and `agent_benefit_aa_noise` reads its output. Then delete the retired Codex code in the same change.

Estimate (inferred): phase 1 takes about half a day, phases 2 and 4 about 1 day each, phase 3 about 2 hours plus the owner's approval, and phase 5 about 1 day.

## Phase 1 result

Phase 1 passed on 2026-12-18 with `python -m hippo_brain.bench.agent_benefit_testbed run` on local oMLX `Qwen4-35B-A3B-oQ4e-mtp`, pi 1.10.0 and the image in `testbed/`:

| Run | Result | Requests | Tokens | Agent seconds |
|---|---|---|---|---|
| `canary` | passed | 5 | 9,275 | 5.5 |
| `bugfix` | passed, 6 of 6 hidden tests | 7 | 22,461 | 15.5 |

The checker container failed the unchanged `bugfix` repo with exit 1. pi writes locks into its agent dir, so the image keeps the agent dir read-only and `testbed-pi` copies it to the container's tmpfs home at each start. In phase 1 the agent container is still on the default bridge, so it can reach the internet. Phase 2 moves it to the internal network.

## Phase 2 result

Phase 2 passed on 2026-12-18. Each run now has its own `--internal` network and its own relay container, which joins that network under the alias `relay` and also the default bridge. The relay runs `ResponsesRelay` in the new `testbed` mode, which takes only `http://host.orb.internal:<port>/v1/responses` as its upstream, accepts only the run secret as a bearer token, and never forwards it.

| Run | Result | Requests (pi, relay) | Tokens (pi, relay) | Isolation probe |
|---|---|---|---|---|
| `canary` | passed | 5, 5 | 9,882, 9,882 | no internet, no host, relay 401 |
| `bugfix` | passed | 6, 6 | 18,446, 18,446 | no internet, no host, relay 401 |

What phase 2 found and changed:

1. pi sends input messages without a `type` and a developer message with string content. The relay refused them (`unsupported_input`) until the `testbed` mode accepted text-only messages of that shape. The other modes still refuse them.
2. pi exits 0 after its model requests fail. The controller counts assistant messages that end in `error`, and a run with one is not completed.
3. The relay keeps its first refusal for the rest of the run, so one refused request fails the run. pi retried the refused request 3 times, and the relay refused each one.
4. The image now starts from `python:3.15-slim-bookworm`, copies Node.js from the pinned Node image, and installs `hippo_brain` with uv into `/opt/hippo/venv`, off the agent's `PATH`. The task code now runs on Python 3.15 instead of 3.11. The image is built from the repo root.

A relay for each run keeps phase 2 small. Phase 5 decides whether one relay serves a whole cohort.

## Phase 4 result

Phase 4 passed on 2026-12-18. One canary run in each arm, local oMLX route:

| Arm | Passed | Requests (pi and relay) | Tokens (pi and relay) | Hippo calls | Embedding requests |
|---|---|---|---|---|---|
| Control | Yes | 4 | 7,002 | None | Route off |
| Treatment | Yes | 7 | 70,396 | 1 `agent_query`, 3 hits | 1, 83 tokens |

What the treatment arm does:

1. `testbed/pi-agent/mcp.json` names one stdio server, `hippo`, with `direct` exposure. Its config and data directories are under `/hippo`, and it turns off Jev reranking.
2. pi ships MCP as the built-in extension `builtin:mcp`, and `--no-extensions` turns it off (measured: the first treatment run had no hippo tools). The treatment arm adds `-e builtin:mcp` and lists the 12 hippo tools of the study recipe in `--tools`. The control arm runs with `--no-mcp`, so hippo-mcp never starts. Both arms use the same agent dir.
3. The treatment prompt is the original request, the frozen query policy and the exact `agent_query` arguments, from `guided_prompt` in `agent_benefit_recipes.py`.
4. The controller copies the snapshot into the run's `hippo` directory and mounts that copy read-write. hippo-mcp opens its database read-write and sets WAL mode, so a read-only mount does not work. The copy keeps the source snapshot unchanged, and the run record holds the source's sha256.
5. The relay forwards `POST /embeddings` to oMLX only in the treatment arm. It accepts one model, at most 16 inputs, and no other field, and it stops after 1,024 requests. It records the requests, refusals and input tokens in `snapshot.json` apart from the model budget. hippo-mcp sends no credential, so this route takes none. The agent container is the only other peer on the run network, and it holds the run secret anyway.

The check used a synthetic snapshot from `agent_benefit_testbed fixture-snapshot`: the schema, 3 nodes under `/work/canary` and their vectors from oMLX. It reads no live hippo data. A study snapshot comes from `agent_benefit_intake`.

## Owner decisions

The owner accepted recommendations 1, 2, 3 and 5 on 2026-12-18. Decision 4 is open.

1. **Claude plan token: off.** pi does not list a Claude plan as a supported subscription, so a plan token in a third-party harness may break the plan's terms or stop working. The Claude route uses Claude API credits.
2. **Checker location: the checker container** with `--network none`. The current host `sandbox-exec` path stays only until phase 5 passes.
3. **Relay location: a container**, so that the internal network makes the relay the only exit. A relay on the host would need the agent container on the default bridge, which reaches the internet.
4. **Spend caps: configurable, values open.** Each cohort entry in `config/agent-benefit-cohorts-v1.json` gets `per_run_usd` and `max_total_usd`, beside its token and time limits. The prices that the relay uses go in a separate config file that the spec pins by hash. A paid route has no default cap: admission refuses a paid cohort entry without both fields.
5. **Codex harness code: delete it in phase 5**, in the same change that switches the cohort runner.
