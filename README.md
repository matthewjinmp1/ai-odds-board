# AI Odds Board

A local dashboard of live AI-related [Polymarket](https://polymarket.com) markets: model release dates, AI IPOs, valuations, benchmarks and more. A separate **Tech** tab holds non-AI tech bets (Tesla & SpaceX, tech deals and IPOs, big-tech market caps), kept out of the All view. A **Policy & laws** tab gathers regulation, bills, executive orders, bans, data center moratoriums, export controls, court cases and US–China deals; six extra searches (US China, China tariff, export controls, chip export, data center moratorium, AI law) add policy bets that don't mention AI in the title, kept only when they also touch China, chips or tech. Groups of related bets (e.g. "released by Oct 24 / Oct 31 / Dec 31") are condensed into a single best-guess number.

Market data comes from Polymarket's free public Gamma API (no API key, no build step). `server.py` fetches the tag and search lists itself (4 requests at a time, a minute between refreshes), keeps the last good copy in `data/polymarket.json`, and the page reads it from `/api/polymarket`, so opening the page never contacts Polymarket and loads at once. Current private valuations (Nasdaq Private Market data shown on Polymarket's "valuation hit" pages) aren't in the public API, so `server.py` reads them from those pages and caches them for 15 minutes.

An **importance filter** next to the volume filter hides bets below a chosen importance score (30+ to 70+; the same 0–100 score the Importance ranking uses). Like the volume filter, it doesn't apply on the Starred tab.

**Pictures** are copied once each to `data/images/` in the background (3 at a time) and served from there, because the originals take about two seconds each. Until one is copied, the browser gets the original.

**Blocking:** ⊘ in a card's corner offers "Block this bet" or "Block all" of its type (GPU rental prices, Model releases, IPOs, Outages and so on, about 27 types), with an Undo for a few seconds. Blocked bets are hidden everywhere, including search. Blocking a type also covers bets of that type listed later, but never a starred bet. The Blocked tab has a switch for every type and lists the bets blocked one by one, with Unblock. **Show blocked** (beside Combined) puts blocked bets back in the lists, faded, where ⊘ unblocks them; it is off at first, remembered, and part of saved settings. Types come from the bet's title (`TYPES` in `index.html`, first match wins); one-off bets have no type, so ⊘ blocks just them straight away. Blocking a combined card blocks every bet in it. Saved with the other settings (`ai-odds-board:blocked`, `ai-odds-board:blocked-types`).

**Combined** (beside the rankings) merges bets on the same event into one card: "released by…?", "released on…?" and Kalshi's version of the same question, plus yes/no bets with a deadline ("before 2028?"). Bets match when their titles say the same thing once dates, filler words and the lab's name are removed, so near-misses stay apart (announcing an IPO is not the same as listing). The merged best guess pools the bets' day-by-day chances, weighting each by the square root of the money traded, and lowers its confidence when they disagree; bets on a number (a debut score, a market cap) get a weighted average. Each card lists its bets with their own guess and a link. A combined card is starred if any of its bets is. It makes no requests.

**Saved settings** (the menu next to the filters) keeps named sets of tab, source, minimum volume and importance, ranking and search. Save the current settings under a name, click one to switch to it, and update, rename, delete or drag to reorder them. They are stored with the other page preferences in `data/ui_prefs.json`, so they carry across browsers and devices. Switching between them makes no requests to Polymarket or Kalshi.

## Run

```bash
./start.sh
```

Then open http://localhost:3003.

Or directly:

```bash
python3 server.py
```

Needs only Python 3's standard library.

### Keep it running in the background (macOS)

```bash
./install-service.sh
```

Starts the server at login and restarts it if it crashes. Restart it after pulling changes with `launchctl kickstart -k gui/$(id -u)/com.matthewjinmp1.ai-odds-board`; remove it with `./install-service.sh uninstall`. Logs go to `~/Library/Logs/ai-odds-board.log`.

## How the best guesses work

- **"By date" ladders** (each market = P(happens by date)): treated as a cumulative distribution; the best guess is the date where it crosses 50%. If even the last date is under 50%, the same pace is carried on past it to find the date. The card shows the odds by the last date instead ("3% by Dec 31") when that date is under a week away, because a price with days or hours left says nothing about afterwards, or when the guess would be over 50 years off.
- **"On which day/month" buckets**: probabilities normalized, then the median date.
- **Threshold ladders** ("valuation hit ↑$2T", "score 60%+"): P(value ≥ x) interpolated to the 50% point.
- **Numeric buckets** ("$1.5–$1.75T", "<500B", "3"): median (or expected value for single numbers), conditioned on the event happening.
- **"Which of these will happen"** lists: expected count (sum of probabilities).
- **"Who wins"** lists: the current leader.

## Confidence score

Every best guess shows a confidence from 0–100% (hover it for the breakdown):

```
confidence = coverage × √data × √volume × √tightness × consistency
```

- **Coverage**: 1 if the 50% point lies inside the listed bets. If extrapolated, `√(share of the way to 50% the prices reach × 1/(1 + extrapolated distance / span of the data))`. Lower when most money says the event won't happen (e.g. "No IPO") or the median lands in an open-ended bucket.
- **Data**: `n/(n+1)` for `n` price points.
- **Volume**: `0.2·log10(volume) − 0.3`, clamped to 0.1–1 ($10k → 50%, $1M → 90%).
- **Tightness**: `1/(1 + 50% range width / scale)`; scale is time until the guess (min 30 days) for dates, half the value for numbers.
- **Consistency**: `1 −` probability that had to be corrected because prices contradicted each other.
