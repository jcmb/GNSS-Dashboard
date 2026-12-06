"""Shared security helpers for GNSS Dashboard CGI scripts."""

import hashlib
import hmac
import os
import re
import time
import xml.etree.ElementTree as ET

try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError:
    Fernet = None
    InvalidToken = Exception


_ENCRYPTED_PREFIX = "enc:"


def _secret_key_paths():
    try:
        from db_inc import cgiDir
        cgi_dir = cgiDir()
    except ImportError:
        cgi_dir = os.path.dirname(os.path.abspath(__file__)) + os.sep
    return [
        os.environ.get("GNSS_SECRET_KEY", "").strip(),
        "/usr/lib/cgi-bin/Dashboard/secret_key",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "secret_key"),
        os.path.join(cgi_dir, "secret_key"),
    ]


def get_secret_key():
    for path in _secret_key_paths():
        if not path:
            continue
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as handle:
                key = handle.read().strip()
            if key:
                return key.encode("utf-8")
        if len(path) >= 32 and not os.path.isfile(path):
            return path.encode("utf-8")
    raise RuntimeError(
        "GNSS secret key not configured. Set GNSS_SECRET_KEY or create secret_key in the cgi directory."
    )


def _fernet():
    if Fernet is None:
        return None
    raw = get_secret_key()
    import base64
    key = base64.urlsafe_b64encode(hashlib.sha256(raw).digest())
    return Fernet(key)


def encrypt_receiver_password(plain):
    if plain is None or plain == "":
        return plain
    if Fernet is None:
        return plain
    fernet = _fernet()
    if fernet is None:
        return plain
    token = fernet.encrypt(str(plain).encode("utf-8")).decode("ascii")
    return _ENCRYPTED_PREFIX + token


def receiver_login_locked(xml_text):
    """Return True when receiver login.xml reports <LOCKED>1</LOCKED>."""
    if not xml_text:
        return False
    if "<LOCKED>1</LOCKED>" in xml_text:
        return True
    try:
        locked = ET.fromstring(xml_text).find("LOCKED")
        return locked is not None and str(locked.text).strip() == "1"
    except ET.ParseError:
        return False


def decrypt_receiver_password(stored):
    if stored is None:
        return ""
    stored = str(stored)
    if not stored.startswith(_ENCRYPTED_PREFIX):
        return stored
    if Fernet is None:
        return stored
    fernet = _fernet()
    if fernet is None:
        return stored
    token = stored[len(_ENCRYPTED_PREFIX):].encode("ascii")
    try:
        return fernet.decrypt(token).decode("utf-8")
    except InvalidToken:
        return stored


def generate_csrf_token(user_id):
    secret = get_secret_key()
    ts = str(int(time.time()))
    msg = f"{user_id}:{ts}".encode("utf-8")
    sig = hmac.new(secret, msg, hashlib.sha256).hexdigest()
    return f"{ts}:{sig}"


def validate_csrf_token(token, user_id, max_age=3600):
    if not token or ":" not in token:
        return False
    ts, sig = token.split(":", 1)
    try:
        ts_int = int(ts)
    except ValueError:
        return False
    if time.time() - ts_int > max_age:
        return False
    secret = get_secret_key()
    msg = f"{user_id}:{ts}".encode("utf-8")
    expected = hmac.new(secret, msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def require_csrf(form, user_id):
    token = form.getfirst("csrf_token", "")
    if not validate_csrf_token(token, user_id):
        print("CSRF validation failed<br/>")
        raise SystemExit(403)


def verify_user_exists(cursor, user_id):
    cursor.execute("SELECT id FROM Users WHERE id=?", (user_id,))
    if cursor.fetchone() is None:
        print("Invalid user<br/>")
        raise SystemExit(403)


def verify_gnss_owner(cursor, gnss_id, user_id):
    cursor.execute("SELECT User_ID FROM GNSS WHERE id=?", (gnss_id,))
    row = cursor.fetchone()
    if row is None or str(row[0]) != str(user_id):
        print("Access denied<br/>")
        raise SystemExit(403)


def gnss_use_https_enabled(value):
    return value in (1, True, "1", "true", "True")


def gnss_verify_tls_enabled(value):
    return value in (1, True, "1", "true", "True")


def receiver_scheme(use_https):
    return "https" if gnss_use_https_enabled(use_https) else "http"


def receiver_url(address, port, use_https=False, path=""):
    if not address:
        return ""
    if port in (None, ""):
        port = 443 if gnss_use_https_enabled(use_https) else 80
    url = "{}://{}:{}".format(receiver_scheme(use_https), address, port)
    if path:
        if not path.startswith("/"):
            path = "/" + path
        return url + path
    return url


def ensure_table_columns(conn, table, columns):
    """Add only missing columns (PRAGMA first). Avoids ALTER-on-every-run lock storms."""
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", table or ""):
        raise ValueError("Invalid table name")
    existing = {
        row[1] for row in conn.execute("PRAGMA table_info({})".format(table))
    }
    added = False
    for name, coltype in columns:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name or ""):
            raise ValueError("Invalid column name")
        if name in existing:
            continue
        conn.execute(
            "ALTER TABLE {} ADD COLUMN {} {}".format(table, name, coltype)
        )
        added = True
    if added:
        conn.commit()


def ensure_gnss_https_column(conn):
    ensure_table_columns(
        conn,
        "GNSS",
        (
            ("UseHTTPS", "BOOLEAN"),
            ("VerifyTLS", "BOOLEAN"),
            ("VerboseStatus", "BOOLEAN"),
        ),
    )
    try:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_gnss_user_id ON GNSS(User_ID)"
        )
        conn.commit()
    except Exception:
        pass


def sanitize_upload_filename(name):
    name = os.path.basename(name)
    if not re.match(r"^[A-Za-z0-9._-]+\.(timg|img)$", name, re.IGNORECASE):
        raise ValueError(f"Invalid firmware filename: {name}")
    return name


def validate_prog_command(cmd):
    if not re.match(r"^[A-Za-z0-9_]+$", cmd or ""):
        raise ValueError("Invalid programmatic command")


def validate_prog_params(params):
    if params is None:
        return ""
    params = str(params)
    if re.search(r"[\r\n]", params):
        raise ValueError("Invalid programmatic parameters")
    if len(params) > 500:
        raise ValueError("Programmatic parameters too long")
    return params
