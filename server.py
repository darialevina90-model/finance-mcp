"""
Finance MCP server.

Lets Claude act as an investment analyst's assistant by exposing tools
over the Model Context Protocol (MCP).

Data source: SEC EDGAR XBRL "company facts" API. Free, no API key,
but the SEC requires a User-Agent header that says who is calling.
"""

import os
from datetime import date

import httpx
from mcp.server.mcpserver import MCPServer

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# The SEC asks every caller to identify themselves as "Name email".
# We read it from an environment variable so the email is not hard-coded
# into a public GitHub repo.
SEC_USER_AGENT = os.environ.get("SEC_USER_AGENT", "")

TICKER_MAP_URL = "https://www.sec.gov/files/company_tickers.json"
COMPANY_FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"

# Companies tag the same number with different XBRL names, and change
# names over time (e.g. revenue after the 2018 accounting standard change).
# For each metric we list candidate tags in priority order.
#   tags:     XBRL concept names to try
#   unit:     unit the SEC stores the value in
#   duration: True = flow over a year (income statement),
#             False = snapshot on a date (balance sheet)
METRICS = {
    "revenue": {
        "tags": [
            "Revenues",
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "SalesRevenueNet",
        ],
        "unit": "USD",
        "duration": True,
    },
    "net_income": {"tags": ["NetIncomeLoss"], "unit": "USD", "duration": True},
    "eps_diluted": {
        "tags": ["EarningsPerShareDiluted"],
        "unit": "USD/shares",
        "duration": True,
    },
    "diluted_shares": {
        "tags": ["WeightedAverageNumberOfDilutedSharesOutstanding"],
        "unit": "shares",
        "duration": True,
    },
    "cash": {
        "tags": ["CashAndCashEquivalentsAtCarryingValue"],
        "unit": "USD",
        "duration": False,
    },
    "total_debt": {
        "tags": ["LongTermDebt", "LongTermDebtNoncurrent"],
        "unit": "USD",
        "duration": False,
    },
}

# Create the MCP server. "finance" is the name Claude Desktop will show.
mcp = MCPServer("finance")

# Ticker -> company info, filled on first use so we download the list once.
_ticker_cache: dict[str, dict] = {}


# ---------------------------------------------------------------------------
# Helpers (plain Python, not exposed to Claude)
# ---------------------------------------------------------------------------

async def _get_json(client: httpx.AsyncClient, url: str) -> dict:
    """GET a URL and return the parsed JSON, raising on HTTP errors."""
    response = await client.get(url)
    response.raise_for_status()
    return response.json()


async def _lookup_cik(client: httpx.AsyncClient, ticker: str) -> tuple[str, str]:
    """Convert a ticker (NVDA) into the SEC's company ID (CIK) and name."""
    if not _ticker_cache:
        data = await _get_json(client, TICKER_MAP_URL)
        for row in data.values():
            _ticker_cache[row["ticker"].upper()] = row

    row = _ticker_cache.get(ticker.upper().replace(".", "-"))
    if row is None:
        raise ValueError(
            f"Unknown ticker '{ticker}'. Use a US-listed ticker, e.g. AAPL or NVDA."
        )
    # The API expects the CIK padded to 10 digits: 1045810 -> 0001045810
    return str(row["cik_str"]).zfill(10), row["title"]


def _annual_values(facts: dict, tags: list[str], unit: str, duration: bool) -> dict:
    """Extract {fiscal_year_end_date: value} for one metric from 10-K filings.

    A 10-K also repeats prior years' numbers, and later filings can restate
    them (e.g. after a stock split). For each year-end we keep the value from
    the most recently filed report.
    """
    result: dict[str, float] = {}
    for tag in tags:
        entries = facts.get(tag, {}).get("units", {}).get(unit, [])
        latest: dict[str, tuple[str, float]] = {}  # end date -> (filed, value)

        for e in entries:
            if e.get("form") not in ("10-K", "10-K/A"):
                continue
            if duration:
                # Keep only full-year periods, not quarters.
                if "start" not in e:
                    continue
                days = (date.fromisoformat(e["end"]) - date.fromisoformat(e["start"])).days
                if not 350 <= days <= 380:
                    continue
            elif "start" in e:
                continue

            previous = latest.get(e["end"])
            if previous is None or e["filed"] > previous[0]:
                latest[e["end"]] = (e["filed"], e["val"])

        # Earlier tags in the list win; later tags only fill missing years.
        for end, (_, value) in latest.items():
            result.setdefault(end, value)
    return result


