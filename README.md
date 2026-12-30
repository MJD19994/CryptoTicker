# Crypto Tracker for Adafruit Matrix Portal S3

A CircuitPython application that displays cryptocurrency prices and 30-day price history graphs on a 64x64 RGB matrix panel, with a responsive web dashboard for managing tracked coins.

## Features

- **Matrix Display**: Real-time cryptocurrency price display with beautiful line graphs
- **Automatic Cycling**: Cycles through tracked coins every 30 seconds (adjustable)
- **Web Dashboard**: Responsive web GUI that shows what's on the panel, with Prev/Next buttons, adding/removing coins and current prices
- **Settings Page**: Change the graph color, time per coin and price interval from the browser
- **30-Day History**: Fetches and displays historical price data from CoinGecko API
- **Price Alerts**: 24-hour percentage change indicators (green for gains, red for losses)
- **Persistent Configuration**: Coin selections and settings saved on the board
- **Auto-Reconnect**: Automatic WiFi reconnection on connection loss
- **Responsive Design**: Web dashboard works on desktop, tablet, and mobile devices

## Hardware Requirements

- Adafruit Matrix Portal S3
- 64x64 RGB LED Matrix Panel
- USB-C power adapter
- WiFi network connectivity

## Installation

1. [Install CircuitPython 9.2.7+ on your Matrix Portal S3](https://learn.adafruit.com/adafruit-matrixportal-s3/install-circuitpython) (Tested with 10.1.3 & 9.2.7)
2. Download the Adafruit CircuitPython library bundle
3. Copy required libraries to `/lib`:
   - `adafruit_httpserver/` (all modules)
   - `adafruit_requests.mpy`
   - `adafruit_ntp.mpy`
   - `adafruit_display_text/` (label module)
4. Place these files on the root of your device:
   - `code.py`
   - `dashboard.html`
   - `settings.toml` (update with your WiFi credentials)
   - `coin_config.txt`

## Configuration

### WiFi Setup (`settings.toml`)

```toml
CIRCUITPY_WIFI_SSID = "Your WiFi SSID"
CIRCUITPY_WIFI_PASSWORD = "Your WiFi Password"

# Optional: CircuitPython Web API (on port 8080)
CIRCUITPY_WEB_API_PASSWORD = "passw0rd"
CIRCUITPY_WEB_API_PORT = 8080
```

### Tracked Coins (`coin_config.txt`)

Format: `SYMBOL, coingecko_id`

Example (default):
```
BTC, bitcoin
ETH, ethereum
DOGE, dogecoin
XRP, ripple
```

**Common coin ID examples** (search [CoinGecko](https://www.coingecko.com) to find more IDs):
- Bitcoin: `bitcoin`
- Ethereum: `ethereum`
- Cardano: `cardano`
- Solana: `solana`
- Polkadot: `polkadot`
- Litecoin: `litecoin`
- Uniswap: `uniswap`
- Aave: `aave`
- Yearn Finance: `yearn-finance`
- Monero: `monero`
- Chainlink: `chainlink`
- Cosmos: `cosmos`

## Usage

1. **Power on the device** - It will connect to WiFi automatically
2. **View on Matrix** - Prices cycle through automatically (every 30 seconds by default)
3. **Access Dashboard** - Open your browser and go to `http://<device_ip>`
   - Find your device IP in the serial console output
   - Default: `http://192.168.1.218` (may vary on your network)

### Dashboard Features

- **Panel View**: Shows what the matrix is showing right now
- **Prev / Next**: Switch the matrix to another coin right away (coins whose graph hasn't loaded yet are skipped)
- **Add a Coin**: Enter symbol (e.g., BTC) and CoinGecko ID (e.g., bitcoin)
- **Remove Coin**: Click the × next to any tracked coin
- **Refresh Prices**: Manually fetch latest price data
- **Settings** (saved to `display_settings.json` on the board):

| Setting | Default | Range |
| --- | --- | --- |
| Graph follows 24h color (off = always green) | On | On / Off |
| Time on each coin | 30 seconds | 10 to 120 seconds |
| Get new prices every | 8 minutes | 5 to 60 minutes |

The board can't save coins or settings while it's plugged into a computer. The dashboard warns you when that happens.

<img width="418" height="853" alt="Screenshot 2026-02-25 201215" src="https://github.com/user-attachments/assets/623a4a8c-6bec-408c-a805-6dec2594155a" />

## API Endpoints

The web server provides JSON API endpoints:

- `GET /api/coins` - Get list of tracked coins
- `POST /api/coins` - Add a new coin
  - Body: `{"symbol": "BTC", "id": "bitcoin"}`
- `DELETE /api/coins/<symbol>` - Remove a coin
- `GET /api/prices` - Get current prices and 24h changes
- `POST /api/refresh` - Fetch new prices now
- `GET /api/state` - Everything the dashboard shows: coins, prices, settings and what's on the panel
- `POST /api/show` - Switch the panel to the next or previous coin
  - Body: `{"step": 1}` or `{"step": -1}`
- `POST /api/settings` - Change one or more settings
  - Body: `{"graph_follows_change": true, "seconds_per_coin": 30, "price_minutes": 8}`

## Data Source

Price data is fetched from the **CoinGecko API** (free tier, no API key required).

- Current prices updated every 8 minutes (adjustable in Settings)
- 30-day historical data updated once an hour per coin
- Rate limiting: ~5 requests per minute recommended

## Performance Notes

- Memory usage: ~2MB available for heap
- Display refresh: 30 second intervals per coin (adjustable in Settings)
- Web server polling: 0.1 second intervals during display
- Matrix update rate: 125 Hz (built-in)

## Troubleshooting

**"Site unreachable"**
- Check IP address in serial console
- Ensure device is connected to WiFi
- Try `http://192.168.1.218` (adjust IP for your network)

**"Read-only filesystem" errors**
- Disconnect USB cable from computer
- The filesystem becomes read-only when connected to CircuitPython editor

**Missing prices**
- Check internet connectivity
- May be rate-limited by CoinGecko API
- Wait a few minutes before retrying

**Can't find a coin's CoinGecko ID**
- Go to https://www.coingecko.com and search for the coin
- The URL slug is the CoinGecko ID (e.g., `coingecko.com/cryptocurrencies/**cardano**` → use `cardano`)
- Add it to `coin_config.txt` with format: `SYMBOL, coingecko_id` (one coin per line)
- Wait a few minutes before retrying

**Matrix not displaying**
- Verify GPIO pin configuration matches your setup
- Check RGB matrix panel connections
- See pin assignments in `code.py` lines 71-84

### CircuitPython Version Compatibility

This project is compatible with **CircuitPython 9.x and 10.x**. Tested with CircuitPython 10.1.3 and 9.2.7. If you encounter issues, try a stable release from [circuitpython.org/downloads](https://circuitpython.org/downloads/).

## Project Structure

```
├── code.py                 # Main application
├── dashboard.html          # Web GUI (separate from code)
├── coin_config.txt         # Tracked coins configuration
├── settings.toml           # WiFi and system settings
├── lib/                    # Adafruit libraries
│   ├── adafruit_httpserver/
│   ├── adafruit_requests.mpy
│   ├── adafruit_ntp.mpy
│   └── adafruit_display_text/
└── README.md              # This file
```

## Development

### Key Functions

- `fetch_crypto_prices()` - Get current prices from CoinGecko
- `fetch_price_history()` - Get 30-day historical data
- `draw_price_history_graph()` - Render graph on matrix
- `update_display()` - Update matrix with coin data
- `setup_web_server()` - Initialize HTTP server with routes
- `get_html_dashboard()` - Load web GUI from dashboard.html

### Customization Ideas

- Change coins displayed with coin_config.txt
- Change the default settings (DEFAULT_SETTINGS in code.py)
- Adjust graph height (GRAPH_HEIGHT variable)
- Customize web dashboard colors in dashboard.html
- Add price alerts or notifications

## License

MIT License - Feel free to modify and distribute

## Credits

Built with:
- [CircuitPython](https://circuitpython.org/)
- [Adafruit Libraries](https://github.com/adafruit)
- [CoinGecko API](https://www.coingecko.com/api)

## Support

For issues, questions, or contributions, please open an issue on GitHub.

---

**Happy tracking! 📊💰**




