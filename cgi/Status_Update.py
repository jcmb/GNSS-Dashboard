#! /usr/bin/env python3
# -*- coding: utf-8 -*-

import sys
# reload(sys) and sys.setdefaultencoding are not needed/available in Python 3
# sys.setdefaultencoding('utf8')

import cgitb
#cgitb.enable(display=0, logdir="/var/www/Crashes")

import argparse
#import urllib.request (replacement for urllib2 if needed, but requests is used below)
from datetime import UTC
import sqlite3
import os.path
import stat
#import base64
import requests
import urllib3
from urllib3.exceptions import InsecureRequestWarning
import datetime
import time
import logging
import logging.handlers
import xml.etree.ElementTree as ET
import re
import urllib.parse
from pprint import pprint

logger = logging.getLogger('Status_Update')
LOG_FORMAT = '%(asctime)s - %(levelname)s - %(message)s'

parser = argparse.ArgumentParser(
    description="Poll a GNSS receiver and update STATUS for Nagios / the dashboard.",
)
parser.add_argument("GNSS_ID", help="GNSS receiver id from the GNSS table")
parser.add_argument(
    "-v",
    "--verbose",
    action="count",
    default=0,
    help="Verbose logging to stderr (-v INFO with check/HTTP timing, -vv DEBUG)",
)
args = parser.parse_args()


def configure_logging(verbosity, log_file=None, to_stderr=None):
    """ERROR by default (Nagios-quiet); -v INFO; -vv DEBUG.

    CLI -v/-vv writes to stderr. Per-receiver VerboseStatus writes to log_file
    so Nagios plugin stdout stays a single OK/ERROR line.
    """
    if verbosity >= 2:
        level = logging.DEBUG
    elif verbosity >= 1:
        level = logging.INFO
    else:
        level = logging.ERROR

    if to_stderr is None:
        to_stderr = args.verbose > 0

    logger.handlers.clear()
    logger.setLevel(level)
    logger.propagate = False

    try:
        syslog = logging.handlers.SysLogHandler(address='/dev/log')
        # Per-receiver file/CLI verbose also elevates syslog so journalctl shows timing
        syslog.setLevel(logging.INFO if verbosity else logging.ERROR)
        syslog.setFormatter(logging.Formatter(LOG_FORMAT))
        logger.addHandler(syslog)
    except FileNotFoundError:
        # Non-Linux / no syslog socket (dev environments)
        pass

    if log_file and verbosity >= 1:
        try:
            log_dir = os.path.dirname(log_file)
            if log_dir:
                os.makedirs(log_dir, exist_ok=True)
            file_handler = logging.FileHandler(log_file)
            file_handler.setLevel(level)
            file_handler.setFormatter(logging.Formatter(LOG_FORMAT))
            logger.addHandler(file_handler)
        except OSError as err:
            # Fall back to stderr so verbose still works if the log dir is not writable
            sys.stderr.write("Status_Update: could not open verbose log {}: {}\n".format(log_file, err))
            to_stderr = True

    if to_stderr and verbosity >= 1:
        stream = logging.StreamHandler(sys.stderr)
        stream.setLevel(level)
        stream.setFormatter(logging.Formatter(LOG_FORMAT))
        logger.addHandler(stream)
    elif not logger.handlers:
        # Ensure ERROR still has somewhere to go when syslog is unavailable
        stream = logging.StreamHandler(sys.stderr)
        stream.setLevel(level)
        stream.setFormatter(logging.Formatter(LOG_FORMAT))
        logger.addHandler(stream)

    logging.getLogger("requests").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    if verbosity < 2:
        logging.getLogger("requests").addHandler(logging.NullHandler())


configure_logging(args.verbose, to_stderr=args.verbose > 0)

# execfile replacement for Python 3
db_inc_path = "/usr/lib/cgi-bin/Dashboard/db.inc.py"
if os.path.exists(db_inc_path):
    with open(db_inc_path) as f:
        exec(f.read())
else:
    # Fallback or error handling if the include file is missing
    # Assuming databaseFile() is defined in that file.
    pass

from gnss_security import (
    decrypt_receiver_password,
    receiver_login_locked,
    ensure_gnss_https_column,
    receiver_url,
    receiver_scheme,
    gnss_verify_tls_enabled,
)
from radio_config import (
    ensure_gnss_radio_columns,
    radio_modes_match,
    normalize_radio_mode,
    wireless_mode_label,
    wireless_mode_display_name,
    wireless_mode_long_matches,
    xml_find_text,
    radio_summary_root,
    detect_active_radio_band,
    receiver_expects_combo_radio,
    radio_instance_count,
    COMBO_RADIO_INSTANCE_COUNT,
    pos_type_expects_rtk,
)

class _StatusBufferCursor:
    """Intercepts STATUS SQL and stores column values in memory."""

    def __init__(self, owner):
        self.owner = owner

    def execute(self, sql, params=None):
        if params is None:
            params = ()
        elif not isinstance(params, (list, tuple)):
            params = (params,)
        else:
            params = tuple(params)
        self.owner._buffer_status_sql(sql, params)


class _GnssBufferCursor:
    """Intercepts GNSS SQL and stores column values in memory while DB is closed."""

    def __init__(self, owner):
        self.owner = owner

    def execute(self, sql, params=None):
        if params is None:
            params = ()
        elif not isinstance(params, (list, tuple)):
            params = (params,)
        else:
            params = tuple(params)
        self.owner._buffer_gnss_sql(sql, params)


class _CommitNopConnection:
    """Proxy that no-ops commit() while STATUS updates are buffered."""

    def __init__(self, owner, real_conn):
        self._owner = owner
        self._conn = real_conn

    def commit(self):
        if self._owner._status_buffering:
            return
        if self._conn is not None:
            self._conn.commit()

    def cursor(self):
        return self._conn.cursor()

    def execute(self, *args, **kwargs):
        return self._conn.execute(*args, **kwargs)

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __getattr__(self, name):
        return getattr(self._conn, name)


class DB_Class:

    def __init__(self):
        self.conn = None
        self._real_conn = None
        self._status_buffering = False
        self.status_buf = {}
        self.gnss_buf = {}
        self._status_schema = []

    def open(self):
        try:
            self._real_conn = open_database()
        except sqlite3.Error as err:
            print("Error opening db. {}: {}\n".format(databaseFile(), err))
            sys.exit(1)

        self.conn = self._real_conn
        self.GNSS = self.conn.cursor()
        self.STATUS = self.conn.cursor()
        self.FIRMWARE = self.conn.cursor()
        ensure_gnss_radio_columns(self.conn)
        ensure_gnss_https_column(self.conn)
        self._ensure_status_extra_columns()

    def _ensure_status_extra_columns(self):
        for ddl in (
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Valid BOOLEAN",
            "ALTER TABLE STATUS ADD COLUMN SysLog_Length INTEGER",
            "ALTER TABLE STATUS ADD COLUMN SysLog_Length_Changed TEXT",
            "ALTER TABLE STATUS ADD COLUMN SysLog_Valid BOOLEAN",
            "ALTER TABLE STATUS ADD COLUMN Radio_Live_OnOff TEXT",
            "ALTER TABLE STATUS ADD COLUMN Radio_Live_Mode TEXT",
            "ALTER TABLE STATUS ADD COLUMN Radio_Live_Band TEXT",
            "ALTER TABLE STATUS ADD COLUMN Radio_Live_NetworkNumber INTEGER",
            "ALTER TABLE STATUS ADD COLUMN Radio_Live_Frequency NUMERIC",
            "ALTER TABLE STATUS ADD COLUMN Radio_Live_WirelessMode TEXT",
            "ALTER TABLE STATUS ADD COLUMN Radio_Live_ChanSpacing NUMERIC",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Client_1_Live_Enabled BOOLEAN",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Client_1_Live_Mount TEXT",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Client_2_Live_Enabled BOOLEAN",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Client_2_Live_Mount TEXT",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Client_3_Live_Enabled BOOLEAN",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Client_3_Live_Mount TEXT",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Server_1_Live_Enabled BOOLEAN",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Server_1_Live_Mount TEXT",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Server_1_Live_Format TEXT",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Server_2_Live_Enabled BOOLEAN",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Server_2_Live_Mount TEXT",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Server_2_Live_Format TEXT",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Server_3_Live_Enabled BOOLEAN",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Server_3_Live_Mount TEXT",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Server_3_Live_Format TEXT",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Caster_1_Live_Enabled BOOLEAN",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Caster_1_Live_Mount TEXT",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Caster_1_Live_Format TEXT",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Caster_2_Live_Enabled BOOLEAN",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Caster_2_Live_Mount TEXT",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Caster_2_Live_Format TEXT",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Caster_3_Live_Enabled BOOLEAN",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Caster_3_Live_Mount TEXT",
            "ALTER TABLE STATUS ADD COLUMN NTRIP_Caster_3_Live_Format TEXT",
            "ALTER TABLE STATUS ADD COLUMN Serial_Valid BOOLEAN",
            "ALTER TABLE STATUS ADD COLUMN RefStationName TEXT",
            "ALTER TABLE STATUS ADD COLUMN RefStationName_Valid BOOLEAN",
        ):
            try:
                self._real_conn.execute(ddl)
                self._real_conn.commit()
            except sqlite3.OperationalError as err:
                if "duplicate column name" not in str(err).lower():
                    raise

    def read_status_syslog(self, GNSS_ID):
        """Load prior SysLog.bin length tracking from STATUS (before batch closes DB)."""
        self.Prev_SysLog_Length = None
        self.Prev_SysLog_Length_Changed = None
        try:
            row = self.conn.execute(
                "SELECT SysLog_Length, SysLog_Length_Changed FROM STATUS WHERE id=?",
                (GNSS_ID,),
            ).fetchone()
        except sqlite3.Error:
            return
        if row is None:
            return
        self.Prev_SysLog_Length = row["SysLog_Length"]
        self.Prev_SysLog_Length_Changed = row["SysLog_Length_Changed"]

    def begin_status_batch(self):
        """Buffer STATUS/GNSS writes in memory; release the DB during HTTP checks."""
        self._status_buffering = True
        self.status_buf = {}
        self.gnss_buf = {}
        self._status_schema = []
        self.STATUS = _StatusBufferCursor(self)
        self.GNSS = _GnssBufferCursor(self)
        if self._real_conn is not None:
            self._real_conn.close()
            self._real_conn = None
        self.conn = _CommitNopConnection(self, None)

    def _buffer_status_sql(self, sql, params):
        sql_n = " ".join(str(sql).split())
        upper = sql_n.upper()

        if upper.startswith("DELETE FROM STATUS"):
            return

        if upper.startswith("ALTER TABLE STATUS"):
            self._status_schema.append(sql_n)
            return

        insert_match = re.search(
            r"INSERT\s+(?:OR\s+REPLACE\s+)?INTO\s+STATUS\s*\(([^)]+)\)\s*VALUES\s*\(([^)]+)\)",
            sql_n,
            flags=re.I,
        )
        if insert_match:
            cols = [c.strip() for c in insert_match.group(1).split(",")]
            for col, val in zip(cols, params):
                if col.lower() != "id":
                    self.status_buf[col] = val
            return

        if "UPDATE STATUS SET" in upper:
            set_part = re.split(r"\sWHERE\s", sql_n, maxsplit=1, flags=re.I)[0]
            set_part = re.sub(r"^\s*UPDATE\s+STATUS\s+SET\s+", "", set_part, flags=re.I)
            param_i = 0
            for assign in set_part.split(","):
                assign = assign.strip()
                if "=" not in assign:
                    continue
                col, expr = assign.split("=", 1)
                col = col.strip()
                expr = expr.strip()
                if expr == "?":
                    self.status_buf[col] = params[param_i]
                    param_i += 1
                else:
                    try:
                        self.status_buf[col] = int(expr)
                    except ValueError:
                        self.status_buf[col] = expr.strip("'\"")
            return

        logger.warning(self.Address + " unbuffered STATUS SQL: " + sql_n)

    def _buffer_gnss_sql(self, sql, params):
        sql_n = " ".join(str(sql).split())
        upper = sql_n.upper()

        if "UPDATE GNSS SET" in upper:
            set_part = re.split(r"\sWHERE\s", sql_n, maxsplit=1, flags=re.I)[0]
            set_part = re.sub(r"^\s*UPDATE\s+GNSS\s+SET\s+", "", set_part, flags=re.I)
            param_i = 0
            for assign in set_part.split(","):
                assign = assign.strip()
                if "=" not in assign:
                    continue
                col, expr = assign.split("=", 1)
                col = col.strip()
                expr = expr.strip()
                if expr == "?":
                    self.gnss_buf[col] = params[param_i]
                    param_i += 1
                else:
                    try:
                        self.gnss_buf[col] = int(expr)
                    except ValueError:
                        self.gnss_buf[col] = expr.strip("'\"")
            return

        logger.warning(self.Address + " unbuffered GNSS SQL: " + sql_n)

    def flush_status_batch(self):
        """Write buffered STATUS/GNSS fields, then close the connection."""
        if (
            not self._status_buffering
            and not self.status_buf
            and not self.gnss_buf
            and not self._status_schema
        ):
            return

        try:
            if self._real_conn is None:
                self._real_conn = open_database()
            conn = self._real_conn

            for ddl in self._status_schema:
                try:
                    conn.execute(ddl)
                    conn.commit()
                except sqlite3.OperationalError as err:
                    if "duplicate column name" not in str(err).lower():
                        raise

            gnss_fields = dict(self.gnss_buf)
            if gnss_fields:
                sets = ",".join("{0}=?".format(c) for c in gnss_fields.keys())
                vals = [gnss_fields[c] for c in gnss_fields.keys()] + [self.GNSS_ID]
                conn.execute(
                    "UPDATE GNSS SET {sets} WHERE id=?".format(sets=sets),
                    vals,
                )
                conn.commit()

            fields = dict(self.status_buf)
            if fields:
                cols = ["id"] + list(fields.keys())
                vals = [self.GNSS_ID] + [fields[c] for c in fields.keys()]
                placeholders = ",".join("?" for _ in cols)
                updates = ",".join("{0}=excluded.{0}".format(c) for c in fields.keys())
                sql = (
                    "INSERT INTO STATUS ({cols}) VALUES ({vals}) "
                    "ON CONFLICT(id) DO UPDATE SET {updates}"
                ).format(
                    cols=",".join(cols),
                    vals=placeholders,
                    updates=updates,
                )
                conn.execute(sql, vals)
                conn.commit()
        finally:
            self.status_buf = {}
            self.gnss_buf = {}
            self._status_schema = []
            self._status_buffering = False
            if self._real_conn is not None:
                self._real_conn.close()
                self._real_conn = None
            self.conn = None
            self.STATUS = None
            self.GNSS = None

    def read_Firmware_configuration(self):
        query = 'SELECT * FROM Firmware'
        self.FIRMWARE.execute(query)
        row = self.FIRMWARE.fetchone()
        vers = {}
        self.firmware_rows = {}
        while (row != None):
            vers[row["Type"]] = (row["Version"], row["Titan_Version"])
            self.firmware_rows[row["Type"]] = row
            row = self.FIRMWARE.fetchone()
        return(vers)


    def read_GNSS_configuration(self, GNSS_ID):
        query = 'SELECT * FROM GNSS where id=?'
        self.GNSS.execute(query, (str(GNSS_ID),))

        row = self.GNSS.fetchone()
        # pprint(row.keys())

        if row is None:
            print(f"Error: GNSS ID {GNSS_ID} not found in database.")
            sys.exit(1)

        self.User_Name = "admin"
        self.Enabled = row["Enabled"]
        self.GNSS_ID = row["id"]
        self.Password = decrypt_receiver_password(row["Password"])
        self.Address = row["Address"]
        self.Port = row["Port"]
        self.UseHTTPS = row["UseHTTPS"] == 1 if row["UseHTTPS"] is not None else False
        try:
            self.VerifyTLS = gnss_verify_tls_enabled(row["VerifyTLS"])
        except (KeyError, IndexError, TypeError):
            self.VerifyTLS = False
        try:
            self.VerboseStatus = row["VerboseStatus"] in (1, True, "1", "true", "True")
        except (KeyError, IndexError, TypeError):
            self.VerboseStatus = False
        self.User_ID = row["User_ID"]
        self.name = row["name"]
        self.Firmware = row["Firmware"]
        self.Reciever_Type = row["Reciever_Type"]
        try:
            self.Serial_Number = row["Serial_Number"]
        except (KeyError, IndexError):
            self.Serial_Number = None
        try:
            self.Expected_RefStationName = row["RefStationName"]
        except (KeyError, IndexError):
            self.Expected_RefStationName = None
        self.Pos_Type = row["Pos_Type"]
        self.Static = row["Static"]
        self.LowLatency = row["LowLatency"]
        self.Elev_Mask = row["Elev_Mask"]
        self.PDOP = row["PDOP"]
        self.Logging_Enabled = row["Logging_Enabled"] == 1
        self.Logging_Duration = row["Logging_Duration"]
        self.Logging_Measurement_Interval = row["Logging_Measurement_Interval"]
        self.Logging_Position_Interval = row["Logging_Position_Interval"]
        self.FTP_Enabled = row["FTP_Enabled"] == 1
        self.FTP_To = row["FTP_To"]
        self.Antenna = row["Antenna"]
        self.Measurement_Method = row["Measurement_Method"]
        self.Ant_Height = row["Ant_Height"]
        self.Email_Enabled = row["Email_Enabled"] == 1
        self.Email_To = row["Email_To"]
        self.Auth = row["Auth"]

        # --- BEGIN NTRIP ADDITIONS ---
        self.NTRIP_Client_1_Enabled = row["NTRIP_Client_1_Enabled"] == 1
        self.NTRIP_Client_1_Mount = row["NTRIP_Client_1_Mount"]
        self.NTRIP_Client_2_Enabled = row["NTRIP_Client_2_Enabled"] == 1
        self.NTRIP_Client_2_Mount = row["NTRIP_Client_2_Mount"]
        self.NTRIP_Client_3_Enabled = row["NTRIP_Client_3_Enabled"] == 1
        self.NTRIP_Client_3_Mount = row["NTRIP_Client_3_Mount"]

        self.NTRIP_Server_1_Enabled = row["NTRIP_Server_1_Enabled"] == 1
        self.NTRIP_Server_1_Mount = row["NTRIP_Server_1_Mount"]
        self.NTRIP_Server_1_Format = row["NTRIP_Server_1_Format"]
        self.NTRIP_Server_2_Enabled = row["NTRIP_Server_2_Enabled"] == 1
        self.NTRIP_Server_2_Mount = row["NTRIP_Server_2_Mount"]
        self.NTRIP_Server_2_Format = row["NTRIP_Server_2_Format"]
        self.NTRIP_Server_3_Enabled = row["NTRIP_Server_3_Enabled"] == 1
        self.NTRIP_Server_3_Mount = row["NTRIP_Server_3_Mount"]
        self.NTRIP_Server_3_Format = row["NTRIP_Server_3_Format"]

        self.NTRIP_Caster_1_Enabled = row["NTRIP_Caster_1_Enabled"] == 1
        self.NTRIP_Caster_1_Mount = row["NTRIP_Caster_1_Mount"]
        self.NTRIP_Caster_1_Format = row["NTRIP_Caster_1_Format"]
        self.NTRIP_Caster_2_Enabled = row["NTRIP_Caster_2_Enabled"] == 1
        self.NTRIP_Caster_2_Mount = row["NTRIP_Caster_2_Mount"]
        self.NTRIP_Caster_2_Format = row["NTRIP_Caster_2_Format"]
        self.NTRIP_Caster_3_Enabled = row["NTRIP_Caster_3_Enabled"] == 1
        self.NTRIP_Caster_3_Mount = row["NTRIP_Caster_3_Mount"]
        self.NTRIP_Caster_3_Format = row["NTRIP_Caster_3_Format"]
        # --- END NTRIP ADDITIONS ---

        self.Frequencies = row["Frequencies"]
        self.GPS = row["GPS"]
        self.GLN = row["GLN"] == 1
        self.GAL = row["GAL"] == 1
        self.BDS = row["BDS"] == 1
        self.QZSS = row["QZSS"] == 1
        self.SBAS = row["SBAS"] == 1

        self.Ref_Lat = row["Ref_Lat"]
        self.Ref_Long = row["Ref_Long"]
        self.Ref_Height = row["Ref_Height"]
        self.Ref_Name = row["Ref_Name"]
        self.Ref_Code = row["Ref_Code"]

        if self.Ref_Name:
            self.Ref_Name = self.Ref_Name.upper()

        if self.Ref_Code:
            self.Ref_Code = self.Ref_Code.upper()

        self.Timed_Active = row["TIMED_ACTIVE"] == 1
        self.Timed_Delta_Min = row["TIMED_MIN_DELTA"]
        self.Timed_Delta_Max = row["TIMED_MAX_DELTA"]

        self.RadioEnabled = row["RadioEnabled"]
        self.RadioOnOffState = row["RadioOnOffState"]
        self.RadioMode = normalize_radio_mode(row["RadioMode"])
        self.RadioBand = row["RadioBand"] if row["RadioBand"] else "900"
        self.RadioNetworkNumber = row["RadioNetworkNumber"]
        self.RadioFrequency = row["RadioFrequency"]
        self.RadioWirelessMode = row["RadioWirelessMode"]
        self.RadioActiveChanSpacing = row["RadioActiveChanSpacing"]
        self.DynDNS_Enabled = row["DynDNS_Enabled"]
        self.DynDNS_Host = row["DynDNS_Host"]

        if self.DynDNS_Enabled is None:
            self.DynDNS_Enabled=False

