# Spread opportunities card

What the **Spread opportunities** card on the Credit Spreads tab does, how it
finds and ranks trades, what every number means, and how to use it day to day.

It is guidance only. Nothing on the card places a trade.

Source: rules and scoring in `wheel/spreadscanner.py`, the background scan in
`wheel/spreadscanservice.py`, the company list in `wheel/spreaduniverse.py`, the
track record in `wheel/spreadjournal.py`. Spread math (credit, max loss,
breakeven, delta, chance of profit) comes from `wheel/creditspreads.py`. The
page (`wheel/static/spreadscanner.js`) only displays what the server sends.

---

## In one minute

- The card searches **the whole market** for **bull put** and **bear call**
  credit spreads, not just the tickers you already trade.
- Every spread is first run through **hard filters** (your minimums). Anything
  that fails is rejected, with the reason counted.
- Survivors get a **score from 0 to 100** built from seven categories, minus
  **penalties** (earnings, thin markets, what you already hold).
- The score becomes a **rating**: Excellent, Very Good, Good or Watch. Some
  problems **cap** the rating no matter how high the score is.
- The best spreads are listed, limited per ticker and per sector so one theme
  can't fill the list.
- Click a row to see the full analysis: chart, odds, exit plan, quotes, and
  exactly how the score was built.

The score is a **ranking by fixed rules**. It has not been shown to predict
results.

---

## What's on the card

The card has three levels: the opportunities overview, the settings (closed
until you open them), and each trade's full analysis (opened by clicking its
row). Diagnostics sit below the list, each in its own closed section.

Top to bottom:

| Part | What it's for |
|---|---|
| **Run scan now** | Downloads fresh market data for the whole universe (takes a while). |
| **Refresh top opportunities** | Re-downloads only the option chains behind the best candidates. Fast. |
| **Status line** | Progress while a scan runs, and notices: errors, old quotes, settings that need a new scan, data that couldn't load. |
| **Summary strip** | Last scan, how many spreads qualified, how many listed trades need attention, the listed trades' quote freshness, and your open spread risk vs your total limit. |
| **Filters and settings** | Every rule the scanner uses, in four groups (below). Shows how many settings you've changed. |
| **Top list** | The ranked opportunities: one row per trade, with a short note under each (why it qualifies, why its rating, what to check first). |
| **Behind the results** | Seven closed sections: Also considered, Why trades were rejected, Your risk exposure, Market and sector conditions, Scanner track record, How scoring works, Ticker universe and scan coverage. |
| **Your tracked underlyings** | The older per-ticker check: every spread on the tickers in *Strategy settings*, tested against those rules. |
| **Check a spread** | Test any strikes you pick against your Strategy settings. |

---

## How a scan works

A scan runs in five stages, in the background. The page polls every 1.5
seconds while it runs and shows a progress bar.

### 1. Universe: which tickers to look at

- S&P 500, Nasdaq-100, and the largest 1,000 US companies by market cap
  (a stand-in for the Russell 1000). The list is cached for 7 days.
- Plus your ETF list (default: SPY, QQQ, IWM, IVV, DIA and the 11 SPDR
  sector funds XLK, XLF, XLV, XLE, XLI, XLY, XLP, XLU, XLB, XLRE, XLC).
- Leveraged, inverse, closed-end and mutual funds are excluded.

### 2. Stock screen: no option data yet

One batched quote call per ~150 tickers gets price, average volume, market cap
and the next earnings date. A ticker is dropped if:

| Rule | Default | Applies to ETFs? |
|---|---|---|
| No current price | | Yes |
| Price below | $20 | Yes |
| Average volume below | 1M shares a day | Yes |
| Price above | $500 | No |
| Market cap below | $1B | No |
| Earnings before the earliest expiration (only when the earnings rule is "Reject") | | No |

Of the stocks that pass, only the **60 most actively traded by dollar volume**
(price x average volume) go forward, because thin stocks rarely have options
that fill well. Stocks reporting earnings inside the preferred DTE window are
moved to the back of that queue. All ETFs that pass go forward.

