# SPDX-FileCopyrightText: 2026 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""Tests for the external Ceph backend (OS121)."""

from unittest.mock import MagicMock, Mock, patch

import click
import pytest
from pydantic import ValidationError

from sunbeam.core.common import ResultType
from sunbeam.storage.backends.ceph.backend import (
    CephBackend,
    CephConfig,
    RotateCephOfferKeyStep,
)
from sunbeam.storage.models import BackendValidationException, normalize_backend_config
from sunbeam.storage.steps import reject_noncompliant_config

FSID = "0b84c2d1-ddc7-40af-ab47-99b53b7799fc"
KEY = "AQBUfpVeNl7CHxAA8/f6WTcYFxW2dJ5VyvWmJg=="
NEW_KEY = "AQALkddqixexKhAA4pKqtQ++6hNVqD60z4vhyA=="
OFFER_URL = "admin/microceph-az2.ceph-az2"
REPLACE_ARG = (
    '-replace=module.backends["cinder-ceph-ext"].juju_integration.extra["ceph"]'
)


@pytest.fixture
def backend():
    """Provide a Ceph backend instance with a manifest (no click context)."""
    ceph = CephBackend()
    ceph._manifest = MagicMock()
    ceph._manifest.storage.root = {}
    return ceph


@pytest.fixture
def offer_config():
    """Offer-mode configuration as the CLI passes it."""
    return {"rbd-pool-name": "ext-vol", "offer-url": OFFER_URL}


@pytest.fixture
def proxy_config():
    """Config-mode configuration as the CLI passes it."""
    return {
        "rbd-pool-name": "px-vol",
        "fsid": FSID,
        "mon-hosts": "10.142.254.1",
        "user-key": KEY,
    }


@pytest.fixture
def storage_node(mock_deployment):
    """One storage node, machine 3."""
    client = mock_deployment.get_client.return_value
    client.cluster.list_nodes_by_role.return_value = [
        {"name": "node-1", "machineid": 3, "role": ["storage"]}
    ]
    return client


class TestCephBackendProperties:
    """Static properties of the Ceph backend."""

    def test_backend_type_is_ceph(self, backend):
        """The CLI name is 'ceph'."""
        assert backend.backend_type == "ceph"

    def test_charm_name(self, backend):
        """External backends reuse cinder-volume-ceph."""
        assert backend.charm_name == "cinder-volume-ceph"

    def test_supports_ha(self, backend):
        """RBD backends attach to the HA cinder-volume principal."""
        assert backend.supports_ha is True

    def test_charm_base(self, backend):
        """cinder-volume-ceph is built for 24.04."""
        assert backend.charm_base == "ubuntu@24.04"

    def test_gated(self, backend):
        """New backend type: not generally available yet."""
        assert backend.generally_available is False

    def test_discovered_by_manager(self):
        """The manager's directory scan registers the backend."""
        from sunbeam.storage.manager import StorageBackendManager

        StorageBackendManager._backends = {}
        StorageBackendManager._loaded = False
        manager = StorageBackendManager()
        assert "ceph" in manager.backends()


