# MATCHARAP – website + database

## Run it
1. Copy all your product photos (e.g. `Matcha Frappe.jpg`) into the `public/` folder, next to `index.html`.
2. Run:  `python3 server.py`      (Python 3.8+, nothing to install)
3. Open  http://127.0.0.1:8000/

On first start it creates `matcharap.db` (SQLite) from `schema.sql` and loads the 100 menu items from `products_seed.json`.
The admin token is printed in the console each time the server starts.

## What is stored
| Table | Purpose |
|---|---|
| products | menu catalog (price, availability, rating …) |
| option_surcharges | Large +₱30, Oat/Almond milk +₱25 |
| promo_codes | MATCHA10 = 10% off (limits / expiry supported) |
| orders, order_items | every checkout, with price snapshots |
| contact_messages | Contact Us form |
| newsletter_subscribers | newsletter form (no duplicates) |

Money is stored as whole centavos, and the server recalculates every order total itself
(prices, add-ons, promo, shipping) – the browser's numbers are never trusted.

## Admin API (header `X-Admin-Token: <token>`)
- `GET  /api/admin/stats`
- `GET  /api/admin/orders?status=pending`
- `PATCH /api/admin/orders/<ref>`        `{"status":"preparing"}`
- `GET  /api/admin/messages`, `GET /api/admin/subscribers`
- `PATCH /api/admin/products/<id>`       `{"price":205,"available":false}`

Statuses: pending, confirmed, preparing, out_for_delivery, delivered, cancelled.

Options: `--port 5000`, `--host 0.0.0.0`, `--db path.db`, `--reseed` (re-import products_seed.json).
Env: `ADMIN_TOKEN=yourSecret`.
