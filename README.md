# 🛡️ Perpetraders Guard

A free risk co-pilot and auto-journal for **MyFundedPerps** accounts, made by the Perpetraders community.

It runs on your own computer, reads your accounts through the official MyFundedPerps API, and shows
one dashboard in your browser:

| | What you get |
|---|---|
| **Room meters** | Dollars left before the daily loss limit and the max drawdown limit, for every account, updated every few seconds. Gold at 50% left, orange at 25%, red at the limit. |
| **Warnings** | On the dashboard, with an optional sound, and optionally in your own Discord channel. |
| **Pre-trade check** | Pick a market, side, size and stop. It asks the platform for a live quote and tells you what a stop-out costs (price move + both fees) as a share of today's room, and the biggest size that fits your risk budget. |
| **Auto-journal** | Every closed position is saved with P&L, fees and hold time. Stats for today and all time, fees vs. gross wins, P&L by hour. Can also copy trades into the Perpetraders Trade Journal. |
| **Trade replay** | Click any trade to replay it on MyFundedPerps' own price history, with your entry, exit and how far it went for and against you. |
| **Share videos** | Attach the share video MyFundedPerps makes for a trade (pick it from your recent downloads or drop it in). Play it on the trade's page, copy it to paste straight into Discord or X, or download it. Videos stay on your computer. |
| **Hard stop (optional, off by default)** | Closes all positions once when your daily room falls to a level you choose. |

## Try it first (no account needed)

Double-click **`Try Demo.cmd`**. A fake 50K challenge slides toward its daily limit and back every
4 minutes so you can watch the warnings fire.

## Set it up

1. Install **Python 3.9 or newer** from python.org (tick *Add python.exe to PATH*). Nothing else to install.
2. In MyFundedPerps go to **Settings → API Keys → Create API Key**. Pick **Read Only**.
   (Want to practise first? Pick environment *Test (Sandbox)*; you get a key starting `fp_test_`.)
3. Double-click **`Start Guard.cmd`**. The first time, it creates a `.env` file and opens it in Notepad:
   paste your key after `MFP_API_KEY=`, save, and double-click `Start Guard.cmd` again.
4. The dashboard opens at **http://127.0.0.1:8798**. Keep the black window open while you trade.

Check your key without starting anything: `python guard.py --check`.

## Settings (`.env`)

| Setting | Default | Meaning |
|---|---|---|
| `GUARD_CAUTION_PCT` / `GUARD_DANGER_PCT` | 50 / 25 | Warn when this share of a loss allowance is left. |
| `GUARD_DISCORD_WEBHOOK` | empty | Post warnings to a Discord channel. Use a **private** channel: alerts include your balances. |
| `GUARD_TRADE_JOURNAL_DIR` | empty | Folder of the Perpetraders Trade Journal (the one with `journal.py`). Closed trades are copied in. |
| `GUARD_FLATTEN` | off | `on` enables the hard stop. Needs a **Read And Trade** key. |
| `GUARD_FLATTEN_AT_PCT` | 10 | Hard stop fires when this share of the daily allowance is left. Once per account per day. |

## Safety

- Your key stays in `.env` on your computer. The Guard only sends it to MyFundedPerps, never to the
  dashboard page, Discord or anyone else. Never paste your key in Discord or share your `.env`.
- With a Read Only key the Guard **cannot** trade. Only the optional hard stop places orders
  (reduce-only closes through the platform's close-all), and only when you turn it on.
- The hard stop closes at market: in a fast move fills can be worse than the trigger. Treat it as a
  seatbelt, not as your stop-loss.
- The dashboard listens on 127.0.0.1 only, so nobody else on your network can open it.
- Not financial advice. This tool doesn't pick trades and doesn't promise passes.

## For developers

Standard library only. `guard.py` (client, risk logic, journal, local server), `dashboard.html`,
`mock_mfp.py` (fake API that follows the published OpenAPI schemas), `test_guard.py`
(`python -m unittest test_guard`). The API is in beta; field names come from
https://docs.myfundedperpetuals.com/openapi.yaml.
