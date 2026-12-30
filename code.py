import gc
import time
import board
import displayio
import terminalio
import adafruit_requests
import wifi
import socketpool
import ssl
import rgbmatrix
import framebufferio
import os
import rtc
import json
import sys
import binascii
import hashlib
import microcontroller
import storage
import supervisor
from adafruit_ntp import NTP
from adafruit_display_text import label
from adafruit_display_shapes.line import Line
from adafruit_display_shapes.rect import Rect  # Required for our filled-graph drawing

# Try to import httpserver, but make it optional
try:
    from adafruit_httpserver import (
        Server, Request, Response, Redirect,
        BAD_REQUEST_400, FORBIDDEN_403, NOT_FOUND_404, SERVICE_UNAVAILABLE_503,
    )
    HTTPSERVER_AVAILABLE = True
except ImportError:
    HTTPSERVER_AVAILABLE = False
    print("Warning: adafruit_httpserver not available. Web GUI will be disabled.")

VERSION = "1.0.0"  # shown at the bottom of the dashboard

# CircuitPython normally restarts this file whenever a computer writes to the
# drive. Windows does that by itself on a newly made drive, which would cut off
# the WiFi setup. After changing a file, press the reset button.
supervisor.runtime.autoreload = False
started_by = f"{supervisor.runtime.run_reason}, {microcontroller.cpu.reset_reason}"  # see /api/log
print(f"Started by: {started_by}")

# ========= Global Configuration and Variables =========
DATA_RANGE_DAYS = 30         # Historical data range in days
GRAPH_HEIGHT = 32            # Graph vertical scaling (32 pixels high)
HIST_UPDATE_INTERVAL = 3600  # Only update historical data every hour (3600 seconds)
HIST_RETRY_DELAY = 300       # After a failed history download, wait 5 minutes before retrying
FETCH_RETRY_DELAY = 60       # After a failed price fetch, retry after 1 minute (not every loop)
RATE_LIMIT_RETRIES = 2       # How many times to retry a request that got HTTP 429
RATE_LIMIT_WAIT = 30         # Seconds to wait after the first 429 (doubles on the next one)
RATE_LIMIT_MAX_WAIT = 60     # Never wait longer than this for a single retry
MIN_REFRESH_INTERVAL = 60    # Dashboard "Refresh" won't refetch more often than this (CoinGecko rate limits)
COINS_FILE = "coin_config.txt"  # Which coins to track, until they are changed on the dashboard
BACKUP_FILE = "saved.json"      # Only used if the board's own memory can't be written, see save_all()
UPDATE_CHECK_INTERVAL = 86400   # Look for a new version once a day
SETUP_PASSWORD_TIME = 40     # During phone setup, show the hotspot's name and password this long,
SETUP_ADDRESS_TIME = 5       # then the page's address this long. Once a phone has joined, it's
SETUP_JOINED_TIMES = (5, 20) # the address that matters: these are the two times from then on
SETUP_RETRY = 180            # During phone setup, try the saved WiFi again after this many quiet seconds

# Settings that can be changed on the dashboard's Settings page. These are the
# defaults; saved values are loaded at startup.
DEFAULT_SETTINGS = {
    "graph_follows_change": True,  # graph is green/red like the 24h change; False = always green
    "seconds_per_coin": 30,        # how long each coin stays on the panel
    "price_minutes": 8,            # fetch new prices this often
    "brightness": 100,             # percent
    "night": False,                # use night_brightness between night_start and night_end
    "night_start": 22 * 60,        # minutes after midnight, local time
    "night_end": 7 * 60,
    "night_brightness": 0,         # percent; 0 = panel off
    "time_zone": [],               # filled in by the dashboard, see local_minutes()
    "color_order": "RGB",          # some panels have their color wires swapped
}
# Lowest and highest value allowed for each number setting. The price minimum
# keeps the free CoinGecko API from rate limiting us.
SETTING_LIMITS = {
    "seconds_per_coin": (10, 120), "price_minutes": (5, 60),
    "brightness": (5, 100), "night_brightness": (0, 100),
    "night_start": (0, 1439), "night_end": (0, 1439),
}
COLOR_ORDERS = ("RGB", "RBG", "GRB", "GBR", "BRG", "BGR")

# Global caches and states
latest_prices = {}           # Holds current prices (and change) for each coin
latest_history = {}          # Holds historical data per coin
last_displayed_graphs = {}   # Cache for display groups per coin
next_fetch_at = 0            # monotonic time of the next price fetch (0 = fetch right away)
last_price_fetch_ok = None   # monotonic time of the last successful price fetch
last_price_fetch_attempt = None  # monotonic time of the last price fetch, worked or not
fetch_count = 0              # bumps after every price fetch attempt; the dashboard watches it
fetch_ok = False             # whether the most recent price fetch worked
refresh_requested = False    # set by the dashboard's Refresh button
last_shown_sym = None        # coin most recently shown on the panel (the rotation carries on from it)
shown_at = 0                 # monotonic time that coin went on the panel
panel_message = []           # lines of text on the panel, or [] while it shows a coin
panel_message_y = []         # where those lines go
hist_last_updated = {}       # Records when historical data was last updated per coin
pool = None                  # Socket pool (created after WiFi connects)
requests = None              # HTTP requests session (created after WiFi connects)

# ========= Saving =========
# Everything changed from a phone or browser (WiFi, CoinGecko key, coins and
# settings) is kept in the board's own small memory (microcontroller.nvm). Unlike
# the CIRCUITPY drive, this code can write to it while a computer is plugged in.
NVM_MARK = b"CTv1"  # followed by the length and CRC-32 (4 bytes each) of the JSON after it

def write_drive(path, text):
    """
    Write a file on the CIRCUITPY drive. Returns True if it worked.
    CircuitPython normally leaves the drive writable for a computer and
    read-only for this code, so take it over for the moment of writing and hand
    it back afterwards. That is refused while a computer has the drive open.
    """
    unlocked = False
    try:
        storage.remount("/", readonly=False)
        unlocked = True
    except Exception as e:
        print(f"Drive not available for saving: {e}")
    try:
        with open(path, "w") as f:
            f.write(text)
        return True
    except Exception as e:
        print(f"Could not write {path}: {e}")
        return False
    finally:
        if unlocked:
            try:
                storage.remount("/", readonly=True)
            except Exception as e:
                print(f"Could not hand the drive back: {e}")

def write_nvm(text):
    """Write to the board's own memory. Returns True if it reads back correctly."""
    data = text.encode("utf-8")
    data = NVM_MARK + len(data).to_bytes(4, "little") + binascii.crc32(data).to_bytes(4, "little") + data
    try:
        nvm = microcontroller.nvm
        if len(data) >= len(nvm):  # the last byte is the update flag, see boot.py
            print(f"Too much to save: {len(data)} bytes, room for {len(nvm) - 1}")
            return False
        if bytes(nvm[0:4]) != NVM_MARK or nvm[len(nvm) - 1] == 0:
            # First save: no update is waiting. This must not be 0, because
            # CircuitPython 11 leaves zeros at the end out of its copy, and 10
            # then reads and writes past the end of that shorter copy.
            nvm[len(nvm) - 1] = 255
        nvm[0:len(data)] = data  # one assignment, because each one rewrites the flash
        return bytes(nvm[0:len(data)]) == data
    except Exception as e:
        print(f"Could not write the board's memory: {e}")
        return False

def read_nvm():
    nvm = microcontroller.nvm
    if bytes(nvm[0:4]) != NVM_MARK:
        raise ValueError("nothing saved yet")
    size = int.from_bytes(nvm[4:8], "little")
    data = bytes(nvm[12:12 + size]) if size < len(nvm) else b""
    if binascii.crc32(data) != int.from_bytes(nvm[8:12], "little"):
        raise ValueError("damaged")  # e.g. the power went while saving
    return data.decode("utf-8")

def read_backup():
    with open(BACKUP_FILE, "r") as f:
        return f.read()

def load_saved():
    """The newest saved copy, or {} on a new board."""
    newest = {}
    for read in (read_nvm, read_backup):
        try:
            data = json.loads(read())
            if isinstance(data, dict) and data.get("count", 0) > newest.get("count", 0):
                newest = data
        except Exception as e:
            print("Not loaded from", "memory:" if read is read_nvm else "the drive:", e)
    return newest

# "ssid" and "password" from the phone setup, "coingecko_key", "settings", and
# "coins" with "coins_file" (see load_tracked_coins). The first three are never
# sent to the dashboard.
saved = load_saved()
all_saved = True  # False while a change could not be saved

def save_all():
    """Save every change. Returns True if it will survive a restart."""
    global all_saved
    saved["count"] = saved.get("count", 0) + 1  # tells load_saved() which copy is newer
    saved["settings"] = settings
    saved["coins"] = [[symbol, coin_id] for symbol, coin_id in CRYPTO_SYMBOLS.items()]
    saved["coins_file"] = coins_file_sum
    text = json.dumps(saved)
    all_saved = write_nvm(text) or write_drive(BACKUP_FILE, text)
    print("Changes saved" if all_saved else "Changes NOT saved")
    return all_saved

