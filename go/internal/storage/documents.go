package storage

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/google/uuid"

	"omnisearch/internal/domain"
	"omnisearch/internal/rustcore"
)

var docTokenRe = regexp.MustCompile(`[\p{L}\p{N}_\-]{2,}`)

type DocumentRepository struct {
	db          *Database
	objectStore ObjectStore
	rust        *rustcore.Client
	chunkSize   int
	overlap     int
}

func NewDocumentRepository(db *Database, store ObjectStore, rust *rustcore.Client) *DocumentRepository {
	return &DocumentRepository{
		db:          db,
		objectStore: store,
		rust:        rust,
		chunkSize:   4000,
		overlap:     400,
	}
}

func (r *DocumentRepository) Store(ctx context.Context, doc domain.AcquiredDocument, researchID, resultID string) (domain.StoredDocument, error) {
	if (researchID == "") != (resultID == "") {
		return domain.StoredDocument{}, errors.New("research_id and result_id must be provided together")
	}
	sum := sha256.Sum256([]byte(doc.Text))
	contentHash := hex.EncodeToString(sum[:])
	canonicalURL := doc.FinalURL
	nowStr := formatTime(time.Now().UTC())

	var docID string
	err := r.db.DB.QueryRowContext(ctx,
		fmt.Sprintf("SELECT id FROM documents WHERE canonical_url = %s", r.db.ph(1)),
		canonicalURL,
	).Scan(&docID)
	if errors.Is(err, sql.ErrNoRows) {
		docID = uuid.NewString()
		_, err = r.db.DB.ExecContext(ctx,
			fmt.Sprintf("INSERT INTO documents (id, canonical_url, created_at) VALUES (%s, %s, %s)", r.db.ph(1), r.db.ph(2), r.db.ph(3)),
			docID, canonicalURL, nowStr,
		)
		if err != nil {
			// Handle rare concurrent insert.
			_ = r.db.DB.QueryRowContext(ctx,
				fmt.Sprintf("SELECT id FROM documents WHERE canonical_url = %s", r.db.ph(1)),
				canonicalURL,
			).Scan(&docID)
		}
	} else if err != nil {
		return domain.StoredDocument{}, err
	}

	var existingVerID string
	var existingObjURI sql.NullString
	err = r.db.DB.QueryRowContext(ctx,
		fmt.Sprintf("SELECT id, object_uri FROM document_versions WHERE document_id = %s AND content_hash = %s", r.db.ph(1), r.db.ph(2)),
		docID, contentHash,
	).Scan(&existingVerID, &existingObjURI)
	if err == nil {
		var chunkCount int
		_ = r.db.DB.QueryRowContext(ctx,
			fmt.Sprintf("SELECT COUNT(*) FROM document_chunks WHERE version_id = %s", r.db.ph(1)),
			existingVerID,
		).Scan(&chunkCount)
		if err := r.linkResult(ctx, researchID, resultID, docID, existingVerID, nowStr); err != nil {
			return domain.StoredDocument{}, err
		}
		var uri *string
		if existingObjURI.Valid && existingObjURI.String != "" {
			s := existingObjURI.String
			uri = &s
		}
		return domain.StoredDocument{
			DocumentID:    docID,
			VersionID:     existingVerID,
			ContentHash:   contentHash,
			Chunks:        chunkCount,
			ReusedVersion: true,
			ObjectURI:     uri,
		}, nil
	} else if !errors.Is(err, sql.ErrNoRows) {
		return domain.StoredDocument{}, err
	}

	versionID := uuid.NewString()
	pages := doc.Pages
	if pages == nil {
		pages = []string{}
	}
	meta := doc.Metadata
	if meta == nil {
		meta = map[string]any{}
	}
	pagesJSON, _ := json.Marshal(pages)
	metaJSON, _ := json.Marshal(meta)

	var objectURI *string
	var createdLocalPath string
	if r.objectStore != nil {
		key := fmt.Sprintf("documents/%s/%s.md", docID, contentHash)
		if root := r.objectStore.Root(); root != "" {
			cand := filepath.Join(root, filepath.FromSlash(key))
			if _, serr := os.Stat(cand); os.IsNotExist(serr) {
				createdLocalPath = cand
			}
		}
		uri, err := r.objectStore.PutText(ctx, key, doc.Text, "text/markdown; charset=utf-8")
		if err != nil {
			return domain.StoredDocument{}, err
		}
		objectURI = &uri
	}

	var chunks []rustcore.Chunk
	if r.rust != nil {
		if rc, rerr := r.rust.ChunkText(ctx, doc.Text, r.chunkSize, r.overlap); rerr == nil {
			chunks = rc
		}
	}
	if chunks == nil {
		chunks = chunkTextUnicode(doc.Text, r.chunkSize, r.overlap)
	}

	tx, err := r.db.DB.BeginTx(ctx, nil)
	if err != nil {
		cleanupFile(createdLocalPath)
		return domain.StoredDocument{}, err
	}
	defer func() {
		if tx != nil {
			_ = tx.Rollback()
			cleanupFile(createdLocalPath)
		}
	}()

	var ctVal any
	if doc.ContentType != nil {
		ctVal = *doc.ContentType
	}
	var objVal any
	if objectURI != nil {
		objVal = *objectURI
	}
	_, err = tx.ExecContext(ctx,
		fmt.Sprintf(`INSERT INTO document_versions
			(id, document_id, content_hash, final_url, content_type, acquisition_mode, object_uri, text, pages, metadata, fetched_at)
			VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)`,
			r.db.ph(1), r.db.ph(2), r.db.ph(3), r.db.ph(4), r.db.ph(5), r.db.ph(6), r.db.ph(7), r.db.ph(8), r.db.ph(9), r.db.ph(10), r.db.ph(11)),
		versionID, docID, contentHash, canonicalURL, ctVal, doc.AcquisitionMode, objVal, doc.Text, string(pagesJSON), string(metaJSON), nowStr,
	)
	if err != nil {
		return domain.StoredDocument{}, err
	}
	for _, ch := range chunks {
		chunkID := uuid.NewString()
		if _, err := tx.ExecContext(ctx,
			fmt.Sprintf(`INSERT INTO document_chunks (id, version_id, ordinal, text, start_offset, end_offset)
				VALUES (%s,%s,%s,%s,%s,%s)`,
				r.db.ph(1), r.db.ph(2), r.db.ph(3), r.db.ph(4), r.db.ph(5), r.db.ph(6)),
			chunkID, versionID, ch.Ordinal, "", ch.StartOffset, ch.EndOffset,
		); err != nil {
			return domain.StoredDocument{}, err
		}
		if r.db.HasFTS5() {
			if _, err := tx.ExecContext(ctx,
				`INSERT INTO document_chunks_fts (chunk_id, version_id, document_id, url, ordinal, start_offset, end_offset, content)
				 VALUES (?,?,?,?,?,?,?,?)`,
				chunkID, versionID, docID, canonicalURL, ch.Ordinal, ch.StartOffset, ch.EndOffset, ch.Text,
			); err != nil {
				return domain.StoredDocument{}, err
			}
		}
	}
	if researchID != "" && resultID != "" {
		if err := r.linkResultTx(ctx, tx, researchID, resultID, docID, versionID, nowStr); err != nil {
			return domain.StoredDocument{}, err
		}
	}
	if err := r.db.commitResearchWrite(ctx, tx); err != nil {
		return domain.StoredDocument{}, err
	}
	tx = nil
	return domain.StoredDocument{
		DocumentID:    docID,
		VersionID:     versionID,
		ContentHash:   contentHash,
		Chunks:        len(chunks),
		ReusedVersion: false,
		ObjectURI:     objectURI,
	}, nil
}

