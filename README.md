# FetchTV Helpers

Browse a Fetch box over UPnP/DLNA and copy free-to-air recordings to a local
folder for Plex or another media player. The tool runs on your local network
without Fetch account credentials. It saves the original MPEG stream and leaves
the recording on the box.

## Quick start

### Windows

1. Extract the ZIP with **Extract All** and open the folder containing
   **FetchTV.cmd**.
2. Connect your PC to the same home network as your Fetch box and double-click
   **FetchTV.cmd**.
3. If Python 3.12 or newer isn't detected, press **Y** to install Python 3.13
   for your Windows account using WinGet. This accepts the WinGet source and
   package agreements. Press **N** at either prompt to cancel.
4. If WinGet is missing or fails, press **Y** at the separate prompt to
   download Python 3.14.11 directly from python.org. Windows PowerShell
   checks the Python Software Foundation signature before installing for
   your account. The launcher continues automatically without changing PATH.
5. If automatic setup fails, [install Python 3.12 or newer](https://www.python.org/downloads/windows/)
   and reopen **FetchTV.cmd**.

The first run needs internet access to install dependencies in a local
`.venv`. It lists recordings and waits for a keypress. Nothing downloads
from the box until you use `--save`.

To download, type `powershell` in that folder's File Explorer address bar and
press Enter. Run one command at a time. Use your PC's IPv4 address for `--bind` and the
Fetch box's address for `--ip`.

```powershell
.\FetchTV.cmd --info
.\FetchTV.cmd --recordings --bind 192.168.1.100
.\FetchTV.cmd --recordings --ip 192.168.1.10
.\FetchTV.cmd --recordings --folder "Show One" --save ".\recordings"
.\FetchTV.cmd --recordings --save ".\recordings"
```

The last command copies all recordings, so check free space first. Run it
again to skip saved items. Relative paths start in the launcher folder.
For a different drive, use a quoted path such as `--save "D:\Fetch TV"`.
You can add `--ip 192.168.1.10` to either download command.

In the examples below, replace `fetchtv-upnp` with `.\FetchTV.cmd`.
The launcher reuses its environment and checks for changes to
`requirements.txt`. No activation or PowerShell policy changes are needed.

### Linux and macOS

Use Python 3.12 or newer. From the repository root on Linux or macOS, run

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
fetchtv-upnp --info
fetchtv-upnp --recordings --json
```
Alternatively
```sh
python fetchtv_upnp.py --recordings --json
```

### Network discovery

Discovery needs multicast access to the box. If it fails, specify the box's
LAN address with `--ip`. The default port is 49152. Use only trusted devices
and networks.

On Windows, discovery first tries the local IPv4 address Windows would use
for outbound traffic. If no box responds, it retries with the default multicast
adapter. A VPN can lead Windows to choose the wrong address. Run `ipconfig`
and use the IPv4 address under the Wi-Fi or Ethernet adapter connected to
your Fetch box's network, for example `--bind 192.168.1.100`. An explicit
`--bind` or `FETCHTV_BIND` skips automatic selection and retry.

### More than one Fetch box

If discovery finds several Fetch boxes, the command stops with exit code 1 and lists
the `--ip` and `--port` of each one. Run `--info` to see the details of every box
(with `--json`, an array instead of a single object), then run the command once per
box, with a separate `--save` folder for each:

```sh
fetchtv-upnp --recordings --ip 192.168.1.10 --save ./recordings/box1
fetchtv-upnp --recordings --ip 192.168.1.11 --save ./recordings/box2
```

Do not share one folder between boxes. Only one save can run per folder, recordings
with the same show and title are skipped, and the saved history does not record which
box a recording came from.

## Browse and download commands

Run `--recordings` without `--save` to see the count and estimated total size
after filtering. The estimate uses sizes reported by the box (1 GB = 1 billion
bytes). Unknown sizes are flagged and excluded. To estimate only unsaved
recordings, use `--recordings --new --history-dir ./recordings` with the
directory you normally save to.

**JSON format change in 4.0.0.** For `--recordings --json` listings, read the previous
array from `.recordings`. The new `.summary` object contains `recordings`
(episode and movie count), `shows` (folders with matching items), `total_bytes`,
`total_size` (formatted size) and `unknown_sizes` (items excluded from the
size total). Download results with `--save` keep their existing format.

Replace the example address and directory with your own.

- **Provide information about the FetchTV system**
```sh
fetchtv-upnp --info [--ip 192.168.1.10 --port 49152]
fetchtv-upnp --info --bind 192.168.1.100
```
- **List all recorded items, in JSON format**

`--json` can be used with all commands.
```sh
fetchtv-upnp --recordings --json
```
- **Save all recorded items, to the ./recordings folder, if called again only new items are saved**
```sh
fetchtv-upnp --recordings --save ./recordings
```
- **List only new unsaved recordings**
```sh
fetchtv-upnp --recordings --new
```
- **List what is currently being recorded**
```sh
fetchtv-upnp --isrecording
```
- **Save recordings for the show "Show One", with the specified titles**
```sh
fetchtv-upnp --recordings --folder "Show One" --title "S4 E12,S4 E13" --save ./recordings
```
- **Save recordings for all new shows except for any shows including the names "News" and "Sport"**
```sh
fetchtv-upnp --recordings --exclude "News,Sport" --save ./recordings
```

## Options

- `--shows` only lists series/shows names.
- `--recordings` lists all series episodes and other recordings
- `--folder`, `--exclude` and `--title` accept comma-separated, case-insensitive substrings, allowing filtering
- `--isrecording` lists what is being recorded, will be overridden if used with other options, except `--json`.
- `--new` use to list unsaved recordings, doesn't do anything when saving files.
- `--history-dir` specifies the folder to save/retrieve the saved recordings history from.
- `--save` saves the selected recordings to the specified folder, skipping already downloaded items.
  An existing file that is not in the saved history is also skipped, with a warning, unless it is a
  partial file (see [Downloads and upgrades](#downloads-and-upgrades)).
- `--overwrite` if used any existing recordings, including partial ones, will be replaced
- `--json` writes JSON output to standard output for valid commands.
Diagnostics go to standard error. Exit codes are 0 for success, 1 for a failed operation, 2 for invalid
arguments and 130 when interrupted

### Advanced options

The defaults suit most boxes. Each option can also be set with an environment variable, which is the
easy way to change them in Docker Compose (`environment:`); a flag on the command line wins.

| Option | Environment variable | Default | Meaning                                                             |
|---|---|---|---------------------------------------------------------------------|
| `--connect-timeout SECONDS` | `FETCHTV_CONNECT_TIMEOUT` | 10 | time to open a connection to the FetchTV box                        |
| `--read-timeout SECONDS` | `FETCHTV_READ_TIMEOUT` | 60 | how long a download may stall before it is aborted                  |
| `--max-attempts N` | `FETCHTV_MAX_ATTEMPTS` | 3 | tries per download; a retry starts the file again                   |
| `--retry-wait SECONDS` | `FETCHTV_RETRY_WAIT` | 1 | wait before the first retry, doubling each time (1 s, 2 s, 4 s ...) |
| `--discovery-timeout SECONDS` | `FETCHTV_DISCOVERY_TIMEOUT` | 3 | how long to listen for discrovery (SSDP) replies                    |
| `--bind LOCAL_IP` | `FETCHTV_BIND` | automatic on Windows, system choice elsewhere | local IPv4 address (network adapter) to send discovery from         |

`--discovery-timeout` and `--bind` only apply to multicast discovery. When `--ip` is used the FetchTV box is contacted
directly on this IP Address.

## Downloads and upgrades
The saved history is kept in the file `fetchtv_save_list.json` in the download directory.
Back it up before upgrading. The first successful save will convert the previous history file
to plain JSON. Older clients cannot read the new format.

Only one save can run per destination.

Each download is written to `<name>.mpeg.lock` and renamed to `<name>.mpeg` when the download completes successfully.
A marker file, `<name>.mpeg.err`, is created and removed only when the download has completed successfully.
A `.mpeg` file with an `.err` file beside it is therefore **partial** and the next `--save` run will try and replace it.
If a download is missing from the history (for example the history file was deleted) it is skipped with a warning; use `--overwrite`
to replace it.

Timeouts and dropped connections get up to three attempts. Ctrl+C, and SIGTERM stop
the download cleanly: the partial file and its `.err` marker are kept, the exit code is 130, and the item
is finished by the next run.

Any recording still in progress is skipped until a later run.

## Known Bug

The box advertises each recording's size rounded up to a multiple of 1024 bytes, so a complete download
is normally a few hundred bytes shorter than that size. A stream that ends fewer than 1024 bytes short
is saved as complete, with a warning giving the exact numbers. A larger shortfall is treated as an
interrupted download: it is retried, and if it still fails the partial file keeps its `.err` marker.

If the process is killed outright a `.mpeg.lock` file may be left behind and later runs report
`Already writing (lock file exists)` for that item. Delete the `.mpeg.lock` file and run
again. The same applies to a `.mpeg.lock` file left by an older version.

## Docker Compose
Compose uses an explicit IP because multicast discovery
may be unavailable inside the container. From the checkout on Linux, create a
writable directory and put these settings in a local `.env` file.

```dotenv
FETCHTV_IP=192.168.1.10
FETCHTV_PORT=49152
RECORDINGS_DIR=./recordings
FETCH_UID=1000
FETCH_GID=1000
FETCH_INTERVAL_MINUTES=60
```
Set the UID and GID to the output of `id -u` and `id -g` for the account that
owns the directory. For Plex, set `RECORDINGS_DIR` to the host's media folder.
`FETCH_INTERVAL_MINUTES` is how often the container looks for new recordings. It
is optional and defaults to 60.

```sh
mkdir -p recordings
docker compose up -d --build
docker compose logs -f fetch
```

The `fetch` service keeps running, and starts again after a reboot, until you run
`docker compose stop`. It looks for new recordings as soon as it starts and then
every `FETCH_INTERVAL_MINUTES` minutes. Set `FETCH_RUN_ON_START=false` to wait one
interval first. To change the interval, edit `.env` and run `docker compose up -d`, which recreates the
container with the new values. `docker compose restart` does not re-read `.env`.

`.env` only fills in the `${...}` placeholders in `docker-compose.yaml`; the container sees a
setting only if the compose file's `environment:` passes it on. `FETCH_INTERVAL_MINUTES`,
`FETCH_RUN_ON_START` and the download settings `FETCHTV_CONNECT_TIMEOUT`, `FETCHTV_READ_TIMEOUT`,
`FETCHTV_MAX_ATTEMPTS` and `FETCHTV_RETRY_WAIT` (see [Advanced options](#advanced-options)) are
passed on; leaving one blank uses the default. To check what the container will get, run
`docker compose config`.

- The interval is measured from the start of one run to the start of the next. Runs
  never overlap: if a run takes longer than the interval, the next one starts when it ends.
- A run that fails, for example because the box is switched off, is logged and tried
  again at the next interval. Invalid arguments stop the service instead, because
  retrying cannot fix them.
- `docker compose stop` stops cleanly. A download in progress keeps its partial file and
  `.err` marker and is finished by the next run.
- `docker compose ps` shows the service as unhealthy if the last run failed or no run has
  finished for longer than the interval.

For a single run, for example to test your settings, use the `fetch-once` service:

```sh
docker compose run --rm fetch-once
```

To use the host's cron instead of the container's schedule, leave `fetch` stopped and add a
line like this to your crontab. Replace the checkout path and ensure the account can run Docker.

```cron
15 * * * * cd /path/to/FetchTV-Helpers && docker compose run --rm -T fetch-once >> "$HOME/fetchtv-download.log" 2>&1
```

Outside Docker, `fetchtv_scheduler.py` does the same job: it runs `fetchtv_upnp.py` with the
arguments you give it, for example
`python fetchtv_scheduler.py --interval-minutes 30 --recordings --ip 192.168.1.10 --save ./recordings`.

## Tests

### Offline tests

These need no Fetch box and are what CI runs (Linux, Python 3.12 to 3.15).

```sh
python -m unittest discover
```

They take a few seconds. As well as unit tests with mocked responses, they start a fake Fetch box on
127.0.0.1 and run the real command line against it over HTTP, including downloads, dropped connections and
signals sent to a running process.

| File | Covers |
| --- | --- |
| `test_fetchtv_unit.py` | discovery, browsing, filtering and downloads using recorded XML (`tests/responses/`) |
| `test_upnp_helpers.py` | UPnP parsing, SSDP discovery, SOAP browsing and paging |
| `test_cli_edge_cases.py` | arguments, history file, filters, file names |
| `test_downloads.py` | saving, retries, history and existing files, with mocked HTTP |
| `test_partial_download.py` | the `.lock` / `.err` files and the Content-Length quirk |
| `test_multiple_boxes.py` | discovery with several Fetch boxes on the network |
| `test_options.py` | the tuning options: timeouts, attempts, retry wait, discovery timeout and adapter |
| `test_stream_integrity.py` | no byte is lost, and a short file is never reported complete: the box's size rounding, resets, stalls and retries |
| `test_interrupts.py` | Ctrl+C, SIGTERM and Ctrl+Break during a download, and recovery on the next run |
| `test_fake_box_e2e.py` | the command line end to end against the fake box |
| `test_scheduler.py` | the Docker scheduler: intervals, failures, stopping, health check, and the Docker and compose files |
| `test_packaging.py` | the program runs without the `tests` folder, as in the Docker image |
| `fake_fetch_server.py` | the fake box itself (not a test) |

A test marked `@unittest.expectedFailure` documents a known bug and is reported as an "expected failure".
When the bug is fixed it is reported as an "unexpected success": remove the marker then.
The Ctrl+Break test runs on Windows only, and the Ctrl+C and SIGTERM tests do not run there. CI uses Linux, so
run the suite on Windows as well to exercise Ctrl+Break.

Coverage needs `python -m pip install coverage`:

```sh
coverage run --omit "*/venv/*,*/tests/*" -m unittest discover
coverage report -m
```

`run_coverage.bat` does the same and also writes XML and HTML reports.

### Trying the program without a box

The fake box serves a small library from `tests/fake_fetch_server.py`. Start it in one terminal

```sh
python tests/fake_fetch_server.py --port 49199
```

and use it from another

```sh
fetchtv-upnp --recordings --ip 127.0.0.1 --port 49199
fetchtv-upnp --recordings --ip 127.0.0.1 --port 49199 --save ./fake-recordings
```

### Tests against a real box

The repository holds only the offline tests above. Tests run against a real box, to check its behaviour, are kept
out of it.
