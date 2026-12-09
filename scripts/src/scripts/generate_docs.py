from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

import typer

REPO_ROOT = Path(__file__).resolve().parents[3]
VALUES_SAMPLE = REPO_ROOT / "boatyard.values.sample.yml"
SETTINGS_ROOT = REPO_ROOT / "images"
SCORE_ROOT = REPO_ROOT / "deploy" / "score"
OUTPUT_PAGE = REPO_ROOT / "docs" / "Deployment" / "configuration.md"
SAMPLE_NAME = "boatyard.values.sample.yml"
ANNOTATION_MARKER = "# @docs:"
EXCLUDED_DIR_NAMES = frozenset({"__pycache__", ".venv", "build", "node_modules"})
ENV_TABLE_HEADER = ("| Env var | Type | Default | Required | Description |", "|---|---|---|---|---|")
KEY_TABLE_HEADER = ("| Key | Type | Default | Required | Description |", "|---|---|---|---|---|")
# ${VAR:?err} marks a required slot, ${VAR:-default} an optional one, and a bare ${VAR} must resolve
SLOT_PATTERN = re.compile(r"(?<!\$)\$\{([A-Z][A-Z0-9_]*)(:[^{}]*)?\}")
KEY_PATTERN = re.compile(r"^( *)([A-Za-z_][A-Za-z0-9_.-]*) *:")
COMMENTED_KEY_PATTERN = re.compile(r"^( *)# *([A-Za-z_][A-Za-z0-9_.-]*) *:")
# Boatyard mints these slots from the public face and the image pin; the values file refuses them as hand-set keys
MINTED_PUBLIC_SLOTS = (
    "PUBLIC_HOST",
    "PUBLIC_SCHEME",
    "PUBLIC_PORT",
    "PUBLIC_URL_PATH",
    "PUBLIC_URL",
    "EDGE_BASE_URL",
    "BOATYARD_BARRIER_IMAGE",
)
MINTED_SLOT_TYPES = {"PUBLIC_URL": "URL", "EDGE_BASE_URL": "URL"}
MINTED_SLOT_DESCRIPTIONS = {
    "PUBLIC_URL": (
        "Public base URL boatyard mints from public_host and public_scheme; the auth values and the public services reference it"
    ),
    "EDGE_BASE_URL": "Internal gateway base URL boatyard mints for the edge services",
}
CONCERN_RULES = (
    ("Object storage", ("S3_",)),
    ("Tunnel", ("NGROK_",)),
    ("GPU orchestration", ("GPU_", "PINNED_", "COMPOSE_PROJECT_NAME")),
    ("Leases", ("LEASE_",)),
    ("Postgres", ("POSTGRES_", "DATABASE_")),
    ("Authentication", ("AUTH_", "KEYCLOAK_", "SEED_TEST_USERS")),
    ("Telemetry", ("DEPLOYMENT_ENVIRONMENT",)),
)
TYPE_NAMES = {"str": "string", "int": "integer", "bool": "boolean", "AnyHttpUrl": "URL"}

app = typer.Typer(add_completion=False, pretty_exceptions_show_locals=False)


@dataclass(frozen=True)
class ValuesEntry:
    key_path: str
    env_name: str
    required: bool
    value_type: str
    default: str
    description: str
    ignored: bool


@dataclass(frozen=True)
class SettingsField:
    service: str
    env_name: str
    value_type: str
    default: str
    required: bool
    description: str


@dataclass(frozen=True)
class SlotReference:
    name: str
    required: bool
    default: str
    files: tuple[str, ...]


@app.command()
def generate() -> None:
    values_entries, sample_offenders = parse_values_sample()
    settings_fields, settings_offenders = parse_settings_fields()
    if sample_offenders or settings_offenders:
        refuse("the values sample and the settings modules failed to parse", [*sample_offenders, *settings_offenders])
    references = collect_slot_references()
    check_membership(values_entries, references)
    page = render_page(values_entries, settings_fields, references)
    OUTPUT_PAGE.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PAGE.write_text(page, encoding="utf-8")
    print(f"Wrote {OUTPUT_PAGE.relative_to(REPO_ROOT).as_posix()}")


