import argparse
import asyncio
import json
from pathlib import Path
from typing import Any
from uuid import UUID

from omnisearch.apps.init_clients import SUPPORTED_CLIENTS, init_mcp_clients

build_runtime: Any = None


def _print(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


async def execute(args: argparse.Namespace) -> None:
    if args.command == "init":
        results = init_mcp_clients(
            clients=args.client,
            transport=args.transport,
            server_name=args.server_name,
            http_url=args.url,
            mcp_command=args.command_path,
            dry_run=args.dry_run,
        )
        _print({"clients": results})
        return
    from omnisearch.domain.models import ResearchBudget, ResearchCreate
    from omnisearch.quality import load_suite, run_benchmark, save_report
    from omnisearch.services.acquisition import AcquisitionRequest
    from omnisearch.services.research import run_with_runtime_budget
    from omnisearch.services.search import QuickSearchCommand
    from omnisearch.services.site_map import SiteMapRequest
    from omnisearch.services.structured_extract import StructuredExtractRequest

    runtime_builder = build_runtime
    if runtime_builder is None:
        from omnisearch.runtime import build_runtime as runtime_builder

    runtime = runtime_builder()
    try:
        if args.command == "search":
            response = await runtime.search.search(
                QuickSearchCommand(
                    query=args.query,
                    sources=args.sources,
                    language=args.language,
                    max_results_per_source=args.max_results,
                )
            )
            _print(response.model_dump(mode="json"))
        elif args.command == "research":
            task = runtime.coordinator.create(
                ResearchCreate(
                    question=args.question,
                    budget=ResearchBudget(
                        max_rounds=args.max_rounds,
                        max_pages_to_fetch=args.max_pages,
                    ),
                )
            )
            report = await run_with_runtime_budget(runtime.research, runtime.repository, task.id)
            _print(
                report.model_dump(mode="json")
                if report
                else {
                    "research_id": str(task.id),
                    "status": "partial",
                    "reason": "runtime_budget_exhausted",
                }
            )
        elif args.command == "fetch":
            document = await runtime.acquisition.fetch(AcquisitionRequest(url=args.url))
            stored = runtime.documents.store(document)
            _print(
                {
                    "document": document.model_dump(mode="json"),
                    "stored": stored.model_dump(mode="json"),
                }
            )
        elif args.command == "map":
            report = await runtime.site_mapper.map(
                SiteMapRequest(
                    seed_url=args.url,
                    search=args.search,
                    max_urls=args.max_urls,
                    include_subdomains=args.include_subdomains,
                )
            )
            _print(report.model_dump(mode="json"))
        elif args.command == "extract":
            schema = json.loads(args.schema_file.read_text(encoding="utf-8"))
            result = await runtime.structured_extractor.extract(
                StructuredExtractRequest(
                    schema_definition=schema,
                    prompt=args.prompt,
                    urls=args.url or [],
                    document_ids=[UUID(item) for item in (args.document_id or [])],
                    research_id=UUID(args.research_id) if args.research_id else None,
                    use_model=not args.no_model,
                    strict_validation=args.strict,
                )
            )
            _print(result.model_dump(mode="json"))
        elif args.command == "sources":
            _print([source.model_dump(mode="json") for source in runtime.sources.list()])
        elif args.command == "benchmark":
            report = await run_benchmark(runtime, load_suite(args.suite), args.modes)
            if args.output:
                save_report(report, args.output)
            _print(report.model_dump(mode="json"))
        elif args.command == "extract":
            schema = json.loads(args.schema_file.read_text(encoding="utf-8"))
            result = await runtime.structured_extractor.extract(
                StructuredExtractRequest(
                    schema_definition=schema,
                    prompt=args.prompt,
                    urls=args.url or [],
                    document_ids=[UUID(item) for item in (args.document_id or [])],
                    research_id=UUID(args.research_id) if args.research_id else None,
                    use_model=not args.no_model,
                    strict_validation=args.strict,
                )
            )
            _print(result.model_dump(mode="json"))
    finally:
        runtime.close()


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="omnisearch")
    commands = root.add_subparsers(dest="command", required=True)
    search = commands.add_parser("search")
    search.add_argument("query")
    search.add_argument(
        "--sources",
        nargs="+",
        default=["google", "duckduckgo", "github", "arxiv", "crossref", "openalex"],
    )
    search.add_argument("--language")
    search.add_argument("--max-results", type=int, default=10)
    research = commands.add_parser("research")
    research.add_argument("question")
    research.add_argument("--max-rounds", type=int, default=3)
    research.add_argument("--max-pages", type=int, default=30)
    fetch = commands.add_parser("fetch")
    fetch.add_argument("url")
    site_map = commands.add_parser("map")
    site_map.add_argument("url")
    site_map.add_argument("--search")
    site_map.add_argument("--max-urls", type=int, default=200)
    site_map.add_argument("--include-subdomains", action="store_true")
    extract = commands.add_parser("extract")
    extract.add_argument("schema_file", type=Path)
    extract.add_argument("--url", action="append")
    extract.add_argument("--document-id", action="append")
    extract.add_argument("--research-id")
    extract.add_argument("--prompt", default="")
    extract.add_argument("--no-model", action="store_true")
    extract.add_argument("--strict", action="store_true")
    init_cmd = commands.add_parser("init")
    init_cmd.add_argument("--client", action="append", choices=list(SUPPORTED_CLIENTS))
    init_cmd.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    init_cmd.add_argument("--url", default="http://127.0.0.1:8010/mcp")
    init_cmd.add_argument("--server-name", default="omnisearch")
    init_cmd.add_argument("--command-path")
    init_cmd.add_argument("--dry-run", action="store_true")
    commands.add_parser("sources")
    benchmark = commands.add_parser("benchmark")
    benchmark.add_argument("suite", type=Path)
    benchmark.add_argument("--output", type=Path)
    benchmark.add_argument(
        "--modes",
        nargs="+",
        choices=["single_source", "multi_source", "multilingual", "deep_research"],
    )
    return root


def run() -> None:
    asyncio.run(execute(parser().parse_args()))


if __name__ == "__main__":
    run()