class HTTP_Class:
    def __init__(self, Host, Port, User_Name, Password, TimeOut, use_https=False, verify_tls=False):
        self.Ses = requests.Session()
        self.Ses.auth = (User_Name, Password)
        self.Host = Host
        self.Port = Port
        self.TimeOut = TimeOut
        self.UseHTTPS = use_https
        self.VerifyTLS = bool(verify_tls) if use_https else False
        self.Scheme = receiver_scheme(use_https)
        self.last_url = None
        self.last_error = None
        self.last_status = None
        if self.UseHTTPS and not self.VerifyTLS:
            urllib3.disable_warnings(InsecureRequestWarning)

    def url(self, url_part):
        return receiver_url(self.Host, self.Port, self.UseHTTPS, url_part)

    def _tls_kwargs(self):
        kwargs = {"timeout": self.TimeOut}
        if self.UseHTTPS:
            kwargs["verify"] = self.VerifyTLS
        return kwargs

    def get(self, url_part):
        self.last_url = self.url(url_part)
        self.last_error = None
        self.last_status = None
        t0 = time.monotonic()
        try:
            Response = self.Ses.get(self.last_url, **self._tls_kwargs())
            self.last_status = Response.status_code
            if Response.status_code != 200:
                reply = None
                self.last_error = "HTTP {}".format(Response.status_code)
            else:
                reply = Response.text
            logger.info(
                "HTTP GET %s -> %s in %.2fs",
                self.last_url,
                Response.status_code,
                time.monotonic() - t0,
            )
            return (reply, Response.status_code)
        except Exception as err:
            self.last_status = 0
            self.last_error = "{}: {}".format(type(err).__name__, err)
            logger.info(
                "HTTP GET %s failed in %.2fs: %s",
                self.last_url,
                time.monotonic() - t0,
                self.last_error,
            )
            return (None, 0)

    def download_to_file(self, url_part, dest_path, max_bytes=50 * 1024 * 1024):
        """Download a receiver URL to dest_path; return byte length or None."""
        self.last_url = self.url(url_part)
        self.last_error = None
        self.last_status = None
        base_kwargs = self._tls_kwargs()
        tmp_path = dest_path + ".tmp"
        t0 = time.monotonic()
        try:
            Response = self.Ses.get(
                self.last_url, allow_redirects=True, stream=True, **base_kwargs
            )
            self.last_status = Response.status_code
            if Response.status_code != 200:
                self.last_error = "HTTP {}".format(Response.status_code)
                Response.close()
                logger.info(
                    "HTTP GET %s -> %s in %.2fs",
                    self.last_url,
                    Response.status_code,
                    time.monotonic() - t0,
                )
                return None

            total = 0
            try:
                with open(tmp_path, "wb") as out:
                    for chunk in Response.iter_content(chunk_size=65536):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > max_bytes:
                            self.last_error = "body exceeds {} bytes".format(max_bytes)
                            logger.info(
                                "HTTP GET %s aborted after %.2fs: %s",
                                self.last_url,
                                time.monotonic() - t0,
                                self.last_error,
                            )
                            return None
                        out.write(chunk)
            finally:
                Response.close()
            logger.info(
                "HTTP GET %s -> %s (%s bytes) in %.2fs",
                self.last_url,
                self.last_status,
                total,
                time.monotonic() - t0,
            )

            os.replace(tmp_path, dest_path)
            return total
        except Exception as err:
            self.last_status = 0
            self.last_error = "{}: {}".format(type(err).__name__, err)
            logger.info(
                "HTTP GET %s failed in %.2fs: %s",
                self.last_url,
                time.monotonic() - t0,
                self.last_error,
            )
            return None
        finally:
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass


def run_check(label, fn, *fn_args):
    """Run a status check with timing suitable for -v troubleshooting."""
    t0 = time.monotonic()
    logger.info("check %s: start", label)
    result = fn(*fn_args)
    elapsed = time.monotonic() - t0
    if isinstance(result, tuple) and len(result) >= 1:
        ok = result[0]
        msg = ""
        if len(result) > 1 and result[1]:
            msg = str(result[1]).strip().replace("\n", " | ")
        if ok:
            logger.info("check %s: ok in %.2fs", label, elapsed)
        else:
            logger.info(
                "check %s: FAIL in %.2fs%s",
                label,
                elapsed,
                (" — " + msg) if msg else "",
            )
    else:
        logger.info("check %s: done in %.2fs result=%r", label, elapsed, result)
    return result


def STATUS_Update_Check(DB, GNSS_ID, Enabled):
    # FIX: Convert datetime object to string explicitly to avoid Python 3.12 DeprecationWarning
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    if not Enabled:
        logger.warning(DB.Address + ":" + str(DB.Port) + " Disabled: ")
        DB.STATUS.execute("DELETE FROM STATUS WHERE id = ? ", (GNSS_ID,))
        DB.STATUS.execute("INSERT or REPLACE into STATUS (id,Checked,Last_Check) VALUES (?,?,?)", (GNSS_ID, False, now_str))
        DB.conn.commit()
        return (False)
    else:
        logger.debug(DB.Address + ":" + str(DB.Port) + " Enabled: ")
        DB.STATUS.execute("DELETE FROM STATUS WHERE id = ? ", (GNSS_ID,))
        DB.STATUS.execute("INSERT or REPLACE into STATUS (id,Checked,Last_Check) VALUES (?,?,?)", (GNSS_ID, True, now_str))
        DB.conn.commit()
        return (True)


def check_login_locked(GNSS_ID, DB, HTTP):
    username = HTTP.Ses.auth[0] if HTTP.Ses.auth else DB.User_Name
    password = HTTP.Ses.auth[1] if HTTP.Ses.auth else DB.Password
    url = "/cgi-bin/login.xml?username={}&password={}&t={}".format(
        username,
        password,
        int(time.time()),
    )
    (reply, result) = HTTP.get(url)
    if reply and receiver_login_locked(reply):
        logger.warning(DB.Address + ":" + str(DB.Port) + " login locked out")
        DB.STATUS.execute(
            "UPDATE STATUS SET Alive=?, Password_Valid=? where id=?",
            (True, False, GNSS_ID),
        )
        DB.conn.commit()
        return (True, "Receiver login is locked out\n")
    return (False, "")


def check_firmware_and_password(GNSS_ID, DB, HTTP):

    # todo move the password checking into a place that works with enabled with anonymous and make it a seperate sub

    Firmware_Version_Base = 0.0
    (reply, result) = HTTP.get("/prog/show?firmwareVersion")

    if reply:
        version = ""
        m = re.search(r" pendingVersion=(\d*\.\d*) ", reply)
        if m:
            # print("Pending", m.group(0))
            # print("Pending", m.group(1))
            Firmware_Version_Base = float(1)
            Firmware_Version = m.group(1) + "-"
            m = re.search(r" version=\d*\.(\d*) ", reply)
            if m:
                # print("version", m.group(0))
                Firmware_Version += m.group(1)
        else:
            m = re.search(r" version=(\d*\.\d*) ", reply)
            if m:
                Firmware_Version = m.group(1)
                Firmware_Version_Base = float(1)
            else:
                logger.info(DB.Address + ":" + str(DB.Port) + " ERROR: Programatic Interface not installed")
                print("ERROR: Programatic interface not installed ")
                sys.exit(2)

        m = re.search(r" date=(\d*-\d*-\d*)", reply)
        if m:
            Firmware_Date = m.group(1)
        else:
            Firmware_Date = "N/A"

        # print(Firmware_Version, Firmware_Date)
        DB.STATUS.execute("UPDATE STATUS SET Firmware_Version=?, Firmware_Date=?, Password_Valid=? where id=?", (Firmware_Version, Firmware_Date, True, GNSS_ID))
        DB.STATUS.execute("UPDATE STATUS SET Alive=? where id=?", (True, GNSS_ID))
        DB.conn.commit()

        return Firmware_Version_Base

    else:
        DB.STATUS.execute("UPDATE STATUS SET Alive=? where id=?", (False, GNSS_ID))
        if result == 401:
            logger.warning(DB.Address + ":" + str(DB.Port) + " has wrong password")
            DB.STATUS.execute("UPDATE STATUS SET Password_Valid=? where id=?", (False, GNSS_ID))
            DB.conn.commit()

        logger.warning(DB.Address + ":" + str(DB.Port) + " Alive:: " + str(result != 0))

        DB.STATUS.execute("UPDATE STATUS SET Alive=? where id=?", (result != 0, GNSS_ID))
        DB.conn.commit()
        return False

RECEIVER_FIRMWARE_COLUMNS = {
    "162": "AlloyFile",
    "169": "ChinstrapFile",
    "188": "BarracudaFile",
    "191": "LancetFile",
    "193": "LancetFile",
    "327": "ChinstrapFile",
    "329": "ClarkFile",
    "508": "KryptonFile",
    "509": "KryptonFile",
    "164": "KryptonFile",
    "330": "KryptonFile",
    "331": "KryptonFile",
}


def configured_firmware_file(firmware_row, receiver_type):
    column = RECEIVER_FIRMWARE_COLUMNS.get(str(receiver_type))
    if column is None or firmware_row is None:
        return None
    filename = firmware_row[column]
    if filename is None or str(filename).strip() == "":
        return None
    return str(filename).strip()


def check_firmware(GNSS_ID, FirmwareVersions, DB, HTTP):

    firmware_row = DB.firmware_rows.get(DB.Firmware)
    if configured_firmware_file(firmware_row, DB.Reciever_Type) is None:
        logger.info(
            DB.Address + ":" + str(DB.Port)
            + " Skipping firmware version check: no firmware file configured for receiver type "
            + str(DB.Reciever_Type)
        )
        DB.STATUS.execute("UPDATE STATUS SET Firmware_Valid=? where id=?", (True, GNSS_ID))
        DB.conn.commit()
        return (True, "")

    Firmware_Version_Base = 0.0
    (reply, result) = HTTP.get("/prog/show?firmwareVersion")

    Firmware_Version = ""
    if reply:
        version = ""
        m = re.search(r" pendingVersion=(\d*\.\d*) ", reply)
        if m:
            Firmware_Version = m.group(1) + "-"
            m = re.search(r" version=\d*\.(\d*) ", reply)
            if m:
                Firmware_Version += m.group(1)
        else:
            m = re.search(r" version=(\d*\.\d*) ", reply)
            if m:
                Firmware_Version = m.group(1)

    firmwareValid = True
    Message = ""
    firmwareType = 1 # Everything is Titan now

    if (DB.Reciever_Type == "162"):
        firmwareType = 1

    if (DB.Reciever_Type == "169"):
        firmwareType = 1

    if (DB.Reciever_Type == "188"):
        firmwareType = 1

    if (DB.Reciever_Type == "189"):
        firmwareType = 1

    if (DB.Reciever_Type == "507"):
        firmwareType = 1

    if (DB.Reciever_Type == "509"):
        firmwareType = 1


    # print(DB.Reciever_Type)
    # print(firmwareType)
    if (DB.Firmware in FirmwareVersions):
        # pprint(FirmwareVersions[DB.Firmware])
        firmwareValid = Firmware_Version == FirmwareVersions[DB.Firmware][firmwareType]
        Message = "Receiver Firmware is " + Firmware_Version + " Should be " + FirmwareVersions[DB.Firmware][firmwareType] + " Ring " + DB.Firmware + "\n"

    DB.STATUS.execute("UPDATE STATUS SET Firmware_Valid=? where id=?", (firmwareValid, GNSS_ID))
    DB.conn.commit()
    return(firmwareValid, Message)


def _blank(value):
    return value is None or str(value).strip() == ""


def check_serial_and_type(GNSS_ID, DB, HTTP):
    SerialNumber = "N/A"
    rxType = "N/A"
    rxValid = False
    serialValid = False
    Message = ""

    (reply, result) = HTTP.get("/prog/show?SerialNumber")

    # print(reply)
    if reply:
        m = re.search(r"SerialNumber sn=(.*) *rxType='(.*),.*,(.*)'", reply)
        if m:
            SerialNumber = m.group(1).strip()
            rxType = m.group(2)
            rxTypeName = m.group(3)
            rxValid = (DB.Reciever_Type == rxType)
            if not rxValid:
                Message = "Receiver Type is " + rxType + " (" + rxTypeName + ") Should be " + DB.Reciever_Type + "\n"
                logger.debug(DB.Address + ":" + str(DB.Port) + " Receiver Type: " + DB.Reciever_Type + " Current: " + rxType + " Rx Type Valid: " + str(rxValid))
        else:
            m = re.search(r"SerialNumber sn=(.*)", reply)
            if m:
                SerialNumber = m.group(1).strip()
                rxValid = True
            else:
                logger.warning(DB.Address + ":" + str(DB.Port) + " Could not determine serial number")

    if SerialNumber and SerialNumber != "N/A":
        if _blank(DB.Serial_Number):
            # First successful observation: store expected serial on GNSS.
            DB.GNSS.execute(
                "UPDATE GNSS SET Serial_Number=? WHERE id=?",
                (SerialNumber, GNSS_ID),
            )
            DB.Serial_Number = SerialNumber
            serialValid = True
        elif str(DB.Serial_Number).strip() == SerialNumber:
            serialValid = True
        else:
            serialValid = False
            Message += "Serial Number is {}, Expected {}\n".format(
                SerialNumber, str(DB.Serial_Number).strip()
            )
    else:
        serialValid = False
        if not Message:
            Message = "Serial Number could not be determined\n"

    logger.debug(
        DB.Address + ":" + str(DB.Port)
        + " Serial_Number: " + str(SerialNumber)
        + " Reciever_Type: " + str(rxType)
        + " Reciever_Type_Valid: " + str(rxValid)
        + " Serial_Valid: " + str(serialValid)
    )
    DB.STATUS.execute(
        "UPDATE STATUS SET Serial_Number=?, Reciever_Type=?, Reciever_Type_Valid=?, Serial_Valid=? where id=?",
        (SerialNumber, rxType, rxValid, serialValid, GNSS_ID),
    )
    DB.conn.commit()
    return (rxValid and serialValid, Message)



