# Open spreads card

What the **Open spreads** card on the Credit Spreads tab shows, how every
number is worked out, what each action means, and how to use it to manage the
spreads you already hold.

It is guidance only. An action is a prompt to look at the trade, never an
automatic close, and nothing on the card places an order.

Source: positions and exit rules in `wheel/creditspreads.py`
(`credit_spread_positions`, `manage_spread`, `check_close_quote`,
`spread_conditions`, `guidance_payload`), assembled by
`Dashboard.build_credit_spreads` in `wheel/api.py`, drawn by `renderOpen` and
its `renderSpread*` helpers in `wheel/static/spreads.js`. The page only displays what the server sends.

---

## In one minute

- Every bull put and bear call spread you still hold, read from your broker
  history, one compact card per spread.
- Each card leads with three numbers: **Unrealized P/L**, **Close now** (the
  current cost to close, from delayed option quotes) and **Max loss**.
- One **action** badge (Hold, Close, Review or Unverified) comes from your
  exit rules in **Strategy settings**, and a separate **quote status** says
  whether the closing quote can be trusted.
- Under the exit plan, **every** rule or warning that applies is listed, not
  just the one that set the action.
- **Position details** and **Trades** open and close per spread.

---

## Where the spreads come from

The card doesn't track anything you type in. It reads your broker export.

- A spread is recognised when **both legs were opened on the same day**, on the
  same ticker, option type and expiration: one short and one long.
- **Bull put**: short put strike above the long put strike. **Bear call**: short
  call strike below the long call strike. It must have taken in a net credit;
  debit pairs (hedges) are left out.
- Spreads you entered one leg at a time on different days are **not shown**.
- If a leg has more contracts than the spread uses, the extra contracts are
  treated as a separate, unpaired position. Closing fills go to those extra
  contracts first, so trimming an oversized leg doesn't eat into the spread.
- A spread stays on this card until **both legs** are fully closed, expired or
  assigned. Open spreads always show, whatever date range you've picked.
- These spreads also count in your Wheel figures (the short leg as a CSP or
  covered call). The two sets of figures are separate: don't add them together.
- In the **Combined** view, every account's spreads are listed and each card
  names its account.

Cards are sorted by expiration, then ticker, then short strike.

---

## The card

All per-share prices are what you'd see on an option chain. Dollar totals are
for the spread's **open contracts**. Press T over a value for its calculation.

**Header**: ticker, strikes and put/call; small print: type, contracts still
open, the account (Combined view), expiration and DTE. On the right, the
action badge and the quote status. Press T on the title for every fill.
The line under the header explains the action.

**Main numbers**

| Number | What it shows | How it's worked out |
|---|---|---|
| **Unrealized P/L** | What you'd make or lose closing now; small print: how much of the maximum profit that is. Green for a gain, red for a loss. Shows **Unverified** when the quote failed its checks and **Unavailable** with no usable quote, never a dollar figure from a bad quote. | (credit - close now) x 100 x open contracts. % of max = (credit - close now) / credit |
| **Close now** | What buying the spread back costs right now, per share, exactly as quoted (never capped at the width), with the quote status. Press T for the full calculation and both legs' bid and ask. | short ask - long bid |
| **Max loss** | Worst case at expiration for the open contracts, before fees, in red; small print: max profit, in green. Fixed by the strikes, so it shows whatever the quote. | (width - credit) x 100 x open contracts. Max profit = credit x 100 x open contracts |

**Exit plan**

| Rule | What it shows | How it's worked out |
|---|---|---|
| **Profit target** | The closing price your target acts at; small print: your target % and the profit there. | credit x (1 - profit target %) |
| **Loss trigger** | The closing price your loss rule acts at; small print: the multiple and the loss there. | credit x loss multiple |
| **Time exit** | The date your time rule says to close by; small print: the rule's DTE. | expiration - time-exit DTE |

**Conditions**: every rule and warning that applies right now (see
*Conditions* below), each tagged in words: Alert, Check, Note or Rule met.

**Position details** (always shown)

