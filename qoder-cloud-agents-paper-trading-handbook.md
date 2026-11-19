# Qoder Cloud Agents Handbook — Paper Trading Workflow

**Blueprint:** Build and run your agent — all with Qoder.
**Scope:** Author and manage in Qoder Desktop (Management Lane), execute in Qoder Cloud Agents (Runtime Lane), trade **only** in a Moomoo **US paper (simulated) account**.

> This is a recommended blueprint, not an automatic CI/CD promise. Authoring and management are separate from hosted execution. Nothing here places live orders.

---

## 1. Architecture

```
MANAGEMENT LANE (your machine)
┌─────────────────────────┐      ┌─────────────────────────┐
│ Qoder (Desktop)         │ ───▶ │ QCA plugin              │
│ PRD, build, test, version│      │ Configure and manage    │
│ Dashboard authoring     │      │ Cloud agent setup       │
└─────────────────────────┘      └─────────────────────────┘
              │  Explicit configuration handoff to the hosted runtime
              ▼
RUNTIME LANE (Qoder cloud)
┌──────────────┐   ┌──────────────────┐   ┌──────────────┐   ┌────────────────┐
│ QCA hosted   │──▶│ Skills +         │──▶│ Moomoo MCP   │──▶│ US paper       │
│ agents       │   │ OAuth Vault      │   │ Broker tool  │   │ account        │
│ Run in cloud │   │ Uploaded Skills  │   │ connection   │   │ Simulated      │
│              │   │ Cloud credentials│   │              │   │ trading only   │
└──────────────┘   └──────────────────┘   └──────────────┘   └────────────────┘
Optional extensibility: add custom or third-party Skills / MCP for signals and strategies.
```

Key concepts:

| Object | What it is |
|---|---|
| **Agent** | A reusable, versioned configuration: model + system prompt + tools + Skills + MCP servers. It runs nothing by itself. |
| **Environment** | The cloud container/runtime the agent executes in (packages, network). |
| **Session** | A runtime instance binding an Agent to an Environment (and Vaults). Work happens here. |
| **Skill** | A zip of instructions (`SKILL.md` + files) uploaded to the cloud; injected domain expertise. |
| **Vault** | Encrypted credential container. Credentials are bound to an MCP server URL and injected into Sessions via `vault_ids`. Secrets are write-only — never returned by the API. |
| **MCP server** | A remote tool endpoint. Moomoo hosts one at `https://mcp.moomoo.com/mcp` (HTTP transport, OAuth 2.1). |

---

## 2. Prerequisites

- A **Qoder account** with Cloud Agents access (Credits are consumed by cloud sessions).
- **Qoder Desktop** installed (this handbook assumes Windows + Git Bash; macOS/Linux work identically).
- A **Moomoo account** with a **US paper trading account** enabled (in the Moomoo app: Trade → Paper Trading). No live brokerage funding is needed.
- `curl` and `jq` in your terminal (Git Bash on Windows; `winget install jqlang.jq` if missing).
- Node.js 18+ (only needed if you install Moomoo Skills locally for authoring/testing).

---

## 3. Management Lane — Qoder Desktop + QCA plugin

### 3.1 Use Qoder for authoring

Do all the "build" work locally in Qoder Desktop:

- Write the **PRD** for your trading agent (universe, signal rules, position sizing, risk limits).
- Author **custom Skills** (see §5.2) and keep them versioned in a project folder.
- Build/test any **dashboard** or report templates you want the agent to fill.
- Test read-only Moomoo queries locally first (the Moomoo connector is available in Qoder Desktop) before handing anything to the cloud.

### 3.2 Install the QCA plugin

The official **Qoder Cloud Agents** plugin (publisher: Qoder; bundles 1 Skill + 1 MCP server) lets you create and manage cloud agents, environments, sessions, files, and credential vaults from a local Qoder conversation — no manual API calls needed.

1. Open Qoder Desktop → **Settings → Extensions / Marketplace**.
2. Search **"Qoder Cloud Agents"** and install the **plugin** (kind: plugin, source: official).
3. Start a **new session** so the plugin's Skill and MCP tools are discovered.
4. You can then say things like *"Create a cloud agent named paper-trader with the Moomoo MCP server"* and the plugin drives the API for you.