def check_position_type(GNSS_ID, DB, HTTP):
    current_pos = "N/A"
    Pos_Type_Valid = False
    Message = "Position Type could not be determined\n"

    (reply, result) = HTTP.get("/prog/show?position")

    # print(reply)
    if reply:
        found_pos = False
        for line in reply.split('\n'):
            # print(line)
            m = re.search(r'Qualifiers *(.*)', line)
            if m:
                current_pos = m.group(1)
                found_pos = True
                # print(current_pos)
                m = re.search(DB.Pos_Type, current_pos)
                if m:
                    Pos_Type_Valid = True
                    Message = ""
                else:
                    Message = "Position is " + current_pos + " which does not contain " + DB.Pos_Type + "\n"
                    logger.debug(DB.Address + ":" + str(DB.Port) + " Pos Type: " + DB.Pos_Type + " Current Pos: " + current_pos + " Valid: " + str(Pos_Type_Valid))
                DB.STATUS.execute("UPDATE STATUS SET Pos_Type=?, Pos_Type_Valid=? where id=?", (current_pos, Pos_Type_Valid, GNSS_ID))
                DB.conn.commit()

        return(Pos_Type_Valid, Message)

        # Unreachable code in original, kept for structure
        if not found_pos:
            logger.warning(DB.Address + ":" + str(DB.Port) + " Could not determine position type")

    else:
        return(False, "Could not determine position type")

def check_motion_type(GNSS_ID, DB, HTTP):
    Motion = -1
    Motion_Valid = False
    LowLatency = -1
    LowLatency_Valid = False

    Message = "Could not determine motion"

    (reply, result) = HTTP.get("/prog/show?rtkControls")

    # print(reply)
    if reply:
        m = re.search(r'RtkControls mode=(.*) motion=(.*) ionoguard=(.*)', reply)
        if not m:
            m = re.search(r'RtkControls mode=(.*) motion=(.*)', reply)
            ionoguard=None

        if m:

            Message = ""
            LowLatency = m.group(1) == "lowLatency"
            Motion = m.group(2) == "static"
            Motion_Valid = Motion == DB.Static

            if not Motion_Valid:
                Message += "Motion is " + str(Motion) + " Expected " + str(DB.Static) + "\n"
                logger.debug(DB.Address + ":" + str(DB.Port) + " Static: " + str(DB.Static) + " Current: " + str(Motion) + " Motion Valid: " + str(Motion_Valid))

            DB.STATUS.execute("UPDATE STATUS SET Static=?, Static_Valid=? where id=?", (Motion, Motion_Valid, GNSS_ID))

            LowLatency_Valid = LowLatency == DB.LowLatency

            if not LowLatency_Valid:
                Message += "LowLatency is " + str(LowLatency) + " Expected " + str(DB.LowLatency) + "\n"
                logger.debug(DB.Address + ":" + str(DB.Port) + " Low Latency: " + str(LowLatency) + " Expected: " + str(DB.LowLatency))

            DB.STATUS.execute("UPDATE STATUS SET LowLatency=?, LowLatency_Valid=? where id=?", (LowLatency, LowLatency_Valid, GNSS_ID))
            DB.conn.commit()
        else:
            Pos_Mode = "N/A"
            Motion = "N/A"
            Motion_Valid = False
            logger.info(DB.Address + ":" + str(DB.Port) + " Could not determine RTK controls")
            logger.debug(DB.Address + ":" + str(DB.Port) + " Static: " + str(DB.Static) + " Current: " + str(Motion) + " Motion Valid: " + str(Motion_Valid))
            DB.STATUS.execute("UPDATE STATUS SET Static=?, Static_Valid=? where id=?", (Motion, Motion_Valid, GNSS_ID))
            logger.debug(DB.Address + ":" + str(DB.Port) + " LowLatency: " + str(LowLatency))
            DB.STATUS.execute("UPDATE STATUS SET LowLatency=?, LowLatency_Valid=? where id=?", (LowLatency, LowLatency_Valid, GNSS_ID))
            DB.conn.commit()

    return(LowLatency_Valid and Motion_Valid, Message)

def check_antenna(GNSS_ID, DB, HTTP):
    Measurement_Method = "N/A"
    Antenna = -1
    Ant_Height = -1.0
    Antenna_Valid = False
    Antenna_Serial = "N/A"
    Message = "Could not determine antenna type\n"
    (reply, result) = HTTP.get("/prog/show?antenna")

    # print(reply)
    if reply:
        m = re.search(r"Antenna type=(.*) name='(.*)' height=(.*) measMethod=(.*) serial='(.*)'", reply)
        if not m:
            m = re.search(r'Antenna type=(.*) name="(.*)" height=(.*) measMethod=(.*) serial="(.*)"', reply)
        if m:
            Antenna_Valid = True
            Message = ""
            Antenna = int(m.group(1))
            Name = m.group(2)
            Ant_Height = float(m.group(3))
            Measurement_Method = m.group(4)


            if Measurement_Method == "BottomOfAntennaMount":
                Measurement_Method = "ARP"

            if Measurement_Method == "BottomOfMagneticMount":
                Measurement_Method = "ARP"



            Antenna_Serial = m.group(4)

            if not (Antenna == DB.Antenna):
                Antenna_Valid = False
                Message += "Antenna is " + str(Antenna) + " expected " + str(DB.Antenna) + "\n"
                logger.info(DB.Address + ":" + str(DB.Port) + " Antenna: " + str(DB.Antenna) + " Current: " + str(Antenna) + " Valid: " + str(Antenna_Valid))

            if not (Ant_Height == DB.Ant_Height):
                Antenna_Valid = False
                Message += "Antenna height is " + str(Ant_Height) + " expected " + str(DB.Ant_Height) + "\n"
                logger.info(DB.Address + ":" + str(DB.Port) + " Height: " + str(DB.Ant_Height) + " Current: " + str(Ant_Height) + " Valid: " + str(Antenna_Valid))

            ant_method = DB.Measurement_Method

            if not (Measurement_Method == DB.Measurement_Method):
                Antenna_Valid = False
                Message += "Antenna method is " + str(Measurement_Method) + " expected " + str(DB.Measurement_Method) + "\n"
                logger.info(DB.Address + ":" + str(DB.Port) + " Measurment: " + str(DB.Measurement_Method) + " Current: " + str(Measurement_Method) + " Valid: " + str(Antenna_Valid))


    logger.debug(DB.Address + ":" + str(DB.Port) + " Antenna: " + str(Antenna) + " Height: " + str(Ant_Height) + " Measurement_Method: " + str(Measurement_Method) + " Valid: " + str(Antenna_Valid))
    DB.STATUS.execute("UPDATE STATUS SET Antenna=?, Ant_Height=?, Measurement_Method=?, Antenna_Valid=? where id=?", (Antenna, Ant_Height, Measurement_Method, Antenna_Valid, GNSS_ID))
    DB.conn.commit()
    return(Antenna_Valid, Message)


def check_logging(GNSS_ID, DB, HTTP):

    if not DB.Logging_Enabled:
       return(True, "Logging not checked")

    current_pos = "N/A"
    Logging_Valid = False
    Message = "Logging could not be detemined\n"

    (reply, result) = HTTP.get("/prog/show?sessions")

    # print(reply)
    if reply:
        Logging_Valid = True
        Message = ""
        try:
            line = reply.split('\n')[1]
        except IndexError:
            return(False, "Logging response empty or malformed")

        m = re.search(r"enabled?=(\w*)", line)

        if not m:
            m = re.search(r"enable?=(\w*)", line)


        if m:
            Logging_Enabled = m.group(1) == "yes"
            if not (Logging_Enabled == DB.Logging_Enabled):
                Logging_Valid = False
                Message += "Logging is " + str(Logging_Enabled) + " expected " + str(DB.Logging_Enabled) + "\n"

                logger.debug(DB.Address + ":" + str(DB.Port) + " Logging:: not enabled")
            # print(Logging_Enabled)

        else:
            logger.warning(DB.Address + ":" + str(DB.Port) + " enabled? could not be found:")
            DB.STATUS.execute("UPDATE STATUS SET Logging_Valid=? where id=?", (False, GNSS_ID))
            DB.conn.commit()
            Message += "Logging enabled could not be found\n"
            return (False, Message)

        m = re.search(r"schedule=(\w*)", line)
        if m:
            Logging_schedule = m.group(1)
            if not (Logging_schedule == "continuous"):
                Logging_Valid = False
                Message += "Logging is " + str(Logging_schedule) + " expected continuous\n"
                logger.debug(DB.Address + ":" + str(DB.Port) + " Logging:: not continuous")
            # print(Logging_schedule)
        else:
            logger.warning(DB.Address + ":" + str(DB.Port) + " schedule could not be found:")
            DB.STATUS.execute("UPDATE STATUS SET Logging_Valid=?  where id=?", (False, GNSS_ID))
            DB.conn.commit()
            Message += "Logging schedule could not be found\n"
            return (False, Message)


        m = re.search(r"duration=(\w*)", line)
        if not m:
            m = re.search(r"durationMin=(\w*)", line)
        if m:
            Logging_Duration = int(m.group(1))
            if not (Logging_Duration == DB.Logging_Duration):
                Logging_Valid = False
                Message += "Duration is " + str(Logging_Duration) + " expected " + str(DB.Logging_Duration) + "\n"
                logger.debug(DB.Address + ":" + str(DB.Port) + " Logging:: duration: " + str(Logging_Duration) + " Expected: " + str(DB.Logging_Duration) + " Valid: " + str(Logging_Valid))
            # print(Logging_Duration)
        else:
            logger.warning(DB.Address + ":" + str(DB.Port) + " duration could not be found:")
            DB.STATUS.execute("UPDATE STATUS SET Logging_Valid=? where id=?", (False, GNSS_ID))
            DB.conn.commit()
            Message += "Logging duration could not be found\n"
            return (False, Message)


        m = re.search(r"measInterval=([0-9]+\.[0-9]+)", line)
        if m:
            Logging_measInterval = float(m.group(1))
            if not (Logging_measInterval == DB.Logging_Measurement_Interval):
                Logging_Valid = False
                Message += "Measurement Interval is " + str(Logging_measInterval) + " Expected " + str(DB.Logging_Measurement_Interval) + "\n"
                logger.debug(DB.Address + ":" + str(DB.Port) + " Logging:: Measurement Interval: " + str(Logging_measInterval) + " Expected: " + str(DB.Logging_Measurement_Interval) + " Valid: " + str(Logging_Valid))
            # print(Logging_measInterval)
        else:
            logger.warning(DB.Address + ":" + str(DB.Port) + " measInterval could not be found:")
            DB.STATUS.execute("UPDATE STATUS SET Logging_Valid=?  where id=?", (False, GNSS_ID))
            DB.conn.commit()
            Message += "Logging Measurement Interval could not be found\n"
            return (False, Message)


        m = re.search(r"posInterval=([0-9]+\.[0-9]+)", line)
        if m:
            Logging_posInterval = float(m.group(1))
            # print(Logging_posInterval)
            if not (Logging_posInterval == DB.Logging_Position_Interval):
                Logging_Valid = False
                Message += "Position Interval is " + str(Logging_posInterval) + " Expected " + str(DB.Logging_Position_Interval) + "\n"
                logger.debug(DB.Address + ":" + str(DB.Port) + " Logging:: Position Interval: " + str(Logging_posInterval) + " Expected: " + str(DB.Logging_Position_Interval) + " Valid: " + str(Logging_Valid))
        else:
            logger.warning(DB.Address + ":" + str(DB.Port) + " posInterval could not be found:")
            DB.STATUS.execute("UPDATE STATUS SET Logging_Valid=?  where id=?", (False, GNSS_ID))
            DB.conn.commit()
            Message += "Logging Position Interval could not be found\n"
            return (False, Message)

        m = re.search(r"smoothRanges=(\w*)", line)
        if m:
            Logging_smoothRanges = m.group(1)
            if not (Logging_smoothRanges == "no"):
                Logging_Valid = False
                Message += "Smoothed ranges is " + str(Logging_smoothRanges) + " Expected no\n"
            # print(Logging_smoothRanges)
        else:
            logger.warning(DB.Address + ":" + str(DB.Port) + " smoothRanges could not be found:")
            DB.STATUS.execute("UPDATE STATUS SET Logging_Valid=? where id=?", (False, GNSS_ID))
            DB.conn.commit()
            Message += "Logging Smoothed ranges could not be found\n"
            return (False, Message)

        m = re.search(r"smoothPhases=(\w*)", line)
        if m:
            Logging_smoothPhases = m.group(1)
            if not (Logging_smoothPhases == "no"):
                Logging_Valid = False
                Message += "Smoothed phase is " + str(Logging_smoothPhases) + " Expected no\n"

            # print(Logging_smoothPhases)
        else:
            logger.warning(DB.Address + ":" + str(DB.Port) + " smoothPhases could not be found:")
            DB.STATUS.execute("UPDATE STATUS SET Logging_Valid=? where id=?", (False, GNSS_ID))
            DB.conn.commit()
            Message += "Logging Smoothed phases could not be found\n"
            return (False, Message)

        Logging_voltTempInterval = 0
        m = re.search(r"voltTempInterval=(\w*)", line)
        if m:
            Logging_voltTempInterval = m.group(1)
            if Logging_voltTempInterval == "0":
                Logging_Valid = False
                logging.info(DB.Address + ":" + str(DB.Port) + " voltTempInterval is zero")
                Message += "Logging voltage/temperture is not enabled\n"
            else:
                # logging.debug(DB.Address+":"+str(DB.Port)+ " voltTempInterval is: " + str(Logging_voltTempInterval))
                pass

            # print(Logging_smoothPhases)
        else:
            logger.info(DB.Address + ":" + str(DB.Port) + " voltTempInterval could not be found:")

        Logging_obs = None
        m = re.search(r"logCorrections=(\w*)", line)
        if m:
            Logging_obs = m.group(1)
            if not (Logging_obs == "yes"):
                Logging_Valid = False
                Message += "Logging base obs is " + str(Logging_obs) + " Expected yes\n"
        else:
           logger.info(DB.Address + ":" + str(DB.Port) + " logCorrection could not be found:")




        (reply, result) = HTTP.get("/xml/dynamic/dataLogger.xml")

        if result != 200:
            Message = "Could not determine AutoDelete"
            return(False, Message)

#        print(reply)
        root = ET.fromstring(reply)

        # logger_active = session.find('enabled').text=="1"
        AutoDelete_Enabled=False
        try:
#            print(root.find('fileSystem/autoDelete').text)
            AutoDelete_Enabled = root.find('fileSystem/autoDelete').text == "1"
        except:
            pass

        if not AutoDelete_Enabled:
            Logging_Valid = False
            Message += "Auto Delete is not enabled\n"


        logger.debug(DB.Address + ":" + str(DB.Port) + " Logging:: Enabled: " + str(Logging_Enabled) + " Duration: " + str(Logging_Duration) + " Measurement: " + str(Logging_measInterval) + " Position: " + str(Logging_posInterval) + " Volt/Temp: " + str(Logging_voltTempInterval) + " Valid: " + str(Logging_Valid))
        DB.STATUS.execute("UPDATE STATUS SET Logging_Enabled=?,Logging_Duration=?,Logging_Measurement_Interval=?,Logging_Position_Interval=?,Logging_Volt_Temp_Interval=?,Logging_Valid=? where id=?", (Logging_Enabled, Logging_Duration, Logging_measInterval, Logging_posInterval, Logging_voltTempInterval, Logging_Valid, GNSS_ID))

    else:
        logger.info(DB.Address + ":" + str(DB.Port) + " No reply from logging request:")
        DB.STATUS.execute("UPDATE STATUS SET Logging_Valid=? where id=?", (Logging_Valid, GNSS_ID))

    return (Logging_Valid, Message)


_EMAIL_PASSING_RESULTS = frozenset({
    "EmailStatusOK",
    "EmailStatusNothing",
    "EmailStatusInProgress",
})


def _email_log(DB, message, level=logging.INFO):
    """Email diagnostics. INFO by default (visible with -v); pass WARNING/ERROR for real problems."""
    line = DB.Address + ":" + str(DB.Port) + " " + message
    logger.log(level, line)
    return line


def _email_result_text(root):
    node = root.find("result") if root is not None else None
    if node is None or node.text is None:
        return ""
    return str(node.text).strip()


def _email_err_text(root):
    node = root.find("err") if root is not None else None
    if node is None or node.text is None:
        return ""
    return str(node.text).strip()


def _email_result_passing(root):
    return _email_result_text(root) in _EMAIL_PASSING_RESULTS


def _email_snapshot(root, http_status=None, http_error=None):
    parts = []
    if http_status is not None:
        parts.append("http={}".format(http_status))
    if http_error:
        parts.append("http_err={}".format(http_error))
    if root is None:
        parts.append("xml=missing")
    else:
        result = _email_result_text(root) or "(empty)"
        err = _email_err_text(root)
        parts.append("result={}".format(result))
        if err:
            parts.append("err={}".format(err))
        enable = root.find("enable")
        if enable is not None and enable.text is not None:
            parts.append("enable={}".format(enable.text.strip()))
    return ", ".join(parts)


def _fetch_email_xml_root(HTTP):
    (reply, result) = HTTP.get("/xml/dynamic/email.xml")
    if result != 200 or not reply:
        return None, result, HTTP.last_error or "empty response"
    try:
        return ET.fromstring(reply), result, None
    except ET.ParseError as err:
        snippet = reply[:200].replace("\n", " ") if reply else ""
        return None, result, "XML parse error: {}; body starts: {!r}".format(err, snippet)