| Item | How it's worked out |
|---|---|
| Original credit | (net opening cash + opening fees) / (100 x contracts) |
| Net collected | short leg cash - long leg cost, both after fees. Press T for the split. |
| Breakeven | Bull put: short strike - credit. Bear call: short strike + credit. Press T. |
| Stock price | Current price |
| Distance to short strike | Bull put: (price - short strike) / price. Bear call: (short strike - price) / price. Red "Past short by x%" once crossed. |
| Short delta | In delta points (18.0 = 0.18). Black-Scholes from the chain's implied volatility (Yahoo has no Greeks). |
| Spread width | short strike - long strike, as a positive number |
| Contracts open | min(short contracts open, long contracts open) |
| Contracts opened, max profit / loss at open | Only after a partial close: the figures for every contract opened |
| Account | Combined view only |
| Opened, Expires | Open date; expiration and DTE (expiration - today) |
| Midpoint close (estimate) | short mid - long mid |
| Short / long bid / ask | The raw quotes behind Close now |
| Quote time | How old the option prices are |

### About "Close now"

- It is the **conservative** price: you pay the ask to buy back the short leg
  and get only the bid when selling the long leg. You may fill better between
  the bid and ask.
- Option quotes come from Yahoo's free feed, which is **delayed**. Quotes over
  20 minutes old are flagged as not current; press T on Close now to see the
  quote's age.
- If the stock price is newer than the option prices (common during the day),
  the tooltip says so: closing cost and P/L can lag a fast move.
- No two-sided quote on both legs means no Close now, no unrealized P/L, and
  the action becomes **Unverified** (unless a time or ledger rule applies).

### Quote status

Shown in the header and under Close now, separately from the action.

| Status | When | What the card does |
|---|---|---|
| **Quote OK** | Both legs have a bid and ask, prices are consistent, and they are 20 minutes old or less. | Shows Close now and P/L. |
| **Quote not current** | Consistent prices, but over 20 minutes old (or their time is unknown). Normal outside market hours. | Still shows Close now and P/L, and the exit rules still use them; recheck at your broker before acting. |
| **No quote** | No chain, a leg isn't listed, or a leg has no bid or no ask. | No Close now, no P/L. |
| **Quote unreliable** | A leg shows a negative price or a bid above its ask, or the closing cost is above the spread width or below $0. | Close now is shown as quoted, but P/L reads **Unverified**, the "more at risk" figure is left out, and the spread is left out of the tab's Unrealized P/L total. |

A closing cost above the width is the common case: you can never owe more
than the width to close a vertical, so the quotes can't both be live and
tradable. The exit rules still read the quoted cost, so a rule it crosses
still shows; check a live quote before acting.

Yahoo sends one time for the whole chain, so the card can't tell whether
one leg's quote is older than the other's.

---

## Actions

Each spread gets exactly one action. When several rules apply, the first one
in this list wins (every one that applies still shows under *Conditions*):

| # | Action | When | What it's telling you |
|---|---|---|---|
| 1 | **CHECK BROKER: PAST EXPIRATION** | The expiration has passed but your history still shows it open. | Load your latest export so the result (expired, closed or assigned) is recorded. |
| 2 | **REVIEW: ONE LEG OPEN** | One leg has more contracts open than the other. | The loss is no longer capped by the width. Fix this first. |
| 3 | **CLOSE: PROFIT TARGET REACHED** | Close now is at or below the target. | Locking in the planned profit is the rule. The reason line shows about how much, before fees (not with an unreliable quote). |
| 4 | **LOSS THRESHOLD REACHED: REVIEW TO CLOSE** | Close now is at or above the loss trigger. | Shows what closing now loses and how much more is at risk if you hold. With an unreliable quote it says the loss is unknown instead. |
| 5 | **CLOSE: TIME EXIT (n DTE)** | DTE is at or below your time-exit DTE. | Near expiration, risk grows faster than the premium left. The reason shows the P/L closing now. |
| 6 | **REVIEW: SHORT STRIKE UNDER PRESSURE** | The price has crossed the short strike, or short delta is 0.30 or more, but no rule above fired. | Not at the loss trigger yet. Decide whether the reason for the trade still holds. |
| 7 | **UNVERIFIED: NO CURRENT QUOTE** | No usable quote on both legs. | Shows the target price and time-exit date so you can check at your broker. |
| 8 | **HOLD** | None of the above. | Restates the target price, the loss trigger and the time-exit date. |

The badge colour only reinforces the words: blue for close, amber for
review, green for hold, grey for unverified.

### Conditions

Every one that applies is listed on the card, in this order. A condition
never changes the action; it only makes sure nothing is hidden. A rule whose
input is missing (no quote, no price, no delta) is not counted.

