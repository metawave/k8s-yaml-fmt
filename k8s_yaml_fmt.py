#!/usr/bin/env python3
"""
Kubernetes YAML Formatter with idiomatic key ordering.

Ensures consistent key order for K8s manifests:
- Top level: apiVersion, kind, metadata, spec, data, stringData, ...
- metadata: name, namespace, labels, annotations
- spec fields: kind-specific ordering

Usage:
    k8s_yaml_fmt.py <file.yaml> [file2.yaml ...]
    k8s_yaml_fmt.py --check <file.yaml>    # Check only, exit 1 if changes needed
    k8s_yaml_fmt.py --diff <file.yaml>     # Show diff without modifying
    k8s_yaml_fmt.py - < in.yaml > out.yaml # Filter mode: stdin to stdout (for editors and pipelines)

Configuration:
    Create .k8s-yaml-fmt.yaml in your project root:

    additional_kinds:
      MyCustomResource:
        - field1
        - field2
"""

import argparse
import difflib
import enum
import re
import sys
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Optional

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import YAMLError, YAMLStreamError
from ruamel.yaml.tokens import CommentToken

# Config file name
CONFIG_FILE_NAME = ".k8s-yaml-fmt.yaml"

STDIN_MARKER = "-"
STDIN_DISPLAY_NAME = "<stdin>"

EXIT_OK = 0
EXIT_CHANGES_NEEDED = 1
EXIT_ERROR = 2


class FileResult(enum.Enum):
    UNCHANGED = "unchanged"
    CHANGED = "changed"
    ERROR = "error"


@dataclass
class Config:
    """Configuration for the formatter."""

    # Custom resource kinds with their spec field ordering
    additional_kinds: dict = field(default_factory=dict)

    # Formatting options
    indent: int = 2  # Mapping indent
    sequence_indent: int = 2  # Sequence indent
    sequence_offset: int = 0  # Offset for sequence items (0 or 2 common)
    line_width: int = 4096  # Max line width before wrapping (high = no wrap)

    def __post_init__(self):
        # sequence_indent must be >= sequence_offset + 2 for valid YAML output
        min_sequence_indent = self.sequence_offset + 2
        if self.sequence_indent < min_sequence_indent:
            self.sequence_indent = min_sequence_indent

    def get_spec_order(self, kind: str) -> list:
        """Get spec order for a kind, checking additional_kinds first."""
        if kind in self.additional_kinds:
            return self.additional_kinds[kind]
        return SPEC_ORDERS.get(kind, [])

    def is_supported_kind(self, kind: str) -> bool:
        """Check if a kind is supported (built-in or additional)."""
        return kind in SPEC_ORDERS or kind in self.additional_kinds


def find_config_file(start_path: Optional[Path] = None) -> Optional[Path]:
    """
    Find config file by searching:
    1. Current directory (or start_path)
    2. Parent directories up to git root or filesystem root
    3. Home directory
    """
    search_path = start_path or Path.cwd()

    # Search current and parent directories
    current = search_path.resolve()
    while current != current.parent:
        config_path = current / CONFIG_FILE_NAME
        if config_path.exists():
            return config_path
        # Stop at git root
        if (current / ".git").exists():
            break
        current = current.parent

    # Check home directory
    home_config = Path.home() / CONFIG_FILE_NAME
    if home_config.exists():
        return home_config

    return None


def _validated_int(data: dict, key: str, default: int, min_val: int = 1) -> int:
    """Get an integer config value with validation, returning default if invalid."""
    value = data.get(key, default)
    return value if isinstance(value, int) and value >= min_val else default


def load_config(config_path: Optional[Path] = None, search_start: Optional[Path] = None) -> Config:
    """Load configuration from file (or discover it starting at search_start) or return defaults."""
    if config_path is None:
        config_path = find_config_file(search_start)

    if config_path is None or not config_path.exists():
        return Config()

    try:
        yaml = YAML()
        with open(config_path) as f:
            data = yaml.load(f)

        if data is None:
            return Config()

        # Parse additional_kinds
        additional_kinds = {}
        if "additional_kinds" in data and isinstance(data["additional_kinds"], dict):
            for kind, fields in data["additional_kinds"].items():
                if isinstance(fields, list):
                    additional_kinds[kind] = fields

        sequence_indent = _validated_int(data, "sequence_indent", 2)
        sequence_offset = _validated_int(data, "sequence_offset", 0, min_val=0)

        # sequence_indent must be >= sequence_offset + 2 for valid YAML output
        min_sequence_indent = sequence_offset + 2
        if sequence_indent < min_sequence_indent:
            sequence_indent = min_sequence_indent

        return Config(
            additional_kinds=additional_kinds,
            indent=_validated_int(data, "indent", 2),
            sequence_indent=sequence_indent,
            sequence_offset=sequence_offset,
            line_width=_validated_int(data, "line_width", 4096),
        )

    except Exception as e:
        print(f"Warning: Failed to load config from {config_path}: {e}", file=sys.stderr)
        return Config()

