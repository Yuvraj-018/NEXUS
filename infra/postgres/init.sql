CREATE TABLE repos (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    github_repo_id BIGINT UNIQUE NOT NULL,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    full_name TEXT NOT NULL UNIQUE,
    -- NULL = public repo indexed manually without a GitHub App installation
    installation_id BIGINT,
    default_branch TEXT NOT NULL DEFAULT 'main',
    indexed_at TIMESTAMPTZ,
    index_status TEXT NOT NULL DEFAULT 'pending',  -- pending, indexing, complete, failed
    chunk_count INTEGER DEFAULT 0,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE indexing_jobs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    repo_id UUID REFERENCES repos(id) ON DELETE CASCADE,
    triggered_by TEXT NOT NULL,  -- push, manual, install
    commit_sha TEXT,
    status TEXT NOT NULL DEFAULT 'queued',  -- queued, running, complete, failed
    error_message TEXT,
    started_at TIMESTAMPTZ,
    completed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX idx_indexing_jobs_repo ON indexing_jobs (repo_id, created_at DESC);
CREATE INDEX idx_indexing_jobs_status ON indexing_jobs (status, started_at);

CREATE TABLE pr_comments (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    repo_id UUID REFERENCES repos(id) ON DELETE CASCADE,
    pr_number INTEGER NOT NULL,
    github_comment_id BIGINT,
    description_text TEXT,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (repo_id, pr_number)
);

CREATE TABLE query_history (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    repo_id UUID REFERENCES repos(id) ON DELETE CASCADE,
    query TEXT NOT NULL,
    answer TEXT,
    sources JSONB,
    latency_ms INTEGER,
    created_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX idx_query_history_repo ON query_history (repo_id, created_at DESC);
