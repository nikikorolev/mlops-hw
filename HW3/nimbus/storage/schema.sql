-- Создано командой python -m nimbus.storage.schema из models.py

CREATE EXTENSION IF NOT EXISTS vector;

CREATE SCHEMA IF NOT EXISTS domain;

CREATE SEQUENCE IF NOT EXISTS domain.ticket_seq START WITH 1000;

CREATE TABLE IF NOT EXISTS domain.accounts (
	tenant_id TEXT NOT NULL, 
	name TEXT NOT NULL, 
	plan TEXT NOT NULL, 
	region TEXT NOT NULL, 
	storage_used_gib INTEGER NOT NULL, 
	storage_limit_gib INTEGER NOT NULL, 
	PRIMARY KEY (tenant_id)
);

CREATE TABLE IF NOT EXISTS domain.identities (
	user_id TEXT NOT NULL, 
	tenant_id TEXT NOT NULL, 
	role TEXT NOT NULL, 
	PRIMARY KEY (user_id)
);

CREATE TABLE IF NOT EXISTS domain.service_statuses (
	service_id TEXT NOT NULL, 
	region TEXT NOT NULL, 
	status TEXT NOT NULL, 
	incident_id TEXT, 
	description TEXT NOT NULL, 
	PRIMARY KEY (service_id, region)
);

CREATE TABLE IF NOT EXISTS domain.tickets (
	ticket_id TEXT NOT NULL, 
	user_id TEXT NOT NULL, 
	tenant_id TEXT NOT NULL, 
	service_id TEXT NOT NULL, 
	subject TEXT NOT NULL, 
	description TEXT NOT NULL, 
	priority TEXT NOT NULL, 
	status TEXT NOT NULL, 
	idempotency_key TEXT, 
	request_hash TEXT, 
	PRIMARY KEY (ticket_id), 
	UNIQUE (idempotency_key)
);

CREATE TABLE IF NOT EXISTS dialogs (
	dialog_id UUID NOT NULL, 
	user_id TEXT NOT NULL, 
	tenant_id TEXT NOT NULL, 
	label TEXT, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (dialog_id), 
	CONSTRAINT dialogs_owner_label_uniq UNIQUE (user_id, tenant_id, label)
);

