"""
Finance MCP server.

Lets Claude act as an investment analyst's assistant by exposing tools
over the Model Context Protocol (MCP).

Data source: SEC EDGAR XBRL "company facts" API. Free, no API key,
but the SEC requires a User-Agent header that says who is calling.
"""

import asyncio
import os
from datetime import date, datetime, timezone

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

# Finnhub supplies the current share price. Free key, 60 calls per minute.
FINNHUB_API_KEY = os.environ.get("FINNHUB_API_KEY", "")
FINNHUB_QUOTE_URL = "https://finnhub.io/api/v1/quote"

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
    "cash_and_equivalents": {
        "tags": ["CashAndCashEquivalentsAtCarryingValue"],
        "unit": "USD",
        "duration": False,
    },
    # Many tech companies hold most liquidity in marketable securities,
    # so net debt must include these, not just cash.
    "short_term_investments": {
        "tags": [
            "MarketableSecuritiesCurrent",
            "ShortTermInvestments",
            "AvailableForSaleSecuritiesDebtSecuritiesCurrent",
        ],
        "unit": "USD",
        "duration": False,
    },
    # Debt pieces. Combined into total_debt by _total_debt() below.
    "lt_debt_total": {"tags": ["LongTermDebt"], "unit": "USD", "duration": False},
    "lt_debt_noncurrent": {
        "tags": ["LongTermDebtNoncurrent"],
        "unit": "USD",
        "duration": False,
    },
    "lt_debt_current": {
        "tags": ["LongTermDebtCurrent"],
        "unit": "USD",
        "duration": False,
    },
    "short_term_borrowings": {
        "tags": ["ShortTermBorrowings", "CommercialPaper"],
        "unit": "USD",
        "duration": False,
    },
}

# Create the MCP server. "finance" is the name Claude Desktop will show.
mcp = MCPServer("finance")

# Ticker -> company info, filled on first use so we download the list once.
_ticker_cache: dict[str, dict] = {}
# Stops parallel requests from downloading the ticker list several times.
_ticker_lock = asyncio.Lock()

# Fields shown in the side-by-side comparison table.
COMPARE_FIELDS = [
    "ticker", "company", "fiscal_year_end", "price", "market_cap",
    "enterprise_value", "net_debt", "revenue", "revenue_growth_yoy",
    "net_margin", "pe", "ev_to_revenue",
]


# ---------------------------------------------------------------------------
# Helpers (plain Python, not exposed to Claude)
# ---------------------------------------------------------------------------

async def _get_sec_json(client: httpx.AsyncClient, url: str) -> dict:
    """GET a SEC URL with the required User-Agent and return parsed JSON."""
    if not SEC_USER_AGENT:
        raise RuntimeError(
            "SEC_USER_AGENT is not set. Set it to 'Your Name your@email.com'."
        )
    try:
        response = await client.get(url, headers={"User-Agent": SEC_USER_AGENT})
        response.raise_for_status()
    except httpx.HTTPStatusError as e:
        raise RuntimeError(
            f"SEC API returned HTTP {e.response.status_code}. "
            "403 or 429 usually means too many requests or a missing User-Agent."
        ) from e
    except httpx.RequestError as e:
        raise RuntimeError(f"Could not reach the SEC API: {e}") from e
    return response.json()


async def _lookup_cik(client: httpx.AsyncClient, ticker: str) -> tuple[str, str]:
    """Convert a ticker (NVDA) into the SEC's company ID (CIK) and name."""
    async with _ticker_lock:
        if not _ticker_cache:
            data = await _get_sec_json(client, TICKER_MAP_URL)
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


def _total_debt(row: dict) -> float | None:
    """Total debt = long-term debt (incl. current portion) + short-term borrowings.

    Companies report debt with different tags, so we use whichever exists:
    LongTermDebt already includes the current portion; otherwise we add
    the non-current and current pieces together.
    """
    if row["lt_debt_total"] is not None:
        debt = row["lt_debt_total"]
    elif row["lt_debt_noncurrent"] is not None or row["lt_debt_current"] is not None:
        debt = (row["lt_debt_noncurrent"] or 0) + (row["lt_debt_current"] or 0)
    else:
        debt = None
    if row["short_term_borrowings"]:
        debt = (debt or 0) + row["short_term_borrowings"]
    return debt