| Tag | Condition |
|---|---|
| Alert | Expired but still open in your history |
| Alert | One leg has more contracts open than the other |
| Rule met | Profit target reached |
| Alert | Loss trigger reached |
| Check | Time exit date is today or has passed |
| Alert | Price has crossed the short strike |
| Check | Short delta is 30 or more |
| Check | No usable quote |
| Alert | Quote unreliable, with the reason |
| Check | Quotes are not current (over 20 minutes old) |
| Note | The stock price is newer than the option prices, so closing cost and P/L can lag a fast move |

The tags are words, so they never rely on colour alone.

---

## Your exit rules

The three rules come from **Strategy settings** at the top of the tab. The
same settings drive the exit plan in the Spread opportunities card, so both
always agree.

| Setting | Default | Used for |
|---|---|---|
| Profit target | 50% | Target = credit x (1 - 50%) |
| Loss multiple | 2x | Loss trigger = credit x 2 |
| Time exit | 21 DTE | Close by expiration - 21 days |

These are starting points, not proven best values. A change applies straight
away and is remembered.

---

## Worked example (hypothetical)

A SPY bull put 560/555, 2 contracts, opened for a $1.20 credit, 30 DTE left,
default rules. The short ask is $0.95 and the long bid is $0.20.

| Figure | Calculation | Result |
|---|---|---|
| Width | 560 - 555 | $5.00 |
| Breakeven | 560 - 1.20 | $558.80 |
| Close now | $0.95 - $0.20 | $0.75 |
| Unrealized P/L | ($1.20 - $0.75) x 100 x 2 | $90.00 |
| % of max profit | ($1.20 - $0.75) / $1.20 | 37.5% |
| Target | $1.20 x (1 - 50%) | $0.60, a $120 profit |
| Loss trigger | $1.20 x 2 | $2.40, a $240 loss |
| Max profit / loss | $1.20 x 100 x 2; ($5.00 - $1.20) x 100 x 2 | $240 / $760 |
| Time exit | expiration - 21 days | 9 days from today |

Close now ($0.75) is above the target ($0.60) and below the trigger ($2.40),
and 30 DTE is above 21. So unless the short strike is under pressure, the
action is **HOLD**.

### When the quote is bad

A QQQ bull put 660/655, 3 contracts at a $0.90 credit, 8 DTE, price $608.45.
The short ask is $8.38 and the long bid $1.94, so Close now is $6.44 on a
$5.00 spread: more than the width, so **Quote unreliable**.

- Action: **LOSS THRESHOLD REACHED: REVIEW TO CLOSE** ($6.44 is above the
  $1.80 trigger).
- Unrealized P/L: **Unverified**, no dollar figure.
- Max loss: ($5.00 - $0.90) x 100 x 3 = **$1,230**, before fees.
- Conditions: loss trigger reached, time exit date (Nov 9) has passed, price
  has crossed the short strike, short delta at or above 30, quote unreliable.

---

## Trades

Each card's **Trades** section (always shown) lists every broker fill behind
that spread: date, account (Combined view), spread, action (sold/bought to
open or close, expired, assigned), contract, price per share, net cash and
fees. On a phone each fill stacks as label/value pairs.

- Net cash is the broker amount after commission and fees: money received is
  positive, money paid is negative.
- Only this spread's share of each leg is shown, using the same split as the
  rest of the card.
- When both legs were assigned for the same contracts, an
  "Assignment settled" row shows the width x 100 x contracts paid.

---

## How to use it

1. **Open the tab during market hours.** Outside them, quotes are old and
   each card says so.
2. **Scan the action badges.** Anything other than HOLD needs a look, and so
   does any Alert in a card's conditions.
   Deal with them in this order:
   - Past expiration or one leg open: fix your records or your position first.
   - Close (profit target or time exit): follow your plan unless you have a
     specific reason not to.
   - Loss threshold: read the reason line. It shows the loss if you close now
     and the extra risk if you hold.
   - Under pressure: not a close signal yet, but decide now what you'll do if
     it gets worse.
3. **Check the quote before acting.** Look at the quote status, press T on
   Close now for the quote's age and both legs' bid and ask, and compare
   with your broker's live price. Never act on a P/L marked Unverified.
4. **Place the order at your broker**, aiming between the Close now price and
   the midpoint.
5. **Load your next export.** The spread moves off this card once both legs are
   closed, and its result shows in the tab's performance figures.

---

## What it can't tell you

- Live option prices: Yahoo's free feed is delayed.
- Spreads opened one leg at a time on different days.
- The result of a spread where only one leg was assigned. That depends on the
  share trade, so the Wheel tab covers it.
- Whether closing is right for you: the rules are your own, and the card only
  applies them.
