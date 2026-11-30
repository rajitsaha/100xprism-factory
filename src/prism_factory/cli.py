"""``100xprism-factory`` command line.

Machine-readable commands emit exactly one JSON object on stdout. Errors use
the same envelope with a stable code. Human diagnostics go to stderr.
Exit codes: 0 ok, 2 invalid input, 3 project/install conflict, 4 missing item,
1 unexpected failure.
"""

from __future__ import annotations

import argparse
import json
import sys
import traceback
from typing import Callable

from . import __version__
from .context import DEPLOY, DEV, GITHUB_WRITE, WORKER_LAUNCH, Context, installed_context
from .errors import EXIT_OK, EXIT_UNEXPECTED, Conflict, FactoryError, InvalidInput

SCHEMA_VERSION = 1


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):  # pragma: no cover - exercised through main
        raise InvalidInput("invalid_arguments", message)


def envelope(ctx: Context, status: str, code: str, **fields) -> dict:
    out = {"schema_version": SCHEMA_VERSION, "status": status, "code": code}
    out.update(ctx.envelope_extras())
    out.update(fields)
    return out


def emit(payload: dict, stream=None) -> None:
    stream = stream or sys.stdout
    stream.write(json.dumps(payload, sort_keys=False, default=str) + "\n")
    stream.flush()


def diag(message: str) -> None:
    sys.stderr.write(message.rstrip() + "\n")


Handler = Callable[[Context, argparse.Namespace], dict]
_HANDLERS: dict[str, Handler] = {}


def command(name: str, capability: str | None = None):
    def wrap(fn: Handler) -> Handler:
        def guarded(ctx: Context, args: argparse.Namespace) -> dict:
            if capability:
                ctx.require(capability)
            return fn(ctx, args)

        _HANDLERS[name] = guarded
        return fn

    return wrap


# ---------------------------------------------------------------- commands


@command("version")
def _version(ctx: Context, args) -> dict:
    return envelope(ctx, "ok", "version", version=__version__)


@command("install")
def _install(ctx: Context, args) -> dict:
    if ctx.mode == DEV:
        raise Conflict("capability_denied", "install is not available in development mode.", mode=ctx.mode)
    from .install import install

    result = install(database=args.database)
    diag(f"Factory skill {result.outcome}: {result.skill_path} (v{result.version})")
    return envelope(ctx, "ok", f"skill_{result.outcome}", **result.as_dict())


def _not_yet(ctx: Context, what: str) -> dict:
    raise Conflict("not_available", f"{what} is not available in this build.")


@command("task.run", capability=WORKER_LAUNCH)
def _task_run(ctx: Context, args) -> dict:
    return _not_yet(ctx, "Worker launch")


@command("plan.publish", capability=GITHUB_WRITE)
def _plan_publish(ctx: Context, args) -> dict:
    return _not_yet(ctx, "Plan publication")


@command("release.stage", capability=DEPLOY)
def _release_stage(ctx: Context, args) -> dict:
    return _not_yet(ctx, "Staging release")


# ------------------------------------------------------------------ parser


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="100xprism-factory", description="100xPrism Factory")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    sub.add_parser("version", help="Print the Factory version").set_defaults(handler="version")

    p = sub.add_parser("install", help="Install the /factory skill and provision the database")
    p.add_argument("--database", choices=["sqlite", "postgres"], default="sqlite")
    p.set_defaults(handler="install")

    task = sub.add_parser("task", help="Task execution").add_subparsers(dest="task_cmd", required=True, parser_class=_Parser)
    p = task.add_parser("run", help="Launch a worker for an approved task")
    p.add_argument("task_id")
    p.add_argument("--repo", default=".")
    p.set_defaults(handler="task.run")

    plan = sub.add_parser("plan", help="Plans").add_subparsers(dest="plan_cmd", required=True, parser_class=_Parser)
    p = plan.add_parser("publish", help="Publish a draft as a plan PR")
    p.add_argument("epic_id")
    p.add_argument("--repo", default=".")
    p.set_defaults(handler="plan.publish")

    release = sub.add_parser("release", help="Release").add_subparsers(dest="release_cmd", required=True, parser_class=_Parser)
    p = release.add_parser("stage", help="Deploy a verified epic to staging")
    p.add_argument("epic_id")
    p.add_argument("--repo", default=".")
    p.set_defaults(handler="release.stage")

    return parser


def run(argv: list[str] | None = None, ctx: Context | None = None) -> int:
    ctx = ctx or installed_context()
    try:
        args = build_parser().parse_args(argv)
        payload = _HANDLERS[args.handler](ctx, args)
        emit(payload)
        return EXIT_OK
    except FactoryError as exc:
        diag(f"error [{exc.code}]: {exc.message}")
        emit(envelope(ctx, "error", exc.code, message=exc.message, **exc.details))
        return exc.exit_code
    except Exception as exc:  # noqa: BLE001 - contract: unexpected failures exit 1
        diag(traceback.format_exc())
        emit(envelope(ctx, "error", "unexpected_error", message=str(exc)))
        return EXIT_UNEXPECTED


def main(argv: list[str] | None = None) -> None:
    sys.exit(run(argv))


if __name__ == "__main__":  # pragma: no cover
    main()
