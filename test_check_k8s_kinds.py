"""Offline unit tests for scripts/check_k8s_kinds.py."""

import json
import sys
from pathlib import Path

from k8s_yaml_fmt import SPEC_ORDERS

SCRIPTS_DIR = Path(__file__).resolve().parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from check_k8s_kinds import (  # noqa: E402
    DEFAULT_IGNORE_FILE,
    EXIT_ERROR,
    EXIT_FINDINGS,
    EXIT_OK,
    ISSUE_MARKER,
    IgnoreConfig,
    compare_kinds,
    extract_stable_kinds,
    load_ignore_config,
    main,
    render_json_report,
    render_markdown_report,
)


def _sample_swagger() -> dict:
    return {
        "definitions": {
            "io.k8s.api.apps.v1.Deployment": {
                "x-kubernetes-group-version-kind": [
                    {"group": "apps", "version": "v1", "kind": "Deployment"}
                ],
                "properties": {
                    "apiVersion": {"type": "string"},
                    "kind": {"type": "string"},
                    "metadata": {"$ref": "#/definitions/io.k8s.apimachinery.pkg.apis.meta.v1.ObjectMeta"},
                    "spec": {"$ref": "#/definitions/io.k8s.api.apps.v1.DeploymentSpec"},
                    "status": {"type": "object"},
                },
            },
            "io.k8s.api.apps.v1.DeploymentSpec": {
                "properties": {
                    "replicas": {"type": "integer"},
                    "selector": {"type": "object"},
                    "newField": {"type": "string"},
                }
            },
            "io.k8s.api.autoscaling.v1.HorizontalPodAutoscaler": {
                "x-kubernetes-group-version-kind": [
                    {"group": "autoscaling", "version": "v1", "kind": "HorizontalPodAutoscaler"}
                ],
                "properties": {
                    "apiVersion": {"type": "string"},
                    "kind": {"type": "string"},
                    "spec": {"$ref": "#/definitions/io.k8s.api.autoscaling.v1.HPASpec"},
                },
            },
            "io.k8s.api.autoscaling.v1.HPASpec": {
                "properties": {"minReplicas": {"type": "integer"}}
            },
            "io.k8s.api.autoscaling.v2.HorizontalPodAutoscaler": {
                "x-kubernetes-group-version-kind": [
                    {"group": "autoscaling", "version": "v2", "kind": "HorizontalPodAutoscaler"}
                ],
                "properties": {
                    "apiVersion": {"type": "string"},
                    "kind": {"type": "string"},
                    "spec": {"$ref": "#/definitions/io.k8s.api.autoscaling.v2.HPASpec"},
                },
            },
            "io.k8s.api.autoscaling.v2.HPASpec": {
                "properties": {
                    "minReplicas": {"type": "integer"},
                    "maxReplicas": {"type": "integer"},
                }
            },
            "io.k8s.api.core.v1.ConfigMap": {
                "x-kubernetes-group-version-kind": [
                    {"group": "", "version": "v1", "kind": "ConfigMap"}
                ],
                "properties": {
                    "apiVersion": {"type": "string"},
                    "kind": {"type": "string"},
                    "metadata": {"type": "object"},
                    "data": {"type": "object"},
                },
            },
            "io.k8s.api.core.v1.ConfigMapList": {
                "x-kubernetes-group-version-kind": [
                    {"group": "", "version": "v1", "kind": "ConfigMapList"}
                ],
                "properties": {"items": {"type": "array"}},
            },
            "io.k8s.api.core.v1.Event": {
                "x-kubernetes-group-version-kind": [
                    {"group": "", "version": "v1", "kind": "Event"}
                ],
                "properties": {"apiVersion": {"type": "string"}, "kind": {"type": "string"}},
            },
            "io.k8s.api.future.v1.FutureResource": {
                "x-kubernetes-group-version-kind": [
                    {"group": "future.k8s.io", "version": "v1", "kind": "FutureResource"}
                ],
                "properties": {
                    "apiVersion": {"type": "string"},
                    "kind": {"type": "string"},
                    "metadata": {"type": "object"},
                    "spec": {"$ref": "#/definitions/io.k8s.api.future.v1.FutureResourceSpec"},
                },
            },
            "io.k8s.api.future.v1.FutureResourceSpec": {
                "properties": {
                    "alpha": {"type": "string"},
                    "beta": {"type": "string"},
                }
            },
            "io.k8s.api.scheduling.v1beta1.BetaOnlyKind": {
                "x-kubernetes-group-version-kind": [
                    {"group": "scheduling.k8s.io", "version": "v1beta1", "kind": "BetaOnlyKind"}
                ],
                "properties": {"apiVersion": {"type": "string"}, "kind": {"type": "string"}},
            },
        }
    }


