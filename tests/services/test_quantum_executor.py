# This code is part of Tergite
#
# (C) Copyright Martin Ahindura 2024
#
# This code is licensed under the Apache License, Version 2.0. You may
# obtain a copy of this license in the LICENSE.txt file in the root directory
# of this source tree or at http://www.apache.org/licenses/LICENSE-2.0.
#
# Any modifications or derivative works of this code must retain this
# copyright notice, and modified files need to carry a notice indicating
# that they have been altered from the originals.

"""Tests specific to the quantum executor service"""

import os
import shutil
import socket
from pathlib import Path
from types import SimpleNamespace

import pytest

from libs.device_parameters.dtos import BackendConfig

from ..utils.fixtures import get_fixture_path

_REAL_HARDWARE_QUANTIFY_CONFIG_FILE = get_fixture_path("generic-quantify-config.json")
_REAL_HARDWARE_QUANTIFY_METADATA_FILE = get_fixture_path("real-quantify-config.yml")
_BACKEND_CONFIG_PATH = get_fixture_path("backend_config.toml")
_CALIBRATION_SEED_FILE = get_fixture_path("quantify.seed.toml")


def test_attempts_to_connect_to_real_hardware(tmp_path):
    """Loads the config for the real hardware in the appropriate way"""
    with pytest.raises(socket.timeout):
        backend_conf = BackendConfig.from_toml(
            _BACKEND_CONFIG_PATH, seed_file=_CALIBRATION_SEED_FILE
        )

        from libs.quantum_executor.quantify.executor import QuantifyExecutor

        QuantifyExecutor(
            quantify_config_file=_REAL_HARDWARE_QUANTIFY_CONFIG_FILE,
            quantify_metadata_file=_REAL_HARDWARE_QUANTIFY_METADATA_FILE,
            backend_config=backend_conf,
            **_get_calibration_kwargs(tmp_path),
        )


def test_recalibrate_refuses_more_than_one_cluster(tmp_path, mocker):
    """tergite_tuner calibrates the whole device through one cluster"""
    from libs.quantum_executor.quantify.executor import QuantifyExecutor
    from libs.quantum_executor.quantify.utils.config import QuantifyMetadata

    from ..utils.env import TEST_QUANTIFY_CONFIG_FILE, TEST_QUANTIFY_METADATA_FILE

    calibrate = mocker.patch(
        "libs.quantum_executor.quantify.calibrators.tuner.recalibrate",
        return_value=None,
    )
    executor = QuantifyExecutor(
        quantify_config_file=TEST_QUANTIFY_CONFIG_FILE,
        quantify_metadata_file=TEST_QUANTIFY_METADATA_FILE,
        backend_config=BackendConfig.from_toml(
            _BACKEND_CONFIG_PATH, seed_file=_CALIBRATION_SEED_FILE
        ),
        **_get_calibration_kwargs(tmp_path),
    )
    cluster = executor.quantify_metadata.root["clusterA"]
    executor.quantify_metadata = QuantifyMetadata(
        {"clusterA": cluster, "clusterB": cluster}
    )

    with pytest.raises(ValueError, match="one cluster"):
        executor.recalibrate()
    calibrate.assert_not_called()


def test_executors_of_two_quantify_configs_are_built_one_after_another(tmp_path):
    from libs.quantum_executor.quantify.executor import QuantifyExecutor

    from ..utils.env import TEST_QUANTIFY_CONFIG_FILE, TEST_QUANTIFY_METADATA_FILE

    other_metadata_file = tmp_path / "quantify-metadata.yml"
    shutil.copy(TEST_QUANTIFY_METADATA_FILE, other_metadata_file)
    backend_config = BackendConfig.from_toml(
        _BACKEND_CONFIG_PATH, seed_file=_CALIBRATION_SEED_FILE
    )
    QuantifyExecutor(
        quantify_config_file=TEST_QUANTIFY_CONFIG_FILE,
        quantify_metadata_file=TEST_QUANTIFY_METADATA_FILE,
        backend_config=backend_config,
        **_get_calibration_kwargs(tmp_path),
    )

    other_executor = QuantifyExecutor(
        quantify_config_file=TEST_QUANTIFY_CONFIG_FILE,
        quantify_metadata_file=other_metadata_file,
        backend_config=backend_config,
        **_get_calibration_kwargs(tmp_path),
    )

    assert other_executor.quantify_metadata.root