CREATE INDEX IF NOT EXISTS dialogs_owner_idx ON dialogs (user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS knowledge_documents (
	document_id TEXT NOT NULL, 
	version INTEGER NOT NULL, 
	title TEXT NOT NULL, 
	source_kind TEXT NOT NULL, 
	scope TEXT NOT NULL, 
	status TEXT NOT NULL, 
	text TEXT, 
	content_hash TEXT NOT NULL, 
	active BOOLEAN DEFAULT false NOT NULL, 
	PRIMARY KEY (document_id, version)
);

CREATE TABLE IF NOT EXISTS memory_facts (
	fact_id UUID NOT NULL, 
	user_id TEXT NOT NULL, 
	tenant_id TEXT NOT NULL, 
	fact_key TEXT NOT NULL, 
	content TEXT NOT NULL, 
	version INTEGER DEFAULT 1 NOT NULL, 
	updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	deleted_at TIMESTAMP WITH TIME ZONE, 
	PRIMARY KEY (fact_id), 
	CONSTRAINT memory_facts_owner_key_uniq UNIQUE (user_id, fact_key)
);

CREATE TABLE IF NOT EXISTS agent_requests (
	request_id UUID NOT NULL, 
	dialog_id UUID NOT NULL, 
	user_id TEXT, 
	tenant_id TEXT, 
	client_key TEXT, 
	input_hash TEXT, 
	result JSONB, 
	usage JSONB DEFAULT '{}'::jsonb NOT NULL, 
	estimated_cost_usd NUMERIC(20, 12), 
	status TEXT NOT NULL, 
	started_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	finished_at TIMESTAMP WITH TIME ZONE, 
	tool_trace JSONB DEFAULT '[]'::jsonb NOT NULL, 
	config_version TEXT DEFAULT 'v1' NOT NULL, 
	error TEXT, 
	first_text_ms DOUBLE PRECISION, 
	duration_ms DOUBLE PRECISION, 
	PRIMARY KEY (request_id), 
	CONSTRAINT requests_owner_key_uniq UNIQUE (user_id, tenant_id, client_key), 
	CONSTRAINT agent_requests_status_check CHECK (status IN ('running', 'completed', 'failed', 'cancelled', 'timed_out')), 
	FOREIGN KEY(dialog_id) REFERENCES dialogs (dialog_id)
);

CREATE TABLE IF NOT EXISTS knowledge_chunks (
	document_id TEXT NOT NULL, 
	version INTEGER NOT NULL, 
	chunk_id INTEGER NOT NULL, 
	embedding_model TEXT NOT NULL, 
	start_offset INTEGER NOT NULL, 
	end_offset INTEGER NOT NULL, 
	text TEXT NOT NULL, 
	embedding VECTOR NOT NULL, 
	PRIMARY KEY (document_id, version, chunk_id, embedding_model), 
	FOREIGN KEY(document_id, version) REFERENCES knowledge_documents (document_id, version)
);

CREATE INDEX IF NOT EXISTS knowledge_chunks_model_idx ON knowledge_chunks (embedding_model);

CREATE TABLE IF NOT EXISTS memory_index (
	fact_id UUID NOT NULL, 
	version INTEGER NOT NULL, 
	embedding_model TEXT NOT NULL, 
	embedding VECTOR NOT NULL, 
	PRIMARY KEY (fact_id, version, embedding_model), 
	FOREIGN KEY(fact_id) REFERENCES memory_facts (fact_id)
);

CREATE INDEX IF NOT EXISTS memory_index_model_idx ON memory_index (embedding_model);

CREATE TABLE IF NOT EXISTS messages (
	message_id UUID NOT NULL, 
	dialog_id UUID NOT NULL, 
	request_id UUID, 
	role TEXT NOT NULL, 
	content TEXT NOT NULL, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (message_id), 
	CONSTRAINT messages_role_check CHECK (role IN ('user', 'assistant')), 
	FOREIGN KEY(dialog_id) REFERENCES dialogs (dialog_id), 
	FOREIGN KEY(request_id) REFERENCES agent_requests (request_id)
);

CREATE INDEX IF NOT EXISTS messages_dialog_idx ON messages (dialog_id, created_at);

CREATE TABLE IF NOT EXISTS proposals (
	proposal_id UUID NOT NULL, 
	dialog_id UUID NOT NULL, 
	request_id UUID, 
	user_id TEXT NOT NULL, 
	tenant_id TEXT NOT NULL, 
	ticket_data JSONB NOT NULL, 
	status TEXT DEFAULT 'pending' NOT NULL, 
	ticket_id TEXT, 
	confirmed_at TIMESTAMP WITH TIME ZONE, 
	superseded_at TIMESTAMP WITH TIME ZONE, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (proposal_id), 
	CONSTRAINT proposals_status_check CHECK (status IN ('pending', 'created')), 
	FOREIGN KEY(dialog_id) REFERENCES dialogs (dialog_id), 
	FOREIGN KEY(request_id) REFERENCES agent_requests (request_id)
);

CREATE INDEX IF NOT EXISTS proposals_owner_idx ON proposals (user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS confirmation_attempts (
	attempt_id UUID NOT NULL, 
	proposal_id UUID NOT NULL, 
	status TEXT NOT NULL, 
	ticket_id TEXT, 
	created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL, 
	PRIMARY KEY (attempt_id), 
	CONSTRAINT confirmation_attempts_status_check CHECK (status IN ('created', 'replayed', 'response_lost', 'dependency_error')), 
	FOREIGN KEY(proposal_id) REFERENCES proposals (proposal_id)
);

CREATE INDEX IF NOT EXISTS confirmation_attempts_proposal_idx ON confirmation_attempts (proposal_id, created_at);

CREATE TABLE IF NOT EXISTS confirmation_keys (
	user_id TEXT NOT NULL, 
	tenant_id TEXT NOT NULL, 
	client_key TEXT NOT NULL, 
	proposal_id UUID NOT NULL, 
	content_hash TEXT NOT NULL, 
	PRIMARY KEY (user_id, tenant_id, client_key), 
	FOREIGN KEY(proposal_id) REFERENCES proposals (proposal_id)
);
