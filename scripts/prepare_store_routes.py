"""Prepare the private store router. Default road tile covers Kizlyar and Makhachkala."""
import argparse
import hashlib
import re
import shutil
import urllib.request
import zipfile
from pathlib import Path


VERSION = "1.7.10"
SHA256 = "023fec3ba997758e8cd7ab9e1bae52e962af3f00b57683e3de86b84ffad01532"
RELEASE = f"https://github.com/abrensch/brouter/releases/download/v{VERSION}/brouter-{VERSION}.zip"


def download(url: str, path: Path) -> None:
    temporary = path.with_suffix(".part")
    with urllib.request.urlopen(url, timeout=90) as response, temporary.open("wb") as out:
        shutil.copyfileobj(response, out)
        if temporary.stat().st_size != int(response.headers["Content-Length"]):
            raise ValueError(f"Incomplete file: {path.name}")
    temporary.replace(path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tiles", nargs="*", default=["E45_N40"])
    parser.add_argument("--root", type=Path, default=Path.home() / ".local/share/pobeda-routing")
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    root = args.root
    for folder in ("segments", "profiles2"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    release = root / "brouter.zip"
    if not release.exists() or args.refresh:
        download(RELEASE, release)
    if hashlib.sha256(release.read_bytes()).hexdigest() != SHA256:
        raise ValueError("Invalid BRouter release checksum")
    with zipfile.ZipFile(release) as archive:
        def read(name: str) -> bytes:
            return archive.read(f"brouter-{VERSION}/{name}")

        (root / "server.jar").write_bytes(read(f"brouter-{VERSION}-all.jar"))
        for name in ("profiles2/car-fast.brf", "profiles2/lookups.dat"):
            (root / name).write_bytes(read(name))
        # The upstream hiking template also allows some bike-only and alpine paths.
        walk = read("profiles2/hiking-mountain.brf").decode()
        walk = re.sub(r"assign +SAC_scale_limit +3 ", "assign SAC_scale_limit 0 ", walk)
        walk = re.sub(
            r"assign accesspenalty switch footaccess .*",
            "assign accesspenalty switch or foot=no|private|use_sidepath highway=motorway|motorway_link "
            "100000 switch footaccess 0 100000", walk,
        )
        walk = walk.replace("initialcost switch or bikeaccess footaccess", "initialcost switch footaccess")
        (root / "profiles2/walk.brf").write_text(walk)
    for tile in args.tiles:
        if not re.fullmatch(r"[EW]\d{1,3}_[NS]\d{1,2}", tile):
            parser.error("Expected road tile such as E45_N40")
        path = root / "segments" / f"{tile}.rd5"
        if not path.exists() or args.refresh:
            download(f"https://brouter.de/brouter/segments4/{path.name}", path)
    print(root)


if __name__ == "__main__":
    main()
