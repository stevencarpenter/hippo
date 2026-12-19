# A/A test bed: pi in an OrbStack container

Status: accepted by the owner on 2026-12-18, except decision 6 (the stop rule). The owner set the values of decision 4 and approved the phase 3 probes on 2026-12-18 and 2026-12-19.

## Goal

The A/A and agent-benefit studies need one agent harness that can run every model route the owner pays for or runs locally:

- local oMLX models,
- a ChatGPT plan or OpenAI API credits,
- Claude API credits, and the Claude plan if the owner approves it,
- OpenRouter models, such as DeepSeek v4.1 flash.

The test bed must belong to hippo alone, apart from the owner's personal pi setup, and each run must record which image it used. The smallest design that meets this goal runs pi inside a container on OrbStack, behind the existing request relay.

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
| pi 1.10.0 `models.json` takes `api` `openai-completions` and `anthropic-messages`, and a `baseUrl`, `apiKey` and `headers` for each provider. `compat.openRouterRouting` becomes the `provider` field of a Chat Completions request. | `docs/models-configuration.md` in the image, under `/usr/local/lib/node_modules/@earendil-works/pi-coding-agent/docs` (checked 2026-12-19) |
| pi 1.10.0 posts Chat Completions to `<baseUrl>/chat/completions` and Messages to `<baseUrl>/v1/messages?beta=true`. It sends the provider key as `Authorization: Bearer` and as `x-api-key`, and it sets `max_completion_tokens` and `max_tokens` from the model's `maxTokens`. | A capture server on an internal network, 2026-12-19 (measured) |
| OpenRouter model `deepseek/deepseek-v4.1-flash-1214` is a dated snapshot. Its canonical slug is `deepseek/deepseek-v4.1-flash-20261214`. The listed price is 0.15 USD/M input, 0.60 USD/M output and 0.003 USD/M cache read. | `GET https://openrouter.ai/api/v1/models`, 2026-12-19 |
| OpenRouter Chat Completions always reports usage. In a stream, usage comes once, in the last chunk before `[DONE]`, and that chunk has a non-empty `choices`. The usage holds `prompt_tokens`, `completion_tokens`, `total_tokens`, `prompt_tokens_details.cached_tokens` and `cache_write_tokens`, `completion_tokens_details.reasoning_tokens`, and `cost` in credits of 1 USD. `"provider": {"order": [<slug>], "allow_fallbacks": false}` pins one provider. | OpenRouter API docs, 2026-12-19 |
| Claude Opus 5.5 (`claude-opus-5-5`) costs 4 USD/M input, 20 USD/M output, 5 USD/M for a 5-minute cache write, 8 USD/M for a 1-hour cache write and 0.20 USD/M for a cache read. Thinking cannot be turned off, and the effort sets how much it thinks. | platform.claude.com/docs/en/about-claude/pricing, 2026-12-19 |
| In a Messages stream, `message_start` holds `usage.input_tokens`, `cache_creation_input_tokens` and `cache_read_input_tokens`, and each `message_delta` holds the cumulative `usage.output_tokens`. | Anthropic streaming docs, 2026-12-19 |

## Design

### Components

1. **Test bed image.** One arm64 image, built from `testbed/Dockerfile`. It holds Node.js, pi, `git`, `ripgrep`, Python and the `hippo_brain` package at the commit under test. It holds no credential. The Dockerfile pins the Node.js, uv and Python base images by digest and pi by version (`PI_VERSION`). `uv sync --frozen` installs `hippo_brain` from `brain/uv.lock`. The apt packages and the npm dependencies of pi have no version pin and no lockfile, so a rebuild can give a different image. The cohort runner freezes the image ID at admission and starts every container from that ID.
2. **Relay container.** It runs the existing `hippo_brain` relay from the same image. It is the only container with an outside network. It holds the real credentials, reserves and settles each request in the request budget, and enforces a host allowlist for each route.
3. **Agent container.** One fresh container for each run, from the frozen image ID. It is attached only to the internal test bed network, so the relay is the only address it can reach.
4. **Checker container.** One fresh container for each check, with `--network none` and the run repo mounted read-only. It holds the withheld tests. The agent container never sees them: the image leaves out the task sources, and the isolation probe checks that before each run. The checker runs the hidden tests under bubblewrap, and Docker's default seccomp profile refuses the user namespaces that bubblewrap needs (measured). So the checker container uses `testbed/checker-seccomp.json`: the Moby default profile (upstream sha256 `3320527d4568265ac97a077609b1bfd4cfd0d789eeb9239b7e094b1526675406`) plus one rule that allows `clone`, `mount`, `pivot_root`, `setns`, `umount2` and `unshare`. The AppArmor profile stays the default.
5. **Host controller.** The cohort runner on macOS. It builds the spec, starts and stops the containers, writes the run records and the ledger, and never runs agent code.