async def _fetch_financials(client: httpx.AsyncClient, ticker: str, years: int) -> dict:
    """Download and clean annual financials. Shared by all tools."""
    years = max(1, min(years, 10))
    cik, company = await _lookup_cik(client, ticker)
    data = await _get_sec_json(client, COMPANY_FACTS_URL.format(cik=cik))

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

    annual = []
    for end in year_ends:
        raw = {name: values[name].get(end) for name in METRICS}
        annual.append({
            "fiscal_year_end": end,
            "revenue": raw["revenue"],
            "net_income": raw["net_income"],
            "eps_diluted": raw["eps_diluted"],
            "diluted_shares": raw["diluted_shares"],
            "cash_and_equivalents": raw["cash_and_equivalents"],
            "short_term_investments": raw["short_term_investments"],
            "total_debt": _total_debt(raw),
        })

    return {
        "ticker": ticker.upper(),
        "company": company,
        "cik": cik,
        "source": "SEC EDGAR XBRL company facts (10-K filings)",
        "annual": annual,
        "shares_outstanding_latest": _latest_shares_outstanding(dei),
        "notes": [
            "total_debt = long-term debt (incl. current portion) + short-term "
            "borrowings; excludes lease liabilities.",
            "Values come from the most recent filing for each year, "
            "so they reflect restatements and stock splits.",
        ],
    }


async def _get_price(client: httpx.AsyncClient, ticker: str) -> dict:
    """Current share price from Finnhub (may be delayed on the free tier)."""
    if not FINNHUB_API_KEY:
        raise RuntimeError("FINNHUB_API_KEY is not set. Get a free key at finnhub.io.")
    try:
        response = await client.get(
            FINNHUB_QUOTE_URL,
            params={"symbol": ticker.upper()},
            headers={"X-Finnhub-Token": FINNHUB_API_KEY},  # key in header, not URL
        )
        if response.status_code == 429:
            raise RuntimeError(
                "Finnhub rate limit hit (60 calls/minute on the free tier). "
                "Wait a minute and retry."
            )
        response.raise_for_status()
    except httpx.HTTPStatusError as e:
        raise RuntimeError(f"Finnhub returned HTTP {e.response.status_code}.") from e
    except httpx.RequestError as e:
        raise RuntimeError(f"Could not reach Finnhub: {e}") from e

    quote = response.json()
    price = quote.get("c")  # "c" = current price; 0 means unknown symbol
    if not price:
        raise ValueError(f"No price found for '{ticker}' on Finnhub.")
    as_of = None
    if quote.get("t"):
        as_of = datetime.fromtimestamp(quote["t"], tz=timezone.utc).isoformat()
    return {"price": price, "as_of": as_of}


def _ratio(numerator: float | None, denominator: float | None) -> float | None:
    """Safe division: None if inputs are missing or the denominator is zero."""
    if numerator is None or not denominator:
        return None
    return round(numerator / denominator, 2)


