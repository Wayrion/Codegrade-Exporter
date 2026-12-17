"""Command line entry point."""

from __future__ import annotations

import argparse
import getpass
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import codegrade
from codegrade.errors import ApiResponseError, CodeGradeError
from codegrade.models.base_error import BaseError
from codegrade.models.logout_user_data import LogoutUserData

from codegrade_exporter import __version__, fuzzy
from codegrade_exporter.browser import BrowserError, log_in_with_browser
from codegrade_exporter.exporter import (
    PARTS,
    AssignmentExporter,
    NotAvailable,
    Part,
    describe_error,
    folder_name,
    is_logged_out,
    is_missing,
)
from codegrade_exporter.prompts import Choice, GoBack, confirm, select, select_many
from codegrade_exporter.settings import Settings
from codegrade_exporter.terminal import CYAN, DIM, Spinner, error, setup, style, success, warn

DEFAULT_HOST = "https://app.codegra.de"
COPY_TOKEN = 'copy(JSON.parse(localStorage["CG_PERSIST-user|user-session"]).session.token)'
BROWSER_HELP = """\
Log in as you normally do in the window that opens. If you always open CodeGrade from Canvas,
Brightspace or another LMS, go there in that window and open a CodeGrade assignment."""
LOGIN_METHODS = (
    Choice("browser", "Browser", "single sign-on, Canvas, Brightspace, email code"),
    Choice("password", "Password", "CodeGrade username and password"),
    Choice("token", "Session token", "copied from a browser where you are logged in"),
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="codegrade-exporter",
        description="Export CodeGrade assignments from the terminal.",
    )
    parser.add_argument("-t", "--tenant", metavar="NAME", help="university to log in to")
    parser.add_argument(
        "-l", "--login", choices=[c.value for c in LOGIN_METHODS], help="how to log in"
    )
    parser.add_argument("-u", "--username", help="username for logging in with a password")
    parser.add_argument(
        "-o",
        "--output",
        metavar="DIR",
        type=Path,
        default=Path(),
        help="where to create the export folder (default: current directory)",
    )
    parser.add_argument(
        "--host", default=DEFAULT_HOST, help="CodeGrade instance (default: %(default)s)"
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)
    if "://" not in args.host:
        args.host = f"https://{args.host}"
    if not args.host.startswith("https://"):
        parser.error("--host must use https")
    return args


def _subdomain(netloc: str) -> str:
    """Some universities have their own address, like tue.codegra.de. Most share app."""
    name = netloc.partition(".")[0]
    return "" if name == "app" else name


def tenant_choices(tenants: list[Any], last_used: str) -> list[Choice[Any]]:
    """Order tenants as CodeGrade does, but with the last used one first."""
    ordered = sorted(
        tenants, key=lambda t: (t.id != last_used, -t.order_category, fuzzy.fold(t.name))
    )
    return [
        Choice(
            tenant,
            tenant.name,
            detail="last used" if tenant.id == last_used else "",
            aliases=(tenant.abbreviated_name or "", _subdomain(tenant.netloc)),
        )
        for tenant in ordered
    ]


def choose_tenant(host: str, wanted: str | None, last_used: str) -> Any:
    with Spinner("Loading universities"), codegrade.Client(host) as client:
        tenants = list(client.tenant.get_all(page_size=100))

    if wanted:
        exact = [t for t in tenants if wanted == t.id or fuzzy.fold(wanted) == fuzzy.fold(t.name)]
        if len(exact) == 1:
            success(f"University: {exact[0].name}")
            return exact[0]
    if not tenants:
        raise SystemExit(f"No universities found on {host}")
    return select("University", tenant_choices(tenants, last_used), query=wanted or "")


def log_in_with_password(
    tenant: Any, host: str, username: str, ask_username: bool
) -> tuple[codegrade.AuthenticatedClient, str]:
    while True:
        if ask_username:
            hint = f" {style(f'[{username}]', DIM)}" if username else ""
            username = input(f"Username{hint}: ").strip() or username
            if not username:
                continue
        password = getpass.getpass("Password: ")
        if not password:
            continue
        try:
            with Spinner("Logging in"):
                client = codegrade.login(
                    username=username, password=password, tenant=tenant.id, host=host
                )
            return client, username
        except BaseError as exc:
            error(describe_error(exc))
            ask_username = True