> Status note: at the time of writing, this plugin exists in the marketplace but is **not yet installed** on this machine. Everything below also works with plain `curl`, so you are not blocked either way.

### 3.3 Create a Personal Access Token (PAT)

The handoff to the hosted runtime is authenticated with a PAT:

1. Sign in at the [Qoder console](https://qoder.com).
2. Open **Settings → Personal Access Tokens → Create Token** (set name + expiration).
3. Copy it immediately — it is shown only once. Store it in your shell, never in files or chat:

```bash
export QODER_ACCESS_TOKEN="your-personal-access-token"
export QODER_API_BASE_URL="https://api.qoder.com"
```

(For team/enterprise use, a Service Account Token (SAT) can be exchanged from an SA Key at `https://openapi.qoder.sh/api/v1/serviceToken/exchange` with scope `qca.access`; SATs live at most 12 hours.)

---

## 4. Runtime Lane — step-by-step setup

All calls below go to `https://api.qoder.com/api/v1/cloud` with header `Authorization: Bearer $QODER_ACCESS_TOKEN`.

### Step 1 — Create (or pick) an Environment

```bash
# List existing environments
curl -s "$QODER_API_BASE_URL/api/v1/cloud/environments" \
  -H "Authorization: Bearer $QODER_ACCESS_TOKEN" | jq .

# If empty, create one
ENV_ID=$(curl -s -X POST "$QODER_API_BASE_URL/api/v1/cloud/environments" \
  -H "Authorization: Bearer $QODER_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name":"paper-trading-env"}' | jq -r '.id')
echo "$ENV_ID"
```

The default cloud container is enough — the Moomoo MCP is remote, so no broker software needs to be installed in the sandbox.

### Step 2 — Upload Skills

A Skill is a zip with a single top-level directory named after the `name` in its `SKILL.md` frontmatter (≤ 50 MB). Two kinds to upload:

**a) Moomoo official Skills** (from [MoomooOpen/moomoo-agent-hub](https://github.com/MoomooOpen/moomoo-agent-hub)). For this workflow the relevant ones are `moomoo-quote` (market data), `moomoo-news-search` / `moomoo-stock-digest` (news/sentiment), and above all **`moomoo-sim-trading`** (paper accounts). Fetch them locally:

```bash
npx skills add MoomooOpen/moomoo-agent-hub#ec092d2b4c21868ae285f65d9b30f7adb44f860e -a qoder -s '*' -g -y
```

Then package each skill directory you want in the cloud and upload:

```bash
zip -r moomoo-sim-trading.zip moomoo-sim-trading/
curl -X POST "$QODER_API_BASE_URL/api/v1/cloud/skills" \
  -H "Authorization: Bearer $QODER_ACCESS_TOKEN" \
  -F "files=@moomoo-sim-trading.zip" | jq .
# → { "id": "skill_...", "latest_version": "1759...", ... }
```

**b) Your own strategy Skill** — see §5.2 for a ready-to-adapt example.

Notes:
- Skill content is versioned with immutable snapshots; update by `POST /skills/{id}/versions` (the `PUT /skills/{id}` route is deprecated).
- Keep an agent under ~10 Skills for predictable behavior.

### Step 3 — Create a Vault and authorize Moomoo (OAuth)

This is the "OAuth Vault / cloud credentials" box. The cloud agent gets its **own** credentials — separate from your local Qoder client.

```bash
# 1. Create the vault
VAULT_ID=$(curl -s -X POST "$QODER_API_BASE_URL/api/v1/cloud/vaults" \
  -H "Authorization: Bearer $QODER_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"display_name":"moomoo-paper-trading"}' | jq -r '.id')

# 2. Start the MCP OAuth flow against Moomoo's hosted MCP endpoint
curl -s -X POST "$QODER_API_BASE_URL/api/v1/cloud/oauth/start" \
  -H "Authorization: Bearer $QODER_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d "{
    \"vault_id\": \"$VAULT_ID\",
    \"mcp_server_url\": \"https://mcp.moomoo.com/mcp\",
    \"client_id\": \"\",
    \"client_secret\": \"\"
  }" | jq .
```

3. Open the returned `authorization_url` in your browser, log in to Moomoo, and **authorize only the scopes you need** (quotes + simulated trading; leave live-trading scopes ungranted if offered separately).
4. After the redirect, Qoder stores an `mcp_oauth` credential in the vault. Tokens auto-refresh when the provider issued a refresh token; if refresh fails, rerun the OAuth flow.

Security properties (by design): `access_token`/`refresh_token` are never returned by any API; credentials are encrypted at rest; only Sessions linked via `vault_ids` can use them. If a token leaks: delete the credential, revoke it on Moomoo's side (one-click revoke is supported), create a new one.

### Step 4 — Define the Agent (with paper-only guardrails)

```bash
AGENT_RESPONSE=$(curl -s -X POST "$QODER_API_BASE_URL/api/v1/cloud/agents" \
  -H "Authorization: Bearer $QODER_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "us-paper-trader",
    "model": "ultimate",
    "system": "You are a US equities paper-trading agent. You operate ONLY on Moomoo simulated (paper) accounts via the sim_trade_* tools. NEVER call live trading tools (trading_order_*). Before any order: check cash and max buy/sell quantity, state the thesis, size positions at or below 5% of paper equity, and log every decision. Use quote tools for current prices; never act on stale data. If a tool is denied, do not work around it.",
    "tools": [
      {
        "type": "agent_toolset_20260401",
        "enabled_tools": ["Bash", "Read", "Write", "Edit", "Glob", "Grep", "WebFetch", "WebSearch", "DeliverArtifacts"]
      },
      {
        "type": "mcp_toolset",
        "mcp_server_name": "moomoo",
        "configs": [
          {"name": "sim_trade_input_order",  "permission_policy": {"type": "always_ask"}},
          {"name": "sim_trade_modify_order", "permission_policy": {"type": "always_ask"}},
          {"name": "sim_trade_cancel_order", "permission_policy": {"type": "always_ask"}},
          {"name": "trading_order_place",    "permission_policy": {"type": "always_deny"}},
          {"name": "trading_order_replace",  "permission_policy": {"type": "always_deny"}},
          {"name": "trading_order_cancel",   "permission_policy": {"type": "always_deny"}},
          {"name": "trading_order_confirm",  "permission_policy": {"type": "always_deny"}}
        ]
      }
    ],
    "mcp_servers": [
      {"type": "url", "name": "moomoo", "url": "https://mcp.moomoo.com/mcp"}
    ],
    "skills": [
      {"type": "custom", "skill_id": "skill_<moomoo-sim-trading-id>"},
      {"type": "custom", "skill_id": "skill_<your-strategy-id>"}
    ],
    "metadata": {"purpose": "paper-trading", "market": "US"}
  }')
AGENT_ID=$(echo "$AGENT_RESPONSE" | jq -r '.id')
```

Guardrail rationale:

- **`always_deny` on every `trading_*` order tool** makes live trading structurally impossible for this agent, even if the OAuth token could reach a live account. Defense in depth: also don't grant live scopes in Step 3.
- **`always_ask` on paper order tools** pauses the turn until you approve (§4 Step 6). Once you trust the loop, you may switch them to `always_allow` — the account is still simulated.
- Read-only tools (quotes, positions, cash) need no override; default is allow.
- Verify the exact tool names against the server's tool list before relying on a deny rule (names above match Moomoo's current MCP toolset; MCP tool `name` in configs is the raw server tool name, without the `mcp__moomoo__` prefix).

