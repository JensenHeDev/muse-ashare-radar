# Muse Huilan technical guide

[English home](../README.en.md) · [中文指南](technical-guide.zh.md) · [Configuration template](../config.example.json) · [Strategy parameters](../strategy_params.json)

This guide describes the current code and strategy parameters version `4.0.1`. For installation, start with the [offline demo](../README.en.md#start-the-offline-demo). Run commands from the project root with the Python environment active.

![The demo uses a separate in-memory path. Regular operation and reports use external data and local files](assets/architecture.svg)

## Choose a mode

| Command | Behavior |
| --- | --- |
| `python -m intraday_radar.server --demo` | [DemoEngine](../intraday_radar/demo.py) generates snapshots, history and stock details in memory. Requires no quotes, personal files, account or SQLite database |
| `python -m intraday_radar.server` | [RadarEngine](../intraday_radar/server.py) loads available configuration, strategy, paper account and recent reports, fetches data and records snapshots in SQLite |
| `python -m intraday_radar.server --replay` | Initializes the regular engine and loops through up to 240 recorded frames. It may fetch live data when frames are unavailable |
| `python fetch_ashare_radar.py` | Fetches market data for one report, previews or settles the paper account and uses any enabled sync and delivery channels |

Demo and replay are mutually exclusive. The default address is `127.0.0.1:8765`. If the port is busy, add `--port 8877` and open [localhost on port 8877](http://127.0.0.1:8877/). Use `--open-browser` to launch a browser. Only loopback hosts are accepted. Browser requests carrying an Origin must match the service origin. There is no user login. Keep the dashboard off shared networks and public reverse proxies.

## Configuration and language

Copy the template to `config.json` in the project root. Preserve any existing configuration. Use UTF-8 and standard JSON. This minimal configuration works for a market report with no personal positions.

```json
{
  "language": "zh",
  "trade_date": "",
  "output_dir": "output",
  "holdings": [],
  "webhook_url": "",
  "email": { "enabled": false },
  "holdings_sync": { "enabled": false },
  "eastmoney_watchlist": { "enabled": false, "db_path": "" }
}
```

Use a six-digit string for each holding's `code` to retain leading zeros. Optional fields include `name`, `cost`, `shares`, `stop_loss`, `buy_date` and an array of strings in `concepts`. Prices, costs and stops are CNY per share. Quantities are shares. This synthetic entry illustrates the format.

```json
{ "code": "609903", "name": "Example", "cost": 13.0, "shares": 400, "stop_loss": 12.2 }
```

- **Dashboard** — Open Settings and choose automatic, Simplified Chinese or English. Automatic mode uses the first Chinese or English preference in the browser list and falls back to English. The site saves `muse.radar.language` locally. If storage is blocked, changes last for the current page.
- **Reports** — `--lang zh` or `--lang en` takes precedence over `language`. Chinese is the default. English Markdown, HTML email and trading plans summarize the same structured data. Company names, themes, disclosures and some source text retain their original wording. Calculations and JSON fields stay the same.
- **Paper account** — Put the language option before the subcommand, as in `python paper_trader.py --lang en status`. Terminal output defaults to Chinese. Late-session email uses the command-line language first, then the configuration.
- **Speech** — Off by default and dependent on browser and system voice support. The first snapshot registers existing events silently. Subsequent focus alerts are deduplicated by ID and blocked signals are silent. Position alerts use the stock code and alert type. Refreshing data or changing languages does not replay recorded events.

## Trading dates and the paper ledger

The program uses **local machine time**. Set the host to China Standard Time (UTC+8) before scheduling market runs. These are example times. Installation does not create scheduled tasks.

| Beijing time | Command | Effect |
| --- | --- | --- |
| 09:35 or 14:30 | `python fetch_ashare_radar.py --only-trading-day --no-email --no-webhook --no-holdings-sync` | Saves a report and previews the paper account |
| 14:50 | `python paper_trader.py tail --only-trading-day --no-email` | Fetches prices and records late-session paper decisions with sell email suppressed |
| 17:15 | `python fetch_ashare_radar.py --only-trading-day --no-email --no-webhook --no-holdings-sync` | Settles the paper ledger and prepares pending orders. Some disclosures may still be missing |

A report for today uses intraday logic from 09:25 until just before 15:00, including lunch. Before 09:25, automatic selection normally picks the previous session. `--date YYYYMMDD` overrides `trade_date`. Dates other than today use post-close logic and may change the ledger. `--slot` only changes the label. `--only-trading-day` checks the day the command runs and may fall back to weekdays if the calendar fails. The dashboard separately uses weekday windows of 09:15–11:30 and 13:00–15:00, which can include exchange holidays.

Use `--config` to point the report command at another file. The default `output/` directory holds `muse_report_YYYYMMDD.md`, matching JSON and the settled `paper_account.json`. HTML is for email. Archive important reports before running again for the same date. A custom report `output_dir` leaves the dashboard and standalone paper commands on their default paths. Keep concurrent writers away from the same ledger.

The [paper engine](../paper_trader.py) starts with CNY 65,000 by default. `status` shows the ledger. `catchup` fetches historical prices and writes missing sessions. **`reset` overwrites the account.** Back up the ledger first. Its options include `--capital` for starting cash and `--seed-report` for candidates from a JSON report. Data quality, fee estimates and fill assumptions affect simulated trades.

## How signals are derived

The [collectors](../intraday_radar/collectors.py) and [report generator](../fetch_ashare_radar.py) use Tencent quotes and forward-adjusted daily bars, Sina activity rankings, Eastmoney limit-up pools and themes, and CNINFO disclosures. Some data comes through AKShare. Quote requests may include symbols you follow. Some sources use HTTP. Rate limits, suspensions and late disclosures can leave fields empty, stale or sourced from a fallback. Check the trading date and data mode first.

- The fast loop runs about every 5 seconds. Slower collections normally refresh about every 30 seconds. Request latency affects both. An advancing clock outside trading hours does not imply a new quote.
- Indices use points. `pct_chg` is a percentage, so `2.5` means 2.5%. Each `amount_yi` unit is CNY 100 million. `net_20s_w` and `net_3m_w` estimate signed turnover from quote changes in units of CNY 10,000. Projected turnover uses intraday cumulative weights and can differ from actual volume traded.
- The [intraday gate](../intraday_radar/analytics.py) evaluates defense first. A sentiment score below 30, more than 15 limit-down stocks, or a bear market failing the Shanghai Composite 10-day moving average check triggers `defend`. Otherwise `attack` requires sentiment above 65, a bullish or range-bound regime, a passing moving average check and a crash rate below 15%. All other cases use `pullback` and suppress breakout alerts.
- Dashboard alerts and paper orders are separate. The published settings are `paper_eastmoney.enabled=false` and `respect_regime_gate=true`. Displaying Eastmoney screen results does not enable paper orders from that source. Local policy still applies to imported reports and queued orders. The ETF panel supports monitoring. No orders go to a broker.

## Local API and storage

| Endpoint | Response or action |
| --- | --- |
| `GET /api/snapshot` | Current snapshot including `data_mode`, `timestamp`, `regime` and `signals` |
| `GET /api/history` | Sentiment across trading sessions |
| `GET /api/stock/{code}` | Details by six-digit symbol. Invalid or unknown codes return 404 |
| `POST /api/refresh` | Forces an update and broadcasts it. The response contains `ok`, `timestamp` and `snapshot` |
| `WS /ws` | Sends a snapshot on connection. Send the text `refresh` to request a new one |

The [storage layer](../intraday_radar/storage.py) records snapshots, theme trajectories and signals in `output/intraday_radar.db`. Regular mode can read earlier reports from `output/`. To check the demo, open the [snapshot](http://127.0.0.1:8765/api/snapshot) and look for `demo` in `data_mode`.

## Delivery and privacy

| Channel | Enabling it and what it does |
| --- | --- |
| SMTP | Set `email.enabled=true`. Prefer environment variables `MUSE_EMAIL_SENDER` and `MUSE_EMAIL_PASSWORD` for the sender and app password. Check `to_email`. Post-close runs send a separate trading plan. With `attach_files=true` the review email can include Markdown and raw JSON |
| Holdings sync | Enable IMAP separately with `holdings_sync.enabled=true`. `--no-holdings-sync` skips fetching mail but can reuse the last list in `holdings_sync_state.json` |
| Webhook | A nonempty `webhook_url` sends the date, Markdown and full payload, potentially including holdings. Use `--no-webhook` to skip it once |
| Local watchlist | Set `eastmoney_watchlist.enabled=true` and supply `db_path` to read `self_stock.db` in read-only mode. Symbols can be used in quote requests |

`--no-email` suppresses outgoing mail only. With email enabled, `python fetch_ashare_radar.py --send-latest --lang en` **sends real mail** without fetching quotes again. Switching languages on resend requires readable matching JSON. The body and Markdown attachment are rendered in memory. The original files remain unchanged. Check the recipient and logs to verify delivery.

Keep configuration, positions, accounts, sync state, emails and databases private. Review files and screenshots before sharing, especially when using custom output directories.

## Tests and troubleshooting

```sh
python -m pip install -r requirements-dev.txt
python -B -X utf8 -m unittest discover -s tests
node --test tests/locale.test.js
```

Node.js 22 works for the frontend tests without npm packages. If the dashboard is empty, check the URL, mode and snapshot, then inspect the server log. If paper totals disagree with a report, compare output directories and trading dates before considering a reset.

The [earlier UI specification](A股看盘台-V3邮件同款UI重构规格书-20261130.md), [v3.3 strategy notes](系统技术架构与v3.3策略总结.md) and [historical backtest](backtest_2026_report.md) are archived Chinese references. Historical results do not describe current behavior or predict future returns. The code is [MIT licensed](../LICENSE).
