#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Export FMO QSO SQLite DB to ADIF (ADI text).

This tool reads the SQLite database file produced by the device (or its backup
export) and generates an ADIF .adi file that most ham log software can import.

Quick start:
  1) Download DB backup from device web UI:
       http://<device-ip>/qso.html  ->  点击“备份”
     You'll get something like: logBook_v1.db.export.fmo.db

  2) Export ADIF from the DB file:
       python script/export_qso_adif.py --db logBook_v1.db.export.fmo.db

  3) Import the generated .adi into your logging software.

By default, this script exports at most 500 most recent QSOs (safe default).
Use --all only if you know the DB is small enough.

Notes about field mapping:
  - CALL              := toCallsign
  - STATION_CALLSIGN  := fromCallsign
  - QSO_DATE/TIME_ON  := UTC timestamp
  - FREQ              := freqHz/10000 (project uses MHz*10000 fixed-point)
  - MODE              := mapped to a standard ADIF MODE token for compatibility
  - GRIDSQUARE/MY_GRIDSQUARE := toGrid/fromGrid
  - COMMENT           := toComment
  - APP_FMO_* fields  := preserve project-specific values

"""

from __future__ import annotations

import argparse
import datetime as _dt
import os
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional


@dataclass(frozen=True)
class QsoRow:
    log_id: int
    timestamp: int
    freq_fixed_mhz_1e4: int
    from_callsign: str
    from_grid: str
    to_callsign: str
    to_grid: str
    to_comment: str
    mode_raw: str
    relay_name: str
    relay_admin: str


def _sanitize(s: Optional[str]) -> str:
    if not s:
        return ""
    return s.replace("\r", " ").replace("\n", " ")


def _decode_sqlite_text(value) -> str:
    """Decode sqlite3 TEXT values robustly.

    Python's sqlite3 decodes TEXT as UTF-8 by default. If the DB contains
    non-UTF8 bytes in a TEXT column, sqlite3 can raise:
      "Could not decode to UTF-8 column ..."

    To avoid crashing the exporter, we fetch TEXT as bytes (via text_factory)
    and decode here with reasonable fallbacks.
    """

    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        # Strip accidental NUL-termination (seen in some embedded DBs)
        if b"\x00" in raw:
            raw = raw.split(b"\x00", 1)[0]

        # Try UTF-8 first (most likely / what we write out as)
        for enc in ("utf-8", "gb18030", "cp936", "latin-1"):
            try:
                return raw.decode(enc, errors="strict")
            except UnicodeDecodeError:
                continue

        # Last resort: keep data length stable-ish and avoid exceptions.
        return raw.decode("utf-8", errors="replace")

    return str(value)


def _is_ascii_printable(s: str) -> bool:
    # Space..~ only (avoid controls). Keep it strict for interop.
    return all(0x20 <= ord(ch) < 0x7F for ch in (s or ""))


def _adif_len_bytes_utf8(s: str) -> int:
    # Match firmware exporter behavior (C++ std::string::size() -> UTF-8 bytes).
    return len(s.encode("utf-8"))


def _write_field(fp, name: str, value: str) -> None:
    if not name:
        return
    v = value or ""
    n = _adif_len_bytes_utf8(v)
    fp.write(f"<{name}:{n}>")
    if v:
        fp.write(v)


def _band_from_mhz(mhz: float) -> Optional[str]:
    # Keep it simple: common HF/VHF/UHF bands.
    if 1.8 <= mhz <= 2.0:
        return "160M"
    if 3.5 <= mhz <= 4.0:
        return "80M"
    if 7.0 <= mhz <= 7.3:
        return "40M"
    if 10.1 <= mhz <= 10.15:
        return "30M"
    if 14.0 <= mhz <= 14.35:
        return "20M"
    if 18.068 <= mhz <= 18.168:
        return "17M"
    if 21.0 <= mhz <= 21.45:
        return "15M"
    if 24.89 <= mhz <= 24.99:
        return "12M"
    if 28.0 <= mhz <= 29.7:
        return "10M"
    if 50.0 <= mhz <= 54.0:
        return "6M"
    if 144.0 <= mhz <= 148.0:
        return "2M"
    if 222.0 <= mhz <= 225.0:
        return "1.25M"
    if 420.0 <= mhz <= 450.0:
        return "70CM"
    if 902.0 <= mhz <= 928.0:
        return "33CM"
    if 1240.0 <= mhz <= 1300.0:
        return "23CM"
    return None


def _mode_to_standard(mode_raw: str) -> str:
    # Project stores custom mode (often "FMO"). ADIF MODE is enumerated.
    # FMO is a networking/transport system; the actual RF air interface is FM.
    # Use a safe standard value, preserve raw in APP_FMO_MODE.
    raw = (mode_raw or "").strip()
    if not raw:
        return "FM"
    if raw.upper() == "FMO":
        return "FM"

    known = {
        "AM",
        "FM",
        "SSB",
        "CW",
        "PKT",
        "RTTY",
        "PSK",
        "FT8",
        "FT4",
        "MFSK",
        "JT65",
        "JT9",
        "JS8",
        "Q65",
        "SSTV",
        "FAX",
        "ATV",
        "DIGITALVOICE",
    }
    up = raw.upper()
    # Unknown custom strings: default to FM (voice) to avoid mis-classifying as digital data.
    return up if up in known else "FM"


def _build_comment(*, user_comment_utf8: str, mode_raw: str) -> str:
    user_comment_utf8 = _sanitize(user_comment_utf8)
    parts: list[str] = []
    if (mode_raw or "").strip().upper() == "FMO":
        # FMO can act as client/server; keep wording neutral.
        parts.append("via FMO network")

    # Only include user comment in COMMENT if it is already ASCII-printable.
    # Non-ASCII is preserved in APP_FMO_COMMENT_UTF8 instead.
    if user_comment_utf8 and _is_ascii_printable(user_comment_utf8):
        parts.append(user_comment_utf8)
    return "; ".join(parts)


def _utc_date_time(ts: int) -> tuple[str, str]:
    dt = _dt.datetime.fromtimestamp(int(ts), tz=_dt.timezone.utc)
    return dt.strftime("%Y%m%d"), dt.strftime("%H%M%S")


def _open_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    # Fetch TEXT as raw bytes, then decode ourselves to avoid UTF-8 decode
    # exceptions when the DB contains mixed/invalid encodings.
    conn.text_factory = bytes
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    cur = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (table,)
    )
    return cur.fetchone() is not None


def _iter_qsos(conn: sqlite3.Connection, limit: Optional[int]) -> Iterable[QsoRow]:
    if limit is None:
        sql = (
            "SELECT logId, timestamp, freqHz, fromCallsign, fromGrid, "
            "toCallsign, toGrid, toComment, mode, relayName, relayAdmin "
            "FROM qso_logs ORDER BY logId ASC"
        )
        params = ()
    else:
        # Take newest N then output ascending (matches firmware-side exporter).
        sql = (
            "SELECT logId, timestamp, freqHz, fromCallsign, fromGrid, "
            "toCallsign, toGrid, toComment, mode, relayName, relayAdmin "
            "FROM ("
            "  SELECT logId, timestamp, freqHz, fromCallsign, fromGrid, "
            "         toCallsign, toGrid, toComment, mode, relayName, relayAdmin "
            "  FROM qso_logs ORDER BY logId DESC LIMIT ?"
            ") ORDER BY logId ASC"
        )
        params = (int(limit),)

    for row in conn.execute(sql, params):
        yield QsoRow(
            log_id=int(row["logId"]),
            timestamp=int(row["timestamp"] or 0),
            freq_fixed_mhz_1e4=int(row["freqHz"] or 0),
            from_callsign=_decode_sqlite_text(row["fromCallsign"]),
            from_grid=_decode_sqlite_text(row["fromGrid"]),
            to_callsign=_decode_sqlite_text(row["toCallsign"]),
            to_grid=_decode_sqlite_text(row["toGrid"]),
            to_comment=_decode_sqlite_text(row["toComment"]),
            mode_raw=_decode_sqlite_text(row["mode"]),
            relay_name=_decode_sqlite_text(row["relayName"]),
            relay_admin=_decode_sqlite_text(row["relayAdmin"]),
        )


def export_adif(
    *,
    db_path: Path,
    out_path: Path,
    limit: Optional[int],
    adif_ver: str,
    program_id: str,
    program_version: str,
) -> None:
    if not db_path.exists():
        raise FileNotFoundError(f"DB file not found: {db_path}")

    conn = _open_db(db_path)
    try:
        if not _table_exists(conn, "qso_logs"):
            raise RuntimeError("Table 'qso_logs' not found in the database")

        out_path.parent.mkdir(parents=True, exist_ok=True)

        created = _dt.datetime.now(tz=_dt.timezone.utc).strftime("%Y%m%d %H%M%S")

        with out_path.open("w", encoding="utf-8", newline="\n") as fp:
            # Header
            _write_field(fp, "ADIF_VER", adif_ver)
            fp.write("\n")
            _write_field(fp, "PROGRAMID", program_id)
            fp.write("\n")
            _write_field(fp, "PROGRAMVERSION", program_version)
            fp.write("\n")
            _write_field(fp, "CREATED_TIMESTAMP", created)
            fp.write("\n<EOH>\n")

            for q in _iter_qsos(conn, limit):
                # Core
                if q.to_callsign:
                    _write_field(fp, "CALL", _sanitize(q.to_callsign))
                    fp.write(" ")
                if q.from_callsign:
                    _write_field(fp, "STATION_CALLSIGN", _sanitize(q.from_callsign))
                    fp.write(" ")

                if q.timestamp:
                    d, t = _utc_date_time(q.timestamp)
                    _write_field(fp, "QSO_DATE", d)
                    fp.write(" ")
                    _write_field(fp, "TIME_ON", t)
                    fp.write(" ")

                if q.freq_fixed_mhz_1e4:
                    mhz = q.freq_fixed_mhz_1e4 / 10000.0
                    _write_field(fp, "FREQ", f"{mhz:.4f}")
                    fp.write(" ")
                    band = _band_from_mhz(mhz)
                    if band:
                        _write_field(fp, "BAND", band)
                        fp.write(" ")

                std_mode = _mode_to_standard(q.mode_raw)
                _write_field(fp, "MODE", std_mode)
                fp.write(" ")

                if q.from_grid:
                    _write_field(fp, "MY_GRIDSQUARE", _sanitize(q.from_grid))
                    fp.write(" ")
                if q.to_grid:
                    _write_field(fp, "GRIDSQUARE", _sanitize(q.to_grid))
                    fp.write(" ")
                user_comment_utf8 = _sanitize(q.to_comment)
                comment = _build_comment(user_comment_utf8=user_comment_utf8, mode_raw=q.mode_raw)
                if comment:
                    _write_field(fp, "COMMENT", comment)
                    fp.write(" ")

                # Preserve original UTF-8 comment in an APP field.
                # COMMENT is kept ASCII-safe for QRZ compatibility.
                if user_comment_utf8:
                    _write_field(fp, "APP_FMO_COMMENT_UTF8", user_comment_utf8)
                    fp.write(" ")

                # Preserve project-specific
                if q.mode_raw:
                    _write_field(fp, "APP_FMO_MODE", _sanitize(q.mode_raw))
                    fp.write(" ")
                if q.relay_name:
                    _write_field(fp, "APP_FMO_RELAYNAME", _sanitize(q.relay_name))
                    fp.write(" ")
                if q.relay_admin:
                    _write_field(fp, "APP_FMO_RELAYADMIN", _sanitize(q.relay_admin))
                    fp.write(" ")
                if q.log_id:
                    _write_field(fp, "APP_FMO_LOGID", str(q.log_id))
                    fp.write(" ")

                fp.write("<EOR>\n")

    finally:
        conn.close()


def _default_out_path(db_path: Path) -> Path:
    # Prefer friendly names for device backup exports.
    name = db_path.name
    low = name.lower()

    # e.g. logBook_v1.db.export.fmo.db -> logBook_v1.adi
    suffix = ".db.export.fmo.db"
    if low.endswith(suffix):
        return db_path.with_name(name[: -len(suffix)] + ".adi")

    # Generic: foo.db -> foo.adi
    for s in (".db", ".sqlite", ".sqlite3"):
        if low.endswith(s):
            return db_path.with_name(name[: -len(s)] + ".adi")

    return db_path.with_name(name + ".adi")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="export_qso_adif.py",
        description="Export FMO QSO SQLite DB to ADIF (.adi)",
        formatter_class=argparse.RawTextHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python script/export_qso_adif.py --db logBook_v1.db.export.fmo.db\n"
            "  python script/export_qso_adif.py --db logBook_v1.db --out mylog.adi --limit 200\n"
            "  python script/export_qso_adif.py --db logBook_v1.db.export.fmo.db --all\n"
        ),
    )

    parser.add_argument(
        "--db",
        required=True,
        type=Path,
        help="Path to SQLite database file (e.g. logBook_v1.db.export.fmo.db)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output ADIF path (.adi). Default: alongside DB with .adi suffix",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=500,
        help="Max QSO records to export (default: 500). Ignored when --all is set.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Export ALL records (may create a very large .adi file)",
    )
    parser.add_argument(
        "--adif-ver",
        default="3.1.6",
        help="ADIF_VER header field (default: 3.1.6)",
    )
    parser.add_argument(
        "--program-id",
        default="FMO",
        help="PROGRAMID header field (default: FMO)",
    )
    parser.add_argument(
        "--program-version",
        default="sqlite-export",
        help="PROGRAMVERSION header field (default: sqlite-export)",
    )

    args = parser.parse_args(argv)

    db_path: Path = args.db
    out_path: Path = args.out or _default_out_path(db_path)

    if args.all:
        limit: Optional[int] = None
    else:
        if args.limit is not None and args.limit <= 0:
            print("[错误] --limit 必须是正整数，或使用 --all", file=sys.stderr)
            return 2
        limit = int(args.limit)

    print("[FMO] SQLite -> ADIF 导出")
    print(f"- DB : {db_path}")
    print(f"- OUT: {out_path}")
    print(f"- Limit: {'ALL' if limit is None else limit}")

    try:
        export_adif(
            db_path=db_path,
            out_path=out_path,
            limit=limit,
            adif_ver=str(args.adif_ver),
            program_id=str(args.program_id),
            program_version=str(args.program_version),
        )
    except Exception as e:
        print(f"[失败] {e}", file=sys.stderr)
        return 1

    size = out_path.stat().st_size if out_path.exists() else 0
    print(f"[完成] 已生成: {out_path} ({size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
