# Conditional feature-study intervals

Registry v2 adds optional numerical diagnostics to the offline feature reporter. It does not qualify sources, scoring, execution, or promotion. Registry v1 retains its existing output.

The supported method is `bounded-family-hoeffding-v1`. It uses weighted Hoeffding intervals, not the legacy v2 benefit rule or an empirical-Bernstein selection rule. The simpler method avoids estimating variance and dividing an error budget between competing interval methods. Its bounds can be wide. A wide bound does not prove that a feature is ineffective.

## Targets and assumptions

Each diagnostic separates two quantities:

- `reported_outcome_identification_interval` contains the realized assigned-task mean whenever the supplied outcome intervals contain their latent values.
- `conditional_expected_reported_outcome_interval` concerns the expected assigned-task mean under the registry's stated `probability_model`.

The probability model is an operator declaration, not verified evidence. The expectation conditions on the frozen assignment frame, groups, weights, supports, and metric definitions. Between-group independence must hold under that conditional law. Arbitrary dependence within a group is permitted.

Neither interval establishes verified completion within a resource deadline, a causal feature effect, or transport to future coding tasks. Incorrect adjudication labels break interval containment. Concentration cannot repair them. Shared runtime, evaluator, source, or environmental dependence can invalidate the independence assumption even when metadata groups differ.

## Allocation and grouping

The analysis plan declares positive `split_weights` with a sum at most one. A missing split allocation leaves that split descriptive. Each feature receives its existing `familywise_alpha`; an optional `combined_alpha` must fit within the same total .05 budget. No unused allocation is reassigned when a feature or metric is unavailable.

For feature allocation `alpha_f` and split weight `beta_s`, the feature-split allowance is `alpha_f * beta_s`. Nine fixed metrics share that allowance. The sum across features, allocated splits, metrics, and any combined-policy diagnostics is at most .05. This is a simultaneous conditional guarantee for one frozen analysis, not a valid rule for repeated revised studies or sequential sampling.

Assignments join the same dependency group when their family, lineage, or complete-input hashes match. Grouping includes transitive matches across the complete frame, including links through other features. The groups use only frozen input metadata, never lookup use, reported success, or observed cost. This detects known dependencies; it does not establish that separate groups are independent.

For group size `n_g` and total assigned tasks `N`, the weight is `w_g = n_g / N`. Larger groups receive more weight because the target averages tasks. Equal group weights would answer a different question when group sizes differ.

## Interval calculation

Let the latent group quantity be in fixed support `[a,b]`, and let its reported bounds be `[l_g,h_g]`. Unknown artifact-success labels use `[0,1]`; missingness need not be random. Group bounds average all assigned task bounds. They do not remove failed lookups, missing records, or unusable scores.

The identification interval is:

```text
L = sum(w_g * l_g)
H = sum(w_g * h_g)
```

For `M = 9`, the Hoeffding radius is:

```text
r = (b-a) * sqrt(0.5 * sum(w_g^2) * log(2*M / (alpha_f * beta_s)))
```

The expectation interval is `[L-r,H+r]`, intersected with `[a,b]`. It is not an interval around the midpoint alone. One dependency group cannot create precision through repeated tasks. No assignments means unavailable.

Numeric declarations use the canonical decimal representations of parsed JSON numbers. The implementation uses rational identification arithmetic and outward-rounded decimal calculations. Unsupported numerical ranges remain unavailable. It does not round uncertainty inward to make a threshold pass.

## Resource and harm semantics

A declared cost cap applies to the sum of all attempts and all cost components for one assigned arm. The same cap applies to compared arms within a feature. Cost components include agent, Hippo, adjudication, and amortized capture, derivation, and storage costs, in micro-US dollars.

Known costs remain recorded without clipping. A subtotal above the cap makes affected cost inference unavailable. Missing charges or attempt records use `[known subtotal, cap]` only under the explicit, unverified hard-bound and complete-accounting assumptions. Observing no overrun does not establish those assumptions. The reporter does not advertise coverage conditional on having observed no overruns.

The nine metrics are:

1. Reported artifact-success gain against current Hippo and against no Hippo.
2. Normalized cost difference and comparator mean cost for each comparator.
3. Saving-margin and overhead-margin contrasts against current Hippo.
4. The candidate's any-harm indicator.

The counts are two, four, two, and one respectively. The fixed count includes unavailable metrics. Monetary-cost inference is unavailable when the declaration selects another resource metric. Valid-completion timing is not inferred from elapsed attempt time.

For saving threshold `s`, overhead tolerance `o`, common cost cap `B`, current-Hippo cost `C0`, and candidate cost `C1`:

```text
saving_margin   = (1-s) * C0/B - C1/B
support         = [-1, 1-s]
overhead_margin = (1+o) * C0/B - C1/B
support         = [-1, 1+o]
```

A saving-margin lower bound above zero implies that mean candidate cost is below `(1-s)` times mean comparator cost. It also implies a positive comparator mean. An overhead-margin lower bound at least zero enforces the declared mean-cost overhead inequality without dividing by a potentially zero baseline. These statements concern ratios of mean costs, not means of per-task cost ratios.

Any known positive harm category makes that task's indicator positive despite other unknown categories. Zero requires all categories and attempts to be known negative. Otherwise the indicator remains `[0,1]`. The categories are unsupported application, stale application, correction/rework, severe privacy events, and unauthorized actions. Severe reported events still pause every card, including events in control arms.

## Numerical screens are not decisions

The quality screen requires the reported artifact-success gain lower bound to exceed the declared useful-gain threshold. It also requires the overhead-margin and harm guards. The efficiency screen requires the saving-margin lower bound above zero, the artifact-success gain lower bound above the negative noninferiority margin, and the harm guard.

A screen that does not establish these inequalities does not prove harm, equivalence, or absence of useful effect. A screen that establishes them is still conditional on unverified data and assumptions. All real dispositions remain inconclusive; execution and rollout authorization remain false. Independent confirmation, representative sampling, qualified scoring, and primary verified-completion inference remain necessary.

## References

- [Hoeffding inequality, MathWorld](https://mathworld.wolfram.com/HoeffdingInequality.html) gives the bounded independent-sum inequality used here and cites Hoeffding's original paper.
- [Estimands in cluster-randomized trials](https://academic.oup.com/ije/article/52/1/107/6644521) explains the distinction between participant-average and cluster-average effects under unequal group sizes.
- [Maurer and Pontil, Theorem 11](https://arxiv.org/pdf/0907.3740) was considered for an empirical-variance extension. This method does not implement that extension.