### Networks on OrbStack

| Network | Members | Reaches |
|---|---|---|
| `hippo-testbed-net-<run>`, created with `--internal` for each run | the relay and the agent container of one run | Only each other |
| OrbStack default bridge | relay | oMLX at `host.orb.internal:42069`, the allowlisted provider hosts |
| none | checker containers | Nothing |

The relay is the single exit. Before the agent starts, a probe container from the same image on the run network checks that it cannot reach `host.orb.internal`, `host.docker.internal`, an outside name or the outside IP address `1.1.1.1`, cannot resolve an outside name, and finds no task sources in the image, and that the relay refuses a request without the run secret. The run stops when a check fails. Each run has its own network, so a run cannot reach another run's containers (inferred from the network layout; the probe does not test it).

### Routes and credentials

The relay keeps each credential. The agent container gets only the relay URL and a secret for its run, which the relay maps to the route.

| Route | pi `api` | Relay upstream | Credential source on the host | Default |
|---|---|---|---|---|
| Local oMLX | `openai-responses` | `http://host.orb.internal:42069/v1/responses` | None | On |
| ChatGPT plan | `openai-responses` (Codex backend) | The fixed Codex Responses URL | `pi auth print-bearer-token --provider openai-codex` with the test bed agent dir | Off until the owner has credits |
| OpenAI API credits | `openai-responses` | `https://api.openai.com/v1/responses` | Keychain item | Off |
| Claude API credits | `anthropic-messages` | `https://api.anthropic.com/v1/messages` | Keychain item `hippo-testbed-anthropic` with a Console API key, sent as `x-api-key`. Without that item, the access token of the owner's `ant auth login` to the Console organization, sent as `Authorization: Bearer` | Built, probe pending |
| Claude plan | `anthropic-messages` | `https://api.anthropic.com/v1/messages` | `ANTHROPIC_OAUTH_TOKEN` from `claude setup-token` | Off, owner decision 1 |
| OpenRouter | `openai-completions` | `https://openrouter.ai/api/v1/chat/completions` | Keychain item `hippo-testbed-openrouter`, sent as `Authorization: Bearer` | Built, probe pending |

The test bed agent dir is `testbed/pi-agent` in the repo and `/opt/testbed/pi-agent` in the image. It is separate from `~/.pi/agent`. `ROUTES` in `brain/src/hippo_brain/bench/agent_benefit_routes.py` is the route registry. Each route names its relay path, its one upstream URL, its wire format, its model, its credential sources and its credential header.

At each run start the controller reads the credential of a paid route on the host. It tries the sources of the route in order. The first is the keychain item, read with `security find-generic-password -s <item> -w`. For the Anthropic route only, the second is `ant auth print-credentials --access-token`. The controller never runs the form without the flag, because that form prints the whole credential. An ant access token is short-lived, so each run reads a fresh one, and a 401 in a run is a transport failure. The run record holds `credential_source` (`keychain` or `ant_cli`), not the value.

The controller writes the credential to `credential`, a 0600 file in a new 0700 key directory outside the run directory. The key directory is `run-<controller pid>-<random>` under `KEY_ROOT` in `agent_benefit_testbed.py`, an owner-private directory in the system temporary directory. Only the relay container mounts the key directory, at `/key`. Before it creates a key directory, the controller removes each key directory whose controller process no longer runs, so a killed controller leaves no credential after the next paid run start, unless the dead controller's process ID now belongs to another process. The relay reads the file and deletes it before it listens. It adds the credential only to the upstream request, and it strips every credential header that comes in. The controller then checks that the file is gone and that the run secret is not the credential. After the run it inspects the agent container and checks that the credential is in neither its environment nor its mounts, and it checks that no file of the run holds the credential. The controller removes the key directory in every case. No credential enters the image, the agent container, a log, the journal, the snapshot or the spec.