def _recover_email_status(DB, HTTP, root, smtp_to):
    """Trigger emailAlert with SMTPTo and poll email.xml until status passes or timeout.

    Returns (root, notes) where notes is a list of diagnostic lines.
    """
    notes = []
    if _email_result_passing(root):
        return root, notes

    result_text = _email_result_text(root) or "(empty)"
    err_text = _email_err_text(root)
    smtp_to_q = urllib.parse.quote(str(smtp_to).strip(), safe="")
    alert_path = "/cgi-bin/emailAlert.xml?request=1&SMTPTo={}".format(smtp_to_q)
    start = "Email recovery start: result={}{} SMTPTo={}".format(
        result_text,
        (" err=" + err_text) if err_text else "",
        smtp_to_q,
    )
    notes.append(_email_log(DB, start))

    deadline = time.time() + 20
    last_root = root
    attempt = 0
    while time.time() < deadline:
        attempt += 1
        remaining = max(0, int(deadline - time.time()))
        (alert_reply, alert_status) = HTTP.get(alert_path)
        alert_note = "Email recovery attempt {}: GET {} -> {}".format(
            attempt,
            HTTP.last_url or alert_path,
            _email_snapshot(None, alert_status, HTTP.last_error),
        )
        if alert_reply:
            alert_snip = alert_reply.strip().replace("\n", " ")[:160]
            if alert_snip:
                alert_note += "; body={!r}".format(alert_snip)
        notes.append(_email_log(DB, alert_note))

        time.sleep(2)
        new_root, status, fetch_err = _fetch_email_xml_root(HTTP)
        poll_note = "Email recovery attempt {}: poll email.xml -> {}".format(
            attempt,
            _email_snapshot(new_root, status, fetch_err or HTTP.last_error),
        )
        notes.append(_email_log(DB, poll_note))

        if new_root is None:
            notes.append(
                _email_log(
                    DB,
                    "Email recovery attempt {}: no usable email.xml ({}s left)".format(
                        attempt, remaining
                    ),
                )
            )
            continue
        last_root = new_root
        if _email_result_passing(new_root):
            notes.append(
                _email_log(
                    DB,
                    "Email recovery succeeded after {} attempt(s): {}".format(
                        attempt, _email_snapshot(new_root, status)
                    ),
                )
            )
            return last_root, notes

    notes.append(
        _email_log(
            DB,
            "Email recovery gave up after {} attempt(s): {}".format(
                attempt, _email_snapshot(last_root)
            ),
            level=logging.WARNING,
        )
    )
    return last_root, notes


def check_email(GNSS_ID, DB, HTTP):

    root, result, fetch_err = _fetch_email_xml_root(HTTP)

    # print(reply)
    if result != 200 or root is None:
        Email_Valid = False
        detail = fetch_err or HTTP.last_error or "unknown"
        Message = "Could not determine Email (http={}, {})\n".format(result, detail)
        _email_log(DB, Message.strip(), level=logging.ERROR)
        return(Email_Valid, Message)

    Email_Valid = True
    Message = ""
    try:
        Email_Enabled = root.find("enable").text == "1"
    except AttributeError:
        Email_Enabled = False

    initial = "Email initial: {}".format(_email_snapshot(root, result))
    _email_log(DB, initial, level=logging.INFO)

    if not (Email_Enabled == DB.Email_Enabled):
        Email_Valid = False
        Message += "Email is " + str(Email_Enabled) + " expected " + str(DB.Email_Enabled) + "\n"
        logger.debug(DB.Address + ":" + str(DB.Port) + " Email Enabled: " + str(Email_Enabled) + ", Expected Enabled: " + str(DB.Email_Enabled) + ', Valid: ' + str(Email_Valid))

    if Email_Enabled:
        to_node = root.find("to")
        Email_To = to_node.text.lower() if to_node is not None and to_node.text else ""
        expected_to = (DB.Email_To or "").lower()
        email_to_matches = Email_To == expected_to
        if not email_to_matches:
            Email_Valid = False
            Message += "Email is " + str(Email_To) + " expected " + DB.Email_To + "\n"
            logger.debug(DB.Address + ":" + str(DB.Port) + " Email To: " + str(Email_To) + ", Expected To: " + str(DB.Email_To) + ', Valid: ' + str(Email_Valid))

        for alert in root.findall("alert"):
            # pprint (alert.attrib)
            if alert.attrib['id'] == "16":
                if (not 'enabled' in alert.attrib) or (alert.attrib['enabled'] != "1"):
                    Email_Valid = False
                    Message += "Email is enabled without crash reporting\n"
                    logger.info(DB.Address + ":" + str(DB.Port) + " Email enabled but not reporting crashes")

        recovery_notes = []
        if email_to_matches:
            root, recovery_notes = _recover_email_status(DB, HTTP, root, DB.Email_To)
        else:
            _email_log(
                DB,
                "Email recovery skipped: receiver To {!r} does not match expected {!r}".format(
                    Email_To, expected_to
                ),
            )

        if not _email_result_passing(root):
            Email_Valid = False
            result_text = _email_result_text(root)
            err_node = root.find("err") if root is not None else None
            if err_node is not None and err_node.text:
                Message += "Email result is {} ({}) should be OK\n".format(
                    result_text, err_node.text.strip()
                )
            else:
                Message += "Email result is {} should be OK\n".format(result_text)
            if recovery_notes:
                Message += "Email recovery detail:\n"
                for note in recovery_notes:
                    # notes already include host:port prefix from _email_log
                    Message += "  " + note + "\n"
        elif recovery_notes:
            # Recovered — keep a short breadcrumb in logs only (already logged).
            pass

        DB.STATUS.execute("UPDATE STATUS SET Email_Enabled=?, Email_To=?, Email_Valid=? where id=?", (Email_Enabled, Email_To, Email_Valid, GNSS_ID))
        DB.conn.commit()
    else:
        if DB.Email_Enabled:
            _email_log(
                DB,
                "Email recovery skipped: receiver has email disabled (enable=0)",
            )
        DB.STATUS.execute("UPDATE STATUS SET Email_Enabled=?, Email_Valid=? where id=?", (Email_Enabled, Email_Valid, GNSS_ID))
        DB.conn.commit()

    return(Email_Valid, Message)


def check_SysLog(GNSS_ID, DB, HTTP):
    """Download /xml/dynamic/SysLog.bin, store it, and compare length to the previous check.

    First successful observation only stores a baseline (no error).
    A later length change is reported as an error and updates SysLog_Length_Changed.
    Stored copies are served from the status view under /Dashboard/SysLog/.
    """
    Message = ""
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    if "sysLogLocation" in globals():
        syslog_dir = sysLogLocation()
    elif "wwwDir" in globals():
        syslog_dir = wwwDir() + "SysLog"
    else:
        syslog_dir = "/var/www/html/Dashboard/SysLog"

    dest_path = os.path.join(syslog_dir, "GNSS_{}.bin".format(GNSS_ID))
    try:
        os.makedirs(syslog_dir, exist_ok=True)
    except OSError as err:
        Message = "SysLog store directory unavailable ({}): {}\n".format(syslog_dir, err)
        logger.error(DB.Address + ":" + str(DB.Port) + " " + Message.strip())
        DB.STATUS.execute(
            "UPDATE STATUS SET SysLog_Valid=? where id=?",
            (False, GNSS_ID),
        )
        DB.conn.commit()
        return (False, Message)

    length = HTTP.download_to_file("/xml/dynamic/SysLog.bin", dest_path)

    if length is None:
        Message = "SysLog.bin could not be downloaded ({})\n".format(
            HTTP.last_error or "unknown"
        )
        logger.error(DB.Address + ":" + str(DB.Port) + " " + Message.strip())
        DB.STATUS.execute(
            "UPDATE STATUS SET SysLog_Valid=? where id=?",
            (False, GNSS_ID),
        )
        DB.conn.commit()
        return (False, Message)

    prev = getattr(DB, "Prev_SysLog_Length", None)
    prev_changed = getattr(DB, "Prev_SysLog_Length_Changed", None)

    if prev is None or prev == "":
        # Baseline only — do not report an error on the first check.
        DB.STATUS.execute(
            "UPDATE STATUS SET SysLog_Length=?, SysLog_Valid=? where id=?",
            (int(length), True, GNSS_ID),
        )
        DB.conn.commit()
        logger.error(
            DB.Address
            + ":"
            + str(DB.Port)
            + " SysLog.bin baseline length={} stored={}".format(length, dest_path)
        )
        return (True, "")

    prev = int(prev)
    if int(length) != prev:
        Message = "SysLog.bin length changed from {} to {} bytes\n".format(prev, length)
        logger.error(DB.Address + ":" + str(DB.Port) + " " + Message.strip())
        DB.STATUS.execute(
            "UPDATE STATUS SET SysLog_Length=?, SysLog_Length_Changed=?, SysLog_Valid=? where id=?",
            (int(length), now_str, False, GNSS_ID),
        )
        DB.conn.commit()
        return (False, Message)

    # Unchanged — keep prior change timestamp.
    DB.STATUS.execute(
        "UPDATE STATUS SET SysLog_Length=?, SysLog_Valid=? where id=?",
        (int(length), True, GNSS_ID),
    )
    if prev_changed:
        DB.STATUS.execute(
            "UPDATE STATUS SET SysLog_Length_Changed=? where id=?",
            (prev_changed, GNSS_ID),
        )
    DB.conn.commit()
    return (True, "")


def check_errors(GNSS_ID, DB, HTTP):


    (reply, result) = HTTP.get("/xml/dynamic/errLog.xml")

    # print(reply)
    if result != 200:
        Errors_Valid = False
        Message = "Could not determine errors\n"
        return(Errors_Valid, Message)

    root = ET.fromstring(reply)


    Message = ""

    Num_Entries = int(root.find("numEntries").text)
    Num_Errors = 0

    for entry in root.findall("entry"):
        # ET.dump(entry)
        flags_node = entry.find("flags")
        # ET.dump(flags_node)
        error = (int(flags_node.text) & 0x3) == 0
        if error:
            Num_Errors += 1

    Errors_Valid = Num_Errors == 0

    if Errors_Valid == False:
        Message = "There are {} Errors and {} Warnings\n".format(Num_Errors, Num_Entries - Num_Errors)

    DB.STATUS.execute("UPDATE STATUS SET Errors=?, Warnings=? where id=?", (Num_Errors, Num_Entries - Num_Errors, GNSS_ID))
    DB.conn.commit()


    return(Errors_Valid, Message)

def check_FTP(GNSS_ID, DB, HTTP):

    FTP_Valid = True
    Message = "FTP could not be determined\n"

    (reply, result) = HTTP.get("/xml/dynamic/dataLogger.xml")
    Message = ""

    if result != 200:
        FTP_Valid = False
        Message = "Could not determine FTP"
        return(FTP_Valid, Message)

    # print(reply)
    root = ET.fromstring(reply)

    # logger_active = session.find('enabled').text=="1"
    try:
        FTP_Enabled = root.find('ftpPushEnabled').text == "1"
        session = root.find("session")
        FTP_Enabled = session.find('ftpPushServer').text == "1"
    except:
        session = root.find("session")
        if session == None:
            FTP_Enabled = False
        else:
            FTP_Enabled_Node = session.find('ftpPush')
            if FTP_Enabled_Node == None:
                FTP_Enabled = False
            else:
                FTP_Enabled = FTP_Enabled_Node.text == "1"

    # print(logging_active)
    # print(ftppush_active)

    if not (FTP_Enabled == DB.FTP_Enabled):
        FTP_Valid = False
        Message += "FTP Enabled is " + str(FTP_Enabled) + " Expected  " + str(DB.FTP_Enabled) + "\n"
        logger.debug(DB.Address + ":" + str(DB.Port) + " FTP Enabled: " + str(FTP_Enabled) + ", Expected Enabled: " + str(DB.FTP_Enabled) + ', Valid: ' + str(FTP_Valid))

    if FTP_Enabled:
        (reply, result) = HTTP.get("/xml/dynamic/ftpPush.xml")

        # print(reply)


        try:
            root = ET.fromstring(reply)
        except:
            FTP_Valid = False
            Message += "ftpPush.xml was invalid\n"
            return(FTP_Valid, Message)


        try:
            FTP_To = root.find('server').find("dir").text.lower()
        except:
            try:
                FTP_To = root.find("dir").text.lower()
            except:
                FTP_To = ""

        if not (FTP_To == DB.FTP_To.lower()):
            FTP_Valid = False
            Message += "FTP To is " + str(FTP_To) + " Expected " + str(DB.FTP_To) + "\n"
            logger.debug(DB.Address + ":" + str(DB.Port) + " FTP To: " + str(FTP_To) + ", Expected To: " + str(DB.FTP_To) + ', Valid: ' + str(FTP_Valid))

        (reply, result) = HTTP.get("/xml/dynamic/ftpPushLog.xml")
        if result != 200:
            FTP_Valid = False
            Message += "Could not determine FTPPushLog\n"
            return(FTP_Valid, Message)

        # print(reply)
        try:
            root = ET.fromstring(reply)
        except:
            FTP_Valid = False
            Message += "ftpPushLog.xml was invalid\n"
            return(FTP_Valid, Message)

        FTP_Not_Pushed = int(root.find('NotPushedFileCount').text)
        if FTP_Not_Pushed != 0:
            FTP_Valid = False
            Message += "NotPushedFileCount is {} it should be 0\n".format(FTP_Not_Pushed)

        latest_log = None
        latest_time = -1
        latest_order = -1
        for idx, log in enumerate(root.findall('log')):
            status_node = log.find('status')
            status = status_node.text if status_node is not None else ""
            if status == "inProg":
                continue

            time_node = log.find('time')
            try:
                log_time = int(time_node.text) if time_node is not None else -1
            except (TypeError, ValueError):
                log_time = -1

            if (log_time > latest_time) or (log_time == latest_time and idx > latest_order):
                latest_log = log
                latest_time = log_time
                latest_order = idx

        if latest_log is not None:
            latest_status_node = latest_log.find('status')
            latest_status = latest_status_node.text if latest_status_node is not None else ""

            if latest_status == "FTPTestBadLogin":
                FTP_Valid = False
                Message = "FTP Has a Bad login\n"

            if latest_status == "FTPTestBadDir":
                FTP_Valid = False
                Message = "FTP Has a Bad remote directory\n"

    # We ignore FTPTestBadSend since it expect this to fix itself.


        DB.STATUS.execute("UPDATE STATUS SET FTP_Enabled=?, FTP_To=?, FTP_Valid=? where id=?", (FTP_Enabled, FTP_To, FTP_Valid, GNSS_ID))
        DB.conn.commit()
    else:
        DB.STATUS.execute("UPDATE STATUS SET FTP_Enabled=?, FTP_Valid=? where id=?", (FTP_Enabled, FTP_Valid, GNSS_ID))
        DB.conn.commit()
    return(FTP_Valid, Message)

# --- Example Usage ---
# Assuming 'xml_data' contains your XML string:
# results = parse_ntrip_status(xml_data, target_mountpoint="BERTHOUD_2011")
#
# for r in results:
#     status_text = "ERROR" if r['has_error'] else "OK"
#     print(f"[{status_text}] {r['operation_type']} (ID: {r['stream_id']}) | Mount: {r['mountpoint']} | Fmt: {r['format']}")

def parse_ntrip_status(root, target_mountpoint=None):
    """
    Parses Trimble XML for NTRIP stream statuses.

    :param xml_string: The raw XML data string.
    :param target_mountpoint: Optional string. If provided, evaluates if the
                              stream's mountpoint matches this value.
    :return: A list of dictionaries containing the parsed status of each stream.
    """
    ntrip_streams =  {
    "NTripClient": {
        30: {'enabled': False,
            'has_error' : False},
        37: {'enabled': False,
            'has_error' : False},
        38: {'enabled': False,
            'has_error' : False}
    },
    "NTripServer": {
        31: {},
        39: {},
        40: {}
    },
    "NTripCaster": {
        32: {},
        33: {},
        34: {}
    }
}

# Example of how to access or update a specific connection:
# connection_template["server"][2] = "Connected: 192.168.1.50"

    # Find all streams anywhere in the XML
    for stream in root.findall('.//stream'):
        type_elem = stream.find('type')
        if type_elem is None or type_elem.text not in ['NTripClient', 'NTripServer', 'NTripCaster']:
            continue

        stream_type = type_elem.text
        stream_id = int(stream.get('id', 0))


        # Extract Mountpoint
        casterNum_elem = stream.find('casterNum')
        casterNum = casterNum_elem.text.strip() if casterNum_elem is not None and casterNum_elem.text else ""

        mountpoint_elem = stream.find('mountPoint')
        mountpoint = mountpoint_elem.text.strip() if mountpoint_elem is not None and mountpoint_elem.text else ""

        # Extract Connection Status
        connected_elem = stream.find('connected')
        is_connected = connected_elem is not None and connected_elem.text == '1'

        # Extract ntripEnable Status
        ntripEnable_elem = stream.find('ntripEnable')
        ntripEnable = ntripEnable_elem is not None and ntripEnable_elem.text == '1'

        # Determine Error State
        # If it's a client or server, connected must be 1. Otherwise, it's an error.
        has_error = not is_connected

        # Validate Mountpoint (if a target is specified)
        mountpoint_match = True
        if target_mountpoint is not None and mountpoint != target_mountpoint:
            mountpoint_match = False
            has_error = True # Flag as error if checking against a specific mountpoint and it misses

        # Extract Format (CMR, CMRp, CMRx, RTCM_V3)
        stream_format = "Unknown"
        # NTRIP configurations often house output format in the <io> block
        for io_elem in stream.findall('io'):
            output_elem = io_elem.find('output')
            if output_elem is not None and output_elem.text:
                out_text = output_elem.text.strip()

                if out_text == "CMR":
                    io_type_elem = io_elem.find('type')
                    io_type = io_type_elem.text.strip() if io_type_elem is not None and io_type_elem.text else ""

                    if io_type == "1":
                        stream_format = "CMRp"
                    elif io_type == "6":
                        stream_format = "CMRx"
                    else:
                        stream_format = "CMR"
                elif out_text == "RTCM_V3":
                    stream_format = "RTCM_V3"
                else:
                    stream_format = out_text # Captures NMEA or other outputs
                break # Found the primary output format, exit loop

        ntrip_streams[stream_type][stream_id]={
            'stream_id': stream_id,
            'operation_type': stream_type,
            'mountpoint': mountpoint,
            'is_connected': is_connected,
            'format': stream_format,
            'has_error': has_error,
            'mountpoint_match': mountpoint_match,
            'casterNum': casterNum,
            'enabled' : ntripEnable
        }

    return ntrip_streams



def _ntrip_live_slot(ntrip, stream_type, stream_id):
    """Return (enabled, mount, format) for a parsed NTRIP stream slot."""
    if not ntrip:
        return (None, None, None)
    slot = ntrip.get(stream_type, {}).get(stream_id)
    if not slot:
        return (None, None, None)
    enabled = slot.get("enabled")
    if enabled is None:
        enabled = None
    else:
        enabled = bool(enabled)
    mount = slot.get("mountpoint")
    if mount is None:
        mount = None
    fmt = slot.get("format")
    if fmt == "Unknown":
        fmt = None
    return (enabled, mount, fmt)