# Key ordering definitions
TOP_LEVEL_ORDER = [
    "apiVersion",
    "kind",
    "metadata",
    "spec",
    "data",
    "binaryData",
    "stringData",
    "type",
    "immutable",
    # ServiceAccount
    "automountServiceAccountToken",
    "imagePullSecrets",
    "secrets",
    # RBAC
    "aggregationRule",
    "rules",
    "subjects",
    "roleRef",
    # Webhooks
    "webhooks",
    # StorageClass / VolumeAttributesClass
    "provisioner",
    "driverName",
    "parameters",
    "reclaimPolicy",
    "allowVolumeExpansion",
    "volumeBindingMode",
    "mountOptions",
    "allowedTopologies",
    # PriorityClass
    "value",
    "globalDefault",
    "preemptionPolicy",
    "description",
    # RuntimeClass
    "handler",
    "overhead",
    "scheduling",
    # EndpointSlice / Endpoints
    "addressType",
    "endpoints",
    "ports",
    "subsets",
    # PodTemplate
    "template",
    "status",
]

METADATA_ORDER = [
    "name",
    "namespace",
    "labels",
    "annotations",
    "ownerReferences",
    "finalizers",
]

# Spec orderings per kind
SPEC_ORDERS = {
    "Deployment": [
        "replicas",
        "selector",
        "strategy",
        "minReadySeconds",
        "revisionHistoryLimit",
        "progressDeadlineSeconds",
        "paused",
        "template",
    ],
    "Service": [
        "type",
        "selector",
        "ports",
        "clusterIP",
        "clusterIPs",
        "externalIPs",
        "externalName",
        "externalTrafficPolicy",
        "internalTrafficPolicy",
        "loadBalancerIP",
        "loadBalancerSourceRanges",
        "loadBalancerClass",
        "sessionAffinity",
        "sessionAffinityConfig",
        "ipFamilies",
        "ipFamilyPolicy",
    ],
    "Ingress": [
        "ingressClassName",
        "defaultBackend",
        "tls",
        "rules",
    ],
    "Pod": [
        "serviceAccountName",
        "serviceAccount",
        "automountServiceAccountToken",
        "nodeName",
        "nodeSelector",
        "affinity",
        "tolerations",
        "schedulerName",
        "priorityClassName",
        "priority",
        "securityContext",
        "hostNetwork",
        "hostPID",
        "hostIPC",
        "hostname",
        "subdomain",
        "dnsPolicy",
        "dnsConfig",
        "restartPolicy",
        "terminationGracePeriodSeconds",
        "activeDeadlineSeconds",
        "initContainers",
        "containers",
        "volumes",
        "imagePullSecrets",
    ],
    "StatefulSet": [
        "replicas",
        "selector",
        "serviceName",
        "podManagementPolicy",
        "updateStrategy",
        "revisionHistoryLimit",
        "minReadySeconds",
        "persistentVolumeClaimRetentionPolicy",
        "template",
        "volumeClaimTemplates",
    ],
    "DaemonSet": [
        "selector",
        "updateStrategy",
        "minReadySeconds",
        "revisionHistoryLimit",
        "template",
    ],
    "Job": [
        "parallelism",
        "completions",
        "completionMode",
        "backoffLimit",
        "activeDeadlineSeconds",
        "ttlSecondsAfterFinished",
        "suspend",
        "selector",
        "manualSelector",
        "template",
    ],
    "CronJob": [
        "schedule",
        "timeZone",
        "startingDeadlineSeconds",
        "concurrencyPolicy",
        "suspend",
        "successfulJobsHistoryLimit",
        "failedJobsHistoryLimit",
        "jobTemplate",
    ],
    "PersistentVolumeClaim": [
        "accessModes",
        "selector",
        "resources",
        "volumeName",
        "storageClassName",
        "volumeMode",
        "dataSource",
        "dataSourceRef",
    ],
    "PersistentVolume": [
        "capacity",
        "accessModes",
        "persistentVolumeReclaimPolicy",
        "storageClassName",
        "volumeMode",
        "mountOptions",
        "nodeAffinity",
    ],
    "ServiceAccount": [
        "secrets",
        "imagePullSecrets",
        "automountServiceAccountToken",
    ],
    "HorizontalPodAutoscaler": [
        "scaleTargetRef",
        "minReplicas",
        "maxReplicas",
        "metrics",
        "behavior",
    ],
    "NetworkPolicy": [
        "podSelector",
        "policyTypes",
        "ingress",
        "egress",
    ],
    "ReplicaSet": [
        "replicas",
        "selector",
        "minReadySeconds",
        "template",
    ],
    "PodDisruptionBudget": [
        "selector",
        "minAvailable",
        "maxUnavailable",
    ],
    # RBAC resources (no spec, but recognized for rules/subjects/roleRef formatting)
    "Role": [],
    "ClusterRole": [],
    "RoleBinding": [],
    "ClusterRoleBinding": [],
    # Core & config resources
    "ConfigMap": [],
    "Secret": [],
    "Namespace": [
        "finalizers",
    ],
    "LimitRange": [
        "limits",
    ],
    "ResourceQuota": [
        "hard",
        "scopes",
        "scopeSelector",
    ],
    "ReplicationController": [
        "replicas",
        "selector",
        "minReadySeconds",
        "template",
    ],
    "PodTemplate": [],
    # Networking & discovery
    "IngressClass": [
        "controller",
        "parameters",
    ],
    "Endpoints": [],
    "EndpointSlice": [],
    "IPAddress": [
        "parentRef",
    ],
    "ServiceCIDR": [
        "cidrs",
    ],
    # Storage
    "StorageClass": [],
    "VolumeAttributesClass": [],
    "CSIDriver": [
        "attachRequired",
        "podInfoOnMount",
        "volumeLifecycleModes",
        "storageCapacity",
        "fsGroupPolicy",
        "tokenRequests",
        "requiresRepublish",
        "seLinuxMount",
        "serviceAccountTokenInSecrets",
        "nodeAllocatableUpdatePeriodSeconds",
        "preventPodSchedulingIfMissing",
    ],
    "CSINode": [
        "drivers",
        "driverRegistrations",
    ],
    "VolumeAttachment": [
        "attacher",
        "source",
        "nodeName",
    ],
    # Scheduling, node & coordination
    "PriorityClass": [],
    "RuntimeClass": [],
    "Lease": [
        "holderIdentity",
        "leaseDurationSeconds",
        "acquireTime",
        "renewTime",
        "leaseTransitions",
        "strategy",
        "preferredHolder",
    ],
    # API extensions, admission & certificates
    "CustomResourceDefinition": [
        "group",
        "names",
        "scope",
        "versions",
        "conversion",
        "preserveUnknownFields",
    ],
    "APIService": [
        "service",
        "group",
        "version",
        "groupPriorityMinimum",
        "versionPriority",
        "insecureSkipTLSVerify",
        "caBundle",
    ],
    "MutatingWebhookConfiguration": [],
    "ValidatingWebhookConfiguration": [],
    "ValidatingAdmissionPolicy": [
        "paramKind",
        "matchConstraints",
        "matchConditions",
        "variables",
        "validations",
        "auditAnnotations",
        "failurePolicy",
    ],
    "ValidatingAdmissionPolicyBinding": [
        "policyName",
        "paramRef",
        "matchResources",
        "validationActions",
    ],
    "MutatingAdmissionPolicy": [
        "paramKind",
        "matchConstraints",
        "matchConditions",
        "variables",
        "mutations",
        "reinvocationPolicy",
        "failurePolicy",
    ],
    "MutatingAdmissionPolicyBinding": [
        "policyName",
        "paramRef",
        "matchResources",
    ],
    "CertificateSigningRequest": [
        "signerName",
        "request",
        "usages",
        "expirationSeconds",
        "username",
        "uid",
        "groups",
        "extra",
    ],
    "ClusterTrustBundle": [
        "signerName",
        "trustBundle",
    ],
    # Flow control, DRA & storage migration
    "FlowSchema": [
        "priorityLevelConfiguration",
        "matchingPrecedence",
        "distinguisherMethod",
        "rules",
    ],
    "PriorityLevelConfiguration": [
        "type",
        "limited",
        "exempt",
    ],
    "DeviceClass": [
        "selectors",
        "config",
        "extendedResourceName",
        "extendedResourceRequest",
    ],
    "DeviceTaintRule": [
        "deviceSelector",
        "taint",
    ],
    "ResourceClaim": [
        "devices",
    ],
    "ResourceClaimTemplate": [
        "metadata",
        "spec",
    ],
    "StorageVersionMigration": [
        "resource",
    ],
}

