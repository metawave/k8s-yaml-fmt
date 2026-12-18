#!/usr/bin/env python3
"""Check stable Kubernetes OpenAPI kinds against SPEC_ORDERS and k8s_ignored_kinds.yaml."""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from ruamel.yaml import YAML

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from k8s_yaml_fmt import SPEC_ORDERS  # noqa: E402

K8S_RELEASES_LATEST_URL = "https://api.github.com/repos/kubernetes/kubernetes/releases/latest"
K8S_SWAGGER_URL_TEMPLATE = (
    "https://raw.githubusercontent.com/kubernetes/kubernetes/{tag}/api/openapi-spec/swagger.json"
)
DEFAULT_IGNORE_FILE = REPO_ROOT / "k8s_ignored_kinds.yaml"
STABLE_VERSION_RE = re.compile(r"^v(\d+)$")
ISSUE_MARKER = "<!-- k8s-kinds-check -->"

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_ERROR = 2


@dataclass(frozen=True)
class KindInfo:
    """Stable Kubernetes resource metadata extracted from OpenAPI definitions."""

    kind: str
    api_version: str
    top_level_fields: list[str]
    spec_fields: list[str]


@dataclass(frozen=True)
class IgnoreConfig:
    """Versioned ignore rules for non-declarative Kubernetes kinds."""

    kinds: dict[str, str]
    suffixes: tuple[str, ...]

    def is_ignored(self, kind: str) -> bool:
        return kind in self.kinds or (bool(self.suffixes) and kind.endswith(self.suffixes))


@dataclass(frozen=True)
class CheckResult:
    """Comparison result between Kubernetes OpenAPI definitions and local configuration."""

    release_tag: str
    total_stable_kinds: int
    supported_count: int
    ignored_count: int
    uncategorized_kinds: list[KindInfo]
    missing_spec_fields: dict[str, list[str]]