def persist_ntrip_status(GNSS_ID, DB, NTRIP_Valid, live_ntrip=None):
    c1_en, c1_m, _ = _ntrip_live_slot(live_ntrip, "NTripClient", 30)
    c2_en, c2_m, _ = _ntrip_live_slot(live_ntrip, "NTripClient", 37)
    c3_en, c3_m, _ = _ntrip_live_slot(live_ntrip, "NTripClient", 38)
    s1_en, s1_m, s1_f = _ntrip_live_slot(live_ntrip, "NTripServer", 31)
    s2_en, s2_m, s2_f = _ntrip_live_slot(live_ntrip, "NTripServer", 39)
    s3_en, s3_m, s3_f = _ntrip_live_slot(live_ntrip, "NTripServer", 40)
    a1_en, a1_m, a1_f = _ntrip_live_slot(live_ntrip, "NTripCaster", 32)
    a2_en, a2_m, a2_f = _ntrip_live_slot(live_ntrip, "NTripCaster", 33)
    a3_en, a3_m, a3_f = _ntrip_live_slot(live_ntrip, "NTripCaster", 34)

    DB.STATUS.execute(
        """
            UPDATE STATUS SET
                NTRIP_Client_1_Enabled=?, NTRIP_Client_1_Mount=?,
                NTRIP_Client_2_Enabled=?, NTRIP_Client_2_Mount=?,
                NTRIP_Client_3_Enabled=?, NTRIP_Client_3_Mount=?,
                NTRIP_Server_1_Enabled=?, NTRIP_Server_1_Mount=?, NTRIP_Server_1_Format=?,
                NTRIP_Server_2_Enabled=?, NTRIP_Server_2_Mount=?, NTRIP_Server_2_Format=?,
                NTRIP_Server_3_Enabled=?, NTRIP_Server_3_Mount=?, NTRIP_Server_3_Format=?,
                NTRIP_Caster_1_Enabled=?, NTRIP_Caster_1_Mount=?, NTRIP_Caster_1_Format=?,
                NTRIP_Caster_2_Enabled=?, NTRIP_Caster_2_Mount=?, NTRIP_Caster_2_Format=?,
                NTRIP_Caster_3_Enabled=?, NTRIP_Caster_3_Mount=?, NTRIP_Caster_3_Format=?,
                NTRIP_Valid=?,
                NTRIP_Client_1_Live_Enabled=?, NTRIP_Client_1_Live_Mount=?,
                NTRIP_Client_2_Live_Enabled=?, NTRIP_Client_2_Live_Mount=?,
                NTRIP_Client_3_Live_Enabled=?, NTRIP_Client_3_Live_Mount=?,
                NTRIP_Server_1_Live_Enabled=?, NTRIP_Server_1_Live_Mount=?, NTRIP_Server_1_Live_Format=?,
                NTRIP_Server_2_Live_Enabled=?, NTRIP_Server_2_Live_Mount=?, NTRIP_Server_2_Live_Format=?,
                NTRIP_Server_3_Live_Enabled=?, NTRIP_Server_3_Live_Mount=?, NTRIP_Server_3_Live_Format=?,
                NTRIP_Caster_1_Live_Enabled=?, NTRIP_Caster_1_Live_Mount=?, NTRIP_Caster_1_Live_Format=?,
                NTRIP_Caster_2_Live_Enabled=?, NTRIP_Caster_2_Live_Mount=?, NTRIP_Caster_2_Live_Format=?,
                NTRIP_Caster_3_Live_Enabled=?, NTRIP_Caster_3_Live_Mount=?, NTRIP_Caster_3_Live_Format=?
            WHERE id=?
        """,
        (
            DB.NTRIP_Client_1_Enabled,
            DB.NTRIP_Client_1_Mount,
            DB.NTRIP_Client_2_Enabled,
            DB.NTRIP_Client_2_Mount,
            DB.NTRIP_Client_3_Enabled,
            DB.NTRIP_Client_3_Mount,
            DB.NTRIP_Server_1_Enabled,
            DB.NTRIP_Server_1_Mount,
            DB.NTRIP_Server_1_Format,
            DB.NTRIP_Server_2_Enabled,
            DB.NTRIP_Server_2_Mount,
            DB.NTRIP_Server_2_Format,
            DB.NTRIP_Server_3_Enabled,
            DB.NTRIP_Server_3_Mount,
            DB.NTRIP_Server_3_Format,
            DB.NTRIP_Caster_1_Enabled,
            DB.NTRIP_Caster_1_Mount,
            DB.NTRIP_Caster_1_Format,
            DB.NTRIP_Caster_2_Enabled,
            DB.NTRIP_Caster_2_Mount,
            DB.NTRIP_Caster_2_Format,
            DB.NTRIP_Caster_3_Enabled,
            DB.NTRIP_Caster_3_Mount,
            DB.NTRIP_Caster_3_Format,
            NTRIP_Valid,
            c1_en,
            c1_m,
            c2_en,
            c2_m,
            c3_en,
            c3_m,
            s1_en,
            s1_m,
            s1_f,
            s2_en,
            s2_m,
            s2_f,
            s3_en,
            s3_m,
            s3_f,
            a1_en,
            a1_m,
            a1_f,
            a2_en,
            a2_m,
            a2_f,
            a3_en,
            a3_m,
            a3_f,
            GNSS_ID,
        ),
    )
    DB.conn.commit()


def check_NTRIP(GNSS_ID, DB, HTTP):
    NTRIP_Valid = True
    Message = ""

    # Placeholder URL - adjust to the actual path your device uses for NTRIP XML data
    (reply, result) = HTTP.get("/xml/dynamic/merge.xml?ioConfig=")

    if result != 200 or not reply:
        NTRIP_Valid = False
        Message = "Could not get NTRIP status from receiver\n"
        persist_ntrip_status(GNSS_ID, DB, False)
        return (NTRIP_Valid, Message)

    try:
        root = ET.fromstring(reply)
        ET.indent(root, space="    ", level=0)

        # Convert back to string and print
        pretty_xml = ET.tostring(root, encoding="unicode")
#        print(pretty_xml)

        NTRIP=parse_ntrip_status(root)
#        pprint(NTRIP)

        # Persist live slots even when expected-enabled checks fail below.
        live_ntrip = NTRIP

        if DB.NTRIP_Caster_1_Enabled:
            if NTRIP["NTripCaster"][32]["enabled"] == False:
                NTRIP_Valid=False
                Message += "NTRIP Caster 1 is not enabled when it should be\n"
            elif NTRIP["NTripCaster"][32]["mountpoint"] != DB.NTRIP_Caster_1_Mount:
                NTRIP_Valid=False
                Message += "NTRIP Caster 1 mountpoint is {} expected {}\n".format(NTRIP["NTripCaster"][32]["mountpoint"],DB.NTRIP_Caster_1_Mount)
            elif NTRIP["NTripCaster"][32]["format"] != DB.NTRIP_Caster_1_Format:
                NTRIP_Valid=False
                Message += "NTRIP Caster 1 format is {} expected {}\n".format(NTRIP["NTripCaster"][32]["format"],DB.NTRIP_Caster_1_Format)

        if DB.NTRIP_Caster_2_Enabled:
            if NTRIP["NTripCaster"][33]["enabled"] == False:
                NTRIP_Valid=False
                Message += "NTRIP Caster 2 is not enabled when it should be\n"
            elif NTRIP["NTripCaster"][33]["mountpoint"] != DB.NTRIP_Caster_2_Mount:
                NTRIP_Valid=False
                Message += "NTRIP Caster 2 mountpoint is {} expected {}\n".format(NTRIP["NTripCaster"][33]["mountpoint"],DB.NTRIP_Caster_2_Mount)
            elif NTRIP["NTripCaster"][33]["format"] != DB.NTRIP_Caster_2_Format:
                NTRIP_Valid=False
                Message += "NTRIP Caster 2 format is {} expected {}\n".format(NTRIP["NTripCaster"][33]["format"],DB.NTRIP_Caster_2_Format)


        if DB.NTRIP_Caster_3_Enabled:
            if NTRIP["NTripCaster"][34]["enabled"] == False:
                NTRIP_Valid=False
                Message += "NTRIP Caster 3 is not enabled when it should be\n"
            elif NTRIP["NTripCaster"][34]["mountpoint"] != DB.NTRIP_Caster_3_Mount:
                NTRIP_Valid=False
                Message += "NTRIP Caster 3 mountpoint is {} expected {}\n".format(NTRIP["NTripCaster"][34]["mountpoint"],DB.NTRIP_Caster_3_Mount)
            elif NTRIP["NTripCaster"][34]["format"] != DB.NTRIP_Caster_3_Format:
                NTRIP_Valid=False
                Message += "NTRIP Caster 3 format is {} expected {}\n".format(NTRIP["NTripCaster"][34]["format"],DB.NTRIP_Caster_3_Format)


        if DB.NTRIP_Client_1_Enabled:
            if NTRIP["NTripClient"][30]["enabled"] == False:
                NTRIP_Valid=False
                Message += "NTRIP Client 1 is not enabled when it should be\n"
            elif NTRIP["NTripClient"][30]["mountpoint"] != DB.NTRIP_Client_1_Mount:
                NTRIP_Valid=False
                Message += "NTRIP Client 1 mountpoint is {} expected {}\n".format(NTRIP["NTripClient"][30]["mountpoint"],DB.NTRIP_Client_1_Mount)
            elif NTRIP["NTripClient"][30]["has_error"] == True:
                NTRIP_Valid=False
                Message += "NTRIP Client 1 has errors\n"

        if DB.NTRIP_Client_2_Enabled:
            if NTRIP["NTripClient"][37]["enabled"] == False:
                NTRIP_Valid=False
                Message += "NTRIP Client 2 is not enabled when it should be\n"
            elif NTRIP["NTripClient"][37]["mountpoint"] != DB.NTRIP_Client_2_Mount:
                NTRIP_Valid=False
                Message += "NTRIP Client 2 mountpoint is {} expected {}\n".format(NTRIP["NTripClient"][37]["mountpoint"],DB.NTRIP_Client_2_Mount)
            elif NTRIP["NTripClient"][37]["has_error"] == True:
                NTRIP_Valid=False
                Message += "NTRIP Client 2 has errors\n"


        if DB.NTRIP_Client_3_Enabled:
            if NTRIP["NTripClient"][38]["enabled"] == False:
                NTRIP_Valid=False
                Message += "NTRIP Client 3 is not enabled when it should be\n"
            elif NTRIP["NTripClient"][38]["mountpoint"] != DB.NTRIP_Client_3_Mount:
                NTRIP_Valid=False
                Message += "NTRIP Client 3 mountpoint is {} expected {}\n".format(NTRIP["NTripClient"][38]["mountpoint"],DB.NTRIP_Client_3_Mount)
            elif NTRIP["NTripClient"][38]["has_error"] == True:
                NTRIP_Valid=False
                Message += "NTRIP Client 3 has errors\n"


        if DB.NTRIP_Server_1_Enabled:
            if NTRIP["NTripServer"][31]["enabled"] == False:
                NTRIP_Valid=False
                Message += "NTRIP Server 1 is not enabled when it should be\n"
            elif NTRIP["NTripServer"][31]["mountpoint"] != DB.NTRIP_Server_1_Mount:
                NTRIP_Valid=False
                Message += "NTRIP Server 1 mountpoint is {} expected {}\n".format(NTRIP["NTripServer"][31]["mountpoint"],DB.NTRIP_Server_1_Mount)
            elif NTRIP["NTripServer"][31]["format"] != DB.NTRIP_Server_1_Format:
                NTRIP_Valid=False
                Message += "NTRIP Server 1 format is {} expected {}\n".format(NTRIP["NTripServer"][31]["format"],DB.NTRIP_Server_1_Format)

        if DB.NTRIP_Server_2_Enabled:
            if NTRIP["NTripServer"][39]["enabled"] == False:
                NTRIP_Valid=False
                Message += "NTRIP Server 2 is not enabled when it should be\n"
            elif NTRIP["NTripServer"][39]["mountpoint"] != DB.NTRIP_Server_2_Mount:
                NTRIP_Valid=False
                Message += "NTRIP Server 2 mountpoint is {} expected {}\n".format(NTRIP["NTripServer"][39]["mountpoint"],DB.NTRIP_Server_2_Mount)
            elif NTRIP["NTripServer"][39]["format"] != DB.NTRIP_Server_2_Format:
                NTRIP_Valid=False
                Message += "NTRIP Server 2 format is {} expected {}\n".format(NTRIP["NTripServer"][39]["format"],DB.NTRIP_Server_2_Format)


        if DB.NTRIP_Server_3_Enabled:
            if NTRIP["NTripServer"][40]["enabled"] == False:
                NTRIP_Valid=False
                Message += "NTRIP Server 3 is not enabled when it should be\n"
            elif NTRIP["NTripServer"][40]["mountpoint"] != DB.NTRIP_Server_3_Mount:
                NTRIP_Valid=False
                Message += "NTRIP Server 3 mountpoint is {} expected {}\n".format(NTRIP["NTripServer"][40]["mountpoint"],DB.NTRIP_Server_3_Mount)
            elif NTRIP["NTripServer"][40]["format"] != DB.NTRIP_Server_3_Format:
                NTRIP_Valid=False
                Message += "NTRIP Server 3 format is {} expected {}\n".format(NTRIP["NTripServer"][40]["format"],DB.NTRIP_Server_3_Format)


        # --- XML PARSING PLACEHOLDER ---
        # Retrieve actual values from the XML root here. Example:
        # actual_client_1_enabled = root.find('.//client[1]/enabled').text == "1"
        # actual_client_1_mount = root.find('.//client[1]/mount').text
        #
        # Compare actuals with expected (e.g., DB.NTRIP_Client_1_Enabled).
        # If there are mismatches, set NTRIP_Valid = False and append details to Message.
        #
        # if not (actual_client_1_enabled == DB.NTRIP_Client_1_Enabled):
        #     NTRIP_Valid = False
        #     Message += f"Client 1 Enabled is {actual_client_1_enabled}, expected {DB.NTRIP_Client_1_Enabled}\n"
        # -------------------------------

        # Expected mounts stay on STATUS NTRIP_* columns; live values on *_Live_*.
        persist_ntrip_status(GNSS_ID, DB, NTRIP_Valid, live_ntrip)

    except ET.ParseError:
        NTRIP_Valid = False
        Message += "NTRIP XML reply was invalid\n"
        persist_ntrip_status(GNSS_ID, DB, False, None)

    return (NTRIP_Valid, Message)


def check_Power(GNSS_ID, DB, HTTP):

    Power_Valid = False
    Message = "Power could not be determined"


    (reply, result) = HTTP.get("/xml/dynamic/powerData.xml")

    # print(reply)
    if result != 200:
        return(Power_Valid, Message)



    if reply != "":
       root = ET.fromstring(reply)
       B1 = root.find("B1")
    else:
        B1 = None

    if B1 != None:
        Message = ""
        battery_active = B1.find("active") != None
        if not battery_active:
            Power_Valid = True
        else:
            Power_Valid = False
            Message = "Running on Battery"
            logger.debug(DB.Address + ":" + str(DB.Port) + " Battery in use: " + str(Power_Valid))
    else:
        logger.info(DB.Address + ":" + str(DB.Port) + " Reciever does not have a battery")
        Power_Valid = True
    # print(logging_active)
    # print(ftppush_active)

    DB.STATUS.execute("UPDATE STATUS SET Power_Valid=? where id=?", (Power_Valid, GNSS_ID))
    DB.conn.commit()
    return (Power_Valid, Message)


def check_Uptime(GNSS_ID, DB, HTTP):

    Message = "Could not determine uptime\n"

    (reply, result) = HTTP.get("/xml/dynamic/powerData.xml")
    # print(reply)

    root = ET.fromstring(reply)

    uptime = root.find("uptime")
    hours = int(uptime.find("hour").text, 10)
    days = int(uptime.find("day").text, 10)
    total_hours = days * 24 + hours


    logger.debug(DB.Address + ":" + str(DB.Port) + " Uptime (hours): " + str(total_hours))
    DB.STATUS.execute("UPDATE STATUS SET Uptime=? where id=?", (total_hours, GNSS_ID))
    DB.conn.commit()
    if total_hours < 1:
        return (False, "Unit has uptime of less than 1 hour")
    else:
        return (True, "")


def persist_radio_live_status(
    GNSS_ID,
    DB,
    Radio_Str,
    Radio_Valid,
    live_onoff=None,
    live_mode=None,
    live_band=None,
    live_network=None,
    live_frequency=None,
    live_wireless=None,
    live_spacing=None,
):
    DB.STATUS.execute(
        """
            UPDATE STATUS SET
                Radio=?, Radio_Valid=?,
                Radio_Live_OnOff=?, Radio_Live_Mode=?, Radio_Live_Band=?,
                Radio_Live_NetworkNumber=?, Radio_Live_Frequency=?,
                Radio_Live_WirelessMode=?, Radio_Live_ChanSpacing=?
            WHERE id=?
        """,
        (
            Radio_Str,
            Radio_Valid,
            live_onoff,
            live_mode,
            live_band,
            live_network,
            live_frequency,
            live_wireless,
            live_spacing,
            GNSS_ID,
        ),
    )
    DB.conn.commit()


