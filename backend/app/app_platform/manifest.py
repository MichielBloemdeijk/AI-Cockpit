"""The `cockpit-app.v1` manifest: everything the platform knows about an app.

A package is a folder with `cockpit-app.json` at its root. Nothing about an app
is inferred from its code; the manifest is validated completely at install time
and stored with the installed version.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
import re
from typing import Any, Literal

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

MANIFEST_FILE = "cockpit-app.json"
SLUG_PATTERN = r"^[a-z][a-z0-9-]{1,47}$"
NAME_PATTERN = r"^[a-z][a-z0-9_]{0,47}$"
FIELD_PATTERN = r"^[a-z_][a-z0-9_]{0,63}$"
WORKFLOW_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"
FUNCTION_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"
# Another app's collection ("recipes.recipe") or a system collection ("system.tasks").
GRANT_PATTERN = r"^[a-z][a-z0-9-]{1,47}\.[a-z][a-z0-9_]{0,47}$"
SYSTEM_COLLECTIONS = ("system.tasks", "system.results", "system.conversations")
# A host name, or "*." and a domain for every subdomain of it.
DEVICE_GRANTS = {"camera", "files"}
HOST_PATTERN = r"^(\*\.)?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$"


class ManifestError(ValueError):
    """The package or its manifest is not installable."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UiSpec(_Strict):
    entry: str = Field(min_length=1, max_length=255)


class CollectionSpec(_Strict):
    schema_path: str = Field(alias="schema", min_length=1, max_length=255)
    indexes: list[str] = Field(default_factory=list, max_length=16)
    # Workflows may publish their results as records of this collection.
    result_type: bool = False

    @field_validator("indexes")
    @classmethod
    def index_fields_are_plain_names(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)) or not all(re.fullmatch(FIELD_PATTERN, value) for value in values):
            raise ValueError("Indexes must be unique top-level field names")
        return values


class GrantSpec(_Strict):
    """Other apps' collections this app may read, or read and write, and its network hosts."""
    read: list[str] = Field(default_factory=list, max_length=32)
    write: list[str] = Field(default_factory=list, max_length=32)
    # Hosts the app's functions may fetch from.
    network: list[str] = Field(default_factory=list, max_length=32)
    # Secrets the owner sets in Settings that the app's functions may read.
    secrets: list[str] = Field(default_factory=list, max_length=16)
    # What the app's UI may ask the Cockpit page for (plan 20): "camera" (scan a barcode, take a photo)
    # and "files" (pick photos or files).
    device: list[str] = Field(default_factory=list, max_length=2)
    # The app's functions may have pictures generated (`cockpit.images.generate`, plan 23).
    images: bool = False

    @field_validator("read", "write")
    @classmethod
    def collections_are_qualified(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)) or not all(
                re.fullmatch(GRANT_PATTERN, value)
                and (not value.startswith("system.") or value in SYSTEM_COLLECTIONS) for value in values):
            raise ValueError("Data grants name other apps' collections as \"<app>.<collection>\", "
                             "or \"system.tasks\", \"system.results\" or \"system.conversations\"")
        return values

    @field_validator("write")
    @classmethod
    def system_data_is_read_only(cls, values: list[str]) -> list[str]:
        if any(value.startswith("system.") for value in values):
            raise ValueError("System collections are read-only; grant them under read")
        return values

    @field_validator("secrets")
    @classmethod
    def secret_names_are_plain(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)) or not all(re.fullmatch(NAME_PATTERN, value) for value in values):
            raise ValueError("Secret names are unique lowercase identifiers, such as api_key")
        return values

    def readable(self) -> set[str]:
        return set(self.read) | set(self.write)

    @field_validator("device")
    @classmethod
    def device_is_known(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)) or not set(values) <= DEVICE_GRANTS:
            raise ValueError('Device grants are "camera" and "files"')
        return values

    @field_validator("network")
    @classmethod
    def hosts_are_names(cls, values: list[str]) -> list[str]:
        if not all(re.fullmatch(HOST_PATTERN, value) for value in values):
            raise ValueError("Network grants are lowercase host names, optionally starting with '*.'")
        return values


