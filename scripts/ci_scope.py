"""Allow only known documentation changes to skip runtime checks."""

import subprocess
import sys


def scope(paths: list[bytes]) -> str:
    docs = {b"AGENTS.md", b"CONTRIBUTING.md", b"CHANGELOG.md", b"README.md", b"SECURITY.md"}
    return "docs" if paths and all(path in docs for path in paths) else "full"


def changed(base: str) -> list[bytes]:
    command = ["git", "diff", "--name-only", "--no-renames", "-z", base, "HEAD", "--"]
    return subprocess.check_output(command).split(b"\0")[:-1]


if __name__ == "__main__":
    print("scope=" + scope(changed(sys.argv[1])))