def check_Radio(GNSS_ID, DB, HTTP):

    if not DB.RadioEnabled: #If we aren't checking the radio then just leave
        return (True, "")

    Message = ""

    (reply, result) = HTTP.get("/xml/dynamic/radiosummary.xml")
    # print(reply)

    if reply == None:
        Radio_Valid = False
        Message = "Radiosummary not found. Does the unit have a radio? Or too old firmware.\n"
        persist_radio_live_status(GNSS_ID, DB, Message.strip(), Radio_Valid)
        return (Radio_Valid, Message)

    root = ET.fromstring(reply)
    if root == None:
        Radio_Valid = False
        Message = "Radiosummary.xml not found. Does the unit have a radio? Or too old firmware.\n"
        persist_radio_live_status(GNSS_ID, DB, Message.strip(), Radio_Valid)
        return (Radio_Valid, Message)

    root = radio_summary_root(root)

    radioconfig_root = None
    (config_reply, config_result) = HTTP.get("/xml/dynamic/radioconfig.xml")
    if config_reply:
        try:
            radioconfig_root = ET.fromstring(config_reply)
        except ET.ParseError:
            radioconfig_root = None

    Radio_Valid = True
    live_onoff = None
    live_mode = None
    live_band = None
    live_network = None
    live_frequency = None
    live_wireless = None
    live_spacing = None
    radio_details = []

    expects_combo = receiver_expects_combo_radio(DB.Reciever_Type)
    expect_radio_on = bool(DB.RadioOnOffState)

    RadioOnOffState_node = root.find("RadioOnOffState")
    radioMode_node = root.find("general/radioMode")

    if RadioOnOffState_node is not None and RadioOnOffState_node.text is not None:
        live_onoff = RadioOnOffState_node.text
    if radioMode_node is not None and radioMode_node.text is not None:
        live_mode = radioMode_node.text

    configured_band = DB.RadioBand if DB.RadioBand else "900"
    if expects_combo:
        configured_band = "combo"
    live_band = configured_band

    # When radio checking is enabled but the radio is expected Off, only verify on/off.
    if not expect_radio_on:
        if live_onoff is None:
            Message += "RadioOnOffState not found\n"
            Radio_Valid = False
            Radio_Str = "Radio States not found"
        else:
            if live_onoff != "Off":
                Message += "RadioOnOffState is {}, Expected Off\n".format(live_onoff)
                Radio_Valid = False
            mode_part = live_mode if live_mode is not None else "?"
            Radio_Str = live_onoff + ":" + mode_part + ":" + configured_band
    else:
        instance_count = radio_instance_count(root)
        if instance_count is None and radioconfig_root is not None:
            instance_count = radio_instance_count(radioconfig_root)
        if expects_combo:
            if instance_count is None:
                Message += "Radio instance count could not be determined; combo receivers require {} instances\n".format(
                    COMBO_RADIO_INSTANCE_COUNT
                )
                Radio_Valid = False
            elif instance_count != COMBO_RADIO_INSTANCE_COUNT:
                Message += "Radio instance count is {}, Expected {} for combo receiver type\n".format(
                    instance_count, COMBO_RADIO_INSTANCE_COUNT
                )
                Radio_Valid = False

        if RadioOnOffState_node is None:
            Message += "RadioOnOffState not found\n"
            Radio_Valid = False

        if radioMode_node is None:
            Message += "radioMode not found\n"
            Radio_Valid = False

        if live_onoff is not None and live_mode is not None:
            if live_onoff != "On":
                Message += "RadioOnOffState is {}, Expected On\n".format(live_onoff)
                Radio_Valid = False

            # Read live channel fields whenever the radio reports On (for the UI).
            # Validate mode/channel only when the dashboard expects On.
            if live_onoff == "On":
                radio_band = configured_band
                if radio_band == "combo":
                    detected_band = detect_active_radio_band(root, radioconfig_root)
                    if detected_band is None:
                        Message += "Could not determine active radio band from radiosummary\n"
                        Radio_Valid = False
                    else:
                        radio_band = detected_band
                live_band = radio_band

                if not radio_modes_match(DB.RadioMode, live_mode):
                    Message += "radioMode is {}, Expected {}\n".format(live_mode, DB.RadioMode)
                    Radio_Valid = False

                if radio_band == "900":
                    network_number = xml_find_text(
                        root,
                        "type900/networkId",
                        "type900/networkID",
                        "general/networkID",
                        "general/networkId",
                        "general/networkNumber",
                        "networkID",
                    )
                    if network_number is not None:
                        try:
                            live_network = int(network_number)
                        except (TypeError, ValueError):
                            live_network = None
                        if live_network is not None:
                            radio_details.append("net{}".format(live_network))
                    if DB.RadioNetworkNumber is not None:
                        if network_number is None:
                            Message += "Radio network number could not be determined\n"
                            Radio_Valid = False
                        elif live_network is None or int(live_network) != int(DB.RadioNetworkNumber):
                            Message += "Radio network number is {}, Expected {}\n".format(
                                network_number, DB.RadioNetworkNumber
                            )
                            Radio_Valid = False
                elif radio_band == "450":
                    frequency = xml_find_text(
                        root,
                        "type450/curChannel",
                        "general/currentChannel",
                        "general/currentChannelMHz",
                        "general/frequency",
                        "radio450MHz/currentChannel",
                    )
                    active_chan_spacing = xml_find_text(
                        root,
                        "type450/activeChanSpacing",
                    )
                    wireless_mode_long = xml_find_text(
                        root,
                        "type450/curWirelessModeLong",
                    )
                    if frequency is not None:
                        try:
                            live_frequency = float(frequency)
                        except (TypeError, ValueError):
                            live_frequency = None
                        if live_frequency is not None:
                            radio_details.append("{}MHz".format(frequency))
                    if active_chan_spacing is not None:
                        try:
                            live_spacing = float(active_chan_spacing)
                        except (TypeError, ValueError):
                            live_spacing = None
                        if live_spacing is not None:
                            radio_details.append("{}kHz".format(active_chan_spacing))
                    if wireless_mode_long is not None:
                        live_wireless = wireless_mode_long
                        radio_details.append(wireless_mode_long)

                    if DB.RadioFrequency is not None:
                        if frequency is None:
                            Message += "Radio frequency could not be determined\n"
                            Radio_Valid = False
                        elif live_frequency is None or abs(live_frequency - float(DB.RadioFrequency)) > 0.0005:
                            Message += "Radio frequency is {} MHz, Expected {} MHz\n".format(
                                frequency, DB.RadioFrequency
                            )
                            Radio_Valid = False
                    if DB.RadioWirelessMode is not None:
                        if wireless_mode_long is None:
                            Message += "Radio wireless mode could not be determined\n"
                            Radio_Valid = False
                        elif not wireless_mode_long_matches(DB.RadioWirelessMode, wireless_mode_long):
                            Message += "Radio wireless mode is {}, Expected {} ({})\n".format(
                                wireless_mode_long,
                                DB.RadioWirelessMode,
                                wireless_mode_display_name(DB.RadioWirelessMode),
                            )
                            Radio_Valid = False

            Radio_Str = live_onoff + ":" + live_mode + ":" + configured_band
            if configured_band == "combo" and live_band in ("450", "900"):
                Radio_Str += "(" + live_band + ")"
            if radio_details:
                Radio_Str += ":" + ",".join(radio_details)
        else:
            Radio_Str = "Radio States not found"
            Radio_Valid = False

    logger.debug(DB.Address + ":" + str(DB.Port) + " : " + Radio_Str + " Valid: " + str(Radio_Valid))

    persist_radio_live_status(
        GNSS_ID,
        DB,
        Radio_Str,
        Radio_Valid,
        live_onoff=live_onoff,
        live_mode=live_mode,
        live_band=live_band,
        live_network=live_network,
        live_frequency=live_frequency,
        live_wireless=live_wireless,
        live_spacing=live_spacing,
    )

    if Radio_Valid:
        return (True, "")
    else:
        return (False, Message)


def check_Dyndns(GNSS_ID, DB, HTTP):

    (reply, result) = HTTP.get("/xml/dynamic/ddns_status.xml")

    # print(reply)
    if result != 200:
        DynDNS_Valid = False
        Message = "Could not get Dyndns XML\n"
        return(DynDNS_Valid, Message)

    root = ET.fromstring(reply)
    # Indent the tree (adds whitespace to the tree itself in-place)
    ET.indent(root, space="    ", level=0)

    # Convert back to string and print
    pretty_xml = ET.tostring(root, encoding="unicode")

    DynDNS_Valid = True
    Message = ""
    try:
        DynDNS_Enabled_Node = root.find("./config/ddnsEnable")
        if DynDNS_Enabled_Node is None:
            DynDNS_Enabled = False
        else:
            DynDNS_Enabled = DynDNS_Enabled_Node.text =="1"

    except AttributeError:
#        print("Error Determining DynDns")
        DynDNS_Enabled = False

    if not (DynDNS_Enabled == DB.DynDNS_Enabled):
        DynDNS_Valid = False
        Message += "DynDns is " + str(DynDNS_Enabled) + " expected " + str(DB.DynDNS_Enabled) + "\n"
        logger.debug(DB.Address + ":" + str(DB.Port) + " Dyndns Enabled: " + str(DynDNS_Enabled) + ", Expected Enabled: " + str(DB.DynDNS_Enabled) + ', Valid: ' + str(DynDNS_Valid))
        DB.STATUS.execute("UPDATE STATUS SET DynDNS_Valid=? , DynDNS_Value=? where id=?", (DynDNS_Valid, "N/A", GNSS_ID))
        DB.conn.commit()
    else:
        if DynDNS_Enabled:
            DynDNS_Value = root.find("./config/ddnsClientName").text.lower()
            if not(DynDNS_Value == DB.DynDNS_Host.lower()):
                DynDNS_Valid = False
                Message += "DynDns host is " + str(DynDNS_Value) + " expected " + DB.DynDNS_Host + "\n"
                logger.debug(DB.Address + ":" + str(DB.Port) + " DynDns Host: " + str(DynDNS_Value) + ", Expected To: " + str(DB.DynDNS_Host) + ', Valid: ' + str(DynDNS_Valid))


            if (root.find('./config/ddnsUpdateStatus').text != "ddnsStateSuccess") and (root.find('./config/ddnsUpdateStatus').text != "PosNAStr"):
                DynDNS_Valid = False
                Message += "DynDns result is {} should be ddnsStateSuccess\n".format(root.find('ddnsUpdateStatus').text)

            DB.STATUS.execute("UPDATE STATUS SET DynDNS_Valid=?, DynDNS_Value=? where id=?", (DynDNS_Valid, DynDNS_Value, GNSS_ID))
            DB.conn.commit()
        else:
            DB.STATUS.execute("UPDATE STATUS SET DynDNS_Valid=?, DynDNS_Value=?  where id=?", (DynDNS_Valid, "", GNSS_ID))
            DB.conn.commit()

    return(DynDNS_Valid, Message)


def check_clock(GNSS_ID, DB, HTTP):

    Clock_Valid = False
    Message = "Clock Steering could not be determined\n"
    (reply, result) = HTTP.get("/prog/show?clockSteering")
    # print(reply)
    if reply:
        m = re.search(r'ClockSteering enable=(.*)', reply)
        if m:
            Clock_Valid = Clock = m.group(1) == "yes"
            Clock_Valid = True
            if not Clock_Valid:
                Message = "Clock Steering is not enabled\n"
                logger.debug(DB.Address + ":" + str(DB.Port) + " Clock:: Current: " + str(Clock) + ", Clock Valid: " + str(Clock_Valid))
            else:
                Message = ""
            DB.STATUS.execute("UPDATE STATUS SET Clock=?, Clock_Valid=? where id=?", (Clock, Clock_Valid, GNSS_ID))
            DB.conn.commit()
    return (Clock_Valid, Message)

def check_UPS(GNSS_ID, DB, HTTP):

    Message = ""
    UPS_Valid = False
    UPS = False
    (reply, result) = HTTP.get("/prog/show?UPS")
    # print(reply)
    if reply:
        m = re.search(r'UPS enable=(.*)', reply)
        if m:
            UPS = UPS_Valid = m.group(1) == "yes"
            if UPS_Valid:
                Message = ""
            else:
                Message = "UPS is not enabled\n"
                logger.debug(DB.Address + ":" + str(DB.Port) + " UPS:: Current: " + str(UPS) + ", UPS Valid: " + str(UPS_Valid))
        else:
            logger.debug(DB.Address + ":" + str(DB.Port) + " UPS:: Not supported")
            Message = ""
            UPS_Valid = True
            UPS = False
    DB.STATUS.execute("UPDATE STATUS SET UPS=?, UPS_Valid=? where id=?", (UPS, UPS_Valid, GNSS_ID))
    DB.conn.commit()
    return (UPS_Valid, Message)

def check_PDOP(GNSS_ID, DB, HTTP):

    PDOP_Valid = False
    Message = "PDOP Could not be determined"
    (reply, result) = HTTP.get("/prog/show?pdopMask")
    # print(reply)
    if reply:
        m = re.search(r'PdopMask mask=(.*)', reply)
        if m:
            PDOP = int(m.group(1), 10)
            PDOP_Valid = PDOP == DB.PDOP
            if not PDOP_Valid:
                Message = "PDOP is " + str(PDOP) + " Expected: " + str(DB.PDOP) + "\n"
                logger.debug(DB.Address + ":" + str(DB.Port) + " PDOP:: Current: " + str(PDOP) + ", Expected: " + str(DB.PDOP) + ", PDOP Valid: " + str(PDOP_Valid))
            DB.STATUS.execute("UPDATE STATUS SET PDOP=?, PDOP_Valid=? where id=?", (PDOP, PDOP_Valid, GNSS_ID))
            DB.conn.commit()
    return(PDOP_Valid, Message)

def check_Elev(GNSS_ID, DB, HTTP):

    Elev_Mask_Valid = False
    Message = "Elevation Mask could not be determined"
    (reply, result) = HTTP.get("/prog/show?elevationMask")
    # print(reply)
    if reply:
        m = re.search(r'ElevationMask mask=(.*)', reply)
        if m:
            Elev_Mask = int(m.group(1), 10)
            Elev_Mask_Valid = Elev_Mask == DB.Elev_Mask
            if not Elev_Mask_Valid:
                Message = "Elev mask is " + str(Elev_Mask) + " Expected: " + str(DB.Elev_Mask) + "\n"
                logger.debug(DB.Address + ":" + str(DB.Port) + " Elev:: Current: " + str(Elev_Mask) + ", Expected: " + str(DB.Elev_Mask) + ", PDOP Valid: " + str(Elev_Mask_Valid))

            DB.STATUS.execute("UPDATE STATUS SET Elev_Mask=?, Elev_Mask_Valid=? where id=?", (Elev_Mask, Elev_Mask_Valid, GNSS_ID))
            DB.conn.commit()
    return(Elev_Mask_Valid, Message)

def get_Temperature(GNSS_ID, DB, HTTP):

    (reply, result) = HTTP.get("/prog/show?temperature")
    # print(reply)
    if reply:
        m = re.search(r'Temperature temp=(.*)', reply)
        if m:
            Temperature = float(m.group(1))
            logger.debug(DB.Address + ":" + str(DB.Port) + " Temp:: Current: " + str(Temperature))
            DB.STATUS.execute("UPDATE STATUS SET Temperature=? where id=?", (Temperature, GNSS_ID))
            DB.conn.commit()


def get_Warranty(GNSS_ID, DB, HTTP):

    (reply, result) = HTTP.get("/prog/show?firmwareWarranty")
    # print(reply)
    if reply:
        m = re.search(r'FirmwareWarranty date=(.*)', reply)
        if m:
            Warranty = m.group(1)
            logger.debug(DB.Address + ":" + str(DB.Port) + " Warranty:: Current: " + str(Warranty))
            DB.STATUS.execute("UPDATE STATUS SET Warranty=? where id=?", (Warranty, GNSS_ID))
            DB.conn.commit()

def get_SystemName(GNSS_ID, DB, HTTP):

    (reply, result) = HTTP.get("/prog/show?SystemName")
    # print(reply)
    if reply:
        m = re.search(r'SystemName name=(.*)', reply)
        if m:
            SystemName = m.group(1)
            logger.debug(DB.Address + ":" + str(DB.Port) + " System Name:: Current: " + str(SystemName))
            DB.STATUS.execute("UPDATE STATUS SET SystemName=? where id=?", (SystemName, GNSS_ID))
            DB.conn.commit()

def check_MultipathReject(GNSS_ID, DB, HTTP):

    Message = "Could not determine Multipath Rejection\n"
    MultipathReject_Valid = False
    (reply, result) = HTTP.get("/prog/show?MultipathReject")
    # print(reply)
    if reply:
        m = re.search(r'MultipathReject enable=(.*)', reply)
        if m:
            MultipathReject = m.group(1) == "yes"
            if not MultipathReject:
                MultipathReject_Valid = False
                Message = "Multipath Rejection is not enabled\n"
                logger.debug(DB.Address + ":" + str(DB.Port) + " Multipath Reject:: Current: " + str(MultipathReject))
            else:
                MultipathReject_Valid = True
                Message = ""

            DB.STATUS.execute("UPDATE STATUS SET MultipathReject=?,MultipathReject_Valid=? where id=?", (MultipathReject, MultipathReject_Valid, GNSS_ID))
            DB.conn.commit()
    return(MultipathReject_Valid, Message)

def check_testMode(GNSS_ID, DB, HTTP):

    Message = "Could not determine test mode\n"
    testMode_Valid = False
    (reply, result) = HTTP.get("/prog/show?TestMode")
    # print(reply)
    if reply:
        m = re.search(r'testMode enable=(.*)', reply)
        if m:
            testMode = m.group(1) == "yes"
            testMode_Valid = not testMode
            # testMode_Valid=False
            testMode_Valid = (not testMode) or (DB.Auth == "yes")

            if testMode_Valid:
                Message = ""
            else:
                Message = "Test mode is enabled and auth is not yes. Turning off\n"
                logger.debug(DB.Address + ":" + str(DB.Port) + " testMode :: Current: " + str(testMode))
                (reply, result) = HTTP.get("/prog/set?testmode&enable=no")

            DB.STATUS.execute("UPDATE STATUS SET testMode=?,testMode_Valid=? where id=?", (testMode, testMode_Valid, GNSS_ID))
            DB.conn.commit()
    return(testMode_Valid, Message)

