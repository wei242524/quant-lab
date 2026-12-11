"""Download Binance USD-M perpetual funding-rate and 8h kline archives.

Source: data.binance.vision (public archive). The S3 listing includes
delisted symbols, so the universe is not survivorship-biased.

Only months up to --end (default 2024-03, the quant-lab out-of-sample
boundary) are fetched, so later backtests keep a clean holdout.

Usage:
    python fetch_funding.py --out /path/to/raw [--end 2024-03] [--workers 16]
"""
import argparse
import concurrent.futures as cf
import io
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import zipfile
import xml.etree.ElementTree as ET

S3 = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
DL = "https://data.binance.vision/"
NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"


def _get(url, tries=4):
    for i in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                return r.read()
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))


def s3_list(prefix, delimiter=True):
    """Return (common_prefixes, keys) for an S3 prefix, following pagination."""
    prefixes, keys, marker = [], [], ""
    while True:
        url = f"{S3}?prefix={urllib.parse.quote(prefix)}" + ("&delimiter=/" if delimiter else "")
        if marker:
            url += f"&marker={urllib.parse.quote(marker)}"
        root = ET.fromstring(_get(url))
        prefixes += [p.find(NS + "Prefix").text for p in root.iter(NS + "CommonPrefixes")]
        keys += [c.find(NS + "Key").text for c in root.iter(NS + "Contents")]
        if root.find(NS + "IsTruncated").text != "true":
            return prefixes, keys
        nm = root.find(NS + "NextMarker")
        marker = nm.text if nm is not None else (keys[-1] if keys else prefixes[-1])


def month_of(key):
    m = re.search(r"(\d{4}-\d{2})\.zip$", key)
    return m.group(1) if m else None


def fetch_one(key, out_dir):
    dest = os.path.join(out_dir, os.path.basename(key).replace(".zip", ".csv"))
    if os.path.exists(dest):
        return 0
    data = _get(DL + urllib.parse.quote(key))
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        name = z.namelist()[0]
        with open(dest, "wb") as f:
            f.write(z.read(name))
    return 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--end", default="2024-03")
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--quote", default="USDT")
    ap.add_argument("--spot", action="store_true",
                    help="fetch spot 8h klines for the spot pairs matching the perps")
    args = ap.parse_args()
    if args.spot:
        return fetch_spot(args)

    base = "data/futures/um/monthly/"
    sym_prefixes, _ = s3_list(base + "fundingRate/")
    symbols = sorted(p.rstrip("/").split("/")[-1] for p in sym_prefixes)
    symbols = [s for s in symbols if s.endswith(args.quote) and "_" not in s]
    print(f"{len(symbols)} {args.quote} symbols in funding archive", file=sys.stderr)

    def list_sym(sym):
        out = []
        _, k1 = s3_list(f"{base}fundingRate/{sym}/", delimiter=False)
        _, k2 = s3_list(f"{base}klines/{sym}/8h/", delimiter=False)
        for k in k1 + k2:
            mo = month_of(k)
            if mo and mo <= args.end and k.endswith(".zip"):
                out.append(k)
        return sym, out

    jobs = []
    with cf.ThreadPoolExecutor(args.workers) as ex:
        for sym, keys in ex.map(list_sym, symbols):
            jobs += keys
    print(f"{len(jobs)} files to fetch", file=sys.stderr)

    fr_dir = os.path.join(args.out, "fundingRate")
    kl_dir = os.path.join(args.out, "klines8h")
    os.makedirs(fr_dir, exist_ok=True)
    os.makedirs(kl_dir, exist_ok=True)

    def run(key):
        return fetch_one(key, fr_dir if "/fundingRate/" in key else kl_dir)

    n = 0
    with cf.ThreadPoolExecutor(args.workers) as ex:
        for i, r in enumerate(ex.map(run, jobs)):
            n += r
            if i % 1000 == 0:
                print(f"{i}/{len(jobs)}", file=sys.stderr)
    print(f"downloaded {n} new files", file=sys.stderr)


def spot_name(perp):
    """Map a perp symbol to its spot pair and the perp/spot price multiplier."""
    for pre, mult in (("1000000", 1000000), ("1000", 1000)):
        if perp.startswith(pre):
            return perp[len(pre):], mult
    return perp, 1


def fetch_spot(args):
    perps, _ = s3_list("data/futures/um/monthly/klines/")
    perps = sorted(p.rstrip("/").split("/")[-1] for p in perps)
    perps = [s for s in perps if s.endswith(args.quote) and "_" not in s]
    spots = sorted({spot_name(p)[0] for p in perps})

    def list_sym(sym):
        _, keys = s3_list(f"data/spot/monthly/klines/{sym}/8h/", delimiter=False)
        return [k for k in keys
                if k.endswith(".zip") and month_of(k) and month_of(k) <= args.end]

    jobs = []
    with cf.ThreadPoolExecutor(args.workers) as ex:
        for keys in ex.map(list_sym, spots):
            jobs += keys
    print(f"{len(spots)} spot names checked, {len(jobs)} files", file=sys.stderr)
    out = os.path.join(args.out, "spot8h")
    os.makedirs(out, exist_ok=True)
    with cf.ThreadPoolExecutor(args.workers) as ex:
        n = sum(ex.map(lambda k: fetch_one(k, out), jobs))
    print(f"downloaded {n} new files", file=sys.stderr)


if __name__ == "__main__":
    main()
