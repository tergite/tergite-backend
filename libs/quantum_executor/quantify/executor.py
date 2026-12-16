# This code is part of Tergite
#
# (C) Axel Andersson (2022)
# (C) Martin Ahindura (2025)
# (C) Copyright Chalmers Next Labs AB 2026
#
# This code is licensed under the Apache License, Version 2.0. You may
# obtain a copy of this license in the LICENSE.txt file in the root directory
# of this source tree or at http://www.apache.org/licenses/LICENSE-2.0.
#
# Any modifications or derivative works of this code must retain this
# copyright notice, and modified files need to carry a notice indicating
# that they have been altered from the originals.
#
# Refactored by Martin Ahindura (2024)
# Refactored by Stefan Hill (2024)
# Refactored by Chalmers Next Labs 2025

"""
This module implements the quantify executor.
"""

import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

import numpy as np
import qblox_instruments
import toml
import xarray as xr
from qblox_scheduler.analysis.data_handling import OutputDirectoryManager
from qblox_scheduler.backends.graph_compilation import SerialCompiler
from qblox_scheduler.backends.qblox_backend import QbloxHardwareCompilationConfig
from qblox_scheduler.device_under_test.quantum_device import QuantumDevice
from qblox_scheduler.instrument_coordinator import InstrumentCoordinator
from qblox_scheduler.instrument_coordinator.components.qblox import ClusterComponent
from qblox_scheduler.schedules import TimeableSchedule
from qcodes import Instrument
from tergite_twin.instruments import TwinCluster
from tergite_twin.lab import Lab
from threadpoolctl import threadpool_limits

from libs.device_parameters.dtos import BackendConfig
from libs.quantum_executor.base.circuits import CircuitExperiment, QasmCircuit
from libs.quantum_executor.base.executor import QuantumExecutor
from libs.quantum_executor.base.quantum_job.dtos import NativeQobjConfig
from libs.quantum_executor.base.quantum_job.typing import QExperimentResult
from libs.quantum_executor.quantify.calibrators import (
    CalibrationFiles,
    CalibrationHardware,
    CalibratorName,
    get_calibrator,
)
from libs.quantum_executor.quantify.defcals import add_pulse_calibration
from libs.quantum_executor.quantify.device import CORE_ELEMENTS, apply_calibration
from libs.quantum_executor.quantify.experiments import get_circuit_experiments
from libs.quantum_executor.quantify.scheduling import get_compilation_config
from libs.quantum_executor.quantify.simulated_chip.twin import create_twin, get_lab
from libs.quantum_executor.quantify.utils.config import (
    InstrumentConfig,
    QuantifyMetadata,
    load_quantify_config,
)
from libs.quantum_executor.utils.logger import ExperimentLogger

from ...device_parameters import DeviceCalibration

_QBLOX_CLUSTER_TYPE_MAP: Dict[str, qblox_instruments.ClusterType] = {
    "QCM": qblox_instruments.ClusterType.CLUSTER_QCM,
    "QRM": qblox_instruments.ClusterType.CLUSTER_QRM,
    "QCM_RF": qblox_instruments.ClusterType.CLUSTER_QCM_RF,
    "QRM_RF": qblox_instruments.ClusterType.CLUSTER_QRM_RF,
}