@pytest.mark.parametrize(
    "tuner_error",
    [None, RuntimeError("tuner failed"), TimeoutError("took longer than 4 seconds")],
    ids=["succeeded", "failed", "timed-out"],
)
def test_recalibration_runs_the_tuner_on_the_executors_own_instruments(
    tmp_path, mocker, tuner_error
):
    """The executor's next job runs on the same cluster, coordinator and transmons,
    whether the recalibration succeeded, failed or ran out of time"""
    from qcodes import Instrument
    from tergite_tuner.backend import ExtendedTransmon

    from libs.quantum_executor.quantify.executor import QuantifyExecutor

    from ..utils.env import TEST_QUANTIFY_CONFIG_FILE, TEST_QUANTIFY_METADATA_FILE

    passed = {}

    def recalibrate(**kwargs):
        passed.update(
            cluster=kwargs["cluster"],
            coordinator=kwargs["coordinator"],
            quantum_device=kwargs["quantum_device"],
        )
        if tuner_error is not None:
            raise tuner_error

    mocker.patch(
        "libs.quantum_executor.quantify.calibrators.tuner.recalibrate",
        side_effect=recalibrate,
    )
    executor = QuantifyExecutor(
        quantify_config_file=TEST_QUANTIFY_CONFIG_FILE,
        quantify_metadata_file=TEST_QUANTIFY_METADATA_FILE,
        backend_config=BackendConfig.from_toml(
            _BACKEND_CONFIG_PATH, seed_file=_CALIBRATION_SEED_FILE
        ),
        **_get_calibration_kwargs(tmp_path),
    )
    coordinator = executor._coordinator
    transmons = [
        executor._quantum_device.get_element(name)
        for name in executor._quantum_device.elements
    ]

    try:
        executor.recalibrate()
    except (RuntimeError, TimeoutError):
        pass

    assert passed["coordinator"] is coordinator is executor._coordinator
    assert passed["quantum_device"] is executor._quantum_device
    assert transmons
    for transmon in transmons:
        assert isinstance(transmon, ExtendedTransmon)
        assert executor._quantum_device.get_element(transmon.name) is transmon
    assert (
        coordinator.get_component(f"ic_{passed['cluster'].name}").instrument
        is passed["cluster"]
    )
    assert Instrument.is_valid(passed["cluster"])
    executor._coordinator.stop()


def test_executors_leave_no_file_descriptors_of_their_clusters_open(tmp_path):
    """qblox-instruments leaves a closed cluster's event loops open, three file
    descriptors each, which a worker's executors would run out of"""
    from libs.quantum_executor.quantify.executor import QuantifyExecutor

    from ..utils.env import TEST_QUANTIFY_CONFIG_FILE, TEST_QUANTIFY_METADATA_FILE

    backend_config = BackendConfig.from_toml(
        _BACKEND_CONFIG_PATH, seed_file=_CALIBRATION_SEED_FILE
    )

    def create_executor() -> QuantifyExecutor:
        return QuantifyExecutor(
            quantify_config_file=TEST_QUANTIFY_CONFIG_FILE,
            quantify_metadata_file=TEST_QUANTIFY_METADATA_FILE,
            backend_config=backend_config,
            **_get_calibration_kwargs(tmp_path),
        )

    create_executor().close()
    open_count = len(os.listdir("/dev/fd"))
    create_executor().close()
    create_executor().close()

    assert len(os.listdir("/dev/fd")) == open_count


def test_executor_refuses_a_missing_tuner_config(tmp_path):
    from libs.quantum_executor.quantify.executor import QuantifyExecutor

    from ..utils.env import (
        TEST_QUANTIFY_CONFIG_FILE,
        TEST_QUANTIFY_METADATA_FILE,
        TEST_QUANTIFY_SEED_FILE,
    )

    backend_config = BackendConfig.from_toml(
        _BACKEND_CONFIG_PATH, seed_file=TEST_QUANTIFY_SEED_FILE
    )
    kwargs = {
        **_get_calibration_kwargs(tmp_path),
        "calib_spi_conf": tmp_path / "x.toml",
    }

    with pytest.raises(FileNotFoundError, match="tergite-tuner's config .*x.toml"):
        QuantifyExecutor(
            TEST_QUANTIFY_CONFIG_FILE,
            TEST_QUANTIFY_METADATA_FILE,
            backend_config,
            **kwargs,
        )


