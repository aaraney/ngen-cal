from __future__ import annotations

import argparse
import collections.abc
import os
import pathlib
import shutil
import types
import typing

import pandas as pd
import yaml

from ngen.cal import _plugin_system as plugin_system
from ngen.cal import configuration


class Args(argparse.Namespace):
    config_file: pathlib.Path


def parse_args(args: collections.abc.Iterable[str] | None = None) -> Args:
    # get the command line parser
    parser = argparse.ArgumentParser(
        description="Calibrate catchments in NGEN NWM architecture."
    )
    parser.add_argument(
        "config_file",
        type=pathlib.Path,
        help="The configuration yaml file for catchments to be operated on",
    )
    return parser.parse_args(args=args, namespace=Args())


def parse_config(parsed: Args) -> tuple[configuration.General, configuration.Model]:
    with open(parsed.config_file) as file:
        conf = yaml.safe_load(file)

    general = configuration.General.parse_obj(conf["general"])
    model = configuration.Model.parse_obj(conf["model"])
    return general, model


def validate_general_config(general: configuration.General) -> None:
    pass


def validate_model_config(model: configuration.Model) -> None:
    pass


def seed_rng(seed: int | None) -> None:
    import random

    random.seed(seed)
    import numpy as np

    # TODO: replace / update. likely obsolescent.
    np.random.seed(seed)


def pre_calibration_general_setup(general: configuration.General) -> None:
    # change directory to workdir
    os.chdir(general.workdir)

    # seed the random number generators if requested
    seed_rng(general.random_seed)


def initialize_plugins(
    plugins: list[typing.Callable | types.ModuleType],
) -> plugin_system.PluginManager:
    plugin_manager = plugin_system.setup_plugin_manager(plugins)
    print(loaded_plugins_as_str(plugin_manager))
    return plugin_manager


def loaded_plugins_as_str(pm: plugin_system.PluginManager) -> str:
    from ngen.cal.utils import type_as_import_string

    plugins: list[str] = []
    for name, plugin in pm.list_name_plugin():
        if not name:
            continue
        # case for a class based plugin. name in this case is the python ref id.
        if name[0].isdigit():
            qualified_name = type_as_import_string(plugin.__class__)
            name = f"{qualified_name} ({name})"

        plugins.append(name)

    return f"Plugins Loaded: {', '.join(plugins)}"


import mealpy


def setup_model_plugins(plugins: list[typing.Callable]) -> ModelPluginDispatcher:
    from ngen.cal import _hookspec as hookspec

    plugin_manager = ModelPluginDispatcher(
        lambda: plugin_system.setup_scoped_plugin_manager(
            hookspec.ModelHooks,
            plugins,
        )
    )
    return plugin_manager


if typing.TYPE_CHECKING:
    from ngen.cal import ngen as mod_ngen


def register_internal_model_plugins(
    plugin_manager: ModelPluginDispatcher,
    model: mod_ngen.NgenBase,
) -> None:
    from ngen.cal.ngen_hooks.ngen_output import TrouteOutput
    from ngen.cal.ngen_hooks.observations import UsgsObservations

    # t-route outputs
    plugin_manager.register(TrouteOutput(model.routing_output))
    # observations
    plugin_manager.register(UsgsObservations())


if typing.TYPE_CHECKING:
    import hypy

    from ngen.cal import ngen as mod_ngen

# TODO: need a transformation

mealpy.FloatVar


def find_eval_feature(
    hydrofabric: pathlib.Path, eval_feature: str | None
) -> hypy.Nexus:
    from ngen.cal import _hydrofabric as mod_hydrofabric

    hf = mod_hydrofabric.read_hydrofabric(hydrofabric)

    eval_nexuses = mod_hydrofabric.build_gauged_hyfeatures_nexuses(hf)
    if eval_feature := eval_feature:
        eval_nexuses = mod_hydrofabric.find_eval_candidates(eval_feature, eval_nexuses)

    if len(eval_nexuses) != 1:
        raise RuntimeError(
            "Currently only a single nexus in the hydrfabric can be gaged, set the eval_feature key to pick one."
        )
    return eval_nexuses.pop()


from ngen.config import realization as mod_realization


def read_realization(realization: pathlib.Path) -> mod_realization.NgenRealization:
    return mod_realization.NgenRealization.parse_file(realization)


# TODO: setup_parameters
# needs:

# key:     model name
# target: 'global'; divide(s)
# name:
# scope: Scope = Scope.Both
# min:
# max: float
# init: float

import dataclasses


@dataclasses.dataclass(slots=True, frozen=True)
class ParameterKey:
    key: str


@dataclasses.dataclass(frozen=True)
class Global:
    pass


@dataclasses.dataclass(frozen=True)
class Divide:
    value: str


Target = Global | Divide


class ParameterIndex(typing.NamedTuple):
    key: ParameterKey
    target: Target