func cleanupFile(path string) {
	if path != "" {
		_ = os.Remove(path)
	}
}

func (r *DocumentRepository) linkResult(ctx context.Context, researchID, resultID, docID, verID, nowStr string) error {
	if researchID == "" || resultID == "" {
		return nil
	}
	tx, err := r.db.DB.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if err := r.linkResultTx(ctx, tx, researchID, resultID, docID, verID, nowStr); err != nil {
		return err
	}
	return r.db.commitResearchWrite(ctx, tx)
}

func (r *DocumentRepository) linkResultTx(ctx context.Context, tx *sql.Tx, researchID, resultID, docID, verID, nowStr string) error {
	var exists int
	guard := fmt.Sprintf("SELECT 1 FROM research_tasks WHERE id=%s AND status<>'cancelled'", r.db.ph(1))
	if r.db.Dialect == DialectPostgres {
		guard += " FOR UPDATE"
	}
	if err := tx.QueryRowContext(ctx, guard, researchID).Scan(&exists); err != nil {
		return err
	}
	err := tx.QueryRowContext(ctx,
		fmt.Sprintf("SELECT 1 FROM result_documents WHERE research_id = %s AND result_id = %s", r.db.ph(1), r.db.ph(2)),
		researchID, resultID,
	).Scan(&exists)
	if errors.Is(err, sql.ErrNoRows) {
		_, err = tx.ExecContext(ctx,
			fmt.Sprintf("INSERT INTO result_documents (research_id, result_id, document_id, version_id, acquired_at) VALUES (%s,%s,%s,%s,%s)",
				r.db.ph(1), r.db.ph(2), r.db.ph(3), r.db.ph(4), r.db.ph(5)),
			researchID, resultID, docID, verID, nowStr,
		)
		return err
	}
	if err != nil {
		return err
	}
	_, err = tx.ExecContext(ctx,
		fmt.Sprintf("UPDATE result_documents SET document_id = %s, version_id = %s, acquired_at = %s WHERE research_id = %s AND result_id = %s",
			r.db.ph(1), r.db.ph(2), r.db.ph(3), r.db.ph(4), r.db.ph(5)),
		docID, verID, nowStr, researchID, resultID,
	)
	return err
}