class FilesSpec(_Strict):
    quota_mb: int = Field(default=100, ge=1, le=2048)


class HttpTrigger(_Strict):
    """The app's UI may call the function (Jarvis may call any function)."""
    http: Literal["POST"]


class ScheduleTrigger(_Strict):
    schedule: str = Field(min_length=1, max_length=120)

    @field_validator("schedule")
    @classmethod
    def schedule_parses(cls, value: str) -> str:
        from app.app_platform.cron import CronError, parse
        try:
            parse(value)
        except CronError as exc:
            raise ValueError(f"Invalid schedule {value!r}: {exc}") from exc
        return value


class EventTrigger(_Strict):
    event: Literal["record_changed", "file_changed"]
    # record_changed: the collection to watch (required): the app's own, or another
    # app's one it has a grant for ("recipes.recipe").
    collection: str | None = None
    # file_changed: only files whose name starts with this.
    prefix: str | None = Field(default=None, max_length=200)


class FunctionSpec(_Strict):
    file: str = Field(min_length=1, max_length=255)
    trigger: HttpTrigger | ScheduleTrigger | EventTrigger | None = None
    timeout_seconds: int = Field(default=30, ge=1, le=300)
    description: str = Field(default="", max_length=500)
    # "external": it sends or changes something outside Cockpit (mail, events). Jarvis asks first.
    effect: Literal["none", "external"] = "none"


class OAuthSpec(_Strict):
    """The account the app's functions act for; the owner signs in once in Settings."""
    provider: Literal["google"]
    scopes: list[str] = Field(min_length=1, max_length=20)

    @field_validator("scopes")
    @classmethod
    def scopes_are_urls(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)) or not all(
                re.fullmatch(r"https://www\.googleapis\.com/auth/[a-z0-9._/-]{1,120}", value) for value in values):
            raise ValueError("Google scopes are unique https://www.googleapis.com/auth/... URLs")
        return values


class SeedSpec(_Strict):
    """Data the app comes with, loaded once into empty collections (`seeding.py`)."""
    name: str = Field(pattern=NAME_PATTERN)
    function: str
    input: Any = None
    collections: list[str] = Field(min_length=1, max_length=16)
    # {name in the app's file store: file in the package's seed/ folder}
    files: dict[str, str] = Field(default_factory=dict, max_length=10)


class JarvisSpec(_Strict):
    summary: str = Field(default="", max_length=500)
    tools: list[str] = Field(default_factory=list)


class AppManifest(_Strict):
    schema_id: Literal["cockpit-app.v1"] = Field(alias="schema")
    slug: str = Field(pattern=SLUG_PATTERN)
    title: str = Field(min_length=1, max_length=120)
    version: int = Field(ge=1)
    description: str = Field(default="", max_length=1000)
    ui: UiSpec
    collections: dict[str, CollectionSpec] = Field(default_factory=dict)
    files: FilesSpec | None = None
    functions: dict[str, FunctionSpec] = Field(default_factory=dict, max_length=32)
    grants: GrantSpec = Field(default_factory=GrantSpec)
    jarvis: JarvisSpec = Field(default_factory=JarvisSpec)
    oauth: OAuthSpec | None = None
    seed: list[SeedSpec] = Field(default_factory=list, max_length=4)
    # Ids of the workflows in workflows/<id>/, which publish into result collections.
    workflows: list[str] = Field(default_factory=list, max_length=16)

    @field_validator("workflows")
    @classmethod
    def workflow_ids_are_plain(cls, values: list[str]) -> list[str]:
        if len(values) != len(set(values)) or not all(re.fullmatch(WORKFLOW_PATTERN, value) for value in values):
            raise ValueError("Workflows are unique lowercase identifiers")
        return values

    @field_validator("slug")
    @classmethod
    def slug_is_not_reserved(cls, value: str) -> str:
        if value == "system":
            raise ValueError("The slug 'system' is reserved for Cockpit's own collections")
        return value

    @field_validator("functions")
    @classmethod
    def function_names_are_plain(cls, values: dict[str, FunctionSpec]) -> dict[str, FunctionSpec]:
        if not all(re.fullmatch(FUNCTION_PATTERN, name) for name in values):
            raise ValueError("Function names must be lowercase identifiers")
        return values

    @field_validator("collections")
    @classmethod
    def collection_names_are_plain(cls, values: dict[str, CollectionSpec]) -> dict[str, CollectionSpec]:
        if not all(re.fullmatch(NAME_PATTERN, name) for name in values):
            raise ValueError("Collection names must be lowercase identifiers")
        return values


