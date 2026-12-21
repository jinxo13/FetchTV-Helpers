"""Build the portable Windows source bundle from a repository checkout."""

from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[2]
FILES = (
    "FetchTV.cmd",
    "fetchtv_upnp.py",
    "helpers/__init__.py",
    "helpers/upnp.py",
    "requirements.txt",
    "README.md",
    "LICENSE",
)


def main():
    archive = ROOT / "FetchTV-Windows.zip"
    with ZipFile(archive, "w", compression=ZIP_DEFLATED) as bundle:
        for name in FILES:
            data = (ROOT / name).read_bytes()
            if name.endswith(".cmd"):
                data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
            bundle.writestr(f"FetchTV-Helpers/{name}", data)
    with ZipFile(archive) as bundle:
        corrupt = bundle.testzip()
        if corrupt:
            raise ValueError(f"Corrupt ZIP entry: {corrupt}")
    print(f"Built {archive.name} ({archive.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