def parse_values_sample() -> tuple[list[ValuesEntry], list[str]]:
    entries: list[ValuesEntry] = []
    offenders: list[str] = []
    stack: list[tuple[int, str]] = []
    pending: tuple[int, str] | None = None
    lines = VALUES_SAMPLE.read_text(encoding="utf-8").splitlines()
    for line_number, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped.startswith(ANNOTATION_MARKER):
            pending = (line_number, stripped[len(ANNOTATION_MARKER) :].strip())
            continue
        is_comment = line.lstrip().startswith("#")
        key_match = KEY_PATTERN.match(line) or COMMENTED_KEY_PATTERN.match(line)
        # A commented key line counts only while an annotation waits for it
        if key_match is None or (is_comment and pending is None):
            continue
        indent = len(key_match.group(1))
        key = key_match.group(2)
        while stack and stack[-1][0] >= indent:
            stack.pop()
        key_path = ".".join([name for _indent, name in stack] + [key])
        # The values container is structural; every other live key must carry an annotation
        if pending is None and key != "values":
            offenders.append(
                f"{SAMPLE_NAME}: line {line_number}: key {key_path} carries no {ANNOTATION_MARKER} annotation"
            )
        if pending is None:
            stack.append((indent, key))
            continue
        outcome = build_values_entry(pending, key_path)
        pending = None
        if isinstance(outcome, str):
            offenders.append(outcome)
        if not isinstance(outcome, str):
            entries.append(outcome)
        if not is_comment:
            stack.append((indent, key))
    return entries, offenders


def parse_settings_fields() -> tuple[list[SettingsField], list[str]]:
    fields: list[SettingsField] = []
    offenders: list[str] = []
    for source_directory in sorted(SETTINGS_ROOT.glob("*/src")):
        for path in sorted(source_directory.rglob("*.py")):
            if any(part in EXCLUDED_DIR_NAMES for part in path.parts):
                continue
            service = path.relative_to(SETTINGS_ROOT).parts[0]
            site = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                is_settings_class = any(
                    (isinstance(base, ast.Name) and base.id == "BaseSettings")
                    or (isinstance(base, ast.Attribute) and base.attr == "BaseSettings")
                    for base in node.bases
                )
                if not is_settings_class:
                    continue
                class_fields, class_offenders = parse_settings_class(node, f"{site}:{node.name}", service)
                fields.extend(class_fields)
                offenders.extend(class_offenders)
    if not fields and not offenders:
        offenders.append("no BaseSettings subclass was found under images/*/src")
    return fields, offenders


def collect_slot_references() -> dict[str, SlotReference]:
    references: dict[str, SlotReference] = {}
    for path in sorted(SCORE_ROOT.rglob("*.yaml")):
        relative = path.relative_to(REPO_ROOT).as_posix()
        for match in SLOT_PATTERN.finditer(path.read_text(encoding="utf-8")):
            name = match.group(1)
            spell = match.group(2)
            required = spell is None or spell.startswith(":?")
            default = spell[2:] if spell is not None and spell.startswith(":-") else ""
            existing = references.get(name)
            if existing is None:
                references[name] = SlotReference(name=name, required=required, default=default, files=(relative,))
                continue
            files = existing.files if relative in existing.files else (*existing.files, relative)
            references[name] = SlotReference(
                name=name,
                required=existing.required or required,
                default=existing.default or default,
                files=files,
            )
    return references


def check_membership(values_entries: list[ValuesEntry], references: dict[str, SlotReference]) -> None:
    offenders: list[str] = []
    annotated = {entry.env_name for entry in values_entries}
    for name in sorted(references):
        if name in annotated or is_minted(name):
            continue
        reference = references[name]
        offenders.append(
            f"{name} is interpolated in {', '.join(reference.files)} but carries no {ANNOTATION_MARKER} annotation and is not a minted slot"
        )
    for entry in values_entries:
        # Top-level keys and ignored keys are exempt from the must-be-referenced direction
        if entry.ignored or "." not in entry.key_path or entry.env_name in references:
            continue
        offenders.append(
            f"{SAMPLE_NAME}: {entry.key_path} is annotated but no score file interpolates ${{{entry.env_name}}}"
        )
    if not offenders:
        return
    refuse("the values surface and the score files disagree", offenders)


