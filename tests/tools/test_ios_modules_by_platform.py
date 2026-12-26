"""Which Python modules an iPhone build gets is decided by the platform: the simulator can't load the iPhone's."""

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "apps/ios/scripts/embed_native_frameworks.sh"


@pytest.mark.skipif(shutil.which("bash") is None, reason="a shell script")
@pytest.mark.parametrize("configuration", ["Debug", "Release"])
@pytest.mark.parametrize("platform, says", [("iphoneos", "Device build"), ("iphonesimulator", "Simulator build")])
def test_the_platform_alone_decides(tmp_path: Path, configuration: str, platform: str, says: str) -> None:
    done = subprocess.run(
        ["bash", str(SCRIPT)],
        env={
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(tmp_path),
            "CONFIGURATION": configuration,
            "PLATFORM_NAME": platform,
            "SDKROOT": f"/sdk/{platform}.sdk",
            "PROJECT_DIR": str(tmp_path / "project"),
            "BUILT_PRODUCTS_DIR": str(tmp_path / "built"),
            "FRAMEWORKS_FOLDER_PATH": "a.app/Frameworks",
            "UNLOCALIZED_RESOURCES_FOLDER_PATH": "a.app",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert [line for line in done.stdout.splitlines() if line.startswith(says)], done.stdout + done.stderr
