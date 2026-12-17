# Unified Search and Fetch verification

This review accompanies the [implementation plan](../plans/20261216-unified-search.md) and [test design](20261216-unified-search.md). The starting revision was `310f027b7b9edc7b9ee3ff3debfc2801720b34ba` on `design-unified-search-20261216`. The design commit `c1c35dbb457e2d46ed2d306940c9be60bfdc468e` was an ancestor. The starting worktree was clean.

## Local results

The locked environment used Python 3.12.3 on Linux with the MCP extra and all development groups. Each numbered row below reports the last full offline run at that point. The same 43 opt-in tests were skipped throughout. Five require networked installation and 38 require live providers. No live provider probes ran. The fixture used temporary directories, local sockets, loopback HTTP, fake process invocations and simulated upstream responses.

| Checkpoint | Passed | Skipped |
|---|---:|---:|
| Before implementation | 11,272 | 43 |
| Native input and wire coverage through task 10 | 11,545 | 43 |
| Core runtime before switching the clients | 11,694 | 43 |
| Public migration, examples and live drivers | 11,518 | 43 |
| Fetch state and failure boundaries | 11,527 | 43 |
| Four-family acceptance | 11,541 | 43 |
| Extension and privacy | 11,548 | 43 |
| Installed-wheel tests and final tree | 11,549 | 43 |

The coordinated interface change included the documentation examples and live drivers from tasks 29 and 30. Their old command and result assumptions accounted for 8 and 159 failures respectively at the initial cutover. Both full runs passed after migration. The count fell at cutover because repeated per-family cases, scope permutations, model-discovery tests and the generated-paper format were replaced with tests of the unified contracts. The ledger below identifies the affected tests.

The supported serial command was used for acceptance. An exploratory parallel run with an isolated pytest-xdist environment did not complete and was excluded. The locked dependencies stayed unchanged. A previously intermittent child-exit assertion now waits for the operating system to acknowledge termination of the test descendant within one second, then checks all original cleanup conditions.

### Reproduction

