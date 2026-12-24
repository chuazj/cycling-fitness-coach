"""intervals.icu HTTP client and credential loading. Standard library only."""
import base64
import gzip
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE_URL = "https://intervals.icu/api/v1"

STRAVA_BLOCKED = (
    "Strava does not let intervals.icu share this ride through its API, so there is no power, HR "
    "or duration data for it. Fix: connect the recording source (Zwift, Garmin, Wahoo, ...) directly "
    "in intervals.icu settings, or export the .fit file and run scripts/fit_ingest.py."
)


def is_blocked(activity):
    """True for the empty stub intervals.icu returns in place of a Strava-synced activity."""
    return bool(activity.get("_note"))


class _Response:
    def __init__(self, status_code, body, headers):
        if headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        self.status_code = status_code
        self.text = body.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            try:  # the JSON body of a 403 also holds the profile of the ride owner
                reason = self.json()["error"]
            except (ValueError, KeyError, TypeError):
                reason = self.text[:200]
            raise RuntimeError(f"HTTP {self.status_code}: {reason}")


class _Session:
    def __init__(self, user, password):
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        # The site's Cloudflare rule blocks the default Python-urllib agent (error 1010).
        self.headers = {"Authorization": f"Basic {token}", "Accept-Encoding": "gzip",
                        "User-Agent": "cycling-fitness-coach/1.0"}

    def get(self, url, params=None, timeout=15):
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        try:
            with urllib.request.urlopen(
                    urllib.request.Request(url, headers=self.headers), timeout=timeout) as r:
                return _Response(r.status, r.read(), r.headers)
        except urllib.error.HTTPError as e:
            return _Response(e.code, e.read(), e.headers)
        except urllib.error.URLError as e:
            if isinstance(e.reason, TimeoutError):
                raise TimeoutError(str(e.reason)) from e
            raise ConnectionError(str(e.reason)) from e
        except http.client.HTTPException as e:
            raise ConnectionError(repr(e)) from e


class IntervalsIcuClient:
    def __init__(self, athlete_id, api_key):
        self.athlete_id = athlete_id
        self.session = _Session("API_KEY", api_key)

    def __repr__(self):
        return f"IntervalsIcuClient(athlete_id={self.athlete_id!r})"

    def _get(self, endpoint, params=None):
        url = f"{BASE_URL}{endpoint}"
        for attempt in range(3):
            try:
                r = self.session.get(url, params=params, timeout=15)
            except (ConnectionError, TimeoutError) as e:
                if attempt < 2:
                    delay = 2 ** (attempt + 1)
                    print(f"WARNING: {type(e).__name__} on {endpoint}, retrying in {delay}s...",
                          file=sys.stderr)
                    time.sleep(delay)
                    continue
                raise RuntimeError(f"{type(e).__name__} on {endpoint} after 3 attempts: {e}") from e
            if r.status_code == 401:
                raise RuntimeError(f"Authentication failed (401) for {endpoint} — check API key")
            if r.status_code == 404:
                raise RuntimeError(f"Not found (404): {endpoint} — check activity ID")
            if r.status_code in (429, 502, 503, 504):
                if attempt < 2:
                    delay = 2 ** (attempt + 1)
                    print(f"WARNING: HTTP {r.status_code} on {endpoint}, retrying in {delay}s...",
                          file=sys.stderr)
                    time.sleep(delay)
                    continue
                raise RuntimeError(f"HTTP {r.status_code} on {endpoint} after 3 attempts")
            r.raise_for_status()
            try:
                return r.json()
            except ValueError:
                raise RuntimeError(f"Non-JSON response from {endpoint} (HTTP {r.status_code})")
        # Unreachable by construction: every attempt returns or raises above, and
        # range(3) is never empty. Defensive net so a future refactor that drops a
        # terminal branch can never silently return None in place of response data.
        raise RuntimeError(f"{endpoint}: retry loop exited without a response")

    def get_activity(self, activity_id):
        return self._get(f"/activity/{activity_id}")

    def get_intervals(self, activity_id):
        data = self._get(f"/activity/{activity_id}/intervals")
        # Response is {icu_intervals: [...], icu_groups: [...], ...}
        if isinstance(data, dict):
            return data.get("icu_intervals", [])
        return data

    def get_streams(self, activity_id, types=None):
        if types is None:
            types = ["watts", "heartrate", "cadence"]
        return self._get(f"/activity/{activity_id}/streams.json", {"types": types})

    def get_power_curve(self, activity_id):
        return self._get(f"/activity/{activity_id}/power-curve.json")

    def get_athlete(self):
        return self._get(f"/athlete/{self.athlete_id}")

    def list_activities(self, oldest, newest=None, limit=None, fields=None):
        # Explicit None guards (not truthiness) so an empty-string `newest`
        # doesn't silently drop the upper bound and expand the date range.
        # Matches the project's null-handling convention.
        params = {"oldest": oldest}
        if newest is not None: params["newest"] = newest
        if limit is not None: params["limit"] = limit
        if fields is not None: params["fields"] = fields
        return self._get(f"/athlete/{self.athlete_id}/activities", params)

    def get_wellness(self, oldest, newest=None):
        """Fetch daily wellness records for date range (YYYY-MM-DD strings)."""
        params = {"oldest": oldest}
        if newest is not None: params["newest"] = newest
        return self._get(f"/athlete/{self.athlete_id}/wellness", params)


def load_env(env_path=None):
    """Load .env from the first of: this module's dir, scripts/, or the skill root."""
    if env_path is None:
        script_dir = os.path.dirname(os.path.abspath(__file__))
        # script_dir is scripts/intervals_icu/; walk up to also check
        # scripts/ and the skill root (where .env actually lives).
        candidates = [
            os.path.join(script_dir, ".env"),
            os.path.join(os.path.dirname(script_dir), ".env"),
            os.path.join(os.path.dirname(os.path.dirname(script_dir)), ".env"),
        ]
    else:
        candidates = [env_path]
    for path in candidates:
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, val = line.partition("=")
                    val = val.strip()
                    # Quote-aware value parsing. A quoted value: take the text
                    # between the opening quote and its matching close quote;
                    # anything after (whitespace / trailing comment) is dropped,
                    # and a '#' inside the quotes is preserved. An unquoted
                    # value: strip an inline comment (# preceded by whitespace).
                    if len(val) >= 2 and val[0] in ('"', "'"):
                        close = val.find(val[0], 1)
                        if close != -1:
                            val = val[1:close]
                        # malformed (no closing quote): leave val as-is
                    else:
                        # val was already .strip()-ed above; the split drops
                        # the '\s+#' delimiter, so no trailing strip is needed.
                        val = re.split(r'\s+#', val, maxsplit=1)[0]
                    os.environ.setdefault(key.strip(), val)
            return
