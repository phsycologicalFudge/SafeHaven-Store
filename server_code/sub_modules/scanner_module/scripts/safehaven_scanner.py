import asyncio
import base64
import contextlib
import glob
import hashlib
import os
import re
import sys
import time
import zipfile
import httpx
import subprocess
import tempfile
from typing import Any
from fastapi import FastAPI

CS_API_URL         = os.getenv("CS_API_URL", "https://api.colourswift.com").rstrip("/")
VPS_AUTH_SECRET    = os.getenv("VPS_AUTH_SECRET", "").strip()
POLL_INTERVAL      = int(os.getenv("POLL_INTERVAL", "30"))
HASH_API_URL       = os.getenv("HASH_API_URL", "http://127.0.0.1:8081/check_batch")
HASH_TIMEOUT       = 8.0
DOWNLOAD_TIMEOUT   = 60.0
RESCAN_COOLDOWN    = 7 * 86400
RESCAN_BATCH       = 10
RESCAN_IDLE        = 30
FORCE_RESCAN       = os.getenv("FORCE_RESCAN", "").strip().lower() in ("1", "true", "yes") or "--force-rescan" in sys.argv
_rescan_pkg_idx    = sys.argv.index("--rescan-pkg") if "--rescan-pkg" in sys.argv else -1
RESCAN_PKG         = sys.argv[_rescan_pkg_idx + 1].strip() if _rescan_pkg_idx != -1 and _rescan_pkg_idx + 1 < len(sys.argv) else ""
APKSIGNER_BIN      = os.getenv("APKSIGNER_BIN", "apksigner").strip()
AAPT2_BIN          = os.getenv("AAPT2_BIN", "aapt2").strip()
EXTRACT_ICONS_BIN  = os.getenv("EXTRACT_ICONS_BIN", "extract-icons").strip()
EXTRACT_ICONS_MEM  = 1024 * 1024 * 1024
EXTRACT_ICONS_SECS = 20
MAX_ICON_BYTES     = 2 * 1024 * 1024
ANDROID_ABIS       = {"arm64-v8a", "armeabi-v7a", "armeabi", "x86", "x86_64", "mips", "mips64", "riscv64"}
SUPPORTED_ABIS     = {"arm64-v8a", "armeabi-v7a"}

app = FastAPI(title="SafeHaven Scanner")

_rescan_cache: dict[str, int] = {}
_force_rescan_done: set[str] = set()

try:
    import engine as _engine_mod
    if _engine_mod.is_available():
        print(f"[scanner] engine loaded: {_engine_mod._backend.ENGINE_NAME} v{_engine_mod._backend.version()}")
    else:
        err = _engine_mod.load_error()
        print(f"[scanner] engine not available{f': {err}' if err else ' (ENGINE_ENABLED=0)'}")
except Exception as _e:
    _engine_mod = None
    print(f"[scanner] engine.py import failed: {_e}")


@contextlib.contextmanager
def apk_file(apk_bytes: bytes):
    fd, path = tempfile.mkstemp(suffix=".apk")
    try:
        with os.fdopen(fd, "wb") as tmp:
            tmp.write(apk_bytes)
        yield path
    finally:
        with contextlib.suppress(OSError):
            os.remove(path)


def read_badging(apk_path: str) -> str:
    try:
        result = subprocess.run(
            [AAPT2_BIN, "dump", "badging", apk_path],
            capture_output=True,
            text=True,
            timeout=20,
        )
        return result.stdout if result.returncode == 0 else ""
    except Exception:
        return ""


def parse_manifest_info(badging: str) -> dict[str, Any]:
    for line in badging.splitlines():
        if not line.startswith("package:"):
            continue
        info: dict[str, Any] = {}
        m = re.search(r"name='([^']+)'", line)
        if m:
            info["packageName"] = m.group(1)
        m = re.search(r"versionCode='([^']+)'", line)
        if m:
            try:
                info["versionCode"] = int(m.group(1))
            except ValueError:
                pass
        m = re.search(r"versionName='([^']+)'", line)
        if m:
            info["versionName"] = m.group(1)
        return info
    return {}


