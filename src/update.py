"""Incremental, quota-aware updater for the NBIM voting data.

Run from the repository root:  python src/update.py [--max-requests N]
Safe to stop and rerun: pending work is recomputed from the parquet files.
"""
import argparse
import logging
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import duckdb
import pandas as pd
import requests
from dotenv import load_dotenv
from tqdm import tqdm
from tqdm.contrib.logging import logging_redirect_tqdm

load_dotenv()

BASE = "https://vd.a.nbim.no"
DATA = Path("data")
DAILY_LIMIT = 4500          # the API allows 5000; keep a margin
DELAY = 1.0                 # seconds between requests
FLUSH_EVERY = 250           # requests between saves of the large files

LISTS_DAYS = 7              # how often to download the name/ticker lists
DUE_AFTER = 330             # annual meeting older than this: expect a new one
DORMANT_AFTER = 730         # probably delisted or no longer held
RECHECK_DUE, RECHECK_OTHER, RECHECK_DORMANT = 30, 90, 180
RETRY_FAILED = {"name": 90, "ticker": 90, "meeting": 14}
REFRESH_WINDOW, REFRESH_EVERY = 14, 3   # re-read recent meetings (votes can change)

MEETING_COLS = ["companyId", "companyName", "companyTicker", "isin",
                "meetingDate", "meetingId", "meetingType"]
VOTE_COLS = ["itemOnAgendaId", "managementRec", "proponent", "proposalNumber",
             "proposalSequence", "proposalText", "voteInstruction",
             "voterRationale", "globalVotingGuidelines"]
ALL_COLS = MEETING_COLS + VOTE_COLS

log = logging.getLogger("update")
SHAPE_WARNINGS = [0]


class StopRun(Exception):
    """Quota used up or the API refuses us: save and exit."""


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def atomic_parquet(df, path):
    tmp = path.with_suffix(".tmp")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, path)


class Client:
    def __init__(self, max_requests):
        self.path = DATA / "request_log.parquet"
        self.times = list(pd.read_parquet(self.path)["ts"]) if self.path.exists() else []
        self.left = max_requests
        self.used = 0
        self.session = requests.Session()
        self.session.headers["x-api-key"] = os.environ["NBIM_API_KEY"]

    def save(self):
        atomic_parquet(pd.DataFrame({"ts": pd.Series(self.times, dtype="datetime64[us]")}),
                       self.path)

    def remaining(self):
        cutoff = now() - timedelta(hours=24)
        used = sum(t > cutoff for t in self.times)
        return max(0, min(self.left, DAILY_LIMIT - used))

    def get(self, path):
        """Return the JSON of a successful reply, or None if the item failed."""
        for attempt in range(3):
            cutoff = now() - timedelta(hours=24)
            self.times = [t for t in self.times if t > cutoff]
            if len(self.times) >= DAILY_LIMIT or self.left <= 0:
                raise StopRun("request budget used up")
            time.sleep(DELAY * (1 + 4 * attempt))
            self.times.append(now())          # failed calls count too
            self.left -= 1
            self.used += 1
            if self.used % 25 == 0:
                self.save()
            try:
                r = self.session.get(BASE + path, timeout=30)
                if r.status_code in (401, 403, 429):
                    raise StopRun(f"API answered {r.status_code}")
                if r.status_code >= 500:
                    continue
                body = r.json() if r.status_code == 200 else None
            except (requests.RequestException, ValueError) as e:
                log.warning("%s: %s", path, e)
                continue
            if body and "LimitExceeded" in str(body.get("message", "")):
                raise StopRun("API says LimitExceeded")
            if body is None:
                log.warning("%s: HTTP %s", path, r.status_code)
            return body
        raise StopRun(f"3 failed attempts on {path}, API may be down")


def bar(client, items, desc):
    """Progress bar; its total is capped by the requests still allowed today."""
    return tqdm(items, desc=desc, unit="req", dynamic_ncols=True,
                total=min(len(items), client.remaining()))


