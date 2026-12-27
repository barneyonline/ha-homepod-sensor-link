"""Exercise a fresh HA image independently of pinned coverage."""

import argparse
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def image_for(tag: str) -> str:
    if tag != "stable" and not re.fullmatch(r"20\d\d\.\d{1,2}\.\d+(?:b\d+)?", tag):
        raise ValueError("Expected stable or an exact HA release or beta")
    return f"ghcr.io/home-assistant/home-assistant:{tag}"


def check(tag: str) -> None:
    image = image_for(tag)
    subprocess.run(["docker", "pull", image], check=True)
    base = [
        "docker",
        "run",
        "--rm",
        "--network",
        "none",
        "--entrypoint",
        "python",
        "-e",
        "PYTHONDONTWRITEBYTECODE=1",
        "-v",
        f"{ROOT}:/project:ro",
        "-w",
        "/project",
        image,
    ]
    subprocess.run([*base, "-X", "importtime", "-m", "scripts.probe_imports", tag], check=True)
    subprocess.run([*base, "-m", "scripts.probe_imports", "--suite"], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", nargs="?", default="stable")
    check(parser.parse_args().tag)
