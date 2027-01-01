"""Validation tests for Kustomize-compatible Kubernetes manifests under deploy/k8s/."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
K8S_DIR = ROOT / "deploy" / "k8s"

EXPECTED_FILES = (
    "namespace.yaml",
    "configmap.yaml",
    "secret.example.yaml",
    "pvc.yaml",
    "deployment.yaml",
    "service.yaml",
    "ingress.yaml",
    "kustomization.yaml",
)


def _load_manifest(filename: str) -> dict:
    path = K8S_DIR / filename
    assert path.is_file(), f"Missing manifest: {path}"
    docs = [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc is not None]
    assert len(docs) == 1, f"Expected a single YAML document in {filename}, found {len(docs)}"
    assert isinstance(docs[0], dict), f"Top-level YAML document in {filename} must be a mapping"
    return docs[0]


@pytest.mark.parametrize("filename", EXPECTED_FILES)
def test_manifest_is_valid_yaml(filename: str):
    doc = _load_manifest(filename)
    assert "apiVersion" in doc
    assert "kind" in doc


def test_namespace_manifest():
    ns = _load_manifest("namespace.yaml")
    assert ns["apiVersion"] == "v1"
    assert ns["kind"] == "Namespace"
    assert ns["metadata"]["name"] == "smart-traffic"


def test_configmap_manifest():
    cm = _load_manifest("configmap.yaml")
    assert cm["apiVersion"] == "v1"
    assert cm["kind"] == "ConfigMap"
    assert cm["metadata"]["namespace"] == "smart-traffic"

    data = cm["data"]
    assert data["TRAFFIC_TRUST_PROXY"] == "1"
    assert data["TRAFFIC_COOKIE_SECURE"] == "1"
    assert data["TRAFFIC_LOG_FORMAT"] == "json"
    assert data["TRAFFIC_DB_PATH"].startswith("/app/data/")
    assert all(isinstance(v, str) for v in data.values())


def test_secret_example_manifest():
    secret = _load_manifest("secret.example.yaml")
    assert secret["apiVersion"] == "v1"
    assert secret["kind"] == "Secret"
    assert secret["metadata"]["namespace"] == "smart-traffic"
    assert secret["type"] == "Opaque"

    payload = secret.get("stringData") or secret.get("data") or {}
    for key in ("TRAFFIC_SECRET_KEY", "TRAFFIC_ADMIN_PASSWORD", "TRAFFIC_METRICS_TOKEN"):
        assert key in payload, f"Secret example missing required key {key}"
        assert isinstance(payload[key], str) and payload[key].strip()


def test_pvc_manifest():
    pvc = _load_manifest("pvc.yaml")
    assert pvc["apiVersion"] == "v1"
    assert pvc["kind"] == "PersistentVolumeClaim"
    assert pvc["metadata"]["namespace"] == "smart-traffic"
    assert "ReadWriteOnce" in pvc["spec"]["accessModes"]
    assert pvc["spec"]["resources"]["requests"]["storage"]


def test_deployment_production_invariants():
    deploy = _load_manifest("deployment.yaml")
    cm = _load_manifest("configmap.yaml")
    secret = _load_manifest("secret.example.yaml")
    pvc = _load_manifest("pvc.yaml")

    assert deploy["apiVersion"] == "apps/v1"
    assert deploy["kind"] == "Deployment"
    assert deploy["metadata"]["namespace"] == "smart-traffic"

    spec = deploy["spec"]
    # SQLite single-writer and in-process worker invariants
    assert spec["replicas"] == 1
    assert spec["strategy"]["type"] == "Recreate"

    pod_labels = spec["template"]["metadata"]["labels"]
    for k, v in spec["selector"]["matchLabels"].items():
        assert pod_labels.get(k) == v

    pod_spec = spec["template"]["spec"]
    assert pod_spec.get("automountServiceAccountToken") is False

    # Pod-level non-root securityContext
    pod_sc = pod_spec["securityContext"]
    assert pod_sc["runAsNonRoot"] is True
    assert pod_sc["runAsUser"] > 0
    assert pod_sc["runAsGroup"] > 0
    assert pod_sc["fsGroup"] > 0
    assert pod_sc["seccompProfile"]["type"] == "RuntimeDefault"

    containers = pod_spec["containers"]
    assert len(containers) == 1
    container = containers[0]

    # Pinned image tag (no :latest)
    assert ":" in container["image"]
    assert not container["image"].endswith(":latest")

    # Container-level non-root and least-privilege securityContext
    c_sc = container["securityContext"]
    assert c_sc["runAsNonRoot"] is True
    assert c_sc["runAsUser"] > 0
    assert c_sc["allowPrivilegeEscalation"] is False
    assert c_sc["readOnlyRootFilesystem"] is True
    assert "ALL" in c_sc["capabilities"]["drop"]

    # Health probes
    assert container["livenessProbe"]["httpGet"]["path"] == "/healthz"
    assert container["readinessProbe"]["httpGet"]["path"] == "/readyz"

    # CPU and memory requests & limits
    resources = container["resources"]
    assert resources["requests"]["cpu"]
    assert resources["requests"]["memory"]
    assert resources["limits"]["cpu"]
    assert resources["limits"]["memory"]

    # ConfigMap & Secret references
    env_from = container["envFrom"]
    cm_refs = {entry["configMapRef"]["name"] for entry in env_from if "configMapRef" in entry}
    secret_refs = {entry["secretRef"]["name"] for entry in env_from if "secretRef" in entry}
    assert cm["metadata"]["name"] in cm_refs
    assert secret["metadata"]["name"] in secret_refs

    # Persistent volume mounts for SQLite data, uploads, outputs, and writable /tmp
    mount_paths = {m["mountPath"] for m in container["volumeMounts"]}
    for required_path in ("/app/data", "/app/uploads", "/app/output", "/tmp"):
        assert required_path in mount_paths, f"Missing volumeMount for {required_path}"

    pvc_claims = {
        v["persistentVolumeClaim"]["claimName"]
        for v in pod_spec["volumes"]
        if "persistentVolumeClaim" in v
    }
    assert pvc["metadata"]["name"] in pvc_claims


def test_service_manifest():
    svc = _load_manifest("service.yaml")
    deploy = _load_manifest("deployment.yaml")

    assert svc["apiVersion"] == "v1"
    assert svc["kind"] == "Service"
    assert svc["metadata"]["namespace"] == "smart-traffic"
    assert svc["spec"]["type"] == "ClusterIP"

    ports = svc["spec"]["ports"]
    assert any(p["port"] == 80 and p["targetPort"] == 5000 for p in ports)

    pod_labels = deploy["spec"]["template"]["metadata"]["labels"]
    for k, v in svc["spec"]["selector"].items():
        assert pod_labels.get(k) == v


def test_ingress_manifest():
    ing = _load_manifest("ingress.yaml")
    svc = _load_manifest("service.yaml")

    assert ing["apiVersion"] == "networking.k8s.io/v1"
    assert ing["kind"] == "Ingress"
    assert ing["metadata"]["namespace"] == "smart-traffic"

    annotations = ing["metadata"]["annotations"]
    assert annotations["nginx.ingress.kubernetes.io/proxy-buffering"] == "off"

    spec = ing["spec"]
    assert spec["ingressClassName"] == "nginx"
    assert spec["tls"]
    assert spec["tls"][0]["hosts"]
    assert spec["tls"][0]["secretName"]

    backend = spec["rules"][0]["http"]["paths"][0]["backend"]["service"]
    assert backend["name"] == svc["metadata"]["name"]
    assert backend["port"]["number"] == 80


def test_kustomization_manifest():
    kust = _load_manifest("kustomization.yaml")
    assert kust["apiVersion"] == "kustomize.config.k8s.io/v1beta1"
    assert kust["kind"] == "Kustomization"
    assert kust["namespace"] == "smart-traffic"

    resources = kust["resources"]
    expected_resources = {
        "namespace.yaml",
        "configmap.yaml",
        "pvc.yaml",
        "deployment.yaml",
        "service.yaml",
        "ingress.yaml",
    }
    assert expected_resources.issubset(set(resources))
    assert "secret.example.yaml" not in resources
    for resource in resources:
        assert (K8S_DIR / resource).is_file(), f"Kustomization resource missing: {resource}"
