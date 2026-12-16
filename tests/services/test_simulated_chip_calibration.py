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
from pathlib import Path
from typing import Dict

import numpy as np
import pytest
import toml
from tergite_tuner import NodeEnum

from libs.device_parameters import BackendConfig
from libs.quantum_executor.base.circuits import QasmCircuit
from libs.quantum_executor.base.quantum_job.dtos import NativeQobjConfig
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
# the recalibration on fewer points takes some six minutes alone
_TIMEOUT = 1800
# on the tuner's own points it takes some 25 minutes
_FULL_TIMEOUT = 7200

# fewer points than the tuner's over about the same ranges, in the sweeps that take the
# longest: enough for each node's analysis to find its value, though the benchmarking's
# fidelities, of which the backend keeps none, are rough ones
_QUBIT_SAMPLESPACE = {
    NodeEnum.MOTZOI_PARAMETER: {
        "mw_motzois": np.linspace(-0.4, 0.1, 11),
        "X_repetitions": [1, 7],
    },
    NodeEnum.N_RABI_OSCILLATIONS: {
        "mw_amplitudes_sweep": np.linspace(-0.045, 0.045, 11),
        "X_repetitions": [1, 7],
    },
    NodeEnum.RAMSEY_CORRECTION_12: {
        "artificial_detunings": np.array([-2.1, -0.7, 0.7, 2.1]) * 1e6
    },
    NodeEnum.MOTZOI_12_PARAMETER: {
        "mw_motzois": np.linspace(-0.2, 0.4, 11),
        "X_repetitions": [1, 5],
    },
    NodeEnum.RANDOMIZED_BENCHMARKING: {
        "number_of_cliffords": [0, 4, 8, 16, 32],
        "seeds": [0],
    },
}
_COUPLER_SAMPLESPACE = {
    # around the device config's guess
    NodeEnum.CZ_CHEVRON: {
        "cz_pulse_frequencies": 489.6e6 + np.linspace(-3.0e6, 3.0e6, 7)
    },
    NodeEnum.CZ_RB: {"number_of_cliffords": [0, 1, 2, 4, 8], "seeds": [0]},
}


# what gate-level jobs read on the calibration the tuner finds, q12's bit first
_EXPECTED_SHARES = {
    "x $0;": {"10": 1.0},
    "x $1;": {"01": 1.0},
    "sx $0;\nsx $0;\nx $1;": {"11": 1.0},
}
# a virtual Z turns the axis of sx onto that of ry, or against it if it turns back
_TURNED_STATE = "\n".join(
    f"sx ${q};\nrz(pi / 2) ${q};\nry(pi / 2) ${q};" for q in (0, 1)
)
_BELL_STATE = "h $0;\nh $1;\ncz $0, $1;\nh $1;"
_EXPECTED_BELL_SHARES = {"00": 0.5, "11": 0.5}


@pytest.mark.parametrize("phase_direction", ["ahead", "behind"])
def test_jobs_follow_the_phase_direction_the_device_config_gives(
    tmp_path, mocker, phase_direction
):
    """With a virtual Z between pulses of two axes, and a CZ's phase corrections, which
    turn the wrong way if either is played for the other direction"""
    seed_file = tmp_path / "sim_2q.seed.toml"
    seed = toml.load(get_fixture_path("sim_2q.seed.toml"))
    if phase_direction == "ahead":
        # the seed's are the shifts that correct the CZ's phases on carriers that go behind
        for coupler in seed["calibration_config"]["coupler"]:
            coupler["control_rz_lambda"] *= -1
            coupler["target_rz_lambda"] *= -1
    seed_file.write_text(toml.dumps(seed))
    executor = _get_executor(tmp_path, seed_file, phase_direction)

    turned = _get_shares(executor, _TURNED_STATE, mocker)
    bell = _get_shares(executor, _BELL_STATE, mocker)
    executor.close()

    for shares, expected in ((turned, {"11": 1.0}), (bell, _EXPECTED_BELL_SHARES)):
        for outcome, share in shares.items():
            assert share == pytest.approx(expected.get(outcome, 0.0), abs=0.1)


@pytest.mark.timeout(_TIMEOUT)
def test_the_tuner_calibrates_the_chip_from_rough_guesses_for_gate_level_jobs(
    tmp_path, mocker, monkeypatch
):
    """Through every node the backend runs, the longest over fewer points"""
    monkeypatch.setenv("USER_SAMPLESPACE", json.dumps(_get_samplespace()))

    _check_recalibration(tmp_path, mocker)


@pytest.mark.full_recalibration
@pytest.mark.timeout(_FULL_TIMEOUT)
def test_the_tuner_calibrates_the_chip_on_its_own_points_for_gate_level_jobs(
    tmp_path, mocker
):
    _check_recalibration(tmp_path, mocker)


def _get_samplespace() -> Dict[str, Dict[str, Dict[str, list]]]:
    """Gets the tuner's `USER_SAMPLESPACE`: by node and swept setting, each element's values"""
    return {
        node.value: {
            setting: {element: list(values) for element in elements}
            for setting, values in settings.items()
        }
        for samplespace, elements in (
            (_QUBIT_SAMPLESPACE, _ELEMENTS),
            (_COUPLER_SAMPLESPACE, ("q12_q13",)),
        )
        for node, settings in samplespace.items()
    }


def _check_recalibration(tmp_path, mocker) -> None:
    """Recalibrates the chip from the tuner's device config, which guesses each frequency
    0.5 to 1.3 MHz off, and checks the frequencies it finds and gate-level jobs on them"""
    seed_file = tmp_path / "sim_2q.rough.seed.toml"
    shutil.copy(get_fixture_path("sim_2q.rough.seed.toml"), seed_file)
    executor = _get_executor(tmp_path, seed_file)

    calibration = executor.recalibrate()

    chip = get_chip_config()
    found = {f"q{int(qubit.id)}": qubit.frequency.value for qubit in calibration.qubits}
    for name in _ELEMENTS:
        # the tuner's Ramsey runs on both at once, each half excited, so each sees half
        # the other's static ZZ of some -100 kHz
        assert found[name] == pytest.approx(chip.qubits[name].frequency, abs=60e3)
    expected_shares = {**_EXPECTED_SHARES, _BELL_STATE: _EXPECTED_BELL_SHARES}
    for body, expected in expected_shares.items():
        shares = _get_shares(executor, body, mocker)
        for outcome, share in shares.items():
            assert share == pytest.approx(expected.get(outcome, 0.0), abs=0.1), body
    executor.close()


def _get_executor(directory: Path, seed_file: Path, phase_direction=None):
    """Gets the executor of the simulated chip device from the seed, the chip's carriers
    and the device config of the phase direction, or by the clusters' LOs if none"""
    from libs.quantum_executor.quantify.executor import QuantifyExecutor

    settings = toml.load(get_fixture_path("backend_config.simq2.toml"))
    if phase_direction is not None:
        settings["device_config"]["phase_directions"] = dict.fromkeys(
            _ELEMENTS, phase_direction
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
    )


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