CONTAINER_ORDER = [
    "name",
    "image",
    "imagePullPolicy",
    "command",
    "args",
    "workingDir",
    "ports",
    "envFrom",
    "env",
    "resources",
    "volumeMounts",
    "volumeDevices",
    "livenessProbe",
    "readinessProbe",
    "startupProbe",
    "lifecycle",
    "securityContext",
    "stdin",
    "stdinOnce",
    "tty",
    "terminationMessagePath",
    "terminationMessagePolicy",
]

RESOURCES_ORDER = ["requests", "limits"]

PROBE_ORDER = [
    "httpGet",
    "tcpSocket",
    "exec",
    "grpc",
    "initialDelaySeconds",
    "periodSeconds",
    "timeoutSeconds",
    "successThreshold",
    "failureThreshold",
    "terminationGracePeriodSeconds",
]

HTTP_GET_ORDER = ["path", "port", "host", "scheme", "httpHeaders"]

PORT_ORDER = [
    "name",
    "containerPort",
    "hostPort",
    "protocol",
    "port",
    "targetPort",
    "nodePort",
]

ENV_ORDER = ["name", "value", "valueFrom"]

VOLUME_MOUNT_ORDER = [
    "name",
    "mountPath",
    "subPath",
    "subPathExpr",
    "readOnly",
    "mountPropagation",
]

VOLUME_ORDER = [
    "name",
    "configMap",
    "secret",
    "persistentVolumeClaim",
    "emptyDir",
    "hostPath",
    "projected",
    "downwardAPI",
    "nfs",
    "csi",
]

INGRESS_RULE_ORDER = ["host", "http"]
INGRESS_PATH_ORDER = ["path", "pathType", "backend"]
INGRESS_TLS_ORDER = ["hosts", "secretName"]

SELECTOR_ORDER = ["matchLabels", "matchExpressions"]

SERVICE_PORT_ORDER = ["name", "port", "targetPort", "protocol", "nodePort", "appProtocol"]

# RBAC ordering
RBAC_RULE_ORDER = [
    "apiGroups",
    "resources",
    "resourceNames",
    "verbs",
    "nonResourceURLs",
]

