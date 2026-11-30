
"""
Collecting public Tumblr posts for one tag using pytumblr.

Using instructions:
    export TUMBLR_API_KEY="your_consumer_key"   (PowerShell: $env:TUMBLR_API_KEY="...")
    python collect.py --tag "streetwear" --start-date 2026-08-01 --end-date 2026-10-31

Output:
    data/raw/<tag>.jsonl        raw posts, one JSON object per line
    data/raw/<tag>.state.json   resume cursor
"""
import argparse
import functools
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytumblr
import requests


MAX_GAP = 12 * 3600 

def day_to_ts(day: str, end_of_day: bool = False) -> int:
    dt = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    if end_of_day:
        dt += timedelta(days=1)
    return int(dt.timestamp())


def fmt_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def safe_stem(tag: str) -> str:
    """tag into a filesystem-safe filename."""
    return re.sub(r"[^a-zA-Z0-9_-]", "_", tag)


def load_seen(path: Path) -> set:
    if not path.exists():
        return set()
    seen: set[str] = set()
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                post = json.loads(line)
            except json.JSONDecodeError:
                continue

            post_id = post.get("id_string") or post.get("id")
            if post_id is not None:
                seen.add(str(post_id))

    return seen


def load_cursor(state_path: Path, window: list):
    if not state_path.exists():
        return None
    try:
        s = json.loads(state_path.read_text())
    except json.JSONDecodeError:
        return None
    if s.get("window") == list(window):
        return s.get("before")
    return None


def save_cursor(state_path: Path, window: list, before: int) -> None:
    state_path.write_text(json.dumps({"window": list(window), "before": before}))


def make_client(api_key: str) -> pytumblr.TumblrRestClient:
    requests.get = functools.partial(requests.get, timeout=30)
    return pytumblr.TumblrRestClient(api_key)


def fetch_page(client, tag: str, before: int, max_attempts: int = 4):
    for attempt in range(max_attempts):
        try:
            result = client.tagged(tag, before=before, limit=20)
        except Exception as e: 
            wait = 5 * (attempt + 1)
            print(f"  error ({e.__class__.__name__}: {e}), sleeping {wait}s")
            time.sleep(wait)
            continue
        if isinstance(result, list):
            return result

        if isinstance(result, dict):
            status = result.get("meta", {}).get("status")
            if status == 429:
                wait = 60 * (attempt + 1)
                print(f"  429 rate limited, sleeping {wait}s (attempt {attempt + 1}/{max_attempts})")
                time.sleep(wait)
                continue
            if status in (500, 502, 503, 504):
                time.sleep(5 * (attempt + 1))
                continue
            print(f"  Tumblr error: {str(result)[:300]}")
            return None

        print(f"  unexpected response type: {type(result)}")
        return None
    return None


def post_in_window(post: dict, start_ts: int, end_ts: int) -> bool:
    ts = post.get("timestamp")
    return ts is not None and start_ts <= ts < end_ts