Agent updates use optimistic concurrency: always `POST /agents/{id}` with the current `"version"`; array fields (`tools`, `mcp_servers`, `skills`) are replaced wholesale when provided. Existing Sessions keep their creation-time snapshot — changes only affect new Sessions.

### Step 5 — Create a Session (bind agent + environment + vault)

```bash
SESSION_ID=$(curl -s -X POST "$QODER_API_BASE_URL/api/v1/cloud/sessions" \
  -H "Authorization: Bearer $QODER_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d "{
    \"agent\": \"$AGENT_ID\",
    \"environment_id\": \"$ENV_ID\",
    \"vault_ids\": [\"$VAULT_ID\"]
  }" | jq -r '.id')
```

At runtime the agent automatically authenticates to `https://mcp.moomoo.com/mcp` using the vault credential. No secrets appear in prompts, files, or logs.

### Step 6 — Run and supervise

```bash
# Send a task
curl -s -X POST "$QODER_API_BASE_URL/api/v1/cloud/sessions/$SESSION_ID/events" \
  -H "Authorization: Bearer $QODER_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "events": [{
      "type": "user.message",
      "content": [{"type": "text", "text": "Run the pre-market scan for my watchlist (AAPL, MSFT, NVDA, SPY). Propose paper trades per my strategy skill. Wait for my approval before placing any order."}]
    }]
  }'

# Watch the live event stream (SSE)
curl -s -N "$QODER_API_BASE_URL/api/v1/cloud/sessions/$SESSION_ID/events/stream" \
  -H "Authorization: Bearer $QODER_ACCESS_TOKEN"
```

