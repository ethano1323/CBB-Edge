# College Basketball Edge Model (spreads + totals), v1.2

A static web app (GitHub Pages) plus a free scheduled data job (GitHub Actions), built like the NFL edge model. Four times a day in season it:
1. Builds **opponent-adjusted ratings** from ESPN box scores, the same method KenPom and Torvik use: adjusted offense, adjusted defense, adjusted tempo, net rating rank and SOS.
2. Adds season-to-date **Four Factors** (eFG%, turnover %, offensive rebound %, free-throw rate, 3-point attempt rate) from ESPN box scores, plus rest, altitude and neutral sites.
3. Projects every Division I game that has a line two ways: **Pure model** and **Market-anchored**.
4. Shops every US sportsbook, scores each side by gap (points) and expected value (EV), sizes plays at 1u / 1.5u, sends new plays to Discord, tracks every flagged play, and grades your saved bets.

Everything runs on free data. No KenPom.

## New in v1.2
- **Ratings are computed here, from ESPN box scores.** barttorvik.com blocks GitHub's servers, and the cbbdata mirror has no 2026-27 data, so there's no free automated source of current T-Rank.
  - The same calculation feeds the backtest and live games, so the model is tested on exactly the numbers it bets with.
  - **The cbbdata secrets are no longer used.** You can delete `CBD_USER`, `CBD_PW` and `CBD_EMAIL`.
- **Player values for injury ticks** now come from ESPN player box scores (Game Score above a replacement player).
- **No team-name matching** is needed any more; teams are tracked by ESPN id. `team_aliases.json` is gone.
- **Carried over from v1.1:** failures stop in seconds with one clear line, and the GitHub actions are on `checkout@v5` / `setup-python@v6`.

## What's automated vs. what you do

| Item | Source | When |
|---|---|---|
| Adjusted ratings (AdjO, AdjD, tempo, net rank) | Computed from ESPN box scores | Every run |
| SOS (avg opponent net rating) | Computed from ratings + schedule | Every run |
| Schedule, scores, box scores, neutral sites | ESPN public API (free) | Every run |
| Player values for injuries | ESPN player box scores (Game Score) | Every run |
| Odds from every US book (spreads + totals) | The Odds API (same free key as NFL) | 4 times a day, see below |
| Discord alerts for new or upgraded plays | Discord webhook | After each odds pull |
| Play tracker + grading of your saved bets | ESPN final scores | Automatic |
| Refit + backtest | GitHub Actions | 1st of Dec, Jan, Feb, Mar |
| **Tick injured players** when news breaks (optional) | **You** | Games tab → Injuries |
| **Save bet** / **Skip** | **You** | Per play |

### Odds schedule (Central time, every day Nov–Apr)

| Pull | Purpose |
|---|---|
| **8:15 AM** | Morning board (done **by 9 AM** even with GitHub delays) |
| 11:45 AM | Before weekend noon tips |
| **2:15 PM** | Afternoon board (done **by 3 PM**) |
| 5:45 PM | Before the evening slate |

- **Credits:** each pull costs **2 credits** (spreads + totals, US books). The max is 4 × 31 = **248 a month**.
- **Shared key:** your NFL model uses about 210 a month, for a total of about 458 of 500 during the Dec–Jan overlap. Each ↻ Refresh costs 2 more.
- **Safety reserve:** scheduled pulls skip when fewer than **40** credits are left, so the NFL model isn't starved. Change it with the `ODDS_MIN_REMAINING` repo variable. ↻ Refresh ignores the reserve.
- **Daylight time:** each cron fires at both the CST and CDT hour; the script keeps whichever lands on the slot.
- **GitHub delays:** scheduled runs can start 5–20 minutes late. That's why the slots sit 45 minutes before your 9 AM / 3 PM deadlines.

## First-time setup (about 15 minutes + one long first run)

### 1. Create the repo and upload the files
GitHub → **New repository** → name it `cbb-edge` → **Public** → **Add file → Upload files** → drag in everything from the zip, keeping the folders:

```
index.html
README.md
requirements.txt
scripts/ratings.py
.gitignore
scripts/common.py
scripts/sources.py
scripts/model.py
scripts/history.py
scripts/fit_model.py
scripts/build_data.py
scripts/check_layout.py
tests/mock_world.py          (offline test data; optional)
.github/workflows/update-data.yml
```

If `.github` doesn't upload: **Add file → Create new file** → name it `.github/workflows/update-data.yml` → paste the contents.

### 2. Pages + permissions
- **Settings → Pages →** Deploy from a branch → `main` / `(root)`.
- **Settings → Actions → General → Workflow permissions →** Read and write.

### 3. Odds API key (reuse your NFL key)
Repo **Settings → Secrets and variables → Actions → New repository secret** → name `ODDS_API_KEY` → paste the same key the NFL repo uses.

