# CryptoTicker

A crypto price ticker for a 64x64 LED panel. It shows the price, the 24-hour change and a 30-day graph of each coin you choose, and you control it from a web page on your phone or computer.

![The dashboard, showing what is on the panel and the list of coins](docs/dashboard.png)

- **Set up from your phone:** the ticker starts its own WiFi hotspot, so there is no file to edit
- **Live view:** the dashboard shows what is on the panel, with Prev and Next buttons
- **Any coin on CoinGecko:** add and remove coins from the dashboard
- **Night hours:** dim the panel or turn it off at night
- **Updates from the dashboard:** the ticker tells you when there is a new version and installs it when you ask
- **No account needed:** prices come from CoinGecko's free service

## What you need

- **[Adafruit Matrix Portal S3](https://www.adafruit.com/product/5778).** The code only runs on this board. Other ESP32 boards and the Raspberry Pi won't work.
- **A 64x64 RGB LED panel with a HUB75 connector.** P2, P2.5 and P3 panels differ only in size.
- **A 5V power supply that is strong enough for your panel.** Check your panel's own figures; [Waveshare's P3 panel](https://www.waveshare.com/rgb-matrix-p3-64x64.htm), for example, is rated 5V / 4A. Many USB chargers give 2A or less. Turning down the brightness also lowers the power it uses.
- **2.4 GHz WiFi.** The board can't use 5 GHz networks.
- **A USB-C data cable and a computer**, for the first installation only.

## Build it

**64x64 panels need one solder joint.** On the back of the Matrix Portal S3 is a jumper called "Address E Line". Join its middle pad to the pad marked **8** with a blob of solder. Some panels use **16** instead, so check your panel's datasheet. Without this the picture is garbled or half of the panel stays dark.

Then follow Adafruit's guide to [connect the panel's power and plug the board in](https://learn.adafruit.com/adafruit-matrixportal-s3/prep-the-matrixportal).

## Install

1. **Install CircuitPython 10.1.3** with [Adafruit's guide](https://learn.adafruit.com/adafruit-matrixportal-s3/install-circuitpython). Where the guide has you download the newest version, use [this 10.1.3 file](https://downloads.circuitpython.org/bin/adafruit_matrixportal_s3/en_US/adafruit-circuitpython-adafruit_matrixportal_s3-en_US-10.1.3.uf2) instead. **Don't use 11.0.1 for now:** the board kept restarting there during the WiFi setup. Afterwards a drive called `CIRCUITPY` appears on your computer.
2. **Download `CryptoTicker-<version>.zip`** from the [latest release](https://github.com/MJD19994/CryptoTicker/releases/latest) and unzip it.
3. **Copy everything in it to the `CIRCUITPY` drive**, replacing what is there. The libraries are included.
4. **Press the reset button** on the board.

## Connect it to your WiFi

<img src="docs/setup.png" alt="The WiFi setup page on a phone" width="260" align="right">

1. The panel shows the name and password of the ticker's own hotspot, for example `Ticker-4F2`. Join it with your phone.
2. The setup page opens by itself. If it doesn't, open `http://192.168.4.1`.
3. Choose your network, type its password and press **Connect**.
4. The panel shows the address of your dashboard. Go back to your normal WiFi and open that address, or `http://cryptoticker.local`.

If your WiFi changes later, restart the ticker. When it can't find a network it knows, the hotspot comes back.

You can also type your WiFi details into `settings.toml` on the drive instead.

<br clear="right">

## Use the dashboard

**Coins** shows what is on the panel and your list of coins. To add one, type its symbol and its CoinGecko ID. The ID is on the coin's page at [coingecko.com](https://www.coingecko.com), listed as "API ID". A new coin appears on the panel once its graph has loaded.

**Settings:**

| Setting | Default | Range |
| --- | --- | --- |
| Graph follows 24h color (off = always green) | On | On / Off |
| Time on each coin | 30 seconds | 10 to 120 seconds |
| Brightness | 100% | 5 to 100% |
| Night hours | Off | Any start and end; off or dimmed |
| Panel color order | Red, green, blue | All six orders |
| Get new prices every | 8 minutes | 5 to 60 minutes |
| CoinGecko key | None | Optional |

Coins, settings and WiFi details are kept in the board's own memory. They survive restarts and updates.

### Do I need a CoinGecko key?

No, but a free one makes prices more reliable, because without one you share CoinGecko's limits with others. Create a Demo key at [coingecko.com](https://www.coingecko.com/en/api/pricing) and paste it in Settings. It allows 10,000 calls a month, which is enough for 6 coins at the default 8 minutes. The dashboard shows how many calls your settings need.

## Update it

The ticker asks GitHub once a day whether there is a new version. Open **Settings > Updates** to see it, and press **Install** when it suits you. It downloads and checks everything first, so a lost connection leaves the version you have in place. Your coins, settings and WiFi stay. Keep the ticker plugged in until it is back.

If an update needs a newer CircuitPython, the page says so. Don't move to a newer one otherwise. Install it as in step 1 above; you only need to do the WiFi setup again if the ticker asks for it.

## When something is wrong

| Problem | Try this |
| --- | --- |
| The panel is garbled or half dark | Check the Address E solder joint, and whether your panel needs 8 or 16 |
| Colors are wrong | Settings > Panel color order |
| The panel flickers or the board restarts | Use a stronger power supply, or lower the brightness |
| `cryptoticker.local` doesn't open | Use the IP address, which the panel shows for a few seconds after a restart |
| "Use the board's own address" | Open the dashboard by its IP address or `.local` name, not by a name from your router |
| Your network isn't in the list | It may be 5 GHz only. Turn on 2.4 GHz in your router |
| "Loading graphs" for a long time | CoinGecko is limiting requests. Wait a few minutes, or add a key |
| Night hours start at the wrong time | Open the dashboard once from a device in your own time zone |

For anything else, open an [issue](https://github.com/MJD19994/CryptoTicker/issues). Include the version at the bottom of the dashboard and what `http://<ticker's address>/api/log` shows.

## Advanced

**`coin_config.txt`** holds the coins a new ticker starts with, one `SYMBOL, coingecko_id` per line. If you edit it later, press reset, and it replaces the coins from the dashboard.

**Two tickers** on one network: remove the `#` from `TICKER_NAME` in `settings.toml` and give each its own name.

**CircuitPython's file manager** lets you change files over WiFi. It is off, because anyone who knows its password can read every file on the drive. To turn it on, fill in your WiFi details, a password of your own and the port in `settings.toml`. Then open `http://<ticker's address>:8080`, leave the user name empty and type that password. It can't change files while the board is plugged into a computer.

### API

Requests must be addressed to the ticker's IP address or `.local` name.

| Request | Body | What it does |
| --- | --- | --- |
| `GET /api/state` | | Coins, prices, settings, version and what is on the panel |
| `GET /api/prices` | | Prices and 24h changes |
| `GET /api/coins` | | The coins |
| `POST /api/coins` | `{"symbol": "SOL", "id": "solana"}` | Add a coin |
| `DELETE /api/coins/<symbol>` | | Remove a coin |
| `POST /api/show` | `{"step": 1}` or `{"step": -1}` | Next or previous coin |
| `POST /api/refresh` | | Get new prices now |
| `POST /api/settings` | `{"brightness": 40}` | Change one or more settings |
| `POST /api/key` | `{"key": "..."}` | Save a CoinGecko key; empty removes it |
| `POST /api/update` | `{"install": false}` | Look for a new version; `true` installs it |
| `GET /api/log` | | The last 20 problems |

### Files

```
boot.py             Puts updates in place when the board starts
code.py             The ticker
dashboard.html      The dashboard
setup.html          The WiFi setup page
coin_config.txt     Coins to start with
settings.toml       Optional settings
lib/                Adafruit's libraries
tools/              For making a release; not needed on the board
```

### Make a release

1. Change `VERSION` in `code.py`, and `CIRCUITPYTHON` in `tools/make_release.py` if this version needs a newer one. Commit and merge.
2. Run `python tools/make_release.py`.
3. Create a GitHub release with the tag `v<version>` on that commit, and attach the two files from `dist/`. Tickers offer it from then on.

## Credits and license

MIT License, see [LICENSE](LICENSE). Prices and graphs are [powered by CoinGecko](https://www.coingecko.com). Built with [CircuitPython](https://circuitpython.org/); the files in `lib/` are Adafruit's libraries, also under the MIT License.