def render_page(
    values_entries: list[ValuesEntry],
    settings_fields: list[SettingsField],
    references: dict[str, SlotReference],
) -> str:
    lines: list[str] = [
        "# Configuration reference",
        "",
        "> [!IMPORTANT]",
        "> This page is generated by `uv run generate-docs`; never edit it by hand. Regeneration overwrites manual edits.",
        "> The sources are `boatyard.values.sample.yml` for the deployment values, the settings modules under `images/` for the service environment, and `deploy/score/` for the cross-checks.",
        "",
        "A deployment is configured on two surfaces. The deployment values are the keys you set in `boatyard.values.yaml`; the per-service environment is the variables each service reads. The stack wires the second from the first and from its internal service mesh.",
        "",
        "## Deployment values",
        "",
        "Copy `boatyard.values.sample.yml` to `boatyard.values.yaml` and fill the values. A values key no selected bundle consumes is refused, so when you drop a bundle from `bundles:`, drop that bundle's keys from `values:` too.",
        "",
    ]
    lines.append("### Top-level keys")
    lines.append("")
    lines.extend(KEY_TABLE_HEADER)
    for entry in [entry for entry in values_entries if "." not in entry.key_path and not entry.ignored]:
        lines.append(
            render_row((
                entry.env_name,
                entry.value_type,
                entry.default,
                required_text(entry.required),
                entry.description,
            ))
        )
    lines.append("")
    annotated = {entry.env_name for entry in values_entries}
    lines.append("### Minted values")
    lines.append("")
    lines.append(
        "Boatyard mints these slots at `up` from the public face and the working tree. Hand-setting them in `values:` is refused."
    )
    lines.append("")
    lines.extend(ENV_TABLE_HEADER)
    for name in sorted(name for name in references if is_minted(name) and name not in annotated):
        reference = references[name]
        value_type = "image tag" if name.endswith("_SHA") else MINTED_SLOT_TYPES.get(name, "string")
        description = (
            f"Image tag boatyard resolves from the {name.removesuffix('_SHA').lower().replace('_', '-')} build context"
            if name.endswith("_SHA")
            else MINTED_SLOT_DESCRIPTIONS.get(name, "Minted by boatyard at `up`")
        )
        lines.append(
            render_row((name, value_type, reference.default or "-", required_text(reference.required), description))
        )
    lines.append("")
    surface = [entry for entry in values_entries if "." in entry.key_path and not entry.ignored]
    groups: list[tuple[str, list[ValuesEntry]]] = []
    classified: set[str] = set()
    for concern, patterns in CONCERN_RULES:
        matched = [
            entry
            for entry in surface
            if entry.env_name not in classified
            and any(entry.env_name == pattern or entry.env_name.startswith(pattern) for pattern in patterns)
        ]
        if not matched:
            continue
        groups.append((concern, matched))
        classified.update(entry.env_name for entry in matched)
    unclassified = [entry for entry in surface if entry.env_name not in classified]
    if unclassified:
        refuse(
            "annotated values keys match no concern group",
            [f"{SAMPLE_NAME}: {entry.key_path} matches no concern rule in generate_docs.py" for entry in unclassified],
        )
    for concern, matched in groups:
        lines.append(f"### {concern}")
        lines.append("")
        lines.extend(ENV_TABLE_HEADER)
        for entry in matched:
            lines.append(
                render_row((
                    entry.env_name,
                    entry.value_type,
                    entry.default,
                    required_text(entry.required),
                    entry.description,
                ))
            )
        lines.append("")
    lines.append("## Per-service environment")
    lines.append("")
    lines.append(
        "Each service reads its environment and validates it at boot through a pydantic settings class, so the type, default, "
        "and required flag below are the service's own contract. A boatyard deployment wires every variable from the "
        "deployment values above and the internal service mesh; tune the ones that trace back to a deployment value "
        "through `boatyard.values.yaml`."
    )
    lines.append("")
    for service in sorted({field.service for field in settings_fields}):
        lines.append(f"### {service}")
        lines.append("")
        lines.extend(ENV_TABLE_HEADER)
        for field in [field for field in settings_fields if field.service == service]:
            lines.append(
                render_row((
                    field.env_name,
                    field.value_type,
                    field.default,
                    required_text(field.required),
                    field.description,
                ))
            )
        lines.append("")
    return "\n".join(lines) + "\n"