def _inside(root: Path, relative: str) -> Path:
    candidate = (root / relative).resolve()
    if not candidate.is_relative_to(root.resolve()):
        raise ManifestError(f"Path escapes the package: {relative}")
    return candidate


def load_package(root: Path) -> tuple[AppManifest, dict[str, dict[str, Any]]]:
    """Validate a package folder; returns the manifest and each collection's JSON Schema.

    Its workflows are validated too; `package_workflows` returns their identities.
    """
    manifest_path = root / MANIFEST_FILE
    if not manifest_path.is_file():
        raise ManifestError(f"Package has no {MANIFEST_FILE}")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"{MANIFEST_FILE} is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ManifestError(f"{MANIFEST_FILE} must be an object")
    try:
        manifest = AppManifest.model_validate(raw)
    except ValidationError as exc:
        raise ManifestError(f"Invalid manifest: {exc.errors(include_url=False)}") from exc

    own = [grant for grant in manifest.grants.readable() if grant.split(".", 1)[0] == manifest.slug]
    if own:
        raise ManifestError(f"Grants name the app's own collections ({', '.join(sorted(own))}); use their plain names")

    entry = _inside(root, manifest.ui.entry)
    if not entry.is_file() or not entry.is_relative_to((root / "ui").resolve()):
        raise ManifestError("ui.entry must be an existing file inside ui/")

    schemas: dict[str, dict[str, Any]] = {}
    for name, spec in manifest.collections.items():
        schema_file = _inside(root, spec.schema_path)
        try:
            schema = json.loads(schema_file.read_text(encoding="utf-8"))
            Draft202012Validator.check_schema(schema)
        except (OSError, json.JSONDecodeError, SchemaError) as exc:
            raise ManifestError(f"Collection {name} has an invalid schema: {exc}") from exc
        if schema.get("type") != "object":
            raise ManifestError(f"Collection {name} schema must describe an object")
        properties = schema.get("properties") or {}
        missing = [field for field in spec.indexes if field not in properties]
        if missing:
            raise ManifestError(f"Collection {name} indexes unknown fields: {', '.join(missing)}")
        if spec.result_type and ((properties.get("title") or {}).get("type") != "string"
                                 or "title" not in (schema.get("required") or [])):
            raise ManifestError(f"Result collection {name} must require a string title")
        schemas[name] = schema
    for name, spec in manifest.functions.items():
        _check_function(root, manifest, name, spec)
    _check_seeds(root, manifest)
    package_workflows(root, manifest)
    folders = root / "workflows"
    unlisted = sorted(folder.name for folder in folders.iterdir() if folder.is_dir()
                      and folder.name not in manifest.workflows) if folders.is_dir() else []
    if unlisted:
        raise ManifestError(f"workflows/{', workflows/'.join(unlisted)} is not listed in the manifest's \"workflows\"; "
                            "list it to enable it, or remove the folder")
    return manifest, schemas