# ========= Coin Configuration =============
coins_file_sum = 0  # changes when somebody edits COINS_FILE

def load_tracked_coins():
    """
    Returns {symbol: CoinGecko ID}. Coins changed on the dashboard are kept with
    the other saved changes; COINS_FILE holds the coins to start with. If that
    file is edited later, it wins again. Each line that isn't blank or a comment
    has two comma-separated values, for example: BTC, bitcoin
    """
    global coins_file_sum
    try:
        with open(COINS_FILE, "r") as f:
            text = f.read()
        for c in text:
            coins_file_sum = (coins_file_sum * 31 + ord(c)) & 0xFFFFFF
    except Exception as e:
        text = ""
        print("Could not read", COINS_FILE, e)
    if "coins" in saved and saved.get("coins_file") == coins_file_sum:
        try:
            coins = {symbol: coin_id for symbol, coin_id in saved["coins"]}
            print("Loaded coins from the dashboard:", coins)
            return coins  # may be empty, if every coin was removed
        except Exception as e:
            print("Ignoring saved coins:", e)
    coins = {}
    for line in text.split("\n"):
        parts = line.strip().split(",")
        if len(parts) == 2 and not parts[0].startswith("#"):
            # Same form as coins added on the dashboard, which can then remove them
            coins[parts[0].strip().upper()] = parts[1].strip().lower()
    print("Loaded tracked coins:", coins)
    return coins or {"BTC": "bitcoin", "ETH": "ethereum", "XRP": "ripple"}

CRYPTO_SYMBOLS = load_tracked_coins()

# ========= Settings =============
def check_settings(data):
    """
    Return only the known settings from 'data', or raise ValueError if one of
    them has a value that isn't allowed.
    """
    checked = {}
    for name, default in DEFAULT_SETTINGS.items():
        if name not in data:
            continue
        value = data[name]
        if name == "time_zone":
            value = check_time_zone(value)
        elif name == "color_order":
            if value not in COLOR_ORDERS:
                raise ValueError("color_order must be one of " + ", ".join(COLOR_ORDERS))
        elif isinstance(default, bool):
            if not isinstance(value, bool):
                raise ValueError(f"{name} must be true or false")
        else:
            low, high = SETTING_LIMITS[name]
            if not is_whole(value, low, high):
                raise ValueError(f"{name} must be a whole number from {low} to {high}")
        checked[name] = value
    return checked

def is_whole(value, low, high):
    # True/False count as numbers in Python, so rule them out first
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high

def check_time_zone(value):
    """
    The dashboard sends [[from, minutes], ...]: from each UTC time on, local
    time is that many minutes ahead of UTC. Entries are in time order.
    """
    if not isinstance(value, list) or len(value) > 8:
        raise ValueError("time_zone must be a short list")
    previous = -1
    for entry in value:
        if (not isinstance(entry, list) or len(entry) != 2 or not is_whole(entry[0], 0, 1 << 40)
                or not is_whole(entry[1], -900, 900) or entry[0] <= previous):
            raise ValueError("time_zone entries must be [UTC seconds, minutes], in order")
        previous = entry[0]
    return value

def load_settings():
    """The saved settings. Anything missing or invalid falls back to its default."""
    loaded = dict(DEFAULT_SETTINGS)
    data = saved.get("settings")
    if isinstance(data, dict):
        for name in DEFAULT_SETTINGS:
            if name in data:
                try:
                    loaded.update(check_settings({name: data[name]}))
                except ValueError as e:
                    print("Ignoring saved setting:", e)
    print("Settings:", loaded)
    return loaded

settings = load_settings()

def price_interval():
    """Seconds between price fetches."""
    return settings["price_minutes"] * 60

# ========= Clock, Brightness and Color Order =========
time_synced = False
next_time_sync = 0    # monotonic time of the next attempt to set the clock
time_sync_tries = 0