def check_Auth(GNSS_ID, DB, HTTP):

    Ses = requests.Session()
    Host = HTTP.Host
    Port = HTTP.Port
    TimeOut = HTTP.TimeOut
    Auth_Valid = False
    Auth = "Unknown"
    Message = ""

    Auth = "Unknown"
    try:
        auth_url = receiver_url(Host, Port, HTTP.UseHTTPS, "/prog/show?pdopMask")
        tls_verify = HTTP.VerifyTLS if HTTP.UseHTTPS else True
        if HTTP.UseHTTPS and not HTTP.VerifyTLS:
            urllib3.disable_warnings(InsecureRequestWarning)
        t0 = time.monotonic()
        Response = Ses.get(auth_url, timeout=TimeOut, verify=tls_verify)
        logger.info(
            "HTTP GET %s -> %s in %.2fs",
            auth_url,
            Response.status_code,
            time.monotonic() - t0,
        )

        # print(Response.status_code)
        if Response.status_code == 401:
            # Auth Enabled
            Auth = "Yes"
        else:
            # print("Not 401")
            m = re.search(r'PdopMask mask=(.*)', Response.text)
            if m:
                PDOP = int(m.group(1), 10)
                set_url = receiver_url(Host, Port, HTTP.UseHTTPS, "/prog/set?PdopMask&mask=" + str(PDOP))
                t0 = time.monotonic()
                Response = Ses.get(set_url, timeout=TimeOut, verify=tls_verify)
                logger.info(
                    "HTTP GET %s -> %s in %.2fs",
                    set_url,
                    Response.status_code,
                    time.monotonic() - t0,
                )

                m = re.search(r'^ERROR', Response.text)
                if m:
                    logger.debug(DB.Address + ":" + str(DB.Port) + " Auth:: Anonymous")
                    Auth = "Anonymous"
                else:
                    logger.debug(DB.Address + ":" + str(DB.Port) + " Auth:: Disabled")
                    Auth = "no"
    except Exception as err:
        logger.info("Auth check request failed: %s: %s", type(err).__name__, err)


    Auth_Valid = Auth.lower() == DB.Auth.lower()

    if not Auth_Valid:
        Message = "Auth is " + str(Auth) + " Expected: " + DB.Auth + "\n"
        logger.debug(DB.Address + ":" + str(DB.Port) + " Auth:: Current: " + str(Auth) + ", Expected: " + str(DB.Auth) + ", Auth Valid: " + str(Auth_Valid))
    DB.STATUS.execute("UPDATE STATUS SET Auth=?, Auth_Valid=? where id=?", (Auth, Auth_Valid, GNSS_ID))
    DB.conn.commit()

    return(Auth_Valid, Message)

def check_Password(GNSS_ID, DB, HTTP):

    Password_Valid = False
    Message = ""

    try:
        (reply, result) = HTTP.get("/prog/show?pdopMask")
    except:
        pass
    # print(reply)
    if reply:
        m = re.search(r'PdopMask mask=(.*)', reply)
        if m:
            PDOP = int(m.group(1), 10)
            # (reply,result)=HTTP.get("/prog/set?PdopMask&mask="+str(PDOP))
            try:
                (reply, result) = HTTP.get("/prog/set?PdopMask&mask=" + str(PDOP))
            except:
                pass
            # print(reply)
            m = re.search(r'^ERROR', reply)
            # pprint (m)
            if m:
                logger.debug(DB.Address + ":" + str(DB.Port) + " Password:: Incorrect")
                Password_Valid = False
            else:
                logger.debug(DB.Address + ":" + str(DB.Port) + " Password: Correct")
                Password_Valid = True

    if not Password_Valid:
        Message = "Password is not correct \n"

    DB.STATUS.execute("UPDATE STATUS SET Password_Valid=? where id=?", (Password_Valid, GNSS_ID))
    DB.conn.commit()

    return(Password_Valid, Message)



def decdeg2dms(dd):
    negative = dd < 0
    dd = abs(dd)
    minutes, sec = divmod(dd * 3600, 60)
    degrees, minutes = divmod(minutes, 60)
    if negative:
        if degrees > 0:
            degrees = -degrees
        elif minutes > 0:
            minutes = -minutes
        else:
            sec = -sec
    return int(degrees), int(minutes), sec


degree_sign = '\N{DEGREE SIGN}'

def DMSstr(decimal):
    deg, mnt, sec = decdeg2dms(decimal)
    S = str(deg) + degree_sign + str(mnt) + "'" + "{:.5f}".format(sec) + '"'
    return S


def check_Ref(GNSS_ID, DB, HTTP):

    Ref_Valid = False
    Message = "Ref information could not be determined\n"
    (reply, result) = HTTP.get("/prog/show?RefStation")
    # print(reply)
    if reply:
        m = re.search(r"RefStation lat=(.*) lon=(.*) height=(.*) Rtcm2Id=.* Rtcm3Id=.* CmrId=.* Name='(.*)' Code='(.*)'$", reply)
        if m:
            Message = ""
            Ref_Valid = True
            Ref_Lat = float(m.group(1))
            Ref_Long = float(m.group(2))
            Ref_Height = float(m.group(3))
            Ref_Name = m.group(4)
            Ref_Code = m.group(5)

            if Ref_Name:
                Ref_Name = Ref_Name.upper()

            if Ref_Code:
                Ref_Code = Ref_Code.upper()

            # First successful observation: store blank base-station (Ref_Name) from live.
            if _blank(DB.Ref_Name) and not _blank(Ref_Name):
                DB.GNSS.execute(
                    "UPDATE GNSS SET Ref_Name=? WHERE id=?",
                    (Ref_Name, GNSS_ID),
                )
                DB.Ref_Name = Ref_Name

            if not (Ref_Lat == DB.Ref_Lat):
                Ref_Valid = False
                Message += "Latitude is " + str(Ref_Lat) + " (" + DMSstr(Ref_Lat) + ") Expected " + str(DB.Ref_Lat) + " (" + DMSstr(DB.Ref_Lat) + ")\n"

            if not (Ref_Long == DB.Ref_Long):
                Ref_Valid = False
                Message += "Longitude is " + str(Ref_Long) + " (" + DMSstr(Ref_Long) + ") Expected " + str(DB.Ref_Long) + " (" + DMSstr(DB.Ref_Long) + ")\n"

            if not (Ref_Height == DB.Ref_Height):
                Ref_Valid = False
                Message += "Height is " + str(Ref_Height) + " Expected " + str(DB.Ref_Height) + "\n"

            if not _blank(DB.Ref_Name) and not (Ref_Name == DB.Ref_Name):
                Ref_Valid = False
                Message += "Ref Name is '" + str(Ref_Name) + "' Expected " + str(DB.Ref_Name) + "\n"

            if not (Ref_Code == DB.Ref_Code):
                Ref_Valid = False
                Message += "Ref Code is '`" + str(Ref_Code) + "' Expected " + str(DB.Ref_Code) + "\n"

            logger.debug(DB.Address + ":" + str(DB.Port) + " Reference:: Latitude: " + str(Ref_Lat) + " Long: " + str(Ref_Long) + " Height: " + str(Ref_Height) + " Name: " + str(Ref_Name) + " Code: " + str(Ref_Code) + " Valid: " + str(Ref_Valid))
            DB.STATUS.execute("UPDATE STATUS SET Ref_Lat=?, Ref_Long=?, Ref_Height=?, Ref_Name=?, Ref_Code=?,Ref_Valid=? where id=?", (Ref_Lat, Ref_Long, Ref_Height, Ref_Name, Ref_Code, Ref_Valid, GNSS_ID))
            DB.conn.commit()
    return(Ref_Valid, Message)


def _xml_local_tag(tag):
    return tag.split("}", 1)[-1] if "}" in str(tag) else tag


def _parse_ref_station_name_from_merge(reply):
    """Extract refStationName from merge.xml position payloads (pos= or posData=).

    When refStationName is empty (e.g. <refStationName/>), use refStationId.
    """
    if not reply:
        return None
    try:
        root = ET.fromstring(reply)
    except ET.ParseError:
        return None

    live_name = xml_find_text(
        root,
        "pos/referenceStation/refStationName",
        "posData/referenceStation/refStationName",
        "referenceStation/refStationName",
    )
    if live_name:
        return str(live_name).strip()

    live_id = xml_find_text(
        root,
        "pos/referenceStation/refStationId",
        "posData/referenceStation/refStationId",
        "referenceStation/refStationId",
    )
    if live_id:
        return str(live_id).strip()

    # Fall back to a walk when paths differ across firmware.
    found_name = None
    found_id = None
    for node in root.iter():
        tag = _xml_local_tag(node.tag)
        text = str(node.text).strip() if node.text is not None else ""
        if tag == "refStationName" and text:
            found_name = text
            break
        if tag == "refStationId" and text and found_id is None:
            found_id = text
    return found_name or found_id


def _ref_station_names_match(expected, live_name):
    """Exact match, or both names start with VRS (case-insensitive)."""
    expected = str(expected).strip()
    live_name = str(live_name).strip()
    if expected == live_name:
        return True
    return expected.upper().startswith("VRS") and live_name.upper().startswith("VRS")


def check_ref_station_name(GNSS_ID, DB, HTTP):
    """Compare remote refStationName to the stored expected GNSS.RefStationName.

    Newer firmware exposes this under merge.xml?pos=; older receivers use
    merge.xml?posData=. Same pattern as serial number: blank expected is seeded
    from the live remote value. Only applies for RTK position types.
    """
    if not pos_type_expects_rtk(DB.Pos_Type):
        DB.STATUS.execute(
            "UPDATE STATUS SET RefStationName=?, RefStationName_Valid=? WHERE id=?",
            (None, True, GNSS_ID),
        )
        DB.conn.commit()
        return (True, "")

    Message = ""
    live_name = None
    # Newer receivers: ?pos= ; older: ?posData= (often empty on the other endpoint).
    for path in (
        "/xml/dynamic/merge.xml?pos=",
        "/xml/dynamic/merge.xml?posData=",
    ):
        (reply, result) = HTTP.get(path)
        if result == 200 and reply:
            live_name = _parse_ref_station_name_from_merge(reply)
            if live_name:
                break

    if live_name is None or str(live_name).strip() == "":
        Message = "refStationName could not be determined from merge.xml?pos= or posData=\n"
        DB.STATUS.execute(
            "UPDATE STATUS SET RefStationName=?, RefStationName_Valid=? WHERE id=?",
            (None, False, GNSS_ID),
        )
        DB.conn.commit()
        return (False, Message)

    live_name = str(live_name).strip()
    valid = False
    if _blank(DB.Expected_RefStationName):
        # First successful observation: store expected RTK ref name from remote.
        DB.GNSS.execute(
            "UPDATE GNSS SET RefStationName=? WHERE id=?",
            (live_name, GNSS_ID),
        )
        DB.Expected_RefStationName = live_name
        valid = True
    elif _ref_station_names_match(DB.Expected_RefStationName, live_name):
        valid = True
    else:
        Message = "refStationName is '{}', Expected '{}'\n".format(
            live_name, str(DB.Expected_RefStationName).strip()
        )

    DB.STATUS.execute(
        "UPDATE STATUS SET RefStationName=?, RefStationName_Valid=? WHERE id=?",
        (live_name, valid, GNSS_ID),
    )
    DB.conn.commit()
    logger.debug(
        DB.Address + ":" + str(DB.Port)
        + " refStationName: " + str(live_name)
        + " Expected: " + str(DB.Expected_RefStationName)
        + " Valid: " + str(valid)
    )
    return (valid, Message)


def check_Tracking(GNSS_ID, DB, HTTP):
    Message = ""
    (reply, result) = HTTP.get("/prog/show?Tracking")
    if reply:
        # print(reply)

        m = re.search(r"^ERROR", reply)
        if m:
            logger.warning(DB.Address + ":" + str(DB.Port) + " Does not support tracking checking")
            DB.STATUS.execute("UPDATE STATUS SET GPS_Valid=0, GLN_Valid=0, GAL_Valid=0, BDS_Valid=0, QZSS_Valid=0, SBAS_Valid=0, Frequencies_Valid=0 where id=" + str(GNSS_ID))
            DB.conn.commit()
            return (True, "") # This is not a failure for Nagios


