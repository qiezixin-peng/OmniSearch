package storage

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

type RuntimeMaintenanceService struct {
	db                *Database
	chromeUserDataDir string
	runtimeDir        string
	objectStorePath   string
}

func NewRuntimeMaintenanceService(db *Database, chromeUserDataDir, runtimeDir, objectStorePath string) *RuntimeMaintenanceService {
	return &RuntimeMaintenanceService{
		db:                db,
		chromeUserDataDir: chromeUserDataDir,
		runtimeDir:        runtimeDir,
		objectStorePath:   objectStorePath,
	}
}

func isReparsePoint(path string) bool {
	info, err := os.Lstat(path)
	if err != nil {
		return true
	}
	return info.Mode()&os.ModeSymlink != 0 || info.Mode()&os.ModeIrregular != 0
}

func (m *RuntimeMaintenanceService) RunOnce(ctx context.Context, activeProfileDirs []string) map[string]int {
	orphanDrafts := m.cleanupOrphanDrafts(ctx, 24*time.Hour)
	prunedAttempts := m.pruneProviderAttempts(ctx, 30*24*time.Hour)
	staleProfiles := m.cleanupStaleChromeProfiles(72*time.Hour, activeProfileDirs)
	return map[string]int{
		"orphan_drafts_removed":    orphanDrafts,
		"provider_attempts_pruned": prunedAttempts,
		"chrome_profiles_removed":  staleProfiles,
	}
}

func (m *RuntimeMaintenanceService) cleanupOrphanDrafts(ctx context.Context, age time.Duration) int {
	cutoff := formatTime(time.Now().UTC().Add(-age))
	res, err := m.db.DB.ExecContext(ctx,
		fmt.Sprintf(`DELETE FROM research_tasks
			WHERE status = 'draft' AND updated_at < %s
			AND NOT EXISTS (SELECT 1 FROM sub_questions sq WHERE sq.research_id = research_tasks.id)
			AND NOT EXISTS (SELECT 1 FROM query_variants qv WHERE qv.research_id = research_tasks.id)
			AND NOT EXISTS (SELECT 1 FROM result_documents rd WHERE rd.research_id = research_tasks.id)`,
			m.db.ph(1)),
		cutoff,
	)
	if err != nil {
		return 0
	}
	n, _ := res.RowsAffected()
	return int(n)
}

func (m *RuntimeMaintenanceService) pruneProviderAttempts(ctx context.Context, age time.Duration) int {
	cutoff := formatTime(time.Now().UTC().Add(-age))
	res, err := m.db.DB.ExecContext(ctx,
		fmt.Sprintf("DELETE FROM provider_attempts WHERE occurred_at < %s", m.db.ph(1)),
		cutoff,
	)
	if err != nil {
		return 0
	}
	n, _ := res.RowsAffected()
	return int(n)
}

func (m *RuntimeMaintenanceService) cleanupStaleChromeProfiles(age time.Duration, active []string) int {
	if m.chromeUserDataDir == "" || isReparsePoint(m.chromeUserDataDir) {
		return 0
	}
	rootAbs, err := filepath.Abs(m.chromeUserDataDir)
	if err != nil {
		return 0
	}
	rootClean := strings.ToLower(filepath.Clean(rootAbs))
	activeSet := make([]string, 0, len(active))
	for _, a := range active {
		if abs, err := filepath.Abs(a); err == nil {
			activeSet = append(activeSet, strings.ToLower(filepath.Clean(abs)))
		}
	}
	isActive := func(p string) bool {
		lp := strings.ToLower(filepath.Clean(p))
		for _, a := range activeSet {
			if a == lp || strings.HasPrefix(a, lp+string(os.PathSeparator)) {
				return true
			}
		}
		return false
	}

	entries, err := os.ReadDir(rootAbs)
	if err != nil {
		return 0
	}
	cutoff := time.Now().Add(-age)
	removed := 0
	for _, e := range entries {
		if !e.IsDir() || e.Name() == "default" {
			continue
		}
		sourceDir := filepath.Join(rootAbs, e.Name())
		if isReparsePoint(sourceDir) {
			continue
		}
		srcAbs, err := filepath.Abs(sourceDir)
		if err != nil || !strings.HasPrefix(strings.ToLower(srcAbs), rootClean+string(os.PathSeparator)) {
			continue
		}
		cap := 8
		if e.Name() == "acquisition" {
			cap = 16
		}
		children, err := os.ReadDir(srcAbs)
		if err != nil {
			continue
		}
		type item struct {
			path  string
			mtime time.Time
		}
		list := []item{}
		for _, ch := range children {
			if !ch.IsDir() {
				continue
			}
			p := filepath.Join(srcAbs, ch.Name())
			if isReparsePoint(p) || isActive(p) {
				continue
			}
			info, err := os.Lstat(p)
			if err != nil {
				continue
			}
			latest := info.ModTime()
			err = filepath.WalkDir(p, func(path string, entry os.DirEntry, err error) error {
				if err != nil {
					return err
				}
				if isReparsePoint(path) {
					return os.ErrPermission
				}
				fi, err := entry.Info()
				if err != nil {
					return err
				}
				if fi.ModTime().After(latest) {
					latest = fi.ModTime()
				}
				return nil
			})
			if err == nil {
				list = append(list, item{path: p, mtime: latest})
			}
		}
		sort.Slice(list, func(i, j int) bool { return list[i].mtime.After(list[j].mtime) })
		for idx, it := range list {
			if it.mtime.Before(cutoff) || (idx >= cap && it.mtime.Before(time.Now().Add(-24*time.Hour))) {
				if !isReparsePoint(it.path) && os.RemoveAll(it.path) == nil {
					removed++
				}
			}
		}
	}
	return removed
}