def _check_function(root: Path, manifest: AppManifest, name: str, spec: FunctionSpec) -> None:
    """The file exists in functions/ and defines `def handle(input, cockpit)`; it is parsed, never run."""
    path = _inside(root, spec.file)
    if path.suffix != ".py" or not path.is_file() or not path.is_relative_to((root / "functions").resolve()):
        raise ManifestError(f"Function {name}: file must be an existing .py file inside functions/")
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=spec.file)
    except (SyntaxError, UnicodeDecodeError, ValueError) as exc:
        raise ManifestError(f"Function {name}: {spec.file} does not parse: {exc}") from exc
    handlers = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == "handle"]
    if not handlers:
        raise ManifestError(f"Function {name}: {spec.file} must define handle(input, cockpit)")
    if isinstance(handlers[-1], ast.AsyncFunctionDef):
        raise ManifestError(f"Function {name}: handle must be a plain def, not async")
    if len(handlers[-1].args.args) != 2:
        raise ManifestError(f"Function {name}: handle takes exactly two arguments (input, cockpit)")
    trigger = spec.trigger
    if isinstance(trigger, EventTrigger):
        watched = trigger.collection or ""
        shared = "." in watched and not watched.startswith("system.") and watched in manifest.grants.readable()
        if trigger.event == "record_changed" and watched not in manifest.collections and not shared:
            raise ManifestError(f"Function {name}: record_changed needs one of the app's collections, "
                                "or another app's collection it has a grant for")
        if trigger.event == "file_changed" and (manifest.files is None or trigger.collection is not None):
            raise ManifestError(f"Function {name}: file_changed needs a files section and takes no collection")


def _check_seeds(root: Path, manifest: AppManifest) -> None:
    if len({spec.name for spec in manifest.seed}) != len(manifest.seed):
        raise ManifestError("Seed names must be unique")
    for spec in manifest.seed:
        function = manifest.functions.get(spec.function)
        if function is None or function.effect == "external":
            raise ManifestError(f"Seed {spec.name}: function must be one of the app's functions without an external effect")
        unknown = [name for name in spec.collections if name not in manifest.collections]
        if unknown:
            raise ManifestError(f"Seed {spec.name}: the app has no collection {', '.join(unknown)}")
        if spec.files and manifest.files is None:
            raise ManifestError(f"Seed {spec.name}: files need a files section in the manifest")
        for stored, packaged in spec.files.items():
            path = _inside(root, packaged)
            if not re.fullmatch(r"seed/[A-Za-z0-9_][A-Za-z0-9_.-]{0,120}", stored):
                raise ManifestError(f"Seed {spec.name}: store files as seed/<name>")
            if not path.is_file() or not path.is_relative_to((root / "seed").resolve()):
                raise ManifestError(f"Seed {spec.name}: {packaged} must be an existing file inside seed/")


def package_workflows(root: Path, manifest: AppManifest) -> dict[str, dict[str, Any]]:
    """Validate the package's workflows; returns {id: {"version", "digest"}}."""
    from app.services.tasks.workflows import load_package_workflow

    results = tuple(name for name, spec in manifest.collections.items() if spec.result_type)
    definitions: dict[str, dict[str, Any]] = {}
    for workflow_id in manifest.workflows:
        try:
            loaded = load_package_workflow(_inside(root, f"workflows/{workflow_id}"), workflow_id,
                                           app=manifest.slug, result_collections=results)
        except (ValueError, OSError) as exc:
            raise ManifestError(f"Workflow {workflow_id} is invalid: {exc}") from exc
        definitions[workflow_id] = {"version": loaded.version, "digest": loaded.digest}
    return definitions


def compatibility_problems(old: dict[str, dict[str, Any]], new: dict[str, dict[str, Any]]) -> list[str]:
    """Changes that would invalidate records already stored under the old schemas.

    A collection may gain optional fields. It may not disappear, lose a field,
    change a field's type, or require a field the old schema did not require.
    """
    problems: list[str] = []
    for name, old_schema in old.items():
        new_schema = new.get(name)
        if new_schema is None:
            problems.append(f"collection {name} was removed")
            continue
        old_props = old_schema.get("properties") or {}
        new_props = new_schema.get("properties") or {}
        for field, definition in old_props.items():
            if field not in new_props:
                problems.append(f"{name}.{field} was removed")
            elif (definition or {}).get("type") != (new_props[field] or {}).get("type"):
                problems.append(f"{name}.{field} changed type")
        added_required = set(new_schema.get("required") or []) - set(old_schema.get("required") or [])
        problems.extend(f"{name}.{field} became required" for field in sorted(added_required))
    return problems
