-- UTC timestamps use a canonical sortable microsecond ISO representation on both engines.
-- Every table except jobs is immutable. Derived states are folded over append-only decisions.
CREATE TABLE meta (
    id TEXT PRIMARY KEY, installed_at TEXT NOT NULL, protocol TEXT NOT NULL, checksum TEXT NOT NULL
);
CREATE TABLE entities (
    id TEXT PRIMARY KEY, namespace TEXT NOT NULL, external_id TEXT NOT NULL, name TEXT NOT NULL,
    created_at TEXT NOT NULL, UNIQUE(namespace, external_id)
);
CREATE TABLE aliases (
    id TEXT PRIMARY KEY, entity_id TEXT NOT NULL REFERENCES entities, alias TEXT NOT NULL,
    normalized TEXT NOT NULL, UNIQUE(entity_id, normalized)
);
CREATE INDEX ix_alias ON aliases(normalized);
CREATE TABLE events (
    id TEXT PRIMARY KEY, entity_id TEXT NOT NULL REFERENCES entities, domain TEXT NOT NULL
        CHECK(domain IN ('tech','macro','corporate','supply','price')),
    subject_key TEXT NOT NULL, title TEXT NOT NULL, summary TEXT NOT NULL,
    topics TEXT NOT NULL, created_at TEXT NOT NULL, UNIQUE(entity_id, subject_key)
);
CREATE TABLE evidence (
    id TEXT PRIMARY KEY, url TEXT NOT NULL, source TEXT NOT NULL, title TEXT NOT NULL,
    summary TEXT NOT NULL CHECK(length(summary)>0), published_at TEXT, available_at TEXT NOT NULL,
    fetched_at TEXT NOT NULL, version INTEGER NOT NULL CHECK(version>0),
    prior_id TEXT REFERENCES evidence, digest TEXT NOT NULL, fingerprint TEXT NOT NULL,
    retention TEXT NOT NULL CHECK(retention IN ('facts','summary','full','metadata')),
    trust TEXT NOT NULL CHECK(trust IN ('official','primary','secondary','unverified','market')),
    isolation TEXT NOT NULL CHECK(isolation IN ('structured','screened','blocked','quote')),
    metadata TEXT NOT NULL, UNIQUE(url,version),
    CHECK(published_at IS NULL OR published_at<=available_at), CHECK(available_at<=fetched_at)
);
CREATE INDEX ix_evidence_clock ON evidence(fetched_at,available_at);
CREATE INDEX ix_fingerprint ON evidence(fingerprint);
CREATE TABLE citations (
    id TEXT PRIMARY KEY, evidence_id TEXT NOT NULL REFERENCES evidence, target_url TEXT NOT NULL,
    relation TEXT NOT NULL, UNIQUE(evidence_id,target_url,relation)
);
CREATE TABLE timeline (
    id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events, at TEXT NOT NULL,
    kind TEXT NOT NULL, detail TEXT NOT NULL, evidence_id TEXT REFERENCES evidence
);
CREATE INDEX ix_timeline ON timeline(event_id,at);
CREATE TABLE relationships (
    id TEXT PRIMARY KEY, upstream TEXT NOT NULL REFERENCES events, downstream TEXT NOT NULL REFERENCES events,
    kind TEXT NOT NULL CHECK(kind IN ('fact','correlation','hypothesis')),
    basis TEXT NOT NULL CHECK(length(basis)>0), invalidation TEXT NOT NULL CHECK(length(invalidation)>0),
    evidence_id TEXT NOT NULL REFERENCES evidence, created_at TEXT NOT NULL, CHECK(upstream<>downstream)
);
CREATE TABLE invalidations (
    id TEXT PRIMARY KEY, relationship_id TEXT NOT NULL UNIQUE REFERENCES relationships,
    reason TEXT NOT NULL, evidence_id TEXT NOT NULL REFERENCES evidence, created_at TEXT NOT NULL
);
CREATE TABLE questions (
    id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events,
    cohort TEXT NOT NULL CHECK(cohort IN ('autonomous','user','benchmark','replay')),
    title TEXT NOT NULL, deadline TEXT NOT NULL, rule_json TEXT NOT NULL, rule_hash TEXT NOT NULL UNIQUE,
    adapter TEXT NOT NULL, params TEXT NOT NULL, created_at TEXT NOT NULL, CHECK(created_at<deadline)
);
CREATE INDEX ix_q_event ON questions(event_id);
CREATE TABLE registrations (
    id TEXT PRIMARY KEY, question_id TEXT NOT NULL UNIQUE REFERENCES questions,
    registered_at TEXT NOT NULL, protocol TEXT NOT NULL, plan TEXT NOT NULL, fallback DOUBLE PRECISION NOT NULL
        CHECK(fallback BETWEEN 0 AND 1)
);
CREATE TABLE research (
    id TEXT PRIMARY KEY, question_id TEXT NOT NULL REFERENCES questions, started_at TEXT NOT NULL,
    cutoff TEXT NOT NULL, finished_at TEXT NOT NULL, reason TEXT NOT NULL, decision TEXT NOT NULL,
    plan TEXT NOT NULL, record TEXT NOT NULL, strict_blind INTEGER NOT NULL,
    CHECK(started_at<=cutoff AND cutoff<=finished_at)
);
CREATE TABLE readings (
    id TEXT PRIMARY KEY, research_id TEXT NOT NULL REFERENCES research,
    evidence_id TEXT NOT NULL REFERENCES evidence, consumer TEXT NOT NULL, payload TEXT NOT NULL,
    UNIQUE(research_id,evidence_id,consumer)
);
CREATE TABLE claims (
    id TEXT PRIMARY KEY, research_id TEXT NOT NULL REFERENCES research, evidence_id TEXT NOT NULL REFERENCES evidence,
    statement TEXT NOT NULL, stance TEXT NOT NULL CHECK(stance IN ('support','against','context'))
);
CREATE TABLE hypotheses (
    id TEXT PRIMARY KEY, question_id TEXT NOT NULL REFERENCES questions, research_id TEXT NOT NULL REFERENCES research,
    title TEXT NOT NULL, falsifier TEXT NOT NULL, scenario TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE hypothesis_checks (
    id TEXT PRIMARY KEY, hypothesis_id TEXT NOT NULL REFERENCES hypotheses, research_id TEXT NOT NULL REFERENCES research,
    status TEXT NOT NULL CHECK(status IN ('open','supported','refuted','uncertain')),
    reason TEXT NOT NULL, evidence_id TEXT NOT NULL REFERENCES evidence, created_at TEXT NOT NULL
);
CREATE TABLE freezes (
    id TEXT PRIMARY KEY, question_id TEXT NOT NULL REFERENCES questions,
    research_id TEXT NOT NULL UNIQUE REFERENCES research, frozen_at TEXT NOT NULL,
    manifest TEXT NOT NULL, digest TEXT NOT NULL, idempotency TEXT NOT NULL UNIQUE
);
CREATE TABLE quotes (
    id TEXT PRIMARY KEY, freeze_id TEXT NOT NULL UNIQUE REFERENCES freezes, provider TEXT NOT NULL,
    contract TEXT NOT NULL, bid DOUBLE PRECISION NOT NULL, ask DOUBLE PRECISION NOT NULL,
    observed_at TEXT NOT NULL, fetched_at TEXT NOT NULL, evidence_id TEXT NOT NULL REFERENCES evidence,
    CHECK(bid>0 AND bid<=ask AND ask<1)
);
CREATE TABLE forecasts (
    id TEXT PRIMARY KEY, freeze_id TEXT NOT NULL REFERENCES freezes, question_id TEXT NOT NULL REFERENCES questions,
    arm TEXT NOT NULL, probability DOUBLE PRECISION NOT NULL CHECK(probability BETWEEN 0 AND 1),
    method TEXT NOT NULL, parameters TEXT NOT NULL, created_at TEXT NOT NULL, cutoff TEXT NOT NULL,
    rationale TEXT NOT NULL, strict_blind INTEGER NOT NULL CHECK(strict_blind IN (0,1)),
    cost_micro BIGINT NOT NULL CHECK(cost_micro>=0), UNIQUE(freeze_id,arm), CHECK(cutoff<=created_at)
);
CREATE INDEX ix_forecast ON forecasts(question_id,arm,created_at);
CREATE TABLE updates (
    id TEXT PRIMARY KEY, forecast_id TEXT NOT NULL UNIQUE REFERENCES forecasts,
    previous_id TEXT REFERENCES forecasts, old_probability DOUBLE PRECISION, new_probability DOUBLE PRECISION NOT NULL,
    reason TEXT NOT NULL, evidence_ids TEXT NOT NULL, changes TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE adjudications (
    id TEXT PRIMARY KEY, question_id TEXT NOT NULL REFERENCES questions,
    rule_hash TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('pending','review','verified','void')),
    reason TEXT NOT NULL, evidence_ids TEXT NOT NULL, observations TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE resolutions (
    id TEXT PRIMARY KEY, question_id TEXT NOT NULL UNIQUE REFERENCES questions,
    adjudication_id TEXT NOT NULL UNIQUE REFERENCES adjudications, outcome INTEGER CHECK(outcome IN (0,1)),
    status TEXT NOT NULL, observed_at TEXT NOT NULL, verified_at TEXT NOT NULL,
    CHECK((status='verified' AND outcome IS NOT NULL) OR (status='void' AND outcome IS NULL))
);
CREATE TABLE exclusions (
    id TEXT PRIMARY KEY, resolution_id TEXT NOT NULL UNIQUE REFERENCES resolutions,
    reason TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE scores (
    id TEXT PRIMARY KEY, forecast_id TEXT NOT NULL UNIQUE REFERENCES forecasts,
    resolution_id TEXT NOT NULL REFERENCES resolutions, brier DOUBLE PRECISION NOT NULL,
    log_loss DOUBLE PRECISION NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE attributions (
    id TEXT PRIMARY KEY, question_id TEXT NOT NULL REFERENCES questions,
    cause TEXT NOT NULL, detail TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE experiments (
    id TEXT PRIMARY KEY, hypothesis TEXT NOT NULL, strategy TEXT NOT NULL, plan TEXT NOT NULL,
    registered_at TEXT NOT NULL
);
CREATE TABLE decisions (
    id TEXT PRIMARY KEY, experiment_id TEXT NOT NULL REFERENCES experiments, status TEXT NOT NULL,
    reason TEXT NOT NULL, stats TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE lessons (
    id TEXT PRIMARY KEY, experiment_id TEXT NOT NULL REFERENCES experiments,
    decision_id TEXT NOT NULL UNIQUE REFERENCES decisions, title TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE alerts (
    id TEXT PRIMARY KEY, level TEXT NOT NULL, title TEXT NOT NULL, detail TEXT NOT NULL,
    question_id TEXT REFERENCES questions, created_at TEXT NOT NULL
);
CREATE TABLE expenses (
    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, purpose TEXT NOT NULL, model TEXT NOT NULL,
    question_id TEXT REFERENCES questions, reserved_micro BIGINT NOT NULL CHECK(reserved_micro>0)
);
CREATE TABLE receipts (
    id TEXT PRIMARY KEY, expense_id TEXT NOT NULL UNIQUE REFERENCES expenses,
    created_at TEXT NOT NULL, cost_micro BIGINT NOT NULL CHECK(cost_micro>=0),
    status TEXT NOT NULL, usage_json TEXT NOT NULL
);
CREATE TABLE jobs (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('queued','running','retry','done','failed','skipped')),
    priority INTEGER NOT NULL, attempts INTEGER NOT NULL, max_attempts INTEGER NOT NULL,
    due_at TEXT NOT NULL, lease TEXT, lease_until TEXT, error TEXT, result TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX ix_jobs_due ON jobs(status, due_at, priority);
CREATE TABLE job_log (
    id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs, status TEXT NOT NULL, detail TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE TABLE discoveries (
    id TEXT PRIMARY KEY, event_id TEXT REFERENCES events, created_at TEXT NOT NULL, topic TEXT NOT NULL,
    decision TEXT NOT NULL, rationale TEXT NOT NULL, candidates TEXT NOT NULL
);
CREATE TABLE signals (
    id TEXT PRIMARY KEY, question_id TEXT NOT NULL REFERENCES questions,
    reason TEXT NOT NULL, created_at TEXT NOT NULL, evidence_id TEXT REFERENCES evidence
);
CREATE TABLE artifacts (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, detail TEXT NOT NULL, created_at TEXT NOT NULL
);
