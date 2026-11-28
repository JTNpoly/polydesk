# Poly Desk Signal Lab: setup guide

The Signal Lab watches every open Polymarket US market around the clock. It logs a **signal** each time something happens that might be tradeable, then checks what the price did afterward. After a few weeks, its scoreboard shows which triggers would have made money after fees.

It **never places trades**, and it doesn't need your Polymarket account or any keys. It only reads public market data.

Setup takes about 20 minutes and you never write any code. You'll copy and paste 3 lines.

---

## What it watches for

| Trigger | What it means | Types |
|---|---|---|
| **Line move** | Price moved 5¢+ within 10 minutes | **on volume**: real trading behind it. **thin**: little trading, possibly noise |
| **Volume spike** | A much bigger burst of trading than that market usually sees (the "whale" signal) | **price moved** or **price flat** |
| **Gap vs Kalshi / Polymarket** | The same question is priced 5¢+ differently on Kalshi or the main Polymarket exchange | **5–10¢ gap** or **10¢+ gap** (big gaps are often bad matches) |
| **Multi-outcome** | Prices of all the outcomes in one event add up to well under or over $1 | Shown as alerts |

For every line move and volume spike, the lab simulates two trades:

- **follow**: bet the move continues
- **fade**: bet it snaps back

It checks each one after 5 minutes, 1 hour, 1 day, and at the market's final result. It buys at the ask, sells at the bid, and subtracts taker fees, so the numbers are realistic.

---

## Step 1: Put the files on GitHub (5 min)

1. Make a free account at **github.com**.
2. Click **+** (top right) → **New repository**. Name it `polydesk`, leave it **Public**, and click **Create repository**.
3. On the next page, click **uploading an existing file**.
4. Drag in all 4 files: `lab.py`, `config.json`, `install.sh`, `SETUP.md`. Click **Commit changes**.

(Public is fine. The code has no passwords in it. You'll set your password on the server.)

## Step 2: Rent a small cloud server (5 min, about $6/month)

Any provider works. These steps use **DigitalOcean**:

1. Sign up at **digitalocean.com** and add a payment method.
2. Click **Create** → **Droplets**.
3. **Region:** pick a US one (New York or San Francisco). It has to be in the US, because Polymarket US is for US users.
4. **Image:** Ubuntu 24.04.
5. **Size:** Basic → Regular → the cheapest option (~$6/mo).
6. **Authentication:** choose **Password** and set a strong root password. Save it somewhere.
7. Click **Create Droplet** and wait about a minute.

## Step 3: Install the lab (5 min)

1. Click your new droplet, then click **Console** (top right). A black terminal window opens in your browser.
2. Paste these lines one at a time, pressing Enter after each. Replace `YOUR-GITHUB-NAME` with your GitHub username:

```
git clone https://github.com/YOUR-GITHUB-NAME/polydesk.git
cd polydesk
bash install.sh
```

3. The installer first checks that it can see Polymarket US markets. You should see a short list of real markets and **"Looks good."**
4. It then asks you to pick a dashboard **username** and **password**. The password won't show as you type. That's normal.
5. At the end, it prints an address like `http://123.45.67.89:8080`.

## Step 4: Open your dashboard

Go to that address in any browser, including your phone, and log in. The page refreshes every minute.

- Signals start appearing after about 10 minutes.
- The scoreboard fills in from there.
- **Don't judge anything for at least 2–3 weeks.** Small samples lie.

---

## How to read the scoreboard

- **Signals:** how many times that trigger fired. Under 100 isn't enough to trust.
- **Win %:** how often the simulated trade made money.
- **Avg ¢/contract:** average profit per contract after fees. **This is the number that matters.**
- **Return:** profit as a percentage of the money put in.

A trigger is worth automating only if it's **green, with 100+ signals, and stays green week after week.** Expect most rows to be red. Spreads and fees beat most simple triggers, and the lab exists to find that out before real money is involved.

---

## Everyday commands

Run these in the droplet's Console, from the `polydesk` folder (type `cd polydesk` first):

| What | Command |
|---|---|
| Is it running? | `sudo systemctl status polydesk` |
| See recent activity | `sudo journalctl -u polydesk -n 50` |
| Restart after changing settings | `sudo systemctl restart polydesk` |
| Get a new version from GitHub | `git pull && sudo systemctl restart polydesk` |

## Changing settings

All settings are in `config.json`. Edit it on GitHub (click the file → pencil icon → **Commit**), then run the "new version" command above. For example:

- `move_threshold_cents`: how big a move counts (default 5¢)
- `move_window_minutes`: how fast it has to happen (default 10 min)
- `max_spread_cents`: skip markets with a wider bid/ask spread (default 10¢)
- `min_volume`: skip markets with less lifetime volume (default 1,000)

## If something goes wrong

- **The installer says it can't reach Polymarket US:** copy everything in the console and send it to Claude.
- **The dashboard won't load:** check that the address ends in `:8080`, then run the "Is it running?" command.
- **The dashboard says "not scanning":** run the "See recent activity" command and send the output to Claude.

---

*A read-only research tool. It places no trades and isn't financial advice.*