**Upgrading from v1.0/v1.1?** Upload the new files, delete `team_aliases.json` from the repo (optional; it's unused), then rerun step 5. Old history files are rebuilt automatically.

### 4. Discord alerts
1. In your **NFL Edges** Discord server: **+** next to *Text Channels* → name it `cbb-edges`.
2. Long-press the channel → ⚙ *Edit Channel* → **Integrations → Webhooks → New Webhook** → **Copy Webhook URL**.
3. Repo secret `DISCORD_WEBHOOK_URL` → paste it.

What an alert looks like:
```
🟢 1.5u · Kansas -4.5 (-108) @ FanDuel · Kansas @ Iowa State, Sat 1:00 PM CT
   Model Iowa State +7.9 / 141.2 · gap +3.4 pts · EV pure +6.1% / anchored +5.2% · both · line -3.5→-4.5
🔵 1u · Under 151.5 (-110) @ DraftKings · Gonzaga @ Saint Mary's, Sat 9:00 PM CT
   Model Saint Mary's +1.2 / 144.8 · gap +6.7 pts · EV pure +12.3% / anchored +2.1% · pure
```
🟢 = 1.5u, 🔵 = 1u, ⚠ = gap unusually large (check injuries/news before betting).

**Optional repo variables** (Settings → Secrets and variables → Actions → **Variables**):

| Variable | Values | Default |
|---|---|---|
| `ALERT_MODES` | `pure,anchored` · `anchored` · `pure` | both |
| `ALERT_MIN_UNITS` | `1` or `1.5` | `1` |
| `ODDS_MIN_REMAINING` | credits to keep in reserve | `40` |
| `SITE_URL` | link at the end of alerts | none |

### 5. First run: backfill, fit and backtest (45–120 minutes, once)
**Actions → Update model data → Run workflow** → tick **Refit model** → mode `force` → Run.

It downloads 12 seasons of ESPN results, box scores and lines (2014-15 to now). 2014-15 is only the starting point for the ratings, and 2020-21 (COVID, few fans) is used for ratings but left out of fitting and the backtest. Ratings are rebuilt **as of each game date from earlier games only**, so the backtest never uses information from after the game. About 65,000 box scores in all.

**Then check data health:** open the site → **Model** tab → *Data health*. Every source should show ✅. If any shows ⚠️, see Troubleshooting.

### 6. ↻ Refresh odds button (optional)
1. GitHub → **Settings → Developer settings → Fine-grained tokens → Generate new token**.
2. *Repository access*: **Only select repositories** → `cbb-edge`. *Repository permissions*: **Actions: Read and write**.
   - To use the same token for sync, also add *Account permissions → Gists: Read and write*.
3. On the site: **Settings → Refresh odds** → paste the token → Save. (Your NFL token works if you add this repo to it.)

### 7. Cross-device sync (optional)
Same as NFL: a token with **Gists: Read and write** → site **Settings → Cross-device sync** → Connect, on each device. This uses its own gist (`cbb-edge-sync.json`), so it won't touch your NFL data.

## Daily workflow

1. **Before you bet:** open **Plays**. Tap ↻ Refresh first if the last pull is more than an hour or two old.
2. **Check ⚠ plays and late news:** college injury news isn't automated. On **Games**, open the game → *Injuries* → tick newly-out players. The projection and plays update immediately.
3. **Green rows** mean both legs agree; those are the 1.5u plays. The **Line move** column shows ✓ when the line moved toward the pick since the first pull, ✗ when it moved away.
4. **Bet or skip:** place the bet and click **Save bet** (edit the line/price if yours differs), or **Skip…** with a reason.
5. **After the games:** nothing to do. The Bet log, Skipped and Tracker tabs grade themselves the next morning.

## How the model works

```
Adjusted ratings from games before this one (AdjO, AdjD = points per 100 possessions; AdjT = possessions per 40 min)

possessions   = AdjT_home × AdjT_away / league avg tempo
home eff.     = AdjO_home × AdjD_away / league avg efficiency      (same for away)
efficiency margin = (home eff − away eff) × possessions / 100
efficiency total  = (home eff + away eff) × possessions / 100

Pure margin = b1 × efficiency margin + HCA × (not neutral) + selected extras
Pure total  = a0 + a1 × efficiency total + selected extras

Candidate extras (kept only if they cut out-of-sample error by ≥ 0.02 pts on 2016–22):
  margin: rest difference, altitude (home court ≥ ~3,700 ft), conference-game home edge,
          eFG / turnover / rebounding / free-throw matchups (season-to-date, shrunk toward average)
  total:  early season (first 3 weeks), neutral site, altitude, conference game,
          combined 3PA rate, FT rate, offensive rebounding, turnovers

Market-anchored = consensus line + w × (pure − consensus)    w fitted on the data (typically 0.1–0.3)
Probabilities   = normal distribution around each projection with the fitted spread (σ ≈ 10–11 pts)
```

- **How the ratings work:** every game gives points per 100 possessions = average + team offense − opponent defense + home edge, and possessions = average + both teams' tempo.
  - Solved by weighted least squares; games from about 4 months earlier count half as much as recent ones.
  - **Preseason prior:** each team starts from 65% of last season's offense/defense edge (80% for tempo), worth about 5 games. That anchors November, then fades as games are played.
  - **SOS** is the average net rating of opponents faced so far.
- **Fitting:** coefficients are fit with leave-one-season-out cross-validation, so each backtest season is predicted by a model that never saw it. The live model is then refit on every season.
- **Where to see it:** the **Model** tab shows the current equations, σ, w, and the feature-selection steps.

## Edge rules

Each side (e.g. "Under 151.5") is priced at the best book by the market-anchored view, then judged two ways at that same price:

| Leg | Qualifies when… |
|---|---|
| **Pure** | pure-model gap is inside the chosen range (e.g. 4–8 pts) **and** EV > 0 |
| **Anchored** | anchored EV ≥ the chosen threshold **and** the pure model is on the same side |

- **Sizing:** 1u if either leg qualifies. **1.5u** if both agree, or if the anchored EV reaches 8%.
- **How rules are chosen:** each market (spread, total) picks one rule set from a small grid (7 pure ranges × 4 anchored thresholds = 27 combos). The pick maximizes ROI on **2016–22** with at least 300 bets.
- **Validation:** the chosen rules are then checked on **2023–26**, which isn't used to choose them.
- **Markets can switch off:** if no rule set is profitable on 2016–22, that market is switched **off**. The site says so rather than forcing plays.
- **Why the grid is small:** the NFL rule search tried about 150 combinations, and it is −14% so far in 2026. Fewer combinations means less chance of fitting noise.
- **Editing the rules:** every number is editable under **Settings → Edge rules**. Alerts and the Play tracker always use the backtest defaults.

## Backtest notes (read before trusting it)

- **Lines:** the backtest uses the one line ESPN shows per game (usually the last pre-game number from ESPN's book partner), assumed at **−110**. Real line shopping should do a bit better, and you bet near tip, so this is close to how you bet.
- **No injuries in history:** the backtest can't know who was out. Live, your injury ticks fix part of that.
- **Coverage:** low-major games without an ESPN line are skipped in the backtest. They're still included live if a US book posts a line.
- **College basketball volume:** about 5,500 D1 games a season means hundreds of backtest bets per season. A +3% ROI on 1,000 bets is still within normal variance (±3%). Look for **both periods positive**, not one big number.
- **Live record:** the **Tracker** tab grades every flagged play at the first-seen and last-seen price.

## Troubleshooting

| Problem | Fix |
|---|---|
| Fails at **Check repo layout** | The message names the missing file. Upload it into the right folder. |
| **STOPPED: ESPN returned no games for …** | ESPN blocked or changed its API. Send Claude the lines just above it. |
| Data health: **ratings ⚠ no last-season history** | The refit (step 5) hasn't run yet, so early-season ratings have no prior. Run it. |
| Data health: **players ⚠ no player box scores yet** | Normal right after the first refit; the next daily runs fill them in. Injury ticks show once they exist. |
| **"only N credits left … skipped"** | Credits reset on the 1st. ↻ Refresh still works, or lower `ODDS_MIN_REMAINING`. |
| Fails at **Commit updated data** (403) | Settings → Actions → General → Workflow permissions → Read and write. |
| ↻ Refresh says 403/404 | The token needs this repo selected with Actions: Read and write. Check the repo name in Settings. |
| No Discord messages | Check the `DISCORD_WEBHOOK_URL` secret. Alerts send only after odds pulls, and only once per play (again if it upgrades to 1.5u). |
| First refit timed out | Run it again; finished seasons are saved, so it picks up where it stopped. Or shorten *Seasons*, e.g. `2018-2027`. |

## Files the workflow writes
`data/data.json` (site), `data/results.json`, `data/plays_log.json` (tracker), `data/fits.json` (model), `data/backtest.json`, `data/hist/games_YYYY.csv.gz` (history), `data/odds_latest.json`, `data/odds_history.json`, `data/hist/players_YYYY.csv.gz` (this season's player box scores), `data/ratings_latest.json`, `data/alerts_state.json`.

## Offline test
`CBB_MOCK=1 CBB_NOW=2026-12-15T14:20:00+00:00 ODDS_API_KEY=x python scripts/fit_model.py --seasons 2023-2027 && python scripts/build_data.py --mode force` runs the whole pipeline on a simulated league (`tests/mock_world.py`). This is how every version was tested.

Data: ESPN (results, box scores, lines), The Odds API. For entertainment and research. Not financial advice.
