#!/usr/bin/env python3
"""
MATCHARAP backend  -  Python 3.8+ standard library only (no pip install needed).

    python3 server.py                 # http://127.0.0.1:8000
    python3 server.py --port 5000
    python3 server.py --reseed        # re-import products_seed.json (updates existing products)

Serves the website from ./public and a JSON API under /api/*.
Data lives in ./matcharap.db (SQLite).  All money is stored as integer centavos.
"""
import argparse
import hmac
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLIC_DIR = os.path.join(BASE_DIR, "public")
SCHEMA_PATH = os.path.join(BASE_DIR, "schema.sql")
SEED_PATH = os.path.join(BASE_DIR, "products_seed.json")
DB_PATH = os.environ.get("MATCHARAP_DB", os.path.join(BASE_DIR, "matcharap.db"))

PAYMENT_METHODS = ("GCash / Maya", "Credit / Debit Card", "Cash on Delivery")
ORDER_STATUSES = ("pending", "confirmed", "preparing", "out_for_delivery", "delivered", "cancelled")
MAX_BODY = 64 * 1024
MAX_LINES = 50
MAX_QTY = 50
RATE_LIMIT = 30          # POST requests ...
RATE_WINDOW = 60         # ... per this many seconds, per IP


# ----------------------------------------------------------------------------- helpers
class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)  # manual transactions
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def peso(centavos):
    """centavos -> number of pesos for JSON (int when whole, else 2-decimals float)."""
    return centavos // 100 if centavos % 100 == 0 else round(centavos / 100, 2)


_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
_PHONE = re.compile(r"^[0-9+()\-.\s]{7,25}$")


def clean(value, field, min_len=1, max_len=200, multiline=False):
    if not isinstance(value, str):
        raise ApiError(400, f"{field} is required.")
    value = _CTRL.sub("", value.replace("\r\n", "\n"))
    if not multiline:
        value = " ".join(value.split())
    value = value.strip()
    if len(value) < min_len:
        raise ApiError(400, f"{field} is too short." if value else f"{field} is required.")
    if len(value) > max_len:
        raise ApiError(400, f"{field} must be at most {max_len} characters.")
    return value


def clean_email(value):
    email = clean(value, "Email", 3, 254)
    if not _EMAIL.match(email):
        raise ApiError(400, "Please enter a valid email address.")
    return email


def digits(s):
    return re.sub(r"\D", "", s or "")


# ----------------------------------------------------------------------------- database setup
def init_db(reseed=False):
    conn = connect()
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        with open(SCHEMA_PATH, encoding="utf-8") as f:
            conn.executescript(f.read())
        count = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        if count == 0 or reseed:
            seed_products(conn)
        # admin token: env var wins, otherwise generated once and kept in the DB
        if not os.environ.get("ADMIN_TOKEN"):
            row = conn.execute("SELECT value FROM settings WHERE key='admin_token'").fetchone()
            if not row:
                conn.execute("INSERT INTO settings(key, value) VALUES ('admin_token', ?)",
                             (secrets.token_urlsafe(24),))
    finally:
        conn.close()


