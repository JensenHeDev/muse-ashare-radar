# Muse Huilan · China A-share radar and paper trading

[简体中文](README.md) · **English** · [Technical guide](docs/technical-guide.en.md) · [MIT](LICENSE)

![Muse Huilan, an intraday radar and daily review for China A-shares](docs/assets/cover.svg)

When a theme starts to rally, how many stocks are moving with it? Select a bubble in Overview to follow the theme into Flow. Inspect individual signals, check which ones the market regime blocked, then compare the day's report with the paper account after the close.

The dashboard runs on your computer. **The offline demo uses synthetic data** and needs no account, market feed or personal configuration.

## Start the offline demo

From the project root, use Python 3.10 or later. Python 3.12 is recommended. Installing packages for the first time normally requires an internet connection.

```sh
python -m venv .venv
```

Activate the environment with `.\.venv\Scripts\Activate.ps1` in PowerShell or `source .venv/bin/activate` on macOS and Linux. Then run the following commands.

```sh
python -m pip install -r requirements.txt
python -m intraday_radar.server --demo --open-browser
```

Open [127.0.0.1:8765](http://127.0.0.1:8765/) and check the mode indicator for Demo. Press `Ctrl+C` to stop. On Windows, `.\run_intraday_radar.bat --demo` also works. Double-clicking the script starts the regular service.

## Follow a theme

1. In **Overview**, compare sentiment, market breadth and turnover. Select a theme bubble in the quadrant chart.
2. In **Flow**, inspect the filtered list and open a stock. If a breakout alert is blocked, check the market mode and its explanation at the top.
3. In **History**, compare sentiment across sessions. In **Risk**, inspect sample positions, their distance to stop levels and the ETF panel.

![English demo overview with sentiment, turnover and theme quadrants](docs/assets/overview-en.png)

![Chinese demo Flow view with themes, stocks and signals](docs/assets/flow-zh.png)

Both screenshots show the offline demo. In Settings, follow the browser language or choose Simplified Chinese or English. Changes take effect immediately. Reports have their own language setting.

## Work with local data

| Task | Command from the project root | Data and side effects |
| --- | --- | --- |
| Regular dashboard | `python -m intraday_radar.server` | Can fetch quotes, read local files and record snapshots |
| Replay | `python -m intraday_radar.server --replay` | Reads recordings and may fetch quotes if frames are unavailable |
| English report | `python fetch_ashare_radar.py --lang en --no-email --no-webhook --no-holdings-sync` | Requires a configuration file and market data. Can settle the paper account after close |
| Paper account | `python paper_trader.py --lang en status` | Reads local paper positions and pending orders |

Before your first report, copy [config.example.json](config.example.json) to `config.json`. If you already have a configuration, merge new fields into it. Chinese is the default report language. Email, inbox syncing and the local Eastmoney watchlist are off by default. A blank webhook URL disables delivery.

Reports go to `output/` by default. A new run for the same trading date replaces that day's Markdown and JSON. **Use `--demo` for an offline session.** Disabling notifications only disables the channels you selected.

## Data, risk and development

![Data paths for the isolated demo, regular dashboard, reports and local ledger](docs/assets/architecture.svg)

- The [technical guide](docs/technical-guide.en.md) covers data providers, time and price units, market gates, APIs, delivery and tests. [中文技术指南](docs/technical-guide.zh.md)
- The [strategy parameters](strategy_params.json) carry version `4.0.1`. Paper orders from Eastmoney signals are disabled by default and the market gate is respected.
- Keep configuration, accounts, databases, reports and personal screenshots private. The MIT license covers the code. Each provider's terms apply to its data.

For research and education only. Quotes can be delayed or missing, and simulated fills can differ from real trades. The project does not submit orders to a broker. Signals and backtests do not constitute investment advice or promise returns.
