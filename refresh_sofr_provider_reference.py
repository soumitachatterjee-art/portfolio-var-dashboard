"""Refresh LSEG contract reference data using the logged-in Workspace session.

Reads an app key from ignored provider.local.json. Historical spot checks are
cached; --refresh-history downloads them again. Does not change MySQL prices.
"""

import argparse
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import warnings

from import_sofr3_missing import save_json


def historical_cases():
    return [
        ("2020-03-13", "2020-03-20", ["SRAc1", "SRAc2", "SRAc3", "SRAH0^2", "SRAZ9^1"]),
        ("2022-07-25", "2022-08-05", [f"SRAc{i}" for i in range(1, 11)] +
         [f"SRA{code}2^2" for code in "KMNQUVZ"]),
        ("2023-02-20", "2023-03-24", [f"SRAc{i}" for i in range(1, 11)] +
         [f"SRA{code}3^2" for code in "FGHJKMNQUZ"] + ["SRAH24^2", "SRAM24^2"]),
        ("2024-06-17", "2024-06-24", [f"SRAc{i}" for i in range(1, 11)] +
         [f"SRA{code}24^2" for code in "HJKM"]),
        ("2026-10-16", "2026-10-23", ["SRAc1", "SRAN26^2", "SRAQ26"]),
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("provider.local.json"))
    parser.add_argument("--output", type=Path, default=Path("reports/historical/sofr3"))
    parser.add_argument("--refresh-history", action="store_true")
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    if not config.get("app_key"):
        raise ValueError("A local LSEG application key is required")
    import lseg.data as ld
    args.output.mkdir(parents=True, exist_ok=True)
    prior_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ld.open_session(app_key=config["app_key"])
            data = ld.get_data(universe=[f"SRAc{i}" for i in range(1, 46)],
                               fields=["DSPLY_NAME", "EXPIR_DATE", "CONTR_MNTH"])
            records = json.loads(data.to_json(orient="records", date_format="iso"))
            if len(records) != 45 or any(not row.get("EXPIR_DATE") or not row.get("CONTR_MNTH") for row in records):
                raise ValueError("Incomplete provider reference response")
            now = datetime.now(timezone.utc)
            as_of = now.astimezone(timezone(timedelta(hours=5, minutes=30))).date()
            save_json(args.output / "provider_current_contracts.json", records)
            save_json(args.output / "provider_current_snapshot.json", {
                "as_of": as_of.isoformat(), "retrieved_at_utc": now.isoformat(),
                "provider": "LSEG Workspace", "instrument_count": len(records),
            })
            downloaded = 0
            for start, end, universe in historical_cases():
                path = args.output / f"provider_boundary_{start}.json"
                if path.exists() and not args.refresh_history:
                    continue
                if end > as_of.isoformat():
                    continue
                history = ld.get_history(universe=universe, fields=["TRDPRC_1"],
                                         interval="1D", start=start, end=end)
                if history.empty:
                    raise ValueError("Empty historical reference validation response")
                save_json(path, json.loads(history.to_json(orient="split", date_format="iso")))
                downloaded += 1
            print(f"Refreshed {len(records)} current contracts as of {as_of}; downloaded {downloaded} historical spot-check files.")
    except Exception as exc:
        raise RuntimeError(f"LSEG reference refresh failed ({type(exc).__name__}); local credentials were not printed.") from None
    finally:
        try:
            ld.close_session()
        finally:
            logging.disable(prior_logging)


if __name__ == "__main__":
    main()