class Store:
    def __init__(self):
        self.db = duckdb.connect()
        for t in ("company_info", "tickers_info", "meetings_info"):
            self.db.execute(f"CREATE TABLE {t} AS SELECT * FROM '{DATA / t}.parquet'")
        # Old runs stored ids as '1926606.0'; make them consistent.
        for c in ("companyId", "meetingId"):
            self.db.execute(f"UPDATE meetings_info SET {c} = regexp_replace({c}, '\\.0$', '') "
                            f"WHERE {c} LIKE '%.0'")
        path = DATA / "check_state.parquet"
        df = pd.read_parquet(path) if path.exists() else pd.DataFrame()
        self.state = {(r.kind, r.key): (r.checked, r.ok) for r in df.itertuples()}
        self.votes = {}                 # meeting id -> rows waiting to be written
        self.dirty = set()

    def mark(self, kind, key, ok):
        self.state[(kind, str(key))] = (now(), ok)

    def age(self, kind, key):
        """(days since last check, was it successful)"""
        if (kind, str(key)) not in self.state:
            return 10**6, True
        checked, ok = self.state[(kind, str(key))]
        return (now() - checked).days, ok

    def recently_failed(self, kind, key):
        days, ok = self.age(kind, key)
        return not ok and days < RETRY_FAILED[kind]

    def rows(self, sql, params=None):
        return self.db.execute(sql, params or []).fetchall()

    def add_index_rows(self, table, base, meetings):
        """Append meetings not yet listed under this company/ticker."""
        key = "company" if table == "company_info" else "ticker"
        known = {r[0] for r in self.rows(
            f"SELECT meetingId FROM {table} WHERE {key} = ?", [base[key]])}
        exists = self.rows(f"SELECT 1 FROM {table} WHERE {key} = ? LIMIT 1", [base[key]])
        new = [m for m in meetings if int(m["meetingId"]) not in known]
        if not new and not exists:
            new = [{}]                  # remember a company without meetings
        cols = [r[0] for r in self.rows(f"DESCRIBE {table}")]
        for m in new:
            row = {**base, "meetingId": m.get("meetingId"),
                   "meetingType": m.get("meetingType"),
                   "meetingDate": m.get("meetingDate") or None}
            if table == "company_info" and row["meetingDate"]:
                row["meetingDate"] = row["meetingDate"][:10]
            self.db.execute(f"INSERT INTO {table} VALUES ({','.join('?' * len(cols))})",
                            [row.get(c) for c in cols])
            self.dirty.add(table)

    def flush(self, client):
        if self.votes:
            ids = pd.DataFrame({"id": list(self.votes)})
            new = pd.DataFrame([r for rows in self.votes.values() for r in rows],
                               columns=ALL_COLS, dtype="string")
            self.db.register("ids", ids)
            self.db.register("new", new)
            self.db.execute("DELETE FROM meetings_info WHERE meetingId IN (SELECT id FROM ids)")
            self.db.execute("INSERT INTO meetings_info BY NAME SELECT * FROM new")
            self.db.unregister("ids")
            self.db.unregister("new")
            self.votes = {}
            self.dirty.add("meetings_info")
        for t in self.dirty:
            tmp = DATA / f"{t}.tmp"
            self.db.execute(f"COPY {t} TO '{tmp}' (FORMAT PARQUET)")
            os.replace(tmp, DATA / f"{t}.parquet")
        self.dirty = set()
        # State goes last, so a crash means "check again", never "lost data".
        atomic_parquet(pd.DataFrame(
            [(k, key, c, ok) for (k, key), (c, ok) in self.state.items()],
            columns=["kind", "key", "checked", "ok"]), DATA / "check_state.parquet")
        client.save()


INDEX = """(SELECT id, meetingId, meetingType,
                   TRY_CAST(left(CAST(meetingDate AS VARCHAR), 10) AS DATE) AS d
            FROM company_info
            UNION ALL
            SELECT id, meetingId, meetingType,
                   TRY_CAST(left(CAST(meetingDate AS VARCHAR), 10) AS DATE)
            FROM tickers_info)"""


def companies_in(body):
    """Companies of a reply as a list of dicts. The name and ticker endpoints
    return a list, the company-id endpoint may return one object."""
    if not isinstance(body, dict) or body.get("status") != "success":
        return []
    found = body.get("companies")
    if found is None:
        found = body.get("company")
    if isinstance(found, dict):
        found = [found] if ("id" in found or "meetings" in found) else list(found.values())
    return [c for c in (found or []) if isinstance(c, dict)]


