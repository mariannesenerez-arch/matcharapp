-- MATCHARAP database schema (SQLite)
-- All money is stored as INTEGER centavos (₱195.00 = 19500) so totals never suffer float rounding errors.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS products (
    id              TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    category        TEXT NOT NULL,
    price_centavos  INTEGER NOT NULL CHECK (price_centavos > 0),
    rating          REAL NOT NULL DEFAULT 0 CHECK (rating >= 0 AND rating <= 5),
    reviews_count   INTEGER NOT NULL DEFAULT 0 CHECK (reviews_count >= 0),
    image           TEXT NOT NULL DEFAULT '',
    description     TEXT NOT NULL DEFAULT '',
    ingredients     TEXT NOT NULL DEFAULT '',
    is_available    INTEGER NOT NULL DEFAULT 1 CHECK (is_available IN (0, 1)),
    sort_order      INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_products_category ON products(category);

-- Paid add-ons for drinks (Large size, Oat/Almond milk). 'keyword' is matched against the option text.
CREATE TABLE IF NOT EXISTS option_surcharges (
    kind                TEXT NOT NULL CHECK (kind IN ('size', 'milk')),
    keyword             TEXT NOT NULL,
    label               TEXT NOT NULL,
    surcharge_centavos  INTEGER NOT NULL CHECK (surcharge_centavos >= 0),
    PRIMARY KEY (kind, keyword)
);

CREATE TABLE IF NOT EXISTS promo_codes (
    code              TEXT PRIMARY KEY,                      -- stored upper-case
    percent_off       INTEGER NOT NULL CHECK (percent_off BETWEEN 1 AND 100),
    is_active         INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    min_subtotal_centavos INTEGER NOT NULL DEFAULT 0,
    max_uses          INTEGER,                               -- NULL = unlimited
    used_count        INTEGER NOT NULL DEFAULT 0,
    starts_at         TEXT,                                  -- ISO UTC, NULL = no start limit
    expires_at        TEXT                                   -- ISO UTC, NULL = never
);

CREATE TABLE IF NOT EXISTS orders (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    reference           TEXT NOT NULL UNIQUE,                -- e.g. MR-20261211-A1B2C3
    idempotency_key     TEXT UNIQUE,                         -- prevents double-submitted orders
    customer_name       TEXT NOT NULL,
    customer_phone      TEXT NOT NULL,
    delivery_address    TEXT NOT NULL,
    payment_method      TEXT NOT NULL,
    promo_code          TEXT REFERENCES promo_codes(code),
    subtotal_centavos   INTEGER NOT NULL CHECK (subtotal_centavos >= 0),
    shipping_centavos   INTEGER NOT NULL CHECK (shipping_centavos >= 0),
    discount_centavos   INTEGER NOT NULL CHECK (discount_centavos >= 0),
    total_centavos      INTEGER NOT NULL CHECK (total_centavos >= 0),
    status              TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending','confirmed','preparing','out_for_delivery','delivered','cancelled')),
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_orders_created ON orders(created_at);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);

CREATE TABLE IF NOT EXISTS order_items (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id                INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    product_id              TEXT NOT NULL REFERENCES products(id),
    product_title           TEXT NOT NULL,                   -- snapshot at time of purchase
    unit_price_centavos     INTEGER NOT NULL,                -- base price snapshot
    surcharge_centavos      INTEGER NOT NULL DEFAULT 0,      -- per-unit add-ons snapshot
    quantity                INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 50),
    options_json            TEXT,                            -- {"size":..., "sweetness":..., "milk":...}
    line_total_centavos     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_order_items_order ON order_items(order_id);

CREATE TABLE IF NOT EXISTS contact_messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    email       TEXT NOT NULL,
    subject     TEXT NOT NULL,
    message     TEXT NOT NULL,
    is_read     INTEGER NOT NULL DEFAULT 0 CHECK (is_read IN (0, 1)),
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS newsletter_subscribers (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    email       TEXT NOT NULL UNIQUE COLLATE NOCASE,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

INSERT OR IGNORE INTO settings(key, value) VALUES ('shipping_fee_centavos', '6000');
INSERT OR IGNORE INTO option_surcharges(kind, keyword, label, surcharge_centavos) VALUES
    ('size', 'large',  'Large (16oz)', 3000),
    ('milk', 'oat',    'Oat Milk',     2500),
    ('milk', 'almond', 'Almond Milk',  2500);
INSERT OR IGNORE INTO promo_codes(code, percent_off) VALUES ('MATCHA10', 10);
