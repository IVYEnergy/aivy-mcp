# aivy-mcp

<!-- mcp-name: io.github.IVYEnergy/aivy-mcp -->

An [MCP](https://modelcontextprotocol.io) server that lets your own AI assistant
(Claude Code, Claude Desktop, ChatGPT, Codex, Cursor, ...) read and control
**your own** solar + battery system through the
[Aivy Developer API](https://bridge.ivyenergy.com.au/v1/docs) by Ivy Energy.

Works with every brand Aivy runs: Sungrow, Sigenergy, FoxESS, AlphaESS, SolaX
and more. The same tools, whatever the inverter.

## 1. Get a key (or let the chat do it)

**Try it first.** Add the server without any key (step 2) and ask about the
demo sites: the brand list, the demo sites and their readings and prices
answer without an account. Your own system needs one. For a Sungrow,
Sigenergy or SolaX system you do not register: say "connect my Sungrow",
accept the terms, and the account is made when the vendor confirms the
device; its key is stored on your computer. Set an email and a password
later (say "I want to use the Aivy app") when you want the app or the web.

**In the chat.** Say "sign me up
to Aivy" or "sign in to my Aivy account". The assistant walks through the
terms, the emailed code and the permission level (read only, or read and
control), and the server stores the key on your computer
(`~/.aivy/credentials.json`, readable by you only). The key is never shown
in the chat.

**On the web.** Open [bridge.ivyenergy.com.au/developer](https://bridge.ivyenergy.com.au/developer),
sign up or sign in, and create a key. Pick **Read only** to let an assistant
look, or **Read and control** to let it change the energy mode, Ai+ settings
and connect systems. Then pass it as `AIVY_API_KEY` (step 2). The key sees
exactly what your account sees, nothing more.

No hardware yet? The demo sites (`sandbox:...`, replayed real data) are
listed with every key and with none; mode and Ai+ changes on them need a key,
are kept for your account only and never reach hardware, so you can try
everything first. Accounts and keys can also
be created from the API itself; see the
[Quickstart](https://bridge.ivyenergy.com.au/v1/docs#description/quickstart).

## 2. Add the server

**Claude Desktop, no terminal:** download `aivy-mcp-<version>.mcpb` from the
[latest release](https://github.com/IVYEnergy/aivy-mcp/releases/latest) and
open it; Claude Desktop installs it as an extension with the Aivy icon, and
fetches the server with its own `uv`. Then say "sign me up to Aivy".
(`mcpb/build.py` builds that file from the released package.)

**One line** (macOS, Linux; installs `uv` if missing, then writes the server
into every MCP client it finds: Codex, Claude Code, Claude Desktop, Cursor):

```bash
curl -fsSL https://raw.githubusercontent.com/IVYEnergy/aivy-mcp/main/install.sh | sh
```

Already have `uv`? `uvx --from aivy-mcp@latest aivy-mcp-setup` does the same, and
`aivy-mcp setup --client codex --key aivy_sk_...` targets one client or
stores an existing key. Files are backed up before they change. Restart the
client, then say "sign me up to Aivy". An assistant that can run shell
commands (Claude Code, Codex) can run the line for you.

Or by hand. Claude Code (drop `-e AIVY_API_KEY=...` to sign up or sign in from the chat instead):

```bash
claude mcp add aivy -e AIVY_API_KEY=aivy_sk_... -- uvx aivy-mcp==0.13.2
```

Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.aivy]
command = "uvx"
args = ["aivy-mcp==0.13.2"]
# optional: [mcp_servers.aivy.env] AIVY_API_KEY = "aivy_sk_..."
```

Claude Desktop / Cursor / any MCP client (`mcpServers` block):

```json
{
  "mcpServers": {
    "aivy": {
      "command": "uvx",
      "args": ["aivy-mcp==0.13.2"],
      "env": { "AIVY_API_KEY": "aivy_sk_..." }
    }
  }
}
```

No `uv`? `pipx run aivy-mcp` or `pip install aivy-mcp && aivy-mcp` work too.

**Updating.** Every entry pins its release (`aivy-mcp==0.13.2`): the server
can control a battery, so it moves to new code when you decide, not when PyPI
serves it. The server checks PyPI once per start and, when a newer release
exists, the playbook (`get_agent_guide`) ends with a short update note the
assistant passes on; `AIVY_MCP_NO_UPDATE_CHECK=1` turns that off. To update,
run the one-line installer again: it rewrites the entry to the new release
and keeps your key. Entries written by 0.11.3 to 0.13.1 ran `aivy-mcp@latest`
and updated themselves at every restart; the installer moves them to a pin
too. The Claude Desktop extension pins its version as well: open the new
`.mcpb` from the latest release.

**Releases** are built and uploaded by the `publish.yml` workflow in this
repository through PyPI Trusted Publishing, so each file on PyPI carries a
signed provenance attestation naming the commit it came from (shown on the
PyPI release page). Nothing is uploaded from a developer's computer.

Assistants that cannot run local tools (ChatGPT in the browser) can use the
HTTP API directly. Paste this into the chat:

> Use the Aivy Developer API at https://bridge.ivyenergy.com.au/v1 with the
> header `Authorization: Bearer aivy_sk_...`. Read
> https://bridge.ivyenergy.com.au/v1/llms.txt first, then GET /sites.

## 3. Ask

- "How's my battery doing?"
- "Why did it charge at 3am?"
- "What are prices doing tonight? Should I sell?"
- "Plan the best time to sell tonight, keep 20%, then apply it."
- "Charge at 5 kW to 90% for the next two hours." (control key)
- "Make Ai+ a bit more aggressive on exports." (control key)
- "Connect my Sungrow inverter, serial A2340000001, NMI 2001234567." (control key)
- "Email me when the battery drops below 20%."
- "I want to write my own strategy: sell above 40c, charge when import goes negative, hold overnight." (control key; the AI writes the rules, you approve)
- "Here is my latest power bill. Run the battery so the next bill is as low as possible." (households; see below)

## Home energy plan (households)

Once your own system is connected, the assistant can run the battery for the
lowest bill on the tariff you really pay, and keep watch:

1. **It asks for your latest electricity bill**, reads the tariff off it and
   proves the reading by recomputing the bill line by line (`check_bill`). A
   retailer's name is not enough: existing customers are often on rates that
   are no longer published.
2. It looks up the published plan the bill names (`find_retail_plan`) for
   what a bill does not print: the hours of each rate and the clock they run
   on. Australia only, from the Australian Energy Regulator's public data.
3. It asks what it cannot know (your suburb for the weather, charge to keep
   for a power cut, days away) and saves it (`set_home_profile`). The reserve
   limits what the plan buys and sells; a true backup reserve is set in the
   inverter's own app.
4. `plan_home_energy` plans the next 24 to 72 hours from your home's own use
   at each time of day, the solar forecast and the battery's charge now. It
   prices the settings you are on, the recommended time slots as the device
   would run them, and the best schedule a solver finds as a yardstick, and
   lists the cheapest grid hours and the hours of spare solar for anything
   you can move yourself.
5. **Nothing is set without your yes.** The plan carries the exact
   `set_energy_mode` call; it lasts 24 hours and then hands back.
6. With `mode: review` the same tool answers "should the owner hear about
   anything now?" for an assistant that runs it on a schedule: it speaks up
   when new settings are clearly better, when the ones set are about to run
   out, or when little sun is forecast, and stays quiet otherwise. An MCP
   server cannot start a conversation, so this relies on your assistant's own
   scheduler; a scheduled run never changes a setting.

What stays where: the tariff, the suburb's position (rounded to 0.1 degree)
and the history already read are kept on your computer under
`~/.aivy/homes/`, readable by you only. From a bill only prices, quantities
and dates are used: any other field is refused by the tool, and so is a long
number in a tariff's text. A tariff counts as confirmed only when the bill
is reproduced and prints energy bought; charges the bill has no line for
are named as unproven in every plan. Two public services are asked: the regulator's plan data (the
retailer and a plan id) and [Open-Meteo](https://open-meteo.com) for
sunlight (the rounded position and the panels' tilt and direction).

For households on fixed or time-of-use rates. Business tariffs and demand
charges are refused; a home billed at Amber's wholesale prices uses Ai+
instead. The tariff calculator, bill checker and planner under
`src/aivy_mcp/tariffkit` are copied from Ivy Energy's electricity tariff
assistant by `scripts/vendor_tariffkit.py`: change them there, not here.

## For agents: the playbook

Tool descriptions say what each call does. The **playbook** says how to get
a job done with them: which tools answer which questions, when to stop and
confirm, how forced mode and its hand-back work, what each error means, and
the step-by-step workflows (status, diagnosis, prices, earnings, selling
tonight, keeping a reserve, charging now, connecting a system, Ai+ tuning,
the home energy plan).
It is one text, delivered four ways:

| Where | How to use it |
|---|---|
| MCP tool `get_agent_guide` | Any MCP client: the server's instructions ask the model to call it once per conversation. |
| Claude Code / Claude skill | Copy [`skills/aivy`](skills/aivy) into `~/.claude/skills/` (or a project's `.claude/skills/`). |
| Codex, Cursor, other rule files | Paste [`src/aivy_mcp/playbook.md`](src/aivy_mcp/playbook.md) into `AGENTS.md` or your rules. |
| HTTP-only assistants (ChatGPT in the browser) | Tell it to read https://bridge.ivyenergy.com.au/v1/agent-guide.md first. |

### Checking an agent against it

[`evals/cases.json`](evals/cases.json) holds conversation cases (the user's
words, the tools a good agent calls in order, the ones it must not call, and
whether the turn has to end in a question). [`evals/check.py`](evals/check.py)
judges a transcript:

```bash
# Claude Code, headless, with the server configured as "aivy":
claude -p "Sell at the best prices tonight, keep 20%." --output-format stream-json > t.json
python evals/check.py sell-tonight-propose t.json
```

A transcript can also be a plain list: `[{"name": "get_status", "args": {}}]`,
or `{"calls": [...], "text": "final reply"}`. Run the cases after changing
the playbook, the tool descriptions or the model.

## Cards in chat

Hosts that render [MCP Apps](https://github.com/modelcontextprotocol/ext-apps)
(and ChatGPT through its Apps SDK) show sixteen of the tools as cards instead
of text, in the same style as the Aivy mobile app, light and dark:

| Tool | Card |
|---|---|
| `get_status` | SOC ring and the four power flows (solar, home, grid, battery) |
| `get_prices` | Buying / selling now, the next hours as bars, the best hours to sell highlighted |
| `plan_discharge` | The sell plan (revenue headline, the chosen windows on a timeline) or the hold-a-reserve plan, with an **Apply** button; the click is the user's yes and calls `set_energy_mode` |
| `get_registration_terms` | A sign-up / sign-in form: email, password, permission level and the terms are entered in the card and sent to Aivy by the card itself, never through the chat |
| `get_energy_mode` | Control panel: today's windows on a 24-hour bar, the pending hand-back, mode buttons and a manual charge / discharge form; under Ai+, its levers as sliders and switches built from the engine's own ranges, with Save. A click is the user's yes |
| `list_vendors` | Connect a system: pick the brand, enter what it needs (or sign in at the vendor), see the new site appear |
| `get_curve` | Power history: solar, home, battery, grid lines with SOC |
| `get_earnings` | A day's net, earned, cost, exported and imported, hour by hour |
| `get_operations` | Timeline of what the platform did and why |
| `list_alerts` | Alert rules with Delete, and a form to add one; called with the rule the person asked for, the form comes filled in and one click adds it |
| `create_alert`, `delete_alert` | The same card, already showing the rule just added (marked new) or the remaining rules |
| `list_sites` | Your sites with a Status button each |
| `start_strategy`, `get_strategy`, `end_strategy` | Strategy mode: the rules the AI wrote in plain words, what they would do right now, the lease and the limits, with Start; then the running strategy with its last action, recent decisions and Stop |

Every card is one self-contained HTML document (no network, no assets), so
it works under the extension's default content security policy. Hosts
without the extension get the same data as JSON. To look at the cards
locally: `node tests/ui/shoot.mjs` (needs `playwright`).

## Tools

| Tool | Changes anything? | What it does |
|---|---|---|
| `get_agent_guide` | no | The playbook above |
| `get_registration_terms`, `register_account`, `verify_registration` | account only | Create an Aivy account from the chat; the key is stored locally |
| `sign_in` | account only | Create and store a key for an existing account (password used once) |
| `list_sites` | no | Your sites (ids look like `sungrow:1445844`) and whose key this is, read or control; without a key, the demo sites |
| `get_status` | no | Live SOC and power flows, with the site's capacity, limits, timezone and mode |
| `get_curve` | no | 5-minute or daily history |
| `get_earnings` | no | A day's energy, priced at Amber's actual prices |
| `get_operations` | no | What the platform did and why |
| `get_prices` | no | Amber prices now and forecast |
| `list_alerts` | no | Alert rules on a site and the 20 most recent firings |
| `create_alert`, `delete_alert` | account only | Threshold alerts to inbox, push and email; never control the battery |
| `list_vendors` | no | Supported brands and what connecting one needs |
| `connect_site` | **yes** | Link the user's system (serial + NMI, system id, or an OAuth link to open); without a key, Sungrow, Sigenergy and SolaX (v2) make the account at the bind |
| `disconnect_site` | **yes** | Remove a site from the account |
| `request_password_link` | account only | A link for the owner of an account made at the bind to set an email and a password |
| `delete_account` | **yes** | Delete an account made at the bind that has no password (frozen now, removed after 30 days) |
| `get_energy_mode` | no | Mode, windows, pending hand-back; Ai+ variant, settings and tunable ranges |
| `set_energy_mode` | **yes** | selfConsumption / amber_smart (Ai+) / au_forecast_export, au_negative_price, au_smart_energy, au_weather_season (AU-01..04 student strategies) / forced (time-boxed); without a mode, change Ai+ levers or variant |
| `plan_discharge` | no | Propose a sell schedule from the forecast (`goal: best_price`) or a discharge that lands on a SOC at a time (`goal: target_soc`) |
| `get_strategy` | no | Strategy mode: what is running |
| `start_strategy`, `end_strategy` | **yes** | Preview the AI-written rules against the readings (a dry run), then run them or replace the running ones; stop them. Nothing starts without the previewed `proposal_id`; the server keeps the limits and hands the site back when it ends |
| `get_home_energy_guide` | no | How to get from a household's bill to a plan and a scheduled review |
| `find_retail_plan` | no | The published plan a bill names: hours and clock of each rate (Australia) |
| `check_bill` | local profile only | Prove a tariff by recomputing the owner's bill; a reproduced tariff is saved for the home |
| `set_home_profile` | local profile only | What is remembered about a home: tariff, suburb, backup reserve, days away |
| `plan_home_energy` | no | The battery's next 24 to 72 hours on the owner's tariff, habits and weather; `mode: review` for scheduled checks. Returns the `set_energy_mode` call to make after a yes |

## What the server enforces, whatever the assistant does

- A key sees only its owner's sites; writes need the control scope.
- A forced (manual) mode set through the API **always reverts** to the previous
  mode after `duration_minutes` (default 4 h, max 24 h).
- A strategy written by the AI runs on a lease (default a day, max a week),
  may change the action at most three times an hour, treats stale readings
  as `auto`, and hands the site back to its previous mode when it ends.
- The SOC floor and grid export limits cannot be overridden.
- Every call is recorded with the key id and client; keys can be revoked in
  the app at any time and stop working immediately.
- Per-key rate limit (default 120/min). Readings refresh about once a minute.

## Development

```bash
git clone https://github.com/IVYEnergy/aivy-mcp && cd aivy-mcp
uv run --with pytest pytest
uv run aivy-mcp            # needs AIVY_API_KEY
```

The package also lives in Ivy Energy's main repository under `sdk/aivy-mcp`;
this public repository is where it is released from.

Point at another deployment with `AIVY_API_URL=https://host/v1`.

## License

Apache License 2.0. See [LICENSE](LICENSE).
