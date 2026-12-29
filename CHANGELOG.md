---
description: Release history for HA-MCP-Readonly following Keep a Changelog.
doc_id: reference.ha-mcp-changelog
type: reference
status: active
rigor: informative
owners: [repository-maintainers]
verification: Confirm release entries against signed tags, package metadata, and the release workflow for the named version.
---

# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.6.10] - 2026-12-29
### Fixed

- Trusted producer binding for the provenance-label exemption (#106): resolve_blueprint_automation opts in explicitly and the dispatcher consults the declared operation set before the final redaction pass; generic sanitization calls and unrelated operations receive ordinary credential protection regardless of payload structure. List/tuple nesting counts toward provenance depth; non-string keys cross the same sensitivity classification; G14-F03 collision-budget regression retained.

## [2.6.9] - 2026-12-28
### Fixed

- inputs_source provenance keys cross the canonical key sanitizer (credential-shaped declaration names no longer carry operands across the public response); provenance labels preserved; deterministic collision ordering; empty declaration keys typed. Aggregate constructed-entry budget is discovery-wide. Blueprint diagnostics cross the tag-aware bounded projection within the aggregate backstop. (post-v2.6.8 reconciliation, #106)

## [2.6.8] - 2026-12-28
### Added

- Canonical bounded automation-owner resolution (`tools/automation_sources.py`): source discovery across the root `automations.yaml`, the `automation:` configuration key (inline, `!include`, and directory include forms) and `homeassistant.packages`, with typed `absent`/`unreadable`/`malformed`/`unsupported`/`partial` source outcomes, path containment with symlink and opened-descriptor verification, restricted-path exclusion (dot-directories, databases, logs, secret stores are never opened even when an include names them), hard cycle/depth/file/byte/entry budgets including a bounded YAML node/alias parser, and explicit coverage reporting with `required_missing` includes. Incomplete traversal is never reported as verified absence: every consumer propagates typed partial coverage (`source_status=partial` with `required_missing` and `limits_hit`) instead of a definitive result, successful resolutions carry additive coverage evidence, and directory includes follow the documented Home Assistant families exactly — `include_dir_list` (one automation mapping per file), `include_dir_merge_list`, `include_dir_named` (filename-keyed identity, globally unique names required, duplicates typed), and `include_dir_merge_named` — scanned recursively over `.yaml` files only. Labeled automation keys (`automation ui:`, `automation manual:`, ...) are discovered alongside the plain key. Restricted configuration paths (dot-directories, databases, logs, secret stores) are never opened; the acquired descriptor is re-validated and containment is re-verified after open. Parser budgets are effective hard limits: alias and node counting inside the composer, a nesting-depth cap, entry/file/byte caps enforced during enumeration, and read-growth detection. (#106)
- Typed source provenance (`source_type`, `source_path`, `package`) and identity fields on `get_automation_code`, `get_automation_codes_batch`, `get_automation_usage_stats`, `get_automation_entity_id`, `get_automation_file_location`, and `resolve_blueprint_automation` responses; tool wrappers preserve typed identity-conflict and source-status fields on failures.

### Changed

- Automation identity resolution is exact-only: full entity_id, registry unique_id, YAML id, or unambiguous alias. Fuzzy partial-name and substring alias matching is removed; duplicate aliases, duplicate YAML ids, duplicate registry bindings, and registry/source contradictions return a typed identity-conflict error listing all candidates instead of silently selecting the first match; record-level identity (record index) prevents sibling-record leaks when ids are shared; the full entity-ID selector re-validates registry cardinality and always returns the explicitly requested entity; registry-alias resolution joins the unique_id back to the local source record. (#106)
- `get_automation_usage_stats` derives the runtime entity from the registry unique_id join instead of slugging the YAML id/alias. Execution counting uses qualified evidence only: `detail_level=full` counts logbook `triggered` entries (`run_count_basis=logbook_triggered_entries`); summary responses report `run_count=null` (`logbook_not_queried_summary`) because automation state transitions reflect enablement, not executions. `is_working` is a qualified conclusion (enabled AND observed execution evidence in-window) and is `null` when state observation is unavailable. A failed states fetch cannot produce a confirmed empty `missing_entities` set (`missing_entities_evidence`). A well-formed explicit entity-ID request is answered by a direct runtime lookup even when source discovery fails, with the source gap traveling additively. (#106)

### Fixed

- Package-defined and include-referenced automations are no longer invisible to code, batch, usage, entity-id, file-location, and blueprint-resolution lookups. (#106)
- Malformed or unreadable `automations.yaml` no longer masquerades as an empty automation set; `list_automations` and owner lookups return typed source errors instead of absence. (#106)
- `get_automation_file_location` locates automations in their actual source file (root file, include target, or package) instead of always scanning `automations.yaml`. (#106)
- Resolution evidence is registry-conclusive: malformed registry rows (including invalid automation identifiers and unusable unique IDs) block both positive uniqueness certification and verified absence; runtime identity evidence outside the registry binding is typed (`runtime_name_impostor`), never an owner, and name-only runtime matches are resolved against the canonical identity neighborhood — they never create conflicts and are attributed identically for every selector representation. Execution evidence requires attributed, timezone-qualified, in-window trigger events; `is_working` is `null` when no qualified evidence basis is available; dependency existence is evaluated against the full validated state inventory and excludes service names (management invocations like `script.turn_on` are not dependencies; direct script/scene invocations are). Blueprint resolution reads its source through the bounded single-read admission chain and redacts both inputs (before substitution) and resolved output under a cumulative byte budget; configuration-bearing responses carry typed source-status, coverage and registry-qualification projections. Security-driven restricted-directory exclusions — including explicitly referenced starting directories — and uninterpretable package payloads are typed as incomplete coverage rather than silently complete. A syntactically valid explicit entity-ID request is answered by a direct runtime observation even when states enumeration fails, and the admitted observation is reused (never silently reread and dropped). Mapping keys cross the public boundary sanitized — HA-tagged keys collapse to inert placeholders and post-sanitization collisions get deterministic suffixes. Blueprint inputs and resolved output share one cumulative byte budget with an exact aggregate backstop over the serialized pair. Search qualifies every attached identity through the canonical resolver (no independent registry identity map). Root-relative directory includes remain admissible while restricted descendants are refused; modern `action:` invocations extract dependencies identically to legacy `service:` entries. Package include families follow documented semantics exactly: `include_dir_named` derives the package name from the filename (the file directly contains the domain configuration); `include_dir_merge_named` derives package names from explicit top-level keys in each file; a non-mapping payload under a merge_named package key is a typed `package_not_a_mapping` source gap, never a silently valid owner. Blueprint declarations with nested sections, non-mapping forms or duplicate flattened input names are typed unsupported forms (never silently flattened into a fully-resolved claim); duplicate flattened input names across flat and sectioned declarations produce a typed `declaration_conflicts` outcome with the conflicting names listed — no last-wins default selection; declared inputs never referenced by the final template are typed evidence and block `fully_resolved`. (#106) Source admission is fail-closed when descriptor containment cannot be verified (no procfs): the read is refused with a typed gap — pathname observations (component walks, size comparison) do not prove the identity or containment of the acquired descriptor, and a containment-verification failure never falls through to reading; the opened-descriptor size is re-verified so growth/truncated reads are typed refusals. (#106)

### Fixed

- `resolve_blueprint_automation` resolves omitted inputs from `blueprint.input` defaults per Home Assistant semantics before substitution; explicit user values keep precedence; a required input without a default yields a typed `partial_unresolved_inputs` outcome with an explicit `unresolved_inputs` list and inert `[!input unresolved]` markers — never a silent full-resolution claim. Responses distinguish disk-derived projections from loaded runtime evidence (`projection`, `loaded_runtime.observed`); no loaded generation or digest is claimed without authoritative observation. (#106)
- `get_automation_usage_stats` names the actual `state_changes_evidence`: `observed`, `history_unavailable`, `no_applicable_dependencies`, `runtime_coverage_incomplete`, `source_record_unqualified`, `source_record_unavailable` or `observation_error` — an empty list is no longer ambiguous with an unavailable observation. (#106)
- `get_automation_codes_batch` qualifies every selector through the canonical contract even under hard catalog errors: a positive witness beside an unrelated malformed include returns per item with typed source status, consistent with the single-code consumer. (#106)
- Source admission re-verifies the file size on the opened descriptor (a larger or truncated read can no longer yield a silently valid partial admission) and detects `/proc` availability explicitly: on platforms without procfs the read is refused with a typed gap, because descriptor containment cannot be verified there. (#106)

## [2.6.7] - 2026-12-14
### Fixed

- Release admission is hosted-only: the caller-authored local-equivalence fallback is removed, because a self-authored manifest is diagnostic evidence and cannot substitute hosted exact-SHA gate verification. With a confirmed Actions quota restriction, the six lanes may still be executed and retained locally as diagnostic evidence, but publication admission fails closed until the hosted gates can run.
- Trace fixture discovery distinguishes outcomes: a null or missing upstream error code is a hard failure (not absence); budget exhaustion raises an explicit incomplete-discovery outcome instead of reporting absence; a failed listing is loud even when another listing supplied candidates.
- The unfiltered-history semantic test requires the recorded `filter_entity_id is missing` identity instead of a loose `history` prefix, so malformed or unrelated upstream failures remain failures.
- The startup-errors semantic test requires the recorded missing-startup-marker identity; log-access failures remain failures.
- Release admission binds `INTENDED_TAG` to the candidate source: version.py, pyproject.toml and every capability manifest must declare the intended version and the tag must not already exist — the v2.6.4 failure mode is rejected by regression.
- The release-gate dispatch branch and the verification use the configured executable (HMR_GH) consistently, covered by a regression with PATH stripped of real gh.

## [2.6.5] - 2026-12-13
### Fixed

- Version-metadata sync restored: v2.6.4 shipped with `version.py` still reporting 2.6.3 (the harness/admission follow-up cycle skipped the version bump). The published v2.6.4 artifact is otherwise exactly the code described in the entries below.

- The E2E smoke harness validates the complete REST tool envelope, including the nested operation result: the adapter answers HTTP 200 with an outer `success: true` even when the operation itself failed (for example `TRACE_MALFORMED`), so positive-path acceptance can no longer accept a failed tool result.
- The release admission procedure is fail-closed end to end: `scripts/release_admission.sh` performs the fetch, exact-SHA comparison, dispatch and bounded gate verification under `set -euo pipefail` and only then permits tag creation; the documented sequence chains admission, tag and push so a failed admission stops them even without `set -e`.
- The local-equivalence fallback binds its evidence manifest to the exact admitted revision, requires the operator-authorized decision id value (not merely any nonempty value), and requires a quota diagnosis before admitting.
- Trace fixture discovery treats a failed `list_automations`/`list_scripts` call as a loud failure even when another listing supplied candidates, and the qualified fixture cache replays absence and aggregated failures without re-reading the transport or raising `AssertionError(None)`.
- Entity discovery for state-dependent drivers confirms the candidate exists in the live state engine before substituting it, so a disabled or state-absent registry entry no longer breaks smoke tests.
- Environment-conditional expected failures (`get_recent_state_changes` history filter requirement, `get_startup_errors` log-marker absence) are detected by probing the actual tool response at session start instead of attaching unconditional strict-xfail marks, so healthy deployments pass and unrelated failures remain failures.

## [2.6.2] - 2026-12-13
### Fixed

- Release gate verification now requires an authoritative trigger for every gate: `ci.yml`, `ai-skills-policy.yml` and `semgrep.yml` must be the push run (a manual `ci.yml` dispatch without `full=true` skips tests, wheel and containers), and the documented procedure aborts when `git fetch` fails instead of comparing against a stale tracking ref.
- E2E trace discovery distinguishes genuine absence of retained traces (`TRACE_NOT_RETAINED`) from read failures; `TRACE_MALFORMED`, `TRACE_UNAVAILABLE`, authorization and transport errors now fail the harness instead of silently reporting "no fixture".
- The readiness driver and its positive-path test accept only identifier-shaped automation owners, so a human-readable alias from an id-less listing can no longer produce `INVALID_ARGUMENTS`.
- The integration registry metadata test validates pagination invariants against each response's own `total_count`, so concurrent registry changes between independent reads cannot fail a correct response.
- The deadline regression test waits deterministically for the abandoned worker to close its session before teardown.
- Registry identity validation now rejects whitespace-only identifiers for entities, devices and areas; blank identities are treated as missing and counted in `_meta.skipped_entries`, and area records fall back from a blank `area_id` to a valid `id`.
- Registry transport failures forward an upstream error code only when it is one Home Assistant is known to emit. Unrecognized codes and unexpected types are dropped, so free-form or credential-like upstream text can never reach the model-visible response.
- The exact-final-revision release procedure fetches `origin/main` before resolving the release SHA, fails when `origin/main` moved away from the reviewed revision, and requires a successful exact-SHA run for every mandatory workflow (CI, AI Skills policy, Semgrep Security Scan, Official MCP client, Full pre-commit, Migration evidence) through the new `scripts/verify_release_gates.sh`.
- The integration registry metadata test now separates source completeness from page completeness: it derives pages from the observed total, verifies intermediate, final and out-of-range pages, and never treats a 1000-record page as a complete snapshot.
- The E2E tool harness resolves required-argument drivers for `get_automation_execution_evidence` and `get_deployment_readiness` from live identifiers and retained traces, fails explicitly when a required driver is unresolved instead of sending an empty object, and keeps a negative test for `INVALID_ARGUMENTS`.
- Composed invocation-kernel tests now prove deadline expiry, permit retention until the worker actually finishes, capacity recovery, cancellation and availability of unrelated operations for the registry read path, plus typed public-operation success and denial projections through the registered tool.

## [2.6.1] - 2026-12-12
### Fixed

- Registry WebSocket reads now inherit the original invocation deadline: the session budget is bounded by the remaining invocation budget and the absolute deadline is handed to the transport, so a timed-out call can no longer retain a worker and concurrency permit after the caller has gone.
- The three registry tools share one source-state contract. Unreadable or undecodable registries fail closed for devices and areas as they already did for entities; an absent source is reported as `_meta.source_state="missing"` with `complete=false` instead of an empty registry; every result carries `source_state` (`complete`, `partial`, `empty`, `missing`) and `complete`.
- Registry records without an authoritative identity (`entity_id`, device `id`, area `area_id`/`id`) are rejected and counted in `_meta.skipped_entries`; a response whose every record is unusable fails closed instead of returning a successful empty page.
- Registry transport failures now return a typed error (`code`, fixed message, and `remote_code` where applicable) instead of raw transport text, so a credential leaked into an exception message can never reach the model-visible response.
- The integration registry metadata test validates completeness and continuation semantics for complete, partial and out-of-range pages instead of requiring `truncated=true`.
- Registry unit tests derive names from the shared fixtures and no longer create temporary directories for mocked storage reads.

## [2.6.0] - 2026-12-12
### Added

- Entity, device and area registry tools can read live registries from Home Assistant through the authenticated WebSocket API (`config/entity_registry/list`, `config/device_registry/list`, `config/area_registry/list`) using the existing bounded, token-redacting WebSocket transport; the blocking read runs off the async event loop and the connection is closed on every path.

### Changed

- All three registry tools report a `source` (`home_assistant_websocket` or `local_storage`), an explicit returned-record field (`returned_entities`, `returned_devices`, `returned_areas`) and a uniform `_meta` envelope (`total_count`, `has_more`, `next_offset`, `limit`, `offset`, `truncated`). `total_entities`, `total_devices` and `total_areas` keep their existing meaning: records in the returned page.
- Registry pagination arguments are validated before any I/O (`limit` between 1 and 1000, `offset` at least 0), malformed registry entries are skipped and counted in `_meta.skipped_entries`, and area records are normalized so both sources expose the identifier as `id` for dependent area tools.
- Registry source selection is explicit and documented in each tool: configured credentials select the live WebSocket read, missing credentials select the local `.storage` file, and a failed live read returns an error instead of silently falling back.

### Fixed

- Changelog reconciliation: release sections restored to Keep a Changelog order (Unreleased first, then 2.5.2 → 2.5.1 → 2.5.0 → 2.4.0 → older), the retry-fix bullet is recorded only under 2.5.2, and the duplicated 2.5.1 section was merged.

## [2.5.3] - 2026-12-08

### Fixed

- Deployment readiness no longer treats trace evidence alone as positive proof: run presence keeps the trigger gate at typed `UNKNOWN` (`TRIGGER_REGISTRATION_UNPROVEN`) and a finished script keeps the behavior gate at typed `UNKNOWN` (`SCRIPT_FINISHED_EFFECT_UNPROVEN`), because retained traces prove execution but never the registered expected trigger, the expected action, or the result-state change; positive verdicts additionally require these evidence classes (original #47 contract).

## [2.5.2] - 2026-12-08

### Fixed

- `make_ha_request` stops retrying immediately after a failure classified as non-retryable (any 4xx with unchanged credentials); previously the retry loop consumed the remaining attempts and backoff sleeps even though the final receipt was already marked `retryable: false`. Transient failures keep the existing backoff and retry contract.

## [2.5.1] - 2026-12-08

### Fixed

- Registry: a rejected invocation (for example a capability inactive in the current deployment profile) answers with a typed `success: false` JSON envelope instead of raising past the registry, which left stdio clients waiting for a response that never arrived.
- The REST tool endpoint keeps mapping kernel rejections to their HTTP statuses (`503` unavailable dependency, `409` target changed, `504` deadline exceeded, `403` forbidden, `429` busy, `502` others) even though the registry now returns the envelope.
- Raw upstream Logbook cassette replay is strict: a recorded response is returned only for a request that matches the recording's command, query mode, context id or entity selection, and exact UTC bounds; extra commands and a replayed query under a different, well-formed context id fail the replay session's recording match (a malformed id is rejected before any backend command), so recorded evidence can never be returned for a different query.

## [2.5.0] - 2026-12-07

### Added
- Raw upstream Logbook cassette replay is strict: a recorded response is returned only for a request that matches the recording's command, query mode, context id or entity selection, and exact UTC bounds, and an extra command fails the replay; a context the collector does not know is rejected before any backend command, so recorded evidence can never be replayed for a different query.
- `get_deployment_readiness` distinguishes a real deployment anchor from a rolling lookback: an explicit `deployment_observed_at_utc` anchors the baseline/post windows at that instant and the joined evidence records `window_basis: DEPLOYMENT_ANCHOR` plus the anchor, while the default stays `ROLLING_LOOKBACK` instead of implying a post-deployment observation; malformed or offset-less anchors are rejected.
- Readiness requires qualifying error-delta evidence: a counts-only comparison can support `READY` only when the post window authoritatively observed zero errors, while an incomplete comparison with observed errors stays undetermined and a newly observed owner signature is an explicit blocking `NOT_READY` regression rather than an untouched green gate.
- Readiness error deltas compare normalized signature identities beside raw counts: equal ERROR counts with a newly observed signature report `NEW_SIGNATURE_OBSERVED` instead of `UNCHANGED`, with new/disappeared/changed signature lists; a bounded signature collection that dropped entries stays `COUNTS_ONLY` and is never treated as proof that no new failure appeared.
- `get_log_insights` and `get_log_timeline` (both accept explicit bounds) report their real window mode: an explicit `since_source_time`/`until_source_time` request sets `window_mode: EXPLICIT_SOURCE_BOUNDS` and no longer advertises the default rolling `time_range_hours`, while the rolling-hours default keeps `window_mode: ROLLING_HOURS`; requested and effective hours stay separate fields.
- `get_log_insights` and `get_log_timeline` accept the same explicit source-local `since_source_time`/`until_source_time` interval as `analyze_log_errors`, so all three tools can compare one frozen historical window with a shared verified UTC receipt; reversed or malformed bounds are rejected, the rolling-hours mode stays the default, and the requested window, observed window and coverage status stay distinct.
- `get_deployment_readiness` joins one owner's evidence into explicit gates: entity-registry identity and disable status, live state, authoritative config-entry lifecycle, bounded execution traces (trigger and finished-run evidence), helper initialization when the caller names helpers, and observation coverage. A gate the read-only surface cannot observe is `UNKNOWN` with a typed reason, an unreadable registry never becomes `ENTITY_MISSING`, and `READY` still requires an attested source digest and complete log evidence, so the tool reports `UNKNOWN` instead of guessing; physical acknowledgement is never inferred.
- Bounded, value-free Repairs evidence: the official `repairs/list_issues` WebSocket command is read through the shared authenticated transport and projected to issue identity, severity, creation time and flags only; translation placeholders, issue data and free-form fields are never returned, an empty active list is explicitly not a clean claim, and every failure is typed. Qualified live on a disposable HA 2026.11.3 instance with both administrator and non-administrator long-lived tokens (the command is not admin-gated upstream); a sanitized recorded cassette with declared provenance accompanies the replay tests.
- `get_recent_state_changes` joins exact execution traces on request: `trace_items` accepts up to five `<automation|script>.<item_id>` pairs, the shared trace collector is invoked with the timeline's exact `start_utc`/`end_utc` window instead of an approximate lookback, and the result carries per-item run identities plus a bounded `causal_timeline` projection. Temporal adjacency is never reported as causation: state rows carry `UNPROVEN_TEMPORAL_ADJACENCY` with `NO_SHARED_PRODUCER_KEY`, a missing trace yields `UNKNOWN_LINK`, and `physical_ack` stays `PHYSICAL_ACK_UNKNOWN` because neither Home Assistant state nor retained messages acknowledge device execution. Continuation pages never rejoin traces.
- Logbook state observations are projected structurally: `get_recent_state_changes` receives only the entity/domain identity, a bounded `state` value, a `record_kind` discriminator and the observation time. Message, name and source text never leave the collector; credential-shaped state text is redacted before bounding and any redaction or truncation is flagged, so the value can never stand in as exact state identity.
- Context-scoped Logbook observations qualify per row: a state observation returned by an exact context query is qualified by the request scope even when the humanified row does not echo the context id, while the joined run must still agree with the row's item/run identity. A context claimed by disagreeing runs (`AMBIGUOUS_CONTEXT_RUN`) or with no joined run (`UNKNOWN_RUN`) keeps request-scope membership but never a run-specific causal link, and a conflict observed on the direct path excludes the row from the fallback.
- Context-query resource accounting is explicit: the joined receipt reports the requested, eligible and omitted-by-limit context counts next to budget skips, and a limit that drops contexts downgrades the join to partial instead of implying a complete observation.
- The state-change timeline distinguishes Recorder baseline availability from continuity: `retention` reports `baseline_available`, `retention_support` (`BASELINE_ONLY`, `PARTIAL_WINDOW`, `NONE`), the observed interval, and `continuity: NOT_ESTABLISHED`, because the history API reports samples and cannot prove that a later interval contains no purge, restart, exclusion, or partial-write gaps. `runtime_generation` replaces bare unknowns with typed records naming why Recorder, boot, and configuration generations are unavailable on this surface and which canonical owner proves each.
- `get_recent_state_changes` correlates current state on fresh requests: per-entity live state with `last_changed`/`last_updated`/`last_reported` provenance, its relation to the requested window, and entity-registry existence from a fresh, shape-validated registry read. Continuation pages keep the frozen timeline and skip live reads. Recorder retention is derived from the earliest returned sample and stays explicit when there are no samples; Recorder and boot generations remain declared unknowns until a supported source proves them.
- Orphan-audit results include a deterministic source generation and an explicit `deletion_authorization: DENIED` receipt; neither candidate nor evidenced findings grant cleanup authority.
- Orphan-audit findings name the runtime sources their owner evidence relied on, and the report carries `runtime_evidence` freshness for the states and config-entry reads. Every result declares `evidence_mode: READ_EVIDENCE_ONLY` with `needs_independent_current_readback: true` and `owner_policy_gate: REQUIRED`, so a consumer must re-resolve ownership before any cleanup.
- Log analysis (`analyze_log_errors`, `get_log_insights`, `get_log_timeline`) shares one bounded evidence contract: raw ERROR/WARNING counts and pattern counts are comparable across the three tools, every result carries a stable evidence digest, and an unchanged source replays the same receipt. `boot_generation` is the digest of the startup marker, so another record of the same boot leaves it unchanged while `excerpt_sha256` tracks the content revision. Each result reports two distinct windows: `covered_utc_window`, the UTC interval spanned by the dated source lines, and `sighting_utc_span`, the interval between the first and last ERROR/WARNING sighting.

### Fixed
- `get_deployment_readiness` fails closed at the final decision: a gate whose state is unknown, missing or malformed can no longer produce `READY`, because the reducer only accepts states on an explicit positive allowlist, and Repairs evidence participates through its own gate where owner-domain issues keep `REPAIRS_ATTRIBUTION_INCOMPLETE` uncertainty instead of being attributed to the named owner.
- The joined readiness receipt binds material identities rather than verdict labels: expected and deployed source digests, owner/entity/config ids, exact log windows and their evidence digests, grouped signatures, helper identities, trace run ids and digest, Repairs issue identities and digest, and boot generation. Helper states are reduced to a bounded classification, so free-text helper values are never serialized, and an invalid Repairs status, coverage, or issue counter degrades the gate to `UNKNOWN` instead of a clean claim.
### Fixed
- The shared WebSocket transport suppresses DEBUG frame records: `websockets` resolves `logger=None` to its default DEBUG logger, which could dump the authentication frame and expose the access token. Every connection owned by the transport now uses a logger that drops DEBUG and lower records while preserving INFO and ERROR diagnostics, and the suppression lives in the logger's `handle()` so an application that sets DEBUG cannot re-enable frame dumps.
- Owner-scoped log receipts distinguish a verified clean claim from an observation: zero owner errors support `OWNER_WINDOW_NO_ERRORS` only when the requested window is fully covered by a single-generation snapshot (`owner_clean_claim: VERIFIED_FOR_COVERED_WINDOW`); partial, rotated, truncated or marker-less coverage reports `OWNER_NO_ERRORS_OBSERVED_UNVERIFIED` instead of a clean verdict.
- Orphan ownership evidence now fails closed on malformed device attribution, empty, padded, duplicate or conflicting config-entry and state rows, unread or degraded owner state, unknown lifecycle states, and unknown per-owner disable status. Runtime evidence records separate config-entry and states observation times, reads owner state before entity state, and never presents the pair as one atomic snapshot. Config-entry search preserves response and registry-join completeness and rejects state filtering when either is degraded.
- The orphan audit reads dashboard files without stale registry-cache payloads, rejects symlinked dashboard path components and directory entries, survives invalid UTF-8 in one storage record while retaining valid siblings, validates dashboard envelopes and declarations, and retains partial coverage for malformed dashboard indexes. Root `group:` declarations are scanned for consumers and reported as their own coverage source; members left behind an unexpanded YAML tag, whether it is the value or the mapping key, downgrade that source to partial. Registries are re-read on every audit, and a registry that is absent, unreadable, not a JSON object, or carries rows without a clean identity is reported unavailable and marks data quality partial; an unavailable entity registry suppresses inferred missing-reference findings, while a valid empty one still supports them, and an unavailable device registry keeps entities whose owner depends on a device as candidates.
 Unresolved YAML tags and unexpanded blueprint includes downgrade coverage; numeric definition IDs are normalized; numeric-state triggers and conditions treat entity-valued `above`/`below` thresholds as consumer references. Raw blueprint instance inputs are excluded from reference scans and blueprint discovery, while unsupported or cyclic visibility metadata downgrades instances to partial instead of treating hidden supplied inputs as active. Script bodies and definition ids share one per-audit `scripts.yaml` snapshot across direct, package and directory includes, with include resolution scoped to lexical directory, depth and ancestry; configured script ids participate in source generation. Direct `script.<id>` calls, including Lovelace `perform_action`, and explicit `entity_id` targets remain consumer references; dashboard templates stay dynamic rather than static; missing or malformed automation attributes and non-timezone-aware trigger timestamps degrade trigger observations; malformed or conflicting state and config-entry rows, including repeated owner IDs with an earlier unusable row, are recorded per ID and cannot supply evidence; a padded owner ID never becomes evidence and invalidates its canonical counterpart in either row order; malformed direct owner links do not fall back to unrelated devices; and missing-reference cap omissions are reported as truncation.
- `get_entity_registry` and `get_entity_registry_batch` fail instead of returning an empty inventory when the entity registry cannot be read, and `search_config_entries` no longer reports a complete state or registry join, and rejects a state filter, when the config-entry registry is absent or unreadable.
- `audit_config_orphans` no longer promotes missing information into `REGISTRY_ORPHAN_EVIDENCED`. A config entry absent from the Home Assistant API counts as owner evidence only when the runtime does not have the entity either; an unavailable states read, a live entity, a transitional owner state, or an unattributed owner keeps the entity a candidate and names the gap.
 Automation and script registry entries are backed by the definitions found in `automations.yaml`, `scripts.yaml`, packages, and `configuration.yaml`, and `configuration.yaml` automations are scanned for references. Disabled entities and the entities of a disabled config entry are never evidenced, because a disabled object has no runtime state by design. Config-entry states are read through the shared lifecycle fetcher, which now ignores list items that are not objects. `script:` and `scene:` keys in `configuration.yaml` are scanned like `automation:`, and a root file that could not be read keeps its failed status. Entities listed under an `entities` key, as scenes and package groups do, are counted as references. The audit follows the layout Home Assistant really uses: a blueprint instance resolves only under `blueprints/<domain>/`, template blueprints are resolved, labeled sections such as `automation manual:` and `template presence:` are scanned, and dashboards declared under `lovelace.dashboards` are read. A malformed runtime or config-entry row, an unreadable dashboard storage file, a missing default YAML dashboard and a `failed_unload` owner state never prove absence, a live or restored entity under an arriving owner is not promoted, a source definition that is still present keeps the entity a candidate even when its config entry reports `not_loaded` or `failed`, and blueprints with shared aliases or a reference cycle are walked once.
- The orphan audit reads every dashboard that Home Assistant stores: named storage dashboards in `.storage/lovelace.<id>`, the file a dashboard declares with `filename`, and `ui-lovelace.yaml` for a default YAML dashboard. A dashboard that is declared but cannot be read, or that is a symlink, downgrades UI coverage to partial instead of a completed scan. Blueprint defaults are substituted for inputs an instance does not set, reading `blueprint.input` with nested input sections flattened; an instance that leaves an input undefined downgrades blueprint coverage to partial. Every dynamic reference is classified and only the returned list is bounded, and a template expression from which no literal entity id can be read, such as one that computes it, also counts as an unresolved dynamic reference that keeps the scan incomplete.
- Unbounded log analysis keeps undated ERROR/WARNING records before the first dated record instead of treating them as outside a window that was never requested. Dated ERROR/WARNING records are counted before traceback extraction, including the traceback header and records inside an open traceback span, so raw counts, owner receipts, analysis outcome, and clean-claim gating agree. Traceback exception classes are extracted from the parsed message rather than the timestamped source line.
- Execution trace evidence now shares the invocation deadline across connection setup, blocking frame sends, authentication, and all WebSocket reads, reports `DEADLINE_EXCEEDED` distinctly, rejects malformed UTC normalization and non-string domains, fails closed on trace identity conflicts, and reports credential authentication without claiming the handshake proves token class.
- Execution trace evidence uses Home Assistant's official `get_config` WebSocket command and includes a sanitized real-HA cassette covering administrator trace reads, stable replay, and non-administrator denial.
- `get_deployment_readiness` joins the remaining evidence sources: bounded current and previous log windows are compared through the canonical log evidence contract only when the clock is caller-trusted, both windows are fully covered snapshots and owner attribution is exact; otherwise the error delta stays UNKNOWN with a typed reason. Repairs evidence is read through the shared WebSocket collector and classified as owner-domain or unrelated, with the explicit note that an empty active list is not a clean claim. Log windows carry coverage, boot generation, attribution class and global critical components; unrelated errors surface as separate findings instead of changing the owner verdict.
- Coverage semantics stay explicit: `SOURCE_SNAPSHOT_ONLY` and `RETAINED_TRACES_ONLY` are no longer treated as complete observation, so only a verified requested window and verified trace window can satisfy the observation gate; the joined evidence digest therefore binds the material source statuses, memberships, log/Repairs statuses and context statistics.
- `get_deployment_readiness` runs inside the kernel's bounded blocking-worker pool: the operation registry routes the tool by module, so a client timeout or cancellation keeps the concurrency permit and worker capacity until the underlying Home Assistant reads finish instead of freeing them early.
- Owner-scoped log receipts classify attribution instead of matching substrings: an exact component (or dotted suffix on a component boundary) counts as owner evidence, a substring match is reported as `SUBSTRING_ONLY`, and a missing exact match as `NO_EXACT_MATCH`; either non-exact class forces `UNVERIFIED`, so a decoy component can never produce a clean owner claim. The attribution class, matched components and exact/substring counts are part of the receipt and its evidence digest.
- `diagnose_post_update_integrations` reads config-entry lifecycle from the authoritative `GET /api/config/config_entries/entry` response instead of the config-entry storage file, which carries no state: loaded and failed counts now come from real entry states, an entry the shared resolver cannot classify stays `UNKNOWN` instead of being counted as failed, and the result declares the lifecycle evidence source and completeness. `get_integration_health` classifies entries through the same shared resolver with per-entry entity counts.
- Hostname resolution releases the same bounded semaphore it acquired, preventing resolver work that outlives its caller from corrupting another request's capacity accounting.
- Template coverage resolves bounded nested `!include` and directory include forms, including `!include_dir_merge_list`, and reports inaccessible or unsupported required sources as insufficient coverage instead of a completed scan.
- Source generation hashing, include resolution, and every static reference walk handle cyclic and shared YAML aliases by visiting each node once rather than expanding alias trees. Include resolution is additionally bounded by a per-source container budget and reports incomplete coverage when the budget runs out. The source generation digest tags each node with its kind, so an empty mapping, an empty sequence, and an equal-looking scalar never share a digest.
- Rolling-hour windows are computed from elapsed UTC time, so a window that crosses a daylight-saving transition keeps its requested length, and an open-ended window is no longer reported as complete when the log starts after the requested bound.
- A local time that is skipped or occurs twice in the source timezone no longer receives a silently chosen UTC instant: a requested window or sighting span that depends on it is reported as unverified.
- Log records are read from the header at the start of the line, so a continuation line that quotes a timestamp and a severity is no longer a dated record, and a header timestamp that names no real instant counts as a parsing gap instead of failing the whole analysis.
- Boot identity is derived only from the record Home Assistant core writes in `async_start`: a dated INFO record of the `homeassistant.core` logger whose message is `Starting Home Assistant` or `Starting Home Assistant <version>`. A message that only begins with the phrase and the separate `Starting Home Assistant core loop` record are not markers, so one boot counts one marker. `excerpt_sha256` is taken over an unambiguous line sequence, so two excerpts that differ only in a line break no longer share a content revision (evidence contract 4).
- A requested window counts as reached when the dated source extent reaches its bounds, not only the lines inside it; a selected line or sighting whose local time has no single exact instant keeps its UTC span `UNVERIFIED`; and a clean claim also requires the requested and covered UTC windows to be verified (`REQUESTED_WINDOW_UNVERIFIED`, `COVERED_WINDOW_UNVERIFIED`).
- A rolling window stops at the captured end time when the caller supplies a trusted source timezone, and records dated after it are counted as `dated_lines_after_captured_end`. Without a trusted timezone the window stays open at the end, because the capture time is then the host's wall clock and must not drop records of a source that keeps another clock. Under a trusted timezone the rolling tools decide membership on instants rather than on local strings, so in the repeated hour of a fall-back transition a record written before the capture is not excluded as after it, and a local time that occurs twice or never is kept when either of its neighbouring instants lies in the window.
- The timeline's `observed_source_window` is the dated source extent of the window; the severity-only range moved to `severity_sighting_window`.

## [2.4.0] - 2026-11-27

### Added
- Log analysis results carry source-bound evidence: bounded source windows, startup/boot and rotation identity, trusted UTC observations, and a stable evidence digest. `analyze_log_errors` also accepts optional source-local `since_source_time`/`until_source_time` bounds, a trusted `source_timezone` or fixed offset, and an `owner_component` scope; exact UTC evidence is emitted only when the caller supplies a trusted offset.
- History results retain `unknown` and `unavailable` states and expose recorder coverage limits, including unavailable or partial recorder windows, so consumers can distinguish observed state changes from missing history. `get_recent_state_changes` accepts optional timezone-aware ISO `start_utc`/`end_utc` bounds for an exact UTC window; when `end_utc` is omitted, the window ends at the current time.
- The orphan-reference audit scans package includes, template configuration and referenced blueprint paths, reports per-source coverage, and returns advisory candidates without automated cleanup authority. Missing package or blueprint evidence can no longer be interpreted as proof that an entity is unused; blueprint instances are not expanded.
- A shared runtime-pin check validates the installed FastMCP, MCP and Starlette versions against `constraints-ci.txt` in release and interoperability workflows. Official-client and migration workflows derive the expected server version from canonical `version.py`. A release-smoke protocol test binds those workflow claims to the assessed source revision.

### Changed
- `get_integration_health` now returns a successful `readiness: UNVERIFIED` response when no matching state entities are observed instead of failing as "Not Found / No Entities". Config-entry lifecycle remains a separate `UNKNOWN` result when authoritative lifecycle evidence is unavailable.
- `get_entity_state_history_summary` caps `states_breakdown` at 32 labels, prioritizes `unknown` and `unavailable`, and reports the omitted-label count so high-cardinality numeric sensors cannot produce an unbounded response.
- Release and interoperability workflows no longer hardcode the server version; they read `version.py` from the assessed checkout.

### Fixed
- Supervisor log searches and diagnostics preserve non-ASCII text in UTF-8 responses without a declared charset. The missing previous-boot diagnostic names the actual `/api/hassio/core/logs/boots/-1` endpoint.
- Config-entry details and integration health prefer the authoritative Home Assistant config-entry API. Post-update diagnostics count unknown lifecycle states instead of promoting missing evidence to healthy.
- Log error summaries no longer report false-green results when source identity, boot/rotation generation or time-window evidence is incomplete. Cache identity and summaries are bound to the actual bounded source content.
- Package includes now resolve a parent `homeassistant: !include homeassistant.yaml`, per-package `room: !include room.yaml` values, nested direct includes such as `automation: !include room-automations.yml`, and directory directives inside package bodies. Paths are relative to the including file and constrained to the configuration root. Directory directives recurse through visible `.yaml` files while matching Home Assistant's exclusions for hidden files, hidden subdirectories and `secrets.yaml`; they preserve the distinct `list`, `named`, `merge_list` and `merge_named` mapping semantics. Real YAML tags are distinguished from literal text, collection cycles are omitted without aborting valid siblings, enumeration errors downgrade coverage, and unresolved or unsupported includes mark coverage `PARTIAL`/`FAILED` instead of `SCANNED`. Empty include arguments are rejected, empty files follow Home Assistant loader semantics, and parent includes resolve only the packages subtree for package coverage.
- Exact-window history queries URL-encode `end_time`, preventing Home Assistant 400 responses caused by raw timezone offsets in the query string.

### Dependencies
- Updated the constrained Python stack to FastMCP 3.4.11, MCP 1.30.0, Pydantic 2.14.3, Starlette 1.10.0 and Uvicorn 0.54.0, with matching `pyproject.toml`, `requirements.txt`, build-system and development pins. Clean constrained installation, dependency checks, unit/protocol tests and wheel construction use the same source of truth.
- Updated pinned GitHub Actions across CI, migration evidence, official-client, Semgrep and protected publication workflows while preserving exact-digest quarantine and promotion boundaries.

### Corrections
Correction: 1.1.5 contained a duplicate `Added` heading; its two blocks are consolidated without changing the recorded release behavior.

## [2.3.0] - 2026-09-11

### Security
- `make_ha_request` refuses to send the Home Assistant bearer token over cleartext HTTP to non-local destinations (CWE-319): HTTP remains allowed for loopback and private/link-local/unique-local addresses, and for hostnames that resolve exclusively to such addresses. Every hostname — single-label, mDNS-style, and fully qualified names alike — is resolved fresh on every request, all returned addresses must be private, and the request is pinned to the validated address with the original authority preserved in the `Host` header. Public cleartext destinations fail with `INSECURE_TRANSPORT` before any request is sent. HTTPS destinations are unaffected. Deployments serving Home Assistant over public cleartext HTTP must switch to HTTPS.

### Fixed
- `search_config_entries`, `get_config_entry_details`, and `diagnose_config_entry` are synchronous tools again: they execute in the bounded tool executor instead of running blocking Home Assistant requests directly on the MCP event loop, where a slow or unreachable instance stalled every concurrent invocation.
- `get_previous_logs` and every `log_source="previous"` operation on Supervisor-backed installs now read the actual previous boot (`/api/hassio/core/logs/boots/-1`); the previously used boot index `0` is the current boot, so the tools silently analyzed current logs.
- `get_log_insights` no longer mislabels Supervisor-proxy-served lines as `api_fallback` and keeps the real source metadata.
- New helper docstrings document `Args`/`Returns`, and log/config-entry test payloads use generic fixture names instead of hardcoded component identifiers.

### Added
- Recorded-cassette protocol coverage for the two newly supported surfaces: a sanitized live recording of `/api/config/config_entries/entry` (61 generic-titled samples of 253 real rows preserving the real state distribution, including `setup_retry`) and the Supervisor proxy plain-text surfaces (current boot, previous boot at offset `-1`, recorded live 404 on a Container install), exercised end to end without mocks through a local replay server.
- Smoke coverage for `search_config_entries` (API-backed states, state filtering) and integration coverage for `setup_retry` filtering plus honest `summary_only` state counts.
- A repository dependency-contract check keeps the runtime ranges in `requirements.txt` identical to `pyproject.toml`, so the documented install path cannot drift from the enforced FastMCP 3.4.x hold-back (protocol suite).

### Dependencies
- Dependency group updates: `anyio` 4.15.0, `ast-serialize` 0.9.0, `cyclopts` 4.24.0, `mcp` 1.29.1, `ruff` 0.16.6, `sse-starlette` 3.4.10, `starlette` 1.6.0. `fastmcp` stays on the 3.4.x line: FastMCP 4.x requires `mcp>=2.0.0`, which conflicts with the held-back `mcp` 1.x line; Dependabot now ignores `fastmcp`/`fastmcp-slim` semver-major updates alongside `mcp`.

## [2.2.0] - 2026-09-11

### Fixed
- The log tool family (`analyze_log_errors`, `search_logs`, `get_recent_logs`, `get_previous_logs`, `get_log_timeline`, `get_log_insights`, `get_startup_errors`, `get_component_logs`) works again on HA OS and Supervised installs where Home Assistant 2025.11+ no longer writes `home-assistant.log`: when the file is absent, tools read the same records through the Supervisor proxy (`/api/hassio/core/logs`, previous boot via `/api/hassio/core/logs/boots/0`) before falling back to `/api/error_log`, and Supervisor ANSI colour codes are stripped before parsing. Core/Container installs (Supervisor answers 404) keep the explicit file-path error. The tool registrations now also pass the configured Home Assistant credentials to the log handlers, which previously never received them, leaving every API fallback dead.
- `search_config_entries` reports the real per-entry `state` from `GET /api/config/config_entries/entry` instead of deriving a guess from `.storage` and the entity registry, which mislabeled a failed (`setup_retry`) integration as `loaded` and changed the reported state with the `with_entities` flag. When the API is unreachable the `state` field is omitted rather than guessed, a `state` filter fails explicitly, `summary_only` reports honest per-state counts, and state filtering no longer performs per-entry entity lookups.

## [2.1.0] - 2026-09-10

### Added
- Budget-aware context generation at the source (issue HAMCP-69EA3F-1). The context generator accepts generation options `profile` (`full`, `agent`, `compact`), `max_output_bytes` (byte budget), an explicit `include_sections` selection with alias support (`runtime`, `health`, `provenance`, `logs`), boolean source-category switches `include_repository_files` and `include_storage_records`, and the overflow policy `on_budget_exceeded` (`auto`, `fail`, `truncate`; `auto` keeps the historical fail-closed behavior for the default `full` profile and truncates whole sections for `agent`/`compact`). Environment equivalents: `HA_CONTEXT_PROFILE`, `HA_CONTEXT_SECTIONS`, `HA_CONTEXT_DETAIL`, `HA_CONTEXT_INCLUDE_FILES`, `HA_CONTEXT_INCLUDE_STORAGE`, `HA_CONTEXT_ON_BUDGET_EXCEEDED`. The REST `POST /api/context/generate` endpoint accepts `profile`, `maxBytes`, `sections`, `repositoryFiles`, `storageRecords`, `include_files`, `detail`, and `onBudgetExceeded`, rejecting conflicting alias values and out-of-range byte budgets with HTTP 400. Explicit section selections always include the mandatory floor (executive summary and source provenance) so every artifact keeps its completeness record.
- Generation results explicitly report `output_bytes`, `uncompressed_bytes`, `output_sha256`, `profile`, `profile_revision`, `max_bytes`, `generated_at`, `requested_sections`, `selected_sections`, `rendered_sections`, `omitted_sections` (with exact per-section byte sizes and reasons), and `truncated`, so consumers can verify what they received. `selected_sections` reflects the effective selection including the mandatory floor. Rendering stages each section through a disk-spooling buffer and streams accepted sections to the artifact in bounded chunks, so staging never retains an additional fully encoded section in memory. Budget-truncated artifacts carry an in-artifact Generation Notes section listing every omitted section with its exact staged size and retrieval guidance, and the source provenance section reports collection-scope completeness (the source completeness value never claims artifact completeness for budget omissions). The artifact format version constant is bumped accordingly. The mandatory floor fails the run explicitly when it cannot fit.
- Repository config file bodies and safe `.storage` records are now independently suppressible source categories. Disabling either records an explicit `policy:` skip entry in the provenance matrix instead of silently omitting data.
- New unit coverage for section/profile resolution, overflow policy resolution, budgeted staged rendering (including streaming above the copy chunk size and UTF-8 budget boundaries), artifact digest, configuration and REST option normalization (including alias-conflict and upper-bound rejection), the provenance policy-skip split, the artifact timestamp contract, the public generation-result contract, sensitive-canary absence under every profile, last-known-good download after a failed regeneration, a representative large-instance regression (realistic entity/device/area registries and structured automations) proving the operational profile stays bounded under a documented byte cap, and a large-source regression proving a legacy >50 MB context now yields a bounded artifact with explicit omissions.

### Changed
- Context artifacts timestamp their header and footer with timezone-aware ISO 8601 values instead of naive local time, and the artifact format version is owned by a single `CONTEXT_FORMAT_VERSION` constant instead of separate hard-coded strings.
- The REST OpenAPI document now describes the four `/api/context/*` routes alongside the tool routes.
- Update pinned GitHub Actions revisions from Dependabot PR #36 while preserving the current publish build-backend validation.
- Adopt the pip-group updates from Dependabot PR #35 except `fastmcp`, `fastmcp-slim`, `mcp`, and `starlette`, which keep their previous pins: with the candidate stack (FastMCP 4.0.1, MCP 2.1.1) installed, the hosted CI protocol suite fails its negotiated-protocol-revision check (run 34470052947), and the repository's Dependabot guard intentionally holds MCP 2.x back while FastMCP 3.4.x requires `mcp<2`. The `pydantic-core` constraint stays removed so Pydantic's exact dependency remains authoritative.
- Align the CI build-tooling pins (`build`, `setuptools`, `wheel`) with the updated constraints across `ci.yml`, `migration-evidence.yml`, `official-client.yml`, and `publish.yml`, resolving a `ResolutionImpossible` conflict introduced by the bump.
- Add an explicit `httpx` development dependency: `scripts/verify_runtime_endpoints.py` and `scripts/verify_official_mcp_client.py` import it directly, and it is no longer guaranteed transitively.

### Fixed
- Malformed JSON bodies to `POST /api/context/generate` — including bodies with invalid UTF-8 sequences — now return HTTP 400 instead of being treated as an empty defaults request or surfacing a server error.
- The generation worker no longer parses budget-related environment variables: an explicitly validated REST request can never be invalidated by host-side `HA_CONTEXT_PROFILE`, `HA_CONTEXT_DETAIL`, `HA_CONTEXT_SECTIONS`, `HA_CONTEXT_INCLUDE_FILES`, `HA_CONTEXT_INCLUDE_STORAGE`, or `HA_CONTEXT_ON_BUDGET_EXCEEDED` state. The REST worker takes profile, section, source, and policy options exclusively from the validated request; when `maxBytes` is omitted, it falls back to `HA_CONTEXT_MAX_OUTPUT_BYTES`.
- The context generator no longer falls back to an implicit Home Assistant host: when `HA_URL` is unset, network collection stays disabled even when `HA_TOKEN` is set, so the token can never be transmitted to an implicit plain-HTTP endpoint. The server-side `RuntimeSettings` default changed the same way, so the REST context worker can no longer hand the generation child an implicit host either. Deployments that want API sources set `HA_URL` explicitly.
- Child-process failures are classified at the child boundary into stable codes (OSError subclasses report `DEPENDENCY_UNAVAILABLE`; post-dispatch runtime errors report `INTERNAL` instead of being mislabeled as input errors), and parent-side publication I/O failures also report `DEPENDENCY_UNAVAILABLE`.
- Context publication bookkeeping is committed inside the generation task before its result future resolves, so a task reported as completed is immediately downloadable and the last-known-good artifact can never regress behind an asynchronous bookkeeping window.
- The context status response distinguishes terminal failure classes through a stable `error_code` (`DEADLINE_EXCEEDED`, `INVALID_ARGUMENTS`, `BUDGET_EXCEEDED`, `GENERATION_FAILED`, `DEPENDENCY_UNAVAILABLE`, `INTERNAL`) instead of collapsing every failure into a generic message; a fail-policy run whose well-formed request cannot satisfy its byte budget reports `BUDGET_EXCEEDED` rather than invalid input.
- Public context task identifiers are generated from a cryptographically secure random source with at least 128 bits of entropy.
- The local `docker build` path (root `Dockerfile`) pins the same build toolchain as CI (`build` 1.6.0, `setuptools` 84.0.0, `wheel` 0.48.0), restoring local image builds after the build-tooling bump left the root image builder behind `pyproject.toml`'s exact build requirements.

## [2.0.0] - 2026-08-12

### Live-HA Verification
- Operator validation performed during PR #22 against deployed revision `4dd4ada` on Home Assistant 2026.5.1 reported 1,251 unit/protocol, 87 smoke, 278 integration, and 174 e2e checks green, with 158 MCP tools (145 without dev tools) and a healthy container. This operator record is distinct from the checked-in revision-bound evidence in `docs/evidence-live-27d32c9b.md`, which applies only to the revision named there and must not be used to certify later heads.
- Dependency drift resolved: the plain `Dockerfile` now installs the runtime with `-c constraints-ci.txt` and runs `pip check`, matching the pinned `Dockerfile.release` dependency graph (fastmcp 3.4.6, starlette 1.4.1, uvicorn 0.52.1).
- Smoke and e2e filesystem tests discover the configuration root from `list_directory` instead of hardcoding `/config`; verified against a container running with `HA_CONFIG_PATH=/srv/ha-config`.
- TrustedHost x auth matrix verified: allowed LAN host + bearer succeeds, disallowed host rejected (400), missing/wrong bearer rejected (401), `MCP_ALLOWED_HOSTS=*` fails configuration.
- Script/scene tests verified standalone (no order dependence) with pure v2 JSON envelope responses.
- Redaction verified with artificial secrets (9/9), log sanitization, and real tool responses.
- Context generation failure/recovery verified: parallel generate yields controlled 409 CONFLICT, deadline-killed workers leave no zombies, next generate starts cleanly.
- Performance verified: no regression of `diagnose_automation_aliases` to ~120s (1.7-4.6s), 8 parallel read-tools succeed without BUSY or executor leak.

### Breaking Changes
- Removed the legacy two-endpoint HTTP+SSE transport. The supported MCP transports are now stdio and Streamable HTTP only.
- The network MCP deployment now uses an explicit hardened ASGI application with bounded request/header sizes, trusted Host policy, exact-origin CORS policy, connection limits, and explicit stateless/stateful mode.
- Public capability discovery now separates supported and active transports/components and reports server, SDK, protocol, and deployment-profile identity.
- The project major version is now 2.0.0 because transport and public health/discovery semantics changed incompatibly from the 1.x line.

### Security Hardening
- Final tool responses are recursively redacted at the application-owned operation boundary using key-aware credential filtering plus token/JWT/IP pattern sanitization.
- Blocking coroutine adapters in the storage tool family run through the bounded invocation executor instead of blocking the MCP event loop.
- Async admission cancellation no longer leaks semaphore permits while a background semaphore acquire is still running.
- REST and MCP HTTP request bodies and aggregate headers are bounded before application parsing.

### Verification Added
- Added official `mcp` Python SDK interoperability smoke tests for the exact installed wheel over stdio and the exact container over authenticated Streamable HTTP.
- Added regression tests for credential redaction, async admission cancellation, blocking-coroutine isolation, JSON-schema generation for unions/generics, HTTP request limits, and manifest/server version consistency.

### Added — ai-skills Standard Alignment
- Added `ai-skills.lock.yaml` binding this repository to the pinned
  `paulomac1000/ai-skills` revision `b54fc6b27ea80b36a70d5de73445970e17f55789` with per-skill content digests.
- Re-pinned the CI documentation validator and adoption target to the immutable
  `b54fc6b27ea80b36a70d5de73445970e17f55789` revision from the
  `fix/unified-contract-release-hardening` line; the consumer lock, validator, and
  migration evidence now identify the same immutable revision.
- AGENTS.md now passes the `agents-md-architect` strict validation: explicit
  completion contract (Definition of Done), reasoned context-budget waiver,
  repository-relative references, and no path-like code spans.
- Added a recorded real-Home-Assistant cassette test
  (`tests/protocol/cassettes/recorded_ha_upstream.json`) that replays sanitized
  real REST and WebSocket payloads through the snapshot collector, satisfying the
  AGENTS.md requirement for recorded (not hand-crafted) upstream data.

### Fixed — Real-Instance Defects Found by the Live Test Run
- `diagnose_automation_aliases` no longer reloads the full automations file once
  per duplicate group; it passes the already-loaded automations into
  `_compute_overlap`. On a live 131-automation instance this cut the tool from
  >120 seconds (where it silently starved the shared invocation pool) to ~4.5s.
- `_augment_result` now merges the invocation envelope into tool-provided `_meta`
  instead of overwriting it, preserving pagination markers such as `truncated`
  and `total_count` on `get_entity_registry` and friends.
- The backend health probe now retries for up to 10 seconds at startup and a
  background reconciliation thread re-probes a degraded backend, so a transient
  startup failure no longer permanently disables every `ha.read` capability.
- `search_files`, `get_area_automation_summary`, `diagnose_energy_setup`,
  `get_automation_conflicts` received realistic deadlines matching measured
  cold latency on a live instance (5480-file config scans).
- `Dockerfile` copied the built wheel to a directory instead of a filename,
  fixing `Invalid wheel filename` when building the development image.

### Changed
- Integration tests now build the MCP server through the production composition
  root (`server.create_mcp_server()`) instead of hand-registering tools on a
  bare FastMCP instance, exercising the operation registry, fail-closed
  manifests, and invocation kernel against real Home Assistant.
- The public `/health` endpoint is deliberately minimal (liveness only); the e2e
  test now asserts tool counts through `/api/health/details`.
- The e2e context-generator overwrite test asserts a single document header
  instead of near-identical file sizes, which are inherently unstable on a live
  instance.
- Unit and protocol tests no longer hardcode the tool catalog size and an
  autouse fixture restores `tools.manifests` global state, removing cross-test
  pollution between suites.
- Updated stale test counts in README and the response-format smoke skip set.

### Tests

- Exact-head hosted CI verifies 1,234 unit tests and 17 protocol tests across supported Python lanes, plus clean-install wheel and amd64/arm64 container artifact gates.
- Live Home Assistant smoke, integration, and E2E results are separate operator validation for deployed revision `4dd4ada`, not provider-backed exact-head evidence for later commits. The checked-in `docs/evidence-live-27d32c9b.md` remains bound to `27d32c9b` and does not certify later branch heads.

## [1.6.0] - 2026-06-11

### Added — New Tools (5)
- `compare_templates` — evaluates two Jinja2 templates side by side and highlights differences
- `get_automation_entity_id` — resolves automation alias or unique_id to the entity_id
- `get_context_chain` — traces `context.parent_id` chain for entity state changes
- `resolve_blueprint_automation` — substitutes blueprint inputs and returns resolved
  automation YAML
- `get_cache_stats` — exposes registry cache hit/miss statistics

### Added — Automation Diagnostics
- `get_automation_choose_summary` — structured choose-block analysis available via
  `diagnose_automation(detail_level="full")`

### Added — Parameter Extensions
- `detail_level` parameter on `get_automation_usage_stats` — `full` mode adds logbook traces,
  state changes, and context chain to usage statistics
- `include_entity_id` parameter on `search_automations` — resolves entity_id from entity
  registry for each matching automation
- Batch support for `get_entity_details` — accepts comma-separated entity IDs for
  multi-entity registry metadata retrieval
- `compact` mode on `get_entity_details` — returns only essential fields (entity_id, name,
  icon, area_id, platform, unique_id, original_name)
- Enhanced `compact` mode on `get_entity_state` — domain-specific attribute retention
  (preserves brightness/color for light, temperature/humidity for sensor/climate,
  current_consumption for switch)
- `detail_level` and `include_context` parameters on `get_entity_dependencies` —
  controls verbosity and optionally includes surrounding YAML context
- `detail_level` parameter on `list_automations` — `summary` mode for alias+mode only
- `detail_level` parameter on `get_entity_state_history_summary` — controls verbosity
  of history summary output
- `include_entity_id`/`include_entities`/`include_disabled`/`include_states` parameters
  on `search_entities`, `get_device`, `get_integration_entities` — consistent
  `include_*` pattern for controlling entity detail in results
- `compact` mode on `get_entity_state_history_summary` and `search_entities` — minimal
  response format for token efficiency

### Added — Infrastructure
- Shared `_build_history_url` helper in `utils.py` — prevents URL-encoding regression bugs
- Log file read cap at 10,000 lines with `_meta.truncated` indicator
- HA API fallback for `get_log_insights` when log file not found
- Registry pagination (`limit`/`offset`) on 4 tools: `get_entity_registry`,
  `get_device_registry`, `get_area_registry`, `get_config_entries`
- `data_quality` field on all 4 composite diagnostic tools
- 3 new pre-commit hooks: `validate-registry-names`, `detect-url-encoding`,
  `detect-naive-datetime`

### Added — Test Infrastructure
- 67 new integration tests covering previously untested tools
- 158 E2E parametrized smoke tests (one per tool)
- Integration test CI job (advisory, non-blocking)
- Structural smoke test assertions beyond `success: True` check

### Changed
- 6 tools converted from naive `datetime.now()` to timezone-aware `datetime.now(UTC)`
- History and logbook endpoints now use 30s timeout (was 10s default)
- `make_ha_request` timeout tuned for slow endpoints
- `_REQUIRES_PARAMS` in smoke tests corrected (6 added, 12 removed)
- `validators.py` deleted (dead code, 0 callers)
- Docstrings fixed for `get_automation_dependencies` and `entity_get_context_tree`
- Test dependencies moved from `requirements.txt` to `pyproject.toml` optional dev
  dependencies (`[project.optional-dependencies] dev = [...]`)
- Coverage configuration added to `pyproject.toml` under `[tool.coverage]` — `fail_under = 80`
- Enforced comma-separated string convention for all batch entity ID parameters across
  the codebase for consistency

### Fixed — Bugs
- `get_lovelace_entity_usage` — wrong registry key `lovelace.dashboards` (dot) →
  `lovelace_dashboards` (underscore), matching Home Assistant's actual storage
  convention. Previously returned empty results.
- `get_history_batch` and `investigate_entity` — removed `urllib.parse.quote` from
  history URL construction, preventing API errors on some HA versions
- `search_automations_by_entity` — now detects entity references in
  `use_blueprint.input` (blueprint automations)
- `audit_config_orphans` — added `data_quality` field when states API fails
  (was silent empty)
- `hacs_get_update_count` — fixed `'str' object has no attribute 'get'` error
  (repositories is dict, not list)
- `list_automation_categories` — fixed `'str' object has no attribute 'get'` error
  (category items can be strings)
- Added `isinstance` guards for tag, zone, and category registry items to prevent
  future `AttributeError` on string data
- `resolve_blueprint_automation` — added `automation/` domain prefix fallback when
  blueprint path lacks it

### Fixed — CI and Infrastructure
- Fixed broken `docs-validation.yml` workflow — the `validate_docs.py` script referenced
  in the workflow was not available in the repository; validation is now gracefully skipped
  with a clear message
- Added version sync check between `version.py` and `pyproject.toml` in CI pipeline —
  ensures version strings stay aligned across builds

## [1.5.0] - 2026-06-01

### Added — 13 New Diagnostic Tools (21 gaps from todo.md)
- `diagnose_stuck_helpers` (Gap 5) — detects input_boolean/timer/counter stuck in one state
- `diagnose_stale_entities` (Gap 7) — detects silently-frozen entities via last_updated
- `diagnose_orphan_references` (Gap 9) — cross-refs entity_ids vs /api/states for ghosts
- `search_inside_automations` (Gap 10) — full-text search on loaded RAM automations (zero I/O)
- `list_automation_categories` (Gap 15) — read-only category registry access
- `get_entity_registry_batch` (Gap 17) — filtered entity registry reads by ID and field
- `diagnose_uncategorized_automations` (Gap 18) — finds automations with empty categories
- `validate_automation_names` (Gap 19) — 7-rule naming convention validator
- `diagnose_category_alias_mismatch` (Gap 21) — cross-checks alias prefix vs assigned category
- `get_device_triggers` (Gap 8) — reads MQTT/Zigbee device automation triggers
- `diagnose_entity_threshold_proximity` (Gap 13) — sensors near automation thresholds
- `get_template_entities_batch` (Gap 2) — batch reads for template entity code
- `list_automation_categories` module (`tools/categories.py`) — new module
- `diagnose_stuck_helpers` module (`tools/helpers_health.py`) — new module

### Added — Extensions to Existing Tools
- `get_template_entity_code`: YAML template scanning via HomeAssistantLoader (Gap 1),
  includes file_path, line_start, line_end metadata (Gap 3)
- `diagnose_template`: detects `now()` without periodic trigger — stale_timer_risk warning (Gap 4)
- `diagnose_automation`: detects delay→state-change fragile pattern (Gap 6)
- `diagnose_automation_aliases`: functional overlap detection — trigger overlap, action overlap,
  stale duplicates, overlap score with conditions (Gap 11, 14)
- `get_entity_state`, `get_all_states`, `get_states_filtered`: compact mode (Gap 12)
- `get_entity_state_history_summary`: group_by=hour/day aggregation (Gap 12)
- `search_automations`: category filter parameter (Gap 20)
- `get_entity_registry`: added categories and labels fields (Gap 16)
- `register_state_tools`: explicit HA_CONFIG_PATH parameter

### Added — MCP Standard Compliance
- Extended error format: `create_error_response(code, message, retryable, suggestion)`
- `_error_response()` now accepts both str and dict (backward compatible)
- Structured errors with `code`/`message`/`retryable` used in new tools
- `GET /api/tools` now returns `tool_count` alongside `total` (Rule 2c)
- `GET /api/health` and port 9091 `/health` return `tool_count` consistently
- Explicit manifests for 12 dev_tools (not auto-READ)
- `tool_count` field consistency across all 3 endpoints (9091, REST health, REST tools)

### Fixed — L1/L2 Violations from Standard Audit
- `filesystem_explorer.py`: rewrote all `_do_*` to return dicts (not JSON strings),
  added `try/except Exception` to 3 tool wrappers, added structured error responses
- Fixed 6 `_do_*` functions returning `{error: ...}` without `success: false` field
  (storage.py, composite.py)
- Replaced `json.dumps()` with `_error_response()` in 7 cache-miss error paths
  (states.py, blueprints.py) — fixes `sanitize_response_data` bypass

### Fixed — CI Gate
- `ruff format`: 16 files reformatted, now clean
- `mypy --strict`: 4 errors fixed, now 0
- `bandit`: added `# nosec B506` to 2 yaml.load calls
- `ci.yml`: tool count updated 122→134
- `blocklist`: added prefix matching for `auth_provider.*`

### Fixed — Test Infrastructure
- Unit tests now hermetic — removed `.env` loading from `tests/fixtures.py`
- `test_server.py`: mocked `make_ha_request` to prevent real I/O
- `tests/integration/conftest.py`: added missing `register_blueprint_tools` import

### Fixed — Two-Layer Pattern
- `tools/entity_dependencies.py`: extracted `_do_get_entity_dependencies`,
  `_do_get_entity_consumers`, added `try/except Exception` wrappers
- `tools/integrations.py`: extracted `_do_get_integration_entities`,
  `_do_get_integration_summary`, added exception handlers

### Fixed — Bugs
- Context generator early-binding: modules changed from `from .constants import HA_URL`
  to `from . import constants` with `constants.HA_URL` access — `generate_context_file()`
  parameters now propagate correctly
- REST bridge: `call_tool_endpoint` now reflects tool's `success` field in HTTP response
- Race condition: health server starts after tool_count is populated
- E2E tests: added `_server_running()` socket check before tests

### Fixed — Documentation
- README: Python badge 3.14+→3.11+, tool count 122→134, test count 703→884,
  6 missing modules added to source tree
- SECURITY.md: supported version 1.2.x→1.4.x, safety→pip-audit, added onboarding
- AGENTS.md: updated source tree and test counts
- `.env.example`: HA_URL matches constants.py, dead HEALTH_REPORT vars marked planned
- `list_scenes`/`list_scripts`: added Args:/Returns: docstrings
- `.gitignore`: added `.opencode/` and `semgrep.sarif`

### Changed
- `tools/health_reporter.py`: added `TOOLS_VERSION`, fixed 7 docstrings
- `tools/validators.py`: 100% test coverage (was 0%)
- `tools/categories.py`: coverage 64%→98%
- `tools/helpers_health.py`: coverage unmetered→98%
- `tools/filesystem_explorer.py`: coverage 76%→80%
- Overall tools/ coverage: 85%→86%
- Unit tests: 804→914 (+110)
- Polish characters removed from comments, English-only throughout

## [1.4.0] - 2026-05-17

### Added
- Tool manifest system (`tools/manifests.py`) — `TOOL_MANIFESTS`, `register_manifest()`,
  `get_manifest()`, `get_all_manifests()`, `_make_manifest()`, `_make_write_manifest()`,
  `_make_destructive_manifest()` factory functions, `auto_register_all_read_tools()`
- Dynamic risk prefix injection — `_inject_risk_prefixes()` strips existing `[READ]`
  annotations from tool docstrings and re-applies the correct prefix from manifests.
  Activated at server startup for all 133 registered tools.
- `_success_response()` extended with optional `_meta` envelope param and automatic
  `sanitize_response_data()` on the response payload (redacts JWTs, Bearer tokens,
  passwords, IPs before they reach the agent).
- `build_meta(tool_name, start_time)` — builds `_meta` envelope with `duration_ms`
  and `tool_version`.
- `sanitize_response_data()` — recursive data sanitizer (separate trust boundary
  from log sanitization, Canonical Template 4b).
- `GET /api/tools/{tool_name}/manifest` REST endpoint — returns the tool's manifest
  entry from `TOOL_MANIFESTS`.
- Unit tests: 25 new tests for manifests, factories, consistency matrix, injection,
  build_meta, sanitizer, and `_meta` envelope (884 total).
- `describe_ha_capabilities` — zero-I/O MCP introspection tool exposing the full
  tool catalog with capability manifests over the MCP/SSE transport (standard
  rule 2b, L3+). New module `tools/capabilities.py`.
- `tools/observability.py` — request-scoped `request_id` bound to a
  `contextvars.ContextVar` (Observability-9), `RequestIdFilter` injecting it into
  every log record, and a thread-safe per-tool invocation counter
  (Canonical Template 4c).
- `_inject_meta_envelope()` in `tools/manifests.py` — single central wrapper that
  injects a `_meta` envelope (`request_id`, `duration_ms`, `tool_version`) into
  every tool response. `build_meta()` now includes `request_id`.
- `_error_response_extended()` / `_error_dict_extended()` — structured error
  contract helpers (`code`, `retryable`, `suggestion`, `available_names`).
- `make_ha_request()` failures now return `error_code` (`TIMEOUT` / `HTTP_ERROR`)
  and `retryable` siblings (the `error` string is preserved for compatibility).
- Health endpoints now report `tools` / `tools_version` and per-tool `invocations`.
- `CORS_ALLOWED_ORIGINS` environment variable.

### Changed
- Version SSOT — `version.py` is the single source of truth; `tools/__init__.py`
  (`TOOLS_VERSION`) imports from it and `pyproject.toml` is aligned to `1.4.0`.
- REST API CORS no longer uses a `*` wildcard; origins come from
  `CORS_ALLOWED_ORIGINS` (default `http://localhost`).
- pytest configuration consolidated into `pyproject.toml`; the duplicate
  `pytest.ini` was removed.

### Fixed
- Thread-safety: `threading.Lock()` added to all shared cache dictionaries in
  `tools/utils.py` (`_REGISTRY_CACHE`), `tools/diagnostics.py` (`_DIAGNOSTICS_CACHE`),
  `tools/logs.py` (`_LOG_CACHE`), `context_generator/utils.py` (`_registry_cache`).
  Prevents race conditions on concurrent tool invocations.
- Blocking I/O in async tools: 11 `async def` wrappers in `tools/states.py` now
  delegate sync `_do_*` calls via `await asyncio.to_thread()`, preventing event
  loop blocking during `make_ha_request` (sync HTTP calls).
- stdout pollution: `run_startup_tests()` in `server.py` — all `print()` calls
  replaced with `_logger.info()/error()`, `stdout=sys.stdout` → `subprocess.DEVNULL`.
- Dead fixtures removed from `tests/__init__.py` — fixtures were duplicated in
  `tests/conftest.py` (the correct location). Cleaned `__init__.py` to minimal
  `sys.path` setup.
- Missing `_meta` envelope in `_success_response()` — added optional `_meta` param
  so response metadata can be included without breaking existing callers.
- `diagnose_automation_aliases` — `_load_automations()` returns a list (not a dict);
  the caller incorrectly called `.get("success")` on the list, causing
  `AttributeError`. Fixed by iterating the list directly.
- mypy `--strict` compliance — fixed 46 type errors across 5 files:
  `make_ha_request()` and `load_registry()` signatures widened to accept
  `str | None`; removed 29 unused `# type: ignore` comments; added explicit
  `dict[str, Any]`, `list[dict[str, Any]]`, and `Counter[str]` type
  annotations; fixed variable shadowing (`f` from `open()` vs loop var);
  added `None` guards for `Path()` calls with optional `config_path`.

## [1.3.0] - 2026-05-11

### Added
- `get_automation_file_location(automation_id)` — returns the file path, line_start,
  line_end, and surrounding YAML for an automation in automations.yaml. Eliminates
  manual grep + read steps when inspecting file context around an automation.
- `get_automation_codes_batch(automation_ids)` — batch retrieval of YAML code for
  multiple automations in a single call. Loads automations.yaml once. ~70% token
  savings vs N individual get_automation_code calls.
- AFDS documentation standard adoption — added YAML frontmatter with `description`
  to README.md and CHANGELOG.md, created `afds_config.yaml` validator configuration,
  cleaned up ambiguous language (banned words) in documentation
- AFDS validator improvements — added line number reporting to banned word
  violation messages, implemented tier-based relaxation (L0 skips all section
  checks, L1 requires only the first 2 sections), unified code block removal
  regex between `check_single_h1` and `_blank_code_blocks`
- MCP server standards compliance — L1+/L2+ audit fixes: [READ] risk prefix
  on all 120 tools, exception handler unit tests per [TEST-REG-3], TOOLS_VERSION
  constant in states.py
- CI improvements — tool count validation updated to 120 (was 118), added mypy
  static type checking and bandit security linting to CI pipeline
- Removed dead code — _error_response_extended function with zero callers
  across all modules
- Documentation improvements — added `make docs-check` target, YAML frontmatter
  to docs/testing-guidelines.md, expanded afds_config.yaml exempt_files,
  added `[READ]` prefix and exception handler rules to AGENTS.md
- Updated test counts in README.md (703 unit, 909 total), CHANGELOG.md,
  and AGENTS.md

### Tests
- Unit tests: 689 → 703 (+14). 11 new tests for the two new tools plus 2
  exception handler tests per [TEST-REG-3].
- Smoke tests: 84 → 86 (+2). Two new tests in test_critical_tools.py.
- Both tools added to _REQUIRES_PARAMS in test_response_format.py.
- Code coverage tools/ maintained at >85%.

## [1.2.0] - 2026-05-08

### Added
- **`get_template_entity_code(entity_id)`** — new tool returning full Jinja2 template
  code for a single template helper entity. ~95% token savings vs `get_template_entities()`.
- **`get_template_entities(entity_id)`** — added optional filter parameter to return
  a single template instead of all 66+.
- **Test hierarchy v1.0** — 4-tier structure (unit/smoke/integration/e2e):
  - `tests/fixtures.py` — all mock data constants extracted from conftest
  - `tests/unit/conftest.py` — unit test fixtures (MCPWrapper, mock_mcp, config_path)
  - `tests/smoke/` — 84 tests, direct REST API calls, <5s
  - `tests/e2e/` — 24 tests, full pipeline (context generator + REST API + SSE)
- **Context Generator v1.0** — 6 new analyzers:
  - `PersonAnalyzer`, `ZoneAnalyzer`, `EnergyAnalyzer`, `HelperAnalyzer`,
    `ServiceCatalogAnalyzer`, `HacsAnalyzer`
  - 6 existing analyzers extended (domain summary, blueprint stats, lovelace resources,
    exposed entities, per-entity history stats, notifications)
  - 18 output sections (was 12): Persons & Tracking, Zones & Geofencing, Energy,
    Helpers, Services, HACS
  - Context generator env vars re-read at runtime (fixes module import order issue)
  - Output file header updated to v1.0 branding
- **Entity dependencies !include support** — `get_entity_dependencies` now scans
  files referenced by YAML `!include` directives.
- **Documentation:** `AGENTS.md` created with full rule set (language, tests, code
  quality, coverage, common pitfalls). `.env.example` created as configuration template.

### Changed
- **`read_file(path=...)` → `read_file(file_path=...)`** for parameter name consistency
  with `read_config_file(file_path=...)`.
- **`search_automations`** now sorts enabled automations before disabled ones.
- **`get_automation_usage_stats`** added HA API fallback for UI-created automations
  not present in `automations.yaml`.
- **`list_automations`** response now includes `id` field (unique_id from
  automations.yaml).
- **`print()` → `logging`** in `tools/utils.py`, `tools/yaml_utils.py`,
  `tools/health_reporter.py` (17 locations).
- **Docstring gaps** filled with `Args`/`Returns` sections in 13 functions across
  `config.py`, `config_entries.py`, `scripts.py`, `scenes.py`, `storage.py`.
- **Integration conftest** now registers all tool modules (composite, batch_operations,
  filesystem_explorer, entity_context).
- **Context generator** header upgraded from V7 to v1.0, version string in output file.

### Fixed
- **Response format compliance:** `success` field added to 5 tools that were missing
  it: `get_lovelace_dashboards`, `get_persons`, `get_zones`, `get_hacs_data`,
  `trigger_health_report`.
- **`get_automation_code(None)`** — now returns `{"success": False, "error": "..."}`
  instead of HTTP 500. Input validation added.
- **`entity_context` crash** — `(entry.get("message") or "").lower()` prevents
  NoneType crash on logbook entries with null messages.
- **`entity_context.py` dead code** — orphaned dict literal (lines 73-78) prevented
  `filter_entity_id` from being sent to history API.
- **Context Generator constants** — `HA_URL`/`HA_TOKEN`/`HA_CONFIG_PATH` now
  re-read from environment at `main()` runtime, not only at import time.
- **`tests/integration/__init__.py`** — 171 lines of dead code removed (fixtures in
  `__init__.py` are not auto-discovered by pytest).
- **Polish text removed** from ~25 places in tool descriptions, comments, test data.
- **Emoji removed** from 35 tool description first lines and 28 API response strings.
- **Hardcoded names replaced** with generic equivalents in ~35 places across
  conftest.py, test fixtures, and tool docstrings.
- **Culture-specific content** replaced (G12w tariff names, PLN currency, Polish
  recommendations) with generic equivalents.
- **3 typos:** `typeeical` → `typical`, `CONstateTS` → `CONSTANTS`,
  `ROZSZERZONE` → `extended`.
- **Shebang** removed from `context_generator/constants.py` (not a script).

### Tests
- **Unit tests:** 621 → 689 (+68).
- **Integration tests:** 57 → 98 (all passing, +41).
  Added tests for Lovelace, Persons, Zones, Energy, HACS, automation extras,
  config entry diagnostics, entity deps extra, history, batch ops, composite,
  filesystem explorer, health reporter, template entity code.
- **Smoke tests:** Created from scratch — 84 tests covering connectivity,
  critical tools (67 unique tools), response format compliance, and input validation.
- **E2E tests:** Created from scratch — 24 tests covering context generator
  pipeline (all 3 modes), REST API endpoints, SSE transport.
- **Total tests:** 621 → 895 (+274).
- **Tool coverage:** 88/117 (75%) → 116/117 (99%).
- **Code coverage tools/:** 83% → 89%.

## [1.1.5] - 2026-05-07

### Added
- `get_lovelace_resources()` — lists registered Lovelace resources (custom cards,
  JS modules, CSS) with type breakdown and HACS source detection.
- `search_lovelace_config()` — multi-criteria search across dashboard configs by
  entity_id, card_type, or free-text search_term. Returns card position, view, and
  match criteria. ~90% token savings vs returning full dashboard configs.
- `get_lovelace_config_summary()` — token-efficient dashboard structure overview
  with card type breakdown, view counts, and strategy/YAML mode detection. Supports
  per-dashboard or global view. ~95% token savings.
- `diagnose_lovelace_setup()` — composite Lovelace diagnostics in a single call:
  missing entity references, strategy/YAML mode detection, resource analysis, and
  actionable recommendations. ~85% token savings vs manual multi-call workflow.
- `tests/unit/test_lovelace.py` — 27 tests covering all new endpoints, edge cases
  (empty registries, corrupt files, strategy dashboards, badges, multi-criteria
  search), and backward compatibility.
- Tests for `automation_validate_triggers` — validates trigger IDs against their
  handlers in choose/if/parallel blocks, detects orphaned triggers, duplicate IDs,
  and missing handler references.
- Tests for `diagnose_person_tracking` — person state, tracker freshness analysis,
  automation references.
- Tests for `get_area_automation_summary` — area intelligence with device mappings,
  entity breakdown, and automation linking.
- Tests for `server.py` REST API endpoints: tool calling, context generation,
  download, status, OpenAPI schema, error paths.
- Tests for `context_generator` analyzers (`RegistryCollector`, `AutomationAnalyzer`,
  `LogAnalyzer`, `DashboardAnalyzer`, `TemplateEntityCollector`, `HistoryAnalyzer`)
  and formatter (`ReportGenerator`).
- Edge case tests: registry loading errors, YAML fallback tags, corrupt scene/script
  files, storage history stats, empty registries, search filters.

### Fixed
- `get_lovelace_dashboards()` — corrected registry filename from `lovelace.dashboards`
  (dot) to `lovelace_dashboards` (underscore), matching Home Assistant's actual storage
  convention. Previously returned empty results.
- `get_lovelace_config("lovelace")` — default dashboard resolution now looks up the
  dashboards registry and correctly maps `url_path="lovelace"` → storage file
  `lovelace.lovelace` instead of the non-existent `lovelace` file.

### Changed
- README and documentation expanded to clarify context generator use cases: RAG systems,
  ChatGPT Projects, Qwen, static AI context, and documentation snapshots.
- Source code test coverage increased from 59% to 74% (+183 tests, now 594 total).
  Key improvements: `tools/utils.py`, `tools/yaml_utils.py`, `tools/scenes.py`,
  `tools/scripts.py` reached 100%; `tools/storage.py` 73% → 96%;
  `tools/dev_tools.py` 67% → 83%; `server.py` 66% → 80%;
  `tools/diagnostics.py` 50% → 75%; `context_generator` 3-13% → 28-55%.

## [1.1.3] - 2026-05-06

### Added
- `diagnose_person_tracking(person_entity)` — composite diagnostic for person entity
  tracking. Aggregates person state, tracker freshness analysis, zone proximity,
  automation references, and health recommendations into a single call. ~85% token
  savings vs separate API calls.
- `read_file` and `read_config_file`: new `offset` parameter (1-indexed line number,
  default 1) to start reading from a specific line. Enables efficient access to
  large files like `automations.yaml` without reading from the beginning.

### Fixed
- `diagnose_template(entity_id)` — now finds UI-created template helpers (config
  entry flow) via entity registry lookup. Previously only matched YAML-defined
  templates, returning "Template code not found" for UI-created helpers. Added
  Unicode-normalized fallback matching for names with diacritics (e.g., "Paweł").

## [1.1.2] - 2026-05-06

### Added
- `read_file` and `read_config_file`: new `offset` parameter (1-indexed line number, default 1) to start reading from a specific line. Enables efficient access to large files like `automations.yaml` without reading from the beginning.

## [1.1.1] - 2026-05-06

### Fixed
- Removed `get_automation_traces` tool — the `/api/trace/context/` endpoint used by this tool requires frontend authentication (not available via Long-Lived Access Token). Tool count corrected to 107.

## [1.1.0] - 2026-05-05

### Added
- New tool: `get_automation_traces` — fetch execution traces for automations/scripts from HA API. Supports listing recent traces and retrieving single trace details by `run_id`.
- CI/CD: `docker-build` job now pushes `sha-<commit>` tagged images to GHCR on every push to `main`.
- CI/CD: `publish.yml` now triggers on successful `workflow_run` of `CI` on `main`, producing `latest` and version-tagged images automatically.

### Changed
- `get_recent_logs` and `get_previous_logs` now return structured JSON instead of raw strings for consistency with other tools. Includes `success`, `lines_returned`, `level_filter`, and `logs` fields.
- Tool count increased from 107 to 108.

### Fixed
- `get_recent_logs` / `get_previous_logs` empty-file handling now returns proper JSON error response instead of plain text.

## [1.0.0] - 2025-04-29

### Added
- Initial release of HA-MCP-Readonly
- 107 read-only MCP tools for Home Assistant observation
- REST API on port 9093 with OpenAPI schema
- MCP SSE transport on port 9092 for AI clients
- Health check endpoint on port 9091
- Context generator with offline/online/hybrid modes
- Docker and Docker Compose support
- Comprehensive unit test suite (417 tests)
- Integration tests for real Home Assistant instances
- Filesystem access restricted to `/config` directory
- Credential redaction in logs and outputs

### Security
- Read-only design: no write operations to Home Assistant
- Auth registry blocked from AI access
- Path traversal protection
- Max file size and directory depth limits
