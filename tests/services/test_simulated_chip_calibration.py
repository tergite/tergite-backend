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
import toml
from tergite_tuner import NodeEnum

from tests.utils.chips import (
    BELL_STATE,
    BELL_STATE_SHARES,
    CHIP_ELEMENTS,
    get_chip_config,
    get_chip_executor,
    get_outcome_shares,
)
from tests.utils.fixtures import get_fixture_path

# the recalibration on fewer points takes some 17 minutes alone with OpenBLAS, as on Linux,
# and longer on a slow CI runner
_TIMEOUT = 3000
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
    executor = get_chip_executor(tmp_path, seed_file, phase_direction)

    turned = get_outcome_shares(executor, _TURNED_STATE, mocker)
    bell = get_outcome_shares(executor, BELL_STATE, mocker)
    executor.close()

    for shares, expected in ((turned, {"11": 1.0}), (bell, BELL_STATE_SHARES)):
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
            (_QUBIT_SAMPLESPACE, CHIP_ELEMENTS),
            (_COUPLER_SAMPLESPACE, ("q12_q13",)),
        )
        for node, settings in samplespace.items()
    }


def _check_recalibration(tmp_path, mocker) -> None:
    """Recalibrates the chip from the tuner's device config, which guesses each frequency
    0.5 to 1.3 MHz off, and checks the frequencies it finds and gate-level jobs on them"""
    seed_file = tmp_path / "sim_2q.rough.seed.toml"
    shutil.copy(get_fixture_path("sim_2q.rough.seed.toml"), seed_file)
    executor = get_chip_executor(tmp_path, seed_file)

    calibration = executor.recalibrate()

    chip = get_chip_config()
    found = {f"q{int(qubit.id)}": qubit.frequency.value for qubit in calibration.qubits}
    for name in CHIP_ELEMENTS:
        # the tuner's Ramsey runs on both at once, each half excited, so each sees half
        # the other's static ZZ of some -100 kHz
        assert found[name] == pytest.approx(chip.qubits[name].frequency, abs=60e3)
    expected_shares = {**_EXPECTED_SHARES, BELL_STATE: BELL_STATE_SHARES}
    for body, expected in expected_shares.items():
        shares = get_outcome_shares(executor, body, mocker)
        for outcome, share in shares.items():
            assert share == pytest.approx(expected.get(outcome, 0.0), abs=0.1), body
    executor.close()
