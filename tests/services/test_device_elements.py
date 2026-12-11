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
"""The transmons and coupler edges of each calibrator, which hold the backend's
calibration alike, so that a gate-level job compiles the same whichever it is"""

import importlib
import json
from typing import Any, Dict

import pytest
import toml

from libs.device_parameters import BackendConfig
from tests.utils.circuits import get_gate_level_seed
from tests.utils.env import TEST_BACKEND_SETTINGS_FILE

# each calibrator's elements: the module that has them, its attribute, and what the
# module needs installed
_CALIBRATOR_ELEMENTS = {
    "tuner": (
        "libs.quantum_executor.quantify.calibrators.tuner",
        "TUNER_ELEMENTS",
        "tergite_tuner",
    ),
    "bragi": (
        "libs.quantum_executor.quantify.calibrators.bragi",
        "BRAGI_ELEMENTS",
        "bragi_quantum",
    ),
}
_OPERATIONS = ("Rxy", "measure", "reset")
# what only thresholded and weighted acquisitions read, which gate-level jobs never make,
# and bragi's transmon leaves unset
_UNREAD_MEASURE_KWARGS = ("acq_rotation", "acq_threshold", "acq_weights_sampling_rate")


@pytest.fixture
def backend_config(tmp_path) -> BackendConfig:
    """The test backend config, its coupler of q12 and q13 calibrated"""
    seed_file = tmp_path / "seed.toml"
    seed_file.write_text(toml.dumps(get_gate_level_seed()))
    return BackendConfig.from_toml(TEST_BACKEND_SETTINGS_FILE, seed_file=str(seed_file))


@pytest.mark.parametrize("calibrator", list(_CALIBRATOR_ELEMENTS))
def test_each_calibrators_elements_compile_gates_as_the_core_ones(
    calibrator, backend_config
):
    from libs.quantum_executor.quantify.device import CORE_ELEMENTS

    module, attribute, requirement = _CALIBRATOR_ELEMENTS[calibrator]
    pytest.importorskip(requirement)
    elements = getattr(importlib.import_module(module), attribute)

    expected = _get_gate_configs(backend_config, CORE_ELEMENTS)
    got = _get_gate_configs(backend_config, elements)

    assert json.dumps(got, default=repr) == json.dumps(expected, default=repr)
    assert expected["edges"]["q12_q13"]["square_amp"] > 0


def _get_gate_configs(backend_config: BackendConfig, elements) -> Dict[str, Any]:
    """Gets the compilation configs of the gates gate-level jobs play, on a device of the
    elements set from the backend config"""
    from qblox_scheduler.device_under_test.quantum_device import QuantumDevice

    from libs.quantum_executor.quantify.device import (
        apply_calibration,
        get_frame_frequencies,
    )

    device = QuantumDevice(f"test_elements_{elements.transmon.__name__}")
    apply_calibration(device, backend_config, elements)
    config = device.generate_device_config()
    return {
        "elements": {
            name: {
                operation: {
                    key: value
                    for key, value in config.elements[name][
                        operation
                    ].factory_kwargs.items()
                    if key not in _UNREAD_MEASURE_KWARGS
                }
                for operation in _OPERATIONS
            }
            for name in device.elements
        },
        "edges": {
            name: config.edges[name]["CZ"].factory_kwargs for name in device.edges
        },
        "frames": get_frame_frequencies(device),
    }