class TestCephConfig:
    """Mode selection and validation of the config model."""

    def test_offer_mode(self, offer_config):
        """An offer URL alone selects offer mode."""
        cfg = CephConfig.model_validate(offer_config)
        assert cfg.mode == "offer"

    def test_config_mode(self, proxy_config):
        """fsid, monitors and key select config mode."""
        cfg = CephConfig.model_validate(proxy_config)
        assert cfg.mode == "config"

    def test_rejects_both_modes(self, offer_config, proxy_config):
        """An offer and a direct connection at once is ambiguous."""
        with pytest.raises(ValidationError):
            CephConfig.model_validate(offer_config | proxy_config)

    def test_rejects_neither_mode(self):
        """A pool alone gives no way to reach the cluster."""
        with pytest.raises(ValidationError):
            CephConfig.model_validate({"rbd-pool-name": "vol"})

    @pytest.mark.parametrize("missing", ["fsid", "mon-hosts", "user-key"])
    def test_config_mode_needs_all_fields(self, proxy_config, missing):
        """Config mode needs fsid, monitors and the key together."""
        proxy_config.pop(missing)
        with pytest.raises(ValidationError):
            CephConfig.model_validate(proxy_config)

    def test_rbd_pool_name_required(self, offer_config):
        """The pool is always required."""
        offer_config.pop("rbd-pool-name")
        with pytest.raises(ValidationError):
            CephConfig.model_validate(offer_config)

    def test_config_mode_rejects_create_pool(self, proxy_config):
        """The keys-only proxy cannot create pools."""
        with pytest.raises(ValidationError):
            CephConfig.model_validate(proxy_config | {"create-pool": True})

    def test_offer_mode_allows_create_pool(self, offer_config):
        """Over an offer the provider may create the pool."""
        cfg = CephConfig.model_validate(offer_config | {"create-pool": True})
        assert cfg.create_pool is True

    def test_offering_controller_needs_offer_url(self, proxy_config):
        """A controller name means nothing without an offer."""
        with pytest.raises(ValidationError):
            CephConfig.model_validate(proxy_config | {"offering-controller": "ext"})

    def test_fsid_must_be_uuid(self, proxy_config):
        """The fsid is the cluster UUID."""
        with pytest.raises(ValidationError):
            CephConfig.model_validate(proxy_config | {"fsid": "not-a-uuid"})

    @pytest.mark.parametrize(
        "extra",
        [{}, {"create-pool": True}],
        ids=["offer", "offer-create-pool"],
    )
    def test_offer_options_pass_per_option_check(self, offer_config, extra):
        """Valid offer-mode CLI options pass the framework's per-option check."""
        preseed, _ = normalize_backend_config(CephConfig, offer_config | extra)
        reject_noncompliant_config(CephConfig, preseed)

    def test_config_options_pass_per_option_check(self, proxy_config):
        """Valid config-mode CLI options pass the framework's per-option check."""
        preseed, _ = normalize_backend_config(CephConfig, proxy_config)
        reject_noncompliant_config(CephConfig, preseed)

    def test_per_option_check_still_runs_field_validators(self, offer_config):
        """A bad value is still reported against its own option."""
        preseed, _ = normalize_backend_config(
            CephConfig, offer_config | {"fsid": "not-a-uuid"}
        )
        with pytest.raises(BackendValidationException) as exc:
            reject_noncompliant_config(CephConfig, preseed)
        assert "fsid" in str(exc.value)
        assert "rbd_pool_name" not in str(exc.value)

    def test_mode_error_names_cli_options(self):
        """The mode error uses the CLI option names."""
        with pytest.raises(ValidationError) as exc:
            CephConfig.model_validate({"rbd-pool-name": "vol"})
        assert "fsid, mon-hosts, and user-key together" in str(exc.value)

    def test_user_key_is_secret(self, backend):
        """The key is masked in output and handled as a secret."""
        finfo = CephConfig.model_fields["user_key"]
        assert backend._field_is_secret(finfo) is True


