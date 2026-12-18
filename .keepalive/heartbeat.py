"""Supabase KeepAlive worker. Never prints project keys."""
import hashlib, hmac, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone

API = os.environ["KEEPALIVE_API_URL"].rstrip("/")
UID = os.environ["KEEPALIVE_USER_ID"]
TOKEN = os.environ["KEEPALIVE_TOKEN"]
TRIGGER = os.environ.get("TRIGGER", "manual")
RUN_ID = os.environ.get("RUN_ID", "local")


def now():
    return datetime.now(timezone.utc).isoformat()


def signed_post(path, payload):
    body = json.dumps(payload, separators=(",", ":")).encode()
    sig = hmac.new(TOKEN.encode(), body, hashlib.sha256).hexdigest()
    req = urllib.request.Request(API + path, data=body, method="POST",
                                 headers={"Content-Type": "application/json", "X-KeepAlive-Signature": sig,
                                          "User-Agent": "KeepAlive-Worker/1.0", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = e.read(500).decode("utf-8", "replace")
        print(f"Dashboard call {path} failed: HTTP {e.code}: {detail}", file=sys.stderr)
        if e.code == 401 and detail.strip() == "Unauthorized":
            print("Hint: KEEPALIVE_API_URL looks like a preview/protected URL. In KeepAlive -> GitHub Integration, set Dashboard URL to your published app URL and click Redeploy worker.", file=sys.stderr)
        raise SystemExit(1)


def ping(p):
    storage = p.get("mode") == "storage"
    base = p['url'].rstrip('/')
    host = urllib.parse.urlparse(base).hostname or ""
    started = now()
    if re.match(r"^(id-preview--|project--)", host, re.I) or re.search(r"\.(lovable\.app|lovableproject\.com)$", host, re.I):
        return dict(project_id=p["id"], ok=False, status=None, duration_ms=0, attempts=1,
                    error="Use your Supabase or Lovable Cloud backend URL (https://<ref>.supabase.co or https://...lovable.cloud), not a frontend preview URL",
                    started_at=started, completed_at=now())
    url = f"{base}/storage/v1/object/list/{p['table']}" if storage else f"{base}/rest/v1/{p['table']}?select={p['column']}&limit={p['limit']}"
    headers = {
        "apikey": p["key"],
        "Accept": "application/json",
        "User-Agent": "KeepAlive-Worker/1.0",
        "Cache-Control": "no-cache, no-store",
        "Pragma": "no-cache",
    }
    data = None
    if storage:
        headers["Content-Type"] = "application/json"
        data = json.dumps({"prefix": "", "limit": 1}).encode()
    else:
        headers["Prefer"] = "count=exact"
    if p["key"].count(".") == 2:
        headers["Authorization"] = "Bearer " + p["key"]
    attempts, status, error, ms = 0, None, None, 0
    queries = 1 if storage else max(1, min(int(p.get("queries", 3)), 5))
    while attempts < 1 + p["retries"]:
        attempts += 1
        t0 = time.time()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers, method="POST" if storage else "GET"), timeout=p["timeout_ms"] / 1000) as r:
                body = r.read(2048)
                ms = int((time.time() - t0) * 1000)
                if not storage and body.strip() == b"[]":
                    print(f"WARN {p['name']}: 200 OK but 0 rows returned (table empty or RLS hides rows)")
                for _ in range(queries - 1):
                    time.sleep(0.15)
                    try:
                        with urllib.request.urlopen(urllib.request.Request(url, headers=headers, method="GET"), timeout=p["timeout_ms"] / 1000) as r2:
                            r2.read(2048)
                    except Exception:
                        break
                return dict(project_id=p["id"], ok=True, status=r.status, duration_ms=ms, attempts=attempts,
                            error=None, started_at=started, completed_at=now())
        except urllib.error.HTTPError as e:
            ms, status = int((time.time() - t0) * 1000), e.code
            raw_err = ""
            try:
                raw_err = e.read(500).decode("utf-8", "replace")
            except Exception:
                pass
            is_json = False
            try:
                is_json = isinstance(json.loads(raw_err), dict)
            except Exception:
                pass
            if e.code == 403 and not is_json:
                error = "HTTP 403 blocked before reaching database — verify Project URL is https://<ref>.supabase.co or https://...lovable.cloud"
            else:
                error = {401: "Invalid API key (401)", 404: "Bucket not found" if storage else "Table not found", 400: "Bucket not found" if storage else "HTTP 400", 403: "Permission denied — check table RLS or bucket policy"}.get(e.code, f"HTTP {e.code}")
            if e.code < 500 and e.code != 429:
                break
        except Exception as e:  # network / timeout
            ms, error = int((time.time() - t0) * 1000), type(e).__name__
        time.sleep(min(2 * attempts, 10))
    return dict(project_id=p["id"], ok=False, status=status, duration_ms=ms, attempts=attempts,
                error=error, started_at=started, completed_at=now())


def main():
    cfg = signed_post("/api/public/worker/config", {"user_id": UID, "trigger": TRIGGER, "ts": int(time.time())})
    projects = cfg.get("projects", [])
    for p in projects:
        print(f"::add-mask::{p['key']}")
        print(f"::add-mask::{p['url']}")
        print(f"::add-mask::{p['id']}")
    print(f"Projects due: {len(projects)}")
    results = []
    for p in projects:
        r = ping(p)
        results.append(r)
        err_suffix = f" error={r['error']}" if r["error"] else ""
        print(f"{'OK  ' if r['ok'] else 'FAIL'} {p['name']} status={r['status']} {r['duration_ms']}ms attempts={r['attempts']}{err_suffix}")
    if results:
        signed_post("/api/public/worker/report", {"user_id": UID, "trigger": TRIGGER, "ts": int(time.time()),
                                                   "execution_id": f"gh-{RUN_ID}", "results": results})
    sys.exit(1 if any(not r["ok"] for r in results) else 0)


if __name__ == "__main__":
    main()