SUBJECT_ORDER = [
    "kind",
    "apiGroup",
    "name",
    "namespace",
]

ROLE_REF_ORDER = [
    "kind",
    "apiGroup",
    "name",
]


def copy_yaml_comments(source, dest, key_type: str = "map"):
    """
    Copy ruamel.yaml comments from source to dest.

    Args:
        source: Source CommentedMap or CommentedSeq
        dest: Destination CommentedMap or CommentedSeq
        key_type: "map" for dict keys, "seq" for list indices
    """
    if hasattr(source, "ca") and source.ca:
        dest.ca.comment = source.ca.comment
        if key_type == "map":
            for key in dest:
                if key in source.ca.items:
                    dest.ca.items[key] = source.ca.items[key]
        else:  # seq
            for idx in source.ca.items:
                if idx < len(dest):
                    dest.ca.items[idx] = source.ca.items[idx]
        if hasattr(source.ca, "end") and source.ca.end:
            dest.ca.end = source.ca.end





def _is_block_collection(value) -> bool:
    if not isinstance(value, (CommentedMap, CommentedSeq)) or len(value) == 0:
        return False
    return not value.fa.flow_style()


def _split_inline(token) -> tuple:
    """Split a post comment token into its inline part and the full-line comments after it."""
    text = token.value
    if text.startswith("\n"):
        return None, token
    newline = text.find("\n")
    if newline == -1 or newline == len(text) - 1:
        return token, None
    inline = CommentToken(text[: newline + 1], token.start_mark, token.end_mark)
    rest = CommentToken(text[newline:], token.start_mark, token.end_mark)
    return inline, rest


def _key_slot(mapping: CommentedMap, key, index: int):
    item = mapping.ca.items.get(key)
    return item[index] if item else None


def _set_key_slot(mapping: CommentedMap, key, index: int, value) -> None:
    item = mapping.ca.items.get(key)
    if item is None:
        if value is None:
            return
        item = mapping.ca.items[key] = [None, None, None, None]
    item[index] = value


def _map_keys(mapping: CommentedMap) -> list:
    if getattr(mapping, "merge", None):
        return [key for key, _ in mapping.non_merged_items()]
    return list(mapping.keys())


def _seq_post(seq: CommentedSeq, index: int):
    entry = seq.ca.items.get(index)
    return entry[0] if entry else None


def _set_seq_post(seq: CommentedSeq, index: int, value) -> None:
    entry = seq.ca.items.get(index)
    if entry is None:
        if value is None:
            return
        entry = seq.ca.items[index] = [None, None, None, None]
    entry[0] = value


def _take_trailing_comments(node) -> list:
    """Remove and return the full-line comments stored at the very end of a block collection."""
    if not _is_block_collection(node):
        return []
    if isinstance(node, CommentedMap):
        return _take_trailing_after_key(node, _map_keys(node)[-1])
    if node.ca.end:
        taken = [_as_pre_comment(t) for t in node.ca.end]
        node.ca.end = []
        return [t for t in taken if t.value]
    last = len(node) - 1
    if _is_block_collection(node[last]):
        return _take_trailing_comments(node[last])
    post = _seq_post(node, last)
    if post is not None:
        inline, rest = _split_inline(post)
        _set_seq_post(node, last, inline)
        if rest is None:
            return []
        rest = _as_pre_comment(rest)
        return [rest] if rest.value else []
    return []


def _as_pre_comment(token):
    """A post comment token starts with the line break that ends the previous line; drop it."""
    if token.value.startswith("\n"):
        return CommentToken(token.value[1:], token.start_mark, token.end_mark)
    return token


def _dedent_comment(token):
    """Drop indentation stored in the text; the emitter indents pre comments by their column."""
    if token.value.startswith("\n"):
        return token  # after a line break the emitter does not indent; keep the stored spaces
    lines = token.value.split("\n")
    stripped = "\n".join(line.lstrip(" ") if line.lstrip(" ").startswith("#") else line for line in lines)
    if stripped == token.value:
        return token
    return CommentToken(stripped, token.start_mark, token.end_mark)


def _as_post_comment(token):
    """Post comments that follow a line must start with a line break, otherwise they become inline."""
    if token.value.startswith("\n"):
        return token
    return CommentToken("\n" + token.value, token.start_mark, token.end_mark)


def _take_trailing_after_key(mapping: CommentedMap, key) -> list:
    """Remove and return the full-line comments that follow mapping[key] in the output."""
    post = _key_slot(mapping, key, 2)
    if post is not None:
        inline, rest = _split_inline(post)
        _set_key_slot(mapping, key, 2, inline)
        if rest is not None:
            rest = _as_pre_comment(rest)
            return [rest] if rest.value else []
    return _take_trailing_comments(mapping[key])


def _append_after_node(node, tokens: list) -> bool:
    """Append full-line comment tokens at the end of a block collection. Returns False if impossible."""
    if not tokens:
        return True
    if not _is_block_collection(node):
        return False
    if isinstance(node, CommentedSeq):
        last = len(node) - 1
        if node.ca.end:
            node.ca.end = list(node.ca.end) + tokens
            return True
        if _is_block_collection(node[last]) and _append_after_node(node[last], tokens):
            return True
        post = _seq_post(node, last)
        if post is not None and not post.value.startswith("\n") and post.value.endswith("\n"):
            _set_seq_post(node, last, CommentToken(post.value + "".join(t.value for t in tokens), post.start_mark, post.end_mark))
        else:
            node.ca.end = tokens
        return True
    return _append_after_key(node, _map_keys(node)[-1], tokens)


