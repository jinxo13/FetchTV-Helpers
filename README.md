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
fetchtv-upnp --recordings --json
```

On Windows, create the environment with `py -m venv .venv` and activate it in
PowerShell with `.\.venv\Scripts\Activate.ps1`. You can also use
`python -m pip install -r requirements.txt` and run `python fetchtv_upnp.py`
with the same arguments.

Discovery needs multicast access to the box. If it fails, specify the box's
LAN address with `--ip`. The default port is 49152. Use only trusted devices
and networks.

## Browse and download commands

Replace the example address and directory with your own.

- **Provide information about the FetchTV system**
```sh
fetchtv-upnp --info [--ip 192.168.1.10 --port 49152]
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
- **Save recordings for the show "2 Broke Girls", with the specified titles**
```sh
fetchtv-upnp --recordings --folder "2 Broke Girls" --title "S4 E12,S4 E13" --save ./recordings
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
- `--overwrite` if used any existing recordings will be replaced
- `--json` writes JSON output to standard output for valid commands.
Diagnostics go to standard error. Exit codes are 0 for success, 1 for a failed operation and 2 for invalid arguments.

## Downloads and upgrades
The saved history is kept in the file `fetchtv_save_list.json` in the download directory.
Back it up before upgrading. The first successful save will convert the previous history file
to plain JSON. Older clients cannot read the new format.

Only one save can run per destination. Downloads use a temporary `.lock`
file. Interrupted streams and connection failures get up to three attempts.

A recording still in progress is skipped until a later run.

If there is an unrecoverable failure writing the file a partial file may result. 
If an older version left a `.mpeg.lock` file, these should be renamed or removed.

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
FETCHTV_LIVE_TESTS=1
FETCHTV_IP=192.168.1.10
FETCHTV_PORT=49152
python -m unittest tests.test_fetchtv_integration
```
