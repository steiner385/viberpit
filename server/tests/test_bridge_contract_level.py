"""The server's advertised native-app API level and the Android bridge contract
version are one number — `android/bridge-contract.json` is the source of truth."""
import json
from pathlib import Path

from server.api.config import NATIVE_APP_API_LEVEL

CONTRACT = Path(__file__).resolve().parents[2] / "android" / "bridge-contract.json"


def test_native_app_api_level_matches_bridge_contract_version() -> None:
    assert NATIVE_APP_API_LEVEL == json.loads(CONTRACT.read_text())["version"]
