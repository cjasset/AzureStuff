"""Fetch one placement configuration for the explorer, with a persistent cache and API cooldown."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid

ROOT = Path(__file__).resolve().parents[1]
COOLDOWN = timedelta(minutes=30)
VERSIONS = {"regular": "2026-10-05-preview", "spot": "2025-06-05"}


class PlacementError(Exception):
    """An actionable failure that must be shown to the caller."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def utcnow():
    return datetime.now(timezone.utc)


def stamp(value):
    return value.isoformat().replace("+00:00", "Z")


def timestamp(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Timestamp must include a time zone.")
    return result.astimezone(timezone.utc)


def configuration(subscription, region, sku, count, mode="regular", zonal=False):
    try:
        subscription = str(uuid.UUID(subscription))
    except (ValueError, AttributeError) as error:
        raise PlacementError("Subscription must be a UUID.") from error
    if not re.fullmatch(r"[a-z][a-z0-9]+", region):
        raise PlacementError("Use an Azure region name such as eastus, not its display name.")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]+", sku):
        raise PlacementError("VM SKU contains invalid characters.")
    if type(count) is not int or not 1 <= count <= 2_147_483_647:
        raise PlacementError("Instance count must be a positive 32-bit integer.")
    if mode not in VERSIONS or type(zonal) is not bool:
        raise PlacementError("Select regular or spot and an explicit regional/zonal scope.")
    return {
        "subscriptionId": subscription, "region": region, "sku": sku,
        "desiredCount": count, "mode": mode, "availabilityZones": zonal,
    }


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise PlacementError(f"Cannot read state file {path}: {error}. No API call made.") from error


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as output:
            json.dump(value, output, indent=2)
            output.write("\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def subscription_lock(directory, subscription):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{subscription}.lock"
    try:
        handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as error:
        raise PlacementError(
            f"Another request holds {path}. No API call made. If a process crashed, "
            "confirm its PID is no longer running before removing that specific lock."
        ) from error
    try:
        with os.fdopen(handle, "w", encoding="ascii") as output:
            output.write(str(os.getpid()))
        yield
    finally:
        path.unlink()


def retry_after(value, now):
    if not value:
        return now
    try:
        return now + timedelta(seconds=max(0, int(value)))
    except ValueError:
        try:
            result = parsedate_to_datetime(value)
            if result.tzinfo is None:
                raise ValueError("Missing timezone")
            return result.astimezone(timezone.utc)
        except (ValueError, TypeError, OverflowError) as error:
            raise PlacementError(f"Server returned invalid Retry-After: {value!r}.") from error


def access_token(subscription):
    executable = shutil.which("az")
    if not executable:
        raise PlacementError("Azure CLI is missing. Install it and run az login first.")
    result = subprocess.run(
        [executable, "account", "get-access-token", "--subscription", subscription,
         "--resource", "https://management.azure.com/", "--output", "json"],
        capture_output=True, text=True, timeout=90, check=False,
    )
    if result.returncode:
        raise PlacementError(f"Azure CLI authentication failed: {result.stderr.strip()}")
    try:
        token = json.loads(result.stdout)["accessToken"]
    except (ValueError, KeyError, TypeError) as error:
        raise PlacementError("Azure CLI did not return an access token.") from error
    if not isinstance(token, str) or not token:
        raise PlacementError("Azure CLI returned an empty access token.")
    return token


def request_score(config, token):
    url = (
        f"https://management.azure.com/subscriptions/{config['subscriptionId']}"
        f"/providers/Microsoft.Compute/locations/{config['region']}"
        f"/placementScores/{config['mode']}/generate?api-version={VERSIONS[config['mode']]}"
    )
    body = {
        "desiredLocations": [config["region"]],
        "desiredSizes": [{"sku": config["sku"]}],
        "desiredCount": config["desiredCount"],
        "availabilityZones": config["availabilityZones"],
    }
    request = Request(url, data=json.dumps(body).encode("utf-8"), method="POST", headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json",
    })
    # urllib makes no automatic retry for HTTP 429 or server failures.
    with build_opener(NoRedirect()).open(request, timeout=90) as response:
        return json.load(response)