class QuantifyExecutor(QuantumExecutor):
    """The controller of the hardware that executes the quantum jobs"""

    # a cache that won't be cleared by the garbage collector
    _non_gc_instruments: Dict[str, Dict[str, Instrument]] = {}

    def __init__(
        self,
        quantify_config_file: Union[str, bytes, os.PathLike],
        quantify_metadata_file: Union[str, bytes, os.PathLike],
        backend_config: BackendConfig,
        *,
        should_reset: bool = False,
        is_cluster_reset_allowed: bool = False,
        data_dir: Path | os.PathLike[str],
        calib_node_conf: Path | os.PathLike[str],
        calib_device_conf: Path | os.PathLike[str],
        calib_spi_conf: Path | os.PathLike[str],
        calib_seed_file: Path | os.PathLike[str],
        calibrator: CalibratorName = "tuner",
        **kwargs,
    ):
        """
        Args:
            quantify_config_file: path to the quantify specific config file
            quantify_metadata_file: path to our custom quantify specific metadata
            backend_config: the general backend configuration regardless of executor type
            should_reset: whether to reset the whole executor; default = False
            is_cluster_reset_allowed: whether the clusters can be reset for this executor; default = False
            data_dir: the directory where to save experiment data
            calib_node_conf: the configuration file for the nodes during calibration
            calib_device_conf: the configuration file for the entire devices during calibration
            calib_spi_conf: the configuration file for the spi during calibration
            calib_seed_file: the calibration seed file
            calibrator: the calibrator the device recalibrates with; none never
                recalibrates it

        Raises:
            ModuleNotFoundError: the calibrator {name} needs tergite-backend[{extra}] ...
            FileNotFoundError: {owner}'s config {file} not found
        """
        self.calib_seed_file = calib_seed_file
        self._calibrator = get_calibrator(
            calibrator,
            CalibrationFiles(
                seed_file=Path(calib_seed_file),
                device_config=Path(calib_device_conf),
                spi_config=Path(calib_spi_conf),
                node_config=Path(calib_node_conf),
            ),
        )
        self.quantify_config = load_quantify_config(quantify_config_file)
        self.quantify_metadata = QuantifyMetadata.from_yaml(quantify_metadata_file)
        self.device_name = backend_config.general_config.name
        self.is_cluster_reset_allowed = is_cluster_reset_allowed

        OutputDirectoryManager.set_datadir(data_dir)
        super().__init__(data_dir=data_dir, backend_config=backend_config)
        self._experiment_delay = self.quantify_metadata.experiment_delay
        self._lab = _get_lab(
            backend_config, self.quantify_metadata, self.quantify_config
        )

        self.coordinator_name = f"{self.device_name}_executor"
        # keyed by the metadata the clusters come from, and whether a simulated chip is
        # behind them, so an executor of other hardware with the same device name never
        # reuses them
        self._instruments_key = str(Path(os.fsdecode(quantify_metadata_file)).resolve())
        if self._lab is not None:
            self._instruments_key += ":simulated-chip"
        self._coordinator = self._get_coordinator(
            should_reset_clusters=should_reset and is_cluster_reset_allowed
        )
        self._compiler = SerialCompiler(name=f"{self.device_name}_compiler")
        self._quantum_device = QuantumDevice(
            self.device_name, hardware_config=self.quantify_config
        )
        self._elements = (
            self._calibrator.elements if self._calibrator is not None else CORE_ELEMENTS
        )
        self._apply_calibration()

    def recalibrate(self, **kwargs) -> DeviceCalibration | None:
        """Recalibrates the executor

        Returns:
            the final device calibration state after recalibration; none if the device
            has no calibrator or no cluster
        """
        cluster = _get_recalibration_cluster(self.quantify_metadata)
        if cluster is None or self._calibrator is None:
            return None

        name, conf = cluster
        results = self._calibrator.recalibrate(
            CalibrationHardware(
                backend_config=self.backend_config,
                coordinator=self._coordinator,
                cluster_name=name,
                cluster_config=conf,
                metadata=self.quantify_metadata,
                hardware_config=self.quantify_config,
                quantum_device=self._quantum_device,
                data_dir=Path(self.data_dir),
                lab=self._lab,
            )
        )
        if isinstance(results, DeviceCalibration):
            logging.info(f"calibration complete. Saving to {self.calib_seed_file}...")
            _save_calibration_seed(results, self.calib_seed_file)
            # so that the jobs after it run on it, not on the calibration it began with
            self.backend_config = self.backend_config.model_copy(
                update={"calibration_config": results.to_calibration_config()}
            )
            self._apply_calibration()
        return results

    def add_pulse_calibration(
        self, calibration: DeviceCalibration
    ) -> DeviceCalibration:
        """Adds to the calibration the frames the device's pulse-level jobs may play on and
        its gates' defcals, as its gate-level jobs play them; none if its backend config
        sets no pulse limits, as it then takes no pulse-level jobs

        Args:
            calibration: the device's calibration, of this executor's backend config

        Returns:
            the calibration, with the frames and defcals where the device takes
            pulse-level jobs
        """
        return add_pulse_calibration(
            calibration, self.backend_config, self.quantify_config
        )

    def to_circuit_experiments(
        self, circuits: List[QasmCircuit], native_config: NativeQobjConfig, /
    ) -> List[CircuitExperiment[TimeableSchedule]]:
        """Compiles the circuits of a gate-level job to gate-level schedules for the
        device's transmons, each circuit qubit i being the i-th qubit by its number

        Args:
            circuits: the circuits of the job
            native_config: the native config for the job

        Returns:
            an experiment per circuit, whose duration its compilation gives

        Raises:
            UnsupportedCircuitError: a circuit has a gate or qubits the device lacks
        """
        return get_circuit_experiments(
            self._quantum_device,
            self.backend_config,
            self._compiler,
            circuits,
            native_config,
        )

    def run_native(
        self,
        experiment: CircuitExperiment[TimeableSchedule],
        *,
        native_config: NativeQobjConfig,
        logger: ExperimentLogger,
    ) -> QExperimentResult:
        """Compiles the experiment of a circuit and runs it on the clusters

        Args:
            experiment: the experiment to run
            native_config: native config for the job
            logger: the logger for the given experiment, which also logs its schedule
                and Q1ASM programs

        Returns:
            xarray.Dataset of results, one data variable per acquisition channel
        """
        if self._experiment_delay > 0:
            time.sleep(self._experiment_delay)

        # Stop any running sequences.
        self._coordinator.stop()

        compiled_schedule = self._compiler.compile(
            schedule=experiment.schedule,
            config=get_compilation_config(self._quantum_device),
        )

        logger.log_Q1ASM_programs(compiled_schedule)
        logger.log_schedule(compiled_schedule)

        self._coordinator.prepare(compiled_schedule)
        self._coordinator.start()
        self._coordinator.wait_done(timeout_sec=10)
        return _to_acq_index_layout(self._coordinator.retrieve_acquisition())

    def _apply_calibration(self) -> None:
        """Sets the quantum device's elements, of the calibrator's classes, from the
        backend config's calibration and the calibrator's rough parameters"""
        apply_calibration(
            self._quantum_device,
            self.backend_config,
            self._elements,
            get_rough_parameters=(
                self._calibrator.get_rough_parameters
                if self._calibrator is not None
                else None
            ),
        )

    def _get_coordinator(self, should_reset_clusters: bool) -> InstrumentCoordinator:
        """Gets the coordinator of the executor's clusters, cached across executors of the
        same metadata, or else creates it"""
        cached_instruments = self.__class__._non_gc_instruments.get(
            self._instruments_key, {}
        )
        try:
            return cached_instruments[self.coordinator_name]
        except KeyError:
            return self._create_coordinator(should_reset_clusters)

    def _create_coordinator(self, should_reset_clusters: bool) -> InstrumentCoordinator:
        """Creates the coordinator of the clusters the metadata lists, and caches it, once
        the cached instruments, which none can then use, are closed"""
        # the cached components first, as closing one reads its cluster
        # FIXME: This global is unnatural but QCoDeS' delegation force us to make
        #   all instruments globals
        self.__class__._close_cached_instruments()
        _close_all_clusters()

        # FIXME: Saving to the class variable just to escape the garbage collector
        #   since QCoDeS already keeps these instruments as globals
        #   and they raise errors if they already exist in QCoDeS
        cached_instruments = self.__class__._non_gc_instruments.setdefault(
            self._instruments_key, {}
        )
        coordinator = InstrumentCoordinator(self.coordinator_name)
        try:
            for cluster in _create_clusters(self.quantify_metadata, self._lab):
                if should_reset_clusters:
                    cluster.reset()
                cluster_component = ClusterComponent(cluster)
                component_name = coordinator.add_component(cluster_component)
                cached_instruments[component_name] = cluster_component
        except Exception:
            coordinator.close()
            raise
        # cached only once it has its clusters: cached before, a cluster that could not be
        # reached left the next executor a coordinator without them, and every job failed
        cached_instruments[self.coordinator_name] = coordinator
        return coordinator

    def close(self) -> None:
        """Stops and closes the clusters, those of every other QuantifyExecutor too"""
        self._coordinator.stop()
        # FIXME: This global is unnatural but QCoDeS is forcing us to do this
        #   Unfortunately, this means closing one instance of this class closes
        #   all clusters of all other instances. But if we don't, __init__ will be a problem
        #   especially in automated tests
        _close_all_clusters()
        self._coordinator.close_all()
        self.__class__._non_gc_instruments.clear()

    @classmethod
    def _close_cached_instruments(cls) -> None:
        for instruments in cls._non_gc_instruments.values():
            for instrument in instruments.values():
                # Instrument.close_all may have closed it
                if Instrument.is_valid(instrument):
                    instrument.close()
        cls._non_gc_instruments.clear()


