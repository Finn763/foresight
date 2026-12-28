CREATE TABLE local_calls (
    id TEXT PRIMARY KEY, question_id TEXT REFERENCES questions, purpose TEXT NOT NULL,
    model TEXT NOT NULL, request_json TEXT NOT NULL, response_json TEXT NOT NULL,
    usage_json TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE signal_receipts (
    id TEXT PRIMARY KEY, signal_id TEXT NOT NULL UNIQUE REFERENCES signals,
    research_id TEXT NOT NULL REFERENCES research, created_at TEXT NOT NULL
);
CREATE TABLE market_checks (
    id TEXT PRIMARY KEY, question_id TEXT NOT NULL REFERENCES questions,
    evidence_id TEXT NOT NULL REFERENCES evidence, observed_at TEXT NOT NULL,
    price DOUBLE PRECISION NOT NULL CHECK(price BETWEEN 0 AND 1), created_at TEXT NOT NULL
);
