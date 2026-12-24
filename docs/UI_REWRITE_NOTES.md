# Notes for the UI rewrite

Written 2026-12-24.

## Where things stand

- The new dashboard is **live** on port 8797: `dashboard-pages` was merged into `main` and the server restarted on 2026-12-24.
- To go back to the old layout: `git revert -m 1 <the merge commit>`, then `./restart`.
- Andrew is testing the new version on a phone, using the practice server. Changes will come from that.
- Both Schwab logins and IBKR were logged out on purpose, so nothing could trade during development.
- Not done yet: a test on an actual phone, and a check against the real accounts.

## What was asked for

- The dashboard had too much on it. Break it into pages with a menu, and include the Study page.
- The main dashboard keeps the key details from each section, with more on mouse-over.
- Five sample designs were made (`docs/dashboard-designs/`). **Design 5 was chosen**: light colors, menu along the bottom, tiles that swap in more detail in place.
- Build it for real with the phone fixes included, then adjust while testing on a phone.
- No trade may go out by accident during development.

## Pages

| Page | What is on it |
|---|---|
| Dashboard | One sentence on the position, GO buttons, nine tiles |
| Trading | GO buttons, working orders, price ladder, stops, mutual-fund buttons |
| Charts | Candles for every chart symbol |
| Accounts | Account cards |
| Study | The Keltner study, still its own page at `/study`, with the same menu |
| Holdings | Combined table, all holdings |
| Performance | Growth chart, returns |
| Activity | Event list |
| Logins | Schwab and IBKR |
| Settings | Max spread |

Alerts show at the top of every page except Study.

## Phone layout (760px and narrower)

- Menu is one row: Dashboard, Trading, Charts, Accounts, More. The other six pages are under More.
- Tiles sit two to a row, with Trading full width. First tap shows the detail, second tap opens the page.
- Charts are drawn at the screen's real width, so price labels stay readable.
- Order boxes keep Cancel and Confirm on screen, open at the top, and do not pop up the keyboard.
- After a tap on a chart, the crosshair holds it still for 5 seconds, then it updates again.

## Files (on `dashboard-pages`, in `src/trading/web/`)

- `index.html`: the same elements and ids as before, grouped by `data-page`. The GO buttons exist once and show on two pages.
- `nav.js`: the menu and page switching, by `#page` in the address. Switching never reloads, so a running order is not interrupted.
- `home.js`: the headline and the tiles. It reads what `app.js` already receives and sends no orders.
- `zones.js`: Keltner zone math, moved out of `study.js` so the Study tile and the Study page agree.
- `shell.css`: menu, tiles and phone layout. `styles.css` holds the light colors.
- `api.py`: serves the new files and includes them in the version check that reloads open pages.

## Practice server

`tests/practice_server.py`, port 8799, token `practice`. Run it from `/srv/environments/dev/trade` so it finds the stored bars:

```bash
.venv/bin/python <branch checkout>/tests/practice_server.py 127.0.0.1 100.65.16.16
```

- Computer: http://localhost:8799/?token=practice
- Phone, with Tailscale on: http://100.65.16.16:8799/?token=practice
- Every account is simulated. It reads no `.env` or saved login, refuses outside web requests, and has Docker (the IBKR gateway) disconnected.
- Charts use a copy of the real bars; prices then move at random. Account history is made up.
- It stops when the computer restarts.
- The branch is checked out in a temporary folder, `/tmp/claude-1000/s/819966982680/scratchpad/wt`, which may be cleaned up. The work is safe on the pushed branch.

## Things to know before changing or deploying

- **The live server reads its web files straight from the `main` folder, and open dashboards reload when one changes.** Do not edit the UI there; use the branch.
- New routes in `api.py` need `./restart`. Before restarting, check that no order command is running.
- `./restart` leaves the IBKR gateway and any orders at the brokers alone.

## Changes already live on `main`

- Each Schwab login has its own **Log out** button. It deletes that login's saved token and removes only its accounts.
- It does not sell anything or cancel orders or stops at Schwab, and it is refused while an order command is running.
- The first version reconnected every account on logout. With the IBKR gateway off, that took about 40 seconds and blocked the second logout with a misleading "command is running" message. Fixed, with a test.

## Tested

- 625 automated tests pass on the branch.
- Every page opened in a headless browser at 1366px and 390px with no script errors and nothing too wide.
- Practice GO FLAT and GO LONG filled from the computer layout. On the phone layout the order boxes were opened and canceled, not submitted.

## Left to do

1. Make the changes that come out of phone testing.
2. Log back in to Schwab (and IBKR if wanted) on the live dashboard.
3. Check the new version against the real accounts, including long account names and the tiles when IBKR is logged out.
4. Once logged in, open and cancel the GO LONG and GO SHORT boxes on the live page. They are disabled while no account is connected. GO FLAT and the menu are checked.

Worth a look: the "complete" message after an order seems to be cleared by the next account update. It was gone when checked 8 seconds after a practice GO FLAT.