def native_abis(badging: str) -> list[str]:
    abis: set[str] = set()
    for line in badging.splitlines():
        if line.startswith(("native-code:", "alt-native-code:")):
            abis.update(re.findall(r"'([^']+)'", line))
    return sorted(abis & ANDROID_ABIS)


_RASTER_EXTS: dict[str, str] = {
    ".png":  "image/png",
    ".webp": "image/webp",
    ".jpg":  "image/jpeg",
    ".jpeg": "image/jpeg",
}


def _icon_payload(icon_bytes: bytes, content_type: str) -> dict[str, str] | None:
    if not icon_bytes or len(icon_bytes) > MAX_ICON_BYTES:
        return None
    return {
        "iconBase64":      base64.b64encode(icon_bytes).decode("ascii"),
        "iconContentType": content_type,
    }


def _aapt_icon_paths(badging: str) -> list[str]:
    candidates: list[tuple[int, str]] = []

    for line in badging.splitlines():
        line = line.strip()

        m = re.match(r"application-icon-(\d+):'([^']+)'", line)
        if m:
            candidates.append((int(m.group(1)), m.group(2)))
            continue

        m = re.match(r"application-icon:'([^']+)'", line)
        if m:
            candidates.append((0, m.group(1)))
            continue

        m = re.match(r"application:'[^']*'.*icon='([^']+)'", line)
        if m:
            candidates.append((0, m.group(1)))

    return [path for _, path in sorted(candidates, key=lambda x: x[0], reverse=True)]


def extract_rendered_icon(apk_path: str) -> dict[str, str] | None:
    with tempfile.TemporaryDirectory() as out_dir:
        try:
            result = subprocess.run(
                ["prlimit", f"--as={EXTRACT_ICONS_MEM}", EXTRACT_ICONS_BIN, "-apk", apk_path, "-o", out_dir],
                capture_output=True,
                timeout=EXTRACT_ICONS_SECS,
            )
        except Exception as exc:
            print(f"[scanner] extract-icons err: {exc}")
            return None
        if result.returncode != 0:
            print(f"[scanner] extract-icons exited {result.returncode}")
            return None
        found = glob.glob(os.path.join(out_dir, "*_ic_launcher.png"))
        if not found:
            return None
        with open(found[0], "rb") as f:
            return _icon_payload(f.read(), "image/png")


def extract_raster_icon(apk_path: str, badging: str) -> dict[str, str] | None:
    try:
        with zipfile.ZipFile(apk_path, "r") as apk_zip:
            for icon_path in _aapt_icon_paths(badging):
                ext = next((e for e in _RASTER_EXTS if icon_path.lower().endswith(e)), None)
                if ext is None:
                    continue
                try:
                    payload = _icon_payload(apk_zip.read(icon_path), _RASTER_EXTS[ext])
                except KeyError:
                    continue
                if payload:
                    return payload
    except Exception:
        pass
    return None


def extract_apk_icon(apk_path: str, badging: str) -> dict[str, str] | None:
    return extract_rendered_icon(apk_path) or extract_raster_icon(apk_path, badging)


