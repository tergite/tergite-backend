# Executors

The executor compiles a job's circuits into the device's native programs and runs them. This
page is for contributors who change how circuits compile or run. What the backend does to a
circuit that can change a job's *results* is in [how_circuits_run.md](how_circuits_run.md).

`QuantifyExecutor` (`libs/quantum_executor/quantify/`) is the only executor, and
`BCC_EXECUTOR_TYPE=quantify` the only type. It schedules with qblox-scheduler on Qblox
clusters, real or dummy. A simulated device is a simulated chip behind dummy clusters (see
[below](#the-simulated-chip)).

## What an executor does

A `QuantumExecutor` (`libs/quantum_executor/base/executor.py`) holds the state a device's jobs
run with: the instruments' coordinator, on real clusters or the simulated chip's twin of one. It implements:

| Method | Does |
| --- | --- |
| `to_circuit_experiments` | compiles a job's circuits into experiments |
| `run_native` | runs the experiments and returns the IQ points |
| `recalibrate` | recalibrates the device, or returns `None` |
| `close` | releases the instruments |

The module functions `preprocess_circuits` and `run_job` drive it, in the heavy worker:

1. **Preprocessing** compiles the job and estimates its duration, which the booking rules need.
2. **Execution** runs it and writes the IQ points.
3. **Postprocessing**, in a light worker, discriminates the IQ points into each shot's
   classical register.

The executor is imported only when a heavy worker builds one, so the API never pays the
seconds quantify takes to import.

## Gate-level jobs

A job file's `params` (`CircuitJobParams`, in `services/scheduler/dtos.py`) hold OpenQASM 3
circuits, with `shots`, `meas_level` (1 or 2) and `meas_return`. Each circuit has a `name`, its
`qasm` and, optionally, `num_clbits`: if given, it must match the classical bits the OpenQASM
declares; if not, the circuit has those.

1. **Parse.** `base/qasm.py` parses each circuit with `openpulse`.
2. **Translate to native gates** (`base/gates.py`): `Rxy`, `Rz`, `CZ`, `Measure`, `Reset`,
   `Delay`, `Barrier`. Other gates are decomposed by a built-in table, by the program's own
   gate definitions, or by OpenQASM's `stdgates.inc`. Control flow and gate modifiers are
   refused.
3. **Map qubits.** Circuit qubit `i` is the device's `i`-th qubit, by the number in its id.
4. **Compile** with the device's calibration, against a qblox-scheduler `QuantumDevice` with a
   transmon per qubit and a `CouplerEdge` per coupler (`quantify/device.py`).
   `quantify/circuits.py` adds the gates' operations in order. A step of qblox-scheduler's
   device compilation (`quantify/scheduling.py`) then times them, as-late-as-possible. See
   [how_circuits_run.md](how_circuits_run.md) for the rules.

A circuit that measures no qubit is refused, since it has no results.

**Refused at upload.** The upload translates each circuit into native gates (steps 1 and 2)
and checks them against the qubits and couplers of the device's config
(`base/device_checks.py`), so a circuit the device cannot run is refused with 422 before the
job is created: one that is not valid OpenQASM 3, a gate given the wrong parameters or
qubits, a statement or gate that is not supported, a `num_clbits` other than the OpenQASM's,
more qubits than the device has, more classical bits than its `max_clbits` (1024 unless its
backend config sets it), or a CZ on qubits no coupler couples. The qubits and classical bits are counted from the registers'
declared sizes before any register is made, so a huge one, as `qubit[100000000] q;`, is
refused at once. The `detail` gives the reason,
the circuit's index in the job file and, for a syntax error outside a `cal` block, its line
(from 1) and column (from 0); they are `null` for any other error:

```json
{
  "detail": {
    "message": "circuit bell is not valid OpenQASM 3: line 4, column 0: missing ';' at 'cx'",
    "circuit_index": 0,
    "line": 4,
    "column": 0
  }
}
```

What depends on the calibration, as a gate on an uncalibrated qubit or a CZ whose coupler is
not calibrated, is checked in preprocessing only: a job may wait in the queue, as behind a
booking, while the device is recalibrated, so the calibration at upload need not be the one
it runs on. Preprocessing checks the qubits and couplers again too. What fails there, or a
circuit that measures no qubit, fails the job with the reason as its `failure_reason`.

**Readout.** Each measurement is acquired on its own channel, numbered in the order the
circuit measures. The `CircuitReadout` saved with the results maps each channel to its qubit
and classical bit. Postprocessing puts each measurement in its bit (bit 0 least
significant); a later measurement of a bit replaces an earlier one.

**Old SDKs.** A job file holding a `qobj` (the Pulse Qobj that SDKs before gate-level jobs
sent) is refused at upload with 400, asking the user to upgrade the SDK.

## Pulse-level jobs

A circuit may hold OpenPulse (`base/pulses.py`):

- a `cal` block, or
- a `defcal` that replaces the gate it matches by name, physical qubits and parameters.

These play on the frames the device publishes, named after its ports (`q12_drive`,
`q12_readout`, `q12_q13_coupler`). They support waveform generators or sample arrays, phase
and frequency shifts and sets, delays, barriers, and `capture_v1` into a classical bit (read
out as a measurement of the frame's qubit).

**Who may send one.** Pulse-level jobs are allowed only when both hold:

- MSS says the user's project may send them. It says so when it asks for the job token,
  which carries a `pulse` claim (`MSSTokenClaims.is_pulse_allowed`).
- The device's backend config sets `pulse_limits` (`base/pulse_limits.py`): amplitude and
  energy per kind of frame, how far a frame's frequency may move, samples per waveform, and
  the duration of a capture and of a shot's pulse-level blocks. A device without them takes
  no pulse-level jobs. See [configuration.md](configuration.md#pulse-level-limits).

Both are checked at upload. The limits are checked again before the job runs.

**Published `defcal`s.** A device that takes pulse-level jobs publishes its frames, and its
`x`, `sx`, `rz` and `cz` as `defcal`s, with its calibration (`quantify/defcals.py`). Each is
the gate compiled on the device and written out as samples, delays and phase shifts, so a job
that copies one plays exactly what the gate plays. `measure` is not published, as jobs may
not define it.

**Phase directions.** A phase shift moves a drive's carrier ahead or behind, as the device
config's [`phase_directions`](configuration.md#phase-directions) says. Where it is ahead
(`get_ahead_elements`), the executor negates the shifts of `Rz` and of a `cal` block, and the
published `defcal`s carry the negated shifts. A CZ's phase corrections are not negated: the
calibration keeps them as the shifts to play, which the calibrator, told the directions, finds.

## Checking a device's configs

`dev/check_gate_level.py` checks a device's configs for gate-level jobs without touching its
instruments. It reports missing calibration and LDA values, couplers whose CZ plays no pulse,
and hardware config that the compiler refuses or that would put an NCO beyond ±500 MHz.

## The simulated chip

A backend config's `[simulator.chip]` section puts a simulated chip behind the device's dummy
clusters. The chip has true parameters that the device's calibration does not see, so the
calibration may be off, as on a real chip. How to configure one is in
[configuration.md](configuration.md#simulated-devices).

**How it plugs in.** The executor starts a `TergiteTwin` in place of the device's dummy
cluster: a chip, and a `TwinCluster`, which is qblox-instruments' own `Cluster`, whose modules
keep what the driver uploads and play it on the chip
(`quantify/simulated_chip/twin.py` builds the twin from the backend config, the quantify
metadata's modules and the hardware config's connectivity). qblox-scheduler's own `ClusterComponent` drives it, so
everything from the compiler to the Q1 programs, waveforms, NCO and LO settings and the
acquisition bins runs as it would on real clusters. A simulated device takes exactly one
cluster, and every instrument of its quantify metadata must be a dummy.

**What it models**, as tergite-twin's `DESIGN.md` details:

| Part | Model |
| --- | --- |
| Transmon | three levels, with T1 and T2, driven by what its drive line's sequencer outputs |
| Readout | each resonator's response to the readout tone on its feedline, at its transmon's level, with noise; drawn shot by shot |
| Coupler | a flux-tunable transmon between two qubits, a mode of its qubits' cell while its flux line plays; a flux pulse at their \|11>-\|02> difference swaps them, giving the CZ's phase |
| Parked coupler | shifts its qubits with its DC current, and adds its static ZZ between driven qubits |
| SPI rack | if listed in the quantify metadata, the currents tergite-tuner sets on it reach the couplers |

A transmon keeps its state from shot to shot: a reset is a wait, so too short a one leaves it
excited, and a measurement dephases it without collapsing it.

**Recalibration.** A simulated device recalibrates with tergite-tuner like a device on real
clusters, in the tuner's real-cluster mode (its dummy mode would fake each node's
acquisitions), on the twin, or with bragi-quantum in its simulated mode, on the same twin.
A recalibration sets no coupler's current: the tuner opens the SPI rack but sets no current
on it, and bragi is given no rack, as [its nodes need none](configuration.md#calibrators).

**Phase directions.** Each qubit of the chip has its own true `phase_direction`, by default
that of its LO, as for a device's.

## Adding an executor

1. **Create the class.** Add a package beside `quantify` in `libs/quantum_executor/`, with a
   subclass of `QuantumExecutor` that implements the four methods above. If the backend needs
   a tune-up, such as training a discriminator, do it in the constructor and put the result
   in its `backend_config`; the heavy worker publishes that config to MSS once the executor
   is loaded.
2. **Compile circuits.** `to_native_circuit` (`base/qasm.py`) gives you native gates. Compile
   them, with the device's calibration, into what your backend runs, acquiring each `Measure`
   on its `channel`. Return them as `CircuitExperiment`s whose readout
   `NativeCircuit.to_readout` gives. Refuse anything you cannot play, such as a `PulseBlock`,
   with an `UnsupportedCircuitError`.
3. **Load it** in `_init_executor` in `services/scheduler/utils.py`, by a new
   `BCC_EXECUTOR_TYPE` (`executor_type` in `utils/config.py`) or by a section of the backend
   config.
4. **Wire it up.** Add its dependencies to `pyproject.toml`. Add its settings to
   `.env.example` and example configs beside `quantify-config.example.json`, and have
   `pkg/provision.sh` write them for a new instance. Document it here.
5. **Test it.** Run the whole suite.
