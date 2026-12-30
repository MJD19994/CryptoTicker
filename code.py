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
from adafruit_ntp import NTP
from adafruit_display_text import label
from adafruit_display_shapes.line import Line
from adafruit_display_shapes.rect import Rect  # Required for our filled-graph drawing

# Try to import httpserver, but make it optional
try:
    from adafruit_httpserver import (
        Server, Request, Response,
        BAD_REQUEST_400, FORBIDDEN_403, NOT_FOUND_404, SERVICE_UNAVAILABLE_503,
    )
    HTTPSERVER_AVAILABLE = True
except ImportError:
    HTTPSERVER_AVAILABLE = False
    print("Warning: adafruit_httpserver not available. Web GUI will be disabled.")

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
SETTINGS_FILE = "display_settings.json"  # Where the dashboard's Settings page is saved

# Settings that can be changed on the dashboard's Settings page. These are the
# defaults; saved values are loaded from SETTINGS_FILE at startup.
DEFAULT_SETTINGS = {
    "graph_follows_change": True,  # graph is green/red like the 24h change; False = always green
    "seconds_per_coin": 30,        # how long each coin stays on the panel
    "price_minutes": 8,            # fetch new prices this often
}
# Lowest and highest value allowed for each number setting. The price minimum
# keeps the free CoinGecko API from rate limiting us.
SETTING_LIMITS = {"seconds_per_coin": (10, 120), "price_minutes": (5, 60)}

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
hist_last_updated = {}       # Records when historical data was last updated per coin
pool = None                  # Socket pool (created after WiFi connects)
requests = None              # HTTP requests session (created after WiFi connects)

# ========= Coin Configuration =============
def load_tracked_coins():
    """
    Attempt to load a configuration file "coin_config.txt" that defines which coins to track.
    Each non-blank, non-comment line should have two comma-separated values: SYMBOL, COIN_ID.
    For example, a line might read: BTC, bitcoin
    If the file cannot be read, a default dictionary is returned.
    """
    try:
        with open("coin_config.txt", "r") as f:
            lines = f.readlines()
        coins = {}
        for line in lines:
            line = line.strip()
            if line and not line.startswith("#"):
                parts = line.split(',')
                if len(parts) == 2:
                    symbol = parts[0].strip()
                    coin_id = parts[1].strip()
                    coins[symbol] = coin_id
        if coins:
            print("Loaded tracked coins:", coins)
            return coins
    except Exception as e:
        print("Could not load coin_config.txt, using default coins. Error:", e)
    return {"BTC": "bitcoin", "ETH": "ethereum", "XRP": "ripple"}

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
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise ValueError(f"{name} must be true or false")
        else:
            low, high = SETTING_LIMITS[name]
            # True/False count as numbers in Python, so rule them out first
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise ValueError(f"{name} must be a whole number from {low} to {high}")
        checked[name] = value
    return checked

def load_settings():
    """Read SETTINGS_FILE. Anything missing or invalid falls back to its default."""
    loaded = dict(DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_FILE, "r") as f:
            data = json.loads(f.read())
        for name in DEFAULT_SETTINGS:
            if name in data:
                try:
                    loaded.update(check_settings({name: data[name]}))
                except ValueError as e:
                    print("Ignoring saved setting:", e)
    except Exception as e:
        print("No saved settings, using defaults:", e)
    print("Settings:", loaded)
    return loaded

settings = load_settings()

def price_interval():
    """Seconds between price fetches."""
    return settings["price_minutes"] * 60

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
ssid = os.getenv("CIRCUITPY_WIFI_SSID")
password = os.getenv("CIRCUITPY_WIFI_PASSWORD")

def display_message(messages, y_positions):
    global panel_message
    display_group = displayio.Group()
    for index, message in enumerate(messages):
        message_label = label.Label(terminalio.FONT, text=message, color=0xFFFFFF, x=0, y=y_positions[index])
        display_group.append(message_label)
    display.root_group = display_group
    panel_message = messages