def _append_after_key(mapping: CommentedMap, key, tokens: list) -> None:
    """Append full-line comment tokens after the content of mapping[key]."""
    if not tokens:
        return True
    value = mapping[key]
    if _is_block_collection(value) and _append_after_node(value, tokens):
        return True
    post = _key_slot(mapping, key, 2)
    joined = "".join(_as_post_comment(t).value for t in tokens)
    if post is not None:
        separator = "" if post.value.endswith("\n") else "\n"
        _set_key_slot(mapping, key, 2, CommentToken(post.value + separator + joined, post.start_mark, post.end_mark))
    else:
        _set_key_slot(mapping, key, 2, CommentToken(joined, tokens[0].start_mark, tokens[0].end_mark))
    return True


def _take_leading_comments_of_first_key(mapping: CommentedMap) -> list:
    """Remove and return comments that stand above the first key of the mapping."""
    taken = []
    comment = mapping.ca.comment
    if not comment:
        return taken
    if len(comment) > 1 and comment[1]:
        first_key_column = mapping.lc.col
        kept = []
        for token in comment[1]:
            if token.start_mark is not None and token.start_mark.column > first_key_column and not token.value.startswith("\n"):
                kept.append(token)  # inline comment after an anchor on the parent line
            else:
                taken.append(token)
        # Mutate in place: the parent mapping may share this list as its value-pre comment.
        comment[1][:] = kept
    if comment[0] is not None:
        inline, rest = _split_inline(comment[0])
        if rest is not None and rest.value.strip():
            comment[0] = inline
            taken.append(rest)
    return taken


def reassociate_comments(mapping: CommentedMap) -> tuple:
    """
    Attach full-line comments that stand above a key to that key (in its pre-key slot),
    so that they move together with the key when the mapping is reordered.

    Returns the comments that follow the last key, which belong at the end of the mapping.
    """
    keys = _map_keys(mapping)
    leading = {keys[0]: _take_leading_comments_of_first_key(mapping)}
    for previous, key in zip(keys, keys[1:]):
        leading[key] = _take_trailing_after_key(mapping, previous)
        pre = _key_slot(mapping, key, 1)
        if pre:
            leading[key] = leading[key] + list(pre)
            _set_key_slot(mapping, key, 1, None)
    trailing = _take_trailing_after_key(mapping, keys[-1])

    for key, tokens in leading.items():
        if tokens:
            existing = _key_slot(mapping, key, 1) or []
            _set_key_slot(mapping, key, 1, list(existing) + [_dedent_comment(t) for t in tokens])
    return trailing


def sort_map(data: CommentedMap, key_order: list) -> CommentedMap:
    """Sort a CommentedMap according to key_order, preserving comments."""
    if not isinstance(data, CommentedMap):
        return data

    trailing = reassociate_comments(data) if data else []

    result = CommentedMap()

    # First add keys in specified order
    for key in key_order:
        if key in data:
            result[key] = data[key]

    # Then add remaining keys in original order (not alphabetically, to preserve intent)
    for key in data.keys():
        if key not in result:
            result[key] = data[key]

    copy_yaml_comments(data, result, key_type="map")
    if trailing:
        _append_after_key(result, list(result.keys())[-1], trailing)
    return result


def format_list(items: CommentedSeq, item_formatter) -> CommentedSeq:
    """Format each item in a list."""
    if not isinstance(items, (list, CommentedSeq)):
        return items

    result = CommentedSeq()
    for item in items:
        if isinstance(item, CommentedMap):
            result.append(item_formatter(item))
        else:
            result.append(item)

    copy_yaml_comments(items, result, key_type="seq")
    return result


def _format_list_field(obj: CommentedMap, key: str, order: list):
    """Format a list field in-place if present and non-empty."""
    if key in obj and obj[key]:
        obj[key] = format_list(obj[key], lambda item: sort_map(item, order))


def format_container(container: CommentedMap) -> CommentedMap:
    """Format a container spec. Caller must ensure container is a CommentedMap."""
    container = sort_map(container, CONTAINER_ORDER)

    _format_list_field(container, "ports", PORT_ORDER)
    _format_list_field(container, "env", ENV_ORDER)
    _format_list_field(container, "volumeMounts", VOLUME_MOUNT_ORDER)

    if "resources" in container:
        container["resources"] = sort_map(container["resources"], RESOURCES_ORDER)

    for probe_key in ["livenessProbe", "readinessProbe", "startupProbe"]:
        if probe_key in container and container[probe_key]:
            container[probe_key] = sort_map(container[probe_key], PROBE_ORDER)
            if "httpGet" in container[probe_key]:
                container[probe_key]["httpGet"] = sort_map(container[probe_key]["httpGet"], HTTP_GET_ORDER)

    return container