class TestCephTerraformVars:
    """The backends entry handed to the deploy-storage plan (os121/8)."""

    def _tfvars(self, backend, deployment, manifest, name, config):
        cfg = CephConfig.model_validate(config)
        return backend.build_terraform_vars(deployment, manifest, name, cfg)

    def test_offer_mode(self, backend, mock_deployment, mock_manifest, offer_config):
        """Offer mode: ceph goes to the offer, no proxy."""
        tfvars = self._tfvars(
            backend, mock_deployment, mock_manifest, "cinder-ceph-ext", offer_config
        )
        assert tfvars["principal_application"] == "cinder-volume"
        assert tfvars["charm_name"] == "cinder-volume-ceph"
        assert tfvars["secrets"] == {}
        assert tfvars["charm_config"] == {"rbd-pool-name": "ext-vol"}
        assert tfvars["integrations"] == {
            "ceph": {"offer_url": OFFER_URL},
            "ceph-access": {
                "application": "openstack-hypervisor",
                "endpoint": "ceph-access",
            },
        }
        assert tfvars.get("ceph_proxy") is None

    def test_offer_mode_cross_controller(
        self, backend, mock_deployment, mock_manifest, offer_config
    ):
        """The offering controller is passed through to the integration."""
        tfvars = self._tfvars(
            backend,
            mock_deployment,
            mock_manifest,
            "cinder-ceph-ext",
            offer_config | {"offering-controller": "ext-ctrl"},
        )
        assert tfvars["integrations"]["ceph"] == {
            "offer_url": OFFER_URL,
            "offering_controller": "ext-ctrl",
        }

    def test_offer_mode_create_pool(
        self, backend, mock_deployment, mock_manifest, offer_config
    ):
        """create-pool reaches the charm in offer mode."""
        tfvars = self._tfvars(
            backend,
            mock_deployment,
            mock_manifest,
            "cinder-ceph-ext",
            offer_config | {"create-pool": True},
        )
        assert tfvars["charm_config"]["create-pool"] is True

    def test_config_mode(
        self, backend, mock_deployment, mock_manifest, proxy_config, storage_node
    ):
        """Config mode: keys-only proxy on a storage node."""
        tfvars = self._tfvars(
            backend, mock_deployment, mock_manifest, "cinder-ceph-px", proxy_config
        )
        assert tfvars["secrets"] == {}
        assert tfvars["charm_config"] == {
            "rbd-pool-name": "px-vol",
            "create-pool": False,
        }
        # The ceph integration to the proxy is wired by the plan itself
        assert tfvars["integrations"] == {
            "ceph-access": {
                "application": "openstack-hypervisor",
                "endpoint": "ceph-access",
            },
        }
        proxy = tfvars["ceph_proxy"]
        assert proxy["machine_ids"] == ["3"]
        assert proxy["charm_config"] == {
            "fsid": FSID,
            "monitor-hosts": "10.142.254.1",
        }
        assert proxy["user_keys"] == f"client.cinder-ceph-px:{KEY}"
        assert proxy["charm_base"] == "ubuntu@24.04"
        storage_node.cluster.list_nodes_by_role.assert_called_once_with("storage")

    def test_config_mode_never_sets_admin_key(
        self, backend, mock_deployment, mock_manifest, proxy_config, storage_node
    ):
        """The proxy must stay keys-only."""
        tfvars = self._tfvars(
            backend, mock_deployment, mock_manifest, "cinder-ceph-px", proxy_config
        )
        assert "admin-key" not in tfvars["ceph_proxy"]["charm_config"]

    def test_provider_fields_not_in_charm_config(
        self, backend, mock_deployment, mock_manifest, proxy_config, storage_node
    ):
        """cinder-volume-ceph has no options for the connection fields."""
        tfvars = self._tfvars(
            backend, mock_deployment, mock_manifest, "cinder-ceph-px", proxy_config
        )
        for key in ("fsid", "mon-hosts", "user-key", "offer-url"):
            assert key not in tfvars["charm_config"]

    def test_config_mode_needs_storage_node(
        self, backend, mock_deployment, mock_manifest, proxy_config
    ):
        """Without a storage node there is nowhere to put the proxy."""
        client = mock_deployment.get_client.return_value
        client.cluster.list_nodes_by_role.return_value = []
        with pytest.raises(click.ClickException):
            self._tfvars(
                backend, mock_deployment, mock_manifest, "cinder-ceph-px", proxy_config
            )

    def test_manifest_channels(
        self, backend, mock_deployment, mock_manifest, proxy_config, storage_node
    ):
        """Both charms follow the per-backend manifest when set."""
        backend_manifest = Mock()
        backend_manifest.software.charms = {
            "cinder-volume-ceph": Mock(channel="2026.1/candidate", revision=42),
            "ceph-proxy": Mock(channel="squid/candidate", revision=7),
        }
        mock_manifest.storage.root = {
            "ceph": Mock(root={"cinder-ceph-px": backend_manifest})
        }
        tfvars = self._tfvars(
            backend, mock_deployment, mock_manifest, "cinder-ceph-px", proxy_config
        )
        assert tfvars["charm_channel"] == "2026.1/candidate"
        assert tfvars["charm_revision"] == 42
        assert tfvars["ceph_proxy"]["charm_channel"] == "squid/candidate"
        assert tfvars["ceph_proxy"]["charm_revision"] == 7

    def test_endpoint_bindings(self, backend, mock_deployment):
        """The ceph endpoint uses the storage space."""
        bindings = backend.get_endpoint_bindings(mock_deployment)
        endpoints = {b.get("endpoint") for b in bindings}
        assert {"cinder-volume", "ceph", "ceph-access"} <= endpoints


