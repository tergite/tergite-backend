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
"""The CZ of the 2-qubit simulator, its phase corrections calibrated by bragi-quantum as the
backend recalibrates a chip, and the Bell state gate-level jobs make with it"""

import functools
import math
from pathlib import Path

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


@pytest.fixture(autouse=True)
def run_phase_nodes_alone(monkeypatch):
    """Runs the CZ's phase nodes and the readout ones they need, as the sweeps that find
    its pulse take a quarter of an hour, on a chip of the same noise each time"""
    readout_nodes = (
        NodeName.RESONATOR_SPECTROSCOPY_1,
        NodeName.RO_AMPLITUDE_OPTIMIZATION_2STATE,
    )
    phase_nodes = tuple(
        node for node in bragi.COUPLER_NODES if node.startswith("cz_phases")
    )
    monkeypatch.setattr(bragi, "QUBIT_NODES", [(node, False) for node in readout_nodes])
    monkeypatch.setattr(bragi, "FIXED_DURATION_COUPLER_NODES", phase_nodes)
    monkeypatch.setattr(
        executor_module, "get_lab", functools.partial(executor_module.get_lab, seed=1)
    )


@pytest.mark.timeout(600)
@pytest.mark.parametrize("phase_direction", ["ahead", "behind"])
def test_bragi_corrects_the_phases_of_both_qubits_of_a_cz(
    tmp_path, mocker, phase_direction
):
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

    for circuit_shares in shares:
        for outcome, share in circuit_shares.items():
            expected = BELL_STATE_SHARES.get(outcome, 0.0)
            assert share == pytest.approx(expected, abs=0.1)


def _create_miscorrected_seed(directory: Path, phase_direction: str) -> Path:
    """Creates the seed of the calibrated chip, but for its CZ's phase corrections, each
    half a turn off"""
    seed = toml.load(get_fixture_path("sim_2q.seed.toml"))
    # the fixture's are the shifts for carriers that go behind
    sign = -1 if phase_direction == "ahead" else 1
    for coupler in seed["calibration_config"]["coupler"]:
        for name in ("control_rz_lambda", "target_rz_lambda"):
            coupler[name] = sign * coupler[name] + math.pi
    seed_file = directory / "sim_2q.seed.toml"
    seed_file.write_text(toml.dumps(seed))
    return seed_file