def test_an_executor_without_a_calibrator_never_recalibrates(tmp_path):
    from qblox_scheduler.device_under_test.transmon_element import (
        BasicTransmonElement,
    )

    from libs.quantum_executor.quantify.device import CoreCouplerEdge
    from libs.quantum_executor.quantify.executor import QuantifyExecutor

    from ..utils.env import TEST_QUANTIFY_CONFIG_FILE, TEST_QUANTIFY_METADATA_FILE

    executor = QuantifyExecutor(
        quantify_config_file=TEST_QUANTIFY_CONFIG_FILE,
        quantify_metadata_file=TEST_QUANTIFY_METADATA_FILE,
        backend_config=BackendConfig.from_toml(
            _BACKEND_CONFIG_PATH, seed_file=_CALIBRATION_SEED_FILE
        ),
        **_get_calibration_kwargs(tmp_path),
        calibrator="none",
    )
    device = executor._quantum_device

    assert executor.recalibrate() is None
    assert {type(device.get_element(name)) for name in device.elements} == {
        BasicTransmonElement
    }
    assert {type(device.get_edge(name)) for name in device.edges} == {CoreCouplerEdge}
    executor._coordinator.stop()


def test_a_calibrator_not_installed_is_refused_naming_its_extra(tmp_path, mocker):
    from libs.quantum_executor.quantify.calibrators import (
        CalibrationFiles,
        get_calibrator,
    )

    mocker.patch(
        "importlib.import_module",
        side_effect=ModuleNotFoundError("No module named 'bragi_quantum'", name="x"),
    )

    with pytest.raises(ModuleNotFoundError, match=r"tergite-backend\[bragi\]"):
        get_calibrator("bragi", CalibrationFiles(*[tmp_path] * 4))


def _get_calibration_kwargs(data_dir: Path) -> dict:
    """Gets the data directory and calibration files a QuantifyExecutor needs"""
    from ..utils.env import (
        TEST_CALIBRATION_DEVICE_CONFIG_FILE,
        TEST_CALIBRATION_NODE_CONFIG_FILE,
        TEST_CALIBRATION_SPI_CONFIG_FILE,
        TEST_QUANTIFY_SEED_FILE,
    )

    return dict(
        data_dir=data_dir,
        calib_node_conf=TEST_CALIBRATION_NODE_CONFIG_FILE,
        calib_device_conf=TEST_CALIBRATION_DEVICE_CONFIG_FILE,
        calib_spi_conf=TEST_CALIBRATION_SPI_CONFIG_FILE,
        calib_seed_file=TEST_QUANTIFY_SEED_FILE,
    )


@pytest.mark.parametrize("is_pulse_limited", [True, False], ids=["limits", "no-limits"])
def test_executor_adds_frames_and_defcals_only_where_the_device_has_pulse_limits(
    is_pulse_limited,
):
    from libs.device_parameters import DeviceCalibration
    from libs.quantum_executor.quantify.executor import QuantifyExecutor

    from ..utils.env import TEST_QUANTIFY_SEED_FILE

    backend_config = BackendConfig.from_toml(
        _BACKEND_CONFIG_PATH, seed_file=TEST_QUANTIFY_SEED_FILE
    )
    if not is_pulse_limited:
        backend_config = backend_config.model_copy(update={"pulse_limits": None})
    # it reads no more of the executor than its backend and hardware configs
    executor = SimpleNamespace(backend_config=backend_config, quantify_config=None)
    calibration = DeviceCalibration.from_config(backend_config)

    got = QuantifyExecutor.add_pulse_calibration(executor, calibration)

    assert bool(got.frames) is is_pulse_limited
    assert bool(got.defcals) is is_pulse_limited