class TestCephRotateKey:
    """`sunbeam storage rotate-key` for Ceph backends."""

    def _stored(self, client, name, config):
        record = Mock()
        record.name = name
        record.type = "ceph"
        record.config = config
        client.cluster.get_storage_backend.return_value = record
        return record

    @patch("sunbeam.storage.backends.ceph.backend.run_plan")
    @patch("sunbeam.storage.backends.ceph.backend.JujuHelper")
    def test_config_mode_redeploys_with_new_key(
        self, _jh, run_plan, backend, mock_deployment, mock_console, proxy_config
    ):
        """Config mode: re-run the deploy step with the new key."""
        client = mock_deployment.get_client.return_value
        self._stored(client, "cinder-ceph-px", proxy_config)
        with (
            patch.object(backend, "register_terraform_plan"),
            patch.object(backend, "create_deploy_step") as create_step,
        ):
            backend.rotate_key(mock_deployment, "cinder-ceph-px", mock_console, NEW_KEY)

        preseed = create_step.call_args.args[5]
        assert preseed["user-key"] == NEW_KEY
        assert preseed["fsid"] == FSID
        assert create_step.return_value in run_plan.call_args.args[0]

    def test_config_mode_needs_key(
        self, backend, mock_deployment, mock_console, proxy_config
    ):
        """Config mode cannot rotate without the new key."""
        client = mock_deployment.get_client.return_value
        self._stored(client, "cinder-ceph-px", proxy_config)
        with pytest.raises(click.ClickException):
            backend.rotate_key(mock_deployment, "cinder-ceph-px", mock_console, None)

    @patch("sunbeam.storage.backends.ceph.backend.run_plan")
    @patch("sunbeam.storage.backends.ceph.backend.JujuHelper")
    def test_offer_mode_replaces_integration(
        self, _jh, run_plan, backend, mock_deployment, mock_console, offer_config
    ):
        """Offer mode: re-create the ceph relation to fetch the new key."""
        client = mock_deployment.get_client.return_value
        self._stored(client, "cinder-ceph-ext", offer_config)
        with patch.object(backend, "register_terraform_plan"):
            backend.rotate_key(mock_deployment, "cinder-ceph-ext", mock_console, None)

        steps = run_plan.call_args.args[0]
        rotate = [s for s in steps if isinstance(s, RotateCephOfferKeyStep)]
        assert len(rotate) == 1
        assert rotate[0].backend_name == "cinder-ceph-ext"

    def test_offer_mode_rejects_key(
        self, backend, mock_deployment, mock_console, offer_config
    ):
        """In offer mode the provider owns the key."""
        client = mock_deployment.get_client.return_value
        self._stored(client, "cinder-ceph-ext", offer_config)
        with pytest.raises(click.ClickException):
            backend.rotate_key(
                mock_deployment, "cinder-ceph-ext", mock_console, NEW_KEY
            )


class TestRotateCephOfferKeyStep:
    """The step that re-creates the offer-mode ceph integration."""

    @pytest.fixture
    def step(self, mock_deployment, mock_jhelper, mock_manifest, backend):
        client = mock_deployment.get_client.return_value
        tfhelper = MagicMock()
        return RotateCephOfferKeyStep(
            mock_deployment,
            client,
            tfhelper,
            mock_jhelper,
            mock_manifest,
            "cinder-ceph-ext",
            backend,
            "openstack",
        )

    @patch("sunbeam.storage.backends.ceph.backend.read_config")
    def test_applies_with_replace(self, read_config, step, mock_manifest):
        """Only the ceph integration is replaced; tfvars are re-applied as stored."""
        read_config.return_value = {
            "model": "uuid",
            "backends": {"cinder-ceph-ext": {}},
        }
        result = step.run(MagicMock())

        assert result.result_type == ResultType.COMPLETED
        kwargs = step.tfhelper.update_tfvars_and_apply_tf.call_args.kwargs
        assert kwargs["tf_apply_extra_args"] == [REPLACE_ARG]
        assert kwargs["tfvar_config"] == "TerraformVarsStorageBackends"
        step.jhelper.wait_application_ready.assert_called_once()

    @patch("sunbeam.storage.backends.ceph.backend.read_config")
    def test_apply_failure(self, read_config, step):
        """A failed apply fails the step."""
        read_config.return_value = {
            "model": "uuid",
            "backends": {"cinder-ceph-ext": {}},
        }
        step.tfhelper.update_tfvars_and_apply_tf.side_effect = Exception("boom")
        result = step.run(MagicMock())
        assert result.result_type == ResultType.FAILED