### 3. Option chains

- For each ticker it picks up to **3 expirations between 7 and 60 DTE**,
  preferring dates inside the **30-45 DTE** window, then dates nearest its
  middle (37.5).
- It downloads those chains plus about 300 sessions of daily price history.
- It also loads SPY, QQQ, VIX and the sector ETFs to judge market conditions.
- Downloads are paced to about 10 requests a second and retried with growing
  waits; a chain that fails is left out and reported, never replaced by an
  older copy.

### 4. Build and rank spreads

For every chain, it builds every spread that has a real market:

- **Short leg** out of the money (bull put: strike below price; bear call:
  strike above price), with a model delta between **0.03 and 0.40**. This wide
  range is deliberate: your delta filter can then move without a new download.
- **Widths** tried: $1, $2, $2.50, $5, $10, $15, $20, $25, $50, kept only if
  that strike exists and the width is between **0.2% and 10% of the price**.
  Narrower is all commission; wider stops being a small defined-risk trade.
- Both legs need a two-sided quote. **Last-trade prices are never used.**
- The credit must be above $0 and below the width (otherwise the quotes are bad).
- Spreads are built whatever their credit / width. That filter (like every
  other filter) applies when you view the list.

Filters and scores are applied **when you view the list**, not during the
download. That's why changing a filter updates the list instantly.

### 5. Verify

After ranking, it re-downloads the chains behind the top **2 x (number shown)**
candidates and ranks again. A chain that can't be re-downloaded **loses its
spreads**, so a top trade never rests on prices the recheck couldn't confirm.
The status line says how many chains were rechecked and how many top trades
changed.

### Limits on scanning

- One scan at a time for the whole app.
- A full scan can't start within **2 minutes** of the last one; a refresh can't
  start within **15 seconds** of the last refresh.
- The first time you open the tab with no results, a full scan starts
  automatically. After that, only your clicks start one.
- Results live in memory. Restarting the server clears them.
- A scan failure only shows on the card's own status line. The last good result
  stays visible and nothing else in the dashboard is affected.

---

## The numbers on each row

All figures are **per spread** (one contract of each leg, 100 shares).

| Column | Meaning | Formula |
|---|---|---|
| **Rank** | Position in the list and the rating badge. Press T for why it has that rating. | |
| **Ticker** | With its sector, or "ETF". | |
| **Type** | Blue ▲ Bull put (you want the price to stay up) or orange ▼ Bear call (you want it to stay down). | |
| **Strikes** | Short / long strike, and the width between them. | Width = \|short - long\| |
| **Expires** | Expiration date and days to expiration; "outside preferred" when it falls outside your preferred DTE range. | |
| **Credit** | What you can count on collecting: sell the short at its bid, buy the long at its ask. Small print: credit as % of the width. Press T for the midpoint credit, an **estimate** of a better fill. | Credit = short bid - long ask; Credit / width = credit / width x 100 |
| **Chance of profit (est.)** | Model chance the stock finishes past your **breakeven** at expiration. | Black-Scholes, from the short leg's implied volatility |
| **Return on risk** | What you earn on the money at risk. | RoR = credit / (width - credit) |
| **Max profit** (green) | The premium you keep if both legs expire worthless, per spread, before fees. | credit x 100 |
| **Max loss** (red) | Worst case at expiration, per spread, before fees. | (width - credit) x 100 |
| **Status** | Quote freshness in words (Delayed / Cached / Old / Unavailable quote), then what it means: "Quotes current", "N warnings", "Refresh first" or "Not actionable". | |

Price, midpoint credit, annualized return, short delta and the score are in
the row's detail panel. Max profit is always green and max loss always red,
wherever they appear.

### The note under each row

- **Qualifies**: the trade's strengths, from its score.
- **Rating** (only when a cap lowered it): the score, the rating the score
  alone would earn, and the cap that held it lower.