def update_lists(client, store):
    for path, field, item_key, column, filename in (
            ("/v1/ds/companies", "dscompanies", "n", "name", "company_names"),
            ("/v1/ds/tickers", "dstickers", "t", "ticker", "tickers")):
        days, ok = store.age("list", column)
        if ok and days < LISTS_DAYS:
            continue
        body = client.get(path) or {}
        items = body.get(field) or []
        if isinstance(items, dict):
            items = items.get("companies", [])
        values = sorted({i[item_key] for i in items if i.get(item_key)})
        if values:                      # never overwrite a good list with nothing
            atomic_parquet(pd.DataFrame({column: values, "date": str(date.today())}),
                           DATA / f"{filename}.parquet")
            log.info("%s: %d entries", filename, len(values))
        else:
            log.error("%s: unexpected or empty reply", path)
        store.mark("list", column, bool(values))


def add_new(client, store):
    """Query names/tickers that are on the lists but not yet in our index."""
    for kind, list_file, column, table, key, path in (
            ("name", "company_names", "name", "company_info", "company", "/v1/query/company/"),
            ("ticker", "tickers", "ticker", "tickers_info", "ticker", "/v1/query/ticker/")):
        new = store.rows(f"""SELECT DISTINCT {column} FROM '{DATA / list_file}.parquet'
                             WHERE {column} NOT IN (SELECT {key} FROM {table}
                                                    WHERE {key} IS NOT NULL)""")
        new = [v for (v,) in new if v and not store.recently_failed(kind, v)]
        log.info("%d new %ss to query", len(new), kind)
        for i, value in enumerate(bar(client, new, f"New {kind}s"), 1):
            found = companies_in(client.get(path + quote(value, safe="")))
            for c in found:
                base = {"company": value, "ticker": value, "name": c.get("name"),
                        "country": c.get("country"), "id": c.get("id"),
                        "isin": c.get("isin")}
                if table == "company_info":
                    base["ticker"] = c.get("Ticker") or c.get("ticker")
                store.add_index_rows(table, base, c.get("meetings") or [])
                store.mark("id", c.get("id"), True)
            store.mark(kind, value, bool(found))
            if i % FLUSH_EVERY == 0:
                store.flush(client)


def due_companies(store):
    """Companies to re-check, most urgent first, each with the name and/or
    ticker that worked before: [(id, name or None, ticker or None), ...]"""
    today = date.today()
    found = store.rows(f"""SELECT id,
        coalesce(max(d) FILTER (meetingType ILIKE '%annual%'), max(d))
        FROM {INDEX} WHERE id IS NOT NULL GROUP BY id""")
    names = dict(store.rows("SELECT id, any_value(company) FROM company_info "
                            "WHERE id IS NOT NULL AND company IS NOT NULL GROUP BY id"))
    tickers = dict(store.rows("SELECT id, any_value(ticker) FROM tickers_info "
                              "WHERE id IS NOT NULL AND ticker IS NOT NULL GROUP BY id"))
    due = []
    for cid, last in found:
        age = (today - last).days if last else 10**6
        if age > DORMANT_AFTER:
            priority, wait = 2, RECHECK_DORMANT
        elif age > DUE_AFTER:
            priority, wait = 0, RECHECK_DUE
        else:                           # catches special meetings
            priority, wait = 1, RECHECK_OTHER
        since, _ = store.age("id", cid)
        if since >= wait and (cid in names or cid in tickers):
            due.append((priority, -since, cid))
    return [(cid, names.get(cid), tickers.get(cid)) for *_, cid in sorted(due)]


