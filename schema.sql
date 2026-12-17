CREATE TABLE outlets (
    code TEXT PRIMARY KEY, name TEXT NOT NULL, upi_mid TEXT UNIQUE, card_mid TEXT UNIQUE
);
CREATE TABLE locations (
    code TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE
);
CREATE TABLE restaurants (
    aggregator TEXT NOT NULL, restaurant_id TEXT NOT NULL,
    outlet_code TEXT NOT NULL REFERENCES outlets(code),
    PRIMARY KEY (aggregator, restaurant_id), UNIQUE (aggregator, outlet_code)
);
CREATE TABLE vendors (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL
);
CREATE TABLE sales (
    sale_date TEXT NOT NULL, outlet_code TEXT NOT NULL REFERENCES outlets(code),
    channel TEXT NOT NULL, net_sales_paise INTEGER NOT NULL, orders INTEGER NOT NULL,
    gross_paise INTEGER NOT NULL, discounts_paise INTEGER NOT NULL, loyalty_paise INTEGER NOT NULL,
    gst_paise INTEGER NOT NULL, billed_paise INTEGER NOT NULL, cash_paise INTEGER NOT NULL,
    upi_paise INTEGER NOT NULL, card_paise INTEGER NOT NULL, aggregator_or_credit_paise INTEGER NOT NULL,
    source_row INTEGER NOT NULL UNIQUE,
    PRIMARY KEY (sale_date, outlet_code, channel)
);
CREATE TABLE payouts (
    settlement_id TEXT PRIMARY KEY, aggregator TEXT NOT NULL,
    restaurant_id TEXT NOT NULL, period_start TEXT NOT NULL, period_end TEXT NOT NULL,
    payout_date TEXT NOT NULL, order_value_paise INTEGER NOT NULL,
    deductions_paise INTEGER NOT NULL, expected_paise INTEGER NOT NULL, received_paise INTEGER,
    commission_paise INTEGER NOT NULL, commission_gst_paise INTEGER NOT NULL,
    penalties_paise INTEGER NOT NULL, ads_paise INTEGER NOT NULL, tds_paise INTEGER NOT NULL,
    utr TEXT, status TEXT NOT NULL, source_row INTEGER NOT NULL UNIQUE,
    FOREIGN KEY (aggregator, restaurant_id) REFERENCES restaurants(aggregator, restaurant_id),
    CHECK (period_start <= period_end)
);
CREATE TABLE invoices (
    vendor_id TEXT NOT NULL REFERENCES vendors(id), invoice_no TEXT NOT NULL,
    invoice_date TEXT NOT NULL, due_date TEXT NOT NULL, outstanding_paise INTEGER NOT NULL,
    paid_paise INTEGER NOT NULL, total_paise INTEGER NOT NULL, taxable_paise INTEGER NOT NULL,
    gst_paise INTEGER NOT NULL, location_code TEXT NOT NULL REFERENCES locations(code),
    category TEXT NOT NULL, payment_ref TEXT, source_row INTEGER NOT NULL UNIQUE,
    PRIMARY KEY (vendor_id, invoice_no)
);
CREATE TABLE catering (
    invoice_no TEXT PRIMARY KEY, invoice_date TEXT NOT NULL, event_date TEXT NOT NULL,
    due_date TEXT NOT NULL, received_date TEXT, client TEXT NOT NULL,
    outlet_code TEXT NOT NULL REFERENCES outlets(code), net_paise INTEGER NOT NULL,
    gst_paise INTEGER NOT NULL, total_paise INTEGER NOT NULL,
    received_paise INTEGER NOT NULL, outstanding_paise INTEGER NOT NULL,
    source_row INTEGER NOT NULL UNIQUE
);
CREATE TABLE petty_cash (
    source_row INTEGER PRIMARY KEY, expense_date TEXT NOT NULL,
    outlet_code TEXT NOT NULL REFERENCES outlets(code), item TEXT NOT NULL,
    amount_paise INTEGER NOT NULL, bill_available TEXT
);
CREATE TABLE variances (
    source_row INTEGER PRIMARY KEY, variance_date TEXT NOT NULL,
    outlet_code TEXT NOT NULL REFERENCES outlets(code), pos_cash_paise INTEGER NOT NULL,
    pos_upi_paise INTEGER NOT NULL, counted_cash_paise INTEGER NOT NULL, app_upi_paise INTEGER NOT NULL,
    cash_change_paise INTEGER NOT NULL, upi_change_paise INTEGER NOT NULL,
    net_change_paise INTEGER NOT NULL, remarks TEXT
);
CREATE TABLE bank_accounts (
    name TEXT PRIMARY KEY, bank TEXT NOT NULL, purpose TEXT NOT NULL, opening_paise INTEGER NOT NULL
);
CREATE TABLE bank (
    source_row INTEGER PRIMARY KEY, txn_date TEXT NOT NULL, value_date TEXT NOT NULL,
    reference TEXT, narration TEXT NOT NULL, category TEXT NOT NULL,
    outlet_code TEXT REFERENCES outlets(code), debit_paise INTEGER NOT NULL,
    credit_paise INTEGER NOT NULL, balance_paise INTEGER NOT NULL
);
CREATE TABLE snapshot (
    as_of TEXT NOT NULL, first_sale_date TEXT NOT NULL, last_sale_date TEXT NOT NULL
);
CREATE TABLE data_quality_log (
    source_sheet TEXT NOT NULL, source_row INTEGER NOT NULL, entity TEXT NOT NULL,
    issue_type TEXT NOT NULL, detail TEXT NOT NULL,
    PRIMARY KEY (source_sheet, source_row, issue_type)
);
CREATE INDEX payouts_by_date ON payouts(aggregator, payout_date);
CREATE INDEX bank_by_date ON bank(txn_date, source_row);
