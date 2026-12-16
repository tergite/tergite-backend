# This code is part of Tergite
#
# (C) Copyright Chalmers Next Labs AB 2026
#
# This code is licensed under the Apache License, Version 2.0. You may
# obtain a copy of this license in the LICENSE.txt file in the root directory
# of this source tree or at http://www.apache.org/licenses/LICENSE-2.0.
#
# Any modifications or derivative works of this code must retain this
# copyright notice, and modified files need to carry a notice indicating
# that they have been altered from the originals.
"""Utilities for testing on a simulated chip behind the dummy clusters"""

from pathlib import Path
from typing import Dict, Optional

import numpy as np
import toml

from libs.device_parameters import BackendConfig
from libs.device_parameters.dtos import ChipConfig
from libs.quantum_executor.base.circuits import QasmCircuit
from libs.quantum_executor.base.quantum_job.dtos import NativeQobjConfig
from tests.utils.circuits import get_gate_level_seed, get_qasm
from tests.utils.env import (
    TEST_BACKEND_SETTINGS_FILE,
    TEST_CALIBRATION_SPI_CONFIG_FILE,
    TEST_QUANTIFY_CONFIG_FILE,
    TEST_QUANTIFY_METADATA_FILE,
)
from tests.utils.fixtures import get_fixture_path

CHIP_ELEMENTS = ("q12", "q13")
BELL_STATE = "h $0;\nh $1;\ncz $0, $1;\nh $1;"
BELL_STATE_SHARES = {"00": 0.5, "11": 0.5}
_SHOTS = 1000


def get_chip_config() -> ChipConfig:
    """Gets the test chip, of q12 and q13 and their coupler, of the simulated chip
    device's backend config

    Returns:
        the chip's true parameters
    """
    settings = toml.load(get_fixture_path("backend_config.simq2.toml"))
    return ChipConfig.model_validate(settings["simulator"]["chip"])


def get_chip_backend_config(directory: Path) -> BackendConfig:
    """Gets the test backend config with the gate-level seed and the test chip

    Args:
        directory: where to write the seed

    Returns:
        the backend config, its simulator section the test chip's
    """
    seed_file = directory / "seed.toml"
    seed_file.write_text(toml.dumps(get_gate_level_seed()))
    config = BackendConfig.from_toml(TEST_BACKEND_SETTINGS_FILE, seed_file=seed_file)
    simulator = {"chip": get_chip_config()}
    return BackendConfig.model_validate({**config.model_dump(), "simulator": simulator})


def get_clusters_device(name: str, directory: Path):
    """Gets a quantum device of the gate-level seed's calibration on the dummy clusters

    Args:
        name: the device's name, unique in the process
        directory: where to write the seed

    Returns:
        the quantum device
    """
    from qblox_scheduler.device_under_test.quantum_device import QuantumDevice

    from libs.quantum_executor.quantify.device import apply_calibration
    from libs.quantum_executor.quantify.utils.config import load_quantify_config

    device = QuantumDevice(name)
    apply_calibration(device, get_chip_backend_config(directory))
    device.hardware_config = load_quantify_config(TEST_QUANTIFY_CONFIG_FILE)
    return device


def get_chip_executor(
    directory: Path,
    seed_file: Path,
    phase_direction: Optional[str] = None,
    calibrator: str = "tuner",
):
    """Gets the executor of the simulated chip device

    Args:
        directory: where to write its backend config and data
        seed_file: the seed of its calibration, which a recalibration writes to
        phase_direction: the phase direction of the chip's carriers and of the device
            config; none leaves it to the side the clusters' LOs sit on
        calibrator: the calibrator it recalibrates with

    Returns:
        the executor, for the caller to close
    """
    from libs.quantum_executor.quantify.executor import QuantifyExecutor

    settings = toml.load(get_fixture_path("backend_config.simq2.toml"))
    if phase_direction is not None:
        settings["device_config"]["phase_directions"] = dict.fromkeys(
            CHIP_ELEMENTS, phase_direction
        )
        for qubit in settings["simulator"]["chip"]["qubits"].values():
            qubit["phase_direction"] = phase_direction
    backend_config_file = directory / "backend_config.toml"
    backend_config_file.write_text(toml.dumps(settings))
    return QuantifyExecutor(
        quantify_config_file=TEST_QUANTIFY_CONFIG_FILE,
        quantify_metadata_file=TEST_QUANTIFY_METADATA_FILE,
        backend_config=BackendConfig.from_toml(
            backend_config_file, seed_file=seed_file
        ),
        data_dir=directory / "data",
        calib_node_conf=get_fixture_path("chip_node_config.toml"),
        calib_device_conf=get_fixture_path("chip_calib_device_config.toml"),
        calib_spi_conf=TEST_CALIBRATION_SPI_CONFIG_FILE,
        calib_seed_file=seed_file,
        calibrator=calibrator,
    )


def get_outcome_shares(executor, body: str, mocker) -> Dict[str, float]:
    """Runs a circuit on the simulated chip device, each shot discriminated as the
    calibration's LDA does

    Args:
        executor: the device's executor
        body: the circuit's OpenQASM statements, before q12 and q13 are measured
        mocker: pytest-mock's mocker, for the run's logger

    Returns:
        each outcome's share of the shots, by its bits, q12's first
    """
    native_config = NativeQobjConfig.from_measurement_settings(
        meas_level=1, meas_return="single", shots=_SHOTS, n_qubits=2
    )
    qasm = get_qasm(body + "\nc[0] = measure $0;\nc[1] = measure $1;", num_clbits=2)
    circuit = QasmCircuit(name="test", qasm=qasm, num_clbits=2)
    (experiment,) = executor.to_circuit_experiments([circuit], native_config)
    dataset = executor.run_native(
        experiment, native_config=native_config, logger=mocker.MagicMock()
    )
    discriminators = executor.backend_config.calibration_config.discriminators["lda"]
    bits = []
    for channel, name in enumerate(CHIP_ELEMENTS):
        values = np.asarray(dataset[channel]).ravel()
        lda = discriminators[name]
        scores = lda["coef_0"] * values.real + lda["coef_1"] * values.imag
        bits.append((scores + lda["intercept"] > 0).astype(int))
    outcomes = [f"{first}{second}" for first, second in zip(*bits)]
    return {
        outcome: outcomes.count(outcome) / _SHOTS
        for outcome in ("00", "01", "10", "11")
    }