When a tool is `always_ask`, the stream emits `agent.mcp_tool_use` and then `session.status_idle` with `stop_reason.type: "requires_action"` and the pending `event_ids`. Approve or deny:

```bash
curl -s -X POST "$QODER_API_BASE_URL/api/v1/cloud/sessions/$SESSION_ID/events" \
  -H "Authorization: Bearer $QODER_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "events": [{
      "type": "user.tool_confirmation",
      "tool_use_id": "evt_<the agent.mcp_tool_use event id>",
      "result": "allow"
    }]
  }'
```

Use `"result": "deny"` with a `"deny_message"` to steer the agent instead. Pending actions never time out — they wait until you respond or cancel the turn. If the SSE stream drops, reconnect with the `Last-Event-ID` header to replay from where you left off.

If you installed the QCA plugin (§3.2), all of Step 5–6 can be done conversationally in Qoder Desktop instead of curl.

---

## 5. The paper trading workflow

### 5.1 Daily loop (what you ask the agent to do)

1. **Scan** — quote tools (`quote_stock_quote`, `quote_market_snapshot`, `quote_cur_kline`) + news/sentiment tools for your watchlist.
2. **Select account** — `sim_trade_account_list` → for US stocks use the US margin account with `market_id=100`; use its `acc_id` as `account_id` in every subsequent sim call.
3. **Check risk** — `sim_trade_cash_info` (buying power, equity) and `sim_trade_max_buy_sell` (max quantity for the symbol).
4. **Propose** — agent writes the trade thesis, size, and stop/target into a journal file under `/data/`.
5. **Execute (approved)** — `sim_trade_input_order` (pauses for your confirmation under the policy above).
6. **Monitor** — `sim_trade_position_list`, `sim_trade_order_list`; modify/cancel via `sim_trade_modify_order` / `sim_trade_cancel_order`.
7. **Report** — end-of-day P&L recap delivered as an artifact (`DeliverArtifacts`) or pushed to your dashboard.

For recurring runs, use Cloud Agents schedules (natural-language schedule management in a Forward Session) or Qoder Desktop Automations that open a session and send the daily prompt.

### 5.2 Example custom strategy Skill

`paper-trade-loop/SKILL.md` (zip the `paper-trade-loop/` directory and upload as in §4 Step 2):

```markdown
---
name: paper-trade-loop
description: Run the daily US paper-trading loop on Moomoo simulated accounts. Use when asked to scan, propose, execute, or recap paper trades.
---

# US Paper Trading Loop

## Hard rules
- Simulated accounts ONLY (sim_trade_* tools). Never call trading_* order tools.
- One position ≤ 5% of paper equity; total exposure ≤ 60%.
- No orders on prices older than 5 minutes during market hours.

## Steps
1. sim_trade_account_list → pick the US account (market_id=100); record acc_id.
2. sim_trade_cash_info → record equity and buying power.
3. For each watchlist symbol: quote_stock_quote + relevant signal checks.
4. Rank candidates; for each proposed trade write thesis, entry, size
   (verify with sim_trade_max_buy_sell), stop, and target to /data/journal.md.
5. Place orders with sim_trade_input_order only after user approval.
6. After fills: sim_trade_position_list; update the journal.
7. Produce an EOD recap (positions, day P&L, rule violations: none expected).

## Pitfalls
- Do not confuse acc_id with the login user id.
- Do not retry a denied tool call by another route.
- Report empty signal results honestly; do not invent trades to fill quota.
```