def log_in_with_token(token: str, host: str) -> tuple[codegrade.AuthenticatedClient, str]:
    client = codegrade.AuthenticatedClient.get_with_token(token, host=host, check=False)
    with Spinner("Logging in"):
        user = client.user.get()
    return client, getattr(user, "name", None) or "unknown user"


def ask_token(host: str) -> str:
    print(
        f"Open {host} in a browser where you are logged in.\nPress F12 and run this in the Console:"
    )
    print(f"\n  {style(COPY_TOKEN, CYAN)}\n")
    print(style("The token gives access to your account, so don't share it.", DIM))
    while True:
        token = clean_token(getpass.getpass("Paste the token (it stays hidden): "))
        if token:
            return token
        error("That is not a session token.")


def clean_token(text: str) -> str:
    """Strip what people tend to copy along with a token. Returns "" if it can't be one."""
    token = text.strip().strip("'\"").removeprefix("Bearer ").strip()
    return token if re.fullmatch(r"[\w.~+/=-]{20,}", token, re.ASCII) else ""


def log_in(args: argparse.Namespace) -> tuple[codegrade.AuthenticatedClient, str]:
    """Log in and return the client with the login method that was used."""
    settings = Settings.load()
    method = args.login or ("password" if args.username else None)
    tenant = None
    while True:
        if tenant is None:
            tenant = choose_tenant(args.host, args.tenant, settings.tenant_id)
        # Some universities have their own address. Other instances only know the given host.
        host = f"https://{tenant.netloc}" if args.host == DEFAULT_HOST else args.host
        if method is None:
            methods = sorted(LOGIN_METHODS, key=lambda c: c.value != settings.login_method)
            try:
                method = select("Log in with", methods)
            except GoBack:
                tenant, args.tenant = None, None
                continue

        remembered = settings.username if tenant.id == settings.tenant_id else ""
        username = args.username or remembered
        try:
            if method == "password":
                client, name = log_in_with_password(tenant, args.host, username, not args.username)
                username = name
            elif method == "browser":
                print(style(BROWSER_HELP, DIM))
                hosts = {urlsplit(url).hostname or "" for url in (host, args.host)}
                with Spinner("Waiting for you to log in. Close the browser to cancel"):
                    token, host = log_in_with_browser(f"{host}/login/{tenant.id}", hosts)
                client, name = log_in_with_token(token, host)
            else:
                client, name = log_in_with_token(ask_token(host), host)
        except (BrowserError, BaseError, ApiResponseError) as exc:
            error(f"Could not log in: {describe_error(exc)}")
            method = None
            continue
        Settings(tenant.id, username, method).save()
        success(f"Logged in as {name}")
        return client, method


def log_out(client: codegrade.AuthenticatedClient) -> None:
    try:
        with Spinner("Logging out"):
            client.user.logout(LogoutUserData(token=client.token))
    except CodeGradeError as exc:
        if not is_logged_out(exc):
            warn(f"Could not log out: {describe_error(exc)}")


@contextmanager
def session(args: argparse.Namespace) -> Iterator[codegrade.AuthenticatedClient]:
    """Log in, and log out again at the end."""
    client, method = log_in(args)
    with client:
        try:
            yield client
        finally:
            # A pasted token belongs to the user's own browser, which should stay logged in.
            if method != "token":
                log_out(client)


def choose_course(client: codegrade.AuthenticatedClient) -> Any:
    with Spinner("Loading courses"):
        courses = list(client.course.get_all(page_size=50))
    if not courses:
        raise SystemExit("You are not enrolled in any courses.")
    courses.sort(key=lambda c: c.created_at, reverse=True)
    return select("Course", [Choice(c, c.name, f"{c.created_at:%b %Y}") for c in courses])


def choose_assignments(client: codegrade.AuthenticatedClient, course: Any) -> list[Any]:
    """Pick one assignment, or all of them."""
    with Spinner("Loading assignments"):
        assignments = list(client.course.get_assignments(course_id=course.id, page_size=50))
    if not assignments:
        warn(f"{course.name} has no assignments.")
        raise GoBack
    choices = [Choice([a], a.name) for a in assignments]
    if len(assignments) > 1:
        choices.insert(0, Choice(assignments, "Whole course", f"{len(assignments)} assignments"))
    return select("Assignment", choices)


