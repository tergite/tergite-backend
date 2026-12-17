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
"""The CZ of the 2-qubit simulator, calibrated by bragi-quantum as the backend recalibrates a
chip, and the Bell state gate-level jobs make with it"""

import functools
import math
from pathlib import Path
from typing import Dict, List

import pytest
import toml

from libs.quantum_executor.quantify import executor as executor_module
from tests.utils.chips import (
    BELL_STATE,
    BELL_STATE_SHARES,
    get_chip_executor,
    get_outcome_shares,
)
from tests.utils.fixtures import get_fixture_path

pytest.importorskip("bragi_quantum.api")

from bragi_quantum.experiments.node_names import NodeName  # noqa: E402

from libs.quantum_executor.quantify.calibrators import bragi  # noqa: E402

# the last gate turns the phase of one qubit into its outcome, so each circuit checks the
# phase correction of one
_MIRRORED_BELL_STATE = "h $0;\nh $1;\ncz $0, $1;\nh $0;"
_CIRCUITS = (BELL_STATE, _MIRRORED_BELL_STATE)


_PHASE_NODES = (NodeName.CZ_PHASES_LOCAL, NodeName.CZ_PHASES_LOCAL_SWAP)


@pytest.fixture(autouse=True)
def run_readout_nodes_alone(monkeypatch):
    """Runs of the qubit nodes those the coupler's need, on a chip of the same noise each
    time"""
    readout_nodes = (
        NodeName.RESONATOR_SPECTROSCOPY,
        NodeName.RESONATOR_SPECTROSCOPY_1,
        NodeName.RO_AMPLITUDE_OPTIMIZATION_2STATE,
    )
    monkeypatch.setattr(bragi, "QUBIT_NODES", [(node, False) for node in readout_nodes])
    monkeypatch.setattr(
        executor_module, "get_twin", functools.partial(executor_module.get_twin, seed=1)
    )


@pytest.mark.timeout(600)
@pytest.mark.parametrize("phase_direction", ["ahead", "behind"])
def test_bragi_corrects_the_phases_of_both_qubits_of_a_cz(
    tmp_path, mocker, monkeypatch, phase_direction
):
    monkeypatch.setattr(bragi, "FIXED_DURATION_COUPLER_NODES", _PHASE_NODES)
    executor = get_chip_executor(
        tmp_path,
        _create_miscorrected_seed(tmp_path, phase_direction),
        phase_direction,
        calibrator="bragi",
    )

    executor.recalibrate()
    # starts from the results the first one kept
    executor.recalibrate()
    shares = [get_outcome_shares(executor, body, mocker) for body in _CIRCUITS]
    executor.close()

    _check_bell_states(shares)


@pytest.mark.timeout(1800)
def test_bragi_finds_the_pulse_of_a_cz(tmp_path, mocker, monkeypatch):
    """By its frequency and amplitude, without the chevron, which would change its duration
    and takes longer"""
    nodes = (NodeName.CZ_PARAMETRIZATION, *_PHASE_NODES)
    monkeypatch.setattr(bragi, "FIXED_DURATION_COUPLER_NODES", nodes)
    seed_file = _create_miscorrected_seed(
        tmp_path, "ahead", cz_pulse_amplitude=0.4, frequency=3.913e9
    )
    executor = get_chip_executor(tmp_path, seed_file, "ahead", calibrator="bragi")

    executor.recalibrate()
    shares = [get_outcome_shares(executor, body, mocker) for body in _CIRCUITS]
    executor.close()

    _check_bell_states(shares)


def _check_bell_states(shares: List[Dict[str, float]]) -> None:
    """Checks that each circuit's outcomes are those of a Bell state"""
    for circuit_shares in shares:
        for outcome, share in circuit_shares.items():
            expected = BELL_STATE_SHARES.get(outcome, 0.0)
            assert share == pytest.approx(expected, abs=0.1)


def _create_miscorrected_seed(
    directory: Path, phase_direction: str, **coupler_values: float
) -> Path:
    """Creates the seed of the calibrated chip, but for its CZ's phase corrections, each
    half a turn off, and the given values"""
    seed = toml.load(get_fixture_path("sim_2q.seed.toml"))
    # the fixture's are the shifts for carriers that go behind
    sign = -1 if phase_direction == "ahead" else 1
    for coupler in seed["calibration_config"]["coupler"]:
        for name in ("control_rz_lambda", "target_rz_lambda"):
            coupler[name] = sign * coupler[name] + math.pi
        coupler.update(coupler_values)
    seed_file = directory / "sim_2q.seed.toml"
    seed_file.write_text(toml.dumps(seed))
    return seed_file
