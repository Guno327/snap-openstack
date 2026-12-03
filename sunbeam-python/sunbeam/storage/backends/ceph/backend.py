# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""External Ceph RBD backend: offer mode and keys-only ceph-proxy."""

import base64
import binascii
import logging
import uuid
from typing import Annotated, Any, Literal

import click
import pydantic
from pydantic import Field
from rich.console import Console

from sunbeam.clusterd.client import Client
from sunbeam.clusterd.service import (
    ConfigItemNotFoundException,
    StorageBackendNotFoundException,
)
from sunbeam.core.common import (
    BaseStep,
    Result,
    ResultType,
    StepContext,
    read_config,
    run_plan,
)
from sunbeam.core.deployment import Deployment, Networks
from sunbeam.core.juju import JujuHelper
from sunbeam.core.manifest import Manifest, StorageBackendConfig
from sunbeam.core.terraform import TerraformHelper, TerraformInitStep
from sunbeam.storage.base import StorageBackendBase
from sunbeam.storage.models import SecretDictField
from sunbeam.versions import OPENSTACK_CHANNEL

LOG = logging.getLogger(__name__)

HYPERVISOR_APPLICATION = "openstack-hypervisor"

CEPH_PROXY_CHARM = "ceph-proxy"
CEPH_PROXY_CHANNEL = "latest/edge"
CEPH_PROXY_BASE = "ubuntu@24.04"

CEPH_ACCESS_INTEGRATION = {
    "application": HYPERVISOR_APPLICATION,
    "endpoint": "ceph-access",
}

CONNECTION_FIELDS = (
    "offer-url",
    "offering-controller",
    "fsid",
    "mon-hosts",
    "user-key",
)


class CephConfig(StorageBackendConfig):
    """Configuration model for an external ceph RBD backend."""

    # Always required
    rbd_pool_name: Annotated[
        str,
        Field(description="RBD pool the backend stores volumes in."),
    ]

    # Optional
    create_pool: Annotated[
        bool | None,
        Field(description="Ask the provider to create the pool. Offer-mode only."),
    ] = None

    # Offer mode
    offer_url: Annotated[
        str | None,
        Field(
            description=(
                "Juju offer URL of the Ceph cluster, for example "
                "admin/microceph.ceph. Selects offer mode."
            )
        ),
    ] = None
    offering_controller: Annotated[
        str | None,
        Field(
            description=(
                "Controller hosting the offer, when it is not this "
                "deployment's controller."
            )
        ),
    ] = None

    # Config mode
    fsid: Annotated[
        str | None,
        Field(description="Cluster fsid. Config mode."),
    ] = None
    mon_hosts: Annotated[
        str | None,
        Field(description="Space-separated monitor addresses. Config mode."),
    ] = None
    user_key: Annotated[
        str | None,
        Field(description=("Key of the client.<backend-name> Ceph user. Config mode.")),
        SecretDictField(field="user-key"),
    ] = None

    @pydantic.field_validator("fsid")
    @classmethod
    def validate_fsid(cls, value: str | None) -> str | None:
        """The fsid is the cluster UUID; normalize it to its canonical form."""
        if value is None:
            return value
        return str(uuid.UUID(value))

    @pydantic.field_validator("user_key")
    @classmethod
    def validate_user_key(cls, value: str | None) -> str | None:
        """A Ceph key is base64."""
        if value is None:
            return value
        try:
            base64.b64decode(value, validate=True)
        except binascii.Error as e:
            raise ValueError("user-key is not a valid Ceph key") from e
        return value

    @pydantic.model_validator(mode="after")
    def validate_mode(self, info: pydantic.ValidationInfo) -> "CephConfig":
        """Exactly one way to reach the cluster.

        The storage framework checks each option on its own by assigning it
        to an empty model, which re-runs this validator on partial data. The
        mode only makes sense for the whole config, so skip it on assignment
        (info.field_name if set) and leave it to the full validation.
        """
        if info.field_name is not None:
            return self
        direct = (self.fsid, self.mon_hosts, self.user_key)
        if self.offer_url is not None:
            if any(v is not None for v in direct):
                raise ValueError(
                    "offer-url cannot be combined with fsid, mon-hosts, or user-key"
                )
        elif not all(direct):
            raise ValueError(
                "set either offer-url or fsid, mon-hosts, and user-key together"
            )
        if self.offering_controller is not None and self.offer_url is None:
            raise ValueError("offering-controller needs offer-url")
        if self.offer_url is None and self.create_pool:
            raise ValueError(
                "create-pool is not supported without an offer: the ceph-proxy "
                "only holds a user key"
            )
        return self

    @property
    def mode(self) -> Literal["offer", "config"]:
        """Offer mode when an offer URL is set, otherwise config mode."""
        return "offer" if self.offer_url is not None else "config"


