# Batch enrichment test: post-mortem

On 2026-12-28 and 29 the new catch-up enrichment mode ran against the live backlog of one install. It cleared 4,987 agentic, 630 workflow and 128 shell items, plus everything that arrived meanwhile, in 22.6 hours. No item was lost or left failed by the run. On the same 40 items, 12 parallel requests finished about 2.5 times as many items per hour as one request at a time. A blind review found no clear quality difference, but the sample is too small to prove there is none.

All times are MST (UTC-7). The mode settings are described in [Enrichment modes](../brain-watchdog.md#enrichment-modes).

## Setup

| | |
|---|---|
| Machine | Apple M5 Max, 18 cores, 128 GB, in normal use throughout |
| Inference | oMLX 0.8.8, then 0.8.9 after a restart at 18:54 on Dec 29 |
| Model | `Qwen4-35B-A3B-oQ4e-mtp`, thinking on, temperature 0 |
| Live settings | `[brain.catch_up] concurrency = 12`, `[inference] timeout_secs = 600`, `[brain] lock_timeout_secs = 2400` |
| Code | v0.44.0 plus the enrichment modes change, before review or merge |

Before the test the database and Hippo state were copied locally (`quick_check` ok), and `hippo backup now` wrote an encrypted checkpoint whose checksum was read back. The checkpoint was not decrypted as a test.

## Timeline

| Time | Event |
|---|---|
| Dec 28 22:48 | Backup starts, finished 22:50 |
| 22:51 to 23:30 | Parallelism sweep. 12 is chosen |
| 23:31 | Brain restarted on the new code, live run starts. The 1Password lookup fails, so classification is off |
| Dec 29 02:57 | Second restart to fix classification. The lookup fails again |
| 03:50 | Workflow backlog cleared |
| 04:10 to 04:15 | Three restart attempts cancelled during the silent drain, the fourth succeeds. Classification is on, and its 1,588-node backlog clears by about 06:00 |
| 04:00 to 05:00 | 345 agentic items arrive in one hour |
| 07:40 to 08:10 | GPU power falls from about 42 W to 24 W after a brief switch to battery |
| 18:48 to 19:14 | Charger switches between AC and battery about 20 times |
| 18:54 | oMLX shuts down in an orderly way and restarts within 10 seconds. 11 items fail and are requeued, all done by 18:59 |
| 20:00 to 20:30 | System load reaches about 25 and 192 items arrive. Speed drops to about 225 items per hour |
| 22:06 | No agentic item waiting. Run ends 22:08 |
| 22:08 to 22:44 | Paired fidelity test |
| 22:44 | Everyday mode |
| 23:13 to 00:06 | Everyday heat test |

## Results

### Live run

| | |
|---|---|
| Duration | 22.6 h |
| Items finished | 6,414 agentic, 1,000 workflow, 135 shell |
| Arrived during the run | 1,442 agentic (1,180 of them repeats, see below), 362 workflow, 7 shell |
| New knowledge nodes | 7,447 (329 per hour) |
| Valid JSON with a summary and outcome | all |
| Missing vectors at the end | 0 |
| Agentic items that needed a requeue | 13 |
| Average chip package power | 104 W, about 2.35 kWh in total |
| Average GPU temperature | 77 °C, maximum 89 °C |

Speed by two-hour period ranged from 269 to 409 nodes per hour. The slow periods had larger items, high load from other work, or both.

### Parallelism sweep

| Parallel requests | Items per hour | Valid | Median / longest request | System load |
|---|---|---|---|---|
| 8 | 180 | 17/17 | 163 / 219 s | 22 |
| 16 | 246 | 28/28 | 228 / 394 s | 20 |
| 4 | 216 | 21/21 | 63 / 119 s | 7 |
| 12 | 292 | 29/29 | 146 / 251 s | 7 |
| 1 | 154 | 13/13 | 23 / 32 s | 4 |
| 8, repeated | 266 | 26/27 | 102 / 144 s | 6 |

Rounds lasted 5 minutes, in the order shown. The load fell during the sweep, so rows with different loads are not comparable: 8 parallel requests gave 180 and 266. 16 was never measured on a quiet machine and might be faster than 12 there.

### Fidelity: 1 and 12 parallel requests on the same items

40 finished items, sampled across three source sizes, ran at 1, then 12, then 1 again, with the brain paused and one oMLX version.

| | 1 | 12 | 1, repeated |
|---|---|---|---|
| Wall time | 839 s | 445 s | 862 s |
| Items per hour | 172 | 421 | 167 |
| Valid | 40 | 40 | 40 |
| Mean summary characters | 1,183 | 1,180 | 1,192 |
| Mean extracted entities | 45.6 | 45.0 | 45.2 |
| Mean identifiers found in the source | 42.2 | 43.0 | 42.7 |
| Mean identifiers not matched to the source | 14.3 | 14.6 | 14.0 |

The rate at 12 counts all 52 requests that finished, because 12 extra items kept every slot busy until the last measured item ended.

One request at a time is almost repeatable: 32 of 40 answers were identical in both runs, and no outcome label changed. No answer at 12 was identical to one at 1, and 3 of 40 outcome labels changed. Parallelism therefore changes the text, even at temperature 0.

Four reviewers (an LLM, ten pairs each) then compared the first run at 1 with the run at 12, in random A/B order and without being told what differed.

| | 1 | 12 |
|---|---|---|
| Preferred | 7 | 4 |
| Tied | 29 | 29 |
| Major errors | 15 | 18 |
| Answers with a major error | 13 | 15 |
| Minor errors | 122 | 124 |
| Major omissions | 0 | 0 |

A 7 to 4 split is consistent with chance (two-sided sign test, p = 0.55). The test cannot exclude a small loss. The larger finding is that about a third of the summaries had a major error in either mode, for example an unfinished check reported as done.

An earlier review of 20 items compared thinking on and off. Thinking on won 7, off won 4, 9 tied, with 7 against 13 major errors and 0 against 5 major omissions. Off was about 2.7 times faster. Thinking stayed on.

### Everyday mode: heat and fans

| One request at a time | Items per hour | Chip package | GPU | Fans |
|---|---|---|---|---|
| No rest | about 170 | 109 to 121 W | 77 to 82 °C | 5,350 / 5,780 rpm |
| `rest_ratio = 1.0` | 77 | 89 W | 72 °C | mostly 3,200 to 3,800 / 3,450 to 4,100 rpm |
| `rest_ratio = 2.0` | 49 | 70 W | 71 °C | about 2,800 to 3,200 / 3,000 to 3,450 rpm before other work raised the load |
| Idle, lowest reading | 0 | 20 W | 49 °C | 1,350 / 1,460 rpm |

Compiler runs from other projects raised the load during the idle and rest periods, up to 160 near the end of the `2.0` period, so these figures are approximate. Without rests, everyday mode is as hot as catch-up mode while it works. Its benefit comes from the rests.

### Arrivals

The live run received 1,442 agentic items, or 64 per hour of wall clock. That figure misled the first choice of everyday settings for two reasons. It averaged over idle hours, and 1,180 of the items repeated text that was already queued. T3 Code forks a session when it continues one, and each fork copies the whole conversation into a new transcript. Repeats were also 47% of the agentic items the run processed. Capture now skips copied history (#386).

A 5-minute window counts as live here if an agent segment ended or a shell command ran in it.

| New agentic items, repeats excluded | Per live hour |
|---|---|
| During the run | 24 |
| Last 28 days, mean | 46 |
| Last 28 days, median live hour | 29 |
| Last 28 days, busiest 10% of live hours | 86 or more |

Arrivals come in bursts, so an average rate says little about waiting time. Replaying the 28 days of new items at each measured speed gives:

| Speed | 90% finished within | Longest wait |
|---|---|---|
| 78 per hour (one at a time, `rest_ratio = 1.0`) | 2.5 h | 6.8 h |
| 170 per hour (one at a time) | 27 min | 2.4 h |
| 420 per hour (12 parallel requests) | 4 min | 28 min |

The replay assumes a constant speed. 12 parallel requests reach 420 only while enough items are waiting. Resting between items lowers the fan speed but not the work, so both modes now default to 12 parallel requests without rests.

## What went wrong

### Database lock collisions

Four shell batch writes and at least four finished agentic answers hit `database is locked`, and the items ran again. An agentic rerun discards up to 4.6 minutes of model time. One shell batch also failed to record its failure, because `mark_queue_failed` met the same lock, and stayed claimed until the 40-minute lock timeout.

A read-only sampler recorded every write-lock hold of 0.5 seconds or longer for 22.4 hours. All identified holders were Hippo processes. 40 of 1,490 holds were longer than the 5-second busy timeout.

| Holder | Holds of 0.5 s or more | Total seconds | Longest |
|---|---|---|---|
| brain | 429 | 543 | 7.3 |
| claude-session-watch | 379 | 490 | 12.4 |
| probe | 271 | 330 | 7.4 |
| opencode-poll | 135 | 231 | 8.4 |
| pi-poll | 70 | 141 | 19.4 |
| cursor-poll | 64 | 134 | 9.8 |
| codex-poll | 75 | 124 | 11.4 |
| watchdog run | 56 | 98 | 6.5 |
| gh-poll | 9 | 17 | 4.9 |

The daemon logged the same errors before the test, so the problem is not new. Catch-up mode writes more often and has more to lose.

### No wait between inference attempts

The brain makes its three attempts with no pause between them, so the 10-second oMLX restart used up all three for 11 items. The queue retry recovered them. The log was misleading: a retry after a connection error still tells the model that its previous answer was not valid JSON.

### Classification off for nearly five hours

The brain reads its classification key from 1Password only at start, and the approval prompt expires after about 60 seconds. The wrapper script discards the error from `op`, so the log says only that the lookup failed. Enrichment was unaffected and the nodes were classified later.

### Restart tooling

The restart script waited 1 to 5 minutes for claimed items to finish and printed almost nothing, so it looked stuck and was cancelled three times. It now shows elapsed time and explains the wait.

### Estimates

The first completion estimate was 19 hours, taken from the sweep. It missed new arrivals, larger items and load from other work. The last estimate, made at 19:41, was still 40 minutes early.

### Wrong conclusions, corrected

- An outside process was blamed for the database locks. The holders were Hippo's own jobs, with the brain first.
- The fans were reported as always near maximum. They slow within minutes when the GPU is idle or resting.
- WebKit was blamed for GPU use. It was mostly oMLX.

## Not established

- Why GPU power fell in the morning and rose in the evening. Both changes followed charger events, but the second also coincided with the oMLX restart. Output stayed near 2 million characters per hour at the lower power until late morning.
- What restarted oMLX. The version changed at some point between the two checks, which fits an app update.
- Whether 16 parallel requests beat 12 on a quiet machine.
- Whether 12 parallel requests cause a small quality loss.

## Lessons

- Compare settings on the same items, and repeat the baseline. The repeat is what showed that parallelism, not random variation, changed the text.
- Field counts and lengths matched while the content differed. They cannot stand in for reading the output against its source.
- Forecast from net drain (finished minus arrived) over the last few hours, not from a benchmark rate.
- Get the classification key approved before a long run, and confirm classification is on before leaving it.

## Follow-up work

Not started. In suggested order:

1. Keep a finished answer in memory and retry only the database write when it meets a lock. Do the same for `mark_queue_failed`.
2. Shorten the write transactions of the brain, `claude-session-watch` and `probe`.
3. Wait between inference attempts, and send the JSON reminder only after a JSON error.
4. Show the `op` error in the brain wrapper.
5. Reduce major errors in summaries, starting with unfinished work reported as finished.

The run used `lock_timeout_secs = 2400` so that slow requests kept their locks. The brain now renews the locks of rows it is working on, so the default of 600 is enough.
