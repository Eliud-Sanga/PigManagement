"""Public, cache-safe Android release metadata for Home Management.

The APK itself is hosted on a dedicated HTTPS object store (Cloudflare R2 in
production).  Django exposes only signed-release metadata; it never serves a
secret or accepts a client supplied download URL.
"""

import os
import re
from dataclasses import dataclass

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from . import hiue_policy


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class AndroidRelease:
    version_name: str
    version_code: int
    minimum_version_code: int
    download_url: str
    sha256: str
    release_notes: str
    published_at: str

    @classmethod
    def from_settings(cls):
        try:
            version_code = int(
                getattr(settings, "BIZMANAGER_ANDROID_LATEST_VERSION_CODE", 0)
            )
            minimum_version_code = int(
                getattr(settings, "BIZMANAGER_ANDROID_MINIMUM_VERSION_CODE", 0)
            )
        except (TypeError, ValueError) as error:
            raise ImproperlyConfigured(
                "Android release version codes must be integers."
            ) from error

        version_name = str(
            getattr(settings, "BIZMANAGER_ANDROID_LATEST_VERSION_NAME", "")
        ).strip()
        download_url = str(
            getattr(settings, "BIZMANAGER_ANDROID_APK_URL", "")
        ).strip()
        sha256 = str(
            getattr(settings, "BIZMANAGER_ANDROID_APK_SHA256", "")
        ).strip().lower()
        release_notes = str(
            getattr(settings, "BIZMANAGER_ANDROID_RELEASE_NOTES", "")
        ).strip()
        published_at = str(
            getattr(settings, "BIZMANAGER_ANDROID_RELEASE_PUBLISHED_AT", "")
        ).strip()

        try:
            hiue_policy.https_host(download_url)
        except hiue_policy.PolicyError as error:
            raise ImproperlyConfigured("Invalid Android release URL.") from error
        if (
            version_code < 1
            or minimum_version_code < 1
            or minimum_version_code > version_code
            or not version_name
            or not _SHA256_RE.fullmatch(sha256)
        ):
            raise ImproperlyConfigured(
                "Home Management Android release metadata is invalid."
            )

        return cls(
            version_name=version_name,
            version_code=version_code,
            minimum_version_code=minimum_version_code,
            download_url=download_url,
            sha256=sha256,
            release_notes=release_notes,
            published_at=published_at,
        )


def _response(payload, *, status=200):
    return JsonResponse(
        payload,
        status=status,
        headers={"Cache-Control": "no-store, private"},
    )


@never_cache
@require_GET
def android_release(request):
    """Return the reviewed APK release policy without requiring a session."""
    if not getattr(settings, "BIZMANAGER_ANDROID_UPDATE_ENABLED", False):
        return _response(
            {
                "ok": True,
                "platform": "android",
                "channel": "apk",
                "enabled": False,
            }
        )

    try:
        release = AndroidRelease.from_settings()
    except ImproperlyConfigured:
        # Never leak deployment values or parser details to a public client.
        return _response(
            {
                "ok": False,
                "code": "release_metadata_unavailable",
                "message": "The update service is temporarily unavailable.",
            },
            status=503,
        )

    full, _, plans = _delivery(release)
    data = {
        "versionName": release.version_name,
        "versionCode": release.version_code,
        "minimumVersionCode": release.minimum_version_code,
        "downloadUrl": release.download_url,
        "sha256": release.sha256,
        "releaseNotes": release.release_notes,
        "publishedAt": release.published_at,
    }
    if full is not None:
        data["fullBytes"] = full
    base = hiue_policy.requested_base(request.GET)
    for plan in plans:
        if plan.base == base:
            data["delta"] = plan.envelope()
            break
    return _response({"ok": True, "platform": "android", "channel": "apk",
                      "enabled": True, "release": data})


def _delivery(release):
    # Explicit deployment environment. Never fetch a key or URL from a client.
    raw_size = os.environ.get("BIZMANAGER_ANDROID_APK_BYTES", "")
    try:
        full = hiue_policy.positive(raw_size, hiue_policy.MAX)
    except hiue_policy.PolicyError:
        full = None
    status, plans = hiue_policy.evaluate(
        enabled=os.environ.get("BIZMANAGER_HIUE_ENABLED", "0"),
        raw=os.environ.get("BIZMANAGER_HIUE_POLICY_JSON", ""),
        der_b64=os.environ.get("BIZMANAGER_HIUE_PUBLIC_KEY_DER_B64", ""),
        fingerprint=os.environ.get("BIZMANAGER_HIUE_PUBLIC_KEY_SHA256", ""),
        hosts=os.environ.get("BIZMANAGER_HIUE_ALLOWED_HOSTS", ""),
        target=release.version_code, target_hash=release.sha256, full_bytes=full,
    )
    return full, status, plans


@never_cache
@require_GET
def release_diagnostics(request):
    """Authenticated, read-only control-plane status; no environment values exposed."""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return _response({"ok": False, "code": "authentication_required"}, status=401)
    if not user.is_active or not getattr(user, "is_platform_admin", False):
        return _response({"ok": False, "code": "platform_admin_required"}, status=403)
    if not getattr(settings, "BIZMANAGER_ANDROID_UPDATE_ENABLED", False):
        return _response({"ok": True, "releaseEnabled": False, "deltaStatus": "disabled"})
    try:
        release = AndroidRelease.from_settings()
    except ImproperlyConfigured:
        return _response({"ok": False, "code": "release_metadata_unavailable"}, status=503)
    full, state, plans = _delivery(release)
    return _response({"ok": True, "releaseEnabled": True,
                      "versionCode": release.version_code,
                      "minimumVersionCode": release.minimum_version_code,
                      "fullBytes": full, "deltaStatus": state,
                      "eligibleBaseVersions": sorted(p.base for p in plans),
                      "deliveryControl": "deployment_configuration",
                      "publishingAllowed": False})