class CephBackend(StorageBackendBase[CephConfig]):
    """External Ceph RBD backend."""

    backend_type = "ceph"
    display_name = "External Ceph RBD"
    generally_available = False

    @property
    def charm_name(self) -> str:
        """Return the charm application name."""
        return "cinder-volume-ceph"

    @property
    def charm_channel(self) -> str:
        """Return the default charm channel."""
        return OPENSTACK_CHANNEL

    @property
    def charm_revision(self) -> str | None:
        """Return a pinned charm revision, if any."""
        return None

    @property
    def charm_base(self) -> str:
        """Return the target base for this charm."""
        return "ubuntu@24.04"

    @property
    def supports_ha(self) -> bool:
        """Whether this backend supports HA deployments."""
        return True

    def config_type(self) -> type[CephConfig]:
        """Return the configuration model type for this backend."""
        return CephConfig

    def get_endpoint_bindings(self, deployment: Deployment) -> list[dict[str, str]]:
        """Bind ceph to storage space and ceph-access to management."""
        return [
            *super().get_endpoint_bindings(deployment),
            {"endpoint": "ceph", "space": deployment.get_space(Networks.STORAGE)},
            {
                "endpoint": "ceph-access",
                "space": deployment.get_space(Networks.MANAGEMENT),
            },
        ]

    def build_terraform_vars(
        self,
        deployment: Deployment,
        manifest: Manifest,
        backend_name: str,
        config: CephConfig,
    ) -> dict[str, Any]:
        """Build the deploy-storage backends entry for and external Ceph backend."""
        tfvars = super().build_terraform_vars(
            deployment, manifest, backend_name, config
        )
        charm_config = tfvars["charm_config"]
        for key in CONNECTION_FIELDS:
            charm_config.pop(key, None)
        # The key is in proxy's secret, not cinder-volume-ceph
        tfvars["secrets"] = {}

        integrations: dict[str, dict[str, str]] = {
            "ceph-access": dict(CEPH_ACCESS_INTEGRATION)
        }
        if config.mode == "offer":
            ceph: dict[str, str] = {"offer_url": str(config.offer_url)}
            if config.offering_controller:
                ceph["offering_controller"] = config.offering_controller
            integrations["ceph"] = ceph
        else:
            charm_config["create-pool"] = False
            tfvars["ceph_proxy"] = self._ceph_proxy_vars(
                deployment, manifest, backend_name, config
            )
        tfvars["integrations"] = integrations
        return tfvars

    def _manifest_charm(
        self,
        manifest: Manifest,
        backend_name: str,
        charm: str,
        channel: str,
    ) -> tuple[str, int | None]:
        """Channel and revision of a charm from this backend's manifest entry."""
        revision = None
        if backends_cfg := manifest.storage.root.get(self.backend_type):
            if backend_cfg := backends_cfg.root.get(backend_name):
                if charm_cfg := backend_cfg.software.charms.get(charm):
                    channel = charm_cfg.channel or channel
                    revision = charm_cfg.revision
        return channel, revision

    def _ceph_proxy_vars(
        self,
        deployment: Deployment,
        manifest: Manifest,
        backend_name: str,
        config: CephConfig,
    ) -> dict[str, Any]:
        """ceph_proxy entry: a keys-only proxy on the first storage node."""
        nodes = deployment.get_client().cluster.list_nodes_by_role("storage")
        if not nodes:
            raise click.ClickException(
                f"Backend {backend_name!r} needs a storage node to host its "
                "ceph-proxy, and this deployment has none."
            )
        channel, revision = self._manifest_charm(
            manifest, backend_name, CEPH_PROXY_CHARM, CEPH_PROXY_CHANNEL
        )
        return {
            "charm_channel": channel,
            "charm_revision": revision,
            "charm_base": CEPH_PROXY_BASE,
            "machine_ids": [str(nodes[0]["machineid"])],
            "charm_config": {"fsid": config.fsid, "monitor-hosts": config.mon_hosts},
            "user_keys": f"client.{backend_name}:{config.user_key}",
        }

    def rotate_key(
        self,
        deployment: Deployment,
        backend_name: str,
        console: Console,
        key: str | None,
    ) -> None:
        """Rotate the Ceph key of a backend.

        Config mode: re-apply with the new key; ceph-proxy publishes it on
        secret-changed.

        Offer mode: the provider rotated the key; re-create the ceph integration,
        because the provider only publishes keys for new relations.
        """
        client = deployment.get_client()
        try:
            stored = client.cluster.get_storage_backend(backend_name)
        except StorageBackendNotFoundException as e:
            raise click.ClickException(
                f"Storage backend {backend_name!r} not found."
            ) from e
        config = CephConfig.model_validate(stored.config)

        # Check the request before touching Terraform
        preseed: dict = {}
        if config.mode == "config":
            if not key:
                raise click.ClickException(
                    f"Backend {backend_name!r} holds its key in Sunbeam: "
                    "pass the new key with --key-file."
                )
            preseed = dict(stored.config) | {"user-key": key}
            try:
                CephConfig.model_validate(preseed)
            except pydantic.ValidationError as e:
                raise click.ClickException(str(e)) from e
        elif key:
            raise click.ClickException(
                f"Backend {backend_name!r} gets its key from the offer: rotate "
                "it on the Ceph cluster and run this without --key-file."
            )

        self.register_terraform_plan(deployment)
        tfhelper = deployment.get_tfhelper(self.tfplan)
        jhelper = JujuHelper(deployment.juju_controller)
        model = deployment.openstack_machines_model

        step: BaseStep
        if config.mode == "config":
            step = self.create_deploy_step(
                deployment,
                client,
                tfhelper,
                jhelper,
                self.manifest,
                preseed,
                backend_name,
                model,
            )
        else:
            step = RotateCephOfferKeyStep(
                deployment,
                client,
                tfhelper,
                jhelper,
                self.manifest,
                backend_name,
                self,
                model,
            )
        run_plan([TerraformInitStep(tfhelper), step], console)


