-- DocVault schema (PostgreSQL). Generated from app/models.py;
-- the app creates these tables itself with `dms init-db`. Kept here for reference.

CREATE TABLE users (
	id SERIAL NOT NULL,
	email VARCHAR(255) NOT NULL,
	full_name VARCHAR(120) NOT NULL,
	password_hash VARCHAR(255) NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	last_login_at TIMESTAMP WITH TIME ZONE,
	PRIMARY KEY (id)
);
CREATE UNIQUE INDEX ix_users_email ON users (email);

CREATE TABLE audit_logs (
	id SERIAL NOT NULL,
	user_id INTEGER NOT NULL,
	action VARCHAR(32) NOT NULL,
	document_id UUID,
	detail VARCHAR(500) NOT NULL,
	ip_address VARCHAR(45),
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);
CREATE INDEX ix_audit_logs_created_at ON audit_logs (created_at);
CREATE INDEX ix_audit_logs_user_id ON audit_logs (user_id);

CREATE TABLE folders (
	id SERIAL NOT NULL,
	user_id INTEGER NOT NULL,
	parent_id INTEGER,
	name VARCHAR(100) NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE,
	FOREIGN KEY(parent_id) REFERENCES folders (id) ON DELETE CASCADE
);
CREATE INDEX ix_folders_parent_id ON folders (parent_id);
CREATE INDEX ix_folders_user_id ON folders (user_id);

CREATE TABLE documents (
	id UUID NOT NULL,
	user_id INTEGER NOT NULL,
	folder_id INTEGER,
	filename VARCHAR(255) NOT NULL,
	extension VARCHAR(16) NOT NULL,
	content_type VARCHAR(127) NOT NULL,
	size_bytes BIGINT NOT NULL,
	sha256 VARCHAR(64) NOT NULL,
	s3_key VARCHAR(512) NOT NULL,
	description TEXT NOT NULL,
	tags VARCHAR(500) NOT NULL,
	created_at TIMESTAMP WITH TIME ZONE NOT NULL,
	updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE,
	FOREIGN KEY(folder_id) REFERENCES folders (id) ON DELETE SET NULL,
	UNIQUE (s3_key)
);
CREATE INDEX ix_documents_extension ON documents (extension);
CREATE INDEX ix_documents_folder_id ON documents (folder_id);
CREATE INDEX ix_documents_user_id ON documents (user_id);
CREATE INDEX ix_documents_user_updated ON documents (user_id, updated_at);