### pi inside the agent container

The image holds a fixed agent dir at `/opt/testbed/pi-agent`, with `settings.json` and a `models.json` that defines one provider for each route. Each provider points at the relay, reads its key from `$HIPPO_RUN_KEY`, and sends the run key in the `x-hippo-request-key` header.

The controller starts pi through `testbed/testbed-pi`, which copies the agent dir into the tmpfs home, because pi writes locks and caches into its agent dir:

```
testbed-pi --no-session --mode json -p --offline --no-approve \
   --no-extensions --no-skills --no-context-files --no-prompt-templates --no-themes \
   --no-mcp --tools read,bash,edit,write \
   --model <route>/<model> --thinking <level> \
   @/run/task/prompt.txt
```

The treatment arm replaces `--no-mcp` with `-e builtin:mcp` and adds the hippo tools to `--tools`. The flags remove every input that is not part of the task, so 2 runs of one task differ only by the model's sampling. pi writes the JSON stream to stdout, and the controller writes it to `events.jsonl` in the run directory. pi keeps no session file.

### Container limits

Each agent container runs with `--read-only`, size-limited `tmpfs` mounts for `/tmp` and the home, a non-root user, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--pids-limit`, `--memory` and `--cpus`. The run repo is the only read-write bind mount, except in the treatment arm, which also mounts the run's private copy of the snapshot at `/hippo`. The host streams each container's stdout and stderr to files and kills the container past 64 MiB of output or past its time limit. The run record then has no usage. OrbStack serves bind mounts through VirtioFS, so the mount does not slow `git` or the tests (inferred, to measure in phase 1).

### Request budget and spend

1. The relay of each run keeps the reservation and settlement journal of that run in `relay/request-budget`. It counts tokens on every route and nano-USD on a paid route, so a sum of settlements never drifts.
2. The relay parses usage in 3 formats: Responses for the local route, Chat Completions for OpenRouter and Messages for Anthropic. Each parser gives the same settled shape: total, input, output and cached input tokens, and the reasoning tokens when the provider reports them. The Messages parser counts cache reads and cache writes within the input. `chat_receipt` and `messages_receipt` in `agent_benefit_transport.py` parse a complete response, and the stream parsers give the same result for a stream.
3. `config/agent-benefit-prices-v1.json` is the price table. Each paid cohort entry and each paid run record holds its sha256. Admission refuses a paid cohort entry whose `price_table_sha256` differs from the file.
4. Before it forwards a request, the relay reserves the most that the request can cost: the request bytes plus 4,096 tokens of provider overhead, at the highest input rate of the route, plus the output limit of the request at the output rate. A byte-level tokenizer gives at most one token for each byte, so this bounds the input (inferred). The relay refuses a request with no output limit, or with a limit above the model's `maxTokens` in `testbed/pi-agent/models.json`.
5. The relay refuses a request whose reservation would pass `per_run_usd` (`run_spend_not_available`) or `max_total_usd` (`spend_not_available`). A reservation with no settlement counts in full.
6. Each paid route has one durable spend ledger, `$XDG_DATA_HOME/hippo-bench/agent-benefit/spend/<route>/` by default (`agent_benefit_spend.py`). `--spend-ledger` on `run`, `probe-route` and the cohort runner names another directory, which must already exist. Every paid run, from a probe, a single run or a cohort, adds to it. Before its relay starts, the run reserves its whole `per_run_usd` in the ledger under a file lock, and the relay gets the ledger total from before that reservation as its prior spend. After the relay container is removed, the controller settles the run at the spend of its budget journal. If the removal fails, the run stays unsettled, because the relay may still spend. A run with no settlement, such as one whose controller was killed, counts the larger of its reservation and its journal spend. So `max_total_usd` holds across cohorts and probes that use the same ledger. Of two runs at the same time, the one that reserves later counts the earlier run's whole cap, so their sum stays within `max_total_usd`.
7. After the response, the relay settles the actual cost. On OpenRouter it settles the reported `cost` and also records the cost at the table rates. On Anthropic it computes the cost from the usage and the table. A cache write without the 5-minute and 1-hour split costs the 1-hour rate. The table prices only `inference_geo` `global`, `service_tier` `standard` and `speed` `standard`. Anthropic bills `inference_geo` `us` at 1.1 times the standard rates, and a workspace default can set it without a request field ("Data residency pricing" on platform.claude.com/docs/en/about-claude/pricing). The relay refuses a receipt whose usage names another value of one of these fields (`unpriced_inference_geo`, `unpriced_service_tier`, `unpriced_speed`). The run then stops as a transport failure, and its reservation counts in full. The journal records `usd_nanos`, `table_usd_nanos` and `reported_usd_nanos` for each request. A settlement above its reservation stops the run with `spend_above_reservation`, and the run does not pass.
8. The relay checks each paid request against a fixed recipe: the pinned model, a stream, the pinned OpenRouter provider and no `models` list, function or custom tools only, and text only. It refuses server tools, MCP servers, `service_tier`, `anthropic-beta` headers and images, because each one changes the price or the work outside the relay.
9. The controller compares the relay totals with the pi JSON usage for each run. `usage_agrees` requires that the settled tokens equal pi's `totalTokens` and that the reserved requests equal pi's request count. Any difference fails the run. pi computes its own cost from the `cost` fields in `models.json`, and the controller does not compare that cost.
10. Both paid models declare a `contextWindow` of 131,072 tokens in `testbed/pi-agent/models.json`, so pi compacts before a request reaches the relay limit of 1 MiB (`MAX_REQUEST_BYTES` in `agent_benefit_transport.py`). pi compacts when its context passes `contextWindow` less `reserveTokens` (16,384 by default), that is at 114,688 tokens, and it estimates the tokens added since the last usage as characters divided by 4 (`estimateTokens` in pi's `compaction.js`). A full window of 131,072 tokens is 1,048,576 bytes at 8 bytes for each token, twice pi's estimate, and the reserve adds a margin for estimate error. Raising `MAX_REQUEST_BYTES` for the paid routes does not work on Anthropic. A request of B bytes reserves (B + 4,096) x 8,000 nano-USD at the 1-hour cache write rate, plus 0.64 USD for 32,000 output tokens. A 1 MiB request reserves 9.06 USD, and above 1,304,654 bytes a request passes the 11.11 USD `per_run_usd` of a run that has spent nothing. At 4 bytes for each token, a full window is 524,288 bytes and reserves 4.87 USD. The largest local run of phase 5, `feature-r1-a`, used 483,725 tokens in 28 requests, about 17,000 for each request, so the window does not limit the A/A tasks (inferred from the run totals; the largest single request was not recorded).

OpenRouter routes the DeepSeek requests to the provider `coreweave`. `GET https://openrouter.ai/api/v1/models/deepseek/deepseek-v4.1-flash-1214/endpoints` on 2026-12-19 listed 63 endpoints. The provider `deepseek` lists the model price but doubles it on weekdays from 01:00 to 04:00 and from 06:00 to 10:00 UTC, so a fixed table would be wrong in those hours. `coreweave/fp8` is the only CoreWeave endpoint for the model. It lists exactly the model price (0.15, 0.60 and 0.003 USD/M) with no time-of-day change, supports tools and reasoning, and had 100% uptime over the day before. It reports fp8 quantization. Whether that matches the precision of the published weights was not checked. The endpoint lists no cache write price, so the table prices a cache write at the input rate. A provider order slug matches every endpoint of a provider, so if CoreWeave adds a dearer endpoint, the reported cost passes the table cost, and the journal shows it.