def extract_best_signing_cert_hash(apk_path: str) -> str | None:
    try:
        result = subprocess.run(
            [APKSIGNER_BIN, "verify", "--print-certs", apk_path],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return None
        for line in result.stdout.splitlines():
            if "certificate SHA-256 digest:" in line:
                parts = line.split(":", 1)
                if len(parts) == 2:
                    return parts[1].strip().lower()

        return None
    except Exception as exc:
        print(f"[scanner] apksigner err: {exc}")
        return None


async def download_apk(url: str) -> bytes:
    async with httpx.AsyncClient(timeout=DOWNLOAD_TIMEOUT) as client:
        resp = await client.get(url, follow_redirects=True)
        resp.raise_for_status()
        return resp.content


async def check_hashes(hashes: list[str]) -> dict:
    try:
        async with httpx.AsyncClient(timeout=HASH_TIMEOUT) as client:
            resp = await client.post(HASH_API_URL, json=hashes)
            resp.raise_for_status()
            found = resp.json().get("found", [])
            return {"verdict": "known_malware" if found else "unknown", "matches": found}
    except Exception as exc:
        print(f"[scanner] local hash check failed: {exc}")
        return {"verdict": "unknown", "matches": []}


async def run_engine_scan(apk_path: str) -> dict[str, Any] | None:
    if _engine_mod is None or not _engine_mod.is_available():
        return None

    try:
        return await asyncio.to_thread(_engine_mod.scan, apk_path)
    except Exception as exc:
        print(f"[scanner] engine scan err: {exc}")
        return None

async def fetch_pending_scans() -> list[dict]:
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(
            f"{CS_API_URL}/internal/store/pending-scans",
            headers={"x-vps-auth": VPS_AUTH_SECRET}
        )
        resp.raise_for_status()
        return resp.json().get("submissions", [])


async def post_scan_result(submission_id: str, result: dict) -> None:
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"{CS_API_URL}/internal/store/scan-result",
            json={"submissionId": submission_id, **result},
            headers={"x-vps-auth": VPS_AUTH_SECRET}
        )
        resp.raise_for_status()


async def fetch_rescan_targets() -> list[dict]:
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(
            f"{CS_API_URL}/internal/store/rescan-targets",
            headers={"x-vps-auth": VPS_AUTH_SECRET}
        )
        resp.raise_for_status()
        return resp.json().get("targets", [])


async def post_rescan_result(result: dict) -> None:
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"{CS_API_URL}/internal/store/rescan-result",
            json=result,
            headers={"x-vps-auth": VPS_AUTH_SECRET}
        )
        resp.raise_for_status()


async def process_submission(submission: dict) -> None:
    submission_id    = submission.get("id", "").strip()
    download_url     = submission.get("downloadUrl", "").strip()
    package_name     = submission.get("packageName", "").strip()
    version_code        = submission.get("version_code", "")
    auto_tracked        = bool(submission.get("autoTracked", False))
    stored_signing_hash = (submission.get("storedSigningKeyHash") or "").strip().lower() or None

    if not submission_id or not download_url:
        print(f"[scanner] skipping submission with missing id or downloadUrl: {submission_id}")
        return

    print(f"[scanner] processing {package_name}@{version_code} ({submission_id}) auto_tracked={auto_tracked}")

    try:
        apk_bytes = await download_apk(download_url)
    except Exception as exc:
        print(f"[scanner] download failed for {submission_id}: {exc}")
        await post_scan_result(submission_id, {
            "passed":    False,
            "detail":    {"err": "download_failed", "note": str(exc)},
            "scannedAt": int(time.time()),
        })
        return

    sha256      = hashlib.sha256(apk_bytes).hexdigest()
    apk_size    = len(apk_bytes)
    with apk_file(apk_bytes) as apk_path:
        badging     = read_badging(apk_path)
        signing_key = extract_best_signing_cert_hash(apk_path)
        manifest    = parse_manifest_info(badging)
        abis        = native_abis(badging)
        scanned_at  = int(time.time())

        print(f"[scanner] sha256={sha256} size={apk_size} signingKey={signing_key} manifest={manifest} abis={abis} for {submission_id}")

        base: dict[str, Any] = {
            "apkSha256": sha256,
            "apkSize":   apk_size,
            "scannedAt": scanned_at,
        }
        if signing_key:
            base["signingKeyHash"] = signing_key
        if manifest.get("packageName"):
            base["packageName"] = manifest["packageName"]
        if manifest.get("versionCode") is not None:
            base["manifestVersionCode"] = manifest["versionCode"]
        if manifest.get("versionName"):
            base["manifestVersionName"] = manifest["versionName"]

        rejection: dict[str, Any] | None = None
        if abis and not SUPPORTED_ABIS.intersection(abis):
            rejection = {"verdict": "wrong_abi_build", "abis": abis, "matches": []}
        elif not signing_key:
            rejection = {"verdict": "signature_invalid", "matches": []}
        elif stored_signing_hash and signing_key != stored_signing_hash:
            rejection = {
                "verdict":         "signing_key_changed",
                "storedKeyHash":   stored_signing_hash,
                "observedKeyHash": signing_key,
                "matches":         [],
            }

        if rejection:
            print(f"[scanner] {rejection['verdict']} for {submission_id}")
            await post_scan_result(submission_id, {**base, "passed": False, "detail": rejection})
            return

        icon           = extract_apk_icon(apk_path, badging)
        hash_result    = await check_hashes([sha256])
        engine_result  = await run_engine_scan(apk_path)

    hash_verdict   = hash_result.get("verdict", "unknown")
    engine_verdict = (engine_result or {}).get("verdict")

    passed = hash_verdict != "known_malware" and engine_verdict != "malware"

    print(f"[scanner] hashVerdict={hash_verdict} engineVerdict={engine_verdict} passed={passed} for {submission_id}")

    payload: dict[str, Any] = {**base, "passed": passed, "detail": hash_result}
    if engine_result is not None:
        payload["engineResult"] = engine_result
    if icon:
        payload["iconBase64"] = icon["iconBase64"]
        payload["iconContentType"] = icon["iconContentType"]

    await post_scan_result(submission_id, payload)
    print(f"[scanner] result posted for {submission_id}")