async def _calc_multiples(client: httpx.AsyncClient, ticker: str) -> dict:
    """Valuation multiples from latest fiscal year financials + current price."""
    fin = await _fetch_financials(client, ticker, years=2)
    quote = await _get_price(client, ticker)

    latest = fin["annual"][0]
    prior = fin["annual"][1] if len(fin["annual"]) > 1 else None
    notes = []

    # Market cap uses the latest reported share count (cover page of the
    # newest 10-K/10-Q); falls back to diluted weighted shares.
    shares_info = fin["shares_outstanding_latest"]
    shares = shares_info["shares"] if shares_info else latest["diluted_shares"]
    price = quote["price"]
    market_cap = price * shares

    debt = latest["total_debt"]
    if debt is None:
        debt = 0
        notes.append("No debt tags found in the 10-K; debt assumed to be 0.")
    cash = (latest["cash_and_equivalents"] or 0) + (latest["short_term_investments"] or 0)
    net_debt = debt - cash  # negative = net cash position
    if latest["short_term_investments"] is None:
        # Some companies tag marketable securities with a company-specific
        # (custom) XBRL tag, which the SEC company facts API does not include.
        notes.append(
            f"{fin['ticker']}: no short-term investments found in standard SEC tags "
            "(the company may use a custom tag). Cash may be understated and "
            "net debt overstated; check the balance sheet."
        )
    enterprise_value = market_cap + net_debt

    eps = latest["eps_diluted"]
    pe = _ratio(price, eps) if eps and eps > 0 else None
    if eps is not None and eps <= 0:
        notes.append("P/E not meaningful: EPS is zero or negative.")

    revenue_growth = None
    if prior and prior["revenue"]:
        revenue_growth = round(latest["revenue"] / prior["revenue"] - 1, 4)

    notes.append(
        "Multiples use the latest full fiscal year, not trailing twelve months. "
        "Balance sheet items are as of fiscal year end."
    )

    return {
        "ticker": fin["ticker"],
        "company": fin["company"],
        "price": price,
        "price_as_of": quote["as_of"],
        "fiscal_year_end": latest["fiscal_year_end"],
        "shares_outstanding": shares,
        "market_cap": round(market_cap),
        "total_debt": debt,
        "cash_and_short_term_investments": cash,
        "net_debt": net_debt,
        "enterprise_value": round(enterprise_value),
        "revenue": latest["revenue"],
        "revenue_growth_yoy": revenue_growth,
        "net_margin": _ratio(latest["net_income"], latest["revenue"]),
        "eps_diluted": eps,
        "pe": pe,
        "ev_to_revenue": _ratio(enterprise_value, latest["revenue"]),
        "sources": "SEC EDGAR (financials), Finnhub (price)",
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# Tools (exposed to Claude)
# ---------------------------------------------------------------------------

@mcp.tool()
async def get_financials(ticker: str, years: int = 5) -> dict:
    """Get key annual financials for a US public company from its SEC 10-K filings.

    Returns, per fiscal year: revenue, net income, diluted EPS, diluted
    weighted share count, cash and equivalents, short-term investments and
    total debt. Also returns the latest reported shares outstanding.
    Amounts are in USD; EPS is USD per share. Missing values are null.

    Args:
        ticker: US stock ticker, for example "NVDA".
        years: Number of most recent fiscal years to return (1 to 10, default 5).
    """
    async with httpx.AsyncClient(timeout=20) as client:
        return await _fetch_financials(client, ticker, years)


@mcp.tool()
async def calc_multiples(ticker: str) -> dict:
    """Calculate current valuation multiples for a US public company.

    Combines the latest 10-K financials (SEC EDGAR) with the current share
    price (Finnhub). Returns price, market cap, total debt, cash and
    short-term investments, net debt (negative = net cash), enterprise value,
    P/E, EV/Revenue, revenue growth and net margin.
    Multiples are based on the latest full fiscal year. Amounts in USD.

    Args:
        ticker: US stock ticker, for example "NVDA".
    """
    async with httpx.AsyncClient(timeout=20) as client:
        return await _calc_multiples(client, ticker)


@mcp.tool()
async def compare_companies(tickers: list[str]) -> dict:
    """Compare valuation multiples side by side for 2 to 4 US public companies.

    For each company returns price, market cap, enterprise value, net debt
    (negative = net cash), revenue, revenue growth, net margin, P/E and
    EV/Revenue, based on the latest full fiscal year (SEC EDGAR) and the
    current share price (Finnhub). Companies that fail (e.g. unknown ticker)
    are listed under "errors" and the rest are still returned.
    Note: fiscal year ends can differ between companies.

    Args:
        tickers: 2 to 4 US stock tickers, for example ["NVDA", "AMD", "INTC"].
    """
    # Clean input: trim, uppercase, drop blanks and duplicates, keep order.
    cleaned = list(dict.fromkeys(t.strip().upper() for t in tickers if t.strip()))
    if not 2 <= len(cleaned) <= 4:
        raise ValueError("Provide between 2 and 4 different tickers.")

    # Fetch all companies in parallel instead of one after another.
    async with httpx.AsyncClient(timeout=30) as client:
        results = await asyncio.gather(
            *(_calc_multiples(client, t) for t in cleaned),
            return_exceptions=True,  # one bad ticker must not sink the rest
        )

    companies, errors, notes = [], [], set()
    for ticker, result in zip(cleaned, results):
        if isinstance(result, Exception):
            errors.append({"ticker": ticker, "error": str(result)})
        else:
            companies.append({field: result[field] for field in COMPARE_FIELDS})
            notes.update(result["notes"])

    if not companies:
        raise RuntimeError(f"No company could be processed: {errors}")

    return {
        "companies": companies,
        "errors": errors,
        "sources": "SEC EDGAR (financials), Finnhub (price)",
        "notes": sorted(notes),
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # Default transport is stdio: Claude Desktop starts this script and
    # talks to it through standard input/output.
    mcp.run()