### The hippo treatment arm

1. The treatment arm adds `mcp__hippo__*` to `--tools`. pi starts `hippo-mcp` inside the agent container over stdio.
2. `hippo-mcp` reads a private copy of a fixed snapshot database that the controller builds for the study. The live database in `~/.local/share/hippo` is never mounted.
3. `hippo-mcp` sends its query embeddings to the relay. The relay forwards `/v1/embeddings` only to oMLX and records the calls apart from the model requests.

### Run record

Each `run.json` holds the fields that identify the run:

- `image`, `image_id`, `pi_version`, `agent_dir_sha256` and `docker_engine`, from `identity()` in `agent_benefit_testbed.py`,
- `task`, `arm`, `model` (the requested model, with its route prefix) and `thinking`,
- `head` (the commit of the run repo) and `checker_sha256`.

It also holds `network_rm_exit`, the exit code of `docker network rm` at cleanup.

The cohort ledger adds `input_sha256` and `rubric_sha256` for each entry. No record holds the model that the provider reported, a relay version or the OrbStack version.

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
3. **Paid route probes.** After owner approval, send 1 request on each approved paid route. Check: the relay settles the usage and the cost, and the agent container never holds the key. The owner approved this phase on 2026-12-19 for OpenRouter with DeepSeek v4.1 flash and for Claude Opus 5.5 on the API credits. Both routes are built, and both probes passed on 2026-12-19.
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

