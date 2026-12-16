"""Run the web and recovery contracts locally or from CI using installed dependencies."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"


def main():
    javascript_tests = sorted(TESTS.glob("test_*.js"))
    if not javascript_tests or not any(TESTS.glob("test*.py")):
        sys.exit("Expected both Python and Node test suites in tests/")
    with tempfile.TemporaryDirectory(prefix="lan-share-check-") as directory:
        env = dict(os.environ, TMPDIR=directory, DATA_DIR=str(Path(directory) / "volume"),
                   LAN_SHARE_VOLUME_ID="lan-share-local", PYTHONDONTWRITEBYTECODE="1",
                   PYTHONPATH=os.pathsep.join(map(str, (ROOT, TESTS))), NO_PROXY="*", no_proxy="*")
        env.pop("LAN_SHARE_WEB_SOURCE", None)
        for command in ([sys.executable, "-B", "-m", "unittest", "discover", "-s", str(TESTS)],
                        [env.get("NODE", "node"), "--test", *javascript_tests]):
            result = subprocess.run(command, cwd=directory, env=env)
            if result.returncode:
                return result.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
