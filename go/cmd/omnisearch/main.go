package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"strings"

	"omnisearch/internal/config"
	"omnisearch/internal/domain"
	"omnisearch/internal/services"
)

func printJSON(v any) {
	enc := json.NewEncoder(os.Stdout)
	enc.SetIndent("", "  ")
	enc.SetEscapeHTML(false)
	_ = enc.Encode(v)
}

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: omnisearch <search|fetch|map|extract|sources|research|version> [args]")
		os.Exit(2)
	}
	sub := os.Args[1]
	if sub == "version" {
		fmt.Printf("omnisearch %s (go+rust)\n", domain.Version)
		return
	}
	ctx := context.Background()
	settings := config.Load(".env")
	rt, err := services.BuildRuntime(ctx, settings)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	defer rt.Close()

	switch sub {
	case "sources":
		printJSON(rt.Registry.List("", ""))
	case "search":
		fs := flag.NewFlagSet("search", flag.ExitOnError)
		sources := fs.String("sources", "google,duckduckgo,github,arxiv,crossref,openalex", "comma-separated sources")
		lang := fs.String("language", "", "language")
		maxRes := fs.Int("max-results", 10, "max results per source")
		_ = fs.Parse(os.Args[2:])
		if fs.NArg() < 1 {
			fmt.Fprintln(os.Stderr, "search requires a query")
			os.Exit(2)
		}
		parts := strings.Split(*sources, ",")
		list := make([]string, 0, len(parts))
		for _, p := range parts {
			if t := strings.TrimSpace(p); t != "" {
				list = append(list, t)
			}
		}
		printJSON(rt.Search.Search(ctx, domain.QuickSearchCommand{
			Query: fs.Arg(0), Sources: list, Language: *lang, MaxResultsPerSource: *maxRes,
		}))
	case "fetch":
		if len(os.Args) < 3 {
			fmt.Fprintln(os.Stderr, "fetch requires a url")
			os.Exit(2)
		}
		doc, err := rt.Acquisition.Fetch(ctx, services.AcquisitionRequest{URL: os.Args[2]})
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		stored, err := rt.Documents.Store(ctx, doc, "", "")
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		printJSON(map[string]any{"document": doc, "stored": stored})
	case "map":
		fs := flag.NewFlagSet("map", flag.ExitOnError)
		search := fs.String("search", "", "optional filter query")
		maxURLs := fs.Int("max-urls", 200, "max urls")
		incSub := fs.Bool("include-subdomains", false, "include subdomains")
		_ = fs.Parse(os.Args[2:])
		if fs.NArg() < 1 {
			fmt.Fprintln(os.Stderr, "map requires a url")
			os.Exit(2)
		}
		rep, err := rt.SiteMapper.Map(ctx, services.SiteMapRequest{
			SeedURL: fs.Arg(0), Search: *search, MaxURLs: *maxURLs, IncludeSubdomains: *incSub,
		})
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		printJSON(rep)
	case "extract":
		fs := flag.NewFlagSet("extract", flag.ExitOnError)
		u := fs.String("url", "", "public URL")
		docID := fs.String("document-id", "", "document ID")
		prompt := fs.String("prompt", "", "optional prompt")
		noModel := fs.Bool("no-model", false, "deterministic only")
		strict := fs.Bool("strict", false, "strict validation")
		_ = fs.Parse(os.Args[2:])
		if fs.NArg() < 1 {
			fmt.Fprintln(os.Stderr, "extract requires a schema file")
			os.Exit(2)
		}
		raw, err := os.ReadFile(fs.Arg(0))
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		var schema map[string]any
		if err := json.Unmarshal(raw, &schema); err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		um := !*noModel
		req := services.StructuredExtractRequest{
			SchemaDefinition: schema, Prompt: *prompt, UseModel: &um, StrictValidation: *strict,
		}
		if *u != "" {
			req.URLs = []string{*u}
		}
		if *docID != "" {
			req.DocumentIDs = []string{*docID}
		}
		res, err := rt.Extractor.Extract(ctx, req)
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		printJSON(res)
	case "research":
		fs := flag.NewFlagSet("research", flag.ExitOnError)
		maxRounds := fs.Int("max-rounds", 3, "max rounds")
		maxPages := fs.Int("max-pages", 30, "max pages")
		_ = fs.Parse(os.Args[2:])
		if fs.NArg() < 1 {
			fmt.Fprintln(os.Stderr, "research requires a question")
			os.Exit(2)
		}
		b := domain.DefaultResearchBudget()
		b.MaxRounds = *maxRounds
		b.MaxPagesToFetch = *maxPages
		task, err := rt.Repository.Create(ctx, domain.ResearchCreate{Question: fs.Arg(0), Budget: &b})
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		rep, err := rt.Research.Execute(ctx, task.ID)
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			os.Exit(1)
		}
		printJSON(rep)
	default:
		fmt.Fprintf(os.Stderr, "unknown subcommand: %s\n", sub)
		os.Exit(2)
	}
}
