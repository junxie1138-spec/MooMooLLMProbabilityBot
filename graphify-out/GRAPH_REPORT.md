# Graph Report - MooMooLLMProbabilityBot  (2026-11-19)

## Corpus Check
- 128 files · ~149,064 words
- Verdict: corpus is large enough that graph structure adds value.

## Summary
- 3407 nodes · 9067 edges · 187 communities (180 shown, 7 thin omitted)
- Extraction: 87% EXTRACTED · 13% INFERRED · 0% AMBIGUOUS · INFERRED: 1175 edges (avg confidence: 0.93)
- Token cost: 124,375 input · 0 output

## Community Hubs (Navigation)
- Cycle Orchestration Runtime
- News Clustering & Eligibility
- Broker Order Tests
- Bar Ingestion & Staleness
- Orchestrator Test Suite
- PRD Strategies & Risk Caps
- Broker Adapters & MCP
- News-Macro Schema (Agent)
- Calendar, Clock & Config
- News-Macro Schema (Runtime)
- Telegram Operator
- Evidence Index & Similarity
- Portfolio Assessment Schema (Agent)
- Portfolio Assessment Schema (Runtime)
- Budget Ledger & Agent Transport
- News & Macro Feed Connectors
- Ranking CLI View
- Position Sizing Engine
- Execution Engine & Order Lifecycle
- Leaderboard Persistence
- Replay Harness Tests
- Moomoo MCP Client
- Replay Clock & Scenarios
- Scoring & Provenance
- Return Correlation Math
- Fake Broker Simulation
- Technical View Schema (Agent)
- ET Schedule Resolution
- Technical View Schema (Runtime)
- Community 29
- Deterministic Client Order IDs
- Community 31
- Community 32
- Community 33
- Community 34
- Community 35
- Community 36
- Community 37
- Community 38
- Community 39
- Community 40
- Community 41
- Community 42
- Community 43
- Community 44
- Community 45
- Community 46
- Community 47
- Community 48
- Community 49
- Community 50
- Community 51
- Community 52
- Community 53
- Community 54
- Community 55
- Community 56
- Community 57
- Community 58
- Community 59
- Community 60
- Community 61
- Community 62
- Community 63
- Community 64
- Community 65
- Community 66
- Community 67
- Community 68
- Community 69
- Community 70
- Community 71
- Community 72
- Community 73
- Community 74
- Community 75
- Community 76
- Community 77
- Community 78
- Community 79
- Community 80
- Community 81
- Community 82
- Community 83
- Community 84
- Community 85
- Community 86
- Community 87
- Community 88
- Community 89
- Community 90
- Community 91
- Community 92
- Community 93
- Community 94
- Community 95
- Community 96
- Community 97
- Community 98
- Community 99
- Community 100
- Community 101
- Community 102
- Community 103
- Community 104
- Community 105
- Community 106
- Community 107
- Community 108
- Community 109
- Community 110
- Community 111
- Community 112
- Community 113
- Community 114
- Community 115
- Community 116
- Community 117
- Community 118
- Community 119
- Community 120
- Community 121
- Community 122
- Community 123
- Community 124
- Community 125
- Community 126
- Community 127
- Community 128
- Community 129
- Community 130
- Community 131
- Community 132
- Community 133
- Community 134
- Community 135
- Community 136
- Community 137
- Community 138
- Community 139
- Community 140
- Community 141
- Community 142
- Community 143
- Community 144
- Community 145
- Community 146
- Community 147
- Community 148
- Community 149
- Community 150
- Community 151
- Community 152
- Community 153
- Community 154
- Community 155
- Community 156
- Community 157
- Community 158
- Community 159
- Community 160
- Community 161
- Community 162
- Community 163
- Community 164
- Community 165
- Community 166
- Community 167
- Community 168
- Community 169
- Community 170
- Community 171
- Community 172
- Community 173
- Community 174
- Community 175
- Community 176
- Community 177
- Community 178
- Community 179
- Community 180
- Community 181
- Community 182
- Community 183
- Community 184
- Community 185
- Community 186

## God Nodes (most connected - your core abstractions)
1. `EvidenceStore` - 179 edges
2. `MarketCalendar` - 153 edges
3. `ConfigSnapshot` - 143 edges
4. `current_state()` - 86 edges
5. `make_env()` - 86 edges
6. `FakeBroker` - 85 edges
7. `OrderRequest` - 84 edges
8. `BrokerSession` - 78 edges
9. `Bar` - 73 edges
10. `MoomooMCPClient` - 72 edges

## Surprising Connections (you probably didn't know these)
- `test_multi_basket_membership_is_allowed_and_listed()` --uses--> `BasketSnapshot`  [INFERRED]
  tests/test_bars.py → src/moomoo_bot/baskets.py
- `test_bad_baskets_edit_keeps_the_last_good_classification()` --uses--> `BasketManager`  [INFERRED]
  tests/test_bars.py → src/moomoo_bot/baskets.py
- `test_baskets_universe_is_the_deduplicated_union()` --uses--> `BasketManager`  [INFERRED]
  tests/test_bars.py → src/moomoo_bot/baskets.py
- `test_etf_holdings_carry_coverage_and_as_of()` --uses--> `BasketManager`  [INFERRED]
  tests/test_bars.py → src/moomoo_bot/baskets.py
- `test_crossed_book_has_no_spread()` --uses--> `OrderBook`  [INFERRED]
  tests/test_bars.py → src/moomoo_bot/broker/types.py

## Import Cycles
- None detected.

## Hyperedges (group relationships)
- **Qoder agent role skills** — qoder_agents_critic_skill_critic, qoder_agents_fundamental_analyst_skill_fundamental_analyst, qoder_agents_interpretation_worker_skill_interpretation_worker, qoder_agents_news_macro_analyst_skill_news_macro_analyst, qoder_agents_portfolio_manager_skill_portfolio_manager, qoder_agents_research_decision_skill_research_decision, qoder_agents_technical_view_skill_technical_view, qoder_agents_agent_configs_role_agent_matrix_roles [EXTRACTED 1.00]
- **Evidence-to-order decision pipeline** — docs_project_prd_moomoo_evidence_store, docs_project_prd_moomoo_laya_admission_gate, docs_project_prd_moomoo_priority_score, docs_project_prd_moomoo_fast_slow_lanes, docs_project_prd_moomoo_story_clustering, docs_project_prd_moomoo_serialized_decision_queue, qoder_agents_research_decision_skill_research_decision, qoder_agents_critic_skill_critic, docs_project_prd_moomoo_intent_ledger [INFERRED 0.85]
- **Risk and competition guardrails** — docs_project_prd_moomoo_risk_engine, docs_project_prd_moomoo_risk_provenance, docs_project_prd_moomoo_trend_validation, docs_project_prd_moomoo_exits_never_trapped, docs_competition_rules_single_stock_ceiling, docs_competition_rules_order_budget, docs_competition_rules_eligibility_gate, docs_runbook_operator_commands [INFERRED 0.85]

## Communities (187 total, 7 thin omitted)

### Community 0 - "Cycle Orchestration Runtime"
Cohesion: 0.06
Nodes (110): EventBudget, Internal ~100 events/day pacing on top of the competition's 200-order ledger.…, CycleInput, CycleRunner, Protocol, config_with(), proposal(), anchors() (+102 more)

### Community 1 - "News Clustering & Eligibility"
Cohesion: 0.05
Nodes (61): _Cluster, is_safety_critical(), news_age_seconds(), priority_score(), Any, datetime, Join the best-matching cluster or start a new one. Returns the cluster and the…, Metadata hard events route without an LLM (§6.2). (+53 more)