def seed_products(conn):
    with open(SEED_PATH, encoding="utf-8") as f:
        items = json.load(f)
    ids = set()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for i, p in enumerate(items):
            if p["id"] in ids:
                raise ValueError(f"Duplicate product id in seed: {p['id']}")
            ids.add(p["id"])
            conn.execute(
                """INSERT INTO products(id,title,category,price_centavos,rating,reviews_count,image,
                                        description,ingredients,sort_order)
                   VALUES(?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                     title=excluded.title, category=excluded.category,
                     price_centavos=excluded.price_centavos, rating=excluded.rating,
                     reviews_count=excluded.reviews_count, image=excluded.image,
                     description=excluded.description, ingredients=excluded.ingredients,
                     sort_order=excluded.sort_order, updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')""",
                (p["id"], p["title"], p["category"], int(round(float(p["price"]) * 100)),
                 float(p.get("rating", 0)), int(p.get("reviewsCount", 0)), p.get("image", ""),
                 p.get("description", ""), p.get("ingredients", ""), i),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    print(f"  Seeded {len(items)} products.")


def get_admin_token():
    env = os.environ.get("ADMIN_TOKEN")
    if env:
        return env
    conn = connect()
    try:
        row = conn.execute("SELECT value FROM settings WHERE key='admin_token'").fetchone()
        return row["value"] if row else ""
    finally:
        conn.close()


# ----------------------------------------------------------------------------- serializers
def product_json(r):
    return {
        "id": r["id"], "title": r["title"], "category": r["category"],
        "price": peso(r["price_centavos"]), "rating": r["rating"],
        "reviewsCount": r["reviews_count"], "image": r["image"],
        "description": r["description"], "ingredients": r["ingredients"],
        "available": bool(r["is_available"]),
    }


def order_json(conn, o):
    items = conn.execute("SELECT * FROM order_items WHERE order_id=? ORDER BY id", (o["id"],)).fetchall()
    return {
        "reference": o["reference"], "status": o["status"], "createdAt": o["created_at"],
        "customer": {"name": o["customer_name"], "phone": o["customer_phone"],
                     "address": o["delivery_address"], "payment": o["payment_method"]},
        "promoCode": o["promo_code"],
        "subtotal": peso(o["subtotal_centavos"]), "shipping": peso(o["shipping_centavos"]),
        "discount": peso(o["discount_centavos"]), "total": peso(o["total_centavos"]),
        "items": [{
            "productId": i["product_id"], "title": i["product_title"], "quantity": i["quantity"],
            "unitPrice": peso(i["unit_price_centavos"] + i["surcharge_centavos"]),
            "lineTotal": peso(i["line_total_centavos"]),
            "options": json.loads(i["options_json"]) if i["options_json"] else None,
        } for i in items],
    }


# ----------------------------------------------------------------------------- business logic
def shipping_fee(conn):
    row = conn.execute("SELECT value FROM settings WHERE key='shipping_fee_centavos'").fetchone()
    return int(row["value"]) if row else 6000


def is_drink(category):
    return "Drink" in category or "Fusion" in category


def option_surcharge(conn, category, options):
    """Return (surcharge_centavos, cleaned_options) for a cart line."""
    if not options:
        return 0, None
    if not isinstance(options, dict):
        raise ApiError(400, "Invalid item options.")
    cleaned = {}
    for key in ("size", "sweetness", "milk"):
        val = options.get(key)
        if val is not None:
            cleaned[key] = clean(str(val), f"Option {key}", 1, 60)
    if not is_drink(category):
        return 0, cleaned or None
    total = 0
    rows = conn.execute("SELECT kind, keyword, surcharge_centavos FROM option_surcharges").fetchall()
    for kind in ("size", "milk"):
        text = cleaned.get(kind, "").lower()
        for r in rows:
            if r["kind"] == kind and r["keyword"] in text:
                total += r["surcharge_centavos"]
                break
    return total, cleaned or None


def check_promo(conn, code, subtotal):
    """Validate a promo code. Returns the promo row or raises ApiError."""
    code = (code or "").strip().upper()
    row = conn.execute("SELECT * FROM promo_codes WHERE code=?", (code,)).fetchone()
    if not row or not row["is_active"]:
        raise ApiError(400, "Invalid promo code.")
    now = now_iso()
    if row["starts_at"] and now < row["starts_at"]:
        raise ApiError(400, "This promo code is not active yet.")
    if row["expires_at"] and now > row["expires_at"]:
        raise ApiError(400, "This promo code has expired.")
    if row["max_uses"] is not None and row["used_count"] >= row["max_uses"]:
        raise ApiError(400, "This promo code has reached its usage limit.")
    if subtotal is not None and subtotal < row["min_subtotal_centavos"]:
        raise ApiError(400, f"Minimum order of ₱{peso(row['min_subtotal_centavos'])} required for this code.")
    return row


def calc_discount(subtotal, percent):
    return (subtotal * percent + 50) // 100  # integer maths, rounds half up


def create_order(body):
    if not isinstance(body, dict):
        raise ApiError(400, "Invalid request.")
    cust = body.get("customer")
    if not isinstance(cust, dict):
        raise ApiError(400, "Customer details are required.")
    name = clean(cust.get("name"), "Full name", 2, 100)
    phone = clean(cust.get("phone"), "Phone number", 7, 25)
    if not _PHONE.match(phone) or len(digits(phone)) < 7:
        raise ApiError(400, "Please enter a valid phone number.")
    address = clean(cust.get("address"), "Delivery address", 8, 500, multiline=True)
    payment = cust.get("payment")
    if payment not in PAYMENT_METHODS:
        raise ApiError(400, "Please choose a valid payment method.")

    raw_items = body.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise ApiError(400, "Your basket is empty.")
    if len(raw_items) > MAX_LINES:
        raise ApiError(400, f"Too many items (max {MAX_LINES} lines).")

    idem = body.get("idempotencyKey")
    if idem is not None and (not isinstance(idem, str) or not re.fullmatch(r"[A-Za-z0-9_\-]{8,64}", idem)):
        raise ApiError(400, "Invalid idempotency key.")

    promo_input = body.get("promoCode")
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if idem:
                existing = conn.execute("SELECT * FROM orders WHERE idempotency_key=?", (idem,)).fetchone()
                if existing:
                    result = order_json(conn, existing)
                    conn.execute("COMMIT")
                    return result, 200

            lines, subtotal = [], 0
            for n, it in enumerate(raw_items, 1):
                if not isinstance(it, dict):
                    raise ApiError(400, f"Item {n} is invalid.")
                pid = it.get("productId")
                qty = it.get("quantity")
                if not isinstance(pid, str) or isinstance(qty, bool) or not isinstance(qty, int):
                    raise ApiError(400, f"Item {n} is invalid.")
                if not 1 <= qty <= MAX_QTY:
                    raise ApiError(400, f"Quantity must be between 1 and {MAX_QTY}.")
                prod = conn.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
                if not prod:
                    raise ApiError(400, "An item in your basket no longer exists. Please refresh the page.")
                if not prod["is_available"]:
                    raise ApiError(409, f"Sorry, \"{prod['title']}\" is currently unavailable.")
                sur, opts = option_surcharge(conn, prod["category"], it.get("options"))
                line_total = (prod["price_centavos"] + sur) * qty
                subtotal += line_total
                lines.append((prod, sur, qty, opts, line_total))

            discount, promo_code = 0, None
            if promo_input:
                promo = check_promo(conn, promo_input, subtotal)
                discount = calc_discount(subtotal, promo["percent_off"])
                promo_code = promo["code"]
                cur = conn.execute(
                    "UPDATE promo_codes SET used_count = used_count + 1 "
                    "WHERE code=? AND (max_uses IS NULL OR used_count < max_uses)", (promo_code,))
                if cur.rowcount != 1:
                    raise ApiError(400, "This promo code has reached its usage limit.")

            shipping = shipping_fee(conn) if subtotal > 0 else 0
            total = max(0, subtotal + shipping - discount)

            ref = None
            for _ in range(8):
                candidate = f"MR-{datetime.now(timezone.utc):%Y%m%d}-{secrets.token_hex(3).upper()}"
                if not conn.execute("SELECT 1 FROM orders WHERE reference=?", (candidate,)).fetchone():
                    ref = candidate
                    break
            if ref is None:
                raise ApiError(500, "Could not generate an order reference. Please try again.")

            cur = conn.execute(
                """INSERT INTO orders(reference, idempotency_key, customer_name, customer_phone,
                       delivery_address, payment_method, promo_code, subtotal_centavos,
                       shipping_centavos, discount_centavos, total_centavos)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (ref, idem, name, phone, address, payment, promo_code, subtotal, shipping, discount, total))
            order_id = cur.lastrowid
            for prod, sur, qty, opts, line_total in lines:
                conn.execute(
                    """INSERT INTO order_items(order_id, product_id, product_title, unit_price_centavos,
                           surcharge_centavos, quantity, options_json, line_total_centavos)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (order_id, prod["id"], prod["title"], prod["price_centavos"], sur, qty,
                     json.dumps(opts, ensure_ascii=False) if opts else None, line_total))
            order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            result = order_json(conn, order)
            conn.execute("COMMIT")
            return result, 201
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


# ----------------------------------------------------------------------------- rate limiting
_hits = defaultdict(deque)
_hits_lock = threading.Lock()


def rate_limited(ip):
    now = time.time()
    with _hits_lock:
        q = _hits[ip]
        while q and now - q[0] > RATE_WINDOW:
            q.popleft()
        if len(q) >= RATE_LIMIT:
            return True
        q.append(now)
        return False


# ----------------------------------------------------------------------------- HTTP handler
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MatcharapServer/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    # ---- low-level
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Admin-Token")

    def _send_json(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self._cors()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "Invalid Content-Length.")
        if length > MAX_BODY:
            raise ApiError(413, "Request body too large.")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "Request body must be valid JSON.")

    def _require_admin(self):
        supplied = self.headers.get("X-Admin-Token", "")
        auth = self.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            supplied = auth[7:].strip()
        expected = get_admin_token()
        if not expected or not hmac.compare_digest(supplied.encode(), expected.encode()):
            raise ApiError(401, "Admin token required.")

    # ---- dispatch
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        self._handle()

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def do_PATCH(self):
        self._handle()

    def _handle(self):
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            if path.startswith("/api/") or path == "/api":
                if self.command in ("POST", "PATCH") and rate_limited(self.client_address[0]):
                    raise ApiError(429, "Too many requests. Please wait a moment and try again.")
                self._api(path.rstrip("/"), parse_qs(parsed.query))
            elif self.command in ("GET", "HEAD"):
                self._static(path)
            else:
                raise ApiError(405, "Method not allowed.")
        except ApiError as e:
            self._send_json(e.status, {"error": e.message})
        except sqlite3.OperationalError as e:
            self.log_message("DB error: %s", e)
            self._send_json(503, {"error": "The database is busy. Please try again."})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # never leak internals
            self.log_message("ERROR: %r", e)
            self._send_json(500, {"error": "Something went wrong on our side."})

    # ---- static files
    def _static(self, path):
        path = unquote(path)
        if path in ("", "/"):
            path = "/index.html"
        full = os.path.realpath(os.path.join(PUBLIC_DIR, path.lstrip("/")))
        root = os.path.realpath(PUBLIC_DIR)
        if os.path.commonpath([full, root]) != root or not os.path.isfile(full):
            self.send_response(404)
            body = b"Not found"
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            return
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    # ---- API routes
    def _api(self, path, query):
        m = self.command
        # ---------- public
        if path == "/api/health" and m == "GET":
            conn = connect()
            try:
                n = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
            finally:
                conn.close()
            return self._send_json(200, {"ok": True, "products": n})

        if path == "/api/config" and m == "GET":
            conn = connect()
            try:
                sur = conn.execute("SELECT kind, keyword, label, surcharge_centavos FROM option_surcharges").fetchall()
                return self._send_json(200, {
                    "currency": "PHP",
                    "shippingFee": peso(shipping_fee(conn)),
                    "paymentMethods": list(PAYMENT_METHODS),
                    "maxQuantity": MAX_QTY,
                    "optionSurcharges": [{"kind": r["kind"], "keyword": r["keyword"], "label": r["label"],
                                          "amount": peso(r["surcharge_centavos"])} for r in sur],
                })
            finally:
                conn.close()

        if path == "/api/products" and m == "GET":
            conn = connect()
            try:
                sql, args = "SELECT * FROM products WHERE is_available=1", []
                cat = (query.get("category") or [""])[0]
                if cat:
                    sql += " AND category=?"
                    args.append(cat)
                q = (query.get("q") or [""])[0].strip().lower()
                if q:
                    sql += " AND (LOWER(title) LIKE ? OR LOWER(description) LIKE ?)"
                    args += [f"%{q}%", f"%{q}%"]
                rows = conn.execute(sql + " ORDER BY sort_order, id", args).fetchall()
                return self._send_json(200, {"products": [product_json(r) for r in rows]})
            finally:
                conn.close()

        mm = re.fullmatch(r"/api/products/([A-Za-z0-9_\-]+)", path)
        if mm and m == "GET":
            conn = connect()
            try:
                r = conn.execute("SELECT * FROM products WHERE id=?", (mm.group(1),)).fetchone()
                if not r:
                    raise ApiError(404, "Product not found.")
                return self._send_json(200, product_json(r))
            finally:
                conn.close()

        if path == "/api/promo/validate" and m == "POST":
            body = self._read_json()
            code = clean(body.get("code"), "Promo code", 1, 40)
            subtotal = body.get("subtotal")
            sub_c = None
            if isinstance(subtotal, (int, float)) and not isinstance(subtotal, bool) and subtotal >= 0:
                sub_c = int(round(subtotal * 100))
            conn = connect()
            try:
                promo = check_promo(conn, code, sub_c)
            finally:
                conn.close()
            return self._send_json(200, {"valid": True, "code": promo["code"], "percentOff": promo["percent_off"]})

        if path == "/api/orders" and m == "POST":
            result, status = create_order(self._read_json())
            return self._send_json(status, result)

        mm = re.fullmatch(r"/api/orders/(MR-\d{8}-[A-F0-9]{6})", path)
        if mm and m == "GET":
            phone = digits((query.get("phone") or [""])[0])
            conn = connect()
            try:
                o = conn.execute("SELECT * FROM orders WHERE reference=?", (mm.group(1),)).fetchone()
                if not o or not phone or digits(o["customer_phone"]) != phone:
                    raise ApiError(404, "Order not found. Check the reference and phone number.")
                return self._send_json(200, order_json(conn, o))
            finally:
                conn.close()

        if path == "/api/contact" and m == "POST":
            body = self._read_json()
            name = clean(body.get("name"), "Name", 2, 100)
            email = clean_email(body.get("email"))
            subject = clean(body.get("subject"), "Subject", 2, 150)
            message = clean(body.get("message"), "Message", 5, 3000, multiline=True)
            conn = connect()
            try:
                conn.execute("INSERT INTO contact_messages(name,email,subject,message) VALUES(?,?,?,?)",
                             (name, email, subject, message))
            finally:
                conn.close()
            return self._send_json(201, {"ok": True})

        if path == "/api/newsletter" and m == "POST":
            email = clean_email(self._read_json().get("email"))
            conn = connect()
            try:
                cur = conn.execute("INSERT OR IGNORE INTO newsletter_subscribers(email) VALUES(?)", (email,))
                created = cur.rowcount == 1
            finally:
                conn.close()
            return self._send_json(201 if created else 200, {"ok": True, "alreadySubscribed": not created})

        # ---------- admin (token protected)
        if path.startswith("/api/admin"):
            self._require_admin()
            return self._admin(path, m, query)

        raise ApiError(404, "Unknown API endpoint.")

    def _admin(self, path, m, query):
        conn = connect()
        try:
            if path == "/api/admin/stats" and m == "GET":
                orders = conn.execute(
                    "SELECT COUNT(*) c, COALESCE(SUM(total_centavos),0) s FROM orders WHERE status!='cancelled'").fetchone()
                by_status = {r["status"]: r["c"] for r in conn.execute(
                    "SELECT status, COUNT(*) c FROM orders GROUP BY status")}
                top = conn.execute(
                    """SELECT oi.product_id id, oi.product_title title, SUM(oi.quantity) qty,
                              SUM(oi.line_total_centavos) revenue
                       FROM order_items oi JOIN orders o ON o.id=oi.order_id WHERE o.status!='cancelled'
                       GROUP BY oi.product_id ORDER BY qty DESC LIMIT 10""").fetchall()
                return self._send_json(200, {
                    "orders": orders["c"], "revenue": peso(orders["s"]), "byStatus": by_status,
                    "unreadMessages": conn.execute("SELECT COUNT(*) FROM contact_messages WHERE is_read=0").fetchone()[0],
                    "subscribers": conn.execute("SELECT COUNT(*) FROM newsletter_subscribers").fetchone()[0],
                    "topProducts": [{"id": r["id"], "title": r["title"], "quantity": r["qty"],
                                     "revenue": peso(r["revenue"])} for r in top]})

            if path == "/api/admin/orders" and m == "GET":
                limit = min(max(int((query.get("limit") or ["50"])[0] or 50), 1), 200)
                offset = max(int((query.get("offset") or ["0"])[0] or 0), 0)
                status = (query.get("status") or [""])[0]
                sql, args = "SELECT * FROM orders", []
                if status:
                    if status not in ORDER_STATUSES:
                        raise ApiError(400, "Unknown status.")
                    sql += " WHERE status=?"
                    args.append(status)
                rows = conn.execute(sql + " ORDER BY id DESC LIMIT ? OFFSET ?", args + [limit, offset]).fetchall()
                return self._send_json(200, {"orders": [order_json(conn, o) for o in rows]})

            mm = re.fullmatch(r"/api/admin/orders/(MR-\d{8}-[A-F0-9]{6})", path)
            if mm:
                o = conn.execute("SELECT * FROM orders WHERE reference=?", (mm.group(1),)).fetchone()
                if not o:
                    raise ApiError(404, "Order not found.")
                if m == "GET":
                    return self._send_json(200, order_json(conn, o))
                if m == "PATCH":
                    status = self._read_json().get("status")
                    if status not in ORDER_STATUSES:
                        raise ApiError(400, f"status must be one of: {', '.join(ORDER_STATUSES)}")
                    conn.execute("UPDATE orders SET status=?, updated_at=? WHERE id=?", (status, now_iso(), o["id"]))
                    o = conn.execute("SELECT * FROM orders WHERE id=?", (o["id"],)).fetchone()
                    return self._send_json(200, order_json(conn, o))

            if path == "/api/admin/messages" and m == "GET":
                rows = conn.execute("SELECT * FROM contact_messages ORDER BY id DESC LIMIT 200").fetchall()
                return self._send_json(200, {"messages": [dict(r) for r in rows]})

            mm = re.fullmatch(r"/api/admin/messages/(\d+)", path)
            if mm and m == "PATCH":
                is_read = 1 if self._read_json().get("isRead", True) else 0
                cur = conn.execute("UPDATE contact_messages SET is_read=? WHERE id=?", (is_read, int(mm.group(1))))
                if cur.rowcount != 1:
                    raise ApiError(404, "Message not found.")
                return self._send_json(200, {"ok": True})

            if path == "/api/admin/subscribers" and m == "GET":
                rows = conn.execute("SELECT email, created_at FROM newsletter_subscribers ORDER BY id DESC").fetchall()
                return self._send_json(200, {"subscribers": [dict(r) for r in rows]})

            mm = re.fullmatch(r"/api/admin/products/([A-Za-z0-9_\-]+)", path)
            if mm and m == "PATCH":
                body = self._read_json()
                sets, args = [], []
                if "price" in body:
                    p = body["price"]
                    if isinstance(p, bool) or not isinstance(p, (int, float)) or not 0 < p <= 100000:
                        raise ApiError(400, "price must be a positive number.")
                    sets.append("price_centavos=?")
                    args.append(int(round(p * 100)))
                if "available" in body:
                    sets.append("is_available=?")
                    args.append(1 if body["available"] else 0)
                for field, col, mx in (("title", "title", 150), ("description", "description", 1000),
                                       ("ingredients", "ingredients", 500), ("image", "image", 200)):
                    if field in body:
                        sets.append(f"{col}=?")
                        args.append(clean(body[field], field, 1, mx, multiline=(field == "description")))
                if not sets:
                    raise ApiError(400, "Nothing to update.")
                sets.append("updated_at=?")
                args += [now_iso(), mm.group(1)]
                cur = conn.execute(f"UPDATE products SET {', '.join(sets)} WHERE id=?", args)
                if cur.rowcount != 1:
                    raise ApiError(404, "Product not found.")
                r = conn.execute("SELECT * FROM products WHERE id=?", (mm.group(1),)).fetchone()
                return self._send_json(200, product_json(r))

            raise ApiError(404, "Unknown admin endpoint.")
        finally:
            conn.close()


# ----------------------------------------------------------------------------- main
def main():
    global DB_PATH
    ap = argparse.ArgumentParser(description="MATCHARAP server")
    ap.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    ap.add_argument("--db", default=None, help="path to SQLite file")
    ap.add_argument("--reseed", action="store_true", help="re-import products_seed.json")
    args = ap.parse_args()
    if args.db:
        DB_PATH = os.path.abspath(args.db)
    mimetypes.add_type("image/webp", ".webp")

    print("MATCHARAP server")
    print(f"  Database : {DB_PATH}")
    init_db(reseed=args.reseed)
    print(f"  Website  : http://{args.host}:{args.port}/")
    print(f"  Admin API: send header  X-Admin-Token: {get_admin_token()}")
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