# Tracking GpsL1CA=on GpsL2=on GpsL2CS=CM+CL GpsL5=off Sbas=L1CA GlonassL1C=on GlonassL1P=on GlonassL2C=on GlonassL2P=off GlonassL3=off GalileoE1=off GalileoE5A=off GalileoE5B=off GalileoE5AltBoc=off BeidouB1=on BeidouB2=on BeidouB3=offTracking QzssL1CA=on QzssL1SAIF=off QzssL1C=off QzssL2CS=CM+CL QzssL5=I+Q QzssLEX=off
# Tracking GpsL1CA=on GpsL2=on GpsL2CS=CM+CL GpsL5=I+Q Sbas=L1CA GlonassL1C=on GlonassL1P=off GlonassL2C=on GlonassL2P=off GlonassL3=Data+PilotTracking QzssL1CA=off QzssL1SAIF=off QzssL2CS=off QzssL5=off QzssLEX=off
        Frequencies_Valid = True
        Frequencies = 0

        m = re.search(r"GpsL1CA=on", reply)
        if m:
            GPS = 1
            Frequencies = max(Frequencies, 1)
        else:
            GPS = 0
            if DB.GPS:
               logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: GPS L1 Disabled")

        # print("GPS " + str(DB.GPS))
        GPS_Valid = DB.GPS == GPS

        if not GPS_Valid:
            Message += "GPS Not enabled\n"


        if DB.GPS:

            if DB.Frequencies > 1:
                m = re.search(r"GpsL2=on", reply)
                if not m:
                    m = re.search(r"GpsL2=L2CSfallback", reply)

                if m:
                    Frequencies = max(Frequencies, 2)
                    GPS = 2
                else:
                    GPS_Valid = False
                    Frequencies_Valid = False
                    logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: GPS L2 Disabled")
                    Message += "GPS L2 Not Enabled\n"

            if DB.Frequencies > 2:
                m = re.search(r"GpsL5=", reply)
                if m:
                    m = re.search(r"GpsL5=off", reply)
                    if not m:
                        Frequencies = max(Frequencies, 3)
                        GPS = 3
                    else:
                        GPS_Valid = False
                        Frequencies_Valid = False
                        logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: GPS L5 Disabled")
                        Message += "GPS L5 Not Enabled\n"
                else:
                    GPS_Valid = False
                    Frequencies_Valid = False
                    logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: GPS L5 Not available")
                    Message += "GPS L5 Not available\n"

        if not GPS_Valid:
            logger.debug(DB.Address + ":" + str(DB.Port) + " GPS:: GPS Enabled: " + str(DB.GPS) + " Frequencies: " + str(DB.Frequencies) + " Current GPS: " + str(GPS) + " Valid: " + str(GPS_Valid) + " Current Freq: " + str(Frequencies))
        DB.STATUS.execute("UPDATE STATUS SET GPS=?, GPS_Valid=? where id=?", (GPS, GPS_Valid, GNSS_ID))


        m = re.search(r"GlonassL1C=on", reply)

        if m:
            GLN = 1
            Frequencies = max(Frequencies, 1)
        else:
            GLN = 0
            if DB.GLN:
                logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: GLN L1 Disabled")

        GLN_Valid = DB.GLN == GLN

        if not GLN_Valid:
            if DB.GLN:
                Message += "GLN Not enabled\n"
            else:
                Message += "GLN enabled when it should not be\n"


        if DB.GLN:
            if DB.Frequencies > 1:
                m = re.search(r"GlonassL2C=on", reply)

                if not m:
                    m = re.search(r"GlonassL2P=on", reply)

                if m:
                    Frequencies = max(Frequencies, 2)
                    GLN = 2
                else:
                    GLN_Valid = False
                    Frequencies_Valid = False
                    logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: GLN L2 Disabled")
                    Message += "GLN L2 Not enabled\n"

            if DB.Frequencies > 2:
                m = re.search(r"GlonassL3=", reply)
                if m:
                    Frequencies = max(Frequencies, 3)
                    m = re.search(r"GlonassL3=", reply)
                    if m:
                        GLN = 3
                        Frequencies = max(Frequencies, 3)
                    else:
                        GLN_Valid = False
                        Frequencies_Valid = False
                        logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: GLN L3 Disabled")
                        Message += "GLN L3 Not enabled\n"
                else:
                    # GLN_Valid=False   We do not fail these now for the old receivers can not track this
                    # Frequencies_Valid=False
                    logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: GLN L3 N/A")

        if not GLN_Valid:
            logger.debug(DB.Address + ":" + str(DB.Port) + " GLN:: GLN Enabled: " + str(DB.GLN) + " Frequencies: " + str(DB.Frequencies) + " Current GLN: " + str(GLN) + " Valid: " + str(GLN_Valid) + " Current Freq: " + str(Frequencies))
        DB.STATUS.execute("UPDATE STATUS SET GLN=?, GLN_Valid=? where id=?", (GLN, GLN_Valid, GNSS_ID))



        m = re.search(r"GalileoE1=", reply)
        if m:
            m = re.search(r"GalileoE1=off", reply)
            if not m:
                GAL = 1
                Frequencies = max(Frequencies, 1)
            else:
                GAL = 0
                if DB.GAL:
                    logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: GAL E1 Disabled")
        else:
            GAL = 0
            if DB.GAL:
                logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: GAL E1 N/A")

        GAL_Valid = DB.GAL == GAL

        if not GAL_Valid:
            if DB.GAL:
                Message += "GAL Not enabled\n"
            else:
                Message += "GAL enabled when it should not be\n"



        if DB.GAL:
            '''
            if DB.Frequencies> 2:
                m=re.search("GalileoE5A=",reply)
                if m :
                    m=re.search("GalileoE5A=off",reply)
                    if not m :
                        Frequencies=max(Frequencies,2)
                        GAL=2
                    else:
                        GAL_Valid=False
                        Frequencies_Valid=False
                        logger.info(DB.Address+":"+str(DB.Port) + " Tracking:: GAL GalileoE5A Disabled")
                        Message+="GAL E5A Not enabled\n"
                else:
                    GAL_Valid=False
                    Frequencies_Valid=False
                    logger.info(DB.Address+":"+str(DB.Port) + " Tracking:: GAL GalileoE5A Not available")
                    Message+="GAL E5A Not available\n"


            if DB.Frequencies> 2:
                m=re.search("GalileoE5B=",reply)
                if m :
                    m=re.search("GalileoE5B=off",reply)
                    if not m :
                        Frequencies=max(Frequencies,2)
                        GAL=2
                    else:
                        GAL_Valid=False
                        Frequencies_Valid=False
                        logger.info(DB.Address+":"+str(DB.Port) + " Tracking:: GAL GalileoE5B Disabled")
                        Message+="GAL E5B Not enabled\n"
                else:
                    GAL_Valid=False
                    Frequencies_Valid=False
                    logger.info(DB.Address+":"+str(DB.Port) + " Tracking:: GAL GalileoE5B N/A")
                    Message+="GAL E5B Not avaialble\n"

            '''

            if DB.Frequencies > 2:
                m = re.search(r"GalileoE5AltBoc=", reply)
                if m:
                    m = re.search(r"GalileoE5AltBoc=off", reply)
                    if not m:
                        Frequencies = max(Frequencies, 2)
                        GAL = 2
                    else:
                        GAL_Valid = False
                        Frequencies_Valid = False
                        logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: GAL GalileoE5AltBoc Disabled")
                        Message += "GAL E5AtlBoc Not enabled\n"
                else:
                    GAL_Valid = False
                    Frequencies_Valid = False
                    logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: GAL GalileoE5AltBoc N/A")
                    Message += "GAL E5AltBoc Not avaialble\n"


        if not GAL_Valid:
            logger.debug(DB.Address + ":" + str(DB.Port) + " GAL:: GAL Enabled: " + str(DB.GAL) + " Frequencies: " + str(DB.Frequencies) + " Current GAL: " + str(GAL) + " Valid: " + str(GAL_Valid) + " Current Freq: " + str(Frequencies))
        DB.STATUS.execute("UPDATE STATUS SET GAL=?, GAL_Valid=? where id=?", (GAL, GAL_Valid, GNSS_ID))



        m = re.search(r"BeidouB1=on", reply)
        if m:
            BDS = 1
            Frequencies = max(Frequencies, 1)
        else:
            BDS = 0
            if DB.BDS:
                logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: BDS B1 Disabled or N/A")

        BDS_Valid = DB.BDS == BDS
        # print("BDS: " + str(DB.BDS) + ' :: ' + str(BDS) + ' ::: ' +  str(BDS_Valid))

        if not BDS_Valid:
            if DB.BDS:
                Message += "BDS Not Enabled\n"
            else:
                Message += "BDS Enabled when it should not be\n"


        if DB.BDS:
            if DB.Frequencies > 1:
                m = re.search(r"BeidouB2=on", reply)
                if m:
                    Frequencies = max(Frequencies, 2)
                    BDS = 2
                else:
                    BDS_Valid = False
                    Frequencies_Valid = False
                    logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: BDS B2 Disabled or N/A")
                    Message += "BDS B2 Not Enabled or N/A\n"

            # if DB.Frequencies> 2:
            #    m=re.search("BeidouB3=on",reply)
            #    if m :
            #        Frequencies=max(Frequencies,3)
            #    else:
            #        BDS_Valid=False
            #        Frequencies_Valid=False
            #        logger.info(DB.Address+":"+str(DB.Port) + " Tracking:: BDS B3 Disabled")

        if not BDS_Valid:
            logger.debug(DB.Address + ":" + str(DB.Port) + " BDS:: BDS Enabled: " + str(DB.BDS) + " Frequencies: " + str(DB.Frequencies) + " Current BDS: " + str(BDS) + " Valid: " + str(BDS_Valid) + " Current Freq: " + str(Frequencies))
        DB.STATUS.execute("UPDATE STATUS SET BDS=?, BDS_Valid=? where id=?", (BDS, BDS_Valid, GNSS_ID))



        m = re.search(r"QzssL1CA=on", reply)

        if m:
            QZSS = 1
            Frequencies = max(Frequencies, 1)
        else:
            QZSS = 0
            if DB.QZSS:
                logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: QZSS L1 Disabled")

        QZSS_Valid = DB.QZSS == QZSS

        if not QZSS_Valid:
            if DB.QZSS:
                Message += "QZSS Not Enabled\n"
            else:
                Message += "QZSS Enabled when shouldn't be\n"


        if DB.QZSS:
            if DB.Frequencies > 1:
                m = re.search(r"QzssL2CS=", reply)
                if m:
                    m = re.search(r"QzssL2CS=off", reply) # make sure we have the field and then confirm it is off
                    if not m:
                        Frequencies = max(Frequencies, 2)
                        QZSS = 2
                    else:
                        QZSS_Valid = False
                        Frequencies_Valid = False
                        logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: QZSS L2 Disabled")
                        Message += "QZSS L2 Disabled\n"
                else:
                    QZSS_Valid = False
                    Frequencies_Valid = False
                    logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: QZSS L2 not available")
                    Message += "QZSS L2 N/A\n"

            if DB.Frequencies > 2:
                m = re.search(r"QzssL5=", reply)
                if m:
                    m = re.search(r"QzssL5=off", reply) # make sure we have the field and then confirm it is off
                    if not m:
                        Frequencies = max(Frequencies, 2)
                        QZSS = 3
                    else:
                        QZSS = False
                        Frequencies_Valid = False
                        logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: QZSS L5 Disabled")
                        Message += "QZSS L5 Disabled\n"
                else:
                    QZSS = False
                    Frequencies_Valid = False
                    logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: QZSS L5 not available")
                    Message += "QZSS L5 N/A\n"

        if not QZSS_Valid:
            logger.debug(DB.Address + ":" + str(DB.Port) + " QZSS:: QZSS Enabled: " + str(DB.QZSS) + " Frequencies: " + str(DB.Frequencies) + " Current QZSS: " + str(QZSS) + " Valid: " + str(QZSS_Valid) + " Current Freq: " + str(Frequencies))

        DB.STATUS.execute("UPDATE STATUS SET QZSS=?, QZSS_Valid=? where id=?", (QZSS, QZSS_Valid, GNSS_ID))



        m = re.search(r"Sbas=", reply)
        if m:
            m = re.search(r"Sbas=off", reply) # make sure we have the field and then confirm it is off
            if not m:
                Frequencies = max(Frequencies, 1)
                SBAS = 1
            else:
                SBAS = 0
                Frequencies_Valid &= not DB.SBAS #IF SBAS is meant to be on then make Freq's valid false
                logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: SBAS L1 Disabled")
        else:
            SBAS = 0
            Frequencies_Valid = not DB.SBAS
            if not Frequencies_Valid:
                logger.info(DB.Address + ":" + str(DB.Port) + " Tracking:: SBAS L1 N/A")


        SBAS_Valid = DB.SBAS == SBAS

        if not SBAS_Valid:
           Message += "SBAS is: " + str(SBAS) + " Should be: " + str(DB.SBAS) + "\n" # Not dealing with L5 at the moment
           logger.debug(DB.Address + ":" + str(DB.Port) + " SBAS:: SBAS Enabled: " + str(DB.SBAS) + " Frequencies: " + str(DB.Frequencies) + " Current SBAS: " + str(SBAS) + " Valid: " + str(SBAS_Valid) + " Current Freq: " + str(Frequencies))

        DB.STATUS.execute("UPDATE STATUS SET SBAS=?, SBAS_Valid=? where id=?", (SBAS, SBAS_Valid, GNSS_ID))

        if not Frequencies_Valid:
            Message += "Frequencies " + str(Frequencies) + " expected " + str(DB.Frequencies) + "\n"
            logger.debug(DB.Address + ":" + str(DB.Port) + " Frequencies:: Frequencies: " + str(Frequencies) + " Valid: " + str(Frequencies_Valid))
        DB.STATUS.execute("UPDATE STATUS SET Frequencies=?, Frequencies_Valid=? where id=?", (Frequencies, Frequencies_Valid, GNSS_ID))
        DB.conn.commit()

        OK = GPS_Valid and GLN_Valid and GAL_Valid and BDS_Valid and SBAS_Valid and QZSS_Valid and Frequencies_Valid
        return (OK, Message)
    else:
        return (False, "Could not determine Tracking\n")

def check_timed(GNSS_ID, DB, HTTP):

    def check_receiver_timed_installed(termLicense, installed, message):
        if termLicense == None:
            if installed:
                result = False
                message += "License check FAILED: No Timed License XML when expected\n"
                logging.warning("termLicense_installed check FAILED: No Timed License XML when expected".format())
                return(result, message)
            else:
                result = True
                logging.info("termLicense_installed check PASSED: No Timed License XML when not expected".format())
                return(result, message)

        termLicense_installed = termLicense.find("./installed")
        # XML.dump(termLicense_installed)
        if termLicense_installed == None:
            if installed:
                result = False
                message += "License check FAILED: No Timed License when expected\n"
                logging.warning("termLicense_installed check FAILED: No Timed License when expected".format())
            else:
                result = True
                logging.info("termLicense_installed check PASSED: No Timed License when not expected".format())
        else:
            logging.debug("termLicense_installed: {}".format(termLicense_installed.text))
            if installed:
                result = termLicense_installed.text == "1"
                if not result:
                    message += "Termed check FAILED: Expected 1 Got {}\n".format(termLicense_installed.text)
            else:
                result = termLicense_installed.text == "0"
                if not result:
                    message += "Termed check FAILED: Expected 0 Got {}\n".format(termLicense_installed.text)

            if result:
                logging.info("termLicense_installed check: {}".format(result))
            else:
                logging.warning("termLicense_installed check  FAILED: {}".format(result))

        return(result, message)


    def check_receiver_timed_active(termLicense, End_Time_Min, End_Time_Max, message):
        termLicense_active_str = termLicense.find("./extra").text
        # Note: End_Time and time_delta are undefined in original scope here, logic may need adjustment based on original global vars
        # Assuming they were global or passed in original code, but they are missing from args here.
        # Leaving as is to match original logic structure.

        # Placeholder for missing variables if this function is called:
        End_Time = datetime.datetime.now() # This is likely wrong without context
        time_delta = datetime.timedelta(0)

        if datetime.datetime.utcnow() < End_Time + time_delta:
            result = termLicense_active_str == "Active"
            if result:
                logging.info("termLicense_expired active check: {}".format(termLicense_active_str))
            else:
                message += "Term License active check FAILED: {}\n".format(termLicense_active_str)
                logging.warning("termLicense_expired active check  FAILED: {}".format(termLicense_active_str))
        else:
            result = termLicense_active_str != "Active"
            if result:
                    logging.info("termLicense_expired expired check: {}".format(termLicense_active_str))
            else:
                    logging.warning("termLicense_expired expired check  FAILED: {}".format(termLicense_active_str))

        return(result)

    def check_receiver_timed_range(termLicense, Min_Delta, Max_Delta, message):
        current_time = datetime.datetime.now(UTC)
        date_min = current_time + datetime.timedelta(minutes=Min_Delta)
        date_max = current_time + datetime.timedelta(minutes=Max_Delta)

        termLicense_end_date_str = termLicense.find("./status").text
        # print(termLicense_end_date_str)
        try:
            termLicense_end_date = datetime.datetime.strptime(termLicense_end_date_str, "%Y-%m-%d %H:%M")
        except:
            termLicense_end_date = datetime.datetime.strptime(termLicense_end_date_str, "%Y-%m-%d")

        termLicense_end_date = termLicense_end_date.replace(tzinfo=datetime.timezone.utc)


        result = True
        if termLicense_end_date < date_min:
            message += "Timed_range min FAILED: Got {} Expected less than {}\n".format(termLicense_end_date, date_min)
            logging.warning("check_receiver_timed_range min FAILED: Got {} Expected more than {}".format(termLicense_end_date, date_min))
            result = False

        if termLicense_end_date > date_max:
            message += "Timed_range max FAILED: Got {} Expected more than {}\n".format(termLicense_end_date, date_max)
            logging.warning("check_receiver_timed_range max FAILED: Got {} Expected less than {}".format(termLicense_end_date, date_min))
            result = False

        return(result, message)

    timed_message = ""
    (reply, result) = HTTP.get("/xml/dynamic/merge.xml?config=")
    config = ET.fromstring(reply)
    timed_xml = config.find("./config/termLicense")

    # pprint(timed_xml)
    # pprint(DB.Timed_Active)
    # pprint(timed_message)

    (result, timed_message) = check_receiver_timed_installed(timed_xml, DB.Timed_Active, timed_message)

    if DB.Timed_Active and result:
        (result, timed_message) = check_receiver_timed_range(timed_xml, DB.Timed_Delta_Min, DB.Timed_Delta_Max, timed_message)

    DB.STATUS.execute("UPDATE STATUS SET TIMED_Valid=? where id=?", (result, GNSS_ID))
    DB.conn.commit()

    return(result, timed_message)




DB = DB_Class()
_run_t0 = time.monotonic()
DB.open()
firmware_Versions = DB.read_Firmware_configuration()
DB.read_GNSS_configuration(args.GNSS_ID)
DB.read_status_syslog(args.GNSS_ID)

# Per-receiver Verbose Status (Nagios-safe): file + syslog INFO, not stderr
_verbosity = args.verbose
_verbose_log = None
if DB.VerboseStatus:
    _verbosity = max(_verbosity, 1)
    _verbose_log = "/var/www/html/Dashboard/SysLog/Status_Update_{}.log".format(args.GNSS_ID)
configure_logging(
    _verbosity,
    log_file=_verbose_log,
    to_stderr=args.verbose > 0,
)
logger.info(
    "Status_Update start GNSS_ID=%s cli_verbose=%s db_verbose=%s log_file=%s",
    args.GNSS_ID,
    args.verbose,
    DB.VerboseStatus,
    _verbose_log or "-",
)
logger.info(
    "receiver %s:%s https=%s verify_tls=%s enabled=%s name=%r",
    DB.Address,
    DB.Port,
    DB.UseHTTPS,
    DB.VerifyTLS,
    DB.Enabled,
    DB.name,
)
DB.begin_status_batch()


STATUS_Update_Check (DB, args.GNSS_ID, DB.Enabled)

# Here we always have a record for the GNSS receiver we are updating, with null's for the unchecked items.


if not DB.Enabled:
    DB.flush_status_batch()
    logger.info("host disabled; exiting OK (%.2fs)", time.monotonic() - _run_t0)
    print("OK: Host Disabled")
    sys.exit(0)

HTTP = HTTP_Class(DB.Address, DB.Port, DB.User_Name, DB.Password, 10, DB.UseHTTPS, DB.VerifyTLS)
# DB.Password

_t = time.monotonic()
logger.info("check login_locked: start")
(locked, locked_message) = check_login_locked(args.GNSS_ID, DB, HTTP)
logger.info(
    "check login_locked: done in %.2fs locked=%s",
    time.monotonic() - _t,
    locked,
)
if locked:
    logger.warning(DB.Address + ":" + str(DB.Port) + " login locked out")
    DB.flush_status_batch()
    print("ERROR: " + locked_message.strip())
    sys.exit(2)

_t = time.monotonic()
logger.info("check firmware_and_password: start")
_fw_ok = check_firmware_and_password(args.GNSS_ID, DB, HTTP)
logger.info(
    "check firmware_and_password: done in %.2fs ok=%s",
    time.monotonic() - _t,
    bool(_fw_ok),
)
if not _fw_ok:
    logger.warning(DB.Address + ":" + str(DB.Port) + " Is down or wrong password")
    DB.flush_status_batch()
    print("ERROR: Down or wrong password")
    sys.exit(2)
else:
    logger.info(DB.Address + ":" + str(DB.Port) + " Is up")

OK = True
Result_String = ""

def _accumulate(result):
    global OK, Result_String
    Success, Message = result[0], result[1] if len(result) > 1 else ""
    if not Success:
        Result_String += Message or ""
    OK = OK and Success
    return Success, Message

_accumulate(run_check("firmware", check_firmware, args.GNSS_ID, firmware_Versions, DB, HTTP))
_accumulate(run_check("auth", check_Auth, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("password", check_Password, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("dyndns", check_Dyndns, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("radio", check_Radio, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("tracking", check_Tracking, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("serial_and_type", check_serial_and_type, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("ups", check_UPS, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("ref", check_Ref, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("position_type", check_position_type, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("motion_type", check_motion_type, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("antenna", check_antenna, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("logging", check_logging, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("email", check_email, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("syslog", check_SysLog, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("clock", check_clock, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("pdop", check_PDOP, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("elev", check_Elev, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("ftp", check_FTP, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("ntrip", check_NTRIP, args.GNSS_ID, DB, HTTP))
_accumulate(run_check("power", check_Power, args.GNSS_ID, DB, HTTP))

run_check("temperature", get_Temperature, args.GNSS_ID, DB, HTTP)
run_check("warranty", get_Warranty, args.GNSS_ID, DB, HTTP)
run_check("system_name", get_SystemName, args.GNSS_ID, DB, HTTP)

_accumulate(run_check("multipath_reject", check_MultipathReject, args.GNSS_ID, DB, HTTP))

#(Success, Message) = check_testMode(args.GNSS_ID, DB, HTTP)
#if DB.Firmware != "EOL":
#    (Success, Message) = check_errors(args.GNSS_ID, DB, HTTP)
# (Success, Message) = check_timed(args.GNSS_ID, DB, HTTP)

logger.info(
    "checks complete ok=%s elapsed=%.2fs",
    OK,
    time.monotonic() - _run_t0,
)

if OK:
    (Success, Message) = run_check("uptime", check_Uptime, args.GNSS_ID, DB, HTTP)
    DB.flush_status_batch()
    if Success:
        logger.info(DB.Address + ":" + str(DB.Port) + " OK (%.2fs)", time.monotonic() - _run_t0)
        print("OK : " + DB.Address + ":" + str(DB.Port))
        sys.exit(0)
    else:
        logger.info(DB.Address + ":" + str(DB.Port) + " " + Message)
        print("WARNING : " + DB.Address + ":" + str(DB.Port) + " " + Message)
        sys.exit(1)
else:
    DB.flush_status_batch()
    logger.info(DB.Address + ":" + str(DB.Port) + " ERROR: " + Result_String)
    print("ERROR: " + Result_String) # Python 3 handles utf-8 encoding by default in print
    sys.exit(2)