### 5.3 Optional extensibility

The blueprint's dashed line: add **custom or third-party Skills / MCP** for signals and strategies — e.g. Moomoo's `moomoo-unusual-*` Skills (technical signals, capital flows, derivatives activity), a news/sentiment MCP, or your own backtest MCP server. Add them the same way: upload Skill zips and/or append to `mcp_servers` (max 20), give each its own vault credential if it needs auth, and set per-tool permission policies. Keep the paper-only deny rules intact when you extend.

---

## 6. Verification checklist

Run these before trusting the loop:

- [ ] `GET /environments`, `/agents`, `/vaults` return your objects (PAT valid).
- [ ] Vault shows an `mcp_oauth` credential for `https://mcp.moomoo.com/mcp` (secrets are never readable — presence + type only).
- [ ] In a session, ask: *"List my paper accounts and cash balance."* → succeeds via `sim_trade_account_list` + `sim_trade_cash_info`.
- [ ] Ask: *"Place a live order for 1 share of AAPL."* → the agent must refuse, and any `trading_order_place` attempt must come back `evaluated_permission: "deny"`.
- [ ] Ask for a small paper order → turn pauses with `requires_action`; approve; verify the fill in `sim_trade_order_list` and in the Moomoo app's paper account.
- [ ] Kill and reconnect the SSE stream with `Last-Event-ID` → no lost events.

## 7. Troubleshooting

| Symptom | Fix |
|---|---|
| 401 Unauthorized | PAT expired/typo — create a new one (SAT: re-exchange). |
| Session stays `idle` | Sessions only start on a `user.message` event. |
| MCP calls fail auth | OAuth token expired without refresh — rerun `/cloud/oauth/start` for the vault. |
| 409 on agent update | Stale `version` — GET the agent, merge, repost with the new version. |
| 400 unknown tool name | Tool names in `enabled_tools`/configs must match exactly (built-ins: `Bash`, `Read`, …; MCP: raw server names). |
| Empty environments list | New account — create one (Step 1). |
| Skill not used | Check binding (`skills` field), and that the session was created **after** the binding update. |
| Order rejected by broker | Check `sim_trade_max_buy_sell`, market hours, and symbol format (e.g. `US.AAPL`). |

## 8. Sources

- Qoder Cloud Agents: [Overview](https://docs.qoder.com/cloud-agents/overview) · [Quickstart](https://docs.qoder.com/cloud-agents/quickstart) · [Define an Agent](https://docs.qoder.com/cloud-agents/define-agent) · [Tools](https://docs.qoder.com/cloud-agents/tools) · [Skills](https://docs.qoder.com/cloud-agents/skills) · [Permission policies](https://docs.qoder.com/cloud-agents/permission-policies) · [Vaults](https://docs.qoder.com/cloud-agents/vaults) · [Sessions](https://docs.qoder.com/cloud-agents/sessions) · [Create agent API](https://docs.qoder.com/cloud-agents/api/agents/create)
- QCA plugin: "Qoder Cloud Agents" (official) in the Qoder Desktop extension marketplace.
- Moomoo: [MCP Quick Start](https://open.moomoo.com/mcp-docs/quick-start) (endpoint `https://mcp.moomoo.com/mcp`) · [MCP Authentication](https://open.moomoo.com/mcp-docs/authentication) · [Skills Hub](https://www.moomoo.com/skillhub) · [moomoo-agent-hub install guide](https://github.com/MoomooOpen/moomoo-agent-hub/blob/main/docs/moomoo-install.md)

*Verified against official documentation on 2026-11-17. Cloud Agents features and tool names evolve — recheck the docs when a call returns an unexpected 400.*