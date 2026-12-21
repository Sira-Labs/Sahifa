"""The Helm chart draft of spec 048: files, the pinned database image and, when helm is
installed, lint and render. A runner without helm skips the helm tests and still checks the
files (three tests)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "sahifa"
COMPOSE = ROOT / "deploy" / "compose.yaml"
HELM = shutil.which("helm")


def values() -> dict[str, Any]:
    loaded = yaml.safe_load((CHART / "values.yaml").read_text())
    assert isinstance(loaded, dict)
    return dict(loaded)


def helm(*args: str) -> subprocess.CompletedProcess[str]:
    assert HELM is not None
    return subprocess.run([HELM, *args], capture_output=True, text=True)


def render(*sets: str, expect_ok: bool = True) -> str:
    result = helm(
        "template",
        "t",
        str(CHART),
        "--set",
        "existingSecret=sahifa-env",
        "--set",
        "api.tag=0.2.0",
        "--set",
        "web.tag=0.2.0",
        *sum((("--set", s) for s in sets), ()),
    )
    if expect_ok:
        assert result.returncode == 0, result.stderr
        return result.stdout
    assert result.returncode != 0
    return result.stderr


def docs(text: str) -> list[dict[str, Any]]:
    return [d for d in yaml.safe_load_all(text) if d]


def by_name(rendered: list[dict[str, Any]], suffix: str, kind: str = "Deployment") -> dict[str, Any]:
    found = [d for d in rendered if d["kind"] == kind and d["metadata"]["name"].endswith(suffix)]
    assert len(found) == 1, suffix
    return found[0]


def env_of(rendered: list[dict[str, Any]], suffix: str) -> dict[str, dict[str, Any]]:
    spec = by_name(rendered, suffix)["spec"]["template"]["spec"]["containers"][0]
    return {e["name"]: e for e in spec["env"]}


def test_chart_files_exist() -> None:
    assert (CHART / "Chart.yaml").is_file()
    assert (CHART / "values.yaml").is_file()
    assert (CHART / "README.md").is_file()
    templates = sorted(p.name for p in (CHART / "templates").iterdir())
    assert "deployment-api.yaml" in templates
    assert "deployment-worker.yaml" in templates
    assert "deployment-web.yaml" in templates
    assert "service-api.yaml" in templates
    assert "service-web.yaml" in templates
    assert "statefulset-postgres.yaml" in templates
    assert "service-postgres.yaml" in templates
    assert "ingress.yaml" in templates
    assert "cronjob-backup.yaml" in templates
    assert "configmap.yaml" in templates
    assert "_helpers.tpl" in templates
    assert "NOTES.txt" in templates


def test_database_image_matches_compose() -> None:
    found = re.search(r"^\s*image:\s*(postgres:\S+)\s*$", COMPOSE.read_text(), re.MULTILINE)
    assert found is not None
    assert values()["postgres"]["image"] == found.group(1)


def test_chart_has_no_secret_template_or_credentials() -> None:
    templates = list((CHART / "templates").iterdir())
    for template in templates:
        text = template.read_text()
        assert not re.search(r"^kind:\s*Secret\s*$", text, re.MULTILINE), template.name
        assert "stringData:" not in text, template.name
    text = (CHART / "values.yaml").read_text()
    assert "password:" not in text.lower()
    assert values()["existingSecret"] == ""


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_lints() -> None:
    result = helm("lint", str(CHART))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "0 chart(s) failed" in result.stdout


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_requires_existing_secret() -> None:
    result = helm("template", "t", str(CHART))
    assert result.returncode != 0
    assert "existingSecret" in result.stderr


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_requires_an_image_tag_or_digest() -> None:
    """No appVersion default: the chart passes a password setting that no release reads yet."""
    untagged = helm(
        "template",
        "t",
        str(CHART),
        "--set",
        "existingSecret=sahifa-env",
        "--set",
        "web.tag=0.2.0",
    )
    assert untagged.returncode != 0
    assert "api.tag or api.digest" in untagged.stderr
    no_web = helm(
        "template",
        "t",
        str(CHART),
        "--set",
        "existingSecret=sahifa-env",
        "--set",
        "api.tag=0.2.0",
    )
    assert no_web.returncode != 0
    assert "web.tag or web.digest" in no_web.stderr


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_renders_the_default_stack() -> None:
    rendered = docs(render())
    kinds = sorted(f"{d['kind']}/{d['metadata']['name']}" for d in rendered)
    assert kinds == [
        "ConfigMap/t-sahifa-config",
        "Deployment/t-sahifa-api",
        "Deployment/t-sahifa-web",
        "Deployment/t-sahifa-worker",
        "Service/t-sahifa-api",
        "Service/t-sahifa-postgres",
        "Service/t-sahifa-web",
        "StatefulSet/t-sahifa-postgres",
    ]
    api = env_of(rendered, "-api")
    assert api["SAHIFA_ENV"]["value"] == "prod"
    assert api["SAHIFA_DATA_DIR"]["value"] == "/data"
    assert api["SAHIFA_SCAN_EXECUTION"]["value"] == "queue"
    # The password travels as its own env key and the app percent-encodes it into the URL:
    # Kubernetes would insert $(VAR) unencoded, so a Secret value with @ would break the URL.
    assert api["SAHIFA_DATABASE_PASSWORD"]["valueFrom"]["secretKeyRef"] == {
        "name": "sahifa-env",
        "key": "POSTGRES_PASSWORD",
    }
    assert api["SAHIFA_DATABASE_URL"]["value"] == "postgresql+psycopg://sahifa@t-sahifa-postgres:5432/sahifa"
    assert "$(" not in api["SAHIFA_DATABASE_URL"]["value"]
    worker = env_of(rendered, "-worker")
    assert worker["SAHIFA_ROLE"]["value"] == "worker"
    assert worker["SAHIFA_ENV"]["value"] == "prod"
    assert worker["SAHIFA_SCAN_EXECUTION"]["value"] == "queue"
    assert worker["SAHIFA_DATA_DIR"]["value"] == "/data"
    assert worker["SAHIFA_DATABASE_PASSWORD"]["valueFrom"]["secretKeyRef"]["key"] == "POSTGRES_PASSWORD"
    assert worker["SAHIFA_DATABASE_URL"] == api["SAHIFA_DATABASE_URL"]
    # One source per setting: the ConfigMap carries only the environment name; every other
    # setting (including SAHIFA_CONN_<NAME>, which cannot be listed by name) arrives through
    # envFrom of the Secret, so the api and the workers cannot disagree.
    config = by_name(rendered, "-config", "ConfigMap")
    assert config["data"] == {"SAHIFA_ENV": "prod"}
    api_spec = by_name(rendered, "-api")["spec"]["template"]["spec"]
    worker_spec = by_name(rendered, "-worker")["spec"]["template"]["spec"]
    assert [list(ref) for ref in api_spec["containers"][0]["envFrom"]] == [["configMapRef"], ["secretRef"]]
    assert [list(ref) for ref in worker_spec["containers"][0]["envFrom"]] == [["configMapRef"], ["secretRef"]]
    assert api_spec["containers"][0]["envFrom"][1]["secretRef"]["name"] == "sahifa-env"
    assert worker_spec["containers"][0]["envFrom"][1]["secretRef"]["name"] == "sahifa-env"
    # Liveness starts only after the startup window: the entrypoint migrates before uvicorn
    # answers (deploy/README.md).
    container = api_spec["containers"][0]
    assert container["startupProbe"]["httpGet"] == {"path": "/healthz", "port": "http"}
    assert container["readinessProbe"]["httpGet"] == {"path": "/healthz", "port": "http"}
    assert container["livenessProbe"]["httpGet"] == {"path": "/healthz", "port": "http"}
    assert container["ports"] == [{"name": "http", "containerPort": 8000}]
    assert worker_spec["containers"][0]["livenessProbe"]["exec"]["command"] == ["sahifa-api", "healthcheck"]
    # Both pods run as the image's user; fsGroup lets them write the mounted volumes.
    for spec in (api_spec, worker_spec):
        assert spec["securityContext"]["fsGroup"] == 10001
    mounts = {m["name"]: m["mountPath"] for m in container["volumeMounts"]}
    assert mounts == {"uploads": "/data/uploads"}
    volumes = {v["name"]: v for v in api_spec["volumes"]}
    assert volumes["uploads"]["emptyDir"]["sizeLimit"] == "10Gi"
    shared = docs(render("uploads.existingClaim=sahifa-uploads"))
    for suffix in ("-api", "-worker"):
        spec = by_name(shared, suffix)["spec"]["template"]["spec"]
        claim = {v["name"]: v for v in spec["volumes"]}["uploads"]
        assert claim["persistentVolumeClaim"]["claimName"] == "sahifa-uploads"
    web = env_of(rendered, "-web")
    # Caddy proxies /api and /healthz to the api Service (deploy/caddy/Caddyfile).
    assert web["SAHIFA_API_UPSTREAM"]["value"] == "t-sahifa-api:8000"
    # Unset web.domain: Caddy serves plain HTTP behind the Ingress; the variable is omitted.
    assert "SAHIFA_DOMAIN" not in web
    for key in ("SAHIFA_EDGE_AUTH", "SAHIFA_BASIC_AUTH_USER", "SAHIFA_BASIC_AUTH_HASH"):
        assert web[key]["valueFrom"]["secretKeyRef"] == {
            "name": "sahifa-env",
            "key": key,
            "optional": True,
        }
    web_spec = by_name(rendered, "-web")["spec"]["template"]["spec"]
    web_container = web_spec["containers"][0]
    # The web pod never takes the whole Secret: it needs the gate keys only.
    assert "envFrom" not in web_container
    assert web_container["readinessProbe"]["tcpSocket"] == {"port": "http"}
    assert {p["name"]: p["containerPort"] for p in web_container["ports"]} == {"http": 80, "https": 443}
    assert web_spec["securityContext"]["fsGroup"] == 10001
    assert {m["name"]: m["mountPath"] for m in web_container["volumeMounts"]} == {"caddy-data": "/data"}
    domain = env_of(docs(render("web.domain=sahifa.example.org")), "-web")
    assert domain["SAHIFA_DOMAIN"]["value"] == "sahifa.example.org"
    api_service = [d for d in rendered if d["kind"] == "Service" and d["metadata"]["name"].endswith("-api")]
    assert len(api_service) == 1 and api_service[0]["spec"]["ports"][0]["port"] == 8000
    web_service = [d for d in rendered if d["kind"] == "Service" and d["metadata"]["name"].endswith("-web")]
    assert {p["name"]: p["port"] for p in web_service[0]["spec"]["ports"]} == {"http": 80, "https": 443}
    stateful = by_name(rendered, "-postgres", "StatefulSet")
    postgres = stateful["spec"]["template"]["spec"]["containers"][0]
    assert postgres["image"] == values()["postgres"]["image"]
    pg_env = {e["name"]: e for e in postgres["env"]}
    assert pg_env["POSTGRES_USER"]["value"] == "sahifa"
    assert pg_env["POSTGRES_DB"]["value"] == "sahifa"
    assert pg_env["PGDATA"]["value"] == "/var/lib/postgresql/data/pgdata"
    assert pg_env["POSTGRES_PASSWORD"]["valueFrom"]["secretKeyRef"] == {
        "name": "sahifa-env",
        "key": "POSTGRES_PASSWORD",
    }
    assert postgres["readinessProbe"]["exec"]["command"][:3] == ["pg_isready", "-h", "127.0.0.1"]
    assert stateful["spec"]["volumeClaimTemplates"][0]["spec"]["resources"]["requests"]["storage"] == "20Gi"


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_renders_the_worker_only_when_enabled() -> None:
    rendered = docs(render())
    assert by_name(rendered, "-worker")["spec"]["replicas"] == 1
    assert env_of(rendered, "-api")["SAHIFA_SCAN_EXECUTION"]["value"] == "queue"
    inline = docs(render("worker.enabled=false"))
    names = [f"{d['kind']}/{d['metadata']['name']}" for d in inline]
    assert not any(name.endswith("-worker") for name in names), names
    api = env_of(inline, "-api")
    # Without a worker the api runs the scans itself in a thread (ADR-0009).
    assert api["SAHIFA_SCAN_EXECUTION"]["value"] == "inline"
    assert "SAHIFA_ROLE" not in api
    assert by_name(docs(render("worker.replicas=3")), "-worker")["spec"]["replicas"] == 3


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_without_the_bundled_database_leaves_the_urls_to_the_secret() -> None:
    rendered = docs(render("postgres.enabled=false"))
    names = [f"{d['kind']}/{d['metadata']['name']}" for d in rendered]
    assert not any(name.startswith("StatefulSet/") for name in names), names
    assert not any(name.endswith("-postgres") for name in names), names
    for suffix in ("-api", "-worker"):
        env = env_of(rendered, suffix)
        # The Secret carries SAHIFA_DATABASE_URL (deploy/.env.example); nothing is rendered.
        assert "SAHIFA_DATABASE_URL" not in env
        assert "SAHIFA_DATABASE_PASSWORD" not in env
        spec = by_name(rendered, suffix)["spec"]["template"]["spec"]
        assert spec["containers"][0]["envFrom"][1]["secretRef"]["name"] == "sahifa-env"


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_renders_the_ingress_only_when_enabled() -> None:
    assert "Ingress" not in [d["kind"] for d in docs(render())]
    rendered = docs(
        render("ingress.enabled=true", "ingress.host=sahifa.example.org", "ingress.tlsSecret=sahifa-tls")
    )
    ingress = next(d for d in rendered if d["kind"] == "Ingress")
    assert ingress["spec"]["rules"][0]["host"] == "sahifa.example.org"
    assert ingress["spec"]["tls"][0]["secretName"] == "sahifa-tls"
    backend = ingress["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]
    assert backend["name"] == "t-sahifa-web"
    assert backend["port"]["name"] == "http"


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_digest_wins_over_tag() -> None:
    rendered = docs(render("api.digest=sha256:" + "d" * 64, "web.tag=0.1.0"))
    api = by_name(rendered, "-api")["spec"]["template"]["spec"]["containers"][0]
    assert api["image"] == "ghcr.io/sira-labs/sahifa-api@sha256:" + "d" * 64
    web = by_name(rendered, "-web")["spec"]["template"]["spec"]["containers"][0]
    assert web["image"] == "ghcr.io/sira-labs/sahifa-web:0.1.0"


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_spreads_workers_over_nodes_when_replicas_exceed_one() -> None:
    spec = by_name(docs(render("worker.replicas=2")), "-worker")["spec"]["template"]["spec"]
    assert spec["topologySpreadConstraints"] == [
        {
            "maxSkew": 1,
            "topologyKey": "kubernetes.io/hostname",
            "whenUnsatisfiable": "ScheduleAnyway",
            "labelSelector": {
                "matchLabels": {
                    "app.kubernetes.io/name": "sahifa",
                    "app.kubernetes.io/instance": "t",
                    "app.kubernetes.io/component": "worker",
                }
            },
        }
    ]
    single = by_name(docs(render()), "-worker")["spec"]["template"]["spec"]
    assert "topologySpreadConstraints" not in single


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_worker_spread_hard_and_off() -> None:
    hard = by_name(docs(render("worker.replicas=2", "worker.spread=hard")), "-worker")
    assert hard["spec"]["template"]["spec"]["topologySpreadConstraints"][0]["whenUnsatisfiable"] == (
        "DoNotSchedule"
    )
    off = by_name(docs(render("worker.replicas=2", "worker.spread=")), "-worker")
    assert "topologySpreadConstraints" not in off["spec"]["template"]["spec"]


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_refuses_an_unknown_worker_spread() -> None:
    stderr = render("worker.replicas=2", "worker.spread=somewhere", expect_ok=False)
    assert "worker.spread" in stderr


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
@pytest.mark.parametrize("value", ["false", "0"])
def test_chart_refuses_a_non_string_worker_spread(value: str) -> None:
    stderr = render("worker.replicas=2", f"worker.spread={value}", expect_ok=False)
    assert "worker.spread" in stderr


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_checks_worker_spread_with_the_worker_disabled() -> None:
    stderr = render("worker.enabled=false", "worker.spread=somewhere", expect_ok=False)
    assert "worker.spread" in stderr
    docs(render("worker.enabled=false", "worker.spread="))


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_worker_grace_period() -> None:
    spec = by_name(docs(render()), "-worker")["spec"]["template"]["spec"]
    assert spec["terminationGracePeriodSeconds"] == 300
    longer = by_name(docs(render("worker.terminationGracePeriodSeconds=900")), "-worker")
    assert longer["spec"]["template"]["spec"]["terminationGracePeriodSeconds"] == 900


def backup_container(rendered: list[dict[str, Any]]) -> dict[str, Any]:
    pod = by_name(rendered, "-backup", "CronJob")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    container: dict[str, Any] = pod["containers"][0]
    return container


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_renders_no_backup_cronjob_by_default() -> None:
    rendered = docs(render())
    assert not any(d["kind"] == "CronJob" for d in rendered)


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_renders_the_backup_cronjob_when_enabled() -> None:
    rendered = docs(render("backup.enabled=true"))
    job = by_name(rendered, "-backup", "CronJob")
    assert job["apiVersion"] == "batch/v1"
    assert job["metadata"]["labels"]["app.kubernetes.io/component"] == "backup"
    spec = job["spec"]
    assert spec["schedule"] == "0 2 * * *"
    # Rendered, so the schedule is UTC and not the controller's local zone.
    assert spec["timeZone"] == "UTC"
    assert spec["concurrencyPolicy"] == "Forbid"
    assert spec["successfulJobsHistoryLimit"] == 3
    assert spec["failedJobsHistoryLimit"] == 3
    job_spec = spec["jobTemplate"]["spec"]
    assert job_spec["backoffLimit"] == 2
    assert job_spec["activeDeadlineSeconds"] == 3600
    pod_labels = job_spec["template"]["metadata"]["labels"]
    assert pod_labels["app.kubernetes.io/component"] == "backup"
    pod = job_spec["template"]["spec"]
    assert pod["restartPolicy"] == "OnFailure"
    assert pod["securityContext"]["fsGroup"] == 10001
    assert "volumes" not in pod
    container = pod["containers"][0]
    assert container["name"] == "backup"
    assert container["image"] == "ghcr.io/sira-labs/sahifa-api:0.2.0"
    # CMD is replaced, so the entrypoint's migrate-and-serve never runs: the backup module
    # dumps the database straight from the api image (which carries pg_dump 17, spec 051).
    assert container["command"] == ["python", "-m", "sahifa.backup", "dump"]
    assert "args" not in container
    assert [list(ref) for ref in container["envFrom"]] == [["configMapRef"], ["secretRef"]]
    assert container["envFrom"][0]["configMapRef"]["name"] == "t-sahifa-config"
    assert container["envFrom"][1]["secretRef"]["name"] == "sahifa-env"
    env = {e["name"]: e for e in container["env"]}
    assert env["SAHIFA_ENV"]["value"] == "prod"
    assert env["SAHIFA_DATABASE_PASSWORD"]["valueFrom"]["secretKeyRef"] == {
        "name": "sahifa-env",
        "key": "POSTGRES_PASSWORD",
    }
    assert env["SAHIFA_DATABASE_URL"]["value"] == "postgresql+psycopg://sahifa@t-sahifa-postgres:5432/sahifa"
    assert "volumeMounts" not in container
    assert container["resources"] == {}


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_backup_schedule_timezone_history_and_deadline() -> None:
    rendered = docs(
        render(
            "backup.enabled=true",
            "backup.schedule=30 3 * * *",
            "backup.timeZone=Europe/Berlin",
            "backup.successfulJobsHistoryLimit=7",
            "backup.failedJobsHistoryLimit=1",
            "backup.backoffLimit=0",
            "backup.activeDeadlineSeconds=0",
        )
    )
    spec = by_name(rendered, "-backup", "CronJob")["spec"]
    assert spec["schedule"] == "30 3 * * *"
    assert spec["timeZone"] == "Europe/Berlin"
    assert spec["successfulJobsHistoryLimit"] == 7
    assert spec["failedJobsHistoryLimit"] == 1
    assert spec["jobTemplate"]["spec"]["backoffLimit"] == 0
    assert "activeDeadlineSeconds" not in spec["jobTemplate"]["spec"]
    # Empty timeZone renders none: the cluster's controller zone (before Kubernetes 1.27).
    plain = by_name(docs(render("backup.enabled=true", "backup.timeZone=")), "-backup", "CronJob")
    assert "timeZone" not in plain["spec"]


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_backup_name_stays_within_the_cronjob_limit() -> None:
    # Kubernetes limits a CronJob's name to 52 characters (the Jobs add a timestamp to it).
    release = "r" * 45
    result = helm(
        "template",
        release,
        str(CHART),
        "--set",
        "existingSecret=sahifa-env",
        "--set",
        "api.tag=0.2.0",
        "--set",
        "web.tag=0.2.0",
        "--set",
        "backup.enabled=true",
    )
    assert result.returncode == 0, result.stderr
    job = next(d for d in docs(result.stdout) if d["kind"] == "CronJob")
    assert len(job["metadata"]["name"]) <= 52
    assert job["metadata"]["name"].endswith("-backup")
    assert by_name(docs(render("backup.enabled=true")), "-backup", "CronJob")["metadata"]["name"] == (
        "t-sahifa-backup"
    )


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_backup_requires_a_schedule() -> None:
    stderr = render("backup.enabled=true", "backup.schedule=", expect_ok=False)
    assert "backup.schedule" in stderr


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_backup_mounts_the_claim_for_a_directory() -> None:
    rendered = docs(render("backup.enabled=true", "backup.existingClaim=sahifa-backups"))
    pod = by_name(rendered, "-backup", "CronJob")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    assert pod["volumes"] == [{"name": "backup", "persistentVolumeClaim": {"claimName": "sahifa-backups"}}]
    assert pod["containers"][0]["volumeMounts"] == [{"name": "backup", "mountPath": "/backup"}]
    custom = docs(
        render("backup.enabled=true", "backup.existingClaim=sahifa-backups", "backup.mountPath=/mnt/backups")
    )
    pod = by_name(custom, "-backup", "CronJob")["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    assert pod["containers"][0]["volumeMounts"] == [{"name": "backup", "mountPath": "/mnt/backups"}]


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_backup_without_the_bundled_database_leaves_the_urls_to_the_secret() -> None:
    rendered = docs(render("backup.enabled=true", "postgres.enabled=false"))
    container = backup_container(rendered)
    env = {e["name"]: e for e in container["env"]}
    assert "SAHIFA_DATABASE_URL" not in env
    assert "SAHIFA_DATABASE_PASSWORD" not in env
    assert container["envFrom"][1]["secretRef"]["name"] == "sahifa-env"


@pytest.mark.skipif(HELM is None, reason="helm is not installed on this runner")
def test_chart_backup_resources_and_lint() -> None:
    container = backup_container(
        docs(
            render(
                "backup.enabled=true",
                "backup.resources.requests.cpu=100m",
                "backup.resources.limits.memory=512Mi",
            )
        )
    )
    assert container["resources"] == {"requests": {"cpu": "100m"}, "limits": {"memory": "512Mi"}}
    result = helm("lint", str(CHART), "--set", "backup.enabled=true")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "0 chart(s) failed" in result.stdout
