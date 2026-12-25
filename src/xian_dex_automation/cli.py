from __future__ import annotations

import argparse
import asyncio
import sys
from ipaddress import ip_address

from yaml import YAMLError

from .config import AutomationConfig, load_config
from .logging_setup import configure_logging
from .service import ADMIN_TOKEN_ENV, configured_admin_token, create_app
from .storage import AutomationStore
from .worker import AutomationWorker


def is_loopback_host(host: str | None) -> bool:
    value = (host or "").strip().strip("[]").lower()
    if value == "localhost":
        return True
    try:
        return ip_address(value).is_loopback
    except ValueError:
        return False


def validate_serve_host(host: str) -> None:
    if not is_loopback_host(host) and configured_admin_token() is None:
        raise ValueError(f"non-loopback API binds require {ADMIN_TOKEN_ENV} to be set")


def build_parser() -> argparse.ArgumentParser:
    config_option = argparse.ArgumentParser(add_help=False)
    config_option.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help="path to config YAML (default: config.yaml)",
    )
    parser = argparse.ArgumentParser(prog="xian-dex-automation", parents=[config_option])
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("validate-config", parents=[config_option])

    worker = subparsers.add_parser("run-worker", parents=[config_option])
    worker.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )

    serve = subparsers.add_parser("serve", parents=[config_option])
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8787)
    serve.add_argument("--with-worker", action="store_true")

    return parser


async def run_worker(config: AutomationConfig) -> None:
    store = AutomationStore(config.database_path)
    worker = AutomationWorker(config, store)
    from .configuration import ConfigurationManager

    if store.active_config(config) != config:
        await ConfigurationManager(worker).update(config, lambda: None)
    await worker.run_forever()


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv, namespace=argparse.Namespace(config="config.yaml"))

    try:
        config = load_config(args.config)
    except (OSError, ValueError, YAMLError) as exc:
        parser.error(f"cannot use the configuration {args.config}: {exc}")

    if args.command == "validate-config":
        print(
            f"ok: {len(config.rules)} rule(s), "
            f"execute={config.wallet.execute}, db={config.database_path}"
        )
        return

    if args.command == "run-worker":
        configure_logging(args.log_level)
        asyncio.run(run_worker(config))
        return

    if args.command == "serve":
        configure_logging()
        import uvicorn

        try:
            validate_serve_host(args.host)
        except ValueError as exc:
            parser.error(str(exc))
        if configured_admin_token() is None:
            print(
                f"warning: {ADMIN_TOKEN_ENV} is not set; only / and /health "
                "will be usable until an admin token is configured",
                file=sys.stderr,
            )
        app = create_app(
            config,
            start_worker=args.with_worker,
            config_path=args.config,
        )
        uvicorn.run(app, host=args.host, port=args.port, log_config=None, access_log=False)
        return

    parser.error(f"unknown command: {args.command}")


if __name__ == "__main__":
    main()
