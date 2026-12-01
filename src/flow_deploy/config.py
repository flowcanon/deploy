"""Parse compose config into ServiceConfig objects."""

import hashlib
import json
from dataclasses import dataclass

from flow_deploy import containers

# rolling: start the new container beside the old, health-check, then drain
#   the old one. No downtime; old and new briefly overlap.
# drain-first: drain the old container before anything else in the deploy
#   rolls, and start the new one after everything else has. No overlap with
#   new code (or new migrations); the service is down for the deploy. For
#   queue workers and schedulers.
STRATEGIES = ("rolling", "drain-first")


@dataclass
class ServiceConfig:
    name: str
    role: str
    image: str | None
    order: int
    drain: int
    healthcheck_timeout: int
    healthcheck_poll: int
    has_healthcheck: bool
    healthcheck_skip: bool
    file_order: int
    host: str | None = None
    user: str | None = None
    port: int | None = None
    dir: str | None = None
    strategy: str = "rolling"
    # A digest of the top-level networks, volumes, secrets and configs it
    # uses: changes there leave compose's config hash for it as it was.
    resources: str = ""

    @property
    def is_app(self) -> bool:
        return self.role == "app"

    @property
    def drains_first(self) -> bool:
        return self.strategy == "drain-first"

    def pins_image(self, tag: str) -> bool:
        """True when the image (rendered with DEPLOY_TAG=``tag``) doesn't follow DEPLOY_TAG.

        A pinned image (``vaultwarden/server:1.32.0``, or one with no tag at
        all) is fixed by the compose file, so the git ref that's checked out
        names the release, not DEPLOY_TAG. A service with no image (built
        locally) isn't pinned.
        """
        return self.image is not None and containers.image_tag(self.image) != tag


def _get_label(labels: dict, key: str, default=None):
    """Get a label value, with optional default."""
    return labels.get(key, default)


def _parse_x_deploy(compose_dict: dict) -> dict:
    """Extract x-deploy top-level defaults."""
    return (compose_dict or {}).get("x-deploy", {})


def parse_services(compose_dict: dict) -> list[ServiceConfig]:
    """Parse compose config dict into sorted ServiceConfig list.

    Only returns services with deploy.role label.
    Sorted by deploy.order (ascending), then file order.

    Host discovery: per-service deploy.host/user/dir labels override
    x-deploy top-level defaults.
    """
    x_deploy = _parse_x_deploy(compose_dict)
    services_dict = compose_dict.get("services", {})
    configs = []

    for idx, (name, svc) in enumerate(services_dict.items()):
        labels = svc.get("labels", {})
        if isinstance(labels, list):
            # Convert list format ["key=value", ...] to dict
            parsed = {}
            for item in labels:
                k, _, v = item.partition("=")
                parsed[k] = v
            labels = parsed

        role = _get_label(labels, "deploy.role")
        if role is None:
            continue

        has_healthcheck = "healthcheck" in svc and svc["healthcheck"].get("test") is not None
        healthcheck_skip = _get_label(labels, "deploy.healthcheck.skip", "").lower() in (
            "true",
            "1",
            "yes",
        )

        # Host discovery: per-service label → x-deploy default → None
        host = _get_label(labels, "deploy.host") or x_deploy.get("host")
        user = _get_label(labels, "deploy.user") or x_deploy.get("user")
        raw_port = _get_label(labels, "deploy.port") or x_deploy.get("port")
        port = int(raw_port) if raw_port is not None else None
        svc_dir = _get_label(labels, "deploy.dir") or x_deploy.get("dir")

        configs.append(
            ServiceConfig(
                name=name,
                role=role,
                image=svc.get("image"),
                order=int(_get_label(labels, "deploy.order", "100")),
                drain=int(_get_label(labels, "deploy.drain", "30")),
                healthcheck_timeout=int(_get_label(labels, "deploy.healthcheck.timeout", "120")),
                healthcheck_poll=int(_get_label(labels, "deploy.healthcheck.poll", "2")),
                has_healthcheck=has_healthcheck,
                healthcheck_skip=healthcheck_skip,
                file_order=idx,
                host=host,
                user=user,
                port=port,
                dir=svc_dir,
                strategy=_get_label(labels, "deploy.strategy", "rolling"),
                resources=_resources_digest(svc, compose_dict),
            )
        )

    configs.sort(key=lambda s: (s.order, s.file_order))
    return configs


RESOURCE_KINDS = ("networks", "volumes", "secrets", "configs")


def _resources_digest(svc: dict, compose_dict: dict) -> str:
    """A digest of the top-level definitions ``svc`` refers to, as `compose config` renders them.

    A release that renames a network or volume, or points a secret at another
    file, changes these and not the service: its config hash stays the same.
    """
    used = {}
    for kind in RESOURCE_KINDS:
        refs = svc.get(kind) or {}
        if kind == "networks":
            keys = list(refs) or ["default"]
        else:
            keys = [r.get("source") for r in refs if isinstance(r, dict)]
            if kind == "volumes":
                vols = [r for r in refs if isinstance(r, dict)]
                keys = [r.get("source") for r in vols if r.get("type") == "volume"]
        top = compose_dict.get(kind) or {}
        used[kind] = {str(k): top.get(k) for k in keys if k}
    return hashlib.sha256(json.dumps(used, sort_keys=True, default=str).encode()).hexdigest()


def validate_healthchecks(services: list[ServiceConfig]) -> list[str]:
    """Return list of app services missing healthchecks.

    Services with deploy.healthcheck.skip=true are excluded from validation.
    """
    return [
        s.name for s in services if s.is_app and not s.has_healthcheck and not s.healthcheck_skip
    ]


def validate_strategies(services: list[ServiceConfig]) -> list[str]:
    """Return ``name=strategy`` for each service with an unknown deploy.strategy."""
    return [f"{s.name}={s.strategy}" for s in services if s.strategy not in STRATEGIES]
