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
"""The 2-qubit simulator, calibrated by tergite-tuner from rough guesses as the
backend recalibrates a chip, and its gate-level jobs on what the tuner found"""

import json
import shutil
from typing import Dict

import numpy as np
import pytest
from tergite_tuner import NodeEnum

from libs.device_parameters import BackendConfig
from libs.quantum_executor.base.circuits import QasmCircuit
from libs.quantum_executor.base.quantum_job.dtos import NativeQobjConfig
from libs.quantum_executor.quantify.utils import calibration
from tests.utils.chips import get_chip_config
from tests.utils.circuits import get_qasm
from tests.utils.env import (
    TEST_CALIBRATION_SPI_CONFIG_FILE,
    TEST_QUANTIFY_CONFIG_FILE,
    TEST_QUANTIFY_METADATA_FILE,
)
from tests.utils.fixtures import get_fixture_path

_SHOTS = 1000
_ELEMENTS = ("q12", "q13")
# the recalibration through those of the nodes takes some eleven minutes alone
_TIMEOUT = 1800
# the whole recalibration takes about an hour
_FULL_TIMEOUT = 7200

# the nodes that set what gate-level jobs need, of those the backend runs, in its order;
# left out are randomized benchmarking and the CZ's, whose fidelities the backend keeps
# none of, n_rabi and motzoi, so X keeps Rabi's amplitude and no DRAG, which the shares
# tolerate, and the 12 transition's Ramsey and motzoi, which only refine the three-state
# readout of the CZ nodes
_QUBIT_NODES = {
    node: calibration._RunMode.ALL_QUBITS
    for node in (
        NodeEnum.RESONATOR_SPECTROSCOPY,
        NodeEnum.QUBIT_01_SPECTROSCOPY,
        NodeEnum.RABI_OSCILLATIONS,
        NodeEnum.RAMSEY_CORRECTION,
        NodeEnum.RESONATOR_SPECTROSCOPY_1,
        NodeEnum.RO_FREQUENCY_TWO_STATE_OPTIMIZATION,
        NodeEnum.RO_AMPLITUDE_TWO_STATE_OPTIMIZATION,
        # the CZ nodes read three states
        NodeEnum.QUBIT_12_SPECTROSCOPY,
        NodeEnum.RABI_OSCILLATIONS_12,
        NodeEnum.RO_FREQUENCY_THREE_STATE_OPTIMIZATION,
        NodeEnum.RO_AMPLITUDE_THREE_STATE_OPTIMIZATION,
    )
}
_COUPLER_NODES = (
    NodeEnum.CZ_CHEVRON,
    NodeEnum.CZ_CALIBRATION,
    NodeEnum.CZ_LOCAL_PHASES,
)
# seven CZ frequencies in place of the tuner's thirty, over the same 6 MHz around the
# device config's guess
_SAMPLESPACE = {
    "cz_chevron": {
        "cz_pulse_frequencies": {
            "q12_q13": list(489.6e6 + np.linspace(-3.0e6, 3.0e6, 7)),
        }
    }
}


# what gate-level jobs read on the calibration the tuner finds, q12's bit first
_EXPECTED_SHARES = {
    "x $0;": {"10": 1.0},
    "x $1;": {"01": 1.0},
    "sx $0;\nsx $0;\nx $1;": {"11": 1.0},
    "h $0;\nh $1;\ncz $0, $1;\nh $1;": {"00": 0.5, "11": 0.5},
}


@pytest.mark.timeout(_TIMEOUT)
def test_the_tuner_calibrates_the_chip_from_rough_guesses_for_gate_level_jobs(
    tmp_path, mocker, monkeypatch
):
    """Through the nodes that set what gate-level jobs need, the CZ chevron over fewer
    frequencies"""
    mocker.patch.dict(
        calibration._INITIAL_QUBITS_NODE_RUN_MAP, _QUBIT_NODES, clear=True
    )
    mocker.patch.object(calibration, "_FIXED_DURATION_COUPLER_NODES", _COUPLER_NODES)
    monkeypatch.setenv("USER_SAMPLESPACE", json.dumps(_SAMPLESPACE))

    _check_recalibration(tmp_path, mocker)


@pytest.mark.full_recalibration
@pytest.mark.timeout(_FULL_TIMEOUT)
def test_the_tuner_calibrates_the_chip_through_every_node_for_gate_level_jobs(
    tmp_path, mocker
):
    _check_recalibration(tmp_path, mocker)


def _check_recalibration(tmp_path, mocker) -> None:
    """Recalibrates the chip from the tuner's device config, which guesses each frequency
    0.5 to 1.3 MHz off, and checks the frequencies it finds and gate-level jobs on them"""
    from libs.quantum_executor.quantify.executor import QuantifyExecutor

    seed_file = tmp_path / "sim_2q.rough.seed.toml"
    shutil.copy(get_fixture_path("sim_2q.rough.seed.toml"), seed_file)
    executor = QuantifyExecutor(
        quantify_config_file=TEST_QUANTIFY_CONFIG_FILE,
        quantify_metadata_file=TEST_QUANTIFY_METADATA_FILE,
        backend_config=BackendConfig.from_toml(
            get_fixture_path("backend_config.simq2.toml"), seed_file=seed_file
        ),
        data_dir=tmp_path / "data",
        calib_node_conf=get_fixture_path("chip_node_config.toml"),
        calib_device_conf=get_fixture_path("chip_calib_device_config.toml"),
        calib_spi_conf=TEST_CALIBRATION_SPI_CONFIG_FILE,
        calib_seed_file=seed_file,
    )

    calibration = executor.recalibrate()

    chip = get_chip_config()
    found = {f"q{int(qubit.id)}": qubit.frequency.value for qubit in calibration.qubits}
    for name in _ELEMENTS:
        # the tuner's Ramsey runs on both at once, each half excited, so each sees half
        # the other's static ZZ of some -100 kHz
        assert found[name] == pytest.approx(chip.qubits[name].frequency, abs=60e3)
    for body, expected in _EXPECTED_SHARES.items():
        shares = _get_shares(executor, body, mocker)
        for outcome, share in shares.items():
            assert share == pytest.approx(expected.get(outcome, 0.0), abs=0.1), body
    executor.close()


def _get_shares(executor, body: str, mocker) -> Dict[str, float]:
    """Runs the statements, measuring q12 and q13, and gets each outcome's share of the
    shots, q12's bit first, each discriminated as the calibration's LDA does"""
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
    for channel, name in enumerate(_ELEMENTS):
        values = np.asarray(dataset[channel]).ravel()
        lda = discriminators[name]
        scores = lda["coef_0"] * values.real + lda["coef_1"] * values.imag
        bits.append((scores + lda["intercept"] > 0).astype(int))
    outcomes = [f"{first}{second}" for first, second in zip(*bits)]
    return {
        outcome: outcomes.count(outcome) / _SHOTS
        for outcome in ("00", "01", "10", "11")
    }