def make_snapshot(config, response, now):
    if not isinstance(response, dict) or not isinstance(response.get("placementScores"), list):
        raise PlacementError("Placement API returned no placementScores array; no usable snapshot written.")
    for field in ("desiredCount", "availabilityZones"):
        if field in response and (type(response[field]) is not type(config[field])
                                  or response[field] != config[field]):
            raise PlacementError(f"Placement API echoed a different {field}; no usable snapshot written.")
    scores = []
    seen = set()
    for row in response["placementScores"]:
        if not isinstance(row, dict):
            raise PlacementError("Placement API returned a malformed score row.")
        if (not isinstance(row.get("region"), str) or not isinstance(row.get("sku"), str)
                or row["region"].lower() != config["region"]
                or row["sku"].lower() != config["sku"].lower()
                or not isinstance(row.get("score"), str) or not row["score"]):
            raise PlacementError("Placement API returned a score with a different or incomplete scope.")
        zone = row.get("availabilityZone", "")
        if not isinstance(zone, str) or (config["availabilityZones"] and not zone):
            raise PlacementError("Placement API returned a missing or invalid zone.")
        if not config["availabilityZones"] and zone:
            raise PlacementError("Placement API returned a zonal score for a regional request.")
        if zone in seen:
            raise PlacementError("Placement API returned duplicate scores for the same scope.")
        preference = row.get("placementPreference")
        quota = row.get("isQuotaAvailable")
        if preference is not None and (type(preference) is not int or preference < 0):
            raise PlacementError("Placement API returned an invalid placementPreference.")
        if quota is not None and type(quota) is not bool:
            raise PlacementError("Placement API returned an invalid isQuotaAvailable hint.")
        seen.add(zone)
        scores.append({
            "region": row["region"], "sku": row["sku"], "availabilityZone": zone,
            "score": row["score"], "placementPreference": row.get("placementPreference"),
            "isQuotaAvailable": row.get("isQuotaAvailable"),
        })
    return {
        "schemaVersion": 1, **config, "apiVersion": VERSIONS[config["mode"]],
        "fetchedAt": stamp(now), "expiresAt": stamp(now + COOLDOWN),
        "scores": scores,
        "warning": (
            "Spot backup signal ONLY: not evidence of regular-VM capacity or eviction safety."
            if config["mode"] == "spot" else
            "Regular-VM point-in-time likelihood only; no capacity is reserved."
        ),
    }


def acquire(config, directory, fetch=request_score, token_provider=access_token, clock=utcnow):
    directory = Path(directory)
    key = hashlib.sha256(json.dumps(config, sort_keys=True).encode("ascii")).hexdigest()
    cached_path = directory / f"score-{key}.json"
    state_path = directory / f"{config['subscriptionId']}-{config['mode']}-cooldown.json"
    with subscription_lock(directory, config["subscriptionId"]):
        now = clock()
        if cached_path.exists():
            cached = read_json(cached_path)
            try:
                valid = (
                    cached["schemaVersion"] == 1
                    and all(cached.get(name) == value for name, value in config.items())
                    and isinstance(cached["scores"], list)
                    and timestamp(cached["fetchedAt"]) <= now < timestamp(cached["expiresAt"])
                    and timestamp(cached["expiresAt"]) - timestamp(cached["fetchedAt"]) == COOLDOWN
                )
            except (KeyError, ValueError, TypeError, AttributeError) as error:
                raise PlacementError(f"Invalid cached snapshot {cached_path}; no API call made.") from error
            if valid:
                return cached, True
        if state_path.exists():
            state = read_json(state_path)
            try:
                blocked_until = timestamp(state["notBefore"])
            except (KeyError, ValueError, TypeError, AttributeError) as error:
                raise PlacementError(f"Invalid cooldown state {state_path}; no API call made.") from error
            if now < blocked_until:
                raise PlacementError(
                    f"{config['mode']} scoring cooldown for this subscription lasts until "
                    f"{stamp(blocked_until)}. No API call made. Reuse an existing snapshot; "
                    "do not change configurations or clear state to bypass throttling."
                )
        token = token_provider(config["subscriptionId"])
        attempted_at = clock()
        state = {"lastAttempt": stamp(attempted_at), "notBefore": stamp(attempted_at + COOLDOWN)}
        write_json(state_path, state)
        try:
            response = fetch(config, token)
        except HTTPError as error:
            now = clock()
            deadline = max(timestamp(state["notBefore"]), now + COOLDOWN)
            value = error.headers.get("Retry-After") if error.headers else None
            malformed_header = ""
            try:
                deadline = max(deadline, retry_after(value, now))
            except PlacementError as header_error:
                malformed_header = f" {header_error}"
            state.update(notBefore=stamp(deadline), httpStatus=error.code)
            write_json(state_path, state)
            raise PlacementError(
                f"{config['mode']} placement request failed: HTTP {error.code}. "
                f"No retry or Spot fallback was attempted. Next allowed attempt: {stamp(deadline)}."
                + (" Regular scoring requires approved subscription access and recommendation permissions."
                   if error.code == 403 and config["mode"] == "regular" else "")
                + malformed_header
            ) from error
        except (URLError, TimeoutError, OSError, ValueError) as error:
            raise PlacementError(
                f"Placement request failed: {error}. Cooldown retained; no retry or fallback attempted."
            ) from error
        snapshot = make_snapshot(config, response, clock())
        write_json(cached_path, snapshot)
        return snapshot, False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--subscription", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--sku", required=True)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--mode", choices=VERSIONS, default="regular")
    parser.add_argument("--zonal", action="store_true", help="Evaluate this count independently in each returned zone.")
    parser.add_argument("--cache-dir", type=Path, default=ROOT / "cache")
    parser.add_argument("--output", type=Path, default=ROOT / "evidence" / "placement-snapshot.json")
    args = parser.parse_args(argv)
    try:
        config = configuration(args.subscription, args.region, args.sku, args.count, args.mode, args.zonal)
        snapshot, cached = acquire(config, args.cache_dir)
        write_json(args.output, snapshot)
    except (PlacementError, OSError, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print(f"{'CACHE HIT (zero score calls)' if cached else 'Fetched (one score call)'}: {args.output}")
    print(snapshot["warning"])
    print("Paste the JSON into the workbook's Placement snapshot parameter. It is not a live capacity guarantee.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
