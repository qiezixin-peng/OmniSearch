package main

import (
	"context"
	"flag"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"omnisearch/internal/api"
	"omnisearch/internal/config"
	"omnisearch/internal/domain"
	"omnisearch/internal/mcp"
	"omnisearch/internal/services"
)

func main() {
	logger := slog.New(slog.NewJSONHandler(os.Stderr, nil))
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: omnisearchd <serve|mcp|version> [flags]")
		os.Exit(2)
	}
	sub := os.Args[1]
	switch sub {
	case "version":
		fmt.Printf("omnisearchd %s (go+rust)\n", domain.Version)
	case "serve":
		fs := flag.NewFlagSet("serve", flag.ExitOnError)
		envFile := fs.String("env-file", ".env", "path to .env file")
		apiHost := fs.String("api-host", "", "REST API host override")
		apiPort := fs.Int("api-port", 0, "REST API port override")
		mcpHost := fs.String("mcp-host", "", "MCP HTTP host override")
		mcpPort := fs.Int("mcp-port", 0, "MCP HTTP port override")
		mcpProfile := fs.String("mcp-profile", "", "MCP profile (lite|full)")
		noWorker := fs.Bool("no-worker", false, "disable embedded background worker")
		_ = fs.Parse(os.Args[2:])

		settings := config.Load(*envFile)
		if *apiHost != "" {
			settings.APIHost = *apiHost
		}
		if *apiPort > 0 {
			settings.APIPort = *apiPort
		}
		if *mcpHost != "" {
			settings.MCPHost = *mcpHost
		}
		if *mcpPort > 0 {
			settings.MCPPort = *mcpPort
		}
		if *mcpProfile != "" {
			settings.MCPProfile = *mcpProfile
		}

		ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
		defer stop()

		rt, err := services.BuildRuntime(ctx, settings)
		if err != nil {
			logger.Error("failed to initialize runtime", "err", err)
			os.Exit(1)
		}
		defer rt.Close()
		if !*noWorker {
			rt.StartWorker(ctx)
		}

		apiSrv := &http.Server{
			Addr:    fmt.Sprintf("%s:%d", settings.APIHost, settings.APIPort),
			Handler: api.NewServer(rt),
		}
		mcpMux := http.NewServeMux()
		mcpHandler := mcp.NewServer(rt, settings.MCPProfile)
		mcpMux.Handle("/mcp", mcpHandler)
		mcpMux.Handle("/health", mcpHandler)
		mcpSrv := &http.Server{
			Addr:    fmt.Sprintf("%s:%d", settings.MCPHost, settings.MCPPort),
			Handler: mcpMux,
		}

		go func() {
			logger.Info("REST API listening", "addr", apiSrv.Addr)
			if err := apiSrv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
				logger.Error("REST API failed", "err", err)
				stop()
			}
		}()
		go func() {
			logger.Info("MCP HTTP listening", "addr", mcpSrv.Addr, "profile", settings.MCPProfile)
			if err := mcpSrv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
				logger.Error("MCP HTTP failed", "err", err)
				stop()
			}
		}()

		<-ctx.Done()
		sdCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_ = apiSrv.Shutdown(sdCtx)
		_ = mcpSrv.Shutdown(sdCtx)
	case "mcp":
		fs := flag.NewFlagSet("mcp", flag.ExitOnError)
		envFile := fs.String("env-file", ".env", "path to .env file")
		transport := fs.String("transport", "stdio", "stdio|streamable-http")
		host := fs.String("host", "127.0.0.1", "host for streamable-http")
		port := fs.Int("port", 8010, "port for streamable-http")
		profile := fs.String("profile", "", "lite|full")
		_ = fs.Parse(os.Args[2:])

		settings := config.Load(*envFile)
		if *profile != "" {
			settings.MCPProfile = *profile
		}
		ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
		defer stop()
		rt, err := services.BuildRuntime(ctx, settings)
		if err != nil {
			logger.Error("failed to initialize runtime", "err", err)
			os.Exit(1)
		}
		defer rt.Close()
		rt.StartWorker(ctx)
		srv := mcp.NewServer(rt, settings.MCPProfile)
		if *transport == "stdio" {
			if err := srv.ServeStdio(ctx, os.Stdin, os.Stdout); err != nil && ctx.Err() == nil {
				logger.Error("stdio MCP exited with error", "err", err)
				os.Exit(1)
			}
			return
		}
		mux := http.NewServeMux()
		mux.Handle("/mcp", srv)
		mux.Handle("/health", srv)
		hs := &http.Server{Addr: fmt.Sprintf("%s:%d", *host, *port), Handler: mux}
		go func() {
			<-ctx.Done()
			sdCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			_ = hs.Shutdown(sdCtx)
		}()
		logger.Info("MCP HTTP listening", "addr", hs.Addr, "profile", settings.MCPProfile)
		if err := hs.ListenAndServe(); err != nil && err != http.ErrServerClosed {
			os.Exit(1)
		}
	default:
		fmt.Fprintf(os.Stderr, "unknown subcommand: %s\n", sub)
		os.Exit(2)
	}
}
