CREATE TABLE checks (
    id TEXT PRIMARY KEY, evidence_id TEXT NOT NULL REFERENCES evidence, checked_at TEXT NOT NULL,
    snapshot TEXT NOT NULL, source_date TEXT, UNIQUE(evidence_id, checked_at)
);
CREATE TABLE experiment_pairs (
    id TEXT PRIMARY KEY, experiment_id TEXT NOT NULL REFERENCES experiments,
    question_id TEXT NOT NULL REFERENCES questions, freeze_id TEXT NOT NULL REFERENCES freezes,
    pair_json TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(experiment_id, freeze_id)
);
CREATE TABLE requests (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, fingerprint TEXT NOT NULL, received_at TEXT NOT NULL,
    question_id TEXT REFERENCES questions, result TEXT NOT NULL
);
CREATE TABLE watchlist (
    id TEXT PRIMARY KEY, origin TEXT NOT NULL, original_id TEXT NOT NULL, title TEXT NOT NULL,
    deadline TEXT NOT NULL, eligibility TEXT NOT NULL, metadata TEXT NOT NULL, created_at TEXT NOT NULL,
    UNIQUE(origin,original_id)
);
CREATE TABLE watch_checks (
    id TEXT PRIMARY KEY, watch_id TEXT NOT NULL REFERENCES watchlist,
    checked_at TEXT NOT NULL, status TEXT NOT NULL, evidence_id TEXT REFERENCES evidence, reason TEXT NOT NULL
);
CREATE TABLE model_calls (
    id TEXT PRIMARY KEY, expense_id TEXT NOT NULL UNIQUE REFERENCES expenses, question_id TEXT REFERENCES questions,
    purpose TEXT NOT NULL, model TEXT NOT NULL, request_json TEXT NOT NULL,
    response_json TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE cohorts (
    id TEXT PRIMARY KEY, cohort TEXT NOT NULL, registered_at TEXT NOT NULL, test_at TEXT NOT NULL, plan TEXT NOT NULL
);
CREATE INDEX ix_checks_time ON checks(checked_at);
CREATE INDEX ix_q_deadline ON questions(deadline);
CREATE INDEX ix_research_question ON research(question_id,finished_at);
CREATE INDEX ix_adjudication ON adjudications(question_id,created_at);
CREATE INDEX ix_expenses_time ON expenses(created_at);
CREATE INDEX ix_decisions_time ON decisions(experiment_id,created_at);
CREATE INDEX ix_alerts_time ON alerts(created_at);
