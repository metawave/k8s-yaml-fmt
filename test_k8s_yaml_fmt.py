"""Tests for k8s-yaml-fmt."""

import io
import sys
from pathlib import Path

import pytest
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

from k8s_yaml_fmt import (
    CONFIG_FILE_NAME,
    SPEC_ORDERS,
    Config,
    FileResult,
    find_config_file,
    format_file,
    format_stdin,
    format_yaml_content,
    is_k8s_manifest,
    is_sops_encrypted,
    load_config,
    main,
)

# =============================================================================
# Test Constants
# =============================================================================

API_V1 = "v1"
API_APPS_V1 = "apps/v1"
API_BATCH_V1 = "batch/v1"
API_RBAC_V1 = "rbac.authorization.k8s.io/v1"

DEFAULT_NAME = "test"
DEFAULT_IMAGE = "nginx"
DEFAULT_PORT = 80


# =============================================================================
# Test Fixtures - Reusable YAML snippets
# =============================================================================

def minimal_deployment(name: str = DEFAULT_NAME, replicas: int = 1, with_template: bool = True) -> str:
    """Generate a minimal Deployment YAML."""
    if with_template:
        return f"""apiVersion: {API_APPS_V1}
kind: Deployment
metadata:
  name: {name}
spec:
  replicas: {replicas}
  selector:
    matchLabels:
      app: {name}
  template:
    metadata:
      labels:
        app: {name}
    spec:
      containers:
      - name: app
        image: {DEFAULT_IMAGE}
"""
    return f"""apiVersion: {API_APPS_V1}
kind: Deployment
metadata:
  name: {name}
spec:
  replicas: {replicas}
"""


def minimal_service(name: str = DEFAULT_NAME, port: int = DEFAULT_PORT, svc_type: str = "ClusterIP", with_ports: bool = True) -> str:
    """Generate a minimal Service YAML."""
    if with_ports:
        return f"""apiVersion: {API_V1}
kind: Service
metadata:
  name: {name}
spec:
  type: {svc_type}
  selector:
    app: {name}
  ports:
  - port: {port}
"""
    return f"""apiVersion: {API_V1}
kind: Service
metadata:
  name: {name}
spec:
  type: {svc_type}
"""


def minimal_pod(name: str = DEFAULT_NAME) -> str:
    """Generate a minimal Pod YAML."""
    return f"""apiVersion: {API_V1}
kind: Pod
metadata:
  name: {name}
spec:
  containers:
  - name: app
    image: {DEFAULT_IMAGE}
"""


def multi_doc(*docs: str) -> str:
    """Combine multiple YAML documents with separator."""
    return "---\n".join(docs)


def minimal_role(name: str = DEFAULT_NAME) -> str:
    """Generate a minimal Role YAML."""
    return f"""apiVersion: {API_RBAC_V1}
kind: Role
metadata:
  name: {name}
rules:
- apiGroups: [""]
  resources: ["pods"]
  verbs: ["get", "list"]
"""


def parse_yaml(content: str) -> CommentedMap:
    """Helper to parse YAML string."""
    yaml = YAML()
    return yaml.load(content)


class TestIsKubernetesManifest:
    """Tests for K8s manifest detection."""

    def test_valid_deployment(self):
        doc = parse_yaml(minimal_deployment(with_template=False))
        assert is_k8s_manifest(doc) is True

    def test_valid_service(self):
        doc = parse_yaml(minimal_service(with_ports=False))
        assert is_k8s_manifest(doc) is True

    def test_unsupported_kind(self):
        doc = parse_yaml("""
apiVersion: custom.io/v1
kind: MyCustomResource
metadata:
  name: test
""")
        assert is_k8s_manifest(doc) is False

    def test_docker_compose(self):
        doc = parse_yaml("""
version: "3.8"
services:
  web:
    image: nginx
""")
        assert is_k8s_manifest(doc) is False

    def test_github_actions(self):
        doc = parse_yaml("""
name: CI
on:
  push:
    branches: [main]
jobs:
  test:
    runs-on: ubuntu-latest
""")
        assert is_k8s_manifest(doc) is False

    def test_missing_api_version(self):
        doc = parse_yaml("""
kind: Deployment
metadata:
  name: test
""")
        assert is_k8s_manifest(doc) is False

    def test_missing_kind(self):
        doc = parse_yaml("""
apiVersion: apps/v1
metadata:
  name: test
""")
        assert is_k8s_manifest(doc) is False


class TestSopsDetection:
    """Tests for SOPS encrypted file detection."""

    def test_sops_encrypted(self):
        doc = parse_yaml("""
apiVersion: v1
kind: Secret
metadata:
  name: test
sops:
  age:
    - recipient: age1abc
  mac: ENC[AES256_GCM,data:abc]
  version: 3.8.1
""")
        assert is_sops_encrypted(doc) is True

    def test_not_sops_encrypted(self):
        doc = parse_yaml("""
apiVersion: v1
kind: Secret
metadata:
  name: test
data:
  password: cGFzc3dvcmQ=
""")
        assert is_sops_encrypted(doc) is False


class TestFormatting:
    """Tests for YAML formatting."""

    def test_top_level_ordering(self):
        content = """
kind: Deployment
metadata:
  name: test
apiVersion: apps/v1
spec:
  replicas: 1
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        lines = formatted.strip().split('\n')
        assert lines[0] == "apiVersion: apps/v1"
        assert lines[1] == "kind: Deployment"

    def test_metadata_ordering(self):
        content = """
apiVersion: apps/v1
kind: Deployment
metadata:
  labels:
    app: test
  namespace: default
  name: test
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # name should come before namespace, namespace before labels
        name_pos = formatted.find("name: test")
        namespace_pos = formatted.find("namespace: default")
        labels_pos = formatted.find("labels:")
        assert name_pos < namespace_pos < labels_pos

    def test_skip_non_k8s(self):
        content = """
version: "3.8"
services:
  web:
    image: nginx
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is False
        assert formatted == content

    def test_skip_sops(self):
        content = """
apiVersion: v1
kind: Secret
metadata:
  name: test
sops:
  mac: ENC[AES256]
  version: 3.8.1
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is False


class TestSupportedKinds:
    """Tests for supported resource kinds."""

    def test_common_kinds_supported(self):
        # Only kinds with spec ordering are supported
        expected = [
            "Deployment", "StatefulSet", "DaemonSet", "Service", "Ingress",
            "Pod", "Job", "CronJob", "ServiceAccount", "ReplicaSet",
            "PersistentVolume", "PersistentVolumeClaim", "NetworkPolicy",
            "HorizontalPodAutoscaler", "PodDisruptionBudget",
        ]
        for kind in expected:
            assert kind in SPEC_ORDERS, f"{kind} should be supported"

    def test_kind_count(self):
        # Ensure we have a reasonable number of kinds with spec ordering
        assert len(SPEC_ORDERS) >= 15