def setup_problem(model: configuration.Model) -> mealpy.Problem:
    from ngen.cal.ngen import NgenUniform

    # setup_model_plugins
    # read realization
    # find_evaluation_feature
    # get_obs

    # still lacking...
    # setup_parameters
    # setup_workdir
    # update_realization

    match inner := model.model:
        case NgenUniform():
            # setup plugins
            plugins = setup_model_plugins(
                typing.cast(list[typing.Callable], inner.plugins)
            )
            register_internal_model_plugins(plugins, inner)

            # make a copy of the config file, just in case
            shutil.copy2(
                inner.realization,
                inner.realization.with_name(inner.realization.name + "_original"),
            )

            # read realization
            realization = read_realization(inner.realization)

            # find eval nexus
            assert inner.hydrofabric is not None
            eval_nexus = find_eval_feature(inner.hydrofabric, inner.eval_feature)

            # retrieve observations
            # TODO: derive this from realization config
            simulation_interval = pd.Timedelta(3600, unit="s")
            simulation_interval = typing.cast(pd.Timedelta, simulation_interval)
            obs = plugins.ngen_cal_model_observations(
                nexus=eval_nexus,
                start_time=realization.time.start_time,
                end_time=realization.time.end_time,
                simulation_interval=simulation_interval,
            )
            obs.rename("obs_flow", inplace=True)

            # TODO: what to do if there are no parameters?
            # TODO: come up with a way to 'namespace' parameters
            # overall idea: map a parameter from the space into a realization
            # use cases so far:
            # global parameter: applied in global section, or equally, to all divides.
            # TODO: in the future, will need some collection of divides 'in the simulation'
            #       for example, the 'independent' calibration strategy
            if inner.params:
                params, derived_params = (
                    mod_ngen._split_calibrated_and_derived_parameters(inner.params)
                )

            # NOTE: not sure if we really need this anymore.
            # I think this is where we will transform the parameter space into
            # one that is compatible with `mealpy`.
            params_df = mod_ngen._params_as_df(params)


def setup_optimizer(general: configuration.General) -> mealpy.Optimizer:
    from ngen.cal.strategy import Algorithm, Estimation

    match strategy := general.strategy:
        case Estimation(algorithm=Algorithm.dds):
            ...
        case Estimation(algorithm=Algorithm.pso):
            from mealpy import PSO

            parameters = strategy.parameters or {}
            # TODO: extract parameter information from type signature for errors / warnings / validation
            # TODO: move all
            return PSO.CL_PSO(epoch=general.iterations, **parameters)

    raise RuntimeError("unreachable")


def main(args: collections.abc.Iterable[str] | None = None) -> None:
    parsed = parse_args(args)
    general, model = parse_config(parsed)

    validate_general_config(general)
    validate_model_config(model)

    pre_calibration_general_setup(general)
    general_plugin_manager = initialize_plugins(
        typing.cast(
            list[typing.Callable | types.ModuleType],
            general.plugins,
        )
    )
    # setup plugins
    general_plugin_manager.hook.ngen_cal_configure(config=general)

    # TODO: handle restart
    problem = setup_problem(model)
    optimizer = setup_optimizer(general)
    optimizer.solve(problem)
    # validation()


import concurrent.futures
import threading

_R = typing.TypeVar("_R")
_P = typing.ParamSpec("_P")

if typing.TYPE_CHECKING:
    import datetime

    import pluggy

    # NOTE: likely change
    from ngen.cal import meta


class ModelPluginDispatcher:
    def __init__(
        self, intialize_plugins_fn: typing.Callable[[], pluggy.PluginManager]
    ) -> None:
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="model_plugin_dispatcher",
        )
        self._thread = self._executor.submit(threading.current_thread).result()
        self._plugin_manager: pluggy.PluginManager = self._submit(intialize_plugins_fn)

    def _submit(
        self, hook: typing.Callable[_P, _R], *args: _P.args, **kwargs: _P.kwargs
    ) -> _R:
        # Re-entrant call from inside a plugin: run inline, or we'd deadlock.
        if threading.current_thread() is self._thread:
            return hook(*args, **kwargs)
        # Blocks the caller; plugin exceptions re-raise in the calling thread.
        return self._executor.submit(hook, *args, **kwargs).result()

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        self._executor.shutdown(wait, cancel_futures=cancel_futures)

    def register(self, plugin: object, name: str | None = None) -> str | None:
        return self._submit(self._plugin_manager.register, plugin, name=name)

    def ngen_cal_model_configure(self, config: mod_ngen.ModelExec) -> None:
        return self._submit(
            self._plugin_manager.hook.ngen_cal_model_configure, config=config
        )

    def ngen_cal_model_observations(
        self,
        nexus: hypy.Nexus,
        start_time: datetime.datetime,
        end_time: datetime.datetime,
        simulation_interval: pd.Timedelta,
    ) -> pd.Series:
        return self._submit(
            self._plugin_manager.hook.ngen_cal_model_observations,
            nexus=nexus,
            start_time=start_time,
            end_time=end_time,
            simulation_interval=simulation_interval,
        )

    def ngen_cal_model_output(self, nexus: hypy.Nexus) -> pd.Series:
        return self._submit(
            self._plugin_manager.hook.ngen_cal_model_output,
            nexus=nexus,
        )

    def ngen_cal_model_iteration_finish(
        self, iteration: int, info: meta.JobMeta
    ) -> None:
        return self._submit(
            self._plugin_manager.hook.ngen_cal_model_iteration_finish,
            iteration=iteration,
            info=info,
        )

    # NOTE: this would be after solve returns
    def ngen_cal_model_validation_cmd(self, binary: str, args: str) -> tuple[str, str]:
        return self._submit(
            self._plugin_manager.hook.ngen_cal_model_validation_cmd,
            binary=binary,
            args=args,
        )


if __name__ == "__main__":
    raise SystemExit(main())