def local_minutes():
    """
    Minutes after midnight where the ticker is, or None if that isn't known yet.
    The board only gets UTC from the internet. Your browser knows the time zone,
    so the dashboard sends it along with the coming daylight saving changes.
    """
    if not time_synced or not settings["time_zone"]:
        return None
    now = time.time()
    offset = settings["time_zone"][0][1]
    for start, minutes in settings["time_zone"]:
        if start <= now:
            offset = minutes
    return (now // 60 + offset) % 1440

def is_night():
    if not settings["night"]:
        return False
    now, start, end = local_minutes(), settings["night_start"], settings["night_end"]
    if now is None:
        return False
    if start <= end:
        return start <= now < end
    return now >= start or now < end  # over midnight

def wanted_look():
    """
    (brightness level, color order) the panel should have right now. The panel
    itself can only be on or off, so dimming means drawing in darker colors. It
    shows 16 steps per color (bit_depth 4), hence levels 0 (off) to 15.
    """
    percent = settings["night_brightness"] if is_night() else settings["brightness"]
    level = max(1, int(percent * 15 / 100 + 0.5)) if percent else 0
    return level, settings["color_order"]

look = wanted_look()

def panel_color(color):
    """Turn a normal 0xRRGGBB color into the one to draw, given brightness and color order."""
    level, order = look
    parts = {"R": color >> 16 & 255, "G": color >> 8 & 255, "B": color & 255}
    drawn = 0
    for name in order:
        drawn = drawn << 8 | parts[name] * level // 15
    return drawn

def update_look():
    """Redraw the panel if its brightness or color order should change (night starts, a new setting)."""
    global look
    if wanted_look() == look:
        return
    look = wanted_look()
    print("Panel brightness level and color order:", look)
    if panel_message:
        display_message(panel_message, panel_message_y)
    else:
        redraw_current_coin()

# ========= Matrix Setup =========
displayio.release_displays()
matrix = rgbmatrix.RGBMatrix(
    width=64,
    height=64,
    bit_depth=4,
    rgb_pins=[
        board.MTX_R1, board.MTX_G1, board.MTX_B1,
        board.MTX_R2, board.MTX_G2, board.MTX_B2
    ],
    addr_pins=[
        board.MTX_ADDRA, board.MTX_ADDRB, board.MTX_ADDRC,
        board.MTX_ADDRD, board.MTX_ADDRE
    ],
    clock_pin=board.MTX_CLK,
    latch_pin=board.MTX_LAT,
    output_enable_pin=board.MTX_OE
)
display = framebufferio.FramebufferDisplay(matrix, auto_refresh=True)

# ========= WiFi and Initial Display Setup =========
def display_message(messages, y_positions):
    global panel_message, panel_message_y
    display_group = displayio.Group()
    for index, message in enumerate(messages):
        message_label = label.Label(terminalio.FONT, text=message, color=panel_color(0xFFFFFF), x=0, y=y_positions[index])
        display_group.append(message_label)
    display.root_group = display_group
    panel_message = messages
    panel_message_y = y_positions

# ========= HTML Dashboard =========
def get_page(name):
    """Load and return a web page from file."""
    try:
        with open(name, "r") as f:
            return f.read()
    except Exception as e:
        print(f"Error loading {name}: {e}")
        return f"<h1>{name} is missing from the board</h1>"

# ========= Web Server Setup =========
web_server = None

COIN_ID_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789-._"

def is_valid_symbol(symbol):
    """Symbols are shown on the matrix and saved to coin_config.txt, so keep them simple."""
    return 0 < len(symbol) <= 10 and all(c.isalpha() or c.isdigit() for c in symbol)

def is_valid_coin_id(coin_id):
    """CoinGecko IDs look like 'bitcoin' or 'matic-network'. Rejecting other
    characters stops commas or spaces from breaking the API URL or config file."""
    return 0 < len(coin_id) <= 60 and all(c in COIN_ID_CHARS for c in coin_id)

def json_error(request, message, status):
    """Return a JSON error. 'status' is an adafruit_httpserver Status such as
    BAD_REQUEST_400 (Response takes status=, not status_code=)."""
    response_json = json.dumps({"status": "error", "message": message})
    return Response(request, response_json, content_type='application/json', status=status)

def is_our_address(host):
    """
    True if the Host header names this board: its IP address (optionally with
    :80) or one of its .local names. A web page can point its own domain name at the
    board's IP ("DNS rebinding"); its requests then carry that domain as the
    Host, so checking Host stops it reading or changing anything.
    """
    host = (host or "").lower()
    if host.endswith(":80"):
        host = host[:-3]
    if dashboard_name and host.endswith(".local"):
        # With two tickers on one network, the second becomes "cryptoticker-2.local"
        name = host[:-6]
        if name == dashboard_name or (name.startswith(dashboard_name + "-")
                                      and name[len(dashboard_name) + 1:].isdigit()):
            return True
    allowed = []
    if server_ip:
        allowed.append(server_ip)
    try:
        allowed.append(str(wifi.radio.hostname).lower() + ".local")
    except Exception:
        pass
    return host in allowed

def own_address_only(handler):
    """Wrap a route so it only answers requests addressed to this board."""
    def checked(request, **params):
        if not is_our_address(request.headers.get("Host")):
            return json_error(request, "Use the board's own address", FORBIDDEN_403)
        return handler(request, **params)
    return checked

def same_site_only(handler):
    """
    Wrap a route that changes something so only our own dashboard can use it.
    Browsers say which site a request comes from in the Origin header; without
    this check, any web page opened on the home network could change the coins.
    Tools like curl send no Origin and still work. The Host must also be this
    board's own address (see is_our_address).
    """
    def checked(request, **params):
        host = request.headers.get("Host", "")
        if not is_our_address(host):
            return json_error(request, "Use the board's own address", FORBIDDEN_403)
        origin = request.headers.get("Origin")
        if origin and origin.lower() != "http://" + host.lower():
            return json_error(request, "Requests from other websites are not allowed", FORBIDDEN_403)
        return handler(request, **params)
    return checked

def get_state():
    """
    Everything the dashboard shows, in one reply, so the page needs only one
    small request at a time. "panel" is what the matrix is showing right now.
    """
    coins = []
    for sym, coin_id in CRYPTO_SYMBOLS.items():
        info = latest_prices.get(sym)
        coins.append({
            "symbol": sym,
            "id": coin_id,
            "price": info["price"] if info else None,
            "change": info["change"] if info else None,
            "ready": coin_ready(sym),
        })
    shown = None if panel_message else last_displayed_graphs.get(last_shown_sym)
    if shown:
        panel = {
            "symbol": last_shown_sym,
            "price": shown["price"],
            "change": shown["change"],
            "graph": shown["heights"],
            "graph_green": shown["color"] == GREEN,
        }
    else:
        panel = {"message": panel_message}
    panel["off"] = look[0] == 0
    panel["night"] = is_night()
    age = None
    if last_price_fetch_ok is not None:
        age = int(time.monotonic() - last_price_fetch_ok)
    return {
        "coins": coins,
        "panel": panel,
        "settings": settings,
        "price_age": age,
        "fetch_count": fetch_count,
        "fetch_ok": fetch_ok,
        "version": VERSION,
        "name": dashboard_name + ".local" if dashboard_name else None,
        "ip": server_ip,
        "clock": local_minutes(),
        "has_key": bool(saved.get("coingecko_key")),
        "key_rejected": key_rejected,
        "update": {
            "latest": latest_version,
            "none_released": nothing_released,
            "available": is_update_available(),
            "needs": update_needs,
            "problem": saved.get("update_problem") or update_check_failed,
        },
    }

def state_response(request, message=None):
    """Reply with the current state, plus an optional message for the user."""
    state = get_state()
    state["status"] = "success"
    if message:
        state["message"] = message
    return Response(request, json.dumps(state), content_type='application/json')

def setup_web_server():
    global web_server
    if not HTTPSERVER_AVAILABLE:
        print("HTTP server library not available, skipping web server setup")
        return False
    
    try:
        print("Creating HTTP server...")
        web_server = Server(pool, debug=False)
        print("Server created, registering routes...")
        
        # Register routes
        @web_server.route("/")
        @own_address_only
        def serve_index(request):
            """Serve the main HTML dashboard."""
            html = get_page("dashboard.html")
            return Response(request, html, content_type='text/html')
        
        @web_server.route("/api/state", methods=["GET"])
        @own_address_only
        def api_state(request):
            """Coins, prices, settings and what's on the panel, for the dashboard."""
            return state_response(request)

        @web_server.route("/api/show", methods=["POST"])
        @same_site_only
        def api_show(request):
            """Prev / Next buttons: switch the panel to another coin right away."""
            try:
                step = json.loads(request.body.decode("utf-8")).get("step")
            except Exception:
                step = None
            if step not in (1, -1):
                return json_error(request, "step must be 1 (next) or -1 (previous)", BAD_REQUEST_400)
            if show_next_coin(step) is None:
                return json_error(request, "No coin is ready to show yet", SERVICE_UNAVAILABLE_503)
            return state_response(request)

        @web_server.route("/api/settings", methods=["POST"])
        @same_site_only
        def api_settings(request):
            """Change one or more settings. They apply right away and are saved."""
            global next_fetch_at
            try:
                data = json.loads(request.body.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("Settings must be a JSON object")
                changes = check_settings(data)
            except Exception as e:
                return json_error(request, str(e), BAD_REQUEST_400)
            old = dict(settings)
            settings.update(changes)
            if settings["price_minutes"] != old["price_minutes"] and fetch_ok:
                # Count the new interval from the last fetch. (After a failed
                # fetch, leave the one-minute retry alone.)
                next_fetch_at = last_price_fetch_ok + price_interval()
            if settings["graph_follows_change"] != old["graph_follows_change"]:
                redraw_current_coin()
            update_look()
            message = "Saved"
            # Skip the write if nothing changed, unless an earlier save failed
            if (settings != old or not all_saved) and not save_all():
                message += SAVE_FAILED_NOTE
            return state_response(request, message)

        @web_server.route("/api/key", methods=["POST"])
        @same_site_only
        def api_key(request):
            """Save your own CoinGecko key, or remove it with an empty one."""
            global key_rejected
            try:
                key = str(json.loads(request.body.decode("utf-8")).get("key") or "").strip()
            except Exception:
                return json_error(request, "Missing key", BAD_REQUEST_400)
            if key:
                if len(key) > 80 or not all(c.isalpha() or c.isdigit() or c in "-_" for c in key):
                    return json_error(request, "That doesn't look like a CoinGecko key", BAD_REQUEST_400)
                problem = test_coingecko_key(key)
                if problem:
                    return json_error(request, problem, SERVICE_UNAVAILABLE_503)
                saved["coingecko_key"] = key
            else:
                saved.pop("coingecko_key", None)
            key_rejected = False
            message = "Saved"
            if not save_all():
                message += SAVE_FAILED_NOTE
            return state_response(request, message)

        @web_server.route("/api/update", methods=["POST"])
        @same_site_only
        def api_update(request):
            """{"install": false} looks for a new version, true installs it (after a restart)."""
            global restart_requested
            try:
                install = json.loads(request.body.decode("utf-8")).get("install")
            except Exception:
                install = None
            if install not in (True, False):
                return json_error(request, "install must be true or false", BAD_REQUEST_400)
            if requests is None:
                return json_error(request, "No network connection", SERVICE_UNAVAILABLE_503)
            saved.pop("update_problem", None)
            if not install or not is_update_available():
                check_for_update()
            if update_check_failed:
                return json_error(request, update_check_failed, SERVICE_UNAVAILABLE_503)
            if not install:
                return state_response(request)
            if nothing_released:
                return json_error(request, "No version has been released on GitHub yet", BAD_REQUEST_400)
            if not is_update_available():
                return json_error(request, "This is already the newest version", BAD_REQUEST_400)
            if update_needs:
                return json_error(request, f"This update needs CircuitPython {update_needs}", BAD_REQUEST_400)
            if "boot.py" not in os.listdir("/"):
                return json_error(request, "boot.py is missing from the board, so it can't update itself. "
                                           "Copy it there from the download", BAD_REQUEST_400)
            save_all()  # boot.py ignores the flag unless there are saved changes too
            microcontroller.nvm[UPDATE_FLAG] = 1
            restart_requested = True
            return state_response(request, "Restarting to update")

        @web_server.route("/api/log", methods=["GET"])
        @own_address_only
        def api_log(request):
            """The most recent problems, to help find out what went wrong."""
            return Response(request, json.dumps({"version": VERSION, "started_by": started_by, "errors": recent_errors}),
                            content_type='application/json')

        @web_server.route("/api/coins", methods=["GET"])
        @own_address_only
        def get_coins(request):
            """Get list of tracked coins."""
            coins_list = [{"symbol": sym, "id": coin_id} for sym, coin_id in CRYPTO_SYMBOLS.items()]
            response_json = json.dumps({"coins": coins_list})
            return Response(request, response_json, content_type='application/json')
        
        @web_server.route("/api/coins", methods=["POST"])
        @same_site_only
        def add_coin(request):
            """Add a new coin."""
            try:
                body = request.body.decode("utf-8")
                data = json.loads(body)
                symbol = str(data.get("symbol", "")).strip().upper()
                coin_id = str(data.get("id", "")).strip().lower()

                if not symbol or not coin_id:
                    return json_error(request, "Missing symbol or id", BAD_REQUEST_400)
                if not is_valid_symbol(symbol):
                    return json_error(request, "Symbol must be 1-10 letters or digits", BAD_REQUEST_400)
                if not is_valid_coin_id(coin_id):
                    return json_error(request, "ID may only contain a-z, 0-9, '-', '.' or '_'", BAD_REQUEST_400)

                # Ask CoinGecko whether the ID exists; this also gives us a
                # price so the coin can show up without waiting for the next fetch
                price_info = fetch_single_price(coin_id)
                if isinstance(price_info, str):
                    return json_error(request, price_info, SERVICE_UNAVAILABLE_503)
                if not price_info:
                    return json_error(request, f"'{coin_id}' is not a CoinGecko ID", NOT_FOUND_404)

                if CRYPTO_SYMBOLS.get(symbol) != coin_id:
                    # New coin, or the symbol now points at a different ID:
                    # drop anything cached under the old ID
                    leave_panel(symbol)
                    for cache in (latest_history, hist_last_updated, last_displayed_graphs):
                        cache.pop(symbol, None)
                CRYPTO_SYMBOLS[symbol] = coin_id
                latest_prices[symbol] = price_info
                message = f"Added {symbol}"
                if not save_all():
                    message += SAVE_FAILED_NOTE
                return state_response(request, message)
            except Exception as e:
                return json_error(request, str(e), BAD_REQUEST_400)
        
        @web_server.route("/api/coins/<coin>", methods=["DELETE"])
        @same_site_only
        def remove_coin(request, coin):
            """Remove a coin."""
            symbol = coin.upper()
            if symbol in CRYPTO_SYMBOLS:
                leave_panel(symbol)
                del CRYPTO_SYMBOLS[symbol]
                if symbol in latest_prices:
                    del latest_prices[symbol]
                if symbol in latest_history:
                    del latest_history[symbol]
                if symbol in last_displayed_graphs:
                    del last_displayed_graphs[symbol]
                hist_last_updated.pop(symbol, None)
                message = f"Removed {symbol}"
                if not save_all():
                    message += SAVE_FAILED_NOTE
                return state_response(request, message)
            else:
                return json_error(request, f"{symbol} not found", NOT_FOUND_404)
        
        @web_server.route("/api/prices", methods=["GET"])
        @own_address_only
        def get_prices(request):
            """Get current prices."""
            prices_data = {}
            for symbol, price_info in latest_prices.items():
                prices_data[symbol] = {
                    "price": price_info.get("price", 0),
                    "change": price_info.get("change", 0)
                }
            response_json = json.dumps({
                "prices": prices_data,
                "fetch_count": fetch_count,
                "fetch_ok": fetch_ok,
                "refresh_pending": refresh_requested,
            })
            return Response(request, response_json, content_type='application/json')

        @web_server.route("/api/refresh", methods=["POST"])
        @same_site_only
        def request_refresh(request):
            """Ask the main loop to fetch fresh prices as soon as possible."""
            global refresh_requested
            if requests is None:
                return json_error(request, "No network connection", SERVICE_UNAVAILABLE_503)
            # Throttle on the last attempt, not the last success, so pressing
            # Refresh while CoinGecko is failing can't trigger back-to-back fetches
            if last_price_fetch_attempt is not None:
                age = time.monotonic() - last_price_fetch_attempt
                if age < MIN_REFRESH_INTERVAL:
                    # Too soon: CoinGecko's free API rate-limits quickly
                    response_json = json.dumps({
                        "status": "success", "queued": False, "fetch_count": fetch_count,
                        "message": f"Prices were checked {int(age)} s ago",
                    })
                    return Response(request, response_json, content_type='application/json')
            refresh_requested = True
            response_json = json.dumps({"status": "success", "queued": True, "fetch_count": fetch_count})
            return Response(request, response_json, content_type='application/json')
        
        print("All routes registered.")
        return True
    except Exception as e:
        print(f"Could not initialize web server: {e}")
        web_server = None
        return False

server_ip = None  # IP address the web server is currently listening on
mdns_server = None
dashboard_name = None  # "cryptoticker" once cryptoticker.local works

def start_mdns():
    """Let the dashboard also be opened as http://cryptoticker.local"""
    global mdns_server, dashboard_name
    if mdns_server is not None:
        return
    # TICKER_NAME in settings.toml gives a second ticker its own name
    name = "".join(c for c in (os.getenv("TICKER_NAME") or "cryptoticker").lower()
                   if c in "abcdefghijklmnopqrstuvwxyz0123456789-")
    mdns_server = False  # try once; the IP address works regardless
    try:
        import mdns
        mdns_server = mdns.Server(wifi.radio)
        mdns_server.hostname = name
        dashboard_name = name
        mdns_server.advertise_service(service_type="_http", protocol="_tcp", port=80)
        print(f"Dashboard name: http://{name}.local")
    except Exception as e:
        print(f"Dashboard name not fully set up: {e}")

def start_web_server():
    """
    Start the web server on the current IP, or restart it if the IP changed
    (e.g. after a WiFi reconnect handed out a new DHCP lease). The server
    binds to one specific address, so it goes deaf if the IP moves.
    """
    global server_ip
    if web_server is None:
        return
    current_ip = str(wifi.radio.ipv4_address)
    if current_ip == server_ip:
        return
    try:
        if server_ip is not None:
            print(f"IP changed from {server_ip} to {current_ip}, restarting web server...")
            try:
                web_server.stop()
            except Exception as e:
                print(f"Web server stop failed (continuing): {e}")
        web_server.start(current_ip, 80)
        server_ip = current_ip
        print(f"Web server started. Access at http://{current_ip}")
    except Exception as e:
        server_ip = None  # try again on the next check
        print(f"Could not start web server: {e}")

def poll_web_server():
    """Handle any waiting dashboard request. Never lets a bad request crash the caller."""
    if web_server is not None and server_ip is not None:
        try:
            web_server.poll()
        except Exception as e:
            print(f"Web server poll error: {e}")
    if restart_requested:
        time.sleep(1)  # let the reply reach the browser
        microcontroller.reset()

def wait_and_poll(seconds, stop_on_refresh=False):
    """
    Sleep for 'seconds' while keeping the web dashboard responsive.
    With stop_on_refresh=True, return early if the dashboard asked for a refresh.
    """
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        poll_web_server()
        update_look()
        if stop_on_refresh and refresh_requested:
            return
        time.sleep(0.1)

def wait_for_coin_turn():
    """
    Keep the current coin on the panel for the rest of its time, answering the
    dashboard meanwhile. Prev/Next restart the time (they change shown_at) and
    a new "seconds per coin" counts straight away. Returns early if the
    dashboard asked for a refresh or the panel no longer shows a coin.
    """
    while time.monotonic() - shown_at < settings["seconds_per_coin"]:
        poll_web_server()
        update_look()
        if refresh_requested or panel_message:
            return
        time.sleep(0.1)

# Both ways of saving failed, see save_all()
SAVE_FAILED_NOTE = ". This works now, but the board couldn't save it, so it will be lost when the board restarts."

# ========= Network Context & Time Synchronization =========
def synchronize_time():
    """
    Set the clock (UTC) from the internet, then again once a day. Only night
    hours and the error log need it, so it never holds up the prices: one short
    try at a time, even on networks that block time servers.
    """
    global time_synced, next_time_sync, time_sync_tries
    if time.monotonic() < next_time_sync:
        return
    try:
        rtc.RTC().datetime = NTP(pool, server="time.google.com", socket_timeout=3).datetime
        time_synced = True
        time_sync_tries = 0
        next_time_sync = time.monotonic() + 86400
        print(f"System time synchronized: {time.localtime()}")
    except Exception as e:
        time_sync_tries += 1
        next_time_sync = time.monotonic() + (30 if time_sync_tries < 3 else 600)
        print(f"Could not set the clock: {e}")

# ========= Extra Helper Functions =========
recent_errors = []  # the last few problems, newest last; see /api/log

def log_error(error_str):
    """Keep it in memory only: a log file would slowly fill the drive."""
    lt = time.localtime()
    timestamp = f"{lt.tm_year}-{lt.tm_mon:02d}-{lt.tm_mday:02d} {lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d} UTC"
    print(error_str)
    recent_errors.append(f"[{timestamp}] {error_str}")
    if len(recent_errors) > 20:
        recent_errors.pop(0)

def verify_internet_connectivity():
    try:
        response = requests.get("http://1.1.1.1", timeout=5)
        status = response.status_code
        response.close()  # free the socket; the board only has a few
        if status == 200:
            print("Internet connectivity verified.")
            return True
    except Exception as e:
        log_error(f"Internet connectivity test failed: {e}")
    return False

def log_signal_strength():
    try:
        print(f"Connected to SSID: {wifi.radio.ap_info.ssid}")
    except Exception as e:
        log_error(f"Error logging connection details: {e}")

def make_pool():
    """Created once; the pool stays valid across reconnects."""
    global pool
    if pool is None:
        pool = socketpool.SocketPool(wifi.radio)

def saved_networks():
    """WiFi networks to try as (name, password): the one from the phone setup, then settings.toml."""
    networks = []
    if saved.get("ssid"):
        networks.append((saved["ssid"], saved.get("password") or ""))
    name = os.getenv("CIRCUITPY_WIFI_SSID")
    if name and name not in ("YOURWIFINETWORKSSID", "Your WiFi SSID"):
        networks.append((name, os.getenv("CIRCUITPY_WIFI_PASSWORD") or ""))
    return networks

def connect_saved_wifi():
    """Join the first saved network that works. Returns True if connected."""
    for name, password in saved_networks():
        try:
            print(f"Connecting to WiFi: {name}")
            wifi.radio.connect(name, password)
            print(f"Connected! IP address: {wifi.radio.ipv4_address}")
            return True
        except Exception as e:
            log_error(f"WiFi connect to {name} failed: {e}")
    return False

def ensure_network():
    """
    Make sure WiFi is up and everything that depends on it exists.
    Safe to call every loop: each step only runs when it is still missing,
    so a board that booted without WiFi recovers once the network returns.
    Returns True when the network is usable.
    """
    global requests
    if not wifi.radio.connected and not connect_saved_wifi():
        return False
    make_pool()
    if requests is None:
        requests = adafruit_requests.Session(pool, ssl.create_default_context())
    if web_server is None and HTTPSERVER_AVAILABLE:
        setup_web_server()
    start_web_server()  # no-op unless the server isn't running on the current IP
    start_mdns()
    synchronize_time()
    return True

def monitor_wifi_connection():
    """Reconnect if WiFi or internet access was lost. Returns True if online."""
    try:
        # Only worth testing if the last price download failed
        if (wifi.radio.connected and requests is not None and fetch_count and not fetch_ok
                and not verify_internet_connectivity()):
            print("Internet access lost. Reconnecting WiFi...")
            connect_saved_wifi()
        if ensure_network():
            print(f"WiFi is stable. IP: {wifi.radio.ipv4_address}")
            return True
    except Exception as e:
        log_error(f"Error during WiFi monitoring: {e}")
    return False

# ========= Data Fetching Functions =========
def smooth_data(data, window=5):
    """
    Apply a simple moving average smoothing to the list 'data'.
    'window' determines how many points are averaged together.
    """
    if window <= 1:
        return data
    smoothed = []
    half_window = window // 2
    for i in range(len(data)):
        # Determine window boundaries (clamping to list ends)
        start = max(0, i - half_window)
        end = min(len(data), i + half_window + 1)
        window_data = data[start:end]
        smoothed.append(sum(window_data) / len(window_data))
    return smoothed

def set_history_range(days):
    global DATA_RANGE_DAYS
    DATA_RANGE_DAYS = days
    print(f"Historical data range set to {DATA_RANGE_DAYS} days.")

key_rejected = False  # True if CoinGecko stopped accepting the saved key

def coingecko_get(url, timeout):
    """GET a CoinGecko URL, with your own key if you saved one on the Settings page."""
    global key_rejected
    key = saved.get("coingecko_key")
    if key and not key_rejected:
        response = requests.get(url, headers={"x-cg-demo-api-key": key}, timeout=timeout)
        if response.status_code != 401:
            return response
        response.close()
        key_rejected = True  # the Settings page says so; carry on without it
        log_error("CoinGecko did not accept the saved key, continuing without it")
    return requests.get(url, timeout=timeout)

def test_coingecko_key(key):
    """Returns None if CoinGecko accepts the key, or what to tell the user."""
    if requests is None:
        return "The board has no network connection right now"
    try:
        response = requests.get("https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd",
                                headers={"x-cg-demo-api-key": key}, timeout=10)
        status = response.status_code
        response.close()
    except Exception as e:
        return f"Could not reach CoinGecko ({e})"
    if status == 200:
        return None
    if status == 429:
        return "CoinGecko is limiting requests right now. Try again in a minute or two"
    if status in (400, 401, 403):
        return "CoinGecko didn't accept this key. It has to be a free Demo key"
    return f"CoinGecko returned an error (HTTP {status}). Try again shortly"

def api_get_json(url):
    """
    GET a CoinGecko URL and return the parsed JSON.
    On HTTP 429 (rate limited) it retries at most RATE_LIMIT_RETRIES times,
    waiting longer each time and keeping the web dashboard responsive while
    it waits. Raises an exception if the request still fails.
    """
    if requests is None:
        raise Exception("No network")
    for attempt in range(RATE_LIMIT_RETRIES + 1):
        response = coingecko_get(url, 15)
        try:
            status = response.status_code
            if status == 200:
                return response.json()
            retry_after = None
            if status == 429:
                try:
                    retry_after = int(response.headers.get("retry-after", 0))
                except Exception:
                    pass
        finally:
            response.close()  # free the socket even on errors
        if status != 429:
            raise Exception(f"HTTP Error {status}")
        if attempt == RATE_LIMIT_RETRIES:
            break
        wait = retry_after or RATE_LIMIT_WAIT * (attempt + 1)
        wait = min(wait, RATE_LIMIT_MAX_WAIT)
        print(f"Rate limited (HTTP 429). Waiting {wait} s before retry {attempt + 1}/{RATE_LIMIT_RETRIES}...")
        wait_and_poll(wait)
    raise Exception("Still rate limited (HTTP 429), giving up for now")

def fetch_price_history(symbol):
    """
    Return the price history for a coin. Uses the cached copy if it is
    less than an hour old. If the download fails, keeps the old graph and
    waits HIST_RETRY_DELAY before trying again instead of retrying every cycle.
    """
    global hist_last_updated, latest_history
    current_monotonic = time.monotonic()
    if symbol in hist_last_updated and (current_monotonic - hist_last_updated[symbol] < HIST_UPDATE_INTERVAL):
         print(f"Using cached historical data for {symbol}.")
         return latest_history.get(symbol, [])
    print(f"Fetching price history for {symbol} from CoinGecko...")
    try:
        coin_id = CRYPTO_SYMBOLS[symbol]
        url = f"https://api.coingecko.com/api/v3/coins/{coin_id}/market_chart?vs_currency=usd&days={DATA_RANGE_DAYS}"
        data = api_get_json(url)
        prices = data.get("prices", [])
        print(f"Fetched {len(prices)} historical entries for {symbol}.")
        history = [(int(entry[0] / 1000), entry[1]) for entry in prices]
        hist_last_updated[symbol] = current_monotonic
        return history
    except Exception as e:
        print(f"Error fetching price history for {symbol}: {e}")
        # Pretend it was fetched HIST_RETRY_DELAY ago-ish so we retry later, not every cycle
        hist_last_updated[symbol] = current_monotonic - HIST_UPDATE_INTERVAL + HIST_RETRY_DELAY
        return latest_history.get(symbol, [])

def fetch_single_price(coin_id):
    """
    Look up one coin's price. Used to check a CoinGecko ID before adding it.
    Returns {"price", "change"} if the ID exists, {} if CoinGecko doesn't
    know it, or a string explaining why the lookup failed (no network,
    CoinGecko rate limiting, etc.) so the dashboard can show the real reason.
    """
    if requests is None:
        return "The board has no network connection right now"
    try:
        url = f"https://api.coingecko.com/api/v3/simple/price?ids={coin_id}&vs_currencies=usd&include_24hr_change=true"
        response = coingecko_get(url, 10)
        try:
            status = response.status_code
            data = response.json() if status == 200 else None
        finally:
            response.close()
        if status == 429:
            print(f"Price lookup for {coin_id}: rate limited (HTTP 429)")
            return "CoinGecko is limiting requests right now. Try again in a minute or two"
        if status != 200:
            print(f"Price lookup for {coin_id} failed: HTTP {status}")
            return f"CoinGecko returned an error (HTTP {status}). Try again shortly"
        if coin_id not in data or "usd" not in data[coin_id]:
            return {}
        return {
            "price": float(data[coin_id]["usd"]),
            "change": float(data[coin_id].get("usd_24h_change") or 0),
        }
    except Exception as e:
        print(f"Price lookup for {coin_id} failed: {e}")
        return f"Could not reach CoinGecko ({e})"

def fetch_crypto_prices():
    """
    Fetch current prices for every tracked coin in one request.
    Returns a dict of {symbol: {"price", "change"}}, or None if the request
    failed, so the caller can keep showing the last good prices.
    """
    print("Fetching current crypto prices from CoinGecko...")
    try:
        coins = list(CRYPTO_SYMBOLS.items())  # snapshot; the dashboard may edit the list during a retry wait
        if not coins:
            return {}
        ids = ",".join(coin_id for _, coin_id in coins)
        url = f"https://api.coingecko.com/api/v3/simple/price?ids={ids}&vs_currencies=usd&include_24hr_change=true"
        data = api_get_json(url)
        prices = {}
        for symbol, coin_id in coins:
            if coin_id in data and "usd" in data[coin_id]:
                price_val = float(data[coin_id]["usd"])
                change_val = float(data[coin_id].get("usd_24h_change") or 0)
                prices[symbol] = {"price": price_val, "change": change_val}
                print(f"Fetched price for {symbol}: {format_price(price_val)}, change: {change_val:+.2f}%")
            else:
                print(f"Skipping unknown coin: {coin_id}")
        return prices
    except Exception as e:
        print(f"Error fetching current prices: {e}")
        return None

# ========= Updates =========
# A release on GitHub carries update.json (made by tools/make_release.py) with the
# version and the size and SHA-256 of every app file. The files themselves come
# from the release's tag. Coins, WiFi and settings are not app files.
REPO = "MJD19994/CryptoTicker"
UPDATE_INFO_URL = f"https://github.com/{REPO}/releases/latest/download/update.json"
UPDATE_FILE_URL = f"https://raw.githubusercontent.com/{REPO}/v%s/%s"
UPDATE_LIST = "update_files.txt"                   # read by boot.py
UPDATE_FLAG = len(microcontroller.nvm) - 1         # see boot.py

next_update_check = 0       # monotonic time
latest_version = None       # newest release, once it has been looked up
nothing_released = False    # the lookup worked, but GitHub has no release to offer
update_needs = None         # CircuitPython version it needs, if this board's is older
update_check_failed = None  # why the last check didn't work
restart_requested = False

def version_number(text):
    """'1.10.2' as (1, 10, 2), to compare. Raises ValueError for anything else."""
    return tuple(int(part) for part in text.split("."))

def is_update_available():
    return latest_version is not None and version_number(latest_version) > version_number(VERSION)

def get_update_info():
    """The latest release's update.json, or None if nothing was released yet."""
    response = requests.get(UPDATE_INFO_URL, timeout=15)
    try:
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise ValueError(f"GitHub returned an error (HTTP {response.status_code})")
        info = response.json()
    finally:
        response.close()
    version_number(info["version"])
    version_number(info["circuitpython"])
    for path in info["files"]:
        # Only app files, so a mistake in a release can't touch anything else
        if path.startswith("/") or ".." in path or path.split(".")[-1] not in ("py", "html", "mpy"):
            raise ValueError(f"Unexpected file {path}")
    return info

def check_for_update():
    """Look up the newest version. Never installs anything."""
    global next_update_check, latest_version, nothing_released, update_needs, update_check_failed
    next_update_check = time.monotonic() + UPDATE_CHECK_INTERVAL
    try:
        info = get_update_info()
        latest_version = info["version"] if info else None
        nothing_released = info is None
        update_needs = None
        if info and version_number(info["circuitpython"]) > tuple(sys.implementation.version[:3]):
            update_needs = info["circuitpython"]
        update_check_failed = None
    except Exception as e:
        next_update_check = time.monotonic() + 3600
        update_check_failed = f"Couldn't check for updates ({e})"
        log_error(update_check_failed)

def sha256_of(path):
    """Hex SHA-256 of a file, or None if there is no such file."""
    digest = hashlib.new("sha256")
    try:
        with open(path, "rb") as f:
            while True:
                chunk = f.read(2048)
                if not chunk:
                    return binascii.hexlify(digest.digest()).decode()
                digest.update(chunk)
    except OSError:
        return None

def install_update():
    """
    Download every app file that changed as *.new, check each one, and only
    then list them for boot.py to put in place. Any problem before that leaves
    the current version untouched. Raises an exception if it didn't work.
    """
    info = get_update_info()
    if not info or version_number(info["version"]) <= version_number(VERSION):
        raise ValueError("there is no newer version")
    if version_number(info["circuitpython"]) > tuple(sys.implementation.version[:3]):
        raise ValueError(f"it needs CircuitPython {info['circuitpython']}")
    changed = [path for path, (size, digest) in info["files"].items() if sha256_of(path) != digest]
    changed.sort(key=lambda path: path == "boot.py")  # boot.py last: it does the swapping
    drive = os.statvfs("/")
    if sum(info["files"][path][0] for path in changed) + 20000 > drive[0] * drive[3]:
        raise ValueError("the drive is too full")
    for number, path in enumerate(changed):
        display_message(["Updating", f"{number + 1} of {len(changed)}", "Keep me", "plugged in"], [6, 21, 40, 55])
        folder = ""
        for part in path.split("/")[:-1]:
            folder += part
            try:
                os.mkdir(folder)
            except OSError:
                pass  # already there
            folder += "/"
        print(f"Downloading {path}")
        response = requests.get(UPDATE_FILE_URL % (info["version"], path), timeout=15)
        try:
            if response.status_code != 200:
                raise ValueError(f"{path}: HTTP {response.status_code}")
            with open(path + ".new", "wb") as f:
                for chunk in response.iter_content(2048):
                    f.write(chunk)
        finally:
            response.close()
        if sha256_of(path + ".new") != info["files"][path][1]:
            raise ValueError(f"{path} didn't arrive complete")
    with open(UPDATE_LIST + ".tmp", "w") as f:
        f.write("\n".join(changed))
    os.sync()
    os.rename(UPDATE_LIST + ".tmp", UPDATE_LIST)  # from here on boot.py finishes the job
    os.sync()

def update_after_restart():
    """Second half of the dashboard's Install button. Always ends in a restart."""
    microcontroller.nvm[UPDATE_FLAG] = 255  # one try, so a problem can't repeat forever
    display_message(["Updating"], [24])
    try:
        for leftover in (UPDATE_LIST + ".tmp",):
            try:
                os.remove(leftover)
            except OSError:
                pass
        if not ensure_network():
            raise ValueError("no WiFi")
        install_update()
        saved.pop("update_problem", None)
    except Exception as e:
        print(f"Update failed: {e}")
        saved["update_problem"] = f"The update didn't work: {e}. Your ticker still runs version {VERSION}."
    save_all()
    microcontroller.reset()

# ========= Graph Drawing Functions =========
GREEN = 0x00FF00
RED = 0xFF0000

def draw_price_history_graph(prices, symbol, graph_color=GREEN):
    """
    Draw a filled area graph in classic stock ticker style.
    For each x-coordinate from 0 to 63, interpolate a normalized price value
    using your historical data, then draw a vertical rectangle from that y to the bottom.
    Returns (display group, list of the 64 bar heights), or None if it can't be drawn.
    """
    print(f"Drawing filled area graph for {symbol}...")
    if not prices:
        print(f"No price history data for {symbol}")
        return None

    try:
        # Extract closing price values from historical data
        values = [float(price[1]) for price in prices]
        min_val = min(values)
        max_val = max(values)
        if min_val == max_val:
            normalized_values = [0.5] * len(values)
        else:
            normalized_values = [(v - min_val) / (max_val - min_val) for v in values]
        # Apply smoothing to the normalized data with a window size of 5 (adjustable)
        smoothed_values = smooth_data(normalized_values, window=5)
    except Exception as e:
        print(f"Error processing data for {symbol}: {e}")
        return None

    n = len(smoothed_values)
    if n < 2:
        return None

    graph_group = displayio.Group()
    drawn_color = panel_color(graph_color)
    heights = []  # sent to the dashboard so it can show the same graph
    # For every x coordinate from 0 to 63, interpolate a y coordinate based on the smoothed data.
    for x in range(64):
        t = (x / 63) * (n - 1)
        i = int(t)
        # Linear interpolation between data points
        if i >= n - 1:
            interp_val = smoothed_values[-1]
        else:
            frac = t - i
            interp_val = smoothed_values[i] * (1 - frac) + smoothed_values[i + 1] * frac
        y = int(63 - (interp_val * GRAPH_HEIGHT))
        height = 63 - y + 1
        r = Rect(x, y, 1, height, fill=drawn_color)
        graph_group.append(r)
        heights.append(height)
    print(f"Filled area graph for {symbol} drawn successfully.")
    return graph_group, heights


CHAR_WIDTH = 6        # terminalio.FONT is 6 px per character
MAX_TEXT_CHARS = 64 // CHAR_WIDTH  # 10 characters fit across the matrix

def format_price(price):
    """
    Format a USD price so it fits on the 64 px matrix (10 characters) and
    still shows something meaningful for coins worth less than a cent.
    The font never changes size; only the number of digits shown does.
      97123.45  -> $97123.45     0.5123     -> $0.5123
      0.001234  -> $0.001234     0.00001234 -> $0.0000123
      0.00000012 -> $0.0000001   (cut to fit, 1 digit left)
      0.000000001 -> <$0.000001  (too small to show any digit)
    """
    if price <= 0:
        return "$0.00"
    if price >= 1:
        text = "$%.2f" % price
        if len(text) > MAX_TEXT_CHARS:
            text = "$%.0f" % price  # drop cents on very large prices
        return text
    # Count the zeros after the decimal point, then keep a few significant digits
    zeros = 0
    p = price
    while p < 0.1 and zeros < 20:
        p *= 10
        zeros += 1
    # Cut to fit: drop significant digits until the text fits the width
    for sig_digits in (4, 3, 2, 1):
        text = ("$%." + str(zeros + sig_digits) + "f") % price
        if len(text) <= MAX_TEXT_CHARS:
            return text
    # Not even one digit fits, so say "less than" the smallest price that
    # can be shown, e.g. <$0.000001 (showing $0.0000000 would look like zero)
    return "<$0." + "0" * (MAX_TEXT_CHARS - 5) + "1"

def format_change(change):
    """24h change like '+1.2%'; drop the decimal for big moves so it stays short."""
    if abs(change) >= 100:
        return "%+.0f%%" % change
    return "%+.1f%%" % change

def update_display(symbol, current, history):
    global panel_message
    print(f"Updating display for {symbol}...")
    price_val = current.get("price", 0)
    change_val = current.get("change", 0)
    change_color = GREEN if change_val >= 0 else RED
    # By default the graph uses the same colour as the 24h change text (green
    # up, red down); the Settings page can turn that off to keep it green
    graph_color = change_color if settings["graph_follows_change"] else GREEN
    cached = last_displayed_graphs.get(symbol)
    # Reuse the cached screen only if the graph AND the price text are unchanged.
    # (Prices update more often than the hourly history, so checking just the
    # history used to leave a stale price on screen for up to an hour.)
    if (cached and cached["history"] is history and cached["color"] == graph_color
            and cached["look"] == look
            and cached["price"] == price_val and cached["change"] == change_val):
        print(f"No changes in data for {symbol}. Updating display focus.")
        display.root_group = cached["group"]
        panel_message = []
        return True

    change_text = format_change(change_val)
    graph = draw_price_history_graph(history, symbol, graph_color)
    if not graph:
        # Never show a coin without its graph: leave the screen as it is
        print(f"No graph for {symbol} yet, skipping it for now.")
        return False
    graph_group, heights = graph
    # Normal case (symbol of 4 characters or less): same layout as before,
    # with the change at x=24. Longer symbols push the change right so they
    # don't overlap it; if there isn't room, the change sits against the right
    # edge and the symbol is trimmed to the space left.
    change_width = len(change_text) * CHAR_WIDTH
    if len(symbol) <= 4:
        change_x = 24
    else:
        change_x = len(symbol) * CHAR_WIDTH + 2
    change_x = min(change_x, 64 - change_width)
    max_symbol_chars = change_x // CHAR_WIDTH
    symbol_label = label.Label(terminalio.FONT, text=symbol[:max_symbol_chars], color=panel_color(0xFFFFFF), x=0, y=8)
    change_label = label.Label(terminalio.FONT, text=change_text, color=panel_color(change_color), x=change_x, y=8)
    price_label = label.Label(terminalio.FONT, text=format_price(price_val), color=panel_color(0xFFFFFF), x=0, y=24)
    display_group = displayio.Group()
    display_group.append(symbol_label)
    display_group.append(change_label)
    display_group.append(price_label)
    display_group.append(graph_group)
    display.root_group = display_group
    panel_message = []
    last_displayed_graphs[symbol] = {"group": display_group, "history": history,
                                     "price": price_val, "change": change_val,
                                     "color": graph_color, "heights": heights,
                                     "look": look}
    print(f"Display updated for {symbol}.")
    return True

def graph_due(sym):
    """True if this coin's graph has never been downloaded or is over an hour old."""
    last = hist_last_updated.get(sym)
    return last is None or time.monotonic() - last >= HIST_UPDATE_INTERVAL

def download_one_due_graph():
    """
    Download at most one graph that is due (still hourly per coin, so the
    number of CoinGecko calls is unchanged). Returns True if it tried one.
    Called while a complete coin is on screen, so slow or rate-limited
    downloads never leave the panel stuck on a loading screen.
    """
    for sym in list(CRYPTO_SYMBOLS):
        if sym in latest_prices and graph_due(sym):
            history = fetch_price_history(sym)
            if sym in CRYPTO_SYMBOLS:  # skip coins removed during the download
                latest_history[sym] = history
            return True
    return False

def coin_ready(sym):
    """A coin is shown only when it has both a price and a graph."""
    return sym in latest_prices and len(latest_history.get(sym) or []) >= 2

def show_next_coin(step=1):
    """
    Put the next coin (step=1) or the previous one (step=-1) on the panel,
    skipping coins that aren't ready. Used by the rotation and by the
    dashboard's Prev/Next buttons. Returns the coin shown, or None (leaving
    the panel as it is) if no coin is ready.
    """
    global last_shown_sym, shown_at
    coins = list(CRYPTO_SYMBOLS)
    count = len(coins)
    if last_shown_sym in coins:
        index = coins.index(last_shown_sym)
    else:
        index = -1 if step > 0 else 0  # so the first step lands on the first / last coin
    for _ in range(count):
        index = (index + step) % count
        sym = coins[index]
        if coin_ready(sym) and update_display(sym, latest_prices[sym], latest_history[sym]):
            last_shown_sym = sym
            shown_at = time.monotonic()
            return sym
    return None

def redraw_current_coin():
    """Redraw the coin on the panel after a setting changed how it looks."""
    if not panel_message and last_shown_sym in CRYPTO_SYMBOLS and coin_ready(last_shown_sym):
        update_display(last_shown_sym, latest_prices[last_shown_sym], latest_history[last_shown_sym])

def leave_panel(symbol):
    """
    If this coin is on the panel, move on to another one. Called just before a
    coin is removed or its ID changes, so the old one doesn't stay on screen.
    """
    global last_shown_sym
    if panel_message or symbol != last_shown_sym:
        return
    if show_next_coin(1) in (None, symbol):
        # No other coin is ready
        last_shown_sym = None
        display_message(["Waiting", "for data"], [16, 32])

# ========= WiFi Setup From a Phone =========
def scan_networks():
    """Names of the WiFi networks in range, strongest first."""
    found = {}
    try:
        for network in wifi.radio.start_scanning_networks():
            if network.ssid:
                found[network.ssid] = max(network.rssi, found.get(network.ssid, -999))
    except Exception as e:
        print(f"WiFi scan failed: {e}")
    finally:
        wifi.radio.stop_scanning_networks()
    return sorted(found, key=lambda name: -found[name])[:20]

def dns_reply(query, address):
    """
    Answer any "where is this website?" question with the board's own address.
    That is what makes a phone open the setup page by itself.
    """
    end = 12
    while query[end]:  # skip the name, stored as length + letters
        end += query[end] + 1
    end += 5           # its closing zero, the type and the class
    wants_ipv4 = query[end - 4] == 0 and query[end - 3] == 1
    reply = bytes(query[:2]) + b"\x84\x00\x00\x01\x00" + (b"\x01" if wants_ipv4 else b"\x00") + b"\x00\x00\x00\x00"
    reply += bytes(query[12:end])
    if wants_ipv4:
        reply += b"\xc0\x0c\x00\x01\x00\x01\x00\x00\x00\x05\x00\x04" + bytes(int(n) for n in address.split("."))
    return reply

def wifi_problem(error):
    """Explain a failed WiFi connection in words that help."""
    text = str(error).lower()
    if "auth" in text or "password" in text:
        return "That password didn't work. Check it and try again."
    if "no network" in text:
        return "The ticker couldn't find that network. It can only use 2.4 GHz WiFi."
    return f"The ticker couldn't connect ({error}). Check the password and try again."

def new_hotspot_password():
    """
    10 random characters, which is what fits on one line of the panel. No 0/o or
    1/i/l, which look alike there, and no capitals, which are a nuisance on a phone.
    """
    letters = "abcdefghjkmnpqrstuvwxyz23456789"
    password = ""
    while len(password) < MAX_TEXT_CHARS:
        number = os.urandom(1)[0]
        if number < 248:  # 8 x 31, so that every character is equally likely
            password += letters[number % 31]
    return password

def run_wifi_setup():
    """
    Start a WiFi hotspot with a page to choose your network and type its
    password, for a board that can't get online. Its name and password are on
    the panel. Returns once the board is connected. A saved network is retried
    now and then, for when the router was only slow to start.
    """
    make_pool()
    networks = scan_networks()
    hotspot = "Ticker-" + ("%02X%02X" % tuple(wifi.radio.mac_address[-2:]))[-3:]  # 10 characters fit the panel
    # Every setup gets its own random password, but it stays the same until the
    # board is online, so a restart doesn't throw out someone who is typing it
    if not saved.get("hotspot_password"):
        saved["hotspot_password"] = new_hotspot_password()
        save_all()
    hotspot_password = saved["hotspot_password"]
    wifi.radio.start_ap(hotspot, hotspot_password)
    try:
        wifi.radio.start_dhcp_ap()  # hands addresses to phones
    except Exception as e:
        print(f"DHCP already running: {e}")
    for _ in range(20):
        if wifi.radio.ipv4_address_ap:
            break
        time.sleep(0.1)
    address = str(wifi.radio.ipv4_address_ap)
    print(f"WiFi setup: hotspot {hotspot}, page http://{address}")

    # What the page shows: "waiting", "connecting", "failed" or "connected"
    progress = {"status": "waiting", "message": "", "networks": networks}
    chosen = []  # the network and password typed on the page
    last_request = [time.monotonic()]

    server = Server(pool, debug=False)

    @server.route("/")
    def setup_page(request):
        last_request[0] = time.monotonic()
        if request.headers.get("Host") not in (address, address + ":80"):
            return Redirect(request, f"http://{address}/")
        return Response(request, get_page("setup.html"), content_type="text/html")

    @server.route("/api/wifi", methods=["GET"])
    def setup_progress(request):
        last_request[0] = time.monotonic()
        if progress["status"] == "connected":
            progress["seen"] = True
        return Response(request, json.dumps(progress), content_type="application/json")

    @server.route("/api/wifi", methods=["POST"])
    def setup_choose(request):
        last_request[0] = time.monotonic()
        origin = request.headers.get("Origin")
        if request.headers.get("Host") not in (address, address + ":80") or origin not in (None, f"http://{address}"):
            return json_error(request, "Use the board's own address", FORBIDDEN_403)
        try:
            data = json.loads(request.body.decode("utf-8"))
            name, password = data["ssid"], data["password"]
            if not isinstance(name, str) or not 1 <= len(name.encode("utf-8")) <= 32:
                raise ValueError("Choose a network")
            if not isinstance(password, str) or (password and not 8 <= len(password.encode("utf-8")) <= 64):
                raise ValueError("A WiFi password has 8 to 63 characters")
        except ValueError as e:
            return json_error(request, str(e) or "Not understood", BAD_REQUEST_400)
        except Exception:
            return json_error(request, "Choose a network", BAD_REQUEST_400)
        chosen[:] = [name, password]
        progress["status"] = "connecting"
        progress["message"] = ""
        return Response(request, json.dumps(progress), content_type="application/json")

    @server.route("/....")
    def setup_other(request):
        """Phones test for internet by opening some page; send them to ours."""
        return Redirect(request, f"http://{address}/")

    server.start(address, 80)
    dns = None
    try:
        dns = pool.socket(pool.AF_INET, pool.SOCK_DGRAM)
        dns.settimeout(0)
        dns.bind((address, 53))
    except Exception as e:
        print(f"The setup page won't open by itself: {e}")
        dns = None
    question = bytearray(512)
    phone_seen = None   # when a phone on the hotspot last looked up a name
    was_joined = None   # None = draw the screen again
    show_password = True
    next_screen = 0
    setup_began = time.monotonic()
    next_note = setup_began
    connected_at = None
    try:
        while True:
            if time.monotonic() >= next_note:
                # If the board ever stops here, the console shows when, and why it started
                next_note += 10
                print(f"WiFi setup: {int(time.monotonic() - setup_began)} s, free memory {gc.mem_free()}, started by {started_by}")
            # How to join, and (for phones that don't open the page) where to go
            now = time.monotonic()
            joined = phone_seen is not None and now - phone_seen < 60
            if connected_at is None and (joined != was_joined or now >= next_screen):
                show_password = not show_password if joined == was_joined else not joined
                was_joined = joined
                times = SETUP_JOINED_TIMES if joined else (SETUP_PASSWORD_TIME, SETUP_ADDRESS_TIME)
                next_screen = now + times[0 if show_password else 1]
                if show_password:
                    display_message(["Join WiFi", hotspot, "Password", hotspot_password], [6, 21, 40, 55])
                else:
                    numbers = address.split(".")
                    display_message(["Then open", f"{numbers[0]}.{numbers[1]}.", f"{numbers[2]}.{numbers[3]}"], [6, 27, 42])
            if dns:
                try:
                    size, sender = dns.recvfrom_into(question)
                    phone_seen = now
                    dns.sendto(dns_reply(memoryview(question)[:size], address), sender)
                except OSError:
                    pass  # no question waiting
                except Exception as e:
                    print(f"Odd DNS question ignored: {e}")
            try:
                server.poll()
            except Exception as e:
                print(f"Setup page error: {e}")
            now = time.monotonic()
            if connected_at is not None:
                # Give the phone a moment to show that it worked
                if now - connected_at > (3 if progress.get("seen") else 15):
                    return
            elif chosen:
                name, password = chosen
                chosen.clear()
                display_message(["Connecting"], [24])
                was_joined = None
                try:
                    wifi.radio.connect(name, password)
                    saved["ssid"], saved["password"] = name, password
                    progress["saved"] = save_all()
                    progress["address"] = str(wifi.radio.ipv4_address)
                    progress["status"] = "connected"
                    connected_at = time.monotonic()
                    display_message(["Connected"], [24])
                except Exception as e:
                    log_error(f"WiFi setup, connect to {name} failed: {e}")
                    progress["status"] = "failed"
                    progress["message"] = wifi_problem(e)
                last_request[0] = time.monotonic()
            elif saved_networks() and now - last_request[0] > SETUP_RETRY:
                if connect_saved_wifi():
                    return
                last_request[0] = time.monotonic()
            time.sleep(0.02)
    finally:
        if dns:
            dns.close()
        try:
            server.stop()
        except Exception as e:
            print(f"Setup page stop failed (continuing): {e}")
        wifi.radio.stop_ap()

# ========= Startup =========
display_message(["Connecting"], [24])
print(f"CryptoTicker {VERSION}")

if microcontroller.nvm[UPDATE_FLAG] == 2 and bytes(microcontroller.nvm[0:4]) == NVM_MARK:
    update_after_restart()

while not ensure_network():
    # A router that is still starting up gets a few chances before the hotspot
    if saved_networks():
        display_message(["No WiFi", "Retrying"], [16, 32])
        time.sleep(10)
        if ensure_network():
            break
        time.sleep(20)
        if ensure_network():
            break
    if HTTPSERVER_AVAILABLE:
        try:
            run_wifi_setup()
        except Exception as e:
            log_error(f"WiFi setup failed: {e}")
            time.sleep(5)

if saved.pop("hotspot_password", None):
    save_all()  # online now, so the next setup gets a new password

ip_parts = str(wifi.radio.ipv4_address).split(".")
display_message(["Dashboard", f"{ip_parts[0]}.{ip_parts[1]}.", f"{ip_parts[2]}.{ip_parts[3]}"], [8, 27, 42])
wait_and_poll(8)
display_message(["Loading"], [24])

# ========= Main Loop (Data Fetch & Display Update) =========
while True:
    try:
        gc.collect()
        print(f"Free memory: {gc.mem_free()} bytes")
        if not monitor_wifi_connection():
            display_message(["No WiFi", "Retrying"], [16, 32])
            time.sleep(30)
            continue
        log_signal_strength()
        
        # Handle web server requests (polling)
        poll_web_server()

        current_time = time.monotonic()
        if refresh_requested or current_time >= next_fetch_at:
            print("Fetching new data..." + (" (requested from dashboard)" if refresh_requested else ""))
            refresh_requested = False
            new_prices = fetch_crypto_prices()
            if new_prices is None:
                # Keep showing the last good prices and try again in a minute
                # instead of wiping the screen and hammering the API every loop
                next_fetch_at = current_time + FETCH_RETRY_DELAY
                fetch_ok = False
            else:
                for sym, info in new_prices.items():
                    if sym in CRYPTO_SYMBOLS:  # skip coins removed during a retry wait
                        latest_prices[sym] = info
                next_fetch_at = current_time + price_interval()
                last_price_fetch_ok = time.monotonic()
                fetch_ok = True
            fetch_count += 1  # lets the dashboard see that the fetch finished
            last_price_fetch_attempt = time.monotonic()
            # A Refresh pressed while this fetch was waiting out a rate limit is
            # answered by this fetch; don't immediately start another one
            refresh_requested = False
            print("Data fetch completed.")
        shown = 0
        # One round of the coins. Each step carries on from the coin that is on
        # the panel at that moment, so Prev/Next and breaking out early for a
        # price fetch never lose the place in the list.
        for _ in range(len(CRYPTO_SYMBOLS)):
            sym = show_next_coin(1)
            if sym is None:
                break  # no coin has both a price and a graph yet
            print(f"Displaying {sym}...")
            shown += 1
            # While this complete coin is on screen, download the next graph that
            # is due (a new coin, or one over an hour old). Then show this coin
            # for the rest of its time, polling the web server meanwhile.
            # A dashboard Refresh cuts the wait short so the fetch starts now.
            if not download_one_due_graph() and time.monotonic() >= next_update_check:
                check_for_update()
            wait_for_coin_turn()
            print(f"Finished displaying {last_shown_sym}. Cycling to the next coin...")
            if refresh_requested or time.monotonic() >= next_fetch_at:
                break  # prices are due: fetch now instead of after the whole list
        if shown == 0 and not refresh_requested:
            # No coin has both a price and a graph yet (e.g. right after boot).
            # Say what we're waiting for, and download graphs one at a time.
            if latest_prices and any(graph_due(s) for s in latest_prices if s in CRYPTO_SYMBOLS):
                display_message(["Loading", "graphs"], [16, 32])
                download_one_due_graph()
            else:
                # Nothing to show and nothing to download (first fetch failed or
                # no coins tracked). Wait so the loop doesn't spin and spam CoinGecko.
                display_message(["Waiting", "for data"], [16, 32])
                wait_and_poll(30, stop_on_refresh=True)
    except Exception as e:
        print(f"Error in main loop: {e}")
        time.sleep(5)