def choose_export(client: codegrade.AuthenticatedClient) -> tuple[Any, list[Any], list[Part]]:
    """Walk through the course, assignment and parts prompts, with Esc going back one step."""
    course = assignments = None
    while True:
        if course is None:
            course = choose_course(client)
        try:
            if assignments is None:
                assignments = choose_assignments(client, course)
        except GoBack:
            course = None
            continue
        try:
            choices = [Choice(p, p.label, p.detail, selected=p.selected) for p in PARTS]
            parts = select_many("Export", choices)
            return course, assignments, parts
        except GoBack:
            assignments = None


@dataclass
class Result:
    """What happened to each part of one assignment."""

    saved: dict[str, list[Path]] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)

    @property
    def file_count(self) -> int:
        return sum(map(len, self.saved.values()))


def export_parts(exporter: AssignmentExporter, parts: list[Part], progress: str = "") -> Result:
    result = Result()
    for part in parts:
        try:
            with Spinner(progress + part.label):
                result.saved[part.label] = part.export(exporter)
        except Exception as exc:  # One broken part should not stop the others.
            if is_logged_out(exc):
                raise
            if is_missing(exc):
                reason = str(exc) if isinstance(exc, NotAvailable) else "not found"
                result.skipped[part.label] = reason
            else:
                result.failed[part.label] = describe_error(exc)
    return result


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'s' * (number != 1)}"


def _print_saved(file_count: int, directory: Path) -> None:
    print()
    if file_count:
        print(f"Saved {_count(file_count, 'file')} to {directory.resolve()}")
    else:
        print("Nothing was saved.")


def export_assignment(
    client: codegrade.AuthenticatedClient, assignment: Any, parts: list[Part], output: Path
) -> bool:
    """Export one assignment. Returns False if any part failed."""
    directory = output / f"codegrade-export-{folder_name(assignment)}"
    print()
    result = export_parts(AssignmentExporter(client, assignment.id, directory), parts)
    for label, files in result.saved.items():
        names = files[0].relative_to(directory) if len(files) == 1 else f"{len(files)} files"
        success(f"{label}: {names}")
    for label, reason in result.skipped.items():
        print(style(f"- {label}: {reason}", DIM))
    for label, reason in result.failed.items():
        error(f"{label}: {reason}")
    _print_saved(result.file_count, directory)
    return not result.failed


def export_course(
    client: codegrade.AuthenticatedClient,
    course: Any,
    assignments: list[Any],
    parts: list[Part],
    output: Path,
) -> bool:
    """Export every assignment into one course folder. Returns False if any part failed."""
    directory = output / f"codegrade-export-{folder_name(course)}"
    file_count, incomplete = 0, 0
    print()
    for number, assignment in enumerate(assignments, 1):
        exporter = AssignmentExporter(client, assignment.id, directory / folder_name(assignment))
        progress = f"[{number}/{len(assignments)}] {assignment.name}: "
        result = export_parts(exporter, parts, progress)
        file_count += result.file_count
        summary = f"{assignment.name}: {_count(result.file_count, 'file')}"
        if result.failed:
            incomplete += 1
            warn(summary)
            for label, reason in result.failed.items():
                error(f"  {label}: {reason}")
        else:
            success(summary)
    _print_saved(file_count, directory)
    if incomplete:
        warn(f"{_count(incomplete, 'assignment')} could not be exported completely.")
    return not incomplete


def run(args: argparse.Namespace) -> int:
    ok = True
    with session(args) as client:
        while True:
            course, assignments, parts = choose_export(client)
            if len(assignments) == 1:
                done = export_assignment(client, assignments[0], parts, args.output)
            else:
                done = export_course(client, course, assignments, parts, args.output)
            ok = ok and done
            print()
            if not confirm("Export something else?"):
                return 0 if ok else 1


def main() -> None:
    args = parse_args()
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("codegrade-exporter is interactive and needs a terminal.")
    setup()
    try:
        sys.exit(run(args))
    except GoBack:
        sys.exit(0)
    except (KeyboardInterrupt, EOFError):
        print()
        sys.exit(130)
    except CodeGradeError as exc:
        error(describe_error(exc))
        sys.exit(1)