func chunkTextUnicode(text string, chunkSize, overlap int) []rustcore.Chunk {
	if text == "" {
		return []rustcore.Chunk{}
	}
	runes := []rune(text)
	step := chunkSize - overlap
	if step < 1 {
		step = 1
	}
	out := make([]rustcore.Chunk, 0, len(runes)/step+1)
	ordinal := 0
	for start := 0; start < len(runes); start += step {
		end := start + chunkSize
		if end > len(runes) {
			end = len(runes)
		}
		out = append(out, rustcore.Chunk{
			Ordinal:     ordinal,
			StartOffset: start,
			EndOffset:   end,
			Text:        string(runes[start:end]),
		})
		ordinal++
	}
	return out
}

func sliceRunes(text string, start, end int) string {
	runes := []rune(text)
	if start < 0 {
		start = 0
	}
	if start >= len(runes) {
		return ""
	}
	if end > len(runes) {
		end = len(runes)
	}
	if end < start {
		return ""
	}
	return string(runes[start:end])
}

func (r *DocumentRepository) Get(ctx context.Context, documentID string) (map[string]any, error) {
	var canonicalURL string
	err := r.db.DB.QueryRowContext(ctx,
		fmt.Sprintf("SELECT canonical_url FROM documents WHERE id = %s", r.db.ph(1)),
		documentID,
	).Scan(&canonicalURL)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, fmt.Errorf("document not found: %s", documentID)
	}
	if err != nil {
		return nil, err
	}

	var verID, contentHash, acqMode, text, pagesRaw, metaRaw, fetchedAt string
	var contentType, objectURI sql.NullString
	err = r.db.DB.QueryRowContext(ctx,
		fmt.Sprintf(`SELECT id, content_hash, content_type, acquisition_mode, object_uri, text, pages, metadata, fetched_at
			FROM document_versions WHERE document_id = %s ORDER BY fetched_at DESC LIMIT 1`, r.db.ph(1)),
		documentID,
	).Scan(&verID, &contentHash, &contentType, &acqMode, &objectURI, &text, &pagesRaw, &metaRaw, &fetchedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, fmt.Errorf("document has no versions: %s", documentID)
	}
	if err != nil {
		return nil, err
	}
	var pages []string
	_ = json.Unmarshal([]byte(pagesRaw), &pages)
	if pages == nil {
		pages = []string{}
	}
	var meta map[string]any
	_ = json.Unmarshal([]byte(metaRaw), &meta)
	if meta == nil {
		meta = map[string]any{}
	}

	rows, err := r.db.DB.QueryContext(ctx,
		fmt.Sprintf("SELECT ordinal, text, start_offset, end_offset FROM document_chunks WHERE version_id = %s ORDER BY ordinal", r.db.ph(1)),
		verID,
	)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	chunks := []map[string]any{}
	for rows.Next() {
		var ord, start, end int
		var storedText string
		if err := rows.Scan(&ord, &storedText, &start, &end); err != nil {
			return nil, err
		}
		chunkText := storedText
		if text != "" {
			chunkText = sliceRunes(text, start, end)
		}
		chunks = append(chunks, map[string]any{
			"ordinal":      ord,
			"text":         chunkText,
			"start_offset": start,
			"end_offset":   end,
		})
	}
	var ctPtr, objPtr any
	if contentType.Valid {
		ctPtr = contentType.String
	}
	if objectURI.Valid {
		objPtr = objectURI.String
	}
	return map[string]any{
		"document_id":      documentID,
		"version_id":       verID,
		"url":              canonicalURL,
		"content_hash":     contentHash,
		"content_type":     ctPtr,
		"acquisition_mode": acqMode,
		"object_uri":       objPtr,
		"text":             text,
		"pages":            pages,
		"metadata":         meta,
		"fetched_at":       parseTime(fetchedAt).Format(time.RFC3339Nano),
		"chunks":           chunks,
	}, nil
}

