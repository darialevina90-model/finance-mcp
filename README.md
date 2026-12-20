# Finance MCP server

An MCP server that turns Claude into an investment analyst's assistant. Claude can pull a US company's financials from SEC filings, calculate valuation multiples using a current share price, and compare up to four companies side by side.

![Claude Desktop calling the finance tools](docs/demo.png)

## What it does

| Tool | Input | Returns |
|---|---|---|
| `get_financials` | ticker, years (1 to 10) | Annual revenue, net income, diluted EPS, share count, cash, short-term investments and total debt from 10-K filings |
| `calc_multiples` | ticker | Price, market cap, net debt, enterprise value, P/E, EV/Revenue, revenue growth, net margin |
| `compare_companies` | 2 to 4 tickers | The same metrics side by side. One bad ticker does not break the rest |

Example prompt in Claude Desktop:

> Using only the finance tools, compare NVDA, AMD and INTC and draft a one-page investment memo.

## How it works

```mermaid
flowchart LR
    U[User] --> CD[Claude Desktop]
    CD <-->|MCP over stdio| S[server.py]
    S -->|HTTPS| SEC[SEC EDGAR XBRL API]
    S -->|HTTPS| FH[Finnhub quote API]
```

Claude Desktop launches `server.py` as a local process and talks to it over stdio. On connect it asks the server which tools exist. The server answers with each tool's name, description and input schema, generated from the Python function signature and docstring. The model decides when to call a tool, the code runs locally, and only the result goes back to the model.

## Why MCP and not a plain REST API

- A REST API is built for developers, who read the docs and write code against it. An MCP server describes itself to the model, so the model can decide on its own when and how to use each tool.
- One server works in any MCP client: Claude Desktop, Claude Code, Cursor, VS Code.
- API keys stay in the server's environment and never appear in prompts.
- REST is still underneath: the server itself calls the SEC and Finnhub REST APIs.

## Data decisions

SEC XBRL data is messy. How the server handles it:

- **Tag variation.** Companies report the same line under different tags (NVIDIA uses `Revenues`, AMD uses `RevenueFromContractWithCustomerExcludingAssessedTax`). Each metric has a priority list of tags, filled year by year.
- **Restatements and stock splits.** A 10-K repeats prior years. For each fiscal year the server keeps the value from the most recent filing, so EPS is split-adjusted.
- **Annual periods only.** Only full-year periods (350 to 380 days) from 10-K and 10-K/A filings are used.
- **Net debt.** Cash includes short-term investments and marketable securities. Debt is long-term debt including the current portion, plus short-term borrowings. Leases are excluded.
- **Custom tags.** Some companies use company-specific XBRL tags, which the SEC company facts API does not include. NVIDIA reports about $52bn of marketable securities this way. When no standard short-term investments tag is found, the tool returns a warning so the model caveats its answer instead of presenting false precision.

## Setup (macOS)

Requirements: [uv](https://docs.astral.sh/uv/), [Claude Desktop](https://claude.ai/download), a free [Finnhub](https://finnhub.io) API key. Node.js only if you want the MCP Inspector.

1. **Clone and install**
   ```bash
   git clone https://github.com/darialevina90-model/finance-mcp.git
   cd finance-mcp
   uv sync
   ```
2. **Set credentials.** The SEC requires a User-Agent with your name and email.
   ```bash
   export SEC_USER_AGENT="Your Name you@example.com"
   export FINNHUB_API_KEY="your_key"
   ```
3. **Test with the MCP Inspector** (optional)
   ```bash
   npx @modelcontextprotocol/inspector -e SEC_USER_AGENT="$SEC_USER_AGENT" -e FINNHUB_API_KEY="$FINNHUB_API_KEY" uv run server.py
   ```
4. **Add the server to Claude Desktop.** Copy the `finance` entry from [`claude_desktop_config.example.json`](claude_desktop_config.example.json) into `~/Library/Application Support/Claude/claude_desktop_config.json`. Use absolute paths; `which uv` prints the uv path.
5. **Restart Claude Desktop** (Cmd+Q, then reopen). `finance` appears under Connectors with three tools.

## Limitations

- Multiples use the latest full fiscal year, not trailing twelve months, so fast-growing companies look expensive on P/E.
- Fiscal year ends differ between companies (NVIDIA's ends in January).
- Finnhub's free tier allows 60 calls per minute, and quotes may be delayed.
- US companies that file with the SEC only.

## Roadmap

- Trailing-twelve-month figures from 10-Q filings
- EBITDA and EV/EBITDA
- Remote deployment (Streamable HTTP on AWS) so the server works in claude.ai and on mobile

## Built with

Python 3.12, the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) (`MCPServer`, formerly FastMCP), httpx and uv. Built with Claude.

Daria Levina, CFA

## License

MIT. See [LICENSE](LICENSE).
