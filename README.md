# ua-ebay-monitor

Watches eBay for new Union Arena listings and sends them to a Telegram chat.

cron-job.org pings GitHub every few minutes. Each ping starts a short run that
checks the searches in `searches.json` and sends anything it has not seen
before. Nothing runs on your own computer.

## Changing what it watches

Edit `searches.json` on GitHub and commit. The next run picks it up.

```json
{
  "label": "Bleach UA ($100+)",
  "q": "Bleach Union Arena",
  "filter": "price:[100..],priceCurrency:USD"
}
```

| Field | Needed | What it does |
| --- | --- | --- |
| `q` | yes | Keywords, as you would type them in eBay's search box. Every word must match. |
| `label` | no | The name shown on the alert. |
| `filter` | no | Price limits. `price:[100..]` is $100 and up, `price:[..1000]` is up to $1,000, `price:[50..200]` is between. Always follow it with `,priceCurrency:USD`. |
| `auctions` | no | `true` adds auction listings for this search. Without it only Buy It Now listings are returned. |
| `sealed` | no | `true` lets this search alert on sealed product. See below. |

When you add a search or change its keywords or filter, the monitor replies
"Now watching ..." within a few minutes and skips what is already listed, so
you only hear about listings from that point on. Renaming a label changes
nothing else.

If the file has a typo, the monitor says so in Telegram and keeps using the
last version that worked.

Sealed product (booster boxes, cases, packs, decks) is skipped in every
search. The monitor goes by the eBay category the seller chose, and by the
words "sealed" or "booster box" in the title of an ungraded listing.

Raw (ungraded) cards are only alerted when they are three-star. Graded cards
are alerted at any rarity. A card counts as graded when eBay marks it graded
or its title states a grade such as PSA 10. To change the cut-off, edit
`RAW_MIN_STARS` at the top of `monitor.py`.

When a raw listing's title doesn't state its stars, the monitor reads them off
the listing photo (OCR), from the rarity printed beside the card number:

- Three stars in the photo: alerted as a three-star, green bar and all.
- One or two stars, read twice over: hidden, like any other raw card under
  three stars. A single reading isn't trusted, because OCR can miss a star.
- Nothing readable (small or blurry photo, sleeve glare, a promo with no
  stars printed): alerted as before, with the rarity left off.

Checked against 195 real listings (December 2026): it read the stars on 51 of
89 three-star cards and made no wrong calls. The rest were unreadable, so they
are treated exactly as before. Set `READ_PHOTOS = False` at the top of
`monitor.py` to switch this off.

## How often each search is checked

eBay allows 5,000 searches a day. The monitor spreads 4,800 of them evenly over
24 hours, so the pace depends on how many searches there are:

| Searches | Each one is checked about every |
| --- | --- |
| 6 or fewer | 2 minutes (every run) |
| 8 | 2.4 minutes |
| 9 | 2.7 minutes |
| 10 | 3 minutes |
| 15 | 4.5 minutes |

Triggering more often than this on cron-job.org does not make checks faster.
Fewer searches does.

## Messages you may see

- **A photo card per listing**: the card's photo, then its name, star rarity,
  grade (Raw, or the grader and grade) and price, with a **View on eBay**
  button. These are read from the seller's title, so an odd title can give an
  odd name. Rarity is left off when neither the title nor the photo shows it.
  Three-star cards get a green bar across the top and a green button.
- **+N more**: when a run finds more than 12, the first 10 get their own card
  and the rest are listed ten per message, each line linking to its listing.
  Telegram only accepts about 20 messages a minute, so this keeps anything
  from being lost.
- **Now watching ...**: a search was added or changed.
- **Warnings (⚠️)**: something needs attention, such as a typo in
  `searches.json`, eBay refusing the login, or the cron-job.org trigger going
  quiet. Each is sent once, with a follow-up when it clears.

Warnings go to the same chat as alerts. To send them somewhere else, add a
repository secret named `TELEGRAM_ADMIN_CHAT_ID` with that chat's ID.

## Checking on it

Open the **Actions** tab. Each run ends with a line like:

```
Done. Checked 7 of 10 searches (paced at one check per search every 3.0 min). Sent 2 of 2 new listings. Tracking 11920 items.
```

Runs marked "cancelled" are normal: a run that arrived while another was still
working was replaced by a newer one.

The **Run workflow** button checks every search immediately.

## Starting over

Deleting `seen.json` makes the next run record everything currently listed
without alerting, then carry on from there.

## Files

- `monitor.py`: the monitor. Settings are at the top of the file.
- `searches.json`: your searches.
- `seen.json`, `state.json`: the monitor's memory, saved by each run. No need to edit these.
- `three_stars.json`: the 40 newest three-star alerts (raw or graded), newest
  first. The phone widget reads this file, so don't delete or rename it.
- `.github/workflows/monitor.yml`: when and how GitHub runs it.
- `tests/`: checks for the script. Run with `python -m unittest discover -s tests -b`.

## Secrets it needs

`EBAY_APP_ID`, `EBAY_CERT_ID`, `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID`, set under
Settings → Secrets and variables → Actions.

cron-job.org uses a GitHub access token to send its ping. When that token
expires the pings stop and so, in practice, does the monitor: the workflow has
a backup schedule, but GitHub only starts it about twice a day. On its next
backup run the monitor warns in Telegram that the pings have stopped.
Regenerate the token and paste it into the cron-job.org job to fix it.