Phase 2 passed on 2026-12-18. Each run now has its own `--internal` network and its own relay container, which joins that network under the alias `relay` and also the default bridge. The relay runs `ResponsesRelay` in the new `testbed` mode, which takes only `http://host.orb.internal:<port>/v1/responses` as its upstream, and accepts a request only when its `x-hippo-request-key` header holds the run secret. The relay also accepts a request with no `Authorization` header, or with `Bearer` and the run secret in it, and it never forwards that header.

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

## Phase 3 result

The OpenRouter probe passed on 2026-12-19 on the rebuilt image, with all 8 checks true (measured). The relay settled 1 request of 468 tokens at 0.000021 USD, and the spend ledger holds one reservation and one settlement. An earlier probe on the same route, before the last fixes, also passed (479 tokens, 0.000084 USD). The Anthropic probe passed on 2026-12-19 on the image built from the merged code, with all 8 checks true (measured). The relay settled 1 request of 670 tokens at 0.003406 USD from the price table. The credential was the access token of the owner's `ant auth login` (the relay policy records `credential_auth` `bearer`, and no keychain item `hippo-testbed-anthropic` exists), sent as a Bearer header with `anthropic-version`, so Anthropic accepts that form. Both probes used a spend ledger of their own, so the default ledgers do not hold their spend, about 0.0035 USD together. Each probe is one command:

    python -m hippo_brain.bench.agent_benefit_testbed probe-route --route openrouter --out DIR
    python -m hippo_brain.bench.agent_benefit_testbed probe-route --route anthropic --out DIR

A probe runs pi once with the prompt "Reply with the single word ok.", no tools, thinking `low` and a limit of 1 request. `DIR/probe.json` holds the result. It passes when the relay settled exactly 1 request at more than 0 USD and less than `per_run_usd`, the relay deleted the key file, `docker inspect` of the agent container shows the credential in neither its environment nor its mounts, the run secret is not the credential, no file of the run holds the credential, and the relay closed clean.

Before the probes, a capture server and an in-process relay with a fake upstream checked the code path without a paid request (measured, 2026-12-19). pi 1.10.0 sent its requests to both paid routes, the relay accepted them, and pi read the relayed streams. pi's `totalTokens` equalled the relay's settled tokens (1,200 and 3,390). A local canary run on the rebuilt image passed with 4 requests and 7,030 tokens, and pi and the relay agreed.

DeepSeek v4.1 flash accepts the thinking levels `low`, `high` and `max` (`reasoning.supported_efforts` in the models API), so a cohort on that route needs one of those levels. The test bed default is `medium`.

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

The check used a synthetic snapshot from `agent_benefit_testbed fixture-snapshot`: the schema, 3 nodes under `/work/canary` and their vectors from oMLX. The builder and its canary text are in `agent_benefit_testbed_fixture.py`, which the image leaves out, so the agent container cannot read the canary answer. It reads no live hippo data. A study snapshot comes from `agent_benefit_intake`.

## Phase 5 result

Phase 5 ran one local A/A cohort on 2026-12-18 from 12:37 to 13:02 UTC, with authorization `hipo84-aa-testbed-20261218-1`, the local oMLX route, `Qwen4-35B-A3B-oQ4e-mtp` and thinking `medium`. `agent_benefit_testbed_cohort` ran the schedule, wrote one record for each of the 18 entries and the ledger, and `agent_benefit_aa_noise` read the output.

The cohort stopped with `run_did_not_complete` after 7 runs. 6 checks passed.

| Run | Agent seconds | Requests | Tokens | Check |
|---|---|---|---|---|
| canary-a | 2.7 | 4 | 6,680 | Pass |
| canary-b | 3.7 | 5 | 9,271 | Pass |
| bugfix-r1-a | 22.9 | 7 | 30,952 | Pass |
| bugfix-r1-b | 13.7 | 5 | 15,538 | Pass |
| feature-r1-a | 147.7 | 28 | 483,725 | Fail |
| feature-r1-b | 85.9 | 17 | 197,664 | Pass |
| parsing-r1-a | 1,200 (limit) | 5 | 37,804 | Pass |