def _latest_shares_outstanding(dei: dict) -> dict | None:
    """Most recent share count from the cover page of the latest 10-K or 10-Q."""
    entries = (
        dei.get("EntityCommonStockSharesOutstanding", {})
        .get("units", {})
        .get("shares", [])
    )
    if not entries:
        return None
    last_end = max(e["end"] for e in entries)
    same_date = [e for e in entries if e["end"] == last_end]
    last_filed = max(e["filed"] for e in same_date)
    # Some companies report several share classes separately; add them up.
    total = sum(e["val"] for e in same_date if e["filed"] == last_filed)
    return {"shares": total, "as_of": last_end}


# ---------------------------------------------------------------------------
# Tools (exposed to Claude)
# ---------------------------------------------------------------------------

@mcp.tool()
async def get_financials(ticker: str, years: int = 5) -> dict:
    """Get key annual financials for a US public company from its SEC 10-K filings.

    Returns, per fiscal year: revenue, net income, diluted EPS, diluted
    weighted share count, cash and cash equivalents, and total debt.
    Also returns the latest reported shares outstanding.
    Amounts are in USD; EPS is USD per share. Missing values are null.

    Args:
        ticker: US stock ticker, for example "NVDA".
        years: Number of most recent fiscal years to return (1 to 10, default 5).
    """
    if not SEC_USER_AGENT:
        raise RuntimeError(
            "SEC_USER_AGENT is not set. Set it to 'Your Name your@email.com'."
        )
    years = max(1, min(years, 10))

    headers = {"User-Agent": SEC_USER_AGENT}
    async with httpx.AsyncClient(headers=headers, timeout=20) as client:
        try:
            cik, company = await _lookup_cik(client, ticker)
            data = await _get_json(client, COMPANY_FACTS_URL.format(cik=cik))
        except httpx.HTTPStatusError as e:
            raise RuntimeError(
                f"SEC API returned HTTP {e.response.status_code}. "
                "403 or 429 usually means too many requests or a missing User-Agent."
            ) from e
        except httpx.RequestError as e:
            raise RuntimeError(f"Could not reach the SEC API: {e}") from e

    gaap = data.get("facts", {}).get("us-gaap", {})
    dei = data.get("facts", {}).get("dei", {})

    values = {
        name: _annual_values(gaap, spec["tags"], spec["unit"], spec["duration"])
        for name, spec in METRICS.items()
    }

    # Fiscal years are defined by the revenue (or net income) period ends.
    year_ends = sorted(values["revenue"] or values["net_income"], reverse=True)[:years]
    if not year_ends:
        raise ValueError(f"No annual 10-K data found for {ticker.upper()}.")

    annual = [
        {"fiscal_year_end": end, **{name: values[name].get(end) for name in METRICS}}
        for end in year_ends
    ]

    return {
        "ticker": ticker.upper(),
        "company": company,
        "cik": cik,
        "source": "SEC EDGAR XBRL company facts (10-K filings)",
        "annual": annual,
        "shares_outstanding_latest": _latest_shares_outstanding(dei),
        "notes": [
            "total_debt uses the LongTermDebt tag where available "
            "(may exclude short-term borrowings and leases).",
            "Values come from the most recent filing for each year, "
            "so they reflect restatements and stock splits.",
        ],
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # Default transport is stdio: Claude Desktop starts this script and
    # talks to it through standard input/output.
    mcp.run()