- **Check first** (only when there's a warning): the first warning, and how
  many more are in the details. **Red** means a risk to the trade (earnings
  inside it, a risk limit, a ticker you already hold, a correlated position,
  several listed trades in one sector). **Amber** means missing data (no
  earnings date on file, open interest not reported). Risks are listed first,
  so the line always shows the worst one. Warnings are earnings, an unknown earnings
  date, risk limits, a ticker you already hold, a correlated open position,
  missing open interest, or several listed trades in one sector.

### Credit / width vs return on risk

They use the same credit but a different base, so they're separate filters:

| Credit on a $5 spread | Credit / width | Return on risk |
|---|---|---|
| $0.75 | 15% | 17.6% |
| $1.00 | 20% | 25% |
| $1.50 | 30% | 42.9% |

Every metric uses the conservative credit (bid/ask), never the midpoint.

### Breakeven

- Bull put: short strike - credit. The stock must close **above** it.
- Bear call: short strike + credit. The stock must close **below** it.

### About the chance of profit

- It comes from the short leg's **implied volatility**, so it reflects what the
  market is pricing, not a forecast.
- Yahoo's implied volatility can come from a different moment than its bid and
  ask (especially outside market hours). So the scanner checks it: the IV must
  be between 3% and 300%, **and** plugging it back into Black-Scholes must
  reproduce the quoted midpoint within 35% (or $0.10 for cheap options).
- If that check fails, the chance of profit is **unavailable** and the spread
  is rejected ("No reliable chance-of-profit estimate"). It is never guessed.

---

## Filters and settings

Open **Filters and settings**. Changes are saved and applied right away. A
value that's out of range is ignored, the default is used, and a notice tells
you so. **Reset to defaults** clears everything you changed.

Settings come in four groups, each in its own section with a tag saying what
kind of rule it holds. A setting tagged **New scan** changes what gets
downloaded, so it applies on the next scan; every other setting updates the
list immediately.

| Kind | What it does |
|---|---|
| **Hard filter** | A spread that fails one is rejected and counted under *Why trades were rejected*. |
| **Ranking** | Orders the spreads that qualify. Never rejects one. |
| **Risk limit** | Going over adds a warning and lowers the score. Never hides a trade. |
| **Rating cap** (not a setting) | Holds the rating at Good or Watch for a problem the score could hide. Never changes the trade's numbers. |

### Trade selection (hard filters: fail one and the spread is rejected)

The most often changed come first; the rest sit under "Less often changed".

| Setting | Default | Notes |
|---|---|---|
| Spread type | Both | Bull put, bear call, or both. |
| Stocks or ETFs | Both | |
| Min chance of profit | 70% | |
| Min return on risk | 20% | |
| Min credit / width | 25% | Credit / width x 100. Set 0 to turn it off. |
| Short delta range | 15 to 25 | In delta points (15 = 0.15). |
| DTE range | 7 to 60 | Needs a new scan. |
| Min annualized return | 50% | |
| Min credit | $0.20 | |
| Max width | $20 | |
| Min liquidity | 30 (of 100) | See the liquidity score below. |
| Min open interest per leg | 50 | A leg with no open interest reported fails. |
| Min score | 45 | Below this the trade is rejected. |
| Earnings before expiration | Allow, but lower the score | Or "Reject the trade". |

### Ranking and presentation (never reject)

| Setting | Default | Notes |
|---|---|---|
| Opportunities shown | 10 | |
| Most per ticker | 1 | |
| Most per sector | 3 | |
| Preferred DTE | 30 to 45 | Within a rating, trades inside this range are listed first; the reordering applies right away. Also decides which expirations get downloaded first, which needs a new scan. Never rejects a trade. |

### Account risk limits (% of account value, measured by max loss)

Going over a limit **warns you and lowers the score**. It never hides the trade.

| Setting | Default |
|---|---|
| Max per trade | 2% |
| Max all spreads | 20% |
| Max per ticker | 5% |
| Max per sector | 10% |

Account value is the total value from your latest **Positions export** (in the
Combined view, the sum across accounts). Without one, limits and suggested
contracts are unavailable.

### Scan universe (needs a new scan)

Stock price range ($20-$500), min market cap ($1B), min average volume (1M),
stocks to scan (60), expirations per ticker (3), and your ETF list. If you
change one of these, the card tells you the results still use the old settings
until you run a new scan.

---

## How the score works

### The seven categories (100 points total)

Each category earns its weight x a 0-1 credit. **Missing data earns nothing**,
so a gap can never lift a trade.

| Category | Weight | How it's judged |
|---|---|---|
| **Chance of profit** | 25 | S-curve centered on 72%: about half credit at 72%, nearly full by 85%. |
| **Return on risk** | 20 | S-curve centered on 18%: small returns earn little however likely they are. |
| **Annualized return** | 15 | S-curve centered on 170%, so different DTEs compare fairly. |
| **Liquidity and fills** | 15 | The liquidity score (below). |
| **Support or resistance** | 10 | Short strike vs the nearest real price zone (60%), price vs its 20/50/200-day averages (40%). |
| **Volatility and premium** | 10 | Implied vs 30-day realized volatility. Full credit at 1.1x-1.6x; less above and below. Halved if earnings fall inside the trade or IV is 100%+. |
| **Market and sector** | 5 | SPY trend, QQQ trend, VIX, and the stock's sector trend, each judged for this spread's direction. |

**Liquidity score (0-100):**

- 50%: cost of crossing both bid/ask spreads compared to the midpoint credit
  (cheaper is better; half credit when the cost is half the credit).
- 35%: open interest on the thinner leg (full credit at about 1,000).
- 15%: today's volume on the thinner leg (full credit at about 300).

**Support or resistance detail:**

- Bull put looks at the nearest **support** below the price; bear call at the
  nearest **resistance** above it. Weak zones (strength under 25) are ignored.
- Short strike beyond the zone (below support / above resistance): full credit.
  Inside the zone: half. On the wrong side of the zone, so it doesn't protect
  the trade: 20%. No zone found: none.
- Averages: price above an average helps a bull put; below helps a bear call
  (20-day 20%, 50-day 40%, 200-day 40%).

**Market and sector detail** (each of the four parts is worth a quarter):

- SPY and QQQ above their 50-day average help a bull put; below helps a bear call.
- VIX for a bull put: full when under 20 and not rising, half when under 30.
  For a bear call: full when 20+ or rising, otherwise half.
- The sector's SPDR fund vs its 50-day average, same direction rule.

### Penalties (subtracted from the total)

| Penalty | Points |
|---|---|
| Earnings before expiration | 15 |
| Poor liquidity (under 50) | Up to 15, scaled by how far under |
| Already holding this ticker | 5 |
| Over a risk limit (per trade, ticker, sector or total) | 5 each |
| Earnings date unknown (stocks) | 3 |
| Not profitable (trailing EPS of $0 or less) | 3 |
| Moves with an open position (60-day return correlation 0.80+) | 3 |

### Ratings

| Rating | Score |
|---|---|
| Excellent | 80+ |
| Very Good | 70-79 |
| Good | 60-69 |
| Watch | Min score (45) to 59 |
| Rejected | Below min score |

### Rating caps (a trade can't rise above these, however high it scores)

**Held at Watch** when:

- the quotes are old or have no time (usually the market is closed),
- earnings fall inside the trade, or
- there's no reliable expected value.

**Held at Good** when:

- expected value is worse than -8% of max loss,
- chance of profit is under 70%,
- return on risk is under 12%, or
- liquidity is under 50.

The reason for each cap appears under *Risks and warnings* in the row's detail.

### How the list is built

1. Reject anything failing a hard filter or the min liquidity.
2. Score the rest; reject anything under the min score.
3. For each short strike, keep **one** width: the best score, or any width
   within 2 points of it with the same rating, whichever **risks the least
   money**. (Wider spreads get a slight scoring boost from cheaper bid/ask
   costs relative to their credit without being better trades.)
4. Sort by **rating first**, then by whether the expiration is inside the
   **preferred DTE** range (inside first), then by score. A trade held at a
   lower rating never sits above a better-rated one, whatever its score or
   DTE. Ties go to higher expected value, then higher return on risk.
5. Fill the list in order, skipping a trade if its ticker or sector already
   hit its limit. Skipped trades go to **Also considered** (one row per ticker
   and spread type).

If several listed trades share a sector, each gets a warning that taking them
all concentrates your risk.

---

## The row's detail panel

Click (or press Enter on) a row to open it.

| Section | What it shows |
|---|---|
| **Summary** | A one-paragraph read of the trade's strengths and weaknesses, and why it has its rating. |
| **Price chart** | Last 120 sessions of closes, with dashed lines at the short and long strikes and the relevant support/resistance zone shaded. |
| **Trade** | Price and distance to the short strike, breakeven, both credits, credit / width, max profit/loss, return on risk, annualized return, short delta, fees, and **suggested contracts**. |
| **Account risk impact** | One contract against each risk limit (per trade, ticker, sector, all spreads): what's open now, with this trade, and the limit. |
| **Odds and value** | Model chance of profit, a rough cross-check (1 - delta), chance of touching the short strike, and expected value. |
| **Technicals** | A plain-English read plus up to three support and resistance zones with strength and touch counts, and the 20/50/200-day averages. |
| **Volatility and events** | Implied vs realized volatility and the next earnings date. |
| **When to close** | Your exit plan, from the tab's Strategy settings (the same rules the Open spreads table uses). |
| **Option quotes** | Bid, ask, mid, IV, open interest and volume for both legs, plus the quote's age. |
| **How the score was built** | Every category's points with the reason, every penalty, and the final score, rating and rating reason. |
| **Why it qualifies / Risks and warnings** | Strengths, and every risk: max loss, earnings, limits, caps. |
| **Send to Check a spread** | Fills the *Check a spread* form with this trade, to test it against your Strategy settings (which may be stricter). |

### Formulas in the detail panel

| Figure | Formula |
|---|---|
| Distance to short strike | \|price - short strike\| / price |
| Fees | $0.65 per contract per leg: open = 2 legs, round trip = 4 legs ($2.60) |
| Suggested contracts | floor(account value x max per trade % / (max loss + opening fees)) |
| Rough check | 1 - short delta. Looks at the short strike, not the breakeven, so it's a cross-check only. |
| Chance of touch | About 2 x the chance of finishing past the short strike. Rough. |
| Expected value | chance of profit x max profit - (1 - chance of profit) x max loss - round-trip fees |
| Take-profit price | credit x (1 - profit target %) |
| Risk alert price | credit x loss multiple |
| Review date | expiration - time-exit DTE |

**About expected value:** it treats every loss as max loss, so it leans
pessimistic. It also uses market-implied odds, so it shows **what the market
charges** for the trade, not evidence of an edge. Near zero or slightly
negative is normal.

---

## Worked example (hypothetical)

A SPY bull put, short 560 / long 555, 35 DTE, short bid $1.45, long ask $0.15,
model chance of profit 75%, account value $100,000, default settings
(profit target 50%, loss multiple 2x, time exit 21 DTE).

| Figure | Calculation | Result |
|---|---|---|
| Credit | $1.45 - $0.15 | $1.30 |
| Width | 560 - 555 | $5.00 |
| Credit / width | 1.30 / 5.00 | 26% (passes the 25% minimum) |
| Max profit | $1.30 x 100 | $130 |
| Max loss | ($5.00 - $1.30) x 100 | $370 |
| Breakeven | 560 - 1.30 | $558.70 |
| Return on risk | 1.30 / 3.70 | 35.1% (passes the 20% minimum) |
| Annualized | 35.1% x 365 / 35 | 366% |
| Expected value | 0.75 x $130 - 0.25 x $370 - $2.60 | $2.40 |
| EV as % of max loss | 2.40 / 370 | 0.6% (no cap; the cap is -8%) |
| Suggested contracts | floor($100,000 x 2% / ($370 + $1.30)) | 5 |
| Take profit | close for $1.30 x 50% | $0.65, keeping $65 |
| Risk alert | $1.30 x 2 | $2.60, a $130 loss |
| Review date | expiration - 21 days | 14 days after opening |

---

## Quote labels

Yahoo's free option quotes are delayed, so nothing is ever labelled live.

| Label | When | Effect |
|---|---|---|
| **Delayed** | Quote is under 20 minutes old and was downloaded under 10 minutes ago. | Normal. |
| **Cached** | Downloaded more than 10 minutes ago. | Use *Refresh top opportunities* before relying on it. |
| **Old** | Quote is more than 20 minutes old (usually last session's prices). | Rating held at **Watch**. |
| **Unavailable** | No quote time. | Rating held at **Watch**. |

---

## Track record

Under *Behind the results*, *Scanner track record*:

- Every listed trade priced on current (delayed) quotes is saved once, on the
  day it was first recommended, to `data/spread_recommendations.json`.
- Outcomes are never stored. They are worked out from your broker ledger by
  matching ticker, expiration, type and strikes, opened on or after the
  recommendation date.
- It shows how many were recommended, traded and closed, the **actual win
  rate**, and the **average estimated chance of profit** for comparison.
- Under 30 closed trades, the comparison is mostly noise and the card says so.

---

## How to use it

### Daily routine

1. **Open the tab during market hours.** Outside them, quotes are old and every
   trade is held at Watch.
2. If the last scan is more than an hour or so old, click **Run scan now**.
   Otherwise click **Refresh top opportunities** for current prices on the top
   candidates.
3. **Read the summary strip.** "Your spread risk" shows if you're over a
   limit (every trade then carries a penalty); "Quotes" shows if prices are
   old or cached.
4. **Read the top few rows**: the Status column first (skip anything "Not
   actionable"), then the note under each row.
5. **Open the row** you're interested in and check:
   - *Risks and warnings*: earnings, limits, caps.
   - *How the score was built*: is the score carried by one category?
   - *Option quotes*: the bid/ask width tells you how far your fill may be
     from the midpoint.
   - The chart: is the short strike beyond a real support/resistance zone?
6. Click **Send to Check a spread** to test it against your own Strategy
   settings.
7. Place the trade at your broker, aiming between the conservative credit and
   the midpoint.
8. Once it shows up in your ledger, manage it from the **Open spreads** card
   using the exit plan shown here.

### Reading the rating

- **Excellent / Very Good**: clears every cap. Still read the risks.
- **Good**: either scored 60-69, or something capped it. Check the cap reason.
- **Watch**: either a low score, or a serious cap (old quotes, earnings, no
  reliable odds). Don't act on a Watch from old quotes; refresh first.

### When the list is empty

That's a real answer: nothing passes your rules right now. Open **Why trades
were rejected** to see which rule stopped the most spreads, then decide
whether loosening it is reasonable or the market just isn't offering good
trades today.

### Tuning tips

- Want safer, further-out strikes? Lower the **highest short delta** (for
  example 18). Expect smaller credits and fewer qualifying trades.
- Want more ETFs and fewer single-stock events? Set **Stocks or ETFs** to ETFs
  only, or set the earnings rule to **Reject the trade**.
- Want more variety? Raise **Most per ticker** or **Opportunities shown**.
- Scanning more stocks (**Stocks to scan**) finds more trades but takes
  longer.

---

## What it can't tell you

Yahoo's free feed doesn't provide these, so they show as unavailable rather
than being made up:

- Real-time option quotes.
- IV rank / IV percentile (no implied volatility history).
- Broker probabilities.
- Scheduled events other than earnings (dividends, FDA dates, splits).

Also keep in mind:

- The chance of profit and expected value are **model estimates** from the
  market's own pricing, not forecasts.
- The score is a **relative ranking from fixed rules**, not a proven predictor.
- Distance to the short strike is not protection: a gap (earnings, news) can
  jump past both strikes, and max loss is the real worst case.
