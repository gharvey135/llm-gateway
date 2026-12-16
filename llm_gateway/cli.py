"""Command line: serve, mint-key, report, check-config."""

from __future__ import annotations

import argparse
import logging
import os
import sys


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="llm-gateway")
    sub = parser.add_subparsers(dest="cmd", required=True)

    serve = sub.add_parser("serve", help="run the HTTP gateway")
    serve.add_argument("--config", default=os.environ.get("GATEWAY_CONFIG", "config/gateway.fake.yaml"))
    serve.add_argument("--host", default=os.environ.get("GATEWAY_HOST", "127.0.0.1"))
    serve.add_argument("--port", type=int, default=int(os.environ.get("GATEWAY_PORT", "8080")))

    mint = sub.add_parser("mint-key", help="create a virtual key for a team")
    mint.add_argument("--team", required=True)

    rep = sub.add_parser("report", help="summarize the usage ledger")
    rep.add_argument("--usage-log", default="data/usage.jsonl")
    rep.add_argument("--month", help="YYYY-MM (default: all records)")

    chk = sub.add_parser("check-config", help="validate a config file and exit")
    chk.add_argument("config")

    args = parser.parse_args(argv)

    if args.cmd == "serve":
        import uvicorn

        from .app import create_app

        logging.basicConfig(level=logging.INFO, format="%(message)s")
        uvicorn.run(create_app(config_path=args.config), host=args.host, port=args.port, log_level="warning")
        return 0

    if args.cmd == "mint-key":
        from .keys import mint_key

        key, digest = mint_key()
        print(f"Key for team {args.team!r} (shown once; give it to the team, do not commit it):\n  {key}\n")
        print(f"Add this to teams.{args.team}.keys in the gateway config:\n  - sha256:{digest}")
        return 0

    if args.cmd == "report":
        from .report import load_records, render, summarize

        print(render(summarize(load_records(args.usage_log, args.month))))
        return 0

    if args.cmd == "check-config":
        from .config import ConfigError, load_config

        try:
            cfg = load_config(args.config)
        except (ConfigError, TypeError, KeyError) as exc:
            print(f"invalid config: {exc}", file=sys.stderr)
            return 1
        print(f"ok: {len(cfg.providers)} providers, {len(cfg.tiers)} tiers, {len(cfg.rules)} rules, {len(cfg.teams)} teams")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
