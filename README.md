# FetchTV Helpers

Browse a Fetch box over UPnP/DLNA and copy free-to-air recordings to a local
folder for Plex or another media player. The tool runs on your local network
without Fetch account credentials. It saves the original MPEG stream and leaves
the recording on the box.

## Quick start

Use Python 3.12 or newer. From the repository root on Linux or macOS, run

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
fetchtv-upnp --info
fetchtv-upnp --recordings --shows
```

On Windows, create the environment with `py -m venv .venv` and activate it in
PowerShell with `.\.venv\Scripts\Activate.ps1`. You can also use
`python -m pip install -r requirements.txt` and run `python fetchtv_upnp.py`
with the same arguments.

Discovery needs multicast access to the box. If it fails, specify the box's
LAN address with `--ip`. The default port is 49152. Use only trusted devices
and networks.

## Browse and download

Replace the example address and directory with your own.

```sh
fetchtv-upnp --info --ip 192.168.1.10 --port 49152
fetchtv-upnp --recordings --json --ip 192.168.1.10
fetchtv-upnp --isrecording --ip 192.168.1.10
fetchtv-upnp --recordings --new --history-dir ./recordings
fetchtv-upnp --recordings --save ./recordings
fetchtv-upnp --recordings --folder "2 Broke Girls" --title "S4 E12,S4 E13" --save ./recordings
fetchtv-upnp --recordings --exclude "News,Sport" --save ./recordings
```

- `--shows` lists folders. `--recordings` includes individual episodes.
- `--folder`, `--exclude` and `--title` accept comma-separated, case-insensitive substrings.
- `--isrecording` checks matching streams individually and may take a while.
- `--new` filters by saved recording ID. Point `--history-dir` at the previous
  download directory. It defaults to the current directory. When saving,
  the tool always uses the destination's history.
- `--save` skips saved IDs automatically. **`--overwrite` replaces existing
  files** and ignores saved IDs. Use narrow filters with this option.
- `--json` writes one JSON document to standard output for valid commands.
  Diagnostics go to standard error. Exit codes are 0 for success, 1 for a
  failed operation and 2 for invalid arguments.

## Downloads and upgrades

Keep `fetchtv_save_list.json` in the download directory. Back it up before
upgrading. The first successful save converts the previous jsonpickle history
to plain JSON while preserving the IDs. Older clients cannot read the new format.
History tracks IDs, so deleting a local video does not mark it as new.

Only one save can run per destination. Downloads use a temporary `.part`
file. Interrupted streams and connection failures get up to three attempts,
starting from the beginning. The tool checks the response length before
replacing a file and updating history. Missing or inaccurate lengths cause a
failed download. A recording still in progress is skipped until a later run.

If an older version left a `.mpeg.lock` file, confirm no transfer is active
and move the old partial file aside before retrying. The separate
`fetchtv_save_list.json.lock` is managed automatically.

## Docker Compose

This is a one-shot job. Compose uses an explicit IP because multicast discovery
may be unavailable inside the container. From the checkout on Linux, create a
writable directory and put these settings in a local `.env` file.

```dotenv
FETCHTV_IP=192.168.1.10
FETCHTV_PORT=49152
RECORDINGS_DIR=./recordings
FETCH_UID=1000
FETCH_GID=1000
```

Set the UID and GID to the output of `id -u` and `id -g` for the account that
owns the directory. For Plex, set `RECORDINGS_DIR` to the host's media folder.

```sh
mkdir -p recordings
docker compose build
docker compose run --rm fetch
```

To download new recordings hourly, add a line like this to your crontab.
Replace the checkout path and ensure the account can run Docker.

```cron
15 * * * * cd /path/to/FetchTV-Helpers && docker compose run --rm -T fetch >> "$HOME/fetchtv-download.log" 2>&1
```

## Tests

Run `python -m unittest discover` for offline tests. The live suite requires
a reachable box with recorded shows and can download media to temporary storage.
It runs only when explicitly enabled.

```sh
FETCHTV_LIVE_TESTS=1 FETCHTV_IP=192.168.1.10 FETCHTV_PORT=49152 python -m unittest tests.test_fetchtv_integration
```