async def process_rescan(target: dict[str, Any]) -> None:
    package_name = target.get("packageName", "")
    version_code = target.get("versionCode")
    download_url = target.get("downloadUrl", "")
    cache_key    = f"{package_name}@{version_code}"

    if not package_name or version_code is None or not download_url:
        return

    print(f"[rescan] scanning {cache_key}")

    try:
        apk_bytes = await download_apk(download_url)
    except Exception as exc:
        print(f"[rescan] download failed for {cache_key}: {exc}")
        return

    sha256      = hashlib.sha256(apk_bytes).hexdigest()
    apk_size    = len(apk_bytes)
    with apk_file(apk_bytes) as apk_path:
        badging     = read_badging(apk_path)
        signing_key = extract_best_signing_cert_hash(apk_path)
        manifest    = parse_manifest_info(badging)
        icon        = extract_apk_icon(apk_path, badging)
        scanned_at  = int(time.time())

        hash_result    = await check_hashes([sha256])
        engine_result  = await run_engine_scan(apk_path)

    hash_verdict   = hash_result.get("verdict", "unknown")
    engine_verdict = (engine_result or {}).get("verdict")

    passed = hash_verdict != "known_malware" and engine_verdict != "malware"

    print(f"[rescan] hashVerdict={hash_verdict} engineVerdict={engine_verdict} passed={passed} for {cache_key}")

    payload: dict[str, Any] = {
        "packageName": package_name,
        "versionCode": version_code,
        "passed":      passed,
        "detail":      hash_result,
        "apkSha256":   sha256,
        "apkSize":     apk_size,
        "scannedAt":   scanned_at,
    }
    if engine_result is not None:
        payload["engineResult"] = engine_result
    if signing_key:
        payload["signingKeyHash"] = signing_key
    if manifest.get("packageName"):
        payload["manifestPackageName"] = manifest["packageName"]
    if manifest.get("versionCode") is not None:
        payload["manifestVersionCode"] = manifest["versionCode"]
    if manifest.get("versionName"):
        payload["manifestVersionName"] = manifest["versionName"]
    if icon:
        payload["iconBase64"] = icon["iconBase64"]
        payload["iconContentType"] = icon["iconContentType"]

    try:
        await post_rescan_result(payload)
        _rescan_cache[cache_key] = scanned_at
        _force_rescan_done.add(cache_key)
        print(f"[rescan] result posted for {cache_key}")
    except Exception as exc:
        print(f"[rescan] post failed for {cache_key}: {exc}")