def _http_get_json(url: str, timeout: int = 30) -> dict:
    headers = {
        "Accept": "application/json",
        "User-Agent": "k8s-yaml-fmt-check-k8s-kinds",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"

    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_latest_release_tag(timeout: int = 30) -> str:
    """Return the tag name of the latest stable kubernetes/kubernetes release."""
    payload = _http_get_json(K8S_RELEASES_LATEST_URL, timeout=timeout)
    tag = payload.get("tag_name")
    if not isinstance(tag, str) or not tag:
        raise ValueError("GitHub releases API response did not contain a valid tag_name")
    return tag


def fetch_swagger(tag: str, timeout: int = 60) -> dict:
    """Download api/openapi-spec/swagger.json for a Kubernetes release tag."""
    url = K8S_SWAGGER_URL_TEMPLATE.format(tag=tag)
    return _http_get_json(url, timeout=timeout)


def load_swagger_file(path: Path) -> dict:
    """Load an OpenAPI swagger.json file from disk."""
    return json.loads(path.read_text(encoding="utf-8"))


def load_ignore_config(path: Path) -> IgnoreConfig:
    """Load ignored kinds and suffixes from a YAML file."""
    yaml = YAML(typ="safe")
    data = yaml.load(path.read_text(encoding="utf-8")) or {}

    raw_kinds = data.get("ignored_kinds") or {}
    if not isinstance(raw_kinds, dict):
        raise ValueError(f"Expected mapping for 'ignored_kinds' in {path}")
    kinds = {str(k): str(v or "") for k, v in raw_kinds.items()}

    raw_suffixes = data.get("ignore_suffixes") or []
    if not isinstance(raw_suffixes, list):
        raise ValueError(f"Expected list for 'ignore_suffixes' in {path}")
    suffixes = tuple(str(s) for s in raw_suffixes if s)

    return IgnoreConfig(kinds=kinds, suffixes=suffixes)


def _extract_spec_fields(definition: dict, definitions: dict) -> list[str]:
    properties = definition.get("properties") or {}
    spec_prop = properties.get("spec")
    if not isinstance(spec_prop, dict):
        return []
    ref = spec_prop.get("$ref", "")
    if not isinstance(ref, str) or not ref.startswith("#/definitions/"):
        return []
    spec_def = definitions.get(ref.removeprefix("#/definitions/"), {})
    return sorted((spec_def.get("properties") or {}).keys())


def _format_api_version(group: str, version: str) -> str:
    return f"{group}/{version}" if group else version


def extract_stable_kinds(swagger: dict) -> dict[str, KindInfo]:
    """Extract all stable (vN) Kubernetes resource kinds from a swagger.json document."""
    definitions = swagger.get("definitions") or {}
    candidates: dict[str, list[tuple[int, str, str, dict]]] = {}

    for def_name, definition in definitions.items():
        if not isinstance(definition, dict):
            continue
        for gvk in definition.get("x-kubernetes-group-version-kind") or []:
            version = gvk.get("version", "")
            match = STABLE_VERSION_RE.match(version)
            if not match:
                continue
            kind = gvk.get("kind", "")
            if not kind:
                continue
            group = gvk.get("group", "")
            major = int(match.group(1))
            candidates.setdefault(kind, []).append((major, group, version, definition))

    stable_kinds: dict[str, KindInfo] = {}
    for kind, entries in sorted(candidates.items()):
        # Prefer the highest major version (e.g. autoscaling/v2 over v1), then non-empty API group.
        entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
        _, group, version, definition = entries[0]
        top_level = sorted((definition.get("properties") or {}).keys())
        spec_fields = _extract_spec_fields(definition, definitions)
        stable_kinds[kind] = KindInfo(
            kind=kind,
            api_version=_format_api_version(group, version),
            top_level_fields=top_level,
            spec_fields=spec_fields,
        )

    return stable_kinds


def compare_kinds(
    stable_kinds: dict[str, KindInfo],
    supported_orders: dict[str, list[str]],
    ignore_config: IgnoreConfig,
    release_tag: str,
) -> CheckResult:
    """Compare extracted stable kinds against SPEC_ORDERS and ignore rules."""
    supported_count = 0
    ignored_count = 0
    uncategorized: list[KindInfo] = []
    missing_spec_fields: dict[str, list[str]] = {}

    for kind, info in sorted(stable_kinds.items()):
        if kind in supported_orders:
            supported_count += 1
            configured_order = supported_orders[kind]
            if configured_order and info.spec_fields:
                missing = sorted(set(info.spec_fields) - set(configured_order))
                if missing:
                    missing_spec_fields[kind] = missing
        elif ignore_config.is_ignored(kind):
            ignored_count += 1
        else:
            uncategorized.append(info)

    return CheckResult(
        release_tag=release_tag,
        total_stable_kinds=len(stable_kinds),
        supported_count=supported_count,
        ignored_count=ignored_count,
        uncategorized_kinds=uncategorized,
        missing_spec_fields=missing_spec_fields,
    )


def render_markdown_report(result: CheckResult, include_spec_fields: bool = True) -> str:
    """Render a Markdown report suitable for a GitHub summary issue."""
    lines = [
        ISSUE_MARKER,
        f"## Kubernetes Resource Check ({result.release_tag})",
        "",
        f"- **Geprüftes Kubernetes-Release:** `{result.release_tag}`",
        f"- **Stabile Kinds gesamt:** {result.total_stable_kinds}",
        f"- **Unterstützt (`SPEC_ORDERS`):** {result.supported_count}",
        f"- **Ignoriert (`k8s_ignored_kinds.yaml`):** {result.ignored_count}",
        f"- **Unkategorisiert (neu):** {len(result.uncategorized_kinds)}",
        "",
    ]

    if result.uncategorized_kinds:
        lines.extend([
            "### Neue unkategorisierte Kubernetes-Kinds",
            "",
            "Bitte prüfen, ob diese Kinds in `SPEC_ORDERS` (`k8s_yaml_fmt.py`) mit idiomatischer Feldreihenfolge "
            "ergänzt oder in `k8s_ignored_kinds.yaml` aufgenommen werden sollen:",
            "",
            "| Kind | apiVersion | `spec`-Felder | Top-Level-Felder (ohne Standard) |",
            "|------|------------|---------------|----------------------------------|",
        ])
        standard_top = {"apiVersion", "kind", "metadata", "spec", "status"}
        for info in result.uncategorized_kinds:
            spec_col = ", ".join(f"`{f}`" for f in info.spec_fields) if info.spec_fields else "—"
            extra_top = [f for f in info.top_level_fields if f not in standard_top]
            top_col = ", ".join(f"`{f}`" for f in extra_top) if extra_top else "—"
            lines.append(f"| `{info.kind}` | `{info.api_version}` | {spec_col} | {top_col} |")
        lines.append("")
    else:
        lines.extend([
            "Alle stabilen Kubernetes-Kinds dieses Releases sind bereits in `SPEC_ORDERS` oder "
            "`k8s_ignored_kinds.yaml` erfasst.",
            "",
        ])

    if include_spec_fields and result.missing_spec_fields:
        lines.extend([
            "### Optionale Prüfung: Fehlende `spec`-Felder bei unterstützten Kinds",
            "",
            "Die folgenden `spec`-Felder existieren im Kubernetes-Schema, sind aber aktuell nicht explizit in "
            "`SPEC_ORDERS` aufgeführt (werden beim Formatieren hinten angehängt):",
            "",
        ])
        for kind, fields in sorted(result.missing_spec_fields.items()):
            formatted_fields = ", ".join(f"`{f}`" for f in fields)
            lines.append(f"- **`{kind}`** ({len(fields)}): {formatted_fields}")
        lines.append("")

    return "\n".join(lines)


def render_json_report(result: CheckResult) -> str:
    """Render the comparison result as formatted JSON."""
    payload = {
        "release_tag": result.release_tag,
        "total_stable_kinds": result.total_stable_kinds,
        "supported_count": result.supported_count,
        "ignored_count": result.ignored_count,
        "uncategorized_kinds": [
            {
                "kind": info.kind,
                "api_version": info.api_version,
                "top_level_fields": info.top_level_fields,
                "spec_fields": info.spec_fields,
            }
            for info in result.uncategorized_kinds
        ],
        "missing_spec_fields": result.missing_spec_fields,
    }
    return json.dumps(payload, indent=2) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compare stable Kubernetes OpenAPI kinds against SPEC_ORDERS and the ignore list."
    )
    parser.add_argument(
        "--tag",
        help="Kubernetes release tag to check (e.g. v1.38.0). Defaults to the latest stable release.",
    )
    parser.add_argument(
        "--swagger-file",
        type=Path,
        help="Path to a local swagger.json file (skips network requests).",
    )
    parser.add_argument(
        "--ignore-file",
        type=Path,
        default=DEFAULT_IGNORE_FILE,
        help=f"Path to ignore list YAML (default: {DEFAULT_IGNORE_FILE.name}).",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Output format (default: markdown).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Optional file path to write the rendered report to.",
    )
    parser.add_argument(
        "--no-spec-fields",
        action="store_true",
        help="Omit missing spec fields of already-supported kinds from the Markdown report.",
    )
    parser.add_argument(
        "--fail-on-spec-fields",
        action="store_true",
        help="Exit with code 1 if missing spec fields are found on already-supported kinds.",
    )
    return parser


def _resolve_swagger_and_tag(args: argparse.Namespace) -> tuple[dict, str]:
    if args.swagger_file:
        tag = args.tag or args.swagger_file.name
        return load_swagger_file(args.swagger_file), tag

    tag = args.tag or fetch_latest_release_tag()
    return fetch_swagger(tag), tag


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        ignore_config = load_ignore_config(args.ignore_file)
        swagger, tag = _resolve_swagger_and_tag(args)
    except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_ERROR

    stable_kinds = extract_stable_kinds(swagger)
    result = compare_kinds(stable_kinds, SPEC_ORDERS, ignore_config, release_tag=tag)

    if args.format == "json":
        report = render_json_report(result)
    else:
        report = render_markdown_report(result, include_spec_fields=not args.no_spec_fields)

    if args.output:
        args.output.write_text(report, encoding="utf-8")
    else:
        sys.stdout.write(report)

    has_findings = bool(result.uncategorized_kinds) or (
        args.fail_on_spec_fields and bool(result.missing_spec_fields)
    )
    return EXIT_FINDINGS if has_findings else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