def next_cursor(posts: list, current_before: int, start_ts: int):
    stamps = sorted((p["timestamp"] for p in posts if p.get("timestamp")), reverse=True)
    if not stamps:
        return current_before - 1, False
    median = stamps[len(stamps) // 2]
    if median < start_ts:
        return current_before - 1, True
    stamps = [t for t in stamps if t < current_before]
    if not stamps:
        return current_before - 1, False
    cursor = stamps[0]
    for t in stamps[1:]:
        if cursor - t > MAX_GAP:
            break
        cursor = t
    return min(cursor, current_before - 1), False


def parse_args() -> argparse.Namespace:
    """ --tag (required), --start-date, --end-date,
    --min-age-days, --min-notes, --max-requests, --max-posts, --delay,
    --resume-from, --out."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    ap.add_argument("--start-date", help="Oldest post date to keep, YYYY-MM-DD (UTC, inclusive)")
    ap.add_argument("--end-date", help="Newest post date to keep, YYYY-MM-DD (UTC, inclusive)")
    ap.add_argument("--min-age-days", type=int, default=14,
                    help="Used only when --end-date is not given")
    ap.add_argument("--min-notes", type=int, default=0,
                    help="Save only posts with at least this many notes (0 = save all)")
    ap.add_argument("--max-requests", type=int, default=900,
                    help="API calls this run (20 posts each)")
    ap.add_argument("--max-posts", type=int, default=None,
                    help="Stop after this many saved posts")
    ap.add_argument("--delay", type=float, default=0.6, help="Seconds between calls")
    ap.add_argument("--resume-from",
                    help="Start walking back from the END of this date (YYYY-MM-DD, UTC)")
    ap.add_argument("--out", default="data/raw")
    return ap.parse_args()


def compute_window(args) -> tuple:
    if args.end_date:
        end_ts = day_to_ts(args.end_date, end_of_day=True)
    else:
        today_midnight = int(time.time()) // 86400 * 86400  
        end_ts = today_midnight - args.min_age_days * 86400
    start_ts = day_to_ts(args.start_date) if args.start_date else 0
    if start_ts >= end_ts:
        sys.exit("--start-date must be earlier than --end-date.")
    return start_ts, end_ts


def collect(client, args, path: Path, state_path: Path, window: list) -> None:
    start_ts, end_ts = window
    seen = load_seen(path)

    before = load_cursor(state_path, window)
    if args.resume_from:
        before = min(day_to_ts(args.resume_from, end_of_day=True), end_ts)
    if before is None:
        before = end_ts
    if before <= start_ts:
        print("This window is already fully collected. Nothing to do.")
        return

    print(f"Tag '{args.tag}': window {fmt_ts(start_ts)} to {fmt_ts(end_ts - 1)} (UTC)")
    if args.min_notes > 0:
        print(f"WARNING: keeping only posts with >= {args.min_notes} notes. "
              "This truncates your target variable.")
    print(f"Resuming with {len(seen)} saved posts; cursor={fmt_ts(before)}")

    in_window = saved = calls = 0
    finished = False

    try:
        with path.open("a", encoding="utf-8") as f:
            while calls < args.max_requests:
                if args.max_posts and saved >= args.max_posts:
                    break

                posts = fetch_page(client, args.tag, before)
                calls += 1
                if posts == []:  # retry once in case of a glitch
                    time.sleep(3)
                    posts = fetch_page(client, args.tag, before)
                    calls += 1
                if posts is None:
                    print("Stopping: repeated failures / rate limit. Re-run later; it will resume.")
                    break
                if not posts:
                    print(f"No posts older than {fmt_ts(before)}. Tag may be exhausted; "
                          "window NOT marked complete.")
                    break

                for p in posts:
                    if not post_in_window(p, start_ts, end_ts):
                        continue
                    in_window += 1
                    pid = str(p.get("id_string") or p.get("id"))
                    if pid in seen:
                        continue
                    if (p.get("note_count") or 0) < args.min_notes:
                        continue
                    seen.add(pid)
                    f.write(json.dumps(p, ensure_ascii=False) + "\n")
                    saved += 1

                before, finished = next_cursor(posts, before, start_ts)
                if finished or before <= start_ts:
                    finished = True
                    break

                if calls % 10 == 0:
                    f.flush()
                    save_cursor(state_path, window, before)
                    print(f"  {calls} calls | in-window {in_window} | saved {saved} | at {fmt_ts(before)}")
                time.sleep(args.delay)
    finally:
        # runs on normal exit, errors, and Ctrl+C
        save_cursor(state_path, window, start_ts if finished else before)
        print(f"Done. {calls} calls, {in_window} in-window posts seen, "
              f"{saved} new posts saved, {len(seen)} total in {path}")
        print("Window fully covered." if finished
              else "Window NOT fully covered yet; re-run to continue.")


def main():

    args = parse_args()

    api_key = os.environ.get("TUMBLR_API_KEY")
    if not api_key:
        sys.exit("Set TUMBLR_API_KEY first")

    start_ts, end_ts = compute_window(args)
    window = [start_ts, end_ts]

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = safe_stem(args.tag)
    path = out_dir / f"{stem}.jsonl"
    state_path = out_dir / f"{stem}.state.json"

    client = make_client(api_key)
    collect(client, args, path, state_path, window)


if __name__ == "__main__":
    main()