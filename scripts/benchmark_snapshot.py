"""Parallel snapshot benchmark on a disposable PostgreSQL cluster, with private SQLite targets."""

import argparse
import json
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pgserver
import sqlalchemy as sa

from ocm.engine.relational import snapshot


def benchmark(workers: int, rows: int) -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        cluster = pgserver.get_server(root / "cluster")
        source = sa.create_engine(
            cluster.get_uri().replace("postgresql:", "postgresql+psycopg:"), pool_size=workers
        )
        try:
            with source.begin() as conn:
                conn.exec_driver_sql("CREATE TABLE sample (id bigint primary key, payload text)")
                conn.execute(
                    sa.text(
                        "INSERT INTO sample SELECT i, repeat(md5(i::text),4) FROM generate_series(1,:rows) i"
                    ),
                    {"rows": rows},
                )

            def transfer(index: int) -> float:
                dest = sa.create_engine("sqlite:///" + (root / f"copy{index}.db").as_posix())
                start = time.perf_counter()
                try:
                    with source.connect() as src, dest.begin() as dst:
                        if snapshot(src, dst, ["sample"]) != {"sample": rows}:
                            raise RuntimeError("Row count mismatch")
                    return time.perf_counter() - start
                finally:
                    dest.dispose()

            start = time.perf_counter()
            with ThreadPoolExecutor(max_workers=workers) as pool:
                durations = list(pool.map(transfer, range(workers)))
            elapsed = time.perf_counter() - start
            print(
                json.dumps(
                    {
                        "concurrent_copies": workers,
                        "verified_rows": workers * rows,
                        "elapsed_seconds": round(elapsed, 2),
                        "rows_per_second": round(workers * rows / elapsed),
                        "copy_seconds": [round(t, 2) for t in durations],
                    }
                )
            )
        finally:
            source.dispose()
            cluster.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--rows", type=int, default=250000)
    args = parser.parse_args()
    benchmark(args.workers, args.rows)