class TestMultiDocument:
    """Tests for multi-document YAML files."""

    def test_multiple_k8s_documents(self):
        content = multi_doc(
            minimal_service("my-service", with_ports=False),
            minimal_deployment("my-deployment", replicas=1, with_template=False),
        )
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # Both documents should be formatted
        assert "kind: Service" in formatted
        assert "kind: Deployment" in formatted
        # Check ordering in first doc
        service_api = formatted.find("apiVersion: v1")
        service_kind = formatted.find("kind: Service")
        assert service_api < service_kind

    def test_mixed_k8s_and_non_k8s(self):
        """When mixing K8s and non-K8s docs, only K8s docs are formatted."""
        docker_compose = """# This is not a K8s document
version: "3.8"
services:
  web:
    image: nginx
"""
        content = multi_doc(minimal_service(with_ports=False), docker_compose)
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # Service should be formatted, docker-compose preserved as-is
        assert "kind: Service" in formatted

    def test_document_separator_preserved(self):
        content = multi_doc(minimal_service("first", with_ports=False), minimal_service("second", with_ports=False))
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        assert "---" in formatted

    def test_leading_document_start_preserved(self):
        content = "---\n" + minimal_service("first", with_ports=False)
        formatted, _ = format_yaml_content(content)
        assert formatted == content

    def test_missing_leading_document_start_not_added(self):
        content = minimal_service("first", with_ports=False)
        formatted, _ = format_yaml_content(content)
        assert not formatted.startswith("---")

    def test_leading_document_start_preserved_with_reordering(self):
        content = "---\nkind: Service\napiVersion: v1\nmetadata:\n  name: first\n"
        formatted, _ = format_yaml_content(content)
        assert formatted == "---\napiVersion: v1\nkind: Service\nmetadata:\n  name: first\n"

    def test_comment_before_leading_document_start_preserved(self):
        content = "# Generated by helm\n\n---\n" + minimal_service("first", with_ports=False)
        formatted, _ = format_yaml_content(content)
        assert formatted == content

    def test_empty_document_between_documents_preserved(self):
        content = "---\n" + minimal_service("first", with_ports=False) + "---\n---\n" + minimal_service("second", with_ports=False)
        formatted, _ = format_yaml_content(content)
        assert formatted == content

    def test_empty_first_document_preserved(self):
        content = "---\n---\n" + minimal_service("first", with_ports=False)
        formatted, _ = format_yaml_content(content)
        assert formatted == content

    def test_trailing_document_separator_preserved(self):
        content = minimal_service("first", with_ports=False) + "---\n"
        formatted, _ = format_yaml_content(content)
        assert formatted == content

    def test_empty_document_without_leading_start_is_not_written_as_null(self):
        content = minimal_service("first", with_ports=False) + "---\n---\n" + minimal_service("second", with_ports=False)
        formatted, _ = format_yaml_content(content)
        assert "null" not in formatted
        assert formatted == content

    def test_document_separators_idempotent(self):
        content = "# header\n---\n" + minimal_service("a", with_ports=False) + "---\n---\n" + minimal_service("b", with_ports=False) + "---\n"
        formatted_once, _ = format_yaml_content(content)
        formatted_twice, _ = format_yaml_content(formatted_once)
        assert formatted_once == formatted_twice

    def test_non_k8s_content_with_leading_document_start_returned_unchanged(self):
        content = "---\nversion: '3'\nservices: {}\n"
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is False
        assert formatted == content


class TestCommentPreservation:
    """Tests for YAML comment preservation."""

    def test_top_level_comment(self):
        content = """# This is a top comment
apiVersion: v1
kind: Service
metadata:
  name: test
spec:
  type: ClusterIP
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        assert "# This is a top comment" in formatted

    def test_inline_comment(self):
        content = """apiVersion: v1
kind: Service
metadata:
  name: test  # inline comment
spec:
  type: ClusterIP
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        assert "# inline comment" in formatted

    def test_comment_between_keys(self):
        content = """apiVersion: v1
kind: Service
metadata:
  name: test
  # This comment is between keys
  labels:
    app: test
spec:
  type: ClusterIP
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        assert "# This comment is between keys" in formatted

    def test_end_of_document_comment(self):
        content = """apiVersion: v1
kind: Service
metadata:
  name: test
spec:
  type: ClusterIP
# End comment
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        assert "# End comment" in formatted


class TestIdempotency:
    """Tests that formatting is idempotent."""

    def test_format_twice_same_result(self):
        # Intentionally disordered YAML
        content = """kind: Deployment
metadata:
  labels:
    app: test
  name: test
apiVersion: apps/v1
spec:
  replicas: 1
"""
        formatted1, _ = format_yaml_content(content)
        formatted2, _ = format_yaml_content(formatted1)
        assert formatted1 == formatted2

    def test_already_formatted_unchanged(self):
        content = minimal_deployment(with_template=False)
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # Should be identical (or only differ by trailing newline)
        assert formatted.strip() == content.strip()


class TestEdgeCases:
    """Tests for edge cases."""

    def test_empty_file(self):
        formatted, has_k8s = format_yaml_content("")
        assert has_k8s is False
        assert formatted == ""

    def test_only_comments(self):
        content = """# Just a comment
# Another comment
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is False

    def test_unicode_values(self):
        content = """apiVersion: v1
kind: Service
metadata:
  name: test
  labels:
    description: "日本語テスト"
  annotations:
    greeting: "Привет мир"
    emoji: "🚀"
spec:
  type: ClusterIP
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        assert "日本語テスト" in formatted
        assert "Привет мир" in formatted
        assert "🚀" in formatted

    def test_null_values(self):
        content = """apiVersion: v1
kind: Service
metadata:
  name: test
  namespace: null
spec:
  type: ClusterIP
  clusterIP: ~
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # Should not crash on null values

    def test_empty_spec(self):
        content = """apiVersion: v1
kind: ServiceAccount
metadata:
  name: test
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True

    def test_multiline_string(self):
        content = """apiVersion: v1
kind: Pod
metadata:
  name: test
spec:
  containers:
  - name: test
    image: busybox
    command:
    - /bin/sh
    - -c
    - |
      #!/bin/bash
      echo "Hello"
      exit 0
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        assert "#!/bin/bash" in formatted
        assert 'echo "Hello"' in formatted


class TestContainerFormatting:
    """Tests for container spec ordering."""

    def test_container_field_order(self):
        content = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: test
spec:
  replicas: 1
  selector:
    matchLabels:
      app: test
  template:
    metadata:
      labels:
        app: test
    spec:
      containers:
      - resources:
          limits:
            memory: 128Mi
        image: nginx
        name: web
        ports:
        - containerPort: 80
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # name should come before image, image before ports, ports before resources
        name_pos = formatted.find("name: web")
        image_pos = formatted.find("image: nginx")
        ports_pos = formatted.find("ports:")
        resources_pos = formatted.find("resources:")
        assert name_pos < image_pos < ports_pos < resources_pos

    def test_probe_ordering(self):
        content = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: test
spec:
  replicas: 1
  selector:
    matchLabels:
      app: test
  template:
    metadata:
      labels:
        app: test
    spec:
      containers:
      - name: web
        image: nginx
        livenessProbe:
          periodSeconds: 10
          httpGet:
            port: 8080
            path: /health
          initialDelaySeconds: 5
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # httpGet should come before initialDelaySeconds
        httpget_pos = formatted.find("httpGet:")
        initial_pos = formatted.find("initialDelaySeconds:")
        assert httpget_pos < initial_pos
        # path should come before port in httpGet
        path_pos = formatted.find("path: /health")
        port_pos = formatted.find("port: 8080")
        assert path_pos < port_pos

    def test_env_ordering(self):
        content = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: test
spec:
  replicas: 1
  selector:
    matchLabels:
      app: test
  template:
    metadata:
      labels:
        app: test
    spec:
      containers:
      - name: web
        image: nginx
        env:
        - valueFrom:
            secretKeyRef:
              name: secret
              key: password
          name: PASSWORD
        - value: "true"
          name: DEBUG
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # In each env entry, name should come before value/valueFrom
        # Check PASSWORD env var: name before valueFrom
        password_name_pos = formatted.find("- name: PASSWORD")
        password_valuefrom_pos = formatted.find("valueFrom:")
        assert password_name_pos < password_valuefrom_pos, "name should come before valueFrom"
        # Check DEBUG env var: name before value
        debug_name_pos = formatted.find("- name: DEBUG")
        debug_value_pos = formatted.find('value: "true"')
        assert debug_name_pos < debug_value_pos, "name should come before value"

    def test_resources_ordering(self):
        content = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: test
spec:
  replicas: 1
  selector:
    matchLabels:
      app: test
  template:
    metadata:
      labels:
        app: test
    spec:
      containers:
      - name: web
        image: nginx
        resources:
          limits:
            memory: 128Mi
          requests:
            memory: 64Mi
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # requests should come before limits
        requests_pos = formatted.find("requests:")
        limits_pos = formatted.find("limits:")
        assert requests_pos < limits_pos


class TestServiceFormatting:
    """Tests for Service spec ordering."""

    def test_service_port_ordering(self):
        # Intentionally disordered port fields
        content = """apiVersion: v1