func (r *DocumentRepository) EvidenceForResearch(ctx context.Context, researchID string) (map[string]map[string]any, error) {
	rows, err := r.db.DB.QueryContext(ctx,
		fmt.Sprintf(`SELECT rd.result_id, d.id, v.id, d.canonical_url, v.text, v.content_type, v.acquisition_mode, v.object_uri, v.fetched_at, v.metadata
			FROM result_documents rd
			JOIN documents d ON d.id = rd.document_id
			JOIN document_versions v ON v.id = rd.version_id
			WHERE rd.research_id = %s`, r.db.ph(1)),
		researchID,
	)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	out := map[string]map[string]any{}
	for rows.Next() {
		var resultID, docID, verID, canonicalURL, text, acqMode, fetchedAt, metaRaw string
		var ct, obj sql.NullString
		if err := rows.Scan(&resultID, &docID, &verID, &canonicalURL, &text, &ct, &acqMode, &obj, &fetchedAt, &metaRaw); err != nil {
			return nil, err
		}
		var meta map[string]any
		_ = json.Unmarshal([]byte(metaRaw), &meta)
		if meta == nil {
			meta = map[string]any{}
		}
		var ctPtr, objPtr any
		if ct.Valid {
			ctPtr = ct.String
		}
		if obj.Valid {
			objPtr = obj.String
		}
		out[resultID] = map[string]any{
			"document_id":      docID,
			"version_id":       verID,
			"url":              canonicalURL,
			"content_length":   utf8.RuneCountInString(text),
			"excerpt":          sliceRunes(text, 0, 1200),
			"content_type":     ctPtr,
			"acquisition_mode": acqMode,
			"object_uri":       objPtr,
			"fetched_at":       parseTime(fetchedAt).Format(time.RFC3339Nano),
			"metadata":         meta,
		}
	}
	return out, nil
}

func (r *DocumentRepository) SearchChunks(ctx context.Context, query, researchID string, limit int) ([]map[string]any, error) {
	if limit <= 0 {
		limit = 20
	}
	if limit > 100 {
		limit = 100
	}
	seen := map[string]bool{}
	tokens := []string{}
	for _, m := range docTokenRe.FindAllString(strings.ToLower(query), -1) {
		if !seen[m] {
			seen[m] = true
			tokens = append(tokens, m)
			if len(tokens) >= 12 {
				break
			}
		}
	}
	if len(tokens) == 0 {
		return nil, errors.New("query must contain at least one searchable term")
	}

	if r.db.HasFTS5() {
		if ftsMatches, err := r.searchChunksFTS(ctx, tokens, researchID, limit); err == nil && len(ftsMatches) > 0 {
			return ftsMatches, nil
		}
	}

	// Compatible fallback scan (handles legacy DB rows ingested prior to FTS5 and Postgres).
	return r.searchChunksLike(ctx, tokens, researchID, limit)
}