def test_extract_stable_kinds_filters_beta_and_prefers_highest_major_version():
    kinds = extract_stable_kinds(_sample_swagger())

    assert "BetaOnlyKind" not in kinds
    assert set(kinds.keys()) == {
        "ConfigMap",
        "ConfigMapList",
        "Deployment",
        "Event",
        "FutureResource",
        "HorizontalPodAutoscaler",
    }
    assert kinds["HorizontalPodAutoscaler"].api_version == "autoscaling/v2"
    assert kinds["HorizontalPodAutoscaler"].spec_fields == ["maxReplicas", "minReplicas"]
    assert kinds["Deployment"].spec_fields == ["newField", "replicas", "selector"]
    assert kinds["ConfigMap"].api_version == "v1"
    assert kinds["ConfigMap"].spec_fields == []


def test_compare_kinds_categorizes_supported_ignored_uncategorized_and_spec_fields():
    kinds = extract_stable_kinds(_sample_swagger())
    supported = {
        "Deployment": ["replicas", "selector"],
        "HorizontalPodAutoscaler": ["minReplicas", "maxReplicas"],
        "ConfigMap": [],
    }
    ignore = IgnoreConfig(kinds={"Event": "Ephemeral event"}, suffixes=("List",))

    result = compare_kinds(kinds, supported, ignore, release_tag="v1.99.0")

    assert result.total_stable_kinds == 6
    assert result.supported_count == 3
    assert result.ignored_count == 2
    assert [k.kind for k in result.uncategorized_kinds] == ["FutureResource"]
    assert result.uncategorized_kinds[0].spec_fields == ["alpha", "beta"]
    assert result.missing_spec_fields == {"Deployment": ["newField"]}


def test_render_markdown_and_json_reports():
    kinds = extract_stable_kinds(_sample_swagger())
    supported = {"Deployment": ["replicas", "selector"], "HorizontalPodAutoscaler": ["minReplicas", "maxReplicas"], "ConfigMap": []}
    ignore = IgnoreConfig(kinds={"Event": "Ephemeral"}, suffixes=("List",))
    result = compare_kinds(kinds, supported, ignore, release_tag="v1.99.0")

    md = render_markdown_report(result, include_spec_fields=True)
    assert ISSUE_MARKER in md
    assert "`FutureResource`" in md
    assert "`future.k8s.io/v1`" in md
    assert "`newField`" in md

    md_no_spec = render_markdown_report(result, include_spec_fields=False)
    assert "`FutureResource`" in md_no_spec
    assert "`newField`" not in md_no_spec

    parsed = json.loads(render_json_report(result))
    assert parsed["release_tag"] == "v1.99.0"
    assert parsed["uncategorized_kinds"][0]["kind"] == "FutureResource"
    assert parsed["missing_spec_fields"] == {"Deployment": ["newField"]}


def test_cli_offline_exit_codes_and_output_file(tmp_path):
    swagger_path = tmp_path / "swagger.json"
    swagger_path.write_text(json.dumps(_sample_swagger()), encoding="utf-8")

    ignore_path = tmp_path / "ignored.yaml"
    ignore_path.write_text(
        "ignore_suffixes:\n  - List\nignored_kinds:\n  Event: Ephemeral\n",
        encoding="utf-8",
    )
    report_path = tmp_path / "report.md"

    # Uncategorized FutureResource -> exit 1
    exit_code = main([
        "--swagger-file", str(swagger_path),
        "--ignore-file", str(ignore_path),
        "--tag", "v1.99.0",
        "--output", str(report_path),
    ])
    assert exit_code == EXIT_FINDINGS
    assert "`FutureResource`" in report_path.read_text(encoding="utf-8")

    # Adding FutureResource to ignore file -> exit 0
    ignore_path.write_text(
        "ignore_suffixes:\n  - List\nignored_kinds:\n  Event: Ephemeral\n  FutureResource: Test\n",
        encoding="utf-8",
    )
    exit_code = main([
        "--swagger-file", str(swagger_path),
        "--ignore-file", str(ignore_path),
        "--tag", "v1.99.0",
        "--output", str(report_path),
    ])
    assert exit_code == EXIT_OK

    # With --fail-on-spec-fields -> exit 1 because Deployment is missing newField
    exit_code = main([
        "--swagger-file", str(swagger_path),
        "--ignore-file", str(ignore_path),
        "--tag", "v1.99.0",
        "--fail-on-spec-fields",
        "--output", str(report_path),
    ])
    assert exit_code == EXIT_FINDINGS


def test_cli_missing_file_returns_error(tmp_path):
    exit_code = main(["--swagger-file", str(tmp_path / "does-not-exist.json")])
    assert exit_code == EXIT_ERROR


def test_repo_ignore_file_is_valid_and_disjoint_from_spec_orders():
    ignore_config = load_ignore_config(DEFAULT_IGNORE_FILE)
    assert "List" in ignore_config.suffixes
    overlap = set(ignore_config.kinds) & set(SPEC_ORDERS)
    assert overlap == set(), f"Kinds should not be both supported and ignored: {overlap}"
