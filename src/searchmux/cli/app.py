"""Root argparse CLI application for `searchmux` (zero third-party dependencies)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from searchmux import __version__
from searchmux.cli.cmd_config import register_config_parser
from searchmux.cli.cmd_fetch import register_fetch_parser
from searchmux.cli.cmd_meta import register_meta_parsers
from searchmux.cli.cmd_op import register_op_parser
from searchmux.cli.cmd_search import register_search_parser
from searchmux.cli.context import RuntimeContext, build_runtime


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="searchmux",
        description="searchmux — Collapse N search/fetch APIs into 2 primitives (search / fetch).",
    )
    parser.add_argument(
        "-c",
        "--config",
        "--config-dir",
        dest="config_path",
        default=None,
        type=Path,
        help="Skill/config directory containing config.toml + credentials.toml (default: binary folder, repo skill/, or ~/.searchmux).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"searchmux, version {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command")
    register_search_parser(subparsers)
    register_fetch_parser(subparsers)
    register_op_parser(subparsers)
    register_meta_parsers(subparsers)
    register_config_parser(subparsers)
    return parser


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def run_cli(argv: list[str] | None = None, *, ctx: RuntimeContext | None = None) -> int:
    """Parse arguments and execute the requested subcommand, returning exit code."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else (1 if exc.code else 0)

    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 0

    needs_runtime = getattr(args, "needs_runtime", True)
    runtime = ctx
    if needs_runtime and runtime is None:
        runtime = build_runtime(config_path=args.config_path)

    try:
        handler(args, runtime)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else (1 if exc.code else 0)
    return 0


cli = run_cli


def main(argv: list[str] | None = None) -> None:
    _ensure_utf8_stdio()
    sys.exit(run_cli(argv))