async def poll_loop() -> None:
    print(f"[scanner] poll interval={POLL_INTERVAL}s")
    while True:
        try:
            submissions = await fetch_pending_scans()
            if submissions:
                print(f"[scanner] {len(submissions)} pending scan(s)")
                for submission in submissions:
                    try:
                        await process_submission(submission)
                    except Exception as exc:
                        print(f"[scanner] err processing {submission.get('id')}: {exc}")
        except Exception as exc:
            print(f"[scanner] poll err: {exc}")

        await asyncio.sleep(POLL_INTERVAL)


async def rescan_loop() -> None:
    print(f"[rescan] rescan loop cooldown={RESCAN_COOLDOWN}s batch={RESCAN_BATCH} idle={RESCAN_IDLE}s")
    while True:
        try:
            targets = await fetch_rescan_targets()
            now     = int(time.time())

            candidates = []
            for t in targets:
                key = f"{t.get('packageName')}@{t.get('versionCode')}"

                if FORCE_RESCAN and key not in _force_rescan_done:
                    candidates.append((0, t))
                    continue

                last_scanned = _rescan_cache.get(key) or t.get("scannedAt") or 0
                if now - last_scanned >= RESCAN_COOLDOWN:
                    candidates.append((last_scanned, t))

            candidates.sort(key=lambda x: x[0])
            batch = [t for _, t in candidates[:RESCAN_BATCH]]

            if batch:
                print(f"[rescan] {len(batch)} target(s) due")
                for target in batch:
                    try:
                        await process_rescan(target)
                    except Exception as exc:
                        print(f"[rescan] err: {exc}")
            else:
                print("[rescan] no targets due, idling")

        except Exception as exc:
            print(f"[rescan] loop err: {exc}")

        await asyncio.sleep(RESCAN_IDLE)


async def rescan_single(package_name: str) -> None:
    print(f"[rescan-single] targeting {package_name}")
    try:
        targets = await fetch_rescan_targets()
        target = next((t for t in targets if t.get("packageName") == package_name), None)
        if not target:
            print(f"[rescan-single] no rescan target found for {package_name}")
            return
        _rescan_cache.pop(f"{package_name}@{target.get('versionCode')}", None)
        await process_rescan(target)
    except Exception as exc:
        print(f"[rescan-single] err: {exc}")


@app.on_event("startup")
async def startup() -> None:
    if not VPS_AUTH_SECRET:
        raise RuntimeError("VPS_AUTH_SECRET is not set")
    if RESCAN_PKG:
        print(f"[scanner] --rescan-pkg set: will force rescan {RESCAN_PKG} on startup")
        asyncio.create_task(rescan_single(RESCAN_PKG))
    asyncio.create_task(poll_loop())
    asyncio.create_task(rescan_loop())


MONITORED_SERVICES = [
    "safehaven-hash",
    "safehaven-defs",
    "safehaven-scanner",
    "safehaven-fdroid",
]


def _check_services() -> dict[str, str]:
    statuses: dict[str, str] = {}
    for svc in MONITORED_SERVICES:
        try:
            result = subprocess.run(
                ["systemctl", "is-active", svc],
                capture_output=True,
                text=True,
                timeout=5,
            )
            statuses[svc] = result.stdout.strip()
        except Exception as exc:
            statuses[svc] = f"err: {exc}"
    return statuses


@app.get("/health")
async def health() -> dict[str, Any]:
    engine_status: dict[str, Any] = {"available": False}
    if _engine_mod is not None:
        engine_status["available"] = _engine_mod.is_available()
        err = _engine_mod.load_error()
        if err:
            engine_status["err"] = err
        elif _engine_mod.is_available():
            engine_status["engine"] = _engine_mod._backend.ENGINE_NAME
            engine_status["version"] = _engine_mod._backend.version()

    services = await asyncio.to_thread(_check_services)

    return {
        "ok":            True,
        "hash_api_url":  HASH_API_URL,
        "api_url":       CS_API_URL,
        "poll_interval": POLL_INTERVAL,
        "rescan_cached": len(_rescan_cache),
        "force_rescan":  FORCE_RESCAN,
        "force_done":    len(_force_rescan_done),
        "engine":        engine_status,
        "services":      services,
    }