# ========= HTML Dashboard =========
def get_html_dashboard():
    """Load and return the HTML dashboard from file."""
    try:
        with open("dashboard.html", "r") as f:
            return f.read()
    except Exception as e:
        print(f"Error loading dashboard.html: {e}")
        return "<h1>Error loading dashboard</h1>"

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
    :80) or its .local name. A web page can point its own domain name at the
    board's IP ("DNS rebinding"); its requests then carry that domain as the
    Host, so checking Host stops it reading or changing anything.
    """
    host = (host or "").lower()
    allowed = []
    if server_ip:
        allowed += [server_ip, server_ip + ":80"]
    try:
        name = str(wifi.radio.hostname).lower() + ".local"
        allowed += [name, name + ":80"]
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
            html = get_html_dashboard()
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
            message = "Saved"
            # Skip the write if nothing changed, unless an earlier save failed
            if (settings != old or not settings_saved) and not save_settings():
                message += SAVE_FAILED_NOTE
            return state_response(request, message)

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
                if not save_coin_config():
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
                if not save_coin_config():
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

def wait_and_poll(seconds, stop_on_refresh=False):
    """
    Sleep for 'seconds' while keeping the web dashboard responsive.
    With stop_on_refresh=True, return early if the dashboard asked for a refresh.
    """
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        poll_web_server()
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
        if refresh_requested or panel_message:
            return
        time.sleep(0.1)

# CircuitPython can't write its own files while a computer has the
# CIRCUITPY drive mounted over USB, so changes then last only until a restart
SAVE_FAILED_NOTE = (". This works now, but it will be lost when the board restarts, "
                    "because the board can't save while it's plugged into a computer.")

def save_coin_config():
    """Save current coin configuration to coin_config.txt"""
    try:
        with open("coin_config.txt", "w") as f:
            for symbol, coin_id in CRYPTO_SYMBOLS.items():
                f.write(f"{symbol}, {coin_id}\n")
        print("Coin configuration saved to coin_config.txt")
        return True
    except Exception as e:
        print(f"Error saving coin config: {e}")
        return False

settings_saved = True  # False while SETTINGS_FILE is behind the settings in use

def save_settings():
    """Save the current settings to SETTINGS_FILE. Returns True if it worked."""
    global settings_saved
    try:
        with open(SETTINGS_FILE, "w") as f:
            f.write(json.dumps(settings))
        print("Settings saved:", settings)
        settings_saved = True
    except Exception as e:
        print(f"Error saving settings: {e}")
        settings_saved = False
    return settings_saved


# ========= Network Context & Time Synchronization =========
time_synced = False

def synchronize_time():
    for attempt in range(3):
        try:
            print("Attempting to synchronize time via NTP...")
            ntp = NTP(pool, server="time.google.com")
            rtc.RTC().datetime = ntp.datetime
            print(f"System time synchronized: {time.localtime()}")
            return True
        except Exception as e:
            msg = f"NTP sync attempt {attempt+1} failed: {e}"
            print(msg)
            time.sleep(5)
    print("Failed to synchronize time after 3 attempts.")
    return False

# ========= Extra Helper Functions =========
def log_error(error_str):
    lt = time.localtime()
    timestamp = f"{lt.tm_year}-{lt.tm_mon:02d}-{lt.tm_mday:02d} {lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}"
    try:
        with open("error_log.txt", "a") as logfile:
            logfile.write(f"[{timestamp}] {error_str}\n")
    except Exception as e:
        print(f"File logging failed: {e}")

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

def ensure_network():
    """
    Make sure WiFi is up and everything that depends on it exists.
    Safe to call every loop: each step only runs when it is still missing,
    so a board that booted without WiFi recovers once the network returns.
    Returns True when the network is usable.
    """
    global pool, requests, time_synced
    if not wifi.radio.connected:
        try:
            print(f"Connecting to WiFi SSID: {ssid}")
            wifi.radio.connect(ssid, password)
            print(f"Connected! IP address: {wifi.radio.ipv4_address}")
        except Exception as e:
            log_error(f"WiFi connect failed: {e}")
            return False
    if pool is None:
        # Created once; the pool stays valid across reconnects
        pool = socketpool.SocketPool(wifi.radio)
        requests = adafruit_requests.Session(pool, ssl.create_default_context())
    if web_server is None and HTTPSERVER_AVAILABLE:
        setup_web_server()
    start_web_server()  # no-op unless the server isn't running on the current IP
    if not time_synced:
        time_synced = synchronize_time()
    return True

def monitor_wifi_connection():
    """Reconnect if WiFi or internet access was lost. Returns True if online."""
    try:
        if wifi.radio.connected and requests is not None and not verify_internet_connectivity():
            print("Internet access lost. Reconnecting WiFi...")
            wifi.radio.connect(ssid, password)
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
        response = requests.get(url, timeout=15)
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
        response = requests.get(url, timeout=10)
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
        r = Rect(x, y, 1, height, fill=graph_color)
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
    symbol_label = label.Label(terminalio.FONT, text=symbol[:max_symbol_chars], color=0xFFFFFF, x=0, y=8)
    change_label = label.Label(terminalio.FONT, text=change_text, color=change_color, x=change_x, y=8)
    price_label = label.Label(terminalio.FONT, text=format_price(price_val), color=0xFFFFFF, x=0, y=24)
    display_group = displayio.Group()
    display_group.append(symbol_label)
    display_group.append(change_label)
    display_group.append(price_label)
    display_group.append(graph_group)
    display.root_group = display_group
    panel_message = []
    last_displayed_graphs[symbol] = {"group": display_group, "history": history,
                                     "price": price_val, "change": change_val,
                                     "color": graph_color, "heights": heights}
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

# ========= Startup =========
display_message(["Connecting"], [24])
print(f"System time at startup: {time.localtime()}")

try:
    print("Scanning for available WiFi networks...")
    networks = wifi.radio.start_scanning_networks()
    available_networks = [network.ssid for network in networks]
    wifi.radio.stop_scanning_networks()
    print(f"Available networks: {available_networks}")
except Exception as e:
    print(f"WiFi scan failed: {e}")

if ensure_network():
    ip_parts = str(wifi.radio.ipv4_address).split(".")
    display_message(["IP", f"{ip_parts[0]}.{ip_parts[1]}", f"{ip_parts[2]}.{ip_parts[3]}"], [8, 24, 40])
    time.sleep(5)
    display_message(["Loading"], [24])
else:
    # Not fatal any more: the main loop keeps retrying until WiFi is back
    print("Failed to connect to WiFi, will keep retrying")
    display_message(["No WiFi", "Retrying"], [16, 32])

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
            download_one_due_graph()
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