kind: Service
metadata:
  name: test
spec:
  selector:
    app: test
  ports:
  - targetPort: 8080
    protocol: TCP
    port: 80
    name: http
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # name -> port -> targetPort -> protocol
        name_pos = formatted.find("name: http")
        port_pos = formatted.find("port: 80")
        target_pos = formatted.find("targetPort: 8080")
        protocol_pos = formatted.find("protocol: TCP")
        assert name_pos < port_pos < target_pos < protocol_pos

    def test_service_spec_ordering(self):
        # Intentionally disordered spec fields (ports before type)
        content = """apiVersion: v1
kind: Service
metadata:
  name: test
spec:
  ports:
  - port: 80
  selector:
    app: test
  type: ClusterIP
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # type -> selector -> ports
        type_pos = formatted.find("type: ClusterIP")
        selector_pos = formatted.find("selector:")
        ports_pos = formatted.find("ports:")
        assert type_pos < selector_pos < ports_pos

    def test_service_fixture_basic(self):
        formatted, has_k8s = format_yaml_content(minimal_service())
        assert has_k8s is True
        assert "kind: Service" in formatted
        assert "port: 80" in formatted


class TestIngressFormatting:
    """Tests for Ingress spec ordering."""

    def test_ingress_rule_ordering(self):
        content = """apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: test
spec:
  rules:
  - http:
      paths:
      - path: /
        pathType: Prefix
        backend:
          service:
            name: test
            port:
              number: 80
    host: example.com
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # host should come before http
        host_pos = formatted.find("host: example.com")
        http_pos = formatted.find("http:")
        assert host_pos < http_pos

    def test_ingress_path_ordering(self):
        content = """apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: test
spec:
  rules:
  - host: example.com
    http:
      paths:
      - backend:
          service:
            name: test
            port:
              number: 80
        pathType: Prefix
        path: /api
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # path -> pathType -> backend
        path_pos = formatted.find("path: /api")
        pathtype_pos = formatted.find("pathType: Prefix")
        backend_pos = formatted.find("backend:")
        assert path_pos < pathtype_pos < backend_pos


class TestErrorHandling:
    """Tests for error handling."""

    def test_invalid_yaml_syntax(self):
        content = """apiVersion: v1