def format_pod_spec(spec: CommentedMap) -> CommentedMap:
    """Format a pod spec (used in Pod, Deployment.spec.template.spec, etc.)."""
    if not isinstance(spec, CommentedMap):
        return spec

    spec = sort_map(spec, SPEC_ORDERS["Pod"])

    for container_key in ["initContainers", "containers"]:
        if container_key in spec and spec[container_key]:
            spec[container_key] = format_list(spec[container_key], format_container)

    _format_list_field(spec, "volumes", VOLUME_ORDER)

    return spec


def format_selector(selector: CommentedMap) -> CommentedMap:
    """Format a selector. Caller must ensure selector is a CommentedMap."""
    return sort_map(selector, SELECTOR_ORDER)


def format_ingress_rules(rules) -> CommentedSeq:
    """Format Ingress rules."""

    def format_rule(rule):
        if not isinstance(rule, CommentedMap):
            return rule
        rule = sort_map(rule, INGRESS_RULE_ORDER)
        if "http" in rule and isinstance(rule["http"], CommentedMap):
            if "paths" in rule["http"]:
                rule["http"]["paths"] = format_list(rule["http"]["paths"], lambda p: sort_map(p, INGRESS_PATH_ORDER))
        return rule

    return format_list(rules, format_rule)


def format_ingress_tls(tls) -> CommentedSeq:
    """Format Ingress TLS entries."""
    return format_list(tls, lambda t: sort_map(t, INGRESS_TLS_ORDER))


def format_template(template: CommentedMap, spec_formatter) -> CommentedMap:
    """
    Format a template (used in Deployment.spec.template, CronJob.spec.jobTemplate, etc.).
    Caller must ensure template is a CommentedMap.

    Args:
        template: The template CommentedMap to format
        spec_formatter: Callable to format the nested spec (e.g., format_pod_spec or format_spec)
    """
    if "metadata" in template:
        template["metadata"] = sort_map(template["metadata"], METADATA_ORDER)
    if "spec" in template:
        template["spec"] = spec_formatter(template["spec"])

    return sort_map(template, ["metadata", "spec"])


def format_pvc_template(template: CommentedMap, config: Optional[Config] = None) -> CommentedMap:
    """Format an embedded PersistentVolumeClaim, e.g. an entry of StatefulSet.spec.volumeClaimTemplates."""
    return format_template(template, lambda spec: format_spec(spec, "PersistentVolumeClaim", config))


def format_spec(spec: CommentedMap, kind: str, config: Optional[Config] = None) -> CommentedMap:
    """Format spec section based on resource kind."""
    if not isinstance(spec, CommentedMap):
        return spec

    spec_order = config.get_spec_order(kind) if config else SPEC_ORDERS.get(kind, [])
    spec = sort_map(spec, spec_order)

    # Format selector if present
    if "selector" in spec and isinstance(spec["selector"], CommentedMap):
        spec["selector"] = format_selector(spec["selector"])

    if kind == "PersistentVolumeClaim" and isinstance(spec.get("resources"), CommentedMap):
        spec["resources"] = sort_map(spec["resources"], RESOURCES_ORDER)

    # Format template.spec for workload resources
    if "template" in spec and isinstance(spec["template"], CommentedMap):
        spec["template"] = format_template(spec["template"], format_pod_spec)

    # Format jobTemplate for CronJob
    if "jobTemplate" in spec and isinstance(spec["jobTemplate"], CommentedMap):
        spec["jobTemplate"] = format_template(
            spec["jobTemplate"],
            lambda s: format_spec(s, "Job", config),
        )

    if kind == "StatefulSet" and spec.get("volumeClaimTemplates"):
        spec["volumeClaimTemplates"] = format_list(
            spec["volumeClaimTemplates"],
            lambda item: format_pvc_template(item, config),
        )

    # Format Ingress specifics
    if kind == "Ingress":
        if "rules" in spec and spec["rules"]:
            spec["rules"] = format_ingress_rules(spec["rules"])
        if "tls" in spec and spec["tls"]:
            spec["tls"] = format_ingress_tls(spec["tls"])

    # Format Service ports
    if kind == "Service" and "ports" in spec and spec["ports"]:
        spec["ports"] = format_list(spec["ports"], lambda p: sort_map(p, SERVICE_PORT_ORDER))

    return spec


def is_sops_encrypted(doc: object) -> bool:
    """Check if document is SOPS-encrypted (has a mapping 'sops' metadata block)."""
    return isinstance(doc, dict) and isinstance(doc.get("sops"), dict)


def is_k8s_manifest(doc: CommentedMap, config: Optional[Config] = None) -> bool:
    """
    Check if document is a supported Kubernetes manifest.
    Requirements:
    - apiVersion exists and is a string
    - kind exists and is a supported type (built-in or from config)
    """
    if not isinstance(doc, CommentedMap):
        return False

    api_version = doc.get("apiVersion")
    kind = doc.get("kind")

    # apiVersion must be a string
    if not isinstance(api_version, str):
        return False

    # kind must be a supported type
    if not isinstance(kind, str):
        return False

    if config:
        return config.is_supported_kind(kind)
    return kind in SPEC_ORDERS