In `parsing-r1-a` the agent wrote a correct `calc.py` and then ran its own random test script over `**` expressions. That command did not return. pi's `bash` tool has no default timeout, so the run reached its 1,200-second limit with no model request open. The stop rule in "Canary gate and stop rule" of `docs/research/2026-12-09-aa-calibration-budget.md` ends a cohort at the first cohort entry that does not complete, so the cohort stopped there. `agent_benefit_testbed_cohort.py` stops a cohort on `canary_failed`, `run_did_not_complete`, `infrastructure_failure`, `interrupted` and `wall_budget_exhausted`, and decision 6 (the stop rule) stays open for the owner.

The noise report has 2 pairs, so its standard deviations do not support a sample size (inferred). Both pairs used fewer requests and tokens in slot b, by 1.5 to 2.4 times.

A review of the whole stack found these defects, which phase 5 fixes:

1. The image held every `checker.py`, so the agent container could read the withheld tests. The image now leaves out `aa_calibration`. The isolation probe checks each run that the image holds no task sources and that the run network resolves no outside name. No event stream of the cohort names `aa_calibration` or `/opt/hippo` (measured), so no run read the tests.
2. The runner started each container from the image tag. It now starts every container from the image ID that it froze at admission.
3. A run that raised after a model request was recorded as unstarted. It is now a started run with the terminal `interrupted` or `infrastructure_failure`, which the ledger counts as cancelled.
4. A run started when less than its time limit was left. A run now starts only when its limit, its check and its setup fit in the cohort time.
5. The parsing checker refused names that the task text did not forbid, and the refactor checker refused an annotated `RATES`. The parsing text now names every refused name, and the refactor checker accepts the annotation.
6. The ledger rows of unstarted entries had null input and rubric hashes, so `report_features` refused the ledger of any cohort that stopped early. The ledger that this cohort wrote has that defect (measured: 22 validation errors). Each row now takes the hashes of its assignment when the run measured none. The started runs of this cohort match their assignment hashes (measured).
7. The review bot's findings that still applied: the noise report summed the tokens of a run with an unsettled request and counted an unknown check as a failure; the identity hashed the agent dir of the host checkout, not the image; a missing docker client stopped the process group kill; a single run passed with a failed relay state; and a run that raised read its relay snapshot from the wrong path. Each now has a fix and a test.
8. A second cohort (`hipo84-aa-testbed-20261218-2`) on the fixed code stopped at the same entry for the same reason: 7 runs started and all 7 checks passed, and `parsing-r1-a` timed out inside the same kind of fuzz command (measured). pi's `shellPath` setting now names `testbed/pi-agent/bounded-bash`, which runs each `bash` tool command under GNU `timeout` with `COMMAND_SECONDS` (300) seconds. At the limit, `timeout` ends the process group of the command. The agent gets exit 124, or no exit code when the command ignores SIGTERM, and can continue. The limit does not cover a process that leaves the group with `setsid`, or a background process that keeps writing after the outer shell exits. The longest completed run of both cohorts took 148 seconds in total, so the limit ends no command that completed in either cohort (measured). The limit is part of the agent dir, so `agent_dir_sha256` in the run identity records it. A single `parsing` run with the limit passed in 43 seconds (measured).
9. A third cohort (`hipo84-aa-testbed-20261218-3`) with the limit completed: all 18 entries started, no stop reason, and 14 checks passed (measured). The 4 failures are the 4 `feature` runs, 2 in each slot, so the cohort has 0 pass disagreements. The `feature` failures are agent defects on rules that the task text states. One is the pre-release rule. The other is that `*` means `>=0.0.0`, so the pre-release `0.0.0-rc.1` does not match it. The limit ended one command, in `parsing-r2-a`, and that run passed. `report_features` accepts the ledger, and no event stream names `aa_calibration` or `/opt/hippo` (measured). The noise report has 8 pairs. Its `sd_log_ratio` is 0.90 for seconds, 0.42 for requests and 0.72 for total tokens. At an effect of 0.2 these values need 128, 28 and 82 pairs. Eight pairs give a rough estimate of these values, not a final one (inferred).