kind: ConfigMap
metadata:
  name: test
  invalid yaml here: [unclosed bracket
"""
        with pytest.raises(Exception):
            format_yaml_content(content)

    def test_file_not_found(self, capsys):
        result = format_file(Path("/nonexistent/file.yaml"))
        assert result is FileResult.ERROR
        captured = capsys.readouterr()
        assert "not found" in captured.err.lower() or "error" in captured.err.lower()

    def test_non_yaml_extension_skipped(self, tmp_path):
        # Files with non-yaml extensions should be skipped in main()
        # but format_file processes by content, not extension
        test_file = tmp_path / "test.txt"
        test_file.write_text("""apiVersion: v1
kind: ConfigMap
metadata:
  name: test
""")
        # format_file should still work on it
        result = format_file(test_file)
        # It will process it since it's valid K8s YAML
        assert result is FileResult.UNCHANGED  # No changes needed if already ordered

    def test_permission_error(self, tmp_path, capsys):
        import os
        import stat

        test_file = tmp_path / "readonly.yaml"
        test_file.write_text("""kind: Service
apiVersion: v1
metadata:
  name: test
spec:
  type: ClusterIP
""")
        # Make file read-only
        os.chmod(test_file, stat.S_IRUSR)
        try:
            result = format_file(test_file)
            assert result is FileResult.ERROR
            captured = capsys.readouterr()
            assert "permission" in captured.err.lower()
        finally:
            # Restore permissions for cleanup
            os.chmod(test_file, stat.S_IRUSR | stat.S_IWUSR)


class TestCronJobFormatting:
    """Tests for CronJob nested job template formatting."""

    def test_cronjob_job_template(self):
        content = """apiVersion: batch/v1
kind: CronJob
metadata:
  name: test
spec:
  jobTemplate:
    spec:
      template:
        spec:
          containers:
          - image: busybox
            name: job
          restartPolicy: OnFailure
    metadata:
      labels:
        app: test
  schedule: "0 * * * *"
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # schedule should come before jobTemplate in CronJob spec
        schedule_pos = formatted.find("schedule:")
        jobtemplate_pos = formatted.find("jobTemplate:")
        assert schedule_pos < jobtemplate_pos
        # In jobTemplate, metadata should come before spec
        # Find jobTemplate section and check ordering within it
        jt_section = formatted[jobtemplate_pos:]
        jt_metadata_pos = jt_section.find("metadata:")
        jt_spec_pos = jt_section.find("spec:")
        assert jt_metadata_pos < jt_spec_pos


class TestConfig:
    """Tests for configuration file functionality."""

    def test_config_default_values(self):
        config = Config()
        assert config.additional_kinds == {}

    def test_config_is_supported_kind_builtin(self):
        config = Config()
        assert config.is_supported_kind("Deployment") is True
        assert config.is_supported_kind("Service") is True
        assert config.is_supported_kind("UnknownKind") is False

    def test_config_is_supported_kind_additional(self):
        config = Config(additional_kinds={"MyCustomResource": ["field1", "field2"]})
        assert config.is_supported_kind("MyCustomResource") is True
        assert config.is_supported_kind("Deployment") is True  # Still supports built-ins

    def test_config_get_spec_order_builtin(self):
        config = Config()
        order = config.get_spec_order("Deployment")
        assert "replicas" in order
        assert "template" in order

    def test_config_get_spec_order_additional(self):
        config = Config(additional_kinds={"MyCustomResource": ["field1", "field2"]})
        order = config.get_spec_order("MyCustomResource")
        assert order == ["field1", "field2"]

    def test_config_get_spec_order_unknown(self):
        config = Config()
        order = config.get_spec_order("UnknownKind")
        assert order == []

    def test_load_config_no_file(self, tmp_path):
        config = load_config(tmp_path / "nonexistent.yaml")
        assert config.additional_kinds == {}

    def test_load_config_with_additional_kinds(self, tmp_path):
        config_file = tmp_path / CONFIG_FILE_NAME
        config_file.write_text("""
additional_kinds:
  MyCustomResource:
    - field1
    - field2
    - field3
  AnotherKind:
    - spec1
""")
        config = load_config(config_file)
        assert "MyCustomResource" in config.additional_kinds
        assert config.additional_kinds["MyCustomResource"] == ["field1", "field2", "field3"]
        assert "AnotherKind" in config.additional_kinds

    def test_load_config_empty_file(self, tmp_path):
        config_file = tmp_path / CONFIG_FILE_NAME
        config_file.write_text("")
        config = load_config(config_file)
        assert config.additional_kinds == {}

    def test_load_config_invalid_yaml(self, tmp_path, capsys):
        config_file = tmp_path / CONFIG_FILE_NAME
        config_file.write_text("invalid: yaml: content: [")
        config = load_config(config_file)
        # Should return default config and print warning
        assert config.additional_kinds == {}
        captured = capsys.readouterr()
        assert "Warning" in captured.err

    def test_find_config_file_in_current_dir(self, tmp_path, monkeypatch):
        config_file = tmp_path / CONFIG_FILE_NAME
        config_file.write_text("additional_kinds: {}")
        monkeypatch.chdir(tmp_path)
        found = find_config_file()
        assert found == config_file

    def test_find_config_file_not_found(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        # Create a .git to stop upward search
        (tmp_path / ".git").mkdir()
        found = find_config_file()
        # Should be None unless there's a config in home dir
        # (we can't easily test home dir without mocking)
        assert found is None or found.name == CONFIG_FILE_NAME


class TestCustomKindFormatting:
    """Tests for formatting custom kinds from config."""

    def test_custom_kind_formatted(self):
        config = Config(additional_kinds={
            "MyCustomResource": ["field1", "field2", "field3"]
        })
        content = """apiVersion: custom.io/v1
kind: MyCustomResource
metadata:
  name: test
spec:
  field3: value3
  field1: value1
  field2: value2
"""
        formatted, has_k8s = format_yaml_content(content, config)
        assert has_k8s is True
        # field1 should come before field2, field2 before field3
        field1_pos = formatted.find("field1:")
        field2_pos = formatted.find("field2:")
        field3_pos = formatted.find("field3:")
        assert field1_pos < field2_pos < field3_pos

    def test_custom_kind_without_config_skipped(self):
        content = """apiVersion: custom.io/v1
kind: MyCustomResource
metadata:
  name: test
spec:
  field1: value1
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is False  # Not recognized without config
        assert formatted == content

    def test_custom_kind_top_level_ordering(self):
        config = Config(additional_kinds={"MyCustomResource": ["field1"]})
        content = """kind: MyCustomResource
spec:
  field1: value1
apiVersion: custom.io/v1
metadata:
  name: test
"""
        formatted, has_k8s = format_yaml_content(content, config)
        assert has_k8s is True
        # apiVersion should come before kind
        api_pos = formatted.find("apiVersion:")
        kind_pos = formatted.find("kind:")
        assert api_pos < kind_pos

    def test_custom_kind_metadata_ordering(self):
        config = Config(additional_kinds={"MyCustomResource": []})
        content = """apiVersion: custom.io/v1
kind: MyCustomResource
metadata:
  labels:
    app: test
  name: test
  namespace: default
spec: {}
"""
        formatted, has_k8s = format_yaml_content(content, config)
        assert has_k8s is True
        # name should come before namespace, namespace before labels
        name_pos = formatted.find("name: test")
        namespace_pos = formatted.find("namespace: default")
        labels_pos = formatted.find("labels:")
        assert name_pos < namespace_pos < labels_pos


class TestFormattingOptions:
    """Tests for YAML formatting options in config."""

    def test_default_indent(self):
        formatted, has_k8s = format_yaml_content(minimal_service(with_ports=False))
        assert has_k8s is True
        # Default indent is 2 spaces
        assert "  name: test" in formatted

    def test_custom_indent_4(self):
        config = Config(indent=4)
        formatted, has_k8s = format_yaml_content(minimal_service(with_ports=False), config)
        assert has_k8s is True
        # Should use 4-space indent
        assert "    name: test" in formatted
        assert "    type: ClusterIP" in formatted

    def test_custom_sequence_indent(self):
        config = Config(sequence_indent=4)
        formatted, has_k8s = format_yaml_content(minimal_service(), config)
        assert has_k8s is True
        # Sequence items should have 4-space indent
        assert '- port: 80' in formatted or '-   port: 80' in formatted

    def test_sequence_offset(self):
        config = Config(sequence_offset=2)
        formatted, has_k8s = format_yaml_content(minimal_service(), config)
        assert has_k8s is True
        # With offset=2, sequence content is offset from the dash
        assert has_k8s is True

    def test_line_width_default(self):
        # Default line width is 4096 (essentially no wrapping)
        config = Config()
        assert config.line_width == 4096

    def test_line_width_custom(self):
        config = Config(line_width=80)
        assert config.line_width == 80

    def test_load_config_with_formatting_options(self, tmp_path):
        config_file = tmp_path / CONFIG_FILE_NAME
        config_file.write_text("""
indent: 4
sequence_indent: 4
sequence_offset: 2
line_width: 120
additional_kinds:
  MyKind:
    - field1
""")
        config = load_config(config_file)
        assert config.indent == 4
        assert config.sequence_indent == 4
        assert config.sequence_offset == 2
        assert config.line_width == 120
        assert "MyKind" in config.additional_kinds

    def test_load_config_with_invalid_formatting_values(self, tmp_path):
        config_file = tmp_path / CONFIG_FILE_NAME
        config_file.write_text("""
indent: -1
sequence_indent: "invalid"
sequence_offset: -5
line_width: 0
""")
        config = load_config(config_file)
        # Invalid values should fall back to defaults
        assert config.indent == 2
        assert config.sequence_indent == 2
        assert config.sequence_offset == 0
        assert config.line_width == 4096

    def test_sequence_offset_auto_adjusts_sequence_indent(self):
        """sequence_indent must be >= sequence_offset + 2 for valid YAML."""
        # When sequence_offset=2, sequence_indent should auto-adjust to 4
        config = Config(sequence_offset=2)
        assert config.sequence_indent == 4
        assert config.sequence_offset == 2

        # When sequence_indent is explicitly large enough, no adjustment
        config = Config(sequence_indent=6, sequence_offset=2)
        assert config.sequence_indent == 6

        # Verify the output is valid YAML
        content = minimal_deployment()
        formatted, has_k8s = format_yaml_content(content, Config(sequence_offset=2))
        assert has_k8s is True
        assert "- name: app" in formatted
        assert "  image:" in formatted  # image should be indented under the dash

    def test_load_config_partial_formatting_options(self, tmp_path):
        config_file = tmp_path / CONFIG_FILE_NAME
        config_file.write_text("""
indent: 4
""")
        config = load_config(config_file)
        # Only indent specified, others should be defaults
        assert config.indent == 4
        assert config.sequence_indent == 2
        assert config.sequence_offset == 0
        assert config.line_width == 4096

    def test_formatting_options_idempotent(self):
        config = Config(indent=4, sequence_indent=4)
        formatted1, _ = format_yaml_content(minimal_service(with_ports=False), config)
        formatted2, _ = format_yaml_content(formatted1, config)
        assert formatted1 == formatted2


class TestRBACFormatting:
    """Tests for RBAC resource formatting (Role, ClusterRole, RoleBinding, ClusterRoleBinding)."""

    def test_role_recognized(self):
        doc = parse_yaml(minimal_role("pod-reader"))
        assert is_k8s_manifest(doc) is True

    def test_clusterrole_recognized(self):
        doc = parse_yaml("""
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: secret-reader
rules:
- apiGroups: [""]
  resources: ["secrets"]
  verbs: ["get"]
""")
        assert is_k8s_manifest(doc) is True

    def test_rolebinding_recognized(self):
        doc = parse_yaml("""
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: read-pods
subjects:
- kind: User
  name: jane
  apiGroup: rbac.authorization.k8s.io
roleRef:
  kind: Role
  name: pod-reader
  apiGroup: rbac.authorization.k8s.io
""")
        assert is_k8s_manifest(doc) is True

    def test_clusterrolebinding_recognized(self):
        doc = parse_yaml("""
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: read-secrets-global
subjects:
- kind: Group
  name: managers
  apiGroup: rbac.authorization.k8s.io
roleRef:
  kind: ClusterRole
  name: secret-reader
  apiGroup: rbac.authorization.k8s.io
""")
        assert is_k8s_manifest(doc) is True

    def test_role_rules_ordering(self):
        content = """apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: pod-reader
rules:
- verbs: ["get", "list", "watch"]
  resourceNames: ["my-pod"]
  resources: ["pods"]
  apiGroups: [""]
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # apiGroups -> resources -> resourceNames -> verbs
        apigroups_pos = formatted.find("apiGroups:")
        resources_pos = formatted.find("resources:")
        resourcenames_pos = formatted.find("resourceNames:")
        verbs_pos = formatted.find("verbs:")
        assert apigroups_pos < resources_pos < resourcenames_pos < verbs_pos

    def test_clusterrole_rules_ordering_with_nonresourceurls(self):
        content = """apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: metrics-reader
rules:
- nonResourceURLs: ["/metrics"]
  verbs: ["get"]
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # verbs should come before nonResourceURLs
        verbs_pos = formatted.find("verbs:")
        nonresource_pos = formatted.find("nonResourceURLs:")
        assert verbs_pos < nonresource_pos

    def test_rolebinding_subjects_ordering(self):
        content = """apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: read-pods
subjects:
- namespace: default
  name: jane
  apiGroup: rbac.authorization.k8s.io
  kind: User
roleRef:
  kind: Role
  name: pod-reader
  apiGroup: rbac.authorization.k8s.io
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # kind -> apiGroup -> name -> namespace
        subjects_start = formatted.find("subjects:")
        subjects_section = formatted[subjects_start:formatted.find("roleRef:")]
        kind_pos = subjects_section.find("kind: User")
        apigroup_pos = subjects_section.find("apiGroup:")
        name_pos = subjects_section.find("name: jane")
        namespace_pos = subjects_section.find("namespace:")
        assert kind_pos < apigroup_pos < name_pos < namespace_pos

    def test_rolebinding_roleref_ordering(self):
        content = """apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: read-pods
subjects:
- kind: User
  name: jane
  apiGroup: rbac.authorization.k8s.io
roleRef:
  name: pod-reader
  apiGroup: rbac.authorization.k8s.io
  kind: Role
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # kind -> apiGroup -> name in roleRef
        roleref_start = formatted.find("roleRef:")
        roleref_section = formatted[roleref_start:]
        kind_pos = roleref_section.find("kind: Role")
        apigroup_pos = roleref_section.find("apiGroup:")
        name_pos = roleref_section.find("name: pod-reader")
        assert kind_pos < apigroup_pos < name_pos

    def test_role_top_level_ordering(self):
        content = """rules:
- apiGroups: [""]
  resources: ["pods"]
  verbs: ["get"]
kind: Role
metadata:
  name: pod-reader
apiVersion: rbac.authorization.k8s.io/v1
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # apiVersion -> kind -> metadata -> rules
        api_pos = formatted.find("apiVersion:")
        kind_pos = formatted.find("kind:")
        metadata_pos = formatted.find("metadata:")
        rules_pos = formatted.find("rules:")
        assert api_pos < kind_pos < metadata_pos < rules_pos

    def test_rolebinding_top_level_ordering(self):
        content = """roleRef:
  kind: Role
  name: pod-reader
  apiGroup: rbac.authorization.k8s.io
subjects:
- kind: User
  name: jane
  apiGroup: rbac.authorization.k8s.io
kind: RoleBinding
metadata:
  name: read-pods
apiVersion: rbac.authorization.k8s.io/v1
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # apiVersion -> kind -> metadata -> subjects -> roleRef
        api_pos = formatted.find("apiVersion:")
        kind_pos = formatted.find("kind:")
        metadata_pos = formatted.find("metadata:")
        subjects_pos = formatted.find("subjects:")
        roleref_pos = formatted.find("roleRef:")
        assert api_pos < kind_pos < metadata_pos < subjects_pos < roleref_pos

    def test_rbac_idempotent(self):
        content = """apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: read-pods
subjects:
- kind: User
  apiGroup: rbac.authorization.k8s.io
  name: jane
roleRef:
  kind: Role
  apiGroup: rbac.authorization.k8s.io
  name: pod-reader
"""
        formatted1, _ = format_yaml_content(content)
        formatted2, _ = format_yaml_content(formatted1)
        assert formatted1 == formatted2

    def test_role_with_comments(self):
        content = """apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: pod-reader
# Pod read access
rules:
- verbs: ["get", "list"]  # read-only
  resources: ["pods"]
  apiGroups: [""]
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        assert "# Pod read access" in formatted
        assert "# read-only" in formatted


class TestMalformedManifests:
    """Tests for malformed or edge-case K8s manifests."""

    def test_api_version_is_number(self):
        """apiVersion as a number should not be treated as K8s manifest."""
        doc = parse_yaml("""
apiVersion: 1
kind: Deployment
metadata:
  name: test
""")
        assert is_k8s_manifest(doc) is False

    def test_api_version_is_list(self):
        """apiVersion as a list should not be treated as K8s manifest."""
        doc = parse_yaml("""
apiVersion:
  - v1
  - v2
kind: Deployment
metadata:
  name: test
""")
        assert is_k8s_manifest(doc) is False

    def test_kind_is_number(self):
        """kind as a number should not be treated as K8s manifest."""
        doc = parse_yaml("""
apiVersion: v1
kind: 123
metadata:
  name: test
""")
        assert is_k8s_manifest(doc) is False

    def test_kind_is_list(self):
        """kind as a list should not be treated as K8s manifest."""
        doc = parse_yaml("""
apiVersion: v1
kind:
  - Deployment
  - Service
metadata:
  name: test
""")
        assert is_k8s_manifest(doc) is False

    def test_empty_document(self):
        """Empty YAML document should be handled gracefully."""
        doc = parse_yaml("")
        assert doc is None
        # Explicit None check for is_k8s_manifest
        assert is_k8s_manifest(None) is False

    def test_scalar_document(self):
        """Scalar YAML value should not crash."""
        doc = parse_yaml("just a string")
        assert is_k8s_manifest(doc) is False

    def test_list_document(self):
        """List YAML document should not crash."""
        doc = parse_yaml("""
- item1
- item2
""")
        assert is_k8s_manifest(doc) is False

    def test_null_metadata(self):
        """null metadata should be handled gracefully."""
        content = """apiVersion: apps/v1
kind: Deployment
metadata: null
spec:
  replicas: 1
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True

    def test_null_spec(self):
        """null spec should be handled gracefully."""
        content = """apiVersion: v1
kind: ServiceAccount
metadata:
  name: test
spec: null
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True


class TestDeeplyNested:
    """Tests for deeply nested structures."""

    def test_deep_container_nesting(self):
        """Test formatting of deeply nested container spec."""
        content = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: test
spec:
  replicas: 1
  selector:
    matchLabels:
      app: test
  template:
    metadata:
      labels:
        app: test
    spec:
      containers:
      - name: app
        image: nginx
        livenessProbe:
          httpGet:
            path: /health
            port: 8080
            httpHeaders:
            - name: X-Custom-Header
              value: test
          initialDelaySeconds: 5
        env:
        - name: CONFIG
          valueFrom:
            configMapKeyRef:
              name: my-config
              key: config.json
        volumeMounts:
        - name: data
          mountPath: /data
          subPath: app-data
      volumes:
      - name: data
        persistentVolumeClaim:
          claimName: my-pvc
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # Verify deep nesting is preserved and formatted
        assert "httpHeaders:" in formatted
        assert "configMapKeyRef:" in formatted
        assert "persistentVolumeClaim:" in formatted

    def test_cronjob_triple_nesting(self):
        """Test CronJob with triple-nested template structure."""
        content = """apiVersion: batch/v1
kind: CronJob
metadata:
  name: test
spec:
  schedule: "0 * * * *"
  jobTemplate:
    metadata:
      labels:
        job: test
    spec:
      template:
        metadata:
          labels:
            pod: test
        spec:
          restartPolicy: OnFailure
          containers:
          - name: job
            image: busybox
            command: ["echo", "hello"]
            resources:
              limits:
                memory: 64Mi
              requests:
                memory: 32Mi
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        # Verify triple nesting is handled
        assert "jobTemplate:" in formatted
        assert "restartPolicy: OnFailure" in formatted
        # resources ordering: requests before limits
        requests_pos = formatted.find("requests:")
        limits_pos = formatted.find("limits:")
        assert requests_pos < limits_pos


class TestLargeFiles:
    """Tests for larger files to ensure no performance issues."""

    def test_many_containers(self):
        """Test formatting a deployment with many containers."""
        containers = "\n".join([
            f"""      - name: container-{i}
        image: nginx:{i}
        ports:
        - containerPort: {8080 + i}"""
            for i in range(10)
        ])
        content = f"""apiVersion: apps/v1
kind: Deployment
metadata:
  name: large-deployment
spec:
  replicas: 1
  selector:
    matchLabels:
      app: test
  template:
    metadata:
      labels:
        app: test
    spec:
      containers:
{containers}
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        for i in range(10):
            assert f"container-{i}" in formatted

    def test_multi_document_many_docs(self):
        """Test formatting a file with many documents using fixtures."""
        docs = [minimal_service(name=f"service-{i}", port=80 + i) for i in range(10)]
        content = "---\n".join(docs)
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        for i in range(10):
            assert f"service-{i}" in formatted


class TestFixtureBasedValidation:
    """Tests using fixture helpers to validate basic functionality."""

    def test_deployment_fixture_formats(self):
        """Verify the deployment fixture produces valid, formattable YAML."""
        content = minimal_deployment("my-app", replicas=3)
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        assert "my-app" in formatted
        assert "replicas: 3" in formatted

    def test_service_fixture_formats(self):
        """Verify the service fixture produces valid, formattable YAML."""
        content = minimal_service("my-svc", port=8080)
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        assert "my-svc" in formatted
        assert "port: 8080" in formatted

    def test_pod_fixture_formats(self):
        """Verify the pod fixture produces valid, formattable YAML."""
        content = minimal_pod("my-pod")
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        assert "my-pod" in formatted

    def test_mixed_fixtures_multi_doc(self):
        """Test multi-document with mixed resource types from fixtures."""
        content = f"""{minimal_deployment("app")}---
{minimal_service("app-svc")}---
{minimal_pod("debug-pod")}"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        assert "kind: Deployment" in formatted
        assert "kind: Service" in formatted
        assert "kind: Pod" in formatted


class TestStdinMode:
    """Tests for filter mode ('-' reads stdin and writes stdout)."""

    UNFORMATTED = "kind: Service\napiVersion: v1\nmetadata:\n  name: test\n"
    FORMATTED = "apiVersion: v1\nkind: Service\nmetadata:\n  name: test\n"

    @pytest.fixture
    def run_cli(self, monkeypatch, capsys):
        def run(*args: str, stdin: str = ""):
            monkeypatch.setattr(sys, "argv", ["k8s-yaml-fmt", *args])
            monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
            with pytest.raises(SystemExit) as exit_info:
                main()
            captured = capsys.readouterr()
            return exit_info.value.code, captured.out, captured.err

        return run

    def test_formats_stdin_to_stdout(self, run_cli):
        exit_code, out, err = run_cli("-", stdin=self.UNFORMATTED)
        assert exit_code == 0
        assert out == self.FORMATTED
        assert err == ""

    def test_already_formatted_input_is_echoed(self, run_cli):
        exit_code, out, _ = run_cli("-", stdin=self.FORMATTED)
        assert exit_code == 0
        assert out == self.FORMATTED

    def test_non_k8s_input_is_passed_through_unchanged(self, run_cli):
        content = "version: '3'\nservices:\n  web:\n    image: nginx\n"
        exit_code, out, _ = run_cli("-", stdin=content)
        assert exit_code == 0
        assert out == content

    def test_empty_input_yields_empty_output(self, run_cli):
        exit_code, out, _ = run_cli("-", stdin="")
        assert exit_code == 0
        assert out == ""

    def test_check_reports_needed_changes_on_stderr_without_stdout(self, run_cli):
        exit_code, out, err = run_cli("--check", "-", stdin=self.UNFORMATTED)
        assert exit_code == 1
        assert out == ""
        assert "Would reformat: <stdin>" in err

    def test_check_passes_for_formatted_input(self, run_cli):
        exit_code, out, err = run_cli("--check", "-", stdin=self.FORMATTED)
        assert exit_code == 0
        assert out == ""
        assert err == ""

    def test_diff_shows_changes_on_stdout(self, run_cli):
        exit_code, out, _ = run_cli("--diff", "-", stdin=self.UNFORMATTED)
        assert exit_code == 1
        assert "--- <stdin>" in out
        assert "+++ <stdin>" in out
        assert "+apiVersion: v1" in out

    def test_diff_is_empty_for_formatted_input(self, run_cli):
        exit_code, out, _ = run_cli("--diff", "-", stdin=self.FORMATTED)
        assert exit_code == 0
        assert out == ""

    def test_invalid_yaml_exits_with_error_and_writes_no_stdout(self, run_cli):
        exit_code, out, err = run_cli("-", stdin="apiVersion: v1\nkind: [unclosed\n")
        assert exit_code == 2
        assert out == ""
        assert "YAML error in <stdin>" in err

    def test_verbose_status_goes_to_stderr(self, run_cli):
        _, out, err = run_cli("-v", "-", stdin=self.UNFORMATTED)
        assert out == self.FORMATTED
        assert "Reformatted: <stdin>" in err

    def test_verbose_reports_skipped_non_k8s_input_on_stderr(self, run_cli):
        content = "key: value\n"
        _, out, err = run_cli("-v", "-", stdin=content)
        assert out == content
        assert "Skipped (not a K8s manifest): <stdin>" in err

    def test_stdin_cannot_be_combined_with_files(self, run_cli):
        exit_code, out, err = run_cli("-", "deployment.yaml", stdin=self.UNFORMATTED)
        assert exit_code == 2
        assert out == ""
        assert "cannot be combined" in err

    def test_stdin_filename_requires_stdin_marker(self, run_cli):
        exit_code, _, err = run_cli("--stdin-filename", "a.yaml", "deployment.yaml")
        assert exit_code == 2
        assert "--stdin-filename requires '-'" in err

    def test_stdin_filename_is_used_in_messages(self, run_cli):
        _, _, err = run_cli("--check", "--stdin-filename", "k8s/service.yaml", "-", stdin=self.UNFORMATTED)
        assert "Would reformat: k8s/service.yaml" in err

    def test_stdin_filename_selects_config_relative_to_that_file(self, run_cli, tmp_path, monkeypatch):
        project = tmp_path / "project"
        (project / "manifests").mkdir(parents=True)
        (project / ".git").mkdir()
        (project / CONFIG_FILE_NAME).write_text("additional_kinds:\n  Widget:\n    - size\n    - color\n")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        widget = "apiVersion: example.com/v1\nkind: Widget\nspec:\n  color: red\n  size: 3\n"

        _, without_filename, _ = run_cli("-", stdin=widget)
        _, with_filename, _ = run_cli(
            "--stdin-filename", str(project / "manifests" / "widget.yaml"), "-", stdin=widget
        )

        assert without_filename == widget
        assert with_filename == "apiVersion: example.com/v1\nkind: Widget\nspec:\n  size: 3\n  color: red\n"

    def test_explicit_config_is_honored_in_stdin_mode(self, run_cli, tmp_path):
        config_file = tmp_path / "custom.yaml"
        config_file.write_text("indent: 4\n")
        content = "apiVersion: v1\nkind: Service\nmetadata:\n  name: test\n  labels:\n    app: x\n"
        _, out, _ = run_cli("--config", str(config_file), "-", stdin=content)
        assert "    name: test" in out

    def test_undecodable_stdin_is_reported_as_error(self, monkeypatch, capsys):
        class UndecodableStdin:
            def read(self):
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

        monkeypatch.setattr(sys, "stdin", UndecodableStdin())
        assert format_stdin() is None
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Error reading <stdin>" in captured.err

    def test_files_are_still_formatted_in_place(self, run_cli, tmp_path):
        target = tmp_path / "service.yaml"
        target.write_text(self.UNFORMATTED)
        exit_code, _, _ = run_cli(str(target))
        assert exit_code == 0
        assert target.read_text() == self.FORMATTED


class TestStatefulSetVolumeClaimTemplates:
    """Tests for formatting embedded PVCs in StatefulSet.spec.volumeClaimTemplates."""

    UNFORMATTED = """apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: db
spec:
  selector:
    matchLabels:
      app: db
  serviceName: db
  template:
    metadata:
      labels:
        app: db
    spec:
      containers:
      - name: db
        image: postgres
  volumeClaimTemplates:
  - spec:
      resources:
        limits:
          storage: 20Gi
        requests:
          storage: 10Gi
      selector:
        matchExpressions:
        - key: tier
          operator: In
          values: [fast]
        matchLabels:
          disk: ssd
      storageClassName: fast
      accessModes: [ReadWriteOnce]
    metadata:
      labels:
        app: db
      name: data
"""

    FORMATTED = """apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: db
spec:
  selector:
    matchLabels:
      app: db
  serviceName: db
  template:
    metadata:
      labels:
        app: db
    spec:
      containers:
      - name: db
        image: postgres
  volumeClaimTemplates:
  - metadata:
      name: data
      labels:
        app: db
    spec:
      accessModes: [ReadWriteOnce]
      selector:
        matchLabels:
          disk: ssd
        matchExpressions:
        - key: tier
          operator: In
          values: [fast]
      resources:
        requests:
          storage: 10Gi
        limits:
          storage: 20Gi
      storageClassName: fast
"""

    def test_volume_claim_templates_are_formatted_like_pvcs(self):
        formatted, has_k8s = format_yaml_content(self.UNFORMATTED)
        assert has_k8s is True
        assert formatted == self.FORMATTED

    def test_comment_inside_volume_claim_template_is_preserved(self):
        content = self.UNFORMATTED.replace(
            "      storageClassName: fast\n",
            "      storageClassName: fast  # keep fast storage\n",
        ).replace("  - spec:\n", "  # data volume\n  - spec:\n")
        formatted, _ = format_yaml_content(content)
        assert "storageClassName: fast  # keep fast storage" in formatted
        assert "  # data volume\n  - metadata:" in formatted
        assert formatted.replace("  # data volume\n", "").replace("  # keep fast storage", "") == self.FORMATTED

    def test_formatted_volume_claim_templates_stay_unchanged(self):
        formatted, _ = format_yaml_content(self.FORMATTED)
        assert formatted == self.FORMATTED

    def test_standalone_pvc_resources_are_ordered(self):
        content = """apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: data
spec:
  resources:
    limits:
      storage: 20Gi
    requests:
      storage: 10Gi
  accessModes: [ReadWriteOnce]
"""
        formatted, _ = format_yaml_content(content)
        assert formatted.index("accessModes:") < formatted.index("resources:")
        assert formatted.index("requests:") < formatted.index("limits:")


class TestStandardResourcesAndSopsProtection:
    """Tests for newly added standard K8s kinds and strict SOPS preservation."""

    def test_standard_kinds_supported(self):
        expected = [
            "ConfigMap",
            "Secret",
            "Namespace",
            "StorageClass",
            "IngressClass",
            "LimitRange",
            "ResourceQuota",
            "PriorityClass",
            "RuntimeClass",
            "Endpoints",
            "EndpointSlice",
            "Lease",
            "CustomResourceDefinition",
            "APIService",
            "MutatingWebhookConfiguration",
            "ValidatingWebhookConfiguration",
            "ValidatingAdmissionPolicy",
            "ValidatingAdmissionPolicyBinding",
            "CSIDriver",
            "VolumeAttachment",
            "CertificateSigningRequest",
            "FlowSchema",
            "PriorityLevelConfiguration",
        ]
        for kind in expected:
            assert kind in SPEC_ORDERS, f"{kind} should be supported"

    def test_unformatted_normal_secret_is_formatted(self):
        content = """type: Opaque
data:
  password: cGFzc3dvcmQ=
metadata:
  labels:
    app: web
  name: my-secret
kind: Secret
apiVersion: v1
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is True
        lines = formatted.strip().splitlines()
        assert lines[0] == "apiVersion: v1"
        assert lines[1] == "kind: Secret"
        assert formatted.find("metadata:") < formatted.find("data:") < formatted.find("type:")
        assert formatted.find("name: my-secret") < formatted.find("labels:")

    def test_unformatted_configmap_and_storageclass_are_formatted(self):
        cm = """data:
  key: value
kind: ConfigMap
metadata:
  name: app-config
apiVersion: v1
"""
        formatted_cm, has_k8s_cm = format_yaml_content(cm)
        assert has_k8s_cm is True
        assert formatted_cm.startswith("apiVersion: v1\nkind: ConfigMap\nmetadata:\n")

        sc = """reclaimPolicy: Retain
provisioner: kubernetes.io/aws-ebs
kind: StorageClass
metadata:
  name: fast
apiVersion: storage.k8s.io/v1
"""
        formatted_sc, has_k8s_sc = format_yaml_content(sc)
        assert has_k8s_sc is True
        assert formatted_sc.find("apiVersion:") < formatted_sc.find("kind:") < formatted_sc.find("metadata:")
        assert formatted_sc.find("provisioner:") < formatted_sc.find("reclaimPolicy:")

    def test_sops_encrypted_secret_with_out_of_order_keys_is_byte_for_byte_unchanged(self):
        content = """data:
    password: ENC[AES256_GCM,data:abc123==,iv:xyz,tag:def]
kind: Secret
apiVersion: v1
metadata:
    name: my-secret
type: Opaque
sops:
    age:
        - recipient: age1abc123
          enc: |
            -----BEGIN AGE ENCRYPTED FILE-----
            ...
            -----END AGE ENCRYPTED FILE-----
    mac: ENC[AES256_GCM,data:mac123,iv:maciv,tag:mactag]
    version: 3.8.1
"""
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is False
        assert formatted == content

    def test_sops_fixture_file_remains_byte_for_byte_unchanged(self, tmp_path):
        fixture_path = Path(__file__).parent / "test" / "secret.sops.yaml"
        original = fixture_path.read_text(encoding="utf-8")

        formatted, has_k8s = format_yaml_content(original)
        assert has_k8s is False
        assert formatted == original

        copied = tmp_path / "secret.sops.yaml"
        copied.write_text(original, encoding="utf-8")
        result = format_file(copied)
        assert result is FileResult.UNCHANGED
        assert copied.read_text(encoding="utf-8") == original

    def test_multidoc_with_normal_manifest_and_sops_secret_preserves_sops_byte_for_byte(self):
        normal_cm = """data:
  key: value
kind: ConfigMap
metadata:
  name: my-config
apiVersion: v1
"""
        sops_secret = """data:
    password: ENC[AES256_GCM,data:abc123==,iv:xyz,tag:def]
kind: Secret
apiVersion: v1
metadata:
    name: my-secret
sops:
    mac: ENC[AES256_GCM,data:mac123,iv:maciv,tag:mactag]
    version: 3.8.1
"""
        content = multi_doc(normal_cm, sops_secret)
        formatted, has_k8s = format_yaml_content(content)
        assert has_k8s is False
        assert formatted == content

    def test_is_sops_encrypted_handles_plain_dict_and_non_mapping_sops(self):
        assert is_sops_encrypted({"kind": "Secret", "sops": {"mac": "ENC[...]"}}) is True
        assert is_sops_encrypted({"kind": "Secret", "sops": None}) is False
        assert is_sops_encrypted({"kind": "Secret", "sops": "not-a-dict"}) is False
        assert is_sops_encrypted("not-a-dict") is False


class TestFileModeErrors:
    """Parse and read errors in file mode must end with exit code 2."""

    UNFORMATTED = "kind: Service\napiVersion: v1\nmetadata:\n  name: test\n"
    FORMATTED = "apiVersion: v1\nkind: Service\nmetadata:\n  name: test\n"
    INVALID = "apiVersion: v1\nkind: [unclosed\n"

    @pytest.fixture
    def run_cli(self, monkeypatch, capsys):
        def run(*args: str):
            monkeypatch.setattr(sys, "argv", ["k8s-yaml-fmt", *args])
            with pytest.raises(SystemExit) as exit_info:
                main()
            captured = capsys.readouterr()
            return exit_info.value.code, captured.out, captured.err

        return run

    @pytest.mark.parametrize("mode", [[], ["--check"], ["--diff"]])
    def test_invalid_yaml_exits_with_error_and_leaves_file_untouched(self, run_cli, tmp_path, mode):
        target = tmp_path / "broken.yaml"
        target.write_text(self.INVALID)

        exit_code, _, err = run_cli(*mode, str(target))

        assert exit_code == 2
        assert "YAML error in" in err
        assert target.read_text() == self.INVALID

    def test_valid_file_is_formatted_despite_invalid_sibling(self, run_cli, tmp_path):
        valid = tmp_path / "service.yaml"
        valid.write_text(self.UNFORMATTED)
        broken = tmp_path / "broken.yaml"
        broken.write_text(self.INVALID)

        exit_code, _, _ = run_cli(str(broken), str(valid))

        assert exit_code == 2
        assert valid.read_text() == self.FORMATTED
        assert broken.read_text() == self.INVALID

    def test_error_takes_precedence_over_pending_changes_in_check_mode(self, run_cli, tmp_path):
        valid = tmp_path / "service.yaml"
        valid.write_text(self.UNFORMATTED)
        broken = tmp_path / "broken.yaml"
        broken.write_text(self.INVALID)

        exit_code, _, _ = run_cli("--check", str(valid), str(broken))

        assert exit_code == 2
        assert valid.read_text() == self.UNFORMATTED

    def test_undecodable_file_exits_with_error(self, run_cli, tmp_path):
        target = tmp_path / "latin1.yaml"
        target.write_bytes(b"apiVersion: v1\nkind: Service\nmetadata:\n  name: \xff\n")

        exit_code, _, err = run_cli("--check", str(target))

        assert exit_code == 2
        assert "Error reading" in err

    def test_unreadable_file_exits_with_error(self, run_cli, tmp_path):
        import os
        import stat

        target = tmp_path / "unreadable.yaml"
        target.write_text(self.FORMATTED)
        os.chmod(target, 0)
        try:
            if os.access(target, os.R_OK):
                pytest.skip("file permissions are not enforced for this user")
            exit_code, _, err = run_cli(str(target))
        finally:
            os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)

        assert exit_code == 2
        assert "Error reading" in err

    def test_formatted_file_still_exits_successfully(self, run_cli, tmp_path):
        target = tmp_path / "service.yaml"
        target.write_text(self.FORMATTED)

        exit_code, _, _ = run_cli("--check", str(target))

        assert exit_code == 0


class TestPodAndPodTemplateFormatting:
    """Pod, PodTemplate and ephemeralContainers must get full pod spec formatting."""

    POD = """apiVersion: v1
kind: Pod
metadata:
  name: x
spec:
  volumes:
    - configMap:
        name: c
      name: v
  initContainers:
    - image: busybox
      name: init
  containers:
    - image: nginx
      name: app
      volumeMounts:
        - mountPath: /c
          name: v
      env:
        - value: a
          name: A
      ports:
        - containerPort: 80
          name: http
"""
    POD_TEMPLATE = """kind: PodTemplate
apiVersion: v1
template:
  spec:
    volumes:
      - configMap:
          name: c
        name: v
    containers:
      - image: nginx
        name: app
        env:
          - value: a
            name: A
  metadata:
    labels:
      app: t
    name: t
metadata:
  name: x
"""

    def test_pod_spec_is_fully_formatted(self):
        formatted, has_k8s = format_yaml_content(self.POD)
        assert has_k8s is True
        assert formatted == """apiVersion: v1
kind: Pod
metadata:
  name: x
spec:
  initContainers:
  - name: init
    image: busybox
  containers:
  - name: app
    image: nginx
    ports:
    - name: http
      containerPort: 80
    env:
    - name: A
      value: a
    volumeMounts:
    - name: v
      mountPath: /c
  volumes:
  - name: v
    configMap:
      name: c
"""

    def test_pod_template_is_fully_formatted(self):
        formatted, has_k8s = format_yaml_content(self.POD_TEMPLATE)
        assert has_k8s is True
        assert formatted == """apiVersion: v1
kind: PodTemplate
metadata:
  name: x
template:
  metadata:
    name: t
    labels:
      app: t
  spec:
    containers:
    - name: app
      image: nginx
      env:
      - name: A
        value: a
    volumes:
    - name: v
      configMap:
        name: c
"""

    def test_pod_template_without_template_is_left_alone(self):
        content = "apiVersion: v1\nkind: PodTemplate\nmetadata:\n  name: x\n"
        formatted, _ = format_yaml_content(content)
        assert formatted == content

    def test_pod_template_with_non_mapping_template_does_not_crash(self):
        content = "apiVersion: v1\nkind: PodTemplate\nmetadata:\n  name: x\ntemplate: null\n"
        formatted, _ = format_yaml_content(content)
        assert "kind: PodTemplate" in formatted

    @pytest.mark.parametrize(
        "content",
        [
            """apiVersion: v1
kind: Pod
metadata:
  name: x
spec:
  ephemeralContainers:
    - image: busybox
      name: debug
      env:
        - value: '1'
          name: E
  containers:
    - name: app
      image: nginx
""",
            """apiVersion: apps/v1
kind: Deployment
metadata:
  name: x
spec:
  template:
    spec:
      ephemeralContainers:
        - image: busybox
          name: debug
          env:
            - value: '1'
              name: E
      containers:
        - name: app
          image: nginx
""",
        ],
    )
    def test_ephemeral_containers_are_formatted_like_containers(self, content):
        formatted, _ = format_yaml_content(content)
        assert "- name: debug\n" in formatted
        assert "name: debug\n" in formatted and formatted.index("- name: debug") < formatted.index("image: busybox\n")
        assert "- name: E\n" in formatted and formatted.index("- name: E") < formatted.index("value: '1'")
        assert formatted.index("  containers:") < formatted.index("  ephemeralContainers:")

    def test_ephemeral_containers_precede_volumes_in_pod_spec_order(self):
        assert SPEC_ORDERS["Pod"].index("containers") + 1 == SPEC_ORDERS["Pod"].index("ephemeralContainers")
        assert SPEC_ORDERS["Pod"].index("ephemeralContainers") + 1 == SPEC_ORDERS["Pod"].index("volumes")

    @pytest.mark.parametrize("case", ["POD", "POD_TEMPLATE"])
    def test_formatting_is_idempotent(self, case):
        formatted, _ = format_yaml_content(getattr(self, case))
        twice, _ = format_yaml_content(formatted)
        assert twice == formatted

    def test_comments_in_pod_are_preserved(self):
        content = """apiVersion: v1
kind: Pod
metadata:
  name: x
spec:
  containers:
    # the app container
    - image: nginx  # pinned
      name: app
"""
        formatted, _ = format_yaml_content(content)
        assert "# the app container" in formatted
        assert "# pinned" in formatted
        assert formatted.index("- name: app") < formatted.index("image: nginx")
        assert "# the app container\n  - name: app" in formatted

    def test_comments_in_pod_template_are_preserved(self):
        content = """apiVersion: v1
kind: PodTemplate
metadata:
  name: x
template:
  metadata:
    name: t  # template name
  spec:
    containers:
      - image: nginx
        name: app
"""
        formatted, _ = format_yaml_content(content)
        assert "name: t  # template name" in formatted
        assert "    - name: app\n      image: nginx\n" in formatted
