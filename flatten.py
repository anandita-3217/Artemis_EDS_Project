"""
Turns raw JSONL files from collect.py into one tidy, anonymized CSV.
    python flatten.py --salt "my-secret" --start-date 2026-07-01 --end-date 2026-10-31
"""
import argparse
import hashlib
import html as htmllib
import json
import re
from pathlib import Path

import numpy as np
import pandas as pd


def hash_name(name, salt):
    if not name:
        return None
    return hashlib.sha256((salt + name).encode()).hexdigest()[:10]


def is_reblog(p, trail):

    if p.get("reblogged_from_id") or p.get("reblogged_root_id"):
        return True
    if len(trail) > 1:
        return True
    return any(t.get("is_current_item") and not t.get("is_root_item") for t in trail)


def content_features(p):

    parts = [t.get("content_raw") or t.get("content") or "" for t in (p.get("trail") or [])]
    markup = " ".join(parts) or p.get("body") or p.get("caption") or ""
    n_images = max(markup.count("<img"), len(p.get("photos") or []))
    n_videos = markup.count("<video") + markup.count("tumblr-video")
    text = htmllib.unescape(re.sub(r"<[^>]+>", " ", markup))
    text = re.sub(r"\s+", " ", text).strip()
    return {
        "n_images": n_images,
        "n_videos": n_videos,
        "has_media": (n_images + n_videos) > 0,
        "n_links": markup.count("<a "),
        "text_len": len(text),
        "n_words": len(text.split()),
    }


def flatten_post(p, source_tag, salt):
    tags = p.get("tags") or []
    trail = p.get("trail") or []
    summary = p.get("summary") or ""
    photos = p.get("photos") or []
    return {
        "post_id": str(p.get("id_string") or p.get("id")),
        "source_tag": source_tag,
        "blog_hash": hash_name(p.get("blog_name"), salt),
        "type": p.get("type"),
        "timestamp": p.get("timestamp"),
        "note_count": p.get("note_count"),
        "n_tags": len(tags),
        "tags": "|".join(t.lower() for t in tags),
        "is_reblog": is_reblog(p, trail),
        "trail_len": len(trail),
        "is_pinned": bool(p.get("is_pinned")),
        "is_featured": bool(p.get("featured_in_tag")),
        **content_features(p),
        "summary_len": len(summary),
        "summary": summary[:300],
        "format": p.get("format"),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", default="data/raw_v2")
    ap.add_argument("--out", default="data/clean/posts.csv")
    ap.add_argument("--salt", default="change-me")
    ap.add_argument("--start-date", help="Drop posts before this date, YYYY-MM-DD (UTC)")
    ap.add_argument("--end-date", help="Drop posts after this date, YYYY-MM-DD (UTC, inclusive)")
    ap.add_argument("--tags", nargs="+",
                    default=["cottagecore", "dark_academia", "grunge", "ootd", "streetwear"],
                    help="Tag files (names without .jsonl) to include")
    ap.add_argument("--ref-date", default="2026-11-21",
                    help="Reference date for post_age_days (about when notes were collected). "
                         "Set it to your collection date and report it.")
    ap.add_argument("--keep-text", action="store_true",
                    help="Keep the first 300 characters of post text (off by default for privacy)")
    args = ap.parse_args()

    rows = []
    for path in sorted(Path(args.raw).glob("*.jsonl")):
        if path.stem not in args.tags:
            continue
        with path.open(encoding="utf-8") as f:
            for line in f:
                try:
                    rows.append(flatten_post(json.loads(line), path.stem, args.salt))
                except json.JSONDecodeError:
                    continue

    df = pd.DataFrame(rows)
    if df.empty:
        raise SystemExit("No data found. Run collect.py first.")

    # A post tagged with two of our tags appears in both files. Keep ONE row per post, but remember every tag it was collected under, so group comparisons can exclude overlaps.
    membership = df.groupby("post_id")["source_tag"].agg(lambda s: "|".join(sorted(set(s))))
    df = df.drop_duplicates("post_id").copy()
    df["all_source_tags"] = df["post_id"].map(membership)
    df["n_source_tags"] = df["all_source_tags"].str.count(r"\|") + 1
    n_before = len(df)
    if args.start_date:
        df = df[df["timestamp"] >= int(pd.Timestamp(args.start_date, tz="UTC").timestamp())]
    if args.end_date:
        end = pd.Timestamp(args.end_date, tz="UTC") + pd.Timedelta(days=1)
        df = df[df["timestamp"] < int(end.timestamp())]
    if len(df) != n_before:
        print(f"Dropped {n_before - len(df)} posts outside the date window")
    df["datetime_utc"] = pd.to_datetime(df["timestamp"], unit="s", utc=True)
    ref = pd.Timestamp(args.ref_date, tz="UTC")
    df["post_age_days"] = (ref - df["datetime_utc"]).dt.total_seconds() / 86400
    df["log_notes"] = np.log1p(df["note_count"])
    df["is_original"] = ~df["is_reblog"]
    df["hour"] = df["datetime_utc"].dt.hour
    df["weekday"] = df["datetime_utc"].dt.day_name()

    if not args.keep_text:
        df = df.drop(columns=["summary"])
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(args.out, index=False)
    model_path = Path(args.out).with_name("model_ready.csv")
    model_df = df[df["is_original"] & df["note_count"].notna()]
    model_df.to_csv(model_path, index=False)
    print(f"Saved {len(model_df)} original posts to {model_path} (use this for modelling)")

    print(f"Saved {len(df)} posts to {args.out}")
    print("\nMissing values per column:")
    print(df.isna().sum())
    print("\nnote_count summary:")
    print(df["note_count"].describe())
    print("\nPost types:")
    print(df["type"].value_counts())
    print(f"\nReblog share: {df['is_reblog'].mean():.1%}")
    print(f"post_age_days reference date: {args.ref_date}")
    print("\nPosts per tag (after window filter):")
    print(df["source_tag"].value_counts())
    multi = df[df["n_source_tags"] > 1]
    print(f"\nPosts collected under more than one tag: {len(multi)} ({len(multi) / len(df):.1%})")
    print("Use n_source_tags == 1 for group comparisons between tags.")


if __name__ == "__main__":
    main()