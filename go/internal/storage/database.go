package storage

import (
	"context"
	"database/sql"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	_ "github.com/jackc/pgx/v5/stdlib"
	_ "modernc.org/sqlite"
)

type Dialect string

const (
	DialectSQLite   Dialect = "sqlite"
	DialectPostgres Dialect = "postgres"
)

type Database struct {
	DB      *sql.DB
	Dialect Dialect
	DSN     string
	ftsOK   bool
}

func Open(databaseURL string) (*Database, error) {
	raw := strings.TrimSpace(databaseURL)
	if raw == "" {
		raw = "sqlite:///./omnisearch.db"
	}
	var dialect Dialect
	var driver string
	var dsn string

	switch {
	case strings.HasPrefix(raw, "sqlite"):
		dialect = DialectSQLite
		driver = "sqlite"
		// Strip sqlite:/// or sqlite+pysqlite:///
		idx := strings.Index(raw, "://")
		pathPart := raw
		if idx >= 0 {
			pathPart = raw[idx+3:]
		}
		pathPart = strings.TrimPrefix(pathPart, "/")
		if q := strings.Index(pathPart, "?"); q >= 0 {
			pathPart = pathPart[:q]
		}
		if pathPart == "" || pathPart == ":memory:" {
			dsn = ":memory:"
		} else {
			pathPart = filepath.FromSlash(pathPart)
			if err := os.MkdirAll(filepath.Dir(pathPart), 0o755); err != nil {
				return nil, fmt.Errorf("create sqlite parent dir: %w", err)
			}
			dsn = pathPart
		}
		if dsn != ":memory:" {
			dsn += "?_pragma=busy_timeout(30000)&_pragma=journal_mode(WAL)&_pragma=foreign_keys(ON)"
		} else {
			dsn += "?_pragma=busy_timeout(30000)&_pragma=foreign_keys(ON)"
		}
	case strings.HasPrefix(raw, "postgresql") || strings.HasPrefix(raw, "postgres://"):
		dialect = DialectPostgres
		driver = "pgx"
		dsn = strings.Replace(raw, "postgresql+psycopg://", "postgres://", 1)
		dsn = strings.Replace(dsn, "postgresql://", "postgres://", 1)
	default:
		return nil, fmt.Errorf("unsupported database URL scheme: %s", raw)
	}

	db, err := sql.Open(driver, dsn)
	if err != nil {
		return nil, fmt.Errorf("open database: %w", err)
	}
	if dialect == DialectSQLite {
		db.SetMaxOpenConns(1)
		db.SetMaxIdleConns(1)
	} else {
		db.SetMaxOpenConns(16)
		db.SetMaxIdleConns(8)
	}
	db.SetConnMaxLifetime(30 * time.Minute)
	if err := db.Ping(); err != nil {
		_ = db.Close()
		return nil, fmt.Errorf("ping database: %w", err)
	}
	return &Database{DB: db, Dialect: dialect, DSN: dsn}, nil
}

func (d *Database) Close() error {
	if d == nil || d.DB == nil {
		return nil
	}
	return d.DB.Close()
}

func (d *Database) ph(n int) string {
	if d.Dialect == DialectPostgres {
		return fmt.Sprintf("$%d", n)
	}
	return "?"
}

func (d *Database) HasFTS5() bool {
	return d.ftsOK
}