### Community 2 - "Broker Order Tests"
Cohesion: 0.07
Nodes (56): OrderRequest, now_et(), _accounts(), _client(), _load_probe(), parametrize, S1 wrapper tests incl. the smoke boundary: place + cancel a 1-share paper order…, Stands in for MCPClient: records tool calls and serves canned data. (+48 more)

### Community 3 - "Bar Ingestion & Staleness"
Cohesion: 0.07
Nodes (50): bar(), fake_session(), Every 15-min bar of one regular session, ends 09:45 … 16:00 ET (13:00 on a half…, session_bars(), gate(), instrument(), P1 tests: completed-bars-only, staleness, the kline wrapper against both the…, recorder() (+42 more)

### Community 4 - "Orchestrator Test Suite"
Cohesion: 0.08
Nodes (46): current_state(), critic_findings(), env(), _halt_cycle(), make_config(), _orch_with_budget(), proposal(), fixture (+38 more)

### Community 5 - "PRD Strategies & Risk Caps"
Cohesion: 0.08
Nodes (54): Basket classification surface, ETF look-through holdings, Hot-reloaded effective configuration, Intraday leaderboard strategy, Risk engine configuration, Runtime tick loop and bar grid, Fail-closed eligibility gate, Competition guardrails (+46 more)

### Community 6 - "Broker Adapters & MCP"
Cohesion: 0.09
Nodes (24): main(), Read-only broker probe for the llmagentsweeper reviewer agent. Calls the moomoo…, In-memory fake broker implementing the same transport protocol. Used for…, Minimal MCP (JSON-RPC 2.0) client for the moomoo OpenAPI MCP server. The moomoo…, build_transport(), moomoo OpenAPI MCP transport — paper (SIMULATE) only, one pinned account. Talks…, Build the live transport from the effective config + separate secrets., Sliding-window rate limiter honoring observed broker limits (S1 gate 8).… (+16 more)

### Community 7 - "News-Macro Schema (Agent)"
Cohesion: 0.04
Nodes (47): additionalProperties, maximum, minimum, type, description, enum, minLength, type (+39 more)

### Community 8 - "Calendar, Clock & Config"
Cohesion: 0.13
Nodes (30): Market calendar + trading-day semantics (PRD §15, plan S2). Broker endpoint is…, now_utc(), Clock utilities — the frozen time interface (PRD §15). Storage: UTC, ISO-8601…, Competition guardrails — Moomoo x Qoder AI Paper Trading Agent Challenge. The…, ConfigSnapshot, Plain config with hot reload, hash + effective snapshot, secret separation. -…, Immutable effective config for one decision cycle (§12)., band_of() (+22 more)

### Community 9 - "News-Macro Schema (Runtime)"
Cohesion: 0.04
Nodes (47): additionalProperties, maximum, minimum, type, description, enum, minLength, type (+39 more)

### Community 10 - "Telegram Operator"
Cohesion: 0.07
Nodes (30): Live Bot API send + command polling (§13). Credentials come from secrets.yaml;…, Discard updates queued while the bot was offline: a stale /flatten from hours…, TelegramTransport, approved(), buy(), Clock, env(), make_config() (+22 more)

### Community 11 - "Evidence Index & Similarity"
Cohesion: 0.09
Nodes (37): LayaIndex, Any, Deterministic index over stored evidence: entities, keywords, topics, source,…, Laya similarity combines text-shingle and index-feature Jaccard (0.5 each)., cluster_items(), item_shingles(), Same rule as TriggerEngine._assign: join the best-matching cluster, and novelty…, evidence_for_thesis() (+29 more)

### Community 12 - "Portfolio Assessment Schema (Agent)"
Cohesion: 0.04
Nodes (44): type, type, additionalProperties, description, items, type, uniqueItems, $id (+36 more)

### Community 13 - "Portfolio Assessment Schema (Runtime)"
Cohesion: 0.04
Nodes (44): type, type, additionalProperties, description, items, type, uniqueItems, $id (+36 more)

### Community 14 - "Budget Ledger & Agent Transport"
Cohesion: 0.08
Nodes (25): bar_from_payload(), AgentTransport, BudgetLedger, datetime, HttpGet, Protocol, QcaClient, Shared daily/monthly token ledger (§12). In-memory counters; per-record… (+17 more)

### Community 15 - "News & Macro Feed Connectors"
Cohesion: 0.11
Nodes (36): Loaded separately; never merged into config, hash, snapshots, or context., Secrets, AlpacaNewsConnector, build_connectors(), FeedRunner, HttpGet, Configurable RSS/Atom source; URL templates may contain {ticker}., EDGAR full-text search per universe ticker. shortcut: metadata + filing URL… (+28 more)

### Community 16 - "Ranking CLI View"
Cohesion: 0.14
Nodes (42): format_table(), Read-only CLI view. Every number the operator needs to audit a rank., test_correlation_never_changes_a_leaderboard_score(), advance(), by_ticker(), cli_module(), composite_of(), Env (+34 more)

### Community 17 - "Position Sizing Engine"
Cohesion: 0.12
Nodes (43): Pure. Returns the target weight and the reason, never an order., size_position(), ctx(), P6 tests: the sizing arithmetic, every cap in the stack, the percentile bands,…, A clean, fully funded, rank-1 name with a 4% ATR: nothing binds but the single-…, test_a_blocked_holding_below_the_review_band_still_gets_an_exit_review(), test_an_over_cap_holding_is_trimmed_toward_target_not_blocked(), test_basket_ceiling_binds_and_is_named() (+35 more)

### Community 18 - "Execution Engine & Order Lifecycle"
Cohesion: 0.10
Nodes (14): ExecutionEngine, datetime, Deterministic exit (§9.4/§13): authored without agents, fast-tracked to…, Process the gate in priority order. Locked until recovery completes., flatten/kill drop pending entry orders from the gate (S14); exits survive. Each…, Operator cancel variant (S14): cancel live broker orders. entries_only keeps…, True when the decision owns a non-terminal order (live or MOO-queued)., True when a sell for the ticker is live, partial, or MOO-queued. (+6 more)

### Community 19 - "Leaderboard Persistence"
Cohesion: 0.08
Nodes (32): latest_rows(), Read the persisted leaderboard back — no broker, no recomputation., approved(), friday_runtime(), make_runtime(), news_item(), outage(), P8 tests: the asyncio entrypoint — bar-grid detection, tick ordering, restart… (+24 more)

### Community 20 - "Replay Harness Tests"
Cohesion: 0.08
Nodes (26): slow, _accounts(), _failures(), _guard(), parametrize, Path, Tests for the standalone replay harness (replay/replay.py). Everything here is…, Stands in for MCPClient: records tool calls and serves canned data. (+18 more)

### Community 21 - "Moomoo MCP Client"
Cohesion: 0.15
Nodes (14): MoomooMCPClient, _num(), _opt_num(), _pick(), _plain_ticker(), date, _qty_str(), Competition eligibility facts: market cap, security status, type. A row without… (+6 more)

### Community 22 - "Replay Clock & Scenarios"
Cohesion: 0.10
Nodes (38): Virtual wall clock: the replay advances it bar by bar, never backwards., ReplayClock, _close_replays(), common_returns(), correlation_spike_bars(), entry_triggers(), exposure_per_bar(), independent_bars() (+30 more)

### Community 23 - "Scoring & Provenance"
Cohesion: 0.14
Nodes (39): provenance_key(), FROZEN construction (§9.2): '<scope>:<risk_type>:<origin>'. scope is a ticker…, add_news(), One deduped feed item plus its interpretation, persisted exactly as feeds.py…, bull_features(), intraday_payload(), P3 tests: conformity direction flips, news velocity (10 copies = 1 catalyst,…, risk_engine() (+31 more)

### Community 24 - "Return Correlation Math"
Cohesion: 0.15
Nodes (37): aligned_returns(), log_returns(), pearson(), Bar END -> log return against the immediately preceding completed bar. Non-…, None when either series is constant: a flat name has no measurable correlation,…, base_returns(), Env, evidence_item() (+29 more)

### Community 25 - "Fake Broker Simulation"
Cohesion: 0.10
Nodes (6): FakeBroker, date, Override eligibility facts for a ticker (type, market_cap, sec_status,…, Fill price once an order is marketable; None rests it instead. The fake fills…, Failure injection: deal part of an open order, leave the remainder., Failure injection: gateway drops mid-operation.

### Community 26 - "Technical View Schema (Agent)"
Cohesion: 0.06
Nodes (35): additionalProperties, maximum, minimum, type, description, items, type, uniqueItems (+27 more)

### Community 27 - "ET Schedule Resolution"
Cohesion: 0.09
Nodes (35): A schedule defined in ET, stored as ET + resolved UTC instant (§15), so a DST…, resolve_et_schedule(), cal(), test_2024_holidays_and_half_days(), test_bounded_search_still_fails_closed_before_covered_range(), test_broker_failure_falls_back_local(), test_broker_later_open_wins(), test_broker_mismatch_conservative_closed_wins() (+27 more)

### Community 28 - "Technical View Schema (Runtime)"
Cohesion: 0.06
Nodes (35): additionalProperties, maximum, minimum, type, description, items, type, uniqueItems (+27 more)

### Community 29 - "Community 29"
Cohesion: 0.09
Nodes (9): rate_limiter_from_config(), RateLimiter, Build the limiter from broker.rate_limits. Kline reads get their own budget so…, BrokerSession, date, Supervised reconnect with backoff. Returns True when back up., test_gateway_down_exhausted_backoff_fails_closed(), test_probe_run_gates_against_fake_broker() (+1 more)

### Community 30 - "Deterministic Client Order IDs"
Cohesion: 0.12
Nodes (33): derive_client_order_id(), Deterministic, never random (§10.1): same (decision, attempt) ⇒ same id, so a…, _lose_gateway(), make_approved(), S11 tests: crash replay, unknown-is-a-state, partial fills, TTL, recovery (§10)., test_adverse_move_abandons_not_force_fits(), test_cancel_pending_entries_abandons_approved_decisions(), test_crash_after_broker_accept_reconciles_no_resubmit() (+25 more)

### Community 31 - "Community 31"
Cohesion: 0.11
Nodes (22): main(), Read-only leaderboard view (plan P4). Reads persisted `leaderboard_snapshot`…, bar_record_id(), Deterministic id: the same bar fetched twice is the same record., consecutive_top(), Leaderboard, LeaderboardRow, primary_basket() (+14 more)

### Community 32 - "Community 32"
Cohesion: 0.13
Nodes (15): PortfolioSnapshot, coerce_proposal(), ProposalValidator, Any, datetime, Entries only: the sell branch never calls this, so no concentration cap can…, One repair attempt then abstain (§8.1). Returns (result, payload_used)., Sell-first funding (§9.1): a buy funded by same-batch sells is a funded pair;… (+7 more)

### Community 33 - "Community 33"
Cohesion: 0.15
Nodes (29): Deterministic merge of per-chunk interpretations into one record. Same inputs ⇒…, reduce_chunks(), add_item(), make_config(), parametrize, S8 tests: chunk/reduce, fan-out bounds, independent retry/repair budgets., test_abstain_record_reports_spent_tokens(), test_budget_exhaustion_abstains() (+21 more)

### Community 34 - "Community 34"
Cohesion: 0.17
Nodes (29): render_digest(), create_decision(), add_quote(), _add_snapshot(), _filled_decision(), make_config(), fixture, S15 tests: identical-day control comparison, attribution on fixtures, exposure… (+21 more)

### Community 35 - "Community 35"
Cohesion: 0.14
Nodes (23): ComponentScores, Any, The three component scores for one ticker on one completed bar (plan P3). Pure…, `intraday` is an IntradayFeatures.compute() payload., score_components(), Leaderboard component scoring (plan P3): conformity, news velocity, momentum.…, MomentumScore, Momentum component (plan P3): ROC + VWAP distance + direction, with a news-… (+15 more)

### Community 36 - "Community 36"
Cohesion: 0.11
Nodes (22): Exception, StoreError, _decision(), fixture, store(), test_double_supersede_rejected(), test_duplicate_id_rejected(), test_effective_at_window_filter() (+14 more)

### Community 37 - "Community 37"
Cohesion: 0.14
Nodes (12): Row, audit_orders(), _check_evidence(), main(), Read-only decision-log traceability audit (plan S17, soak step 5). Walks every…, EvidenceStore, Any, datetime (+4 more)

### Community 38 - "Community 38"
Cohesion: 0.13
Nodes (13): BarRecorder, is_stale(), date, datetime, Fetches, gates, and persists completed bars. Read paths never call the broker:…, Persist only completed regular-session bars. Returns the new ones., One per-bar-close fetch across the universe. A ticker whose kline call fails is…, Completed bars, oldest first. `until` defaults to now so a bar that has not… (+5 more)

### Community 39 - "Community 39"
Cohesion: 0.18
Nodes (25): _instrument_type(), The snapshot's *_valid flags say what the symbol IS. Order matters: a contract…, CompetitionRules, instrument_eligibility(), Competition universe gate. Fails closed: unknown or stale metadata is a…, info(), parametrize, Competition guardrails — Moomoo x Qoder AI Paper Trading Agent Challenge.… (+17 more)

### Community 40 - "Community 40"
Cohesion: 0.11
Nodes (21): _append_item(), config(), laya(), fixture, S6 acceptance: gate precision AND recall, determinism/replay, coverage warning., test_coverage_empty_store_no_startup_warnings(), test_coverage_escalation_window_boundary(), test_coverage_mistuned_gate_empty_entities() (+13 more)

### Community 41 - "Community 41"
Cohesion: 0.13
Nodes (25): buy(), FailingPM, parametrize, S13 tests: provenance dedupe, decay, trend validation, tiers, caps,…, test_auto_action_notifies_portfolio_manager(), test_caps_and_cooldown_survive_restart(), test_cooldown_suppresses_non_hard(), test_exit_never_trapped_behind_failed_agent() (+17 more)

### Community 42 - "Community 42"
Cohesion: 0.12
Nodes (21): bar_to_payload(), in_regular_session(), Intraday bar layer (plan P1) — the only source of 15-minute OHLCV. Rules…, format_dual(), parse_utc(), datetime, UTC ISO-8601 with explicit offset, e.g. 2026-11-17T14:30:00.000000Z. Fixed…, Parse an ISO-8601 timestamp; reject naive values. (+13 more)

### Community 43 - "Community 43"
Cohesion: 0.13
Nodes (17): BasketManager, Path, Basket classification surface (plan P1): assignments, sector/theme labels, and…, Hot reload with last-good retention, mirroring ConfigManager., resolve_baskets_path(), _validate(), config_hash(), ConfigError (+9 more)

### Community 44 - "Community 44"
Cohesion: 0.14
Nodes (26): et_date(), aggregate_attribution(), attribute_decision(), exposure_accounting(), _fill_for_decision(), _filled_orders(), generate_digest(), _holding_and_turnover() (+18 more)

### Community 45 - "Community 45"
Cohesion: 0.14
Nodes (26): n-bar rate of change within the session (no overnight gap folded in)., Relative volume vs the SAME time-of-day slot in prior sessions. When that slot…, roc(), rvol(), engine(), fixture_bars(), P2 tests: intraday features on completed bars, with known-value fixtures. Every…, Three completed bars with hand-computable TR / VWAP / adherence. (+18 more)

### Community 46 - "Community 46"
Cohesion: 0.11
Nodes (16): CompetitionGuard, datetime, Orders the broker accepted during the current trading session. The session date…, Tickers with a non-terminal buy order resting at the broker. Those will open…, True when buying `ticker` would open a position beyond the cap. Adding to an…, Holdings already above the ceiling through price drift. Blocking new buys does…, Cash to hold back for simulator fees and slippage on one order., Store-derived competition caps. Counts come from the append-only ledger, never… (+8 more)

### Community 47 - "Community 47"
Cohesion: 0.18
Nodes (6): Any, datetime, §9.4 caps must survive a supervised restart (§17.1): rebuild today's action…, §9.4: every automatic action informs the portfolio manager too., A holding drifts above the competition's single-stock ceiling through price…, RiskEngine

### Community 48 - "Community 48"
Cohesion: 0.10
Nodes (13): BadTransport, harness(), _harness_with(), LabelTransport, make_config(), fixture, S16 tests: gate precision AND recall, override rate, abstention, calibration,…, Returns near-ground-truth interpretations so override/abstention metrics are… (+5 more)

### Community 49 - "Community 49"
Cohesion: 0.15
Nodes (22): Clock, fill(), proposal(), parametrize, S10 tests: idempotent sizing, factor cap, funded pair, kill switch (§8.1/§9.1)., test_action_side_mismatch_rejected(), test_batch_buys_cannot_exceed_cash_plus_proceeds(), test_citation_violation_is_repairable() (+14 more)

### Community 50 - "Community 50"
Cohesion: 0.15
Nodes (24): build_paper_client(), check_account(), check_expectations(), HarnessAccountError, HarnessError, load_scenarios(), main(), _preflight() (+16 more)

### Community 51 - "Community 51"
Cohesion: 0.13
Nodes (15): build_clusters(), cluster_label(), CorrelationEngine, CorrelationSnapshot, PairCorrelation, Any, datetime, The sector/theme fallback label, or None when the two names share neither. (+7 more)

### Community 52 - "Community 52"
Cohesion: 0.18
Nodes (9): BrokerCalendarProvider, MarketCalendar, date, datetime, S4 wires the broker market-state endpoint in here., First trading day strictly after d., The ET trading day whose loss window `now` falls in. The window resets at 09:30…, Daily loss stop measures from the previous regular-session close (16:00 ET,… (+1 more)

### Community 53 - "Community 53"
Cohesion: 0.17
Nodes (7): Paper mode trades the real book at the real time: fictional clocks, cash,…, (Re)build validator/execution/orchestrator. Called again on a scenario…, Account state the harness does not own. Reported, never cancelled, liquidated,…, Live paper fills land asynchronously (observed ~7s after the submit), so poll…, Offline: move the scenario clock. Paper: sleep the real settle window…, Everything the run recorded, read back out of the evidence store., ReplayRun

### Community 54 - "Community 54"
Cohesion: 0.18
Nodes (12): _coerce_bool(), _coerce_relevance(), EvalHarness, _num(), _prf(), Any, Evaluation harness for the two-stage workflow (PRD §4, plan S16). Evaluation-…, Stage-2 models often emit "false" as a string; booleans are strict, so coerce… (+4 more)

### Community 55 - "Community 55"
Cohesion: 0.19
Nodes (24): direct_buy(), engine_with(), evidence(), make_config(), proposal(), Author an entry without the validator, to build a position for exit tests., A fresh validator/engine pair on a different config, same broker and store., test_adding_to_an_existing_position_opens_no_new_position() (+16 more)

### Community 56 - "Community 56"
Cohesion: 0.16
Nodes (9): EntryPipeline, percentile_band(), datetime, The three sizing bands. A tier change is a move BETWEEN these, not a small…, Bar-close entry pipeline (plan P7). The Leaderboard ranks at bar t; a name that…, Only a confirmed, eligible, unblocked top-5 name may add risk. Read at validate…, Consecutive completed bars in `band`, newest first. Superseded same-bar…, Durable de-dupe: the decision log, not memory, so a restart cannot re-fire the… (+1 more)

### Community 57 - "Community 57"
Cohesion: 0.13
Nodes (12): coerce_relevance(), Proposal, Any, Relevance is continuous in [0,1]. Records written before that change stored a…, §8.1 — target_weight is a TARGET fraction of equity, never a delta., §9.2 — same-provenance repeats update last_seen, never accumulate., _require(), RiskObservation (+4 more)

### Community 58 - "Community 58"
Cohesion: 0.11
Nodes (22): base_weight(), edge_clears_cost(), expected_edge_bps(), rank_multiplier(), Volatility sizing and the bot's own cap stack (plan P6). base = risk_per_name /…, The weight whose ATR-stop loses exactly risk_per_name_pct of equity., An unknown edge is not a free trade: it fails the check., Stop distance as a fraction of price. None when ATR is unknown or flat: a name… (+14 more)

### Community 59 - "Community 59"
Cohesion: 0.15
Nodes (10): Event, datetime, Connect, reconcile intents, backfill kline history. The order gate stays locked…, Poll connectors, then run each unprocessed item through the SAME laya →…, Top-of-book spread per name. An unavailable book is None (unknown), never 0 —…, One completed bar: record klines → recompute clusters → rank → propose. Ranking…, Daily feature snapshots at the session close: the equity curve and exposure…, Weekly digest (§16.5): after the close on the configured weekday, written to a… (+2 more)

### Community 60 - "Community 60"
Cohesion: 0.11
Nodes (12): The trading universe: every basket member, deduplicated., env(), FakeClock, fixture, S4 acceptance: snapshot consistency, staleness blocking, kill/reconnect., refuse_connect(), test_broker_market_state_wired_into_calendar(), test_calendar_local_fallback_when_gateway_down() (+4 more)

### Community 61 - "Community 61"
Cohesion: 0.18
Nodes (18): ConfigManager, Reloads when the file changes; `current()` is stable within a cycle., Hot reload: if the file changed on disk, the new config is effective from this…, test_hash_deterministic_across_reloads(), test_hot_reload_effective_next_call(), test_invalid_edit_keeps_last_good(), test_loads_all_v11_keys(), test_missing_file_keeps_last_good() (+10 more)

### Community 62 - "Community 62"
Cohesion: 0.13
Nodes (13): analyst_report(), Clock, critic_report(), pm_report(), datetime, Shared builders for the leaderboard phases (P1–P8). Config comes from the real…, Mutable test clock: every collaborator gets the same callable., Contract-valid read-only analyst output with no citations (always safe against… (+5 more)

### Community 63 - "Community 63"
Cohesion: 0.16
Nodes (14): _atomic_units(), chunk_text(), _coerce_interpretation(), estimate_tokens(), InterpretationWorker, _merge_units(), Any, Interpret one admitted feed item; returns the interpretation record id, or None… (+6 more)

### Community 64 - "Community 64"
Cohesion: 0.23
Nodes (9): _Cycle, _CycleBudgetExceeded, Any, Exception, At most one critic pass + one revision (§7). The revision is a full extra…, P7: a leaderboard-driven entry takes its exposure from sizing.py, not from the…, The cycle's own token allowance (§12) is spent — abandon, don't dispatch., Append a legal transition; a terminal decision (operator kill/flatten mid-… (+1 more)

### Community 65 - "Community 65"
Cohesion: 0.13
Nodes (6): BasketSnapshot, Any, Immutable classification for one cycle., The real basket classification restricted to the recorded names, so a three-…, _ReplayBaskets, _restrict_baskets()

### Community 66 - "Community 66"
Cohesion: 0.15
Nodes (7): ContextBuilder, §7/§12: evidence + interpretations + features + portfolio + prior thesis +…, PortfolioState, date, datetime, Poll cash/positions/open orders/equity + universe quotes. On gateway failure:…, §5.1: a stale snapshot or a down gateway blocks new entries.

### Community 67 - "Community 67"
Cohesion: 0.18
Nodes (18): atr(), atr_pct(), Deterministic feature engine (PRD §5.2, plan S7). Non-LLM: reads only…, Classic true range; the first bar has no prior close so it uses high-low., Session VWAP after each bar: sum(typical price x volume) / sum(volume), typical…, Fraction of the session's completed bars closing at/above the running session…, (last close - session VWAP) expressed in ATR units. Signed: positive means…, running_vwaps() (+10 more)

### Community 68 - "Community 68"
Cohesion: 0.13
Nodes (17): conformity_score(), ConformityScore, profile_for(), Any, Per-basket conformity profiles (plan P3). There is no generic "good volatility"…, `features` is the IntradayFeatures.compute payload's `features` dict., Weight renormalizes over the parts actually present, so one degraded feature…, weighted_mean() (+9 more)

### Community 69 - "Community 69"
Cohesion: 0.28
Nodes (17): FeatureEngine, open_gap_pct(), Today's first regular-session quote vs the prior session close (§6.2 hard event…, add_quote(), env(), make_config(), fixture, S7 tests: split adjustment, session-aware windows, degraded path (§5.2). (+9 more)

### Community 70 - "Community 70"
Cohesion: 0.15
Nodes (5): Orchestrator, S9 CycleRunner implementation. Sequences analysts → research-and-decision →…, §7: revision costs a full-context call, so it runs only for a named material…, Durable 'already fired' (§15): in-memory fast path + decisions logged from…, P7: scheduled checks cover open positions AND the current basket leaders, so a…

### Community 71 - "Community 71"
Cohesion: 0.18
Nodes (16): OrderIntent, §10.1 — write-ahead intent, flushed before any broker call., _intent(), interp(), parametrize, test_client_order_id_deterministic(), test_event_time_is_optional_iso8601_and_separate_from_receipt(), test_interpretation_valid_and_invalid() (+8 more)

### Community 72 - "Community 72"
Cohesion: 0.21
Nodes (4): ControlState, OperatorControls, Any, Shared pause/kill posture read by S9 (cycles) and S11 (entries).

### Community 73 - "Community 73"
Cohesion: 0.21
Nodes (7): NewsRiskSink, NewsVelocity, Any, datetime, Protocol, Latest usable reading per source item. Interpretations are stored under their…, RiskEngine satisfies this structurally; scoring never needs the rest of the…

### Community 74 - "Community 74"
Cohesion: 0.21
Nodes (16): append_transition(), fixture, _setup_citations(), snap(), store(), test_citation_rejections(), test_citation_valid(), test_config_snapshot_required() (+8 more)

### Community 75 - "Community 75"
Cohesion: 0.32
Nodes (15): Draft202012Validator, SchemaError, _agent_validator(), validate_agent_output(), context(), examples(), parametrize, test_config_holds_agent_ids_without_credentials() (+7 more)

### Community 76 - "Community 76"
Cohesion: 0.19
Nodes (8): _context_evidence_ids(), _default_proposal(), FaultyTransport, Any, AgentTransport over per-step scenario scripts. "@evidence" resolves to the ids…, Scenario faults in front of FakeBroker. One-shot unless repeat: true. Quote…, _resolve_evidence(), ScriptedTransport

### Community 77 - "Community 77"
Cohesion: 0.17
Nodes (7): MCPAuthRequired, MCPClient, The moomoo connection needs a one-time operator OAuth consent., test_mcp_auth_required_carries_the_consent_url(), test_mcp_call_surfaces_tool_error_content(), test_mcp_call_unwraps_tool_content(), test_mcp_token_rejected_is_a_plain_broker_error()

### Community 78 - "Community 78"
Cohesion: 0.17
Nodes (8): _bar_news(), BarRun, harness_config(), Production config.yaml read-only + harness-local overrides. The account pin is…, Scenario news with RECORDED interpretations (deterministic, no LLM): {at,…, One bars-mode scenario: synthetic path -> real Runtime -> report + audits., Pre-run state: holdings bought at the first bar, and risk observations stamped…, Leaderboard/risk invariants read back from the evidence store — the scenario…

### Community 79 - "Community 79"
Cohesion: 0.17
Nodes (13): RuntimeError, datetime, Injectable send transport; default unconfigured (logs only). Credentials live…, TelegramNotifier, build_live(), InstanceLockError, main(), Path (+5 more)

### Community 80 - "Community 80"
Cohesion: 0.24
Nodes (3): date, The transport protocol over recorded bars, with a pessimistic fill model.…, ReplayBroker

### Community 81 - "Community 81"
Cohesion: 0.27
Nodes (7): daily_returns(), _day_bounds(), date, ET midnight to the next ET midnight (stored timestamps are UTC ISO)., §16.1 buy-and-hold control arm: same universe/capital/start date/fee model,…, VirtualBook, test_control_book_starts_at_the_competition_stake()

### Community 82 - "Community 82"
Cohesion: 0.18
Nodes (13): items, type, items, type, type, items, type, properties (+5 more)

### Community 83 - "Community 83"
Cohesion: 0.19
Nodes (6): datetime, Path, Offline replay clock. Paper mode never uses one (real time only)., EvidenceStore whose default `recorded_at` is the run's clock. Producers that…, ScenarioStore, ScriptClock

### Community 84 - "Community 84"
Cohesion: 0.18
Nodes (13): items, type, items, type, type, items, type, properties (+5 more)

### Community 85 - "Community 85"
Cohesion: 0.18
Nodes (12): items, type, additionalProperties, required, description, evidence_ids, keyword, reason (+4 more)

### Community 86 - "Community 86"
Cohesion: 0.17
Nodes (12): type, maximum, minimum, type, properties, abstain, category, importance (+4 more)

### Community 87 - "Community 87"
Cohesion: 0.18
Nodes (12): items, type, additionalProperties, required, description, evidence_ids, keyword, reason (+4 more)

### Community 88 - "Community 88"
Cohesion: 0.17
Nodes (12): type, maximum, minimum, type, properties, abstain, category, importance (+4 more)

### Community 89 - "Community 89"
Cohesion: 0.21
Nodes (7): _parse_date(), parse_feed(), datetime, RSS 2.0 and Atom, stdlib only., test_atom_prefers_alternate_link_and_captures_xhtml(), test_xhtml_block_elements_stay_separable(), ValueError

### Community 90 - "Community 90"
Cohesion: 0.17
Nodes (12): headrooms(), Remaining room under each bot cap, in weight fractions. Look-through weights…, One name's sizing inputs, gathered by the caller from the leaderboard row, the…, SizingContext, test_cash_floor_headroom_goes_negative_below_the_floor(), test_cluster_basket_cap_is_a_fraction_of_the_basket_ceiling(), test_cluster_members_outside_the_basket_still_bind_the_nav_cap(), test_default_headrooms_are_the_shipped_caps() (+4 more)

### Community 91 - "Community 91"
Cohesion: 0.29
Nodes (5): AdjustmentFetcher, IntradayFeatures, Any, datetime, Bar-close feature computation for the leaderboard. Pure reads from the bar…

### Community 92 - "Community 92"
Cohesion: 0.20
Nodes (11): items, type, uniqueItems, minLength, type, items, additionalProperties, properties (+3 more)

### Community 93 - "Community 93"
Cohesion: 0.18
Nodes (11): $ref, $ref, properties, negative_factors, positive_factors, summary, ticker, minLength (+3 more)

### Community 94 - "Community 94"
Cohesion: 0.33
Nodes (10): _cancel_probe(), _cleanup(), GateResult, main(), pending_results(), S1 verification probe — runs the 9 PRD §17.2 gates against the live paper…, Best-effort, always run (finally). Cancel by broker id — precise even when the…, Try client-id cancel, then broker-id cancel (echo-independent). True if one… (+2 more)

### Community 95 - "Community 95"
Cohesion: 0.20
Nodes (11): items, type, uniqueItems, minLength, type, items, additionalProperties, properties (+3 more)

### Community 96 - "Community 96"
Cohesion: 0.18
Nodes (11): $ref, $ref, properties, negative_factors, positive_factors, summary, ticker, minLength (+3 more)

### Community 97 - "Community 97"
Cohesion: 0.18
Nodes (11): group_exposure(), look_through_weights(), Effective per-name weight = direct + sum(ETF weight x holding weight). A name…, test_look_through_adds_direct_and_etf_exposure_once(), test_look_through_can_be_switched_off(), test_look_through_residual_is_never_attributed(), test_two_etfs_holding_one_name_accumulate(), test_etf_look_through_tightens_the_single_name_room() (+3 more)

### Community 98 - "Community 98"
Cohesion: 0.18
Nodes (10): momentum_score(), Any, test_agreement_gate_is_symmetric_for_negative_news(), test_agreement_gate_withholds_confirmation_for_positive_news(), test_gate_never_raises_a_weak_score(), test_gate_threshold_is_config_driven(), test_momentum_known_value(), test_momentum_missing_components_renormalize() (+2 more)

### Community 99 - "Community 99"
Cohesion: 0.20
Nodes (10): minLength, type, properties, minLength, type, description, keyword, reason (+2 more)

### Community 100 - "Community 100"
Cohesion: 0.20
Nodes (9): additionalProperties, $defs, factors, description, type, $id, $schema, title (+1 more)

### Community 101 - "Community 101"
Cohesion: 0.29
Nodes (7): CalibrationTransport, main(), Replay calibration (plan P8): compare the spec's unvalidated knobs on ONE…, A deterministic demo path: a shared return component plus per-name…, Deterministic stand-in for the decision agents. Knob calibration measures the…, synthetic_path(), with_changes()

### Community 102 - "Community 102"
Cohesion: 0.20
Nodes (10): minLength, type, properties, minLength, type, description, keyword, reason (+2 more)

### Community 103 - "Community 103"
Cohesion: 0.20
Nodes (9): additionalProperties, $defs, factors, description, type, $id, $schema, title (+1 more)

### Community 104 - "Community 104"
Cohesion: 0.27
Nodes (8): Eligibility, evaluate_eligibility(), execution_cost_bps(), datetime, Eligibility gates (plan P1/P3). A failed gate means NO score, not a low score:…, Round-trip reserve: the quoted spread plus slippage on both legs. An unknown…, Pure gate chain. The first failure is the reported reason., test_execution_cost_gate()

### Community 105 - "Community 105"
Cohesion: 0.22
Nodes (6): AgentError, Exception, Hard timeout per attempt; `retries` retries then AgentError (abstain)., env(), fixture, ScriptedTransport

### Community 106 - "Community 106"
Cohesion: 0.29
Nodes (5): §11: append-only active/invalidated/superseded lifecycle. Invalidation records…, ThesisLog, §11 — append-only lifecycle: active / invalidated / superseded., Thesis, test_thesis_lifecycle()

### Community 107 - "Community 107"
Cohesion: 0.36
Nodes (3): LiveConfig, Any, Forwards reads to the hot-reloaded manager, so per-call readers (bars, ranking,…

### Community 108 - "Community 108"
Cohesion: 0.22
Nodes (8): basket_capacity(), Any, How many names per basket are actually entry-ready. Fewer than top_n is normal:…, SizingDecision, row(), test_basket_capacity_counts_only_ready_top_five(), test_blocked_capacity_stays_cash_rather_than_going_to_rank_six(), test_empty_basket_has_no_capacity()

### Community 109 - "Community 109"
Cohesion: 0.36
Nodes (9): store(), chain(), S17 soak audit: order → decision → proposal → evidence → interpretation →…, test_cli_exit_code_reflects_broken_links(), test_complete_chain_has_no_problems(), test_missing_decision_and_missing_source_item_are_reported(), test_superseded_citation_is_reported(), test_new_types_obey_the_same_supersede_rules() (+1 more)

### Community 110 - "Community 110"
Cohesion: 0.22
Nodes (9): contradictory_evidence, evidence_gaps, failure_modes, missing_assumptions, missing_evidence_queries, recommend_revision, severity, summary (+1 more)

### Community 111 - "Community 111"
Cohesion: 0.22
Nodes (9): enum, commentary, earnings, guidance, legal, macro, other, personnel (+1 more)

### Community 112 - "Community 112"
Cohesion: 0.22
Nodes (9): items, type, uniqueItems, type, cited_evidence_ids, thesis_evidence_ids, items, type (+1 more)

### Community 113 - "Community 113"
Cohesion: 0.22
Nodes (9): minLength, type, properties, horizon, reference_price, thesis, exclusiveMinimum, minLength (+1 more)

### Community 114 - "Community 114"
Cohesion: 0.22
Nodes (9): action, confidence, horizon, invalidation, target_weight, thesis, thesis_evidence_ids, ticker (+1 more)

### Community 115 - "Community 115"
Cohesion: 0.22
Nodes (9): contradictory_evidence, evidence_gaps, failure_modes, missing_assumptions, missing_evidence_queries, recommend_revision, severity, summary (+1 more)

### Community 116 - "Community 116"
Cohesion: 0.22
Nodes (9): enum, commentary, earnings, guidance, legal, macro, other, personnel (+1 more)

### Community 117 - "Community 117"
Cohesion: 0.22
Nodes (9): items, type, uniqueItems, type, cited_evidence_ids, thesis_evidence_ids, items, type (+1 more)

### Community 118 - "Community 118"
Cohesion: 0.22
Nodes (9): minLength, type, properties, horizon, reference_price, thesis, exclusiveMinimum, minLength (+1 more)

### Community 119 - "Community 119"
Cohesion: 0.22
Nodes (9): action, confidence, horizon, invalidation, target_weight, thesis, thesis_evidence_ids, ticker (+1 more)

### Community 120 - "Community 120"
Cohesion: 0.25
Nodes (6): date, Deterministic cache: one fetch per ticker per ET day, so a split effective…, Daily regular-session bars (open/close/volume) from stored quotes, oldest…, Compute features for one ticker and append a feature_snapshot record., _split_factor(), split_sessions()

### Community 121 - "Community 121"
Cohesion: 0.28
Nodes (9): aggregate_risk(), provenance_scores(), §9.2–9.3: dedupe by provenance (repeats never accumulate), decay each by its…, §9.3 saturating aggregate R = 1 − Π(1 − s_p); never exceeds 1., test_decay_and_age_out(), test_resolution_closes_provenance(), test_same_provenance_reread_never_accumulates(), test_saturating_aggregate_never_exceeds_one() (+1 more)

### Community 122 - "Community 122"
Cohesion: 0.25
Nodes (8): decision_history(), Any, datetime, Decision-log append API (§8.2, §12). Transitions append with…, _transitions(), validate_state_transition(), test_legal_and_illegal_transitions(), test_submitted_has_flatten_and_expiry_exits()

### Community 123 - "Community 123"
Cohesion: 0.25
Nodes (8): abstain, category, importance, relevant, sentiment, thesis_impact, uncertainty, required

### Community 124 - "Community 124"
Cohesion: 0.32
Nodes (3): Scenario articles as an ordinary feed connector, so ingestion goes through the…, ScenarioConnector, FeedItem

### Community 125 - "Community 125"
Cohesion: 0.25
Nodes (8): abstain, category, importance, relevant, sentiment, thesis_impact, uncertainty, required

### Community 126 - "Community 126"
Cohesion: 0.32
Nodes (3): Laya, Extract + gate one stored feed item; append the extraction record. Admitted…, _sentences()

### Community 127 - "Community 127"
Cohesion: 0.32
Nodes (7): datetime, Citation validator (§3): cited IDs must (a) exist, (b) not be superseded, (c)…, Returns a list of violation reasons; empty list means citations valid., _ticker_matches(), validate_citations(), test_citation_event_type_macro(), test_citation_recorded_at_equal_start_rejected()

### Community 128 - "Community 128"
Cohesion: 0.43
Nodes (8): sized_ctx(), test_a_sized_exit_is_never_blocked_by_the_wall(), test_competition_single_stock_cap_is_the_outer_bound(), test_sized_target_is_accepted_by_the_existing_validator(), test_the_daily_loss_stop_overrules_a_sized_buy(), test_the_kill_switch_overrules_a_sized_buy(), test_whole_share_rounding_never_creates_a_duplicate_order(), wall_env()

### Community 129 - "Community 129"
Cohesion: 0.29
Nodes (6): additionalProperties, description, $id, $schema, title, type

### Community 130 - "Community 130"
Cohesion: 0.29
Nodes (7): minLength, type, additionalProperties, properties, type, assessment, financial_health

### Community 131 - "Community 131"
Cohesion: 0.29
Nodes (7): confidence, financial_health, negative_factors, positive_factors, summary, ticker, required

### Community 132 - "Community 132"
Cohesion: 0.29
Nodes (6): additionalProperties, description, $id, $schema, title, type

### Community 133 - "Community 133"
Cohesion: 0.29
Nodes (6): additionalProperties, description, $id, $schema, title, type

### Community 134 - "Community 134"
Cohesion: 0.29
Nodes (7): _hhmm(), Time-of-day bucket (open/midday/close) for a bar END or a wall clock. Buckets…, regime_of(), Stdev of 15-min log returns per regime bucket — the intraday volatility shape…, vol_profile(), test_regime_boundaries(), test_vol_profile_is_per_regime_and_skips_overnight()

### Community 135 - "Community 135"
Cohesion: 0.29
Nodes (6): additionalProperties, description, $id, $schema, title, type

### Community 136 - "Community 136"
Cohesion: 0.29
Nodes (7): minLength, type, additionalProperties, properties, type, assessment, financial_health

### Community 137 - "Community 137"
Cohesion: 0.29
Nodes (7): confidence, financial_health, negative_factors, positive_factors, summary, ticker, required

### Community 138 - "Community 138"
Cohesion: 0.29
Nodes (6): additionalProperties, description, $id, $schema, title, type

### Community 139 - "Community 139"
Cohesion: 0.29
Nodes (6): additionalProperties, description, $id, $schema, title, type

### Community 140 - "Community 140"
Cohesion: 0.29
Nodes (3): OrderGate, §6.4 global order gate: flatten/kill preempt everything, risk-reducing actions…, flatten/kill drop pending entries; risk exits survive.

### Community 141 - "Community 141"
Cohesion: 0.29
Nodes (7): fit(), Any, Profile fit in [0,1]. None in ⇒ None out: a degraded feature is never silently…, test_fit_band_tolerates_only_the_configured_distance(), test_fit_degenerate_boundaries_and_unknown_direction(), test_fit_low_and_high_are_opposite_directions(), test_fit_none_is_never_a_zero_or_a_one()

### Community 142 - "Community 142"
Cohesion: 0.29
Nodes (4): Clock, env(), fixture, _session()

### Community 143 - "Community 143"
Cohesion: 0.29
Nodes (4): Clock, env(), make_config(), fixture

### Community 144 - "Community 144"
Cohesion: 0.29
Nodes (4): Clock, env(), make_config(), fixture

### Community 145 - "Community 145"
Cohesion: 0.33
Nodes (6): enum, buy, hold, no-action, sell, action

### Community 147 - "Community 147"
Cohesion: 0.33
Nodes (6): enum, buy, hold, no-action, sell, action

### Community 148 - "Community 148"
Cohesion: 0.40
Nodes (6): composite(), Basket-weighted mean over the components that actually scored. A missing…, real_config(), test_composite_is_none_when_nothing_scored(), test_composite_renormalizes_over_the_components_that_scored(), test_zero_weight_component_is_dropped_not_averaged_in()

### Community 149 - "Community 149"
Cohesion: 0.33
Nodes (6): bar_boundary(), The latest COMPLETED bar end at or before `now`, or None when no bar of this…, parametrize, test_bar_boundary_floors_onto_the_session_grid(), test_bar_boundary_half_day_and_closed_days(), test_bar_boundary_utc_input_is_converted_to_et()

### Community 150 - "Community 150"
Cohesion: 0.40
Nodes (5): required, required, assessment, evidence_ids, factor

### Community 151 - "Community 151"
Cohesion: 0.40
Nodes (5): description, type, null, string, event_time

### Community 152 - "Community 152"
Cohesion: 0.40
Nodes (5): bearish, bullish, neutral, sentiment, enum

### Community 153 - "Community 153"
Cohesion: 0.40
Nodes (5): contradicts, no_effect, supports, thesis_impact, enum

### Community 155 - "Community 155"
Cohesion: 0.40
Nodes (5): required, required, assessment, evidence_ids, factor

### Community 156 - "Community 156"
Cohesion: 0.40
Nodes (5): description, type, null, string, event_time

### Community 157 - "Community 157"
Cohesion: 0.40
Nodes (5): bearish, bullish, neutral, sentiment, enum

### Community 158 - "Community 158"
Cohesion: 0.40
Nodes (5): contradicts, no_effect, supports, thesis_impact, enum

### Community 159 - "Community 159"
Cohesion: 0.50
Nodes (4): items, type, uniqueItems, evidence_ids

### Community 160 - "Community 160"
Cohesion: 0.50
Nodes (4): severity, maximum, minimum, type

### Community 161 - "Community 161"
Cohesion: 0.50
Nodes (4): maximum, minimum, type, confidence

### Community 162 - "Community 162"
Cohesion: 0.50
Nodes (4): type, supporting_evidence, items, type

### Community 163 - "Community 163"
Cohesion: 0.50
Nodes (4): uncertainty, maximum, minimum, type

### Community 164 - "Community 164"
Cohesion: 0.50
Nodes (4): maximum, minimum, type, confidence

### Community 165 - "Community 165"
Cohesion: 0.50
Nodes (4): target_weight, maximum, minimum, type

### Community 166 - "Community 166"
Cohesion: 0.50
Nodes (4): items, type, uniqueItems, evidence_ids

### Community 167 - "Community 167"
Cohesion: 0.50
Nodes (4): severity, maximum, minimum, type

### Community 168 - "Community 168"
Cohesion: 0.50
Nodes (4): maximum, minimum, type, confidence

### Community 169 - "Community 169"
Cohesion: 0.50
Nodes (4): type, supporting_evidence, items, type

### Community 170 - "Community 170"
Cohesion: 0.50
Nodes (4): uncertainty, maximum, minimum, type

### Community 171 - "Community 171"
Cohesion: 0.50
Nodes (4): maximum, minimum, type, confidence

### Community 172 - "Community 172"
Cohesion: 0.50
Nodes (4): target_weight, maximum, minimum, type

### Community 175 - "Community 175"
Cohesion: 0.67
Nodes (3): summary, minLength, type

### Community 176 - "Community 176"
Cohesion: 0.67
Nodes (3): minLength, type, invalidation

### Community 177 - "Community 177"
Cohesion: 0.67
Nodes (3): null, number, type

### Community 178 - "Community 178"
Cohesion: 0.67
Nodes (3): ticker, minLength, type

### Community 179 - "Community 179"
Cohesion: 0.67
Nodes (3): summary, minLength, type

### Community 180 - "Community 180"
Cohesion: 0.67
Nodes (3): minLength, type, invalidation

### Community 181 - "Community 181"
Cohesion: 0.67
Nodes (3): null, number, type

### Community 182 - "Community 182"
Cohesion: 0.67
Nodes (3): ticker, minLength, type

### Community 183 - "Community 183"
Cohesion: 0.67
Nodes (3): Path, §16.4: pre-register the analysis plan BEFORE results — which metric decides the…, write_analysis_plan()

## Knowledge Gaps
- **474 isolated node(s):** `moomoo-bot`, `$schema`, `$id`, `title`, `description` (+469 more)
  These have ≤1 connection - possible missing edges or undocumented components. (Counts symbols only; 1058 node(s) total have ≤1 connection when file, concept and rationale nodes are included.)
- **7 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `ConfigSnapshot` connect `Calendar, Clock & Config` to `Cycle Orchestration Runtime`, `News Clustering & Eligibility`, `Orchestrator Test Suite`, `Community 134`, `Telegram Operator`, `Budget Ledger & Agent Transport`, `News & Macro Feed Connectors`, `Community 143`, `Position Sizing Engine`, `Execution Engine & Order Lifecycle`, `Community 144`, `Community 148`, `Community 31`, `Community 32`, `Community 33`, `Community 34`, `Community 35`, `Community 38`, `Community 39`, `Community 40`, `Community 42`, `Community 43`, `Community 44`, `Community 45`, `Community 46`, `Community 47`, `Community 48`, `Community 50`, `Community 51`, `Community 54`, `Community 183`, `Community 56`, `Community 55`, `Community 58`, `Community 61`, `Community 63`, `Community 64`, `Community 66`, `Community 67`, `Community 68`, `Community 69`, `Community 70`, `Community 72`, `Community 73`, `Community 78`, `Community 79`, `Community 81`, `Community 90`, `Community 91`, `Community 98`, `Community 101`, `Community 107`, `Community 108`, `Community 121`, `Community 126`?**
  _High betweenness centrality (0.059) - this node is a cross-community bridge._
- **Why does `EvidenceStore` connect `Community 37` to `Cycle Orchestration Runtime`, `News Clustering & Eligibility`, `Orchestrator Test Suite`, `Broker Adapters & MCP`, `Calendar, Clock & Config`, `Telegram Operator`, `Evidence Index & Similarity`, `Budget Ledger & Agent Transport`, `News & Macro Feed Connectors`, `Community 142`, `Community 143`, `Execution Engine & Order Lifecycle`, `Leaderboard Persistence`, `Ranking CLI View`, `Community 144`, `Replay Clock & Scenarios`, `Community 31`, `Community 32`, `Community 34`, `Community 35`, `Community 36`, `Community 38`, `Community 39`, `Community 40`, `Community 42`, `Community 44`, `Community 46`, `Community 47`, `Community 48`, `Community 51`, `Community 56`, `Community 59`, `Community 60`, `Community 63`, `Community 66`, `Community 67`, `Community 69`, `Community 70`, `Community 72`, `Community 73`, `Community 74`, `Community 75`, `Community 79`, `Community 81`, `Community 83`, `Community 91`, `Community 101`, `Community 105`, `Community 106`, `Community 107`, `Community 109`, `Community 121`, `Community 122`, `Community 126`, `Community 127`?**
  _High betweenness centrality (0.054) - this node is a cross-community bridge._
- **Why does `MarketCalendar` connect `Community 52` to `Cycle Orchestration Runtime`, `News Clustering & Eligibility`, `Community 128`, `Bar Ingestion & Staleness`, `Orchestrator Test Suite`, `Broker Adapters & MCP`, `Calendar, Clock & Config`, `Telegram Operator`, `Budget Ledger & Agent Transport`, `Community 143`, `Ranking CLI View`, `Community 144`, `Execution Engine & Order Lifecycle`, `Community 149`, `Scoring & Provenance`, `Fake Broker Simulation`, `ET Schedule Resolution`, `Deterministic Client Order IDs`, `Community 32`, `Community 34`, `Community 38`, `Community 41`, `Community 42`, `Community 44`, `Community 45`, `Community 46`, `Community 47`, `Community 49`, `Community 50`, `Community 53`, `Community 55`, `Community 56`, `Community 59`, `Community 60`, `Community 66`, `Community 67`, `Community 69`, `Community 70`, `Community 72`, `Community 81`, `Community 91`, `Community 94`, `Community 101`, `Community 107`?**
  _High betweenness centrality (0.053) - this node is a cross-community bridge._
- **Are the 108 inferred relationships involving `EvidenceStore` (e.g. with `audit_orders()` and `_check_evidence()`) actually correct?**
  _`EvidenceStore` has 108 INFERRED edges - model-reasoned connections that need verification._
- **Are the 107 inferred relationships involving `MarketCalendar` (e.g. with `_preflight()` and `ReplayRun`) actually correct?**
  _`MarketCalendar` has 107 INFERRED edges - model-reasoned connections that need verification._
- **Are the 79 inferred relationships involving `ConfigSnapshot` (e.g. with `build_paper_client()` and `BarRecorder`) actually correct?**
  _`ConfigSnapshot` has 79 INFERRED edges - model-reasoned connections that need verification._
- **Are the 10 inferred relationships involving `current_state()` (e.g. with `EvidenceStore` and `test_create_decision_without_id_uses_id_as_subject()`) actually correct?**
  _`current_state()` has 10 INFERRED edges - model-reasoned connections that need verification._