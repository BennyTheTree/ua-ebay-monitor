"""End-to-end tests for monitor.py.

The monitor talks over real HTTP to a small stand-in for eBay, Telegram and
GitHub that runs on this machine, with a fake clock so a whole day of runs
takes seconds. Nothing here touches the real services.

Run from the repository folder:  python -m unittest discover -s tests -b
"""

import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import threading
import time as real_time
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


class Clock:
    """Stands in for the time module inside monitor.py."""

    def __init__(self):
        self.now = 1_800_000_000.0

    def time(self):
        return self.now

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(seconds, 0)


class World:
    """Everything the stand-in services know."""

    def __init__(self, clock):
        self.clock = clock
        self.reset()

    def reset(self):
        self.listings = {}          # search keywords -> items, newest first
        self.search_calls = []      # (clock time, keywords, filter)
        self.search_script = []     # statuses to answer the next searches with
        self.token_script = []      # statuses to answer the next logins with
        self.rejected_keywords = set()
        self.sent = []              # Telegram messages accepted
        self.telegram_script = []   # (status, body) answers to use first
        self.telegram_limit = 20    # messages a minute, like a real group
        self.unfetchable_photos = () # parts of photo URLs Telegram "cannot download"
        self.rejects_button_colours = False
        self.runs = []              # GitHub's run history, newest first
        self.runs_status = 200
        self.slow_search = 0        # real seconds to stall searches
        self.photo_text = {}        # part of a photo's address -> the lines of text "printed" in it
        self.photos_read = []       # addresses of the photos the monitor looked at
        self.photo_seconds = 0      # how long reading one photo takes
        self.photo_files = {}       # file name -> image bytes served under /photos/


def html_is_valid(text):
    """Telegram refuses HTML with stray <, > or & in it."""
    bare = re.sub(r'</?(b|i|code)>|<a href="[^"<>]*">|</a>', "", text)
    if "<" in bare or ">" in bare:
        return False
    return not re.search(r"&(?!(lt|gt|amp|quot|#\d+);)", bare)


class Handler(BaseHTTPRequestHandler):
    world = None

    def log_message(self, *args):
        pass

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        world, url = self.world, urlparse(self.path)
        query = parse_qs(url.query)
        if url.path.startswith("/photos/"):
            data = world.photo_files.get(url.path.rsplit("/", 1)[1])
            if data is None:
                return self.reply(404, {})
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        if url.path.endswith("/actions/runs"):
            if world.runs_status != 200:
                return self.reply(world.runs_status, {"message": "nope"})
            return self.reply(200, {"workflow_runs": world.runs[:40]})
        if url.path == "/buy/browse/v1/item_summary/search":
            keywords = query["q"][0]
            world.search_calls.append((world.clock.now, keywords, query.get("filter", [""])[0]))
            if world.slow_search:
                real_time.sleep(world.slow_search)
            if world.search_script:
                status = world.search_script.pop(0)
                if status != 200:
                    return self.reply(status, {"errors": [{"message": f"scripted {status}"}]})
            if keywords in world.rejected_keywords:
                return self.reply(400, {"errors": [{"message": "The filter is invalid."}]})
            items = world.listings.get(keywords, [])[: int(query["limit"][0])]
            return self.reply(200, {"itemSummaries": items} if items else {"total": 0})
        self.reply(404, {})

    def do_POST(self):
        world = self.world
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/identity/v1/oauth2/token":
            status = world.token_script.pop(0) if world.token_script else 200
            if status != 200:
                return self.reply(status, {"error": "invalid_client", "error_description": "client authentication failed"})
            return self.reply(200, {"access_token": "token"})
        if self.path.endswith(("/sendMessage", "/sendPhoto")):
            message = json.loads(body)
            message["_method"] = self.path.rsplit("/", 1)[1]
            if "caption" in message:
                message["text"] = message["caption"]
            if world.telegram_script:
                status, answer = world.telegram_script.pop(0)
                if status == "accept-then-stall":
                    message["_at"] = world.clock.now
                    world.sent.append(message)
                    real_time.sleep(0.8)
                    return self.reply(200, {"ok": True})
                if status != 200:
                    return self.reply(status, answer)
            recent = [m for m in world.sent if m["_at"] > world.clock.now - 60]
            if len(recent) >= world.telegram_limit:
                wait = int(60 - (world.clock.now - recent[-world.telegram_limit]["_at"])) + 1
                return self.reply(429, {
                    "ok": False, "error_code": 429,
                    "description": f"Too Many Requests: retry after {wait}",
                    "parameters": {"retry_after": wait},
                })
            if message.get("parse_mode") == "HTML" and not html_is_valid(message["text"]):
                return self.reply(400, {"ok": False, "description": "Bad Request: can't parse entities"})
            if world.rejects_button_colours and "style" in json.dumps(message.get("reply_markup") or ""):
                return self.reply(400, {"ok": False, "description": "Bad Request: unsupported button style"})
            if any(part in message.get("photo", "") for part in world.unfetchable_photos):
                return self.reply(400, {"ok": False, "description": "Bad Request: failed to get HTTP URL content"})
            message["_at"] = world.clock.now
            world.sent.append(message)
            return self.reply(200, {"ok": True})
        self.reply(404, {})


CLOCK = Clock()
WORLD = World(CLOCK)
Handler.world = WORLD
SERVER = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=SERVER.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{SERVER.server_address[1]}"

os.environ.update({
    "EBAY_APP_ID": "app", "EBAY_CERT_ID": "cert-secret", "TELEGRAM_TOKEN": "111:telegram-secret",
    "TELEGRAM_CHAT_ID": "-100", "EBAY_API_URL": BASE, "TELEGRAM_API_URL": BASE,
    "GITHUB_API_URL": BASE, "GITHUB_REPOSITORY": "someone/monitor", "GITHUB_TOKEN": "gh-secret",
})
os.environ.pop("TELEGRAM_ADMIN_CHAT_ID", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import monitor  # noqa: E402



def read_photo(url):
    """Stands in for downloading a listing photo and running OCR over it."""
    WORLD.photos_read.append(url)
    CLOCK.now += WORLD.photo_seconds
    shown = next((text for part, text in WORLD.photo_text.items() if part in url), [])
    if isinstance(shown, Exception):
        raise shown
    return list(shown)


FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
CAN_RUN_OCR = Path(FONT).exists() and all(
    importlib.util.find_spec(name) for name in ("rapidocr", "onnxruntime", "PIL")
)


def card_picture(small_print):
    """A photo of a made-up card on a desk, with the card number and rarity in small print."""
    from PIL import Image, ImageDraw, ImageFont
    picture = Image.new("RGB", (1200, 1600), (96, 82, 70))
    draw = ImageDraw.Draw(picture)
    draw.rounded_rectangle((150, 130, 1050, 1390), radius=40, fill=(236, 232, 222), outline=(40, 40, 40), width=6)
    draw.rectangle((200, 200, 1000, 900), fill=(120, 150, 200))
    draw.text((220, 930), "Ichigo Kurosaki", font=ImageFont.truetype(FONT, 54), fill=(20, 20, 20))
    draw.text((220, 1040), "When this card attacks, draw 1 card.", font=ImageFont.truetype(FONT, 30), fill=(30, 30, 30))
    draw.text((880, 1250), "4000", font=ImageFont.truetype(FONT, 50), fill=(150, 20, 20))
    draw.text((200, 1335), small_print, font=ImageFont.truetype(FONT, 20), fill=(25, 25, 25))
    data = io.BytesIO()
    picture.save(data, "PNG")
    return data.getvalue()


monitor.time = CLOCK
monitor.TIMEOUT = (2, 0.4)
REAL_READ_PHOTO = monitor.read_photo
monitor.read_photo = read_photo
EBAY_DAILY_LIMIT = 5000


def item(number, title="Union Arena card", price="150.00", **extra):
    listing = {
        "itemId": f"v1|{number}|0", "legacyItemId": str(number), "title": title,
        "price": {"value": price, "currency": "USD"}, "condition": "Ungraded",
        "itemWebUrl": f"https://www.ebay.com/itm/{number}?_skw=union+arena&hash=item{number}:g:x",
        "image": {"imageUrl": f"https://i.ebayimg.com/thumbs/images/g/pic{number}/s-l225.jpg"},
        "buyingOptions": ["FIXED_PRICE"],
    }
    listing.update(extra)
    return listing


def iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class MonitorTest(unittest.TestCase):
    def setUp(self):
        WORLD.reset()
        self.folder = tempfile.TemporaryDirectory()
        self.old_folder = os.getcwd()
        os.chdir(self.folder.name)
        monitor.EVENT = "repository_dispatch"
        self.run_number = 0

    def tearDown(self):
        os.chdir(self.old_folder)
        self.folder.cleanup()

    # ------------------------------------------------------------- helpers

    def searches(self, *keywords, **extra):
        entries = [dict({"label": f"Label {k}", "q": k}, **extra) for k in keywords]
        Path("searches.json").write_text(json.dumps(entries))
        return entries

    def run_monitor(self, event="repository_dispatch", advance=120):
        """One workflow run, as GitHub would start it."""
        CLOCK.now += advance
        self.run_number += 1
        entry = {
            "id": self.run_number, "event": event, "status": "in_progress", "conclusion": None,
            "created_at": iso(CLOCK.now), "run_started_at": iso(CLOCK.now),
            "path": ".github/workflows/monitor.yml",
        }
        WORLD.runs.insert(0, entry)
        monitor.EVENT = event
        monitor.GITHUB_RUN_ID = str(self.run_number)
        code = monitor.main()
        entry.update(status="completed", conclusion="success" if code == 0 else "failure")
        return code

    def established(self, *keywords, **extra):
        """A monitor that has already been running with these searches."""
        self.searches(*keywords, **extra)
        Path("seen.json").write_text("[]")
        self.assertEqual(self.run_monitor(event="workflow_dispatch"), 0)
        WORLD.sent.clear()
        WORLD.search_calls.clear()

    def texts(self):
        return [m["text"] for m in WORLD.sent]

    def alerts(self):
        """Single-listing alerts (photo cards, or their text fallback)."""
        return [m for m in WORLD.sent if m.get("reply_markup") or re.search(r"\n<b>\S+</b>\nhttps://", m["text"])]

    def summaries(self):
        return [m for m in WORLD.sent if m["text"].startswith("<b>+")]

    def linked(self):
        """Every listing number that reached Telegram, in order."""
        found = []
        for message in WORLD.sent:
            buttons = json.dumps(message.get("reply_markup") or "")
            found += re.findall(r"/itm/(\d+)", buttons if message.get("reply_markup") else message["text"])
        return found

    def seen(self):
        return set(json.loads(Path("seen.json").read_text()))

    # --------------------------------------------------------------- tests

    def test_first_ever_run_records_listings_without_alerting(self):
        self.searches("alpha")
        WORLD.listings["alpha"] = [item(1), item(2)]
        self.assertEqual(self.run_monitor(), 0)
        self.assertEqual(len(WORLD.sent), 1)
        self.assertIn("eBay monitor is live", WORLD.sent[0]["text"])
        self.assertEqual(self.seen(), {"v1|1|0", "v1|2|0"})

    def test_deleting_seen_file_starts_over_quietly(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [item(n) for n in range(60, 90)]
        Path("seen.json").unlink()
        self.assertEqual(self.run_monitor(), 0)
        self.assertEqual(len(WORLD.sent), 1)
        self.assertIn("eBay monitor is live", WORLD.sent[0]["text"])
        self.assertEqual(len(self.seen()), 30)

    def test_damaged_seen_file_starts_over_quietly_instead_of_flooding(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [item(n) for n in range(60, 90)]
        Path("seen.json").write_text("<<<<<<< not json")
        self.assertEqual(self.run_monitor(), 0)
        self.assertEqual(self.alerts() + self.summaries(), [])
        self.assertEqual(len(self.seen()), 30)

    def test_upgrade_from_first_version_does_not_reseed_or_spam(self):
        self.searches("alpha")
        Path("seen.json").write_text(json.dumps(["v1|1|0"]))    # old single-line format, no state.json
        WORLD.listings["alpha"] = [item(2), item(1)]
        self.assertEqual(self.run_monitor(event="workflow_dispatch"), 0)
        self.assertEqual(len(WORLD.sent), 1)
        self.assertEqual(self.linked(), ["2"])
        self.assertTrue(Path("state.json").exists())

    def test_new_listing_alerts_once(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [item(
            7, title="PSA 10 Bandai Union Arena Chainsaw Man Pochita UA22BT/CSM-1-067 R* Foil", condition="Graded",
        )]
        self.run_monitor(event="workflow_dispatch")
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(len(WORLD.sent), 1)
        card = WORLD.sent[0]
        self.assertEqual(card["_method"], "sendPhoto")
        self.assertEqual(card["caption"], "<b>Pochita</b>\n\u2605  \u00B7  PSA 10\n<b>$150</b>")
        self.assertEqual(card["photo"], "https://i.ebayimg.com/images/g/pic7/s-l800.jpg")
        button = card["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["text"], "View on eBay")
        self.assertIn("/itm/7", button["url"])
        self.assertNotIn("Label alpha", card["caption"])
        self.assertNotIn("New listing", card["caption"])

    def test_photo_telegram_cannot_fetch_falls_back_without_losing_the_alert(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [item(7, title="Union Arena Bleach Ichigo Kurosaki 3 Star"), item(8)]
        WORLD.unfetchable_photos = ("pic7/s-l800",)            # the enlarged photo fails, the original works
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(WORLD.sent[0]["photo"], "https://i.ebayimg.com/thumbs/images/g/pic7/s-l225.jpg")
        WORLD.sent.clear()
        WORLD.listings["alpha"].insert(0, item(9, title="Union Arena Bleach Rukia Kuchiki 3 Star"))
        WORLD.unfetchable_photos = ("pic9",)                   # no photo works at all
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(len(WORLD.sent), 1)
        self.assertEqual(WORLD.sent[0]["_method"], "sendMessage")
        self.assertIn("<b>Rukia Kuchiki</b>", WORLD.sent[0]["text"])
        self.assertIn("https://www.ebay.com/itm/9", WORLD.sent[0]["text"])
        self.assertFalse(WORLD.sent[0]["disable_web_page_preview"])

    def test_three_star_cards_get_the_green_treatment(self):
        green = "\U0001F7E9"
        self.established("alpha")
        WORLD.listings["alpha"] = [
            item(3, title="Union Arena Bleach Ichigo Kurosaki SR\u2605\u2605\u2605"),
            item(2, title="Union Arena Bleach Rukia Kuchiki 2 Star", condition="Graded"),
        ]
        self.run_monitor(event="workflow_dispatch")
        three, two = WORLD.sent
        self.assertEqual(three["caption"], green * 8 + "\n<b>Ichigo Kurosaki</b>\n\u2605\u2605\u2605  \u00B7  Raw\n<b>$150</b>")
        self.assertEqual(three["reply_markup"]["inline_keyboard"][0][0]["style"], "success")
        self.assertNotIn(green, two["caption"])
        self.assertNotIn("style", two["reply_markup"]["inline_keyboard"][0][0])

    def test_green_button_refused_by_telegram_still_delivers_the_photo_card(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [item(3, title="Union Arena Bleach Ichigo Kurosaki 3 Star")]
        WORLD.rejects_button_colours = True
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(len(WORLD.sent), 1)
        self.assertEqual(WORLD.sent[0]["_method"], "sendPhoto")
        self.assertEqual(WORLD.sent[0]["reply_markup"]["inline_keyboard"][0][0], {
            "text": "View on eBay", "url": WORLD.sent[0]["reply_markup"]["inline_keyboard"][0][0]["url"],
        })

    def test_raw_cards_under_three_stars_are_not_alerted(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [
            item(1, title="Union Arena Demon Slayer Nezuko Kamado SR 2 Star Parallel Japanese Holo TCG Mint"),
            item(2, title="Union Arena My Hero Academia Tsuyu Asui MHA-2-051 SR\u2605 English NM"),
            item(3, title="Union Arena Uma Musume Vodka SR Star 2 Parallel Card"),
            item(4, title="Union Arena Blue Lock Yoichi Isagi 2 Star PSA 10?"),        # a hope, not a grade
            item(5, title="Union Arena Card Izuku Midoriya SR 3 Star Parallel MHA-1-060 UA10BT Japanese NM"),
            item(6, title="Union Arena Kurosaki Ichigo SR Parallel BLEACH 265089"),     # stars not stated
        ]
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(self.linked(), ["5", "6"])
        self.assertEqual(
            self.seen(), {f"v1|{n}|0" for n in (1, 2, 3, 4, 5, 6)}, "hidden cards must not be looked at again",
        )

    def test_unstated_stars_are_read_from_the_photo(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [item(6, title="Union Arena Kurosaki Ichigo SR Parallel BLEACH 265089")]
        WORLD.photo_text["pic6"] = ["4000", "\u30C8\u30EA\u30AC\u30FC", "UA01BT/BLC-1-100 SR***"]
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(WORLD.photos_read, ["https://i.ebayimg.com/images/g/pic6/s-l1600.jpg"])
        card = WORLD.sent[0]
        self.assertEqual(
            card["caption"], "\U0001F7E9" * 8 + "\n<b>Kurosaki Ichigo</b>\n\u2605\u2605\u2605  \u00B7  Raw\n<b>$150</b>",
        )
        self.assertEqual(card["reply_markup"]["inline_keyboard"][0][0]["style"], "success")

    def test_photo_showing_fewer_than_three_stars_hides_a_raw_card(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [
            item(6, title="Union Arena Izuku Midoriya SR Holo UE25BT/MHA-2-026"),
            item(7, title="Union Arena Nishino Flower Parallel UA59BT/UPD-1-015"),
        ]
        WORLD.photo_text["pic6"] = ["UE25BT/MHA-2-026", "SR\u2605\u2605", "UE25BT/MHA-2-026 SR*\u2605"]
        WORLD.photo_text["pic7"] = ["UA59BT/UPD-1-015U*", "UA59BT/UPD-1-015 U\u2605"]
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(WORLD.sent, [])
        self.assertEqual(self.seen(), {"v1|6|0", "v1|7|0"}, "hidden cards must not be looked at again")

    def test_a_single_low_star_reading_is_not_trusted_enough_to_hide_a_card(self):
        # OCR sometimes misses a star, so one reading of "two stars" could be a three-star card.
        self.established("alpha")
        WORLD.listings["alpha"] = [item(6, title="Union Arena Kurosaki Ichigo SR Parallel BLEACH 265089")]
        WORLD.photo_text["pic6"] = ["UA01BT/BLC-1-100", "SR\u2605\u2605"]
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(self.linked(), ["6"])
        self.assertEqual(WORLD.sent[0]["caption"], "<b>Kurosaki Ichigo</b>\nRaw\n<b>$150</b>")

    def test_listing_is_kept_when_its_photo_cannot_be_read(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [
            item(6, title="Ichigo Kurosaki WINNER Union Arena BLEACH"),          # no stars printed on it
            item(7, title="Union Arena Sukuna OBC Winner Prize Promo Rare 105"),
            item(8, title="Union Arena Kurosaki Ichigo SR Parallel BLEACH 265089", image=None),
        ]
        WORLD.photo_text["pic6"] = ["UAPR/BLC-1-041 UR NOT FORSALE"]
        WORLD.photo_text["pic7"] = RuntimeError("the OCR engine fell over")
        self.assertEqual(self.run_monitor(event="workflow_dispatch"), 0)
        self.assertEqual(self.linked(), ["6", "7", "8"])
        self.assertEqual([m["text"].split("\n")[1] for m in WORLD.sent], ["Raw", "Raw", "Raw"])

    def test_photos_are_only_read_for_raw_cards_whose_title_leaves_the_stars_out(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [
            item(1, title="Union Arena Bleach Ichigo Kurosaki 3 Star"),
            item(2, title="Union Arena Bleach Rukia Kuchiki 2 Star"),
            item(3, title="PSA 10 Union Arena Bleach Renji Abarai 005 Japanese", condition="Graded"),
            item(4, title="Union Arena Bleach Booster Box Sealed"),
            item(5, title="Union Arena Kurosaki Ichigo SR Parallel BLEACH 265089"),
        ]
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(WORLD.photos_read, ["https://i.ebayimg.com/images/g/pic5/s-l1600.jpg"])
        self.assertEqual(self.linked(), ["1", "3", "5"])

    def test_listings_already_on_ebay_when_a_search_is_added_are_not_read(self):
        self.established("alpha")
        self.searches("alpha", "beta")
        WORLD.listings["beta"] = [item(5, title="Union Arena Kurosaki Ichigo SR Parallel BLEACH 265089")]
        self.run_monitor()
        self.assertEqual(WORLD.photos_read, [])

    def test_a_second_photo_is_tried_when_the_first_shows_no_stars(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [item(
            6, title="Union Arena Kurosaki Ichigo SR Parallel BLEACH 265089",
            additionalImages=[
                {"imageUrl": "https://i.ebayimg.com/images/g/back6/s-l225.jpg"},
                {"imageUrl": "https://i.ebayimg.com/images/g/close6/s-l225.jpg"},
                {"imageUrl": "https://i.ebayimg.com/images/g/extra6/s-l225.jpg"},
            ],
        )]
        WORLD.photo_text["close6"] = ["UA01BT/BLC-1-100 SR\u2605\u2605\u2605"]
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(WORLD.photos_read, [
            "https://i.ebayimg.com/images/g/pic6/s-l1600.jpg",
            "https://i.ebayimg.com/images/g/back6/s-l1600.jpg",
            "https://i.ebayimg.com/images/g/close6/s-l1600.jpg",
        ])
        self.assertIn("\u2605\u2605\u2605  \u00B7  Raw", WORLD.sent[0]["caption"])

    def test_reading_photos_cannot_hold_up_a_run_for_long(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [
            item(n, title=f"Union Arena Kurosaki Ichigo SR Parallel BLEACH 2650{n}") for n in range(10, 22)
        ]
        WORLD.photo_seconds = 40
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(len(WORLD.photos_read), 3, "about two minutes of reading, then the rest go out unread")
        self.assertEqual(sorted(self.linked()), [str(n) for n in range(10, 22)])

    def test_star_counts_are_taken_from_what_ocr_really_returns(self):
        cases = [
            # Lines exactly as OCR read them off real listing photos.
            (["UA54BT/MST-1-060 SR***"], 3),
            (["EX15BT/BLC-4-004", "SR*\u2605\u2605"], 3),
            (["UA01BT/BLC-1-100-SR**\u2605"], 3),
            (["SRk\u2605\u2605"], 3),                                       # a star misread as a letter
            (["UA03BT/HTR-1-035 SB**k"], 3),
            (["EX15BT/BLC-4:004SR\u2605\u2605", "EX15BT/BLC-4-004 SR\u2605\u2605\u2605"], 3),   # one reading missed a star
            (["EX07BT/BLC-2-034 SR**", "SR*\u2605"], 2),
            (["UA59BT/UPD-1-015U*", "UA59BT/UPD-1-015 U\u2605"], 1),
            (["5R\u2605\u2605", "EX07BT/BLC-2-030 SB*"], 2),
            # Not enough to go on.
            (["EX07BT/BLC-2-034 SR**"], None),                    # a single reading below three
            (["UA08BT/BLC-1-047", "SR"], None),                   # no stars seen
            (["UAPR/BLC-1-041 UR NOT FORSALE"], None),
            (["\u2605\u2605\u2605\u2605\u2605 Top Rated Seller", "*** FREE SHIPPING ***"], None),   # stars that aren't a rarity
            (["SR****", "SR\u2605\u2605\u2605\u2605"], None),                         # no card has four stars
            ([], None),
        ]
        for lines, count in cases:
            with self.subTest(lines=lines):
                self.assertEqual(monitor.photo_stars(lines), count)

    @unittest.skipUnless(CAN_RUN_OCR, "needs rapidocr, onnxruntime, Pillow and the DejaVu font")
    def test_real_ocr_reads_the_stars_printed_on_a_card(self):
        WORLD.photo_files = {
            "three.png": card_picture("UA01BT/BLC-1-100 SR\u2605\u2605\u2605"),
            "two.png": card_picture("EX07BT/BLC-2-034 SR\u2605\u2605"),
            "promo.png": card_picture("UAPR/BLC-1-041 UR"),
        }
        self.assertEqual(monitor.photo_stars(REAL_READ_PHOTO(f"{BASE}/photos/three.png")), 3)
        self.assertEqual(monitor.photo_stars(REAL_READ_PHOTO(f"{BASE}/photos/two.png")), 2)
        self.assertIsNone(monitor.photo_stars(REAL_READ_PHOTO(f"{BASE}/photos/promo.png")))
        self.assertEqual(REAL_READ_PHOTO(f"{BASE}/photos/missing.png"), [])

    def test_three_star_alerts_are_listed_for_the_phone_widget(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [
            item(1, title="Union Arena Bleach Ichigo Kurosaki 3 Star"),
            item(2, title="PSA 10 Union Arena Bleach Rukia Kuchiki 3 Star", condition="Graded"),
            item(3, title="PSA 10 Union Arena Bleach Renji Abarai 2 Star", condition="Graded"),
            item(4, title="Union Arena Kurosaki Ichigo SR Parallel BLEACH 265089", price="632.30"),
        ]
        WORLD.photo_text["pic4"] = ["UA01BT/BLC-1-100 SR***"]
        found_at = int(CLOCK.now + 120)        # when the run starts
        self.run_monitor(event="workflow_dispatch")
        listed = json.loads(Path("three_stars.json").read_text())
        self.assertEqual(listed["items"], [
            {"id": "1", "name": "Ichigo Kurosaki", "grade": "Raw", "price": "$150",
             "url": "https://www.ebay.com/itm/1", "at": found_at},
            {"id": "2", "name": "Rukia Kuchiki", "grade": "PSA 10", "price": "$150",
             "url": "https://www.ebay.com/itm/2", "at": found_at},
            {"id": "4", "name": "Kurosaki Ichigo", "grade": "Raw", "price": "$632.30",
             "url": "https://www.ebay.com/itm/4", "at": found_at},
        ])

    def test_three_star_list_puts_the_newest_first_and_keeps_forty(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [item(n, title=f"Union Arena Card {n} 3 Star") for n in range(100, 139)]
        self.run_monitor(event="workflow_dispatch")
        WORLD.listings["alpha"] = [item(n, title=f"Union Arena Card {n} 3 Star") for n in (200, 201, 100)]
        self.run_monitor(event="workflow_dispatch")
        ids = [entry["id"] for entry in json.loads(Path("three_stars.json").read_text())["items"]]
        self.assertEqual(ids[:3], ["200", "201", "100"], "the newest alerts lead, and none is listed twice")
        self.assertEqual(len(ids), 40)
        self.assertNotIn("138", ids, "the oldest drops off the end")

    def test_three_star_list_is_left_alone_when_nothing_new_is_found(self):
        self.established("alpha")
        Path("three_stars.json").write_text('{"items": [], "updated": 5}\n')
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(Path("three_stars.json").read_text(), '{"items": [], "updated": 5}\n')

    def test_graded_cards_are_alerted_at_any_rarity(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [
            item(7, title="PSA 10 Union Arena Shoto Todoroki Parallel-2 Star Trading Card", condition="Graded"),
            item(8, title="Union Arena Rimuru 2 Star SR Parallel Trading Card", condition="Graded"),
            # A slab whose seller left eBay's condition on "Ungraded".
            item(9, title="PSA10 Union Arena EX04BT/J-3-057 Mei Mei 1 Star", condition="Ungraded"),
        ]
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(self.linked(), ["7", "8", "9"])
        self.assertEqual(
            [m["caption"].split("\n")[1] for m in WORLD.sent],
            ["\u2605\u2605  \u00B7  PSA 10", "\u2605\u2605  \u00B7  Graded", "\u2605  \u00B7  PSA 10"],
        )

    def test_titles_are_read_into_name_rarity_and_grade(self):
        cases = [
            ("Bandai Union Arena Chainsaw Man Pochita UA22BT/CSM-1-067 R* Foil Trigger 500", "Ungraded",
             "Pochita", "\u2605  \u00B7  Raw"),
            ("Union Arena Bleach Thousand-Year Blood War Ichigo Kurosaki UA01BT/BLC-1-100 SR\u2605\u2605\u2605 3 Star NM",
             "Ungraded", "Ichigo Kurosaki", "\u2605\u2605\u2605  \u00B7  Raw"),
            ("2024 Bandai Union Arena Hunter x Hunter Killua Zoldyck SR*** UA03BT/HTR-1-035 PSA 10 GEM MINT",
             "Graded", "Killua Zoldyck", "\u2605\u2605\u2605  \u00B7  PSA 10"),
            ("PSA 10 Gojo Satoru SR\u2605\u2605 UA02BT/JJK-1-051 Union Arena Jujutsu Kaisen 2 Star Alt Art Japanese",
             "Graded", "Gojo Satoru", "\u2605\u2605  \u00B7  PSA 10"),
            ("UNION ARENA SOLO LEVELING CHA HAE-IN 2 STAR UA28BT/SLL-1-045 JAPANESE", "Ungraded",
             "Cha Hae-In", "\u2605\u2605  \u00B7  Raw"),
            ("Kaiju No. 8 Union Arena Kafka Hibino Two Star UA20BT/KJ8-1-001 BGS 9.5", "Graded",
             "Kafka Hibino", "\u2605\u2605  \u00B7  BGS 9.5"),
            # A hopeful "PSA 10?" on an ungraded card is not a grade.
            ("Union Arena Code Geass C.C. 3 Star UA01BT/CGH-1-071 SR*** PSA 10?", "Ungraded",
             "C.C.", "\u2605\u2605\u2605  \u00B7  Raw"),
            ("***RARE*** Union Arena Blue Lock Yoichi Isagi 3 Star PSA 10 Contender!!", "Ungraded",
             "Yoichi Isagi", "\u2605\u2605\u2605  \u00B7  Raw"),
            # The series name is kept when it is all there is.
            ("Union Arena Chainsaw Man SR*** UA22BT/CSM-1-100", "Ungraded",
             "Chainsaw Man", "\u2605\u2605\u2605  \u00B7  Raw"),
            # No star rarity in the title: nothing is invented.
            ("Union Arena OBC Winner Promo Yuji Itadori UAPR/JJK-1-010", "Ungraded",
             "OBC Winner Promo Yuji Itadori", "Raw"),
            ("Union Arena Bleach Toshiro Hitsugaya SR\u2605\u2605 PSA Graded 10 POP 3", "Graded",
             "Toshiro Hitsugaya", "\u2605\u2605  \u00B7  PSA 10"),
            ("Union Arena Bleach Rukia Kuchiki slab", "Graded", "Rukia Kuchiki", "Graded"),
            # Titles as sellers really wrote them.
            ("Union Arena Japanese D.Gray-man Lavi SR Super Parallel Star 3 UA58BT/DGM-1-027", "Ungraded",
             "Lavi", "\u2605\u2605\u2605  \u00B7  Raw"),
            ("Union Arena Uma Musume Air Groove R Parallel Star 2 Card Used", "Ungraded",
             "Air Groove", "\u2605\u2605  \u00B7  Raw"),
            ("Union Arena Jobless Reincarnation Silhouette SR Parallel Star 3 Sign 372627", "Ungraded",
             "Silhouette Sign", "\u2605\u2605\u2605  \u00B7  Raw"),
            ("PSA10 Kirito Sword Art Online SAO Union Arena 049 2 Star Signature Japanese", "Graded",
             "Kirito Signature", "\u2605\u2605  \u00B7  PSA 10"),
            ("PSA 10 Union Arena EX04BT/J-3-057 Mei Mei 1 Star Trading Card", "Graded",
             "Mei Mei", "\u2605  \u00B7  PSA 10"),
            ("Union Arena SAO Sinon JP UA15BT/SAO-1-091 SR++ Foil Autographed US Seller", "Ungraded",
             "Sinon Autographed", "\u2605\u2605  \u00B7  Raw"),
            ("Union Arena Kaiju No. 8 JP (UA28BT/KJ8-1-055) SR++ 2 Star Foil - US Seller", "Ungraded",
             "Kaiju No. 8", "\u2605\u2605  \u00B7  Raw"),
            ("Bandai Union Arena Bleach TYBW Riruka Action Point FOIL EN UEX08BT/BLC-4-AP04", "Ungraded",
             "Riruka Action Point", "Raw"),
            ("Union Arena BLEACH Byakuya Kuchiki SR 2 Star Parallel BLC-2-030 Collectible 13+", "Ungraded",
             "Byakuya Kuchiki", "\u2605\u2605  \u00B7  Raw"),
            ("Katsuki Bakugo UAPR/MHA-1-085 OBC-UPPER RANKS PRIZE Union Arena JP PSA 10", "Graded",
             "Katsuki Bakugo OBC-Upper Ranks Prize", "PSA 10"),
            # A stated grade counts even when eBay's flag says ungraded; a hoped-for one does not.
            ("Union Arena Bleach Rukia Kuchiki 2 Star PSA 10", "Ungraded",
             "Rukia Kuchiki", "\u2605\u2605  \u00B7  PSA 10"),
            ("Union Arena Bleach Rukia Kuchiki 2 Star Potential PSA 10", "Ungraded",
             "Rukia Kuchiki", "\u2605\u2605  \u00B7  Raw"),
            # A name that happens to be a grading company's is not a grade.
            ("Union Arena Blue Lock Ace Striker 3 Star", "Ungraded",
             "Ace Striker", "\u2605\u2605\u2605  \u00B7  Raw"),
            # "Star" with no number is one star; "Parallel 2" is two.
            ("Union Arena Bleach Vol.3 Askin Nakk Le Vaar UEX08BT/BLC-4-003 R Star Parallel NM", "Ungraded",
             "Askin Nakk Le Vaar", "\u2605  \u00B7  Raw"),
            ("Bandai Union Arena My Hero Academia Mirko SR STAR Foil UE25BT/MHA-2-077", "Ungraded",
             "Mirko", "\u2605  \u00B7  Raw"),
            ("Union Arena Byrack UA32BT/SNF-1-020 Star Parallel JP", "Ungraded",
             "Byrack", "\u2605  \u00B7  Raw"),
            ("Union Arena Card BLEACH Vol.2 Rukia Kuchiki SR Parallel 2 Japanese", "Ungraded",
             "Rukia Kuchiki", "\u2605\u2605  \u00B7  Raw"),
            ("Union Arena Lavi SR Super Parallel 3 UA58BT/DGM-1-027", "Ungraded",
             "Lavi", "\u2605\u2605\u2605  \u00B7  Raw"),
        ]
        for title, condition, name, detail in cases:
            with self.subTest(title=title):
                card = monitor.describe(item(1, title=title, condition=condition))
                self.assertEqual((card["name"], card["detail"]), (name, detail))
        # The word "Star" in a name is not a rarity.
        self.assertIsNone(monitor.stars("Union Arena Uma Musume Star Blossom UA59BT/UPD-1-070 Japanese"))
        self.assertIsNone(monitor.stars("Union Arena Bleach Coyote Starrk SR Parallel BLC-2-041"))
        self.assertEqual(monitor.price(item(1, price="1250.00")), "$1,250")
        self.assertEqual(monitor.price(item(1, price="64.50")), "$64.50")

    def test_special_characters_in_label_and_title_still_deliver(self):
        # A "<" or "&" used to make Telegram refuse the whole message.
        self.established("alpha")
        self.searches("alpha", "beta")
        entries = json.loads(Path("searches.json").read_text())
        entries[1]["label"] = "5. UA PSA 10 3 Star (< $5000)"
        Path("searches.json").write_text(json.dumps(entries))
        WORLD.listings["alpha"] = [item(9, title="Tom & Jerry <rare> 3>2")]
        self.run_monitor()
        self.assertEqual([m.get("parse_mode") for m in WORLD.sent], ["HTML", "HTML"])
        self.assertIn("Tom &amp; Jerry &lt;rare&gt;", WORLD.sent[0]["text"])
        self.assertIn("Now watching <b>5. UA PSA 10 3 Star (&lt; $5000)</b>", WORLD.sent[1]["text"])

    def test_big_batch_is_summarised_and_nothing_is_lost(self):
        self.established("alpha", "beta")
        WORLD.listings["alpha"] = [item(n) for n in range(100, 150)]
        WORLD.listings["beta"] = [item(n) for n in range(200, 246)]
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(len(self.alerts()), 10)
        self.assertEqual(len(self.summaries()), 9)               # 86 remaining, 10 per message
        self.assertTrue(self.summaries()[0]["text"].startswith("<b>+10 more</b>\n\u2022 <a href="))
        self.assertLessEqual(len(WORLD.sent), 20)                # inside Telegram's per-minute limit
        self.assertEqual(len(set(self.linked())), 96)
        self.assertEqual(len(self.seen()), 96)

    def test_telegram_rate_limit_waits_then_carries_the_rest_to_the_next_run(self):
        monitor.FULL_ALERTS_PER_RUN, monitor.SUMMARY_SIZE = 10, 1   # force many messages
        try:
            self.established("alpha")
            WORLD.listings["alpha"] = [item(n) for n in range(300, 350)]
            for _ in range(6):
                self.run_monitor(event="workflow_dispatch")
        finally:
            monitor.FULL_ALERTS_PER_RUN, monitor.SUMMARY_SIZE = 10, 10
        linked = self.linked()
        self.assertEqual(len(set(linked)), 50, "every listing must arrive")
        self.assertEqual(len(linked), 50, "and only once")

    def test_search_timeout_is_retried_and_never_crashes(self):
        self.established("alpha", "beta")
        WORLD.listings["beta"] = [item(5)]
        WORLD.slow_search = 0.8                 # longer than the timeout
        self.assertEqual(self.run_monitor(event="workflow_dispatch"), 0)
        self.assertEqual(WORLD.sent, [])
        WORLD.slow_search = 0
        self.assertEqual(self.run_monitor(event="workflow_dispatch"), 0)
        self.assertEqual(len(WORLD.sent), 1)

    def test_server_error_on_a_search_is_retried_within_the_run(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [item(5)]
        WORLD.search_script = [503]
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(len(WORLD.sent), 1)

    def test_ebay_daily_limit_stops_the_run_and_warns_once(self):
        self.established("alpha", "beta", "gamma")
        WORLD.search_script = [429]
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(len(WORLD.search_calls), 1, "no point hammering eBay after a 429")
        self.assertEqual(len(WORLD.sent), 1)
        self.assertIn("daily search limit", WORLD.sent[0]["text"])
        WORLD.search_script = [429]
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(len(WORLD.sent), 1, "warned once, not every run")

    def test_login_blip_is_retried_silently(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [item(5)]
        WORLD.token_script = [401, 503]
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(len(WORLD.sent), 1)
        self.assertEqual(len(self.alerts()), 1)

    def test_lasting_login_failure_warns_after_three_runs_then_reports_recovery(self):
        self.established("alpha")
        WORLD.token_script = [401] * 9
        for expected in (0, 0, 1):
            self.assertEqual(self.run_monitor(event="workflow_dispatch"), 0)
            self.assertEqual(len(WORLD.sent), expected)
        self.assertIn("can't log in to eBay", WORLD.sent[0]["text"])
        self.assertNotIn("cert-secret", Path("state.json").read_text())
        self.run_monitor(event="workflow_dispatch")
        self.assertIn("login is working again", WORLD.sent[-1]["text"])

    def test_one_bad_search_warns_once_and_the_others_keep_working(self):
        self.established("alpha", "beta")
        WORLD.rejected_keywords = {"alpha"}
        WORLD.listings["beta"] = [item(5)]
        self.run_monitor(event="workflow_dispatch")
        self.run_monitor(event="workflow_dispatch")
        warnings = [t for t in self.texts() if "eBay rejected the search" in t]
        self.assertEqual(len(warnings), 1)
        self.assertEqual(len(self.alerts()), 1)

    def test_broken_searches_file_warns_and_keeps_watching_the_last_good_list(self):
        self.established("alpha")
        Path("searches.json").write_text('[{"label": "x", "q": "alpha"},]')   # trailing comma
        WORLD.listings["alpha"] = [item(5)]
        self.assertEqual(self.run_monitor(event="workflow_dispatch"), 0)
        self.assertEqual(self.run_monitor(event="workflow_dispatch"), 0)
        self.assertEqual(len([t for t in self.texts() if "searches.json has a mistake" in t]), 1)
        self.assertEqual(len(self.alerts()), 1)
        self.searches("alpha")
        self.run_monitor(event="workflow_dispatch")
        self.assertIn("valid again", WORLD.sent[-1]["text"])

    def test_added_search_starts_quietly_with_one_confirmation(self):
        self.established("alpha")
        self.searches("alpha", "beta")
        WORLD.listings["beta"] = [item(n) for n in range(10, 40)]
        WORLD.listings["alpha"] = [item(99)]
        self.run_monitor()
        confirmations = [t for t in self.texts() if "Now watching" in t]
        self.assertEqual(len(confirmations), 1)
        self.assertIn("Skipped 30 listings", confirmations[0])
        self.assertEqual(self.linked(), ["99"])                 # alpha's real find
        WORLD.sent.clear()
        WORLD.listings["beta"].insert(0, item(41))
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(self.linked(), ["41"])

    def test_renaming_a_label_does_not_restart_a_search(self):
        self.established("alpha")
        entries = json.loads(Path("searches.json").read_text())
        entries[0]["label"] = "Renamed"
        Path("searches.json").write_text(json.dumps(entries))
        WORLD.listings["alpha"] = [item(5)]
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(self.linked(), ["5"])
        self.assertEqual([t for t in self.texts() if "Now watching" in t], [])

    def test_message_that_times_out_is_sent_again_rather_than_lost(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [item(5), item(6)]
        WORLD.telegram_script = [("accept-then-stall", None)]
        self.assertEqual(self.run_monitor(event="workflow_dispatch"), 0)
        self.assertEqual(set(self.linked()), {"5", "6"})
        self.assertEqual(self.seen(), {"v1|5|0", "v1|6|0"})

    def test_telegram_refusing_the_bot_fails_the_run_and_keeps_listings_for_later(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [item(5)]
        WORLD.telegram_script = [(401, {"ok": False, "description": "Unauthorized"})]
        self.assertEqual(self.run_monitor(event="workflow_dispatch"), 1)
        self.assertEqual(self.seen(), set())
        self.assertEqual(self.run_monitor(event="workflow_dispatch"), 0)
        self.assertEqual(len(WORLD.sent), 1)

    def test_group_upgraded_by_telegram_is_followed(self):
        self.established("alpha")
        WORLD.listings["alpha"] = [item(5)]
        WORLD.telegram_script = [(400, {
            "ok": False, "description": "Bad Request: group chat was upgraded to a supergroup chat",
            "parameters": {"migrate_to_chat_id": -100777},
        })]
        self.assertEqual(self.run_monitor(event="workflow_dispatch"), 0)
        self.assertEqual(WORLD.sent[0]["chat_id"], -100777)
        self.assertEqual(self.linked(), ["5"])
        self.assertIn("TELEGRAM_CHAT_ID", WORLD.sent[1]["text"])

    def test_auction_listings_can_be_switched_on_per_search(self):
        self.established("alpha", filter="price:[100..],priceCurrency:USD")
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(WORLD.search_calls[-1][2], "price:[100..],priceCurrency:USD")
        self.searches("alpha", filter="price:[100..],priceCurrency:USD", auctions=True)
        self.run_monitor()
        self.assertEqual(
            WORLD.search_calls[-1][2],
            "price:[100..],priceCurrency:USD,buyingOptions:{FIXED_PRICE|AUCTION}",
        )
        WORLD.sent.clear()
        WORLD.listings["alpha"] = [item(
            8, buyingOptions=["AUCTION"], currentBidPrice={"value": "120.00", "currency": "USD"},
        )]
        self.run_monitor(event="workflow_dispatch")
        self.assertIn("<b>$120 bid</b>", WORLD.sent[0]["text"])

    def test_sealed_product_is_skipped_unless_a_search_asks_for_it(self):
        sealed_box = [
            {"categoryId": "261044", "categoryName": "CCG Sealed Boxes"},
            {"categoryId": "2536", "categoryName": "Collectible Card Games"},
        ]
        single = [{"categoryId": "183454", "categoryName": "CCG Individual Cards"}]
        self.established("alpha")
        WORLD.listings["alpha"] = [
            item(1, title="Bleach Booster Box", categories=sealed_box),
            item(2, title="Bleach 3 Star card", categories=single),
            item(3, title="No category given"),
        ]
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(sorted(self.linked()), ["2", "3"])
        self.assertIn("v1|1|0", self.seen(), "a skipped listing should not be looked at again")
        self.searches("alpha", sealed=True)                     # opting back in for one search
        WORLD.sent.clear()
        WORLD.listings["alpha"].insert(0, item(4, title="Another Booster Box", categories=sealed_box))
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(self.linked(), ["4"])

    def test_sealed_product_filed_under_another_category_is_skipped(self):
        single = [{"categoryId": "183454", "categoryName": "CCG Individual Cards"}]
        self.established("alpha")
        WORLD.listings["alpha"] = [
            item(1, title="Union Arena BLEACH Thousand-Year Blood War Advanced Deck UA01DC 4 Boxes Sealed",
                 categories=[{"categoryId": "1", "categoryName": "Other Animation Merchandise"}]),
            item(2, title="Union Arena Tokyo Ghoul 1st edition Kagurabachi Bleach Solo",
                 categories=[{"categoryId": "2", "categoryName": "TCG OVP Displays"}]),
            item(3, title="Union Arena Bleach Vol.2 Booster Box Japanese", categories=single),
            item(4, title="Union Arena Bleach Ichigo Kurosaki 3 Star", categories=single),
        ]
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(self.linked(), ["4"])

    def test_a_single_card_that_mentions_a_booster_box_is_not_mistaken_for_sealed_product(self):
        single = [{"categoryId": "183454", "categoryName": "CCG Individual Cards"}]
        self.established("alpha")
        WORLD.listings["alpha"] = [
            item(1, title="PSA 10 Union Arena Bleach Ichigo Kurosaki Booster Box Promo", condition="Graded",
                 categories=single),
            item(2, title="Union Arena Bleach Rukia Kuchiki Booster Box Topper Promo", categories=single),
        ]
        self.run_monitor(event="workflow_dispatch")
        self.assertEqual(self.linked(), ["1", "2"])

    def test_backup_schedule_warns_when_the_main_trigger_goes_quiet(self):
        self.established("alpha")
        self.run_monitor()                                   # cron-job.org fires normally
        self.run_monitor(event="schedule", advance=600)
        self.assertEqual(WORLD.sent, [])
        self.run_monitor(event="schedule", advance=2400)     # 50 minutes of silence
        self.run_monitor(event="schedule", advance=900)
        warnings = [t for t in self.texts() if "cron-job.org trigger has stopped" in t]
        self.assertEqual(len(warnings), 1)
        self.run_monitor()
        self.assertIn("trigger is working again", WORLD.sent[-1]["text"])

    def test_checks_continue_if_github_history_is_unavailable(self):
        self.established("alpha", "beta", "gamma")
        WORLD.runs_status = 500
        calls_before = len(WORLD.search_calls)
        for _ in range(20):
            self.assertEqual(self.run_monitor(), 0)
        self.assertGreater(len(WORLD.search_calls), calls_before)

    # ------------------------------------------------- staying inside quota

    def day_of_runs(self, keywords, every_seconds):
        self.established(*keywords)
        start = CLOCK.now
        while CLOCK.now - start < 86400:
            self.assertEqual(self.run_monitor(advance=every_seconds), 0)
        return [call for call in WORLD.search_calls if call[0] > start]

    def test_ten_searches_every_two_minutes_stay_inside_the_daily_limit(self):
        keywords = [f"search {n}" for n in range(10)]
        budget = monitor.DAILY_CALL_BUDGET
        calls = self.day_of_runs(keywords, 120)
        self.assertLess(len(calls), EBAY_DAILY_LIMIT)
        self.assertLessEqual(len(calls), budget + 10)
        self.assertGreater(len(calls), budget - 200, "should use the allowance, not waste it")
        for keyword in keywords:                              # every search checked all day, evenly
            times = [at for at, q, _ in calls if q == keyword]
            gaps = [b - a for a, b in zip(times, times[1:])]
            self.assertLessEqual(max(gaps), 360)
            self.assertAlmostEqual(len(times), budget / 10, delta=5)

    def test_few_searches_are_all_checked_every_run(self):
        calls = self.day_of_runs(["a", "b", "c", "d"], 120)
        self.assertEqual(len(calls), 4 * 720)

    def test_fast_trigger_with_many_searches_still_stays_inside_the_limit(self):
        calls = self.day_of_runs([f"search {n}" for n in range(25)], 60)
        self.assertLess(len(calls), EBAY_DAILY_LIMIT)
        self.assertGreater(len(calls), monitor.DAILY_CALL_BUDGET - 200)

    def test_manual_run_checks_everything(self):
        self.established(*[f"search {n}" for n in range(10)])
        self.run_monitor(event="workflow_dispatch", advance=5)
        self.assertEqual(len(WORLD.search_calls), 10)


if __name__ == "__main__":
    unittest.main()
