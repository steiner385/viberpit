"""``/.well-known/*`` documents that must be served unauthenticated."""
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from server.config import get_settings

# Play App Signing SHA-256 fingerprint of the ViberPit Android app. Placeholder until
# the owner enrols the app in Play Console; empty means "publish no fingerprints".
ANDROID_RELEASE_CERT_SHA256 = ""

ANDROID_PACKAGE_NAME = "com.viberpit.android"

router = APIRouter(tags=["well-known"])


def android_cert_fingerprints() -> list[str]:
    """Configured fingerprints, or the release default when the knob is unset."""
    configured = get_settings().android_cert_sha256_items
    if configured is not None:
        return configured
    return [ANDROID_RELEASE_CERT_SHA256] if ANDROID_RELEASE_CERT_SHA256 else []


@router.get("/.well-known/assetlinks.json")
async def assetlinks() -> JSONResponse:
    """Digital Asset Links statement tying this origin to the Android app, which
    Credential Manager needs before it will use this server's passkeys."""
    fingerprints = android_cert_fingerprints()
    if not fingerprints:
        return JSONResponse([])
    return JSONResponse([{
        "relation": [
            "delegate_permission/common.get_login_creds",
            "delegate_permission/common.handle_all_urls",
        ],
        "target": {
            "namespace": "android_app",
            "package_name": ANDROID_PACKAGE_NAME,
            "sha256_cert_fingerprints": fingerprints,
        },
    }])