class RotateCephOfferKeyStep(BaseStep):
    """Re-create the ceph integration of an offer-mode backend."""

    def __init__(
        self,
        deployment: Deployment,
        client: Client,
        tfhelper: TerraformHelper,
        jhelper: JujuHelper,
        manifest: Manifest,
        backend_name: str,
        backend_instance: StorageBackendBase,
        model: str,
    ):
        super().__init__(
            f"Rotate key of backend {backend_name}",
            f"Re-creating the ceph integration of backend {backend_name}",
        )
        self.deployment = deployment
        self.client = client
        self.tfhelper = tfhelper
        self.jhelper = jhelper
        self.manifest = manifest
        self.backend_name = backend_name
        self.backend_instance = backend_instance
        self.model = model

    def run(self, context: StepContext) -> Result:
        """Apply with -replace on the backend's ceph integration."""
        try:
            tfvars = read_config(self.client, self.backend_instance.tfvar_config_key)
        except ConfigItemNotFoundException:
            return Result(ResultType.FAILED, "No storage backends are deployed")
        if self.backend_name not in tfvars.get("backends", {}):
            return Result(
                ResultType.FAILED,
                f"Backend {self.backend_name!r} is not in the storage plan",
            )

        replace = (
            f'-replace=module.backends["{self.backend_name}"]'
            '.juju_integration.extra["ceph"]'
        )
        try:
            self.tfhelper.update_tfvars_and_apply_tf(
                self.client,
                self.manifest,
                tfvar_config=self.backend_instance.tfvar_config_key,
                override_tfvars=tfvars,
                tf_apply_extra_args=[replace],
                reporter=context.reporter,
            )
        except Exception as e:
            LOG.error("Failed to re-create the ceph integration: %r", e)
            return Result(ResultType.FAILED, str(e))

        try:
            self.jhelper.wait_application_ready(
                self.backend_name,
                tfvars["model"],
                accepted_status=["active"],
                timeout=1200,
            )
        except TimeoutError as e:
            return Result(ResultType.FAILED, str(e))
        return Result(ResultType.COMPLETED)