func (d *Database) CreateSchema(ctx context.Context) error {
	jsonType := "TEXT"
	if d.Dialect == DialectPostgres {
		jsonType = "JSONB"
	}
	stmts := []string{
		fmt.Sprintf(`CREATE TABLE IF NOT EXISTS research_tasks (
			id VARCHAR(36) PRIMARY KEY,
			question TEXT NOT NULL,
			goal TEXT,
			original_language VARCHAR(35) NOT NULL,
			status VARCHAR(20) NOT NULL,
			budget %s NOT NULL,
			current_round INTEGER NOT NULL DEFAULT 0,
			created_at TIMESTAMP NOT NULL,
			updated_at TIMESTAMP NOT NULL
		)`, jsonType),
		`CREATE INDEX IF NOT EXISTS ix_research_tasks_status ON research_tasks (status)`,
		fmt.Sprintf(`CREATE TABLE IF NOT EXISTS sub_questions (
			id VARCHAR(36) PRIMARY KEY,
			research_id VARCHAR(36) NOT NULL REFERENCES research_tasks(id),
			ordinal INTEGER NOT NULL,
			objective TEXT NOT NULL,
			evidence_requirements %s NOT NULL,
			target_languages %s NOT NULL,
			target_sources %s NOT NULL,
			completed BOOLEAN NOT NULL DEFAULT FALSE,
			unresolved_questions %s NOT NULL,
			UNIQUE (research_id, ordinal)
		)`, jsonType, jsonType, jsonType, jsonType),
		`CREATE INDEX IF NOT EXISTS ix_sub_questions_research_id ON sub_questions (research_id)`,
		`CREATE TABLE IF NOT EXISTS question_dependencies (
			sub_question_id VARCHAR(36) NOT NULL REFERENCES sub_questions(id) ON DELETE CASCADE,
			depends_on_id VARCHAR(36) NOT NULL REFERENCES sub_questions(id) ON DELETE CASCADE,
			PRIMARY KEY (sub_question_id, depends_on_id)
		)`,
		fmt.Sprintf(`CREATE TABLE IF NOT EXISTS research_events (
			id VARCHAR(36) PRIMARY KEY,
			research_id VARCHAR(36) NOT NULL REFERENCES research_tasks(id),
			event_type VARCHAR(80) NOT NULL,
			sequence INTEGER NOT NULL,
			occurred_at TIMESTAMP NOT NULL,
			payload %s NOT NULL,
			UNIQUE (research_id, sequence)
		)`, jsonType),
		`CREATE INDEX IF NOT EXISTS ix_research_events_research_id ON research_events (research_id)`,
		`CREATE INDEX IF NOT EXISTS ix_research_events_event_type ON research_events (event_type)`,
		`CREATE TABLE IF NOT EXISTS provider_attempts (
			id VARCHAR(36) PRIMARY KEY,
			occurred_at TIMESTAMP NOT NULL,
			source_id VARCHAR(80) NOT NULL,
			adapter_id VARCHAR(100) NOT NULL,
			channel VARCHAR(20) NOT NULL,
			outcome VARCHAR(20) NOT NULL,
			code VARCHAR(80),
			message TEXT,
			retryable BOOLEAN NOT NULL DEFAULT FALSE,
			latency_ms INTEGER NOT NULL DEFAULT 0,
			result_count INTEGER NOT NULL DEFAULT 0,
			query_hash VARCHAR(64) NOT NULL,
			query_language VARCHAR(35),
			process_id INTEGER NOT NULL
		)`,
		`CREATE INDEX IF NOT EXISTS ix_provider_attempts_occurred_at ON provider_attempts (occurred_at)`,
		`CREATE INDEX IF NOT EXISTS ix_provider_attempts_source_id ON provider_attempts (source_id)`,
		`CREATE INDEX IF NOT EXISTS ix_provider_attempts_outcome ON provider_attempts (outcome)`,
		`CREATE INDEX IF NOT EXISTS ix_provider_attempts_query_hash ON provider_attempts (query_hash)`,
		fmt.Sprintf(`CREATE TABLE IF NOT EXISTS query_variants (
			id VARCHAR(36) PRIMARY KEY,
			research_id VARCHAR(36) NOT NULL REFERENCES research_tasks(id),
			sub_question_id VARCHAR(36) NOT NULL REFERENCES sub_questions(id),
			language VARCHAR(35) NOT NULL,
			query TEXT NOT NULL,
			expansion_round INTEGER NOT NULL DEFAULT 1,
			canonical_terms %s NOT NULL,
			sources %s NOT NULL,
			purpose TEXT NOT NULL DEFAULT '',
			status VARCHAR(20) NOT NULL DEFAULT 'pending',
			attempts INTEGER NOT NULL DEFAULT 0,
			result_count INTEGER NOT NULL DEFAULT 0,
			failure_count INTEGER NOT NULL DEFAULT 0,
			completed_at TIMESTAMP
		)`, jsonType, jsonType),
		`CREATE INDEX IF NOT EXISTS ix_query_variants_research_id ON query_variants (research_id)`,
		`CREATE INDEX IF NOT EXISTS ix_query_variants_status ON query_variants (status)`,
		fmt.Sprintf(`CREATE TABLE IF NOT EXISTS search_results (
			id VARCHAR(36) PRIMARY KEY,
			canonical_key TEXT NOT NULL UNIQUE,
			canonical_url TEXT NOT NULL,
			source_id VARCHAR(80) NOT NULL,
			adapter_id VARCHAR(100) NOT NULL,
			channel VARCHAR(20) NOT NULL,
			result_type VARCHAR(50) NOT NULL,
			title TEXT NOT NULL,
			original_language VARCHAR(35),
			snippet TEXT,
			published_at TIMESTAMP,
			retrieved_at TIMESTAMP NOT NULL,
			authors %s NOT NULL,
			external_identifiers %s NOT NULL,
			raw_payload %s NOT NULL
		)`, jsonType, jsonType, jsonType),
		`CREATE INDEX IF NOT EXISTS ix_search_results_source_id ON search_results (source_id)`,
		`CREATE TABLE IF NOT EXISTS query_result_discoveries (
			query_id VARCHAR(36) NOT NULL REFERENCES query_variants(id),
			result_id VARCHAR(36) NOT NULL REFERENCES search_results(id),
			rank INTEGER,
			PRIMARY KEY (query_id, result_id)
		)`,
		`CREATE TABLE IF NOT EXISTS documents (
			id VARCHAR(36) PRIMARY KEY,
			canonical_url TEXT NOT NULL UNIQUE,
			created_at TIMESTAMP NOT NULL
		)`,
		fmt.Sprintf(`CREATE TABLE IF NOT EXISTS document_versions (
			id VARCHAR(36) PRIMARY KEY,
			document_id VARCHAR(36) NOT NULL REFERENCES documents(id),
			content_hash VARCHAR(64) NOT NULL,
			final_url TEXT NOT NULL,
			content_type VARCHAR(255),
			acquisition_mode VARCHAR(40) NOT NULL,
			object_uri TEXT,
			text TEXT NOT NULL,
			pages %s NOT NULL,
			metadata %s NOT NULL,
			fetched_at TIMESTAMP NOT NULL,
			UNIQUE (document_id, content_hash)
		)`, jsonType, jsonType),
		`CREATE INDEX IF NOT EXISTS ix_document_versions_document_id ON document_versions (document_id)`,
		`CREATE TABLE IF NOT EXISTS document_chunks (
			id VARCHAR(36) PRIMARY KEY,
			version_id VARCHAR(36) NOT NULL REFERENCES document_versions(id),
			ordinal INTEGER NOT NULL,
			text TEXT NOT NULL,
			start_offset INTEGER NOT NULL,
			end_offset INTEGER NOT NULL,
			UNIQUE (version_id, ordinal)
		)`,
		`CREATE INDEX IF NOT EXISTS ix_document_chunks_version_id ON document_chunks (version_id)`,
		`CREATE TABLE IF NOT EXISTS result_documents (
			research_id VARCHAR(36) NOT NULL REFERENCES research_tasks(id) ON DELETE CASCADE,
			result_id VARCHAR(36) NOT NULL REFERENCES search_results(id) ON DELETE CASCADE,
			document_id VARCHAR(36) NOT NULL REFERENCES documents(id),
			version_id VARCHAR(36) NOT NULL REFERENCES document_versions(id),
			acquired_at TIMESTAMP NOT NULL,
			PRIMARY KEY (research_id, result_id)
		)`,
		fmt.Sprintf(`CREATE TABLE IF NOT EXISTS worker_jobs (
			id VARCHAR(36) PRIMARY KEY,
			job_type VARCHAR(60) NOT NULL,
			payload %s NOT NULL,
			status VARCHAR(20) NOT NULL,
			idempotency_key VARCHAR(255) NOT NULL UNIQUE,
			lease_owner VARCHAR(120),
			lease_expires_at TIMESTAMP,
			fencing_token INTEGER NOT NULL DEFAULT 0,
			attempts INTEGER NOT NULL DEFAULT 0,
			last_error TEXT,
			created_at TIMESTAMP NOT NULL,
			updated_at TIMESTAMP NOT NULL
		)`, jsonType),
		`CREATE INDEX IF NOT EXISTS ix_worker_jobs_status ON worker_jobs (status)`,
	}
	for _, stmt := range stmts {
		if _, err := d.DB.ExecContext(ctx, stmt); err != nil {
			return fmt.Errorf("create schema stmt failed: %w\nSQL: %s", err, stmt)
		}
	}
	if d.Dialect == DialectSQLite {
		// Additive non-breaking FTS5 index for accelerated chunk search.
		_, err := d.DB.ExecContext(ctx, `CREATE VIRTUAL TABLE IF NOT EXISTS document_chunks_fts USING fts5(
			chunk_id UNINDEXED,
			version_id UNINDEXED,
			document_id UNINDEXED,
			url UNINDEXED,
			ordinal UNINDEXED,
			start_offset UNINDEXED,
			end_offset UNINDEXED,
			content,
			tokenize='unicode61'
		)`)
		if err == nil {
			// Existing Python databases may contain chunks predating the FTS table.
			tx, err := d.DB.BeginTx(ctx, nil)
			if err != nil {
				return err
			}
			defer tx.Rollback()
			// Repair earlier backfills which copied empty offset-only chunks.
			if _, err = tx.ExecContext(ctx, "DELETE FROM document_chunks_fts WHERE (content IS NULL OR content='') AND end_offset>start_offset"); err != nil {
				return err
			}
			_, err = tx.ExecContext(ctx, `INSERT INTO document_chunks_fts
                (chunk_id, version_id, document_id, url, ordinal, start_offset, end_offset, content)
                SELECT c.id, c.version_id, d.id, d.canonical_url, c.ordinal, c.start_offset, c.end_offset,
                COALESCE(NULLIF(c.text,''), substr(v.text,c.start_offset+1,c.end_offset-c.start_offset))
                FROM document_chunks c JOIN document_versions v ON v.id=c.version_id
                JOIN documents d ON d.id=v.document_id
                WHERE c.id NOT IN (SELECT chunk_id FROM document_chunks_fts WHERE chunk_id IS NOT NULL)`)
			if err != nil {
				return fmt.Errorf("backfill chunk index: %w", err)
			}
			if err := tx.Commit(); err != nil {
				return err
			}
			d.ftsOK = true
		}
	}
	return nil
}

func formatTime(t time.Time) string {
	return t.UTC().Format("2006-01-02 15:04:05.000000")
}

func parseTime(raw string) time.Time {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return time.Time{}
	}
	layouts := []string{
		time.RFC3339Nano,
		time.RFC3339,
		"2006-01-02 15:04:05.999999-07:00",
		"2006-01-02 15:04:05.999999+00:00",
		"2006-01-02 15:04:05.999999",
		"2006-01-02 15:04:05",
		"2006-01-02T15:04:05.999999",
		"2006-01-02T15:04:05",
	}
	for _, l := range layouts {
		if t, err := time.Parse(l, raw); err == nil {
			return t.UTC()
		}
	}
	return time.Time{}
}