def format_document(doc: CommentedMap, config: Optional[Config] = None) -> CommentedMap:
    """Format a single K8s document."""
    if not isinstance(doc, CommentedMap):
        return doc

    # Skip SOPS-encrypted documents
    if is_sops_encrypted(doc):
        return doc

    # Skip non-K8s documents
    if not is_k8s_manifest(doc, config):
        return doc

    kind = doc.get("kind", "")

    # Sort top-level keys
    doc = sort_map(doc, TOP_LEVEL_ORDER)

    # Format metadata
    if "metadata" in doc and isinstance(doc["metadata"], CommentedMap):
        doc["metadata"] = sort_map(doc["metadata"], METADATA_ORDER)

    # Format spec
    if "spec" in doc and isinstance(doc["spec"], CommentedMap):
        doc["spec"] = format_spec(doc["spec"], kind, config)

    # Format RBAC resources (Role, ClusterRole, RoleBinding, ClusterRoleBinding)
    if kind in ("Role", "ClusterRole"):
        _format_list_field(doc, "rules", RBAC_RULE_ORDER)

    if kind in ("RoleBinding", "ClusterRoleBinding"):
        _format_list_field(doc, "subjects", SUBJECT_ORDER)
        if "roleRef" in doc and isinstance(doc["roleRef"], CommentedMap):
            doc["roleRef"] = sort_map(doc["roleRef"], ROLE_REF_ORDER)

    return doc


DOCUMENT_SEPARATOR = "---\n"
_DOCUMENT_START_LINE = re.compile(r"---(\s|$)")


def _split_leading_document_start(content: str) -> tuple[str, bool]:
    """
    Detect a leading '---' marker.

    Returns the blank and comment lines in front of the marker (the YAML parser drops them)
    and whether the marker exists. Without a marker the preamble is empty.
    """
    preamble_lines = []
    for line in content.splitlines(keepends=True):
        if not line.strip() or line.lstrip().startswith("#"):
            preamble_lines.append(line)
        elif _DOCUMENT_START_LINE.match(line):
            return "".join(preamble_lines), True
        else:
            break
    return "", False


def _dump_document(yaml: YAML, doc) -> str:
    """Serialize a single document; an empty document (None) yields an empty string."""
    if doc is None:
        return ""
    output = StringIO()
    yaml.dump(doc, output)
    text = output.getvalue()
    return text if text.endswith("\n") else text + "\n"


def format_yaml_content(content: str, config: Optional[Config] = None) -> tuple[str, bool]:
    """
    Format YAML content and return (formatted_string, has_k8s_manifests).
    Returns the original content unchanged if no K8s manifests are found.
    """
    # Use config formatting options or defaults
    indent = config.indent if config else 2
    sequence_indent = config.sequence_indent if config else 2
    sequence_offset = config.sequence_offset if config else 0
    line_width = config.line_width if config else 4096

    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = line_width
    yaml.indent(mapping=indent, sequence=sequence_indent, offset=sequence_offset)

    docs = list(yaml.load_all(content))

    if not docs:
        return content, False

    # Skip the entire file if any document is SOPS-encrypted so re-serialization never breaks SOPS MACs
    if any(is_sops_encrypted(doc) for doc in docs if doc is not None):
        return content, False

    has_k8s_manifests = any(is_k8s_manifest(doc, config) for doc in docs if doc is not None)

    if not has_k8s_manifests:
        return content, False

    preamble, has_explicit_start = _split_leading_document_start(content)
    segments = [_dump_document(yaml, format_document(doc, config)) for doc in docs]
    result = preamble + (DOCUMENT_SEPARATOR if has_explicit_start else "") + DOCUMENT_SEPARATOR.join(segments)
    if not preamble and not has_explicit_start:
        # Blank lines before the first line are not preserved by the parser; drop them for idempotence.
        result = result.lstrip("\n")

    return result, True


def _format_content(original: str, source: str, config: Optional[Config]) -> Optional[tuple[str, bool]]:
    """
    Format YAML content read from `source`.

    Returns (formatted, has_k8s_manifests), or None after reporting the error on stderr.
    """
    try:
        return format_yaml_content(original, config)
    except (YAMLError, YAMLStreamError) as e:
        # Extract line/column info from ruamel.yaml errors
        error_msg = str(e)
        if hasattr(e, "problem_mark") and e.problem_mark:
            mark = e.problem_mark
            error_msg = f"line {mark.line + 1}, column {mark.column + 1}: {e.problem or 'syntax error'}"
            if hasattr(e, "context") and e.context:
                error_msg += f" ({e.context})"
        print(f"YAML error in {source}: {error_msg}", file=sys.stderr)
    except Exception as e:
        # Catch-all for unexpected errors (include type for debugging)
        print(f"Unexpected error processing {source} ({type(e).__name__}): {e}", file=sys.stderr)
    return None


def _print_diff(original: str, formatted: str, source: str) -> None:
    diff = difflib.unified_diff(
        original.splitlines(keepends=True),
        formatted.splitlines(keepends=True),
        fromfile=source,
        tofile=source,
    )
    sys.stdout.writelines(diff)