def refresh_company(client, store, cid, name, ticker):
    """Same two endpoints as company_info_query / ticker_info_query: ask by
    company name; if that finds nothing, ask by ticker."""
    attempts = []
    if name:
        attempts.append(("company_info", "/v1/query/company/", name))
    if ticker:
        attempts.append(("tickers_info", "/v1/query/ticker/", ticker))
    for table, path, value in attempts:
        body = client.get(path + quote(value, safe=""))
        found = [c for c in companies_in(body) if str(c.get("id")) == str(cid)]
        if not found:
            if body is not None and SHAPE_WARNINGS[0] < 3:
                SHAPE_WARNINGS[0] += 1
                log.warning("No company %s in reply for %r: %s", cid, value, str(body)[:600])
            continue
        c = found[0]
        if table == "company_info":
            base = store.rows("SELECT company, name, country, ticker, id, isin "
                              "FROM company_info WHERE id = ? AND company = ? LIMIT 1",
                              [cid, value])[0]
            base = dict(zip(["company", "name", "country", "ticker", "id", "isin"], base))
        else:
            base = store.rows("SELECT ticker, country, id, isin FROM tickers_info "
                              "WHERE id = ? AND ticker = ? LIMIT 1", [cid, value])[0]
            base = dict(zip(["ticker", "country", "id", "isin"], base))
        store.add_index_rows(table, base, c.get("meetings") or [])
        store.mark("id", cid, True)
        return True
    store.mark("id", cid, False)
    return False


def fetch_meeting(client, store, mid, have_it):
    body = client.get(f"/v1/query/meeting/{mid}") or {}
    meeting = body.get("meeting") if body.get("status") == "success" else None
    if not meeting:
        store.mark("meeting", mid, False)
        return
    votes = meeting.get("meetingVotes") or []
    if votes or not have_it:            # don't replace stored votes with nothing
        base = {c: meeting.get(c) for c in MEETING_COLS}
        base["meetingId"] = mid
        store.votes[str(mid)] = [
            {k: (None if v in (None, "") else str(v))
             for k, v in {**base, **{c: vote.get(c) for c in VOTE_COLS}}.items()}
            for vote in (votes or [{}])]
    store.mark("meeting", mid, True)


def fetch_missing_meetings(client, store):
    store.flush(client)
    missing = store.rows(f"""SELECT meetingId FROM {INDEX}
        WHERE meetingId IS NOT NULL AND CAST(meetingId AS VARCHAR) NOT IN
              (SELECT meetingId FROM meetings_info WHERE meetingId IS NOT NULL)
        GROUP BY meetingId ORDER BY max(d) DESC""")
    missing = [m for (m,) in missing if not store.recently_failed("meeting", m)]
    log.info("%d meetings to download", len(missing))
    for i, mid in enumerate(bar(client, missing, "Meetings"), 1):
        fetch_meeting(client, store, mid, have_it=False)
        if i % FLUSH_EVERY == 0:
            store.flush(client)


def refresh_recent_meetings(client, store):
    since = date.today() - timedelta(days=REFRESH_WINDOW)
    recent = store.rows("""SELECT DISTINCT CAST(meetingId AS BIGINT) FROM meetings_info
        WHERE TRY_CAST(left(meetingDate, 10) AS DATE) >= ?""", [since])
    recent = [m for (m,) in recent if store.age("meeting", m)[0] >= REFRESH_EVERY]
    for mid in bar(client, recent, "Refresh recent meetings"):
        fetch_meeting(client, store, mid, have_it=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-requests", type=int, default=DAILY_LIMIT)
    args = parser.parse_args()
    Path("logs").mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[logging.FileHandler("logs/update.log"), logging.StreamHandler()])

    with logging_redirect_tqdm():
        client, store = Client(args.max_requests), Store()
        try:
            update_lists(client, store)
            refresh_recent_meetings(client, store)
            fetch_missing_meetings(client, store)
            add_new(client, store)
            fetch_missing_meetings(client, store)

            due = due_companies(store)
            log.info("%d companies due for a check", len(due))
            successes = 0
            for i, (cid, name, ticker) in enumerate(bar(client, due, "Company updates"), 1):
                successes += refresh_company(client, store, cid, name, ticker)
                if i == 25 and not successes:
                    raise StopRun("first 25 company lookups all failed; see the log")
                if i % 500 == 0:
                    fetch_missing_meetings(client, store)
                elif i % FLUSH_EVERY == 0:
                    store.flush(client)
            fetch_missing_meetings(client, store)
        except StopRun as reason:
            log.warning("Stopping: %s", reason)
        finally:
            store.flush(client)
            log.info("Requests made in this run: %d", client.used)


if __name__ == "__main__":
    main()