func (r *DocumentRepository) searchChunksFTS(ctx context.Context, tokens []string, researchID string, limit int) ([]map[string]any, error) {
	escaped := make([]string, 0, len(tokens))
	for _, t := range tokens {
		escaped = append(escaped, `"`+strings.ReplaceAll(t, `"`, `""`)+`"*`)
	}
	ftsQuery := strings.Join(escaped, " OR ")
	var rows *sql.Rows
	var err error
	if researchID != "" {
		rows, err = r.db.DB.QueryContext(ctx,
			`SELECT f.document_id, f.version_id, f.url, f.ordinal, f.start_offset, f.end_offset, f.content
			 FROM document_chunks_fts f
			 WHERE document_chunks_fts MATCH ?
			   AND f.version_id IN (SELECT version_id FROM result_documents WHERE research_id = ?)
			 LIMIT 500`, ftsQuery, researchID)
	} else {
		rows, err = r.db.DB.QueryContext(ctx,
			`SELECT document_id, version_id, url, ordinal, start_offset, end_offset, content
			 FROM document_chunks_fts WHERE document_chunks_fts MATCH ? LIMIT 500`, ftsQuery)
	}
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	return scoreChunkRows(rows, tokens, limit)
}

func (r *DocumentRepository) searchChunksLike(ctx context.Context, tokens []string, researchID string, limit int) ([]map[string]any, error) {
	clauses := make([]string, 0, len(tokens))
	args := make([]any, 0, len(tokens)+1)
	idx := 1
	for _, t := range tokens {
		clauses = append(clauses, fmt.Sprintf("LOWER(CASE WHEN LENGTH(v.text) > 0 THEN SUBSTR(v.text, c.start_offset + 1, c.end_offset - c.start_offset) ELSE c.text END) LIKE %s", r.db.ph(idx)))
		args = append(args, "%"+t+"%")
		idx++
	}
	where := "(" + strings.Join(clauses, " OR ") + ")"
	if researchID != "" {
		where += fmt.Sprintf(" AND v.id IN (SELECT version_id FROM result_documents WHERE research_id = %s)", r.db.ph(idx))
		args = append(args, researchID)
	}
	q := fmt.Sprintf(`SELECT d.id, v.id, d.canonical_url, c.ordinal, c.start_offset, c.end_offset,
		CASE WHEN LENGTH(v.text) > 0 THEN SUBSTR(v.text, c.start_offset + 1, c.end_offset - c.start_offset) ELSE c.text END
		FROM document_chunks c
		JOIN document_versions v ON v.id = c.version_id
		JOIN documents d ON d.id = v.document_id
		WHERE %s LIMIT 1500`, where)
	rows, err := r.db.DB.QueryContext(ctx, q, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	return scoreChunkRows(rows, tokens, limit)
}

func scoreChunkRows(rows *sql.Rows, tokens []string, limit int) ([]map[string]any, error) {
	type scored struct {
		score   int
		url     string
		ordinal int
		item    map[string]any
	}
	results := []scored{}
	for rows.Next() {
		var docID, verID, u, text string
		var ord, start, end int
		if err := rows.Scan(&docID, &verID, &u, &ord, &start, &end, &text); err != nil {
			return nil, err
		}
		lowered := strings.ToLower(text)
		matched := []string{}
		occ := 0
		for _, tok := range tokens {
			c := strings.Count(lowered, tok)
			if c > 0 {
				matched = append(matched, tok)
				occ += c
			}
		}
		if len(matched) == 0 {
			continue
		}
		score := len(matched)*10 + occ
		results = append(results, scored{
			score:   score,
			url:     u,
			ordinal: ord,
			item: map[string]any{
				"document_id":   docID,
				"version_id":    verID,
				"url":           u,
				"ordinal":       ord,
				"start_offset":  start,
				"end_offset":    end,
				"text":          text,
				"matched_terms": matched,
				"score":         score,
			},
		})
	}
	sort.Slice(results, func(i, j int) bool {
		if results[i].score != results[j].score {
			return results[i].score > results[j].score
		}
		if results[i].url != results[j].url {
			return results[i].url < results[j].url
		}
		return results[i].ordinal < results[j].ordinal
	})
	if len(results) > limit {
		results = results[:limit]
	}
	out := make([]map[string]any, len(results))
	for i, s := range results {
		out[i] = s.item
	}
	return out, nil
}