Run these commands from the worktree root. Use fresh build output and separate temporary tool directories for both wheel checks as shown in the [final verification procedure](../plans/20261216-unified-search.md#final-verification-for-implementation).

```sh
uv sync --locked --all-groups --extra mcp
uv run --extra mcp ruff format --check src tests scripts
uv run --extra mcp ruff check .
uv run --extra mcp mypy src tests scripts
WEB_SEARCH_RUN_INTEGRATION=0 uv run --extra mcp pytest -v -rs
uv run --group docs --extra mcp python scripts/build_docs.py
uv build
uv audit --locked --preview-features audit-command
```

Formatting passed for 358 files. Ruff lint and strict mypy passed, with 354 files checked by mypy. The final verbose run passed 11,549 tests and skipped 43 in 107.39 seconds. The site build produced `site/index.html` and `site/api/agent_search_gateway.html`. The sdist and wheel built under `dist/` using the existing package version. Both wheel smoke modes passed on Linux x86_64 with Python 3.12.3 and 3.14.6. The base install ran without the MCP SDK. The extra installed MCP 2.3.0. Both executable names passed the installed checks.

`uv audit` reported no known vulnerabilities or adverse project statuses in the 49 packages checked. The repository's sensitive URL detection functions found no credential-bearing HTTP URLs outside example domains in 153 changed or new implementation, documentation and test files. These observations are local. The hosted CI matrix and the TruffleHog action have not run for this uncommitted worktree. No provider credentials, release settings or deployed instances were changed.

## Behavior observed

### Search inputs and cost

- The independent request table covers three input forms for 29 Web and seven academic registrations, totaling 108 base combinations. It checks both Valyu namespaces separately. Linkup depths, branch behavior, You.com transports, retries and 24 Web Fetch operations have additional checks.
- `tests/orchestrators/test_search_plan.py::test_invalid_last_incompatible_entry_blocks_all_cost` supplied an invalid final `extra_body.model` on an LLM missing its question. The result was `bad_request` without an exception cause or context. Pool cursors, gate occupancy, rate timestamps, the URL store and the result directory were unchanged. No member reservation, provider send, Agent launch or OA lookup occurred.
- The complete encoded URL was accepted at 65,536 bytes and rejected before dispatch at 65,537 bytes. A 129-character DeepSeek primary input and an unclosed arXiv phrase failed at their individual providers while Tavily completed. An unfittable serialized model request failed before reserving a member. Only a derived optional field can be discarded to make a request fit.
- An unfamiliar Web registration worked through both CLI and MCP using its own binding. Concurrent calls, credential fallback, retries and later Fetch stages retained independent nested values. Exceptions from MCP validation, the socket client and result reading no longer carry the original private exception in their context.

### Seven scheduled calls

Both CLI executable names, a direct frame, MCP STDIO and MCP Streamable HTTP ran against fresh state. The two Web calls, two academic calls, two LLM calls and one Agent process produced six successful batches and one rejected model invocation. Each HTTP call had one attempt in this fixture. Neither LLM call used the alias default. No URL was admitted, OA lookup started or result written while the final source remained pending.

When the last source completed, the single lookup for `10.1000/shared` filled the missing OA fields. The following five lines, including a final newline, appeared once in one Search file. The socket and CLI returned its absolute path. MCP returned its UTF-8 text.

```jsonl
{"type":"web","url":"https://example.org/a","abstract":"First A"}
{"type":"web","url":"https://example.org/b","abstract":"B"}
{"type":"web","url":"https://example.org/c","abstract":"C"}
{"type":"web","url":"https://example.org/d","abstract":"D"}
{"type":"paper","title":"Graph sampling","authors":["A. Author"],"abstract":"Academic P","identifiers":{"doi":"10.1000/shared","arxiv_id":"","semantic_scholar_id":"","openalex_id":"W2741809807","dblp_key":"","core_id":"123456"},"published_date":null,"updated_date":null,"url":"https://example.org/paper","pdf_url":"https://example.org/paper.pdf","venue":"Archive","topics":[],"citation_counts":{"core":3},"is_open_access":true,"oa_status":"gold","license":"cc-by","sources":["openalex","core"]}
```

The paper URL retained `Web P` as the store abstract and the pair `Raw study` and `Clean study` in `NEED_JUDGE`. Neither the PDF nor the alternate OA landing was admitted. Fetch through another client returned `Clean study` twice. The first call ran Judge and Safety once each and reached `READY`. No Web retrieval or cleaning ran, and the repeat added no stage calls.

### Fetch failure semantics

The task 26 table describes Judge dependency failures together. The existing Fetch contract distinguishes the final cause for fresh candidates. Two unusable Judge decisions returned `llm_stage_failed`. An actual upstream HTTP 401 on the final fresh Judge attempt still returned `all_providers_failed`, and a protocol error retained its own diagnostic. These distinctions have explicit v8 assertions in `tests/acceptance/test_llm_provider_failover.py`, `tests/orchestrators/test_url_fetch_flow.py` and `tests/scheduler/test_fetch_outcomes.py`. In each case the Web permit was released before Judge, no further Web provider was tried to repair the failed dependency and the state remained retryable. A semantic rejection followed by an execution failure retained the existing unavailable result.

## Assertion migration ledger

The table groups compare collected test function names before and after the public switch. Each file heading applies to both columns unless the target gives a different path. Parameter variations are grouped under their parent function. A link between two functions tracks the surviving invariant. Legacy operation names, scope, model-only alias discovery, invocation identity reuse and untagged rows were deliberately retired. Rejection, isolation or typed-output checks take their place.

- The unchanged native pipeline node names now assert typed bytes, configured source order, Google redirect handling, tolerant item parsing and whole-batch validation. `tests/acceptance/test_gateway_workflows.py::test_retired_scope_cannot_start_model_paper_work` rejects all four old operations and three scope values before a mixed request produces a Web result and an OpenAlex paper.
- `test_llm_options_preserve_each_selected_invocation` checks a mutated nested payload, its sibling and a later default. `test_unlimited_search_invocations_reach_barrier_concurrently` and `test_agent_repeated_calls_share_the_provider_gate` retain concurrency checks. The two 1,141-second advances in the Agent deadline tests and 1,201-second socket case are preserved.
- `test_repeated_text_invocations_own_each_terminal` retains eight starts, four completions and four failures. The Web prompt, per-stage byte-budget and cancellation tests retain their original boundaries. Only generated-paper prompt rows, the 16-line grammar and synthetic model-paper format were retired. Academic source priorities and the identity algorithm remain covered.
- `test_runtime_llm_options_do_not_reach_shared_fetch_stages` checks isolation across concurrent searches and Fetch. `test_result_filename_is_exact_and_validated` covers the single new basename. Exclusive-create, close failure, replacement and interrupted write cases check that an existing file is never overwritten or removed by a competing writer.

**`tests/acceptance/test_agent_search_workflows.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_agent_default_only_model_selector_starts_no_process` | `test_retired_agent_arguments_start_no_process` |

**`tests/acceptance/test_llm_provider_failover.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_mixed_protocol_search_respects_scope_and_filters` | `test_mixed_protocol_search_selects_models_and_native_tools` |

**`tests/cli/test_cli.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_agent_cli_builds_independent_request` | `test_cli_search_forwards_terms_question_and_invocations_once` |
| `test_agent_cli_rejects_invalid_scope` | `test_options_usage_is_safe` |
| `test_agent_cli_reports_daemon_failure_on_stderr` | `test_search_cli_reports_daemon_failure_on_stderr` |
| `test_agent_cli_selector_combinations` | `test_cli_selector_combinations` |
| `test_discovery_cli_selector_values` | `test_cli_selector_combinations` |
| `test_keyword_cli_forwards_trimmed_provider` | `test_cli_search_forwards_terms_question_and_invocations_once` |
| `test_llm_cli_selector_combinations` | `test_cli_selector_combinations` |
| `test_options_shorthand_sends_one_canonical_map` | `test_options_preserve_selection_and_positionals` |
| `test_parser_keeps_legacy_diagnostics_after_rejected_options` | `test_options_usage_is_safe_from_sys_argv` |
| `test_parser_keeps_legacy_flag_abbreviations` | `test_options_usage_is_safe` |

**`tests/daemon/test_daemon_dispatch.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_daemon_concurrent_llm_selectors_keep_scope_and_request_identity` | `test_daemon_concurrent_llm_selectors_keep_request_identity` |

**`tests/mcp/test_adapter.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_prompt_request_mapping` | `test_search_request_mapping` |
| `test_query_request_mapping` | `test_search_request_mapping` |

**`tests/mcp/test_server.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_discovery_tool_contract` | `test_mcp_lists_only_search_and_fetch_with_nonnullable_search_fields` |
| `test_options_match_cli_request` | `test_fetch_options_match_cli_request` · `test_search_options_match_cli_request` |

**`tests/mcp/test_shared_daemon.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_scope_and_model_selectors_reach_configured_invocations` | `test_explicit_entries_reach_selected_model_invocations` |

**`tests/orchestrators/test_agent_provider_model_filtering.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_agent_model_filter_excludes_unpinned_invocations` | `test_agent_model_override_preserves_unpinned_default` |
| `test_agent_provider_filter_executes_only_matching_invocations` | `test_agent_selection_executes_only_requested_entries` |

**`tests/orchestrators/test_agent_search.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_agent_all_independent_calls_share_the_provider_gate` | `test_agent_repeated_calls_share_the_provider_gate` |
| `test_agent_all_partial_success_matrix` | `test_agent_academic_partial_success_matrix` |
| `test_agent_all_schedules_both_branches_and_writes_web_then_paper` | `test_agent_and_academic_calls_overlap_and_write_web_then_paper` |
| `test_agent_paper_aggregation_can_succeed_with_no_valid_records` | `test_agent_and_academic_aggregation_can_succeed_with_no_valid_records` |
| `test_agent_paper_search_uses_shared_aggregation_and_admission` | `test_agent_and_academic_results_share_aggregation_and_admission` |
| `test_agent_web_search_writes_existing_web_schema` | `test_agent_web_search_writes_typed_web_schema` |

**`tests/orchestrators/test_agent_search_deadline.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_llm_search_still_completes_both_scopes` | `tests/orchestrators/test_scoped_llm_search.py::test_llm_and_academic_calls_overlap_and_write_web_then_paper` |

**`tests/orchestrators/test_keyword_provider_filtering.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_keyword_empty_runtime_precedes_selection` | `test_keyword_empty_runtime_rejects_explicit_selector` · `test_keyword_empty_runtime_without_selector` |

**`tests/orchestrators/test_llm_invocation_selection.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_llm_empty_runtime_precedes_selector_errors` | `test_llm_empty_runtime_distinguishes_invalid_and_unavailable_selection` |
| `test_llm_mismatch_diagnostics` | `tests/orchestrators/test_llm_provider_model_filtering.py::test_llm_invalid_selection_never_starts_work` |
| `test_llm_options_must_target_the_selected_intersection` | `test_llm_options_cannot_target_a_separate_alias` |
| `test_llm_provider_selection_keeps_all_models` | `tests/orchestrators/test_llm_provider_model_filtering.py::test_llm_model_override_never_expands_to_other_aliases` |
| `test_llm_selection_matrix_preserves_objects_and_order` | `test_llm_selection_matrix_preserves_alias_and_entry_order` |

**`tests/orchestrators/test_llm_provider_model_filtering.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_llm_all_keeps_selected_other_branch_success` | `test_llm_keeps_selected_other_family_success` |
| `test_llm_all_scopes_use_only_selected_invocations` | `test_llm_search_uses_only_selected_invocations` |

**`tests/orchestrators/test_paper_provider_filtering.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_paper_empty_runtime_precedes_selection` | `test_paper_empty_runtime_rejects_explicit_selector` · `test_paper_empty_runtime_without_selector` |

**`tests/orchestrators/test_scoped_llm_search.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_all_scope_counts_successful_empty_branch_and_both_fail_has_no_file` | `test_llm_and_academic_partial_success_matrix` |
| `test_all_scope_partial_success_matrix` | `test_llm_and_academic_partial_success_matrix` |
| `test_all_scope_schedules_branches_concurrently_and_writes_web_then_paper` | `test_llm_and_academic_calls_overlap_and_write_web_then_paper` |
| `test_default_web_scope_is_byte_compatible_with_explicit_web` | `test_llm_implicit_and_explicit_entries_each_write_one_typed_web_row` |
| `test_one_invalid_invocation_rejects_both_all_scope_branches` | `test_one_invalid_invocation_prevents_all_selected_work` |
| `test_paper_scope_aggregates_invocations_isolates_parser_failure_and_has_no_type` | `test_llm_parser_failure_is_isolated_from_academic_aggregation` |

**`tests/runtime/test_agent_runtime_assembly.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_runtime_shared_paper_priority_retains_academic_llm_then_agent` | `test_runtime_paper_priority_uses_only_configured_academic_sources` |

**`tests/runtime/test_request_filtering.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_keyword_selector_excludes_fetch_only_and_disabled_providers` | `test_web_selector_excludes_fetch_only_and_disabled_providers` |

**`tests/unit/test_config_agent.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_agent_config_empty_list_ignores_unreferenced_provider` | `test_agent_config_without_search_ignores_unreferenced_provider` |

**`tests/unit/test_config_llm.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_resolve_llm_config_allows_empty_search_list` | `test_resolve_llm_config_allows_absent_search_tables` |

**`tests/unit/test_llm_paper_stage.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_llm_paper_stage_uses_separate_strict_prompt_and_safe_logging` | `tests/unit/test_llm_stages.py::test_llm_stages_use_resolved_invocations_and_validate_outputs` |

**`tests/unit/test_paper_search_parser.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_optional_values_may_be_empty_without_permissive_guessing` | Retired with the generated paper format. |
| `test_paper_parser_tags_agent_source_when_requested` | Retired with synthetic Agent paper sources. |
| `test_parse_one_and_repeated_strict_paper_blocks` | `tests/unit/test_llm_search_parser.py::test_restricted_markdown_parser_preserves_repeated_results` |
| `test_parser_errors_do_not_include_raw_model_payload` | `tests/unit/test_llm_search_parser.py::test_parser_errors_do_not_include_raw_model_payload` |
| `test_parser_rejects_missing_invalid_extra_web_and_mixed_formats` | `tests/unit/test_llm_search_parser.py::test_restricted_markdown_parser_rejects_malformed_required_structure` |

**`tests/unit/test_protocol_codec.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_agent_frame_rejects_invalid_fields` | `test_invalid_search_fields_do_not_poison_next_request` |
| `test_agent_frame_requires_prompt_and_round_trips_no_provider_error` | `test_missing_inputs_return_empty_query` · `test_response_requires_strict_json_and_known_envelope` |
| `test_agent_search_frame_round_trips_without_default_fields` | `test_selector_codec_preserves_omitted_fields` |
| `test_agent_selector_frame_round_trip` | `test_model_selector_codec` |
| `test_discovery_provider_codec` | `test_search_frame_round_trips_entries_and_explicit_false` |
| `test_duplicate_escaped_request_key_is_bad_request` | `test_duplicate_request_key_is_bad_request` |
| `test_invalid_options_do_not_poison_next_request` | `test_invalid_search_fields_do_not_poison_next_request` |
| `test_keyword_provider_round_trips` | `test_search_frame_round_trips_entries_and_explicit_false` |
| `test_llm_selector_codec` | `test_model_selector_codec` |
| `test_selector_codec_rejects_non_strings` | `test_selector_codec_rejects_invalid_models` |
| `test_selector_frames_buffer_and_split_without_losing_metadata` | `test_selector_frames_split_mid_character_and_recover_after_oversized_line` |
| `test_selectors_do_not_relax_request_schema` | `test_invalid_fields_do_not_relax_fetch_or_shutdown` · `test_removed_frames_are_rejected` |

**`tests/unit/test_result_writer.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_agent_serialization_and_partial_write_leave_no_file` | `test_search_serialization_and_partial_write_leave_no_file` |
| `test_agent_writers_preserve_existing_row_bytes_and_mixed_default` | `test_search_mixed_bytes_are_independent_of_request_id` |
| `test_paper_writer_uses_explicit_compact_schema_and_paper_filename` | `test_paper_writer_uses_explicit_compact_schema_and_search_filename` |

**`tests/unit/test_search_request_selectors.py`**

| Previous test | Current test or retirement |
|---|---|
| `test_keyword_request_has_optional_provider` | `test_request_preserves_provider_selection` |
| `test_llm_selectors_are_independent` | `test_entry_fields_are_independent_and_unnormalized` |
| `test_model_is_not_normalized_by_request` | `test_entry_fields_are_independent_and_unnormalized` |
| `test_search_request_selector_fields` | `test_socket_request_types_and_public_fields` |