def parse_settings_class(class_node: ast.ClassDef, site: str, service: str) -> tuple[list[SettingsField], list[str]]:
    fields: list[SettingsField] = []
    offenders: list[str] = []
    for statement in class_node.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if not isinstance(statement, ast.AnnAssign):
            continue
        target = statement.target
        if not isinstance(target, ast.Name) or target.id == "model_config":
            continue
        call = statement.value
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "Field"):
            offenders.append(f"{site}: {target.id} does not call Field() with a description")
            continue
        keywords = {keyword.arg: keyword.value for keyword in call.keywords if keyword.arg is not None}
        description = str_literal(keywords.get("description"))
        if description is None:
            offenders.append(f"{site}: {target.id} description is missing or not a string literal")
            continue
        alias_node = keywords.get("validation_alias")
        if alias_node is not None and str_literal(alias_node) is None:
            offenders.append(f"{site}: {target.id} validation_alias is not a string literal")
            continue
        alias = str_literal(alias_node)
        default_node = keywords.get("default")
        default = render_default(default_node)
        if default is None:
            offenders.append(f"{site}: {target.id} default is not a literal")
            continue
        fields.append(
            SettingsField(
                service=service,
                env_name=alias if alias is not None else target.id.upper(),
                value_type=render_type(statement.annotation),
                default=default,
                required=default_node is None,
                description=description,
            )
        )
    return fields, offenders


def build_values_entry(pending: tuple[int, str], key_path: str) -> ValuesEntry | str:
    line_number, payload = pending
    env_name = key_path.rsplit(".", 1)[-1]
    if payload == "ignore":
        return ValuesEntry(
            key_path=key_path,
            env_name=env_name,
            required=False,
            value_type="",
            default="",
            description="",
            ignored=True,
        )
    parts = [part.strip() for part in payload.split("|", 3)]
    if len(parts) != 4:
        return f"{SAMPLE_NAME}: line {line_number}: the annotation needs required | type | default | description"
    required_mode, value_type, default, description = parts
    if required_mode not in ("required", "optional"):
        return f"{SAMPLE_NAME}: line {line_number}: required must be required or optional, not {required_mode!r}"
    if not value_type or not description:
        return f"{SAMPLE_NAME}: line {line_number}: the annotation needs a type and a description"
    return ValuesEntry(
        key_path=key_path,
        env_name=env_name,
        required=required_mode == "required",
        value_type=value_type,
        default=default,
        description=description,
        ignored=False,
    )


def str_literal(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def render_default(node: ast.expr | None) -> str | None:
    if node is None:
        return "-"
    if not isinstance(node, ast.Constant):
        return None
    value = node.value
    if value is None:
        return "unset"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, str)):
        return str(value)
    return None


def render_type(node: ast.expr) -> str:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr) and is_none_literal(node.right):
        return render_type(node.left)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return f"{render_type(node.left)} or {render_type(node.right)}"
    if isinstance(node, ast.Name):
        return TYPE_NAMES.get(node.id, node.id)
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and node.value.id == "Literal":
        elements = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
        return " or ".join(str(element.value) for element in elements if isinstance(element, ast.Constant))
    return ast.unparse(node)


def is_none_literal(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def render_row(cells: tuple[str, str, str, str, str]) -> str:
    escaped = tuple(cell.replace("|", "\\|") for cell in cells)
    return f"| `{escaped[0]}` | {escaped[1]} | {escaped[2]} | {escaped[3]} | {escaped[4]} |"


def required_text(required: bool) -> str:
    return "required" if required else "optional"


def is_minted(name: str) -> bool:
    return name in MINTED_PUBLIC_SLOTS or name.endswith("_SHA")


def refuse(headline: str, offenders: list[str]) -> None:
    typer.echo(f"generate-docs: {headline}", err=True)
    for offender in offenders:
        typer.echo(f"  {offender}", err=True)
    raise typer.Exit(1)


if __name__ == "__main__":
    app()
