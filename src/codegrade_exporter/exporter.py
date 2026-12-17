"""Downloads the parts of an assignment and writes them to disk."""

from __future__ import annotations

import io
import json
import re
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

from codegrade import AuthenticatedClient
from codegrade.errors import ApiResponseError, HttpRequestError
from codegrade.models.base_error import BaseError
from codegrade.utils import to_dict

_WINDOWS_RESERVED = re.compile(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?")


class NotAvailable(Exception):
    """The assignment does not have the requested part."""


def describe_error(exc: BaseException) -> str:
    if isinstance(exc, BaseError):
        return exc.message
    if isinstance(exc, ApiResponseError):
        return f"CodeGrade returned HTTP {exc.response.status_code}"
    if isinstance(exc, HttpRequestError):
        return f"could not reach CodeGrade ({exc})"
    return str(exc) or type(exc).__name__


def safe_filename(name: str) -> str:
    """Make a name from the server safe to use as a single path component."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(". ")
    if not name:
        return "unnamed"
    return f"_{name}" if _WINDOWS_RESERVED.fullmatch(name) else name


def folder_name(item: Any) -> str:
    """Folder for a course or assignment. The id keeps items with the same name apart."""
    slug = re.sub(r"\W+", "-", item.name.lower()).strip("-")[:80]
    return f"{slug}-{item.id}" if slug else str(item.id)


def _unused_path(path: Path, taken: set[str]) -> Path:
    candidate, number = path, 2
    while str(candidate).lower() in taken:
        candidate = path.with_name(f"{path.stem} ({number}){path.suffix}")
        number += 1
    taken.add(str(candidate).lower())
    return candidate


def _description_suffix(content: bytes) -> str:
    if content.startswith(b"%PDF"):
        return ".pdf"
    return ".html" if content.lstrip().startswith(b"<") else ".md"


class AssignmentExporter:
    """Exports one assignment. Each ``export_*`` method returns the files it wrote."""

    def __init__(self, client: AuthenticatedClient, assignment_id: int, directory: Path) -> None:
        self._client = client
        self._id = assignment_id
        self._directory = directory

    @cached_property
    def _assignment(self) -> Any:
        return self._client.assignment.get(assignment_id=self._id)

    @cached_property
    def _auto_test(self) -> Any:
        auto_test_id = getattr(self._assignment, "auto_test_id", None)
        if auto_test_id is None:
            raise NotAvailable("no AutoTest configured")
        return self._client.auto_test.get(auto_test_id=auto_test_id)

    @cached_property
    def _submissions(self) -> list[Any]:
        """The user's own submissions, latest first."""
        user = self._client.user.get()
        submissions = self._client.assignment.get_submissions_by_user(
            assignment_id=self._id, user_id=user.id, page_size=50
        )
        # CodeGrade always counts group submissions as later than individual ones.
        return sorted(
            submissions, key=lambda s: (s.user.type == "group-user", s.created_at), reverse=True
        )

    def _write(self, path: Path, content: bytes) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def _write_json(self, name: str, data: Any) -> Path:
        text = json.dumps(to_dict(data), indent=2, ensure_ascii=False)
        return self._write(self._directory / name, text.encode())

    def export_settings(self) -> list[Path]:
        return [self._write_json("assignment.json", self._assignment)]

    def export_description(self) -> list[Path]:
        if not self._assignment.has_description:
            raise NotAvailable("no description")
        content = self._client.assignment.get_description(assignment_id=self._id)
        name = f"description{_description_suffix(content)}"
        return [self._write(self._directory / name, content)]

    def export_rubric(self) -> list[Path]:
        rows = list(self._client.assignment.get_rubric(assignment_id=self._id))
        if not rows:
            raise NotAvailable("no rubric")
        return [self._write_json("rubric.json", rows)]

    def export_auto_test(self) -> list[Path]:
        return [self._write_json("autotest.json", self._auto_test)]

    def export_fixtures(self) -> list[Path]:
        auto_test = self._auto_test
        if not auto_test.fixtures:
            raise NotAvailable("no fixtures")
        taken: set[str] = set()
        return [
            self._write(
                _unused_path(self._directory / "fixtures" / safe_filename(fixture.name), taken),
                self._client.auto_test.get_fixture(
                    auto_test_id=auto_test.id, fixture_id=int(fixture.id)
                ),
            )
            for fixture in auto_test.fixtures
        ]

    def export_template(self) -> list[Path]:
        tree = self._client.assignment.get_template(assignment_id=self._id).files
        # The root directory is only a container, so its contents go directly in template/.
        entries = getattr(tree, "entries", [tree] if tree else [])
        files = self._export_entries(entries, self._directory / "template", set())
        if not files:
            raise NotAvailable("no template files")
        return files

    def _export_entries(self, entries: Any, directory: Path, taken: set[str]) -> list[Path]:
        written = []
        for entry in entries:
            path = _unused_path(directory / safe_filename(entry.name), taken)
            if hasattr(entry, "entries"):
                written += self._export_entries(entry.entries, path, taken)
            else:
                content = self._client.assignment.get_template_file(
                    assignment_id=self._id, file_id=entry.id
                )
                written.append(self._write(path, content))
        return written

    def export_latest_submission(self) -> list[Path]:
        if not self._submissions:
            raise NotAvailable("nothing submitted")
        return self._export_submission(self._submissions[0])

    def export_older_submissions(self) -> list[Path]:
        older = self._submissions[1:]
        if not older:
            raise NotAvailable("no older attempts")
        return [path for submission in older for path in self._export_submission(submission)]

    def _export_submission(self, submission: Any) -> list[Path]:
        # CodeGrade makes a temporary zip, which it deletes once it has been downloaded.
        archive = self._client.submission.get(
            submission_id=submission.id, type="zip", owner="student"
        )
        content = self._client.file.download(filename=archive.name)
        name = f"{submission.created_at:%Y-%m-%d-%H%M}-{submission.id}"
        return self._extract(content, self._directory / "submissions" / name)

    def _extract(self, content: bytes, directory: Path) -> list[Path]:
        written, taken = [], set()
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            for entry in archive.infolist():
                if entry.is_dir():
                    continue
                parts = [safe_filename(part) for part in entry.filename.split("/") if part]
                path = _unused_path(directory.joinpath(*parts), taken)
                written.append(self._write(path, archive.read(entry)))
        return written


@dataclass(frozen=True)
class Part:
    label: str
    detail: str
    export: Callable[[AssignmentExporter], list[Path]]
    selected: bool = True


PARTS = (
    Part("Settings", "deadlines, limits and other options", AssignmentExporter.export_settings),
    Part("Description", "the text students see", AssignmentExporter.export_description),
    Part("Rubric", "categories, items and points", AssignmentExporter.export_rubric),
    Part("AutoTest", "setup scripts, steps and weights", AssignmentExporter.export_auto_test),
    Part("Fixtures", "files uploaded to the AutoTest", AssignmentExporter.export_fixtures),
    Part("Template", "starter files given to students", AssignmentExporter.export_template),
    Part(
        "My submission",
        "the files you last handed in",
        AssignmentExporter.export_latest_submission,
    ),
    Part(
        "Older attempts",
        "everything you handed in before that",
        AssignmentExporter.export_older_submissions,
        selected=False,
    ),
)


def _status(exc: Exception) -> int | None:
    return getattr(getattr(exc, "response", None), "status_code", None)


def is_missing(exc: Exception) -> bool:
    """Whether an error means the part does not exist, as opposed to a failed download."""
    return isinstance(exc, NotAvailable) or _status(exc) == 404


def is_logged_out(exc: Exception) -> bool:
    return _status(exc) == 401