def _save_calibration_seed(calibration: DeviceCalibration, file: Path) -> None:
    """Writes the calibration to the seed file, which the backend config is read with"""
    seed = {
        "calibration_config": calibration.to_calibration_config().model_dump(
            mode="json"
        )
    }
    with open(file, "w") as seed_file:
        toml.dump(seed, seed_file)


def _create_clusters(
    metadata: QuantifyMetadata, lab: Optional[Lab]
) -> List[qblox_instruments.Cluster]:
    """Creates the clusters the metadata lists, which connects to the real ones, or, with
    a simulated chip's lab, tergite-twin's twins of them, which play on it"""
    return [
        (
            _create_cluster(name, conf)
            if lab is None
            else create_twin(name, lab, _get_dummy_modules(conf))
        )
        for name, conf in metadata.root.items()
        if conf.instrument_type == "Cluster"
    ]


def _create_cluster(name: str, conf: InstrumentConfig) -> qblox_instruments.Cluster:
    """
    Creates and initializes a Cluster object.

    If the configuration indicates a dummy cluster, a dummy configuration is built.
    Otherwise, a real cluster is instantiated and reset.

    Args:
        name: the name of the cluster
        conf: the configuration of the cluster

    Returns:
        qblox_instruments.Cluster for given name and config
    """
    dummy_cfg = None
    if getattr(conf, "is_dummy", False):
        dummy_cfg = _get_dummy_modules(conf)

    return qblox_instruments.Cluster(
        name=name,
        identifier=conf.ip_address,
        dummy_cfg=dummy_cfg,
    )