Admission checks only `max_runs * per_run_seconds <= total_seconds`. The runner also keeps 180 seconds for each run's check and setup, so a cohort whose runs all use their whole limit can stop with `wall_budget_exhausted` before its last runs. The owner set the 6-hour total, so the runner keeps it as a hard limit. The measured runs used far less than their limit, except the one timeout.

After the fixes, one control canary and one treatment canary passed on the rebuilt image. The treatment run made 1 `agent_query` call with 3 hits.

Phase 5 removed the Codex trial harness: `agent_benefit_trial.py`, `agent_benefit_trial_relay.py`, `agent_benefit_inputs.py`, `codex_route_probe.py` and their tests. The checker tests now run the checkers through the test bed's process runner. `mise run bench:agent-benefit:cohort` replaces the trial task. The owner skipped phase 3 at that time. It was built on 2026-12-19.

## Known limits

A review of the stack found these limits. They are not fixed.

1. `testbed/checker-seccomp.json` allows `clone` and `unshare` with any flags, so task code in the checker container can create nested user namespaces. A narrower rule needs a change to the pinned checkers, and that change would change their hashes.
2. Nothing limits the size of writes to the host bind mounts: the run repo, the relay directory, the checker directory and, in the treatment arm, the hippo directory.
3. The relay listens on `0.0.0.0`, so it also accepts connections from the default bridge. Its `/embeddings` route takes no credential.
4. In the treatment arm, the agent can read the snapshot database in `/hippo` directly with its `bash` tool.
5. The reservation assumes that a request has at most one input token for each byte, plus 4,096 tokens. That is an assumption, not a bound. Anthropic bills a signed thinking block from the original thinking, which the request carries only in its signature, so the input of a request can pass its byte count. The 8 bytes for each token of the context window is also an assumption.
6. A request can pass its reservation by one request before the relay sees the overrun. The relay compares the settled cost with the reservation only after the response, so a run, and the ledger total, can pass `per_run_usd` or `max_total_usd` by the overrun of one request. The run then stops with `spend_above_reservation`, and the ledger counts the overrun.

## Owner decisions

The owner accepted recommendations 1, 2, 3 and 5 on 2026-12-18. Decision 4 has some values, and decision 6 is open.

1. **Claude plan token: off.** pi does not list a Claude plan as a supported subscription, so a plan token in a third-party harness may break the plan's terms or stop working. The Claude route uses Claude API credits.
2. **Checker location: the checker container** with `--network none`. Cohort runs check in the checker container. The checkers still hold the host `sandbox-exec` path, and on macOS the checker tests in `brain/tests/test_agent_benefit_aa_spec.py` use it.
3. **Relay location: a container**, so that the internal network makes the relay the only exit. A relay on the host would need the agent container on the default bridge, which reaches the internet.
4. **Spend caps: configurable, values set.** Each paid cohort entry in `config/agent-benefit-cohorts-v1.json` has `per_run_usd` and `max_total_usd`, beside its token and time limits. The prices that the relay uses are in `config/agent-benefit-prices-v1.json`, which the entry pins by hash. A paid route has no default cap. Admission refuses a paid cohort entry without both fields, or with `max_runs * per_run_usd` above `max_total_usd`. The owner gave these values on 2026-12-18 and 2026-12-19:
   - OpenRouter, DeepSeek v4.1 flash: `max_total_usd` 20.
   - Claude Opus 5.5 on the API credits of the owner's Console organization, not the Claude subscription: `max_total_usd` 200.
   - The owner did not set `per_run_usd`. The orchestrator chose `max_total_usd` divided by the cohort's `max_runs` (18), rounded down to the cent: 1.11 USD for OpenRouter and 11.11 USD for Claude.

   The entries `aa_calibration_openrouter` and `aa_calibration_anthropic` in `config/agent-benefit-cohorts-v1.json` hold these values, with `authorization` null and `approval_status` pending. Admission refuses them until the owner approves a cohort and names its authorization id. `probe-route` reads only their spend caps.
5. **Codex harness code: delete it in phase 5**, in the same change that switches the cohort runner. Done.
6. **Agent timeout in a cohort: open.** The stop rule ends a cohort at the first agent timeout, although the timeout in `parsing-r1-a` came from the agent's own command. Recommendation: count an agent timeout as a task outcome, and stop a cohort only on a transport or infrastructure failure. Until the owner decides, a cohort keeps the current rule.
