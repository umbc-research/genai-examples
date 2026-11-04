#!/usr/bin/env python3
"""GenAI gateway usage report (using /spend/logs/v2 aggregation)"""

import json
import os
import re
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone

GATEWAY = os.environ.get("GATEWAY", "https://gateway.aws.genai.umbc.edu")
MAX_WINDOW_DAYS = 31
DEBUG = os.environ.get("DEBUG")

SECRET_RE = re.compile(r"([?&]key=)[^&]+")
KEY_TOKEN_RE = re.compile(r"(sk-|pk-|sk-proj-)[A-Za-z0-9._*\-]{3,}")

def redact(text):
    text = text or ""
    text = SECRET_RE.sub(r"\1***REDACTED***", text)
    return KEY_TOKEN_RE.sub(r"\1***REDACTED***", text)

def warn(msg):
    if DEBUG:
        print(f"[debug] {msg}", file=sys.stderr)


# ----------------------------- HTTP helper -----------------------------
def api_get(path, token, timeout=60):
    req = urllib.request.Request(f"{GATEWAY}{path}",
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return {"_error": f"HTTP {e.code}: {e.read().decode()[:200]}", "path": redact(path)}
    except (urllib.error.URLError, TimeoutError) as e:
        return {"_error": f"timeout/connection error: {e}", "path": redact(path)}
    except json.JSONDecodeError:
        return {"_error": "non-JSON response", "path": redact(path)}


# ----------------------------- formatting helpers -----------------------------
def money(v):
    return f"${(v or 0):.2f}"

def fmt_date(dt):
    return dt.strftime("%Y-%m-%d") if dt else None

def to_dt(s):
    """Parse epoch number or ISO string -> aware UTC datetime, or None."""
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return datetime.fromtimestamp(float(s), tz=timezone.utc)
    s = str(s).replace("Z", "").split(".")[0]
    try:
        dt = datetime.fromisoformat(s)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
    except ValueError:
        return None

def fmt_duration(d):
    if d is None:
        return None
    if isinstance(d, (int, float)):
        return f"{int(d)}d"
    s = str(d)
    if s.isdigit():
        return f"{s}d"
    return s

def parse_duration(d):
    if not d:
        return None
    if isinstance(d, (int, float)):
        return timedelta(days=int(d))
    s = str(d)
    if s.isdigit():
        return timedelta(days=int(s))
    try:
        n, unit = int(s[:-1]), s[-1]
    except (ValueError, IndexError):
        return None
    return {"d": timedelta(days=n), "h": timedelta(hours=n),
            "m": timedelta(minutes=n), "s": timedelta(seconds=n)}.get(unit)

def time_until(reset_raw):
    target = to_dt(reset_raw)
    if target is None:
        return None
    secs = max(0, int(target.timestamp() - time.time()))
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d > 0:
        return f"{d}d {h}h"
    if h > 0:
        return f"{h}h {m}m"
    return f"{m}m"

def cycle_start(reset_raw, duration):
    end = to_dt(reset_raw)
    dur = parse_duration(duration)
    if end and dur:
        return end - dur
    return None

def cycle_start_floor(reset_raw):
    end = to_dt(reset_raw)
    if end is None:
        return None
    month = end.month - 1
    year = end.year
    if month == 0:
        month = 12
        year -= 1
    return end.replace(year=year, month=month, day=1, hour=0, minute=0,
                       second=0, microsecond=0)

def cycle_days_member(reset_raw):
    end = to_dt(reset_raw)
    start = cycle_start_floor(reset_raw)
    if end and start:
        return (end - start).days
    return None

def next_month_first(reset_raw):
    end = to_dt(reset_raw)
    if end is None:
        return None
    if end.day == 1 and end.hour == 0 and end.minute == 0 and end.second == 0:
        return end
    month = end.month + 1
    year = end.year
    if month == 13:
        month = 1
        year += 1
    return end.replace(year=year, month=month, day=1, hour=0, minute=0,
                       second=0, microsecond=0)

def normalize_model_name(name):
    if not name:
        return name
    n = name.lower().strip()
    if n.startswith("bedrock/"):
        n = n[len("bedrock/"):]
    for prefix in ("us.", "eu.", "ap."):
        if n.startswith(prefix):
            n = n[len(prefix):]
    if n.startswith("anthropic."):
        n = n[len("anthropic."):]
    n = re.sub(r"-\d{8}-v\d+(?::\d+)?$", "", n)
    n = re.sub(r"-v\d+(?::\d+)?$", "", n)
    n = n.replace(" ", "-").replace(".", "-")
    n = re.sub(r"-+", "-", n)
    return n

def merge_by_canonical(spend_dict):
    merged = {}
    for model, spend in spend_dict.items():
        canonical = normalize_model_name(model)
        merged[canonical] = merged.get(canonical, 0.0) + spend
    return merged


# ----------------------------- spend from /spend/logs/v2 -----------------------------
def fetch_user_logs(token, uid, start_date, end_date, page_size=100):
    """One window of /spend/logs/v2, following pagination. Returns (rows, ok)."""
    rows = []
    page = 1
    while True:
        path = (f"/spend/logs/v2?user_id={uid}"
                f"&start_date={start_date}&end_date={end_date}"
                f"&page={page}&page_size={page_size}")
        resp = api_get(path, token)
        if isinstance(resp, dict) and "_error" in resp:
            warn(f"logs fetch failed: {resp['_error']} path={resp.get('path')}")
            return [], False
        page_rows = (resp.get("data", resp.get("logs", []))
                     if isinstance(resp, dict) else resp)
        if not isinstance(page_rows, list) or not page_rows:
            break
        rows.extend(page_rows)
        if len(page_rows) < page_size:
            break
        page += 1
    return rows, True

def fetch_logs_window(token, uid, start_dt, end_dt, page_size=100):
    """Fetch [start_dt, end_dt] in <=MAX_WINDOW_DAYS chunks. Returns (rows, ok)."""
    if not start_dt or not end_dt or start_dt >= end_dt:
        return [], False
    rows = []
    cur = start_dt
    while cur < end_dt:
        nxt = min(cur + timedelta(days=MAX_WINDOW_DAYS), end_dt)
        chunk, ok = fetch_user_logs(token, uid, fmt_date(cur), fmt_date(nxt), page_size)
        if not ok:
            return [], False
        rows.extend(chunk)
        cur = nxt
    return rows, True

def fetch_logs_with_retry(token, uid, start_dt, end_dt, attempts=3):
    for attempt in range(attempts):
        rows, ok = fetch_logs_window(token, uid, start_dt, end_dt)
        if ok:
            return rows, True
        if attempt < attempts - 1:
            time.sleep(2)
    return [], False

def sum_logs(rows, team_id=None, since_dt=None):
    total = 0.0
    for r in rows:
        if not isinstance(r, dict):
            continue
        if team_id is not None and r.get("team_id") != team_id:
            continue
        ts = to_dt(r.get("startTime") or r.get("created_at") or r.get("timestamp"))
        if since_dt and ts and ts < since_dt:
            continue
        total += r.get("spend", 0) or 0
    return total

def sum_logs_by_model(rows, team_id=None, since_dt=None):
    totals = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        if team_id is not None and r.get("team_id") != team_id:
            continue
        ts = to_dt(r.get("startTime") or r.get("created_at") or r.get("timestamp"))
        if since_dt and ts and ts < since_dt:
            continue
        model = r.get("model") or "unknown"
        if not model or str(model).lower() == "unknown":
            continue
        totals[model] = totals.get(model, 0.0) + (r.get("spend", 0) or 0)
    return totals


# ------------------------------- main -------------------------------
def main():
    api_key = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("API_KEY")
    if not api_key or (len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help")):
        print(__doc__)
        print("\nOptions:")
        print("  -h, --help       Show this help message and exit")
        print("\nDescription:")
        print("  Tracks Open WebUI/LiteLLM budget usage for users")
        print("\nEnvironment variables (optional):")
        print("  API_KEY          Your gateway API key (alternative to passing as argument)")
        print("  DEBUG            Print fetch failures to stderr")
        print("\nExamples:")
        print("  python3 usage_report.py sk-your-api-key")
        print("  (DEBUG=1) API_KEY=sk-your-api-key python3 usage_report.py")
        sys.exit(0 if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help") else 1)
    
    print("------------------------ NOTICE -----------------------")
    print("Note: this report queries several endpoints and may take a minute or two "
          "(chunked spend-log fetches with retries).", file=sys.stderr, flush=True)
    print("-------------------------------------------------------")
    
    # ---- key info ----
    key_resp = api_get(f"/key/info?key={api_key}", api_key)
    if "_error" in key_resp:
        sys.exit(f"Error fetching key info: {key_resp['_error']}")
    if "error" in key_resp or "detail" in key_resp:
        sys.exit(f"Gateway error: {key_resp.get('error') or key_resp.get('detail')}")

    info = key_resp.get("info", {})
    uid = info.get("user_id")
    key_team_id = info.get("team_id")
    key_spend = info.get("spend") or 0

    # ---- user creation date from /v2/user/info (authoritative) ----
    created_at = info.get("created_at")
    if uid:
        ur = api_get(f"/v2/user/info?user_id={uid}", api_key)
        if "_error" not in ur and isinstance(ur, dict):
            user_info = ur.get("user_info", ur)
            created_at = user_info.get("created_at") or created_at

    # ---- available models ----
    models_resp = api_get("/v1/models", api_key)
    available_models = [m.get("id") for m in (models_resp.get("data") or []) if m.get("id")]

    # ---- governing team ----
    team = {}
    gov_budget = None
    has_cycle = False
    if key_team_id:
        tr = api_get(f"/team/info?team_id={key_team_id}", api_key)
        team = tr.get("team_info", tr) if "_error" not in tr else {}
        gov_budget = team.get("max_budget")
        has_cycle = bool(team.get("budget_duration") or team.get("budget_reset_at"))

    # ---- team-member budget ----
    member_bt = team.get("team_member_budget_table") or {}
    if isinstance(member_bt, dict) and member_bt.get("max_budget") is None and key_team_id:
        mr = api_get(f"/team/{key_team_id}/members/me", api_key)
        if "_error" not in mr and isinstance(mr, dict):
            member_bt = mr.get("litellm_budget_table") or {}
    key_budget = member_bt.get("max_budget") if isinstance(member_bt, dict) else None
    key_cycle = (member_bt.get("budget_duration") or member_bt.get("duration")) if isinstance(member_bt, dict) else None
    key_reset = (member_bt.get("budget_reset_at") or member_bt.get("reset_at")) if isinstance(member_bt, dict) else None
    if key_budget is None:
        key_budget = team.get("max_budget")
    if key_cycle is None:
        key_cycle = team.get("budget_duration")
    if key_reset is None:
        key_reset = team.get("budget_reset_at")

    # ---- teams to display (reuse governing team fetch; no duplicate /team/info) ----
    teams = []
    if key_team_id:
        obj = dict(team) if isinstance(team, dict) else {}
        obj["resolved_team_id"] = key_team_id
        teams.append(obj)

    # ---- date windows ----
    now = datetime.now(tz=timezone.utc)
    end_date = now + timedelta(days=1)          # tomorrow: full run day is included
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    team_since = cycle_start(team.get("budget_reset_at"), team.get("budget_duration")) if key_team_id else None

    correct_reset = next_month_first(key_reset) if key_reset else None
    since = cycle_start_floor(correct_reset) if correct_reset else None
    if since and since > now:
        since = None

    lifetime_start = to_dt(created_at) or now
    if lifetime_start > now:
        lifetime_start = now                    # safety clamp

    # ---- ONE chunked fetch (lifetime superset) -> derive every figure ----
    my_team_spend = my_member_spend = lifetime_spend = None
    model_month_spend = {}
    model_lifetime_spend = {}
    lifetime_ok = False

    if uid:
        log_rows, logs_ok = fetch_logs_with_retry(api_key, uid, lifetime_start, end_date)
        if logs_ok:
            lifetime_ok = True
            lifetime_spend = sum_logs(log_rows, team_id=None, since_dt=lifetime_start)
            my_member_spend = sum_logs(log_rows, team_id=key_team_id, since_dt=since) if since else None
            my_team_spend = sum_logs(log_rows, team_id=key_team_id, since_dt=team_since) if team_since else None
            model_month_spend = merge_by_canonical(
                sum_logs_by_model(log_rows, team_id=None, since_dt=month_start))
            model_lifetime_spend = merge_by_canonical(
                sum_logs_by_model(log_rows, team_id=None, since_dt=lifetime_start))

    models = info.get("models") or []

    # ============================ render ============================
    line = "=" * 55
    print(line)
    print("            GenAI Gateway — API Key Usage Report")
    print(line)
    print(f"Key alias      : {info.get('key_alias') or '—'}")
    print(f"User           : {info.get('user_id') or '—'}")
    print(f"Team           : {info.get('team_id') or '—'}")
    print(f"Models allowed : {'all' if not models else ', '.join(models)}")
    print()

    print("------------------------ SPEND ------------------------")
    if my_team_spend is not None:
        pct = f" ({my_team_spend / gov_budget * 100:.1f}% of team budget)" if gov_budget else ""
        if has_cycle:
            print(f"Cycle spend    : {money(my_team_spend)}{pct}  [personal spend per current team cycle]")
        else:
            print(f"Team spend     : {money(my_team_spend)}{pct}  [no budget cycle - all-time]")
    else:
        label = "Cycle spend" if has_cycle else "Team spend"
        print(f"{label:<14} : spend logs not accessible (run the script again)")
    if lifetime_spend is not None:
        since_str = f" (since {str(created_at)[:10]})" if created_at else ""
        print(f"Lifetime spend : {money(lifetime_spend)}{since_str}  [all user keys - all-time]")
    else:
        print("Lifetime spend : spend logs not accessible (run the script again)")
    print()

    print("--------------------- TEAM BUDGETS --------------------")
    if not teams:
        print("  (no team budgets — usage is key- or user-managed)")
    for t in teams:
        tid = t.get("resolved_team_id")
        name = t.get("team_alias") or tid or "—"
        tbudget = t.get("max_budget")
        tspend = t.get("spend") or 0
        gov = "  ← governs this key" if tid == key_team_id else ""
        print(f"  • {name}{gov}")
        if tbudget is not None:
            print(f"      Budget       : {money(tbudget)}")
            print(f"      Team usage   : {money(tspend)} [whole team current cycle spend]")
            print(f"      Remaining    : {money(tbudget - tspend)}")
        else:
            print("      Budget        : unlimited")
            print(f"      Team usage   : {money(tspend)}")
        cyc = t.get("budget_duration")
        reset = t.get("budget_reset_at")
        if cyc or reset:
            tleft = time_until(reset)
            print(f"      Cycle period : {cyc or '—'}")
            print("      Resets       : "
                  + (f"{reset}" + (f" (in {tleft})" if tleft else "") if reset else "—"))
            tstart = cycle_start(reset, cyc)
            if tstart:
                print(f"      Cycle start  : {tstart.isoformat()}")
        else:
            print("      Cycle period : none (no reset)")
    print()

    print("--------------------- TEAM MEMBER LIMITS ----------------------")
    if key_budget is not None:
        print(f"Member spend            : {money(key_spend)} [current personal key - all-time]")
        print(f"Member budget           : {money(key_budget)}")
        if my_member_spend is not None:
            print(f"Member usage            : {money(my_member_spend)} [current personal key cycle spend]")
            print(f"Member remaining budget : {money(key_budget - my_member_spend)}")
        else:
            print(f"Member usage            : {money(key_spend)} [all-time key spend — cycle data unavailable]")
            print(f"Member remaining budget : {money(key_budget - key_spend)} [approximate]")
    else:
        print(f"Member spend            : {money(key_spend)}")
        print("Member budget           : unlimited")
        usage = my_member_spend if my_member_spend is not None else key_spend
        print(f"Member usage            : {money(usage)}")

    if key_cycle or key_reset:
        monthly_cycle = cycle_days_member(correct_reset) if correct_reset else None
        kcyc = f"{monthly_cycle}d" if monthly_cycle else (fmt_duration(key_cycle) or "none (no reset)")
        tleft = time_until(correct_reset)
        kreset = (f"{correct_reset.isoformat()}" + (f" (in {tleft})" if tleft else "")
                  if correct_reset else "—")
        print(f"Cycle period            : {kcyc}")
        print(f"Resets                  : {kreset}")
        kstart = cycle_start_floor(correct_reset)
        if kstart:
            print(f"Cycle start             : {kstart.isoformat()}")
    else:
        print("Cycle period            : none (no reset)")
    print()

    print("--------------------- MODEL USAGE ----------------------")
    print(f"  (Models used by key — month to date since {month_start:%Y-%m-%d})")
    print()

    all_models_to_show = (set(normalize_model_name(m) for m in available_models)
                          | set(model_month_spend)
                          | set(model_lifetime_spend))

    printed_any = False
    for model in sorted(all_models_to_show):
        if model.lower() == "unknown":
            continue
        month_val = model_month_spend.get(model, 0.0)
        lifetime_val = model_lifetime_spend.get(model, 0.0)
        if month_val == 0 and lifetime_val == 0:
            continue
        printed_any = True
        print(f"  - {model}")
        print(f"        Month spend : {money(month_val)}")
        print(f"        Lifetime    : {money(lifetime_val) if lifetime_ok else '(n/a)'}")

    if not printed_any:
        print("  No model usage in this window." if lifetime_ok
              else "  Model usage data not available (fetch failed).")
    print()


if __name__ == "__main__":
    main()