def _get_dummy_modules(
    conf: InstrumentConfig,
) -> Dict[int, qblox_instruments.ClusterType]:
    """Gets the modules of a dummy cluster of the config, by slot"""
    return {
        int(idx): _QBLOX_CLUSTER_TYPE_MAP[module.instrument_type]
        for idx, module in conf.modules.items()
    }


def _get_lab(
    backend_config: BackendConfig,
    metadata: QuantifyMetadata,
    hardware_config: QbloxHardwareCompilationConfig,
) -> Optional[Lab]:
    """Gets the lab of the simulated chip of the backend config's simulator section, behind
    tergite-twin's digital twin of the metadata's one dummy cluster; none for a device on clusters

    Raises:
        ValueError: a simulated chip plays behind dummy instruments, but {name} is not one
        ValueError: a simulated chip plays behind one cluster, but the quantify metadata
            lists {n}
    """
    simulator = backend_config.simulator
    if simulator is None:
        return None
    for name, conf in metadata.root.items():
        if not conf.is_dummy:
            raise ValueError(
                f"a simulated chip plays behind dummy instruments, but {name} is not one"
            )
    clusters = [
        name
        for name, conf in metadata.root.items()
        if conf.instrument_type == "Cluster"
    ]
    if len(clusters) != 1:
        raise ValueError(
            "a simulated chip plays behind one cluster, but the quantify metadata lists "
            f"{len(clusters)}"
        )
    # BLAS starts a thread for each core it sees, which, under a CPU quota or beside
    # another simulated device, starve one another on the chip's small matrices
    threadpool_limits(limits=1)
    return get_lab(simulator.chip, hardware_config, clusters[0])


def _get_recalibration_cluster(
    metadata: QuantifyMetadata,
) -> Optional[Tuple[str, InstrumentConfig]]:
    """Gets the name and config of the one cluster the metadata lists, which the calibrator
    recalibrates through, or None if it lists none

    Raises:
        ValueError: recalibration runs through one cluster, ... but the quantify metadata lists {n}
    """
    clusters = [
        (name, conf)
        for name, conf in metadata.root.items()
        if conf.instrument_type == "Cluster"
    ]
    if len(clusters) > 1:
        raise ValueError(
            "recalibration runs through one cluster, as the calibrators do, "
            f"but the quantify metadata lists {len(clusters)}"
        )
    return clusters[0] if clusters else None


def _to_acq_index_layout(dataset: xr.Dataset) -> xr.Dataset:
    """Lays out each channel's acquisitions as quantify-scheduler did:
    ``(repetition, acq_index_<channel>)`` when appended, ``(acq_index_<channel>,)`` when
    averaged

    qblox-scheduler returns them flat, their repetitions and indices as coordinates.
    """
    laid_out = xr.Dataset()
    for channel in dataset.data_vars:
        data = dataset[channel]
        acq_index = data["acq_index"].values.astype(int)
        dim = f"acq_index_{channel}"
        if "repetition" not in data.coords:
            order = np.argsort(acq_index, kind="stable")
            laid_out[channel] = ((dim,), data.values[order])
            continue

        repetition = data["repetition"].values.astype(int)
        values = np.empty((repetition.max() + 1, acq_index.max() + 1), data.dtype)
        values[repetition, acq_index] = data.values
        laid_out[channel] = (("repetition", dim), values)
    return laid_out


def _close_all_clusters() -> None:
    """Closes every cluster QCoDeS keeps, and the event loops of their transports, their
    modules' too, which qblox-instruments leaves open, three file descriptors each"""
    loops = [
        loop
        # QCoDeS lists a class's own instances only, not its subclasses'
        for kind in (qblox_instruments.Cluster, TwinCluster)
        for cluster in kind.instances()
        for loop in _get_event_loops(cluster)
    ]
    qblox_instruments.Cluster.close_all()
    for loop in loops:
        if not loop.is_running() and not loop.is_closed():
            loop.close()


def _get_event_loops(
    cluster: qblox_instruments.Cluster,
) -> List[asyncio.AbstractEventLoop]:
    """Gets the event loops of the cluster's transport and its modules'"""
    transport = getattr(cluster, "_transport", None)
    modules = getattr(transport, "_modules", None) or {}
    loops = [getattr(each, "loop", None) for each in [transport, *modules.values()]]
    return [loop for loop in loops if isinstance(loop, asyncio.AbstractEventLoop)]