def format_file(
    filepath: Path,
    check_only: bool = False,
    show_diff: bool = False,
    verbose: bool = False,
    config: Optional[Config] = None,
) -> FileResult:
    """
    Format a single file.

    Returns CHANGED if the file was (or would be) modified, ERROR if it could not be
    read, parsed or written, and UNCHANGED otherwise.
    """
    try:
        original = filepath.read_text(encoding="utf-8")
    except (FileNotFoundError, PermissionError, UnicodeDecodeError, OSError) as e:
        print(f"Error reading {filepath}: {e}", file=sys.stderr)
        return FileResult.ERROR

    result = _format_content(original, str(filepath), config)
    if result is None:
        return FileResult.ERROR
    formatted, has_k8s = result

    # Skip non-K8s files entirely
    if not has_k8s:
        if verbose:
            print(f"Skipped (not a K8s manifest): {filepath}")
        return FileResult.UNCHANGED

    if original == formatted:
        return FileResult.UNCHANGED

    if show_diff:
        _print_diff(original, formatted, str(filepath))

    if check_only:
        print(f"Would reformat: {filepath}")
        return FileResult.CHANGED

    try:
        filepath.write_text(formatted, encoding="utf-8")
    except (PermissionError, OSError) as e:
        print(f"Error writing {filepath}: {e}", file=sys.stderr)
        return FileResult.ERROR
    print(f"Reformatted: {filepath}")
    return FileResult.CHANGED


def format_stdin(
    check_only: bool = False,
    show_diff: bool = False,
    verbose: bool = False,
    config: Optional[Config] = None,
    source: str = STDIN_DISPLAY_NAME,
) -> Optional[bool]:
    """
    Format YAML read from stdin and write the result to stdout.

    Stdout carries only YAML (or the diff with show_diff); status messages go to stderr.
    Nothing is written to stdout if the input cannot be processed.

    Returns True if the input was (or would be) modified, or None if it could not be processed.
    """
    try:
        original = sys.stdin.read()
    except (UnicodeDecodeError, OSError) as e:
        print(f"Error reading {source}: {e}", file=sys.stderr)
        return None

    result = _format_content(original, source, config)
    if result is None:
        return None
    formatted, has_k8s = result

    changed = original != formatted

    if show_diff and changed:
        _print_diff(original, formatted, source)

    if check_only:
        if changed:
            print(f"Would reformat: {source}", file=sys.stderr)
        return changed

    sys.stdout.write(formatted)
    if verbose:
        if not has_k8s:
            print(f"Skipped (not a K8s manifest): {source}", file=sys.stderr)
        elif changed:
            print(f"Reformatted: {source}", file=sys.stderr)

    return changed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Format Kubernetes YAML files with idiomatic key ordering.")
    parser.add_argument(
        "files",
        nargs="*",
        type=Path,
        help=f"YAML files to format; '{STDIN_MARKER}' reads from stdin and writes the result to stdout",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check if files need formatting (exit 1 if changes needed)",
    )
    parser.add_argument(
        "--diff",
        action="store_true",
        help="Show diff without modifying files",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show skipped files (non-K8s, SOPS-encrypted)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        help="Path to config file (default: auto-discover .k8s-yaml-fmt.yaml)",
    )
    parser.add_argument(
        "--stdin-filename",
        type=Path,
        help="Name of the file read from stdin; the config file is discovered relative to it",
    )
    return parser


def _run_stdin(args: argparse.Namespace, config: Config) -> int:
    source = str(args.stdin_filename) if args.stdin_filename else STDIN_DISPLAY_NAME
    check_only = args.check or args.diff
    changed = format_stdin(
        check_only=check_only,
        show_diff=args.diff,
        verbose=args.verbose,
        config=config,
        source=source,
    )
    if changed is None:
        return EXIT_ERROR
    return EXIT_CHANGES_NEEDED if check_only and changed else EXIT_OK


def _run_files(args: argparse.Namespace, config: Config) -> int:
    any_changed = False
    any_error = False

    for filepath in args.files:
        if not filepath.exists():
            print(f"File not found: {filepath}", file=sys.stderr)
            any_error = True
            continue

        if filepath.suffix.lower() not in (".yaml", ".yml"):
            continue

        try:
            result = format_file(
                filepath,
                check_only=args.check or args.diff,
                show_diff=args.diff,
                verbose=args.verbose,
                config=config,
            )
            if result is FileResult.ERROR:
                any_error = True
            elif result is FileResult.CHANGED:
                any_changed = True
        except Exception as e:
            print(f"Error processing {filepath}: {e}", file=sys.stderr)
            any_error = True

    if any_error:
        return EXIT_ERROR

    if (args.check or args.diff) and any_changed:
        return EXIT_CHANGES_NEEDED

    return EXIT_OK


def main():
    parser = build_parser()
    args = parser.parse_args()

    if not args.files:
        parser.print_help()
        sys.exit(EXIT_OK)

    reads_stdin = Path(STDIN_MARKER) in args.files
    if reads_stdin and len(args.files) > 1:
        parser.error(f"'{STDIN_MARKER}' (stdin) cannot be combined with other files")
    if args.stdin_filename and not reads_stdin:
        parser.error(f"--stdin-filename requires '{STDIN_MARKER}' as file")

    config_search_start = args.stdin_filename.parent if args.stdin_filename else None
    config = load_config(args.config, search_start=config_search_start)
    if args.verbose and config.additional_kinds:
        print(
            f"Loaded {len(config.additional_kinds)} additional kind(s) from config",
            file=sys.stderr if reads_stdin else sys.stdout,
        )

    exit_code = _run_stdin(args, config) if reads_stdin else _run_files(args, config)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
