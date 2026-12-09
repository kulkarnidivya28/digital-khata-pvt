-- Optional: run once in Supabase Dashboard > SQL Editor. The app also creates these tables itself on first start.
-- Row Level Security is ON with no policies, so the public/publishable API key cannot read or write any of this data.
CREATE TABLE IF NOT EXISTS shopkeepers(id BIGSERIAL PRIMARY KEY, shop_name TEXT NOT NULL, owner_name TEXT NOT NULL,
 email TEXT NOT NULL UNIQUE, mobile TEXT NOT NULL, password_hash TEXT NOT NULL, address TEXT DEFAULT '', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS shop_settings(shopkeeper_id BIGINT PRIMARY KEY REFERENCES shopkeepers(id),
 shop_mobile TEXT DEFAULT '', default_due_days INTEGER NOT NULL DEFAULT 7, cooldown_hours INTEGER NOT NULL DEFAULT 24);
CREATE TABLE IF NOT EXISTS customers(id BIGSERIAL PRIMARY KEY, shopkeeper_id BIGINT NOT NULL REFERENCES shopkeepers(id),
 code TEXT NOT NULL, name TEXT NOT NULL, mobile TEXT NOT NULL, address TEXT DEFAULT '',
 opening_balance BIGINT NOT NULL DEFAULT 0 CHECK(opening_balance>=0), opening_due TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'Active' CHECK(status IN ('Active','Inactive')), created_at TEXT NOT NULL,
 UNIQUE(shopkeeper_id, code));
CREATE TABLE IF NOT EXISTS transactions(id BIGSERIAL PRIMARY KEY, shopkeeper_id BIGINT NOT NULL REFERENCES shopkeepers(id),
 customer_id BIGINT NOT NULL REFERENCES customers(id),
 type TEXT NOT NULL CHECK(type IN ('CREDIT','PAYMENT','ADJUSTMENT','REVERSAL')),
 effect INTEGER NOT NULL CHECK(effect IN (1,-1)), amount BIGINT NOT NULL CHECK(amount>0),
 txn_date TEXT NOT NULL, due_date TEXT, payment_mode TEXT, description TEXT DEFAULT '', notes TEXT DEFAULT '',
 reverses_id BIGINT REFERENCES transactions(id), created_at TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_reversal ON transactions(reverses_id) WHERE reverses_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS tx_cust ON transactions(shopkeeper_id, customer_id, txn_date);
CREATE TABLE IF NOT EXISTS reminders(id BIGSERIAL PRIMARY KEY, shopkeeper_id BIGINT NOT NULL REFERENCES shopkeepers(id),
 customer_id BIGINT NOT NULL REFERENCES customers(id), type TEXT NOT NULL CHECK(type IN ('WhatsApp','SMS')),
 message TEXT NOT NULL, amount BIGINT NOT NULL, reminder_date TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'Prepared' CHECK(status IN ('Prepared','Sent','Failed')));
CREATE TABLE IF NOT EXISTS audit_logs(id BIGSERIAL PRIMARY KEY, shopkeeper_id BIGINT, action TEXT NOT NULL,
 detail TEXT DEFAULT '', created_at TEXT NOT NULL);
ALTER TABLE shopkeepers ENABLE ROW LEVEL SECURITY;
ALTER TABLE shop_settings ENABLE ROW LEVEL SECURITY;
ALTER TABLE customers ENABLE ROW LEVEL SECURITY;
ALTER TABLE transactions ENABLE ROW LEVEL SECURITY;
ALTER TABLE reminders ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit_logs ENABLE ROW LEVEL SECURITY;
