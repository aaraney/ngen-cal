from __future__ import annotations

import contextlib
import dataclasses
import pathlib
import threading
import typing
import concurrent.futures

import pandas as pd

# NOTE: not sure how to replay to support restarting
# problems I see:
# using the same seed
# consistent hashing of float values
# guaranteeing configs match or at least can be used (e.g., moving parameters around)
# moving from restarting to running


def update_dds_params(value: float, params: list[float]) -> list[float]: ...


def dds(fn, params: list[float], iterations: int):
    for _ in range(iterations):
        objective = fn(params)
        # update params
        params = update_dds_params(objective, params)


# agent work dir
# cal work dir


T = typing.TypeVar("T")


# I think this needs to be thread safe
class Problem(typing.Generic[T]):
    def __init__(
        self,
        fn: CalibrationFn,
        objective_fn,
        obs_fn: ObsFn,
        param_transformer: typing.Callable[[T], ParameterSet],
        location: Location,
        time: Time,
    ):
        self._fn = fn
        self._objective_fn = objective_fn
        self._obs_fn = obs_fn
        self._param_transformer = param_transformer

        self._location = location
        self._time = time

    def __call__(self, params: T) -> float:
        decision_vars = self._param_transformer(params)
        with new_agent(self._wd) as agent:
            obs = self._obs_fn(self._location, self._time)
            sim = self._fn(agent, decision_vars, self._location, self._time)
            value = self._objective_fn(obs, sim)
        return value


_R = typing.TypeVar("_R")
_P = typing.ParamSpec("_P")


class ModelPluginDispatcher:
    def __init__(self):
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        self._thread = self._executor.submit(threading.current_thread).result()

    def _submit(
        self, hook: typing.Callable[_P, _R], *args: _P.args, **kwargs: _P.kwargs
    ) -> _R:
        # Re-entrant call from inside a plugin: run inline, or we'd deadlock.
        if threading.current_thread() is self._thread:
            return hook(*args, **kwargs)
        # Blocks the caller; plugin exceptions re-raise in the calling thread.
        return self._executor.submit(hook, *args, **kwargs).result()

    def shutdown(self, wait=True, *, cancel_futures=False):
        self._executor.shutdown(wait, cancel_futures=cancel_futures)

    # NOTE: probably 'cleanest' to call this manually before 'solve'.
    # alternatively, call in an Optimizer mixin.
    # by overloading 'solve' and calling this first? or in 'initialize_variables'
    def ngen_cal_model_configure(self, config: ModelExec) -> None: ...
    # same as above
    def ngen_cal_model_observations(
        self,
        nexus: Nexus,
        start_time: datetime,
        end_time: datetime,
        simulation_interval: pd.Timedelta,
    ) -> pd.Series: ...

    # NOTE: I think this will need to be dispatched to in our custom Problem's 'obj_func'
    def ngen_cal_model_output(self, nexus: Nexus) -> pd.Series: ...
    # same as above? aside, likely need to add 'epoch' parameter
    def ngen_cal_model_iteration_finish(
        self, iteration: int, info: JobMeta
    ) -> None: ...

    # NOTE: this would be after solve returns
    def ngen_cal_model_validation_cmd(
        self, binary: str, args: str
    ) -> tuple[str, str]: ...


def create_realization(): ...


def update_realization(): ...


class Feature: ...


def main() -> None:
    # parse_config()
    # validate_config()
    # initialize_general_plugins()
    # setup_problem()
    # setup_optimizer()
    # optimize()
    # validation()


# class NgenProblem(mealy.Problem)
class NgenProblem:
    def __init__(self):
        self._nexus = None
        self._obs = None  # put this behind an api
        self._obj_fn = None
        self.__realization = None  # from ngen.config
        self._plugin_provider: ModelPluginDispatcher = None

    @property
    def _realization(self):
        """always return a copy"""
        return self.__realization.copy()

    def obj_func(self, solution: np.ndarray):
        # NOTE: how to get iteration information from Objective?

        # acquire agent working dir.
        # support:
        #   reuse pool
        #   always fresh
        # delete semantics:
        #   always delete
        #   always keep

        # decode solution
        params = self.decode_solution(solution)
        # apply param transformations
        model_params = apply_params(params)

        # create realization
        realization = update_realization(self._realization.copy(), model_params)
        # write realization

        obs = self._obs
        # shell out to ngen
        # TODO: cover mpirun etc.

        # TODO: add metadata in plugin call (e.g., iteration, epoch, working dir)
        # TODO: change dir to working dir before plugin call ensure that
        # existing plugins work as expected.
        sim = self._plugin_provider.ngen_cal_model_output(self._nexus)
        value = self._obj_fn(obs, sim)

        # write / log iteration information
        self._plugin_provider.ngen_cal_model_iteration_finish()
        return value


@dataclasses.dataclass(frozen=True)
class Model:
    objective_function: ObjectiveFn
    plugin_dispatcher: ModelPluginDispatcher


@dataclasses.dataclass(frozen=True)
class ShellModel:
    base_workdir: pathlib.Path

    def __call__(self, parameters: ParameterSet) -> float:
        with new_agent(self.base_workdir) as agent:
            obs = self.objective_function(self._location, self._time)
            sim = self._fn(agent, decision_vars, self._location, self._time)
            value = self._objective_fn(obs, sim)
        return value


def param_factory(params: list[float]) -> ParameterSet: ...


def fn(params: list[float]) -> float:
    # setup agent work dir
    ...


class ParameterSet: ...


@contextlib.contextmanager
def new_agent(wd) -> typing.Generator[Agent, None, None]:
    yield Agent(wd)


class Agent:
    def __init__(self, wd): ...


class CalibrationFn(typing.Protocol):
    def __call__(
        self,
        agent: Agent,
        params: ParameterSet,
        location: Location,
        time: Time,
    ) -> pd.Series: ...


class ObsFn(typing.Protocol):
    def __call__(self, location: Location, time: Time) -> pd.Series: ...


class Location: ...


class Time: ...


class ObjectiveFn(typing.Protocol):
    def __call__(self, obs: pd.Series, sim: pd.Series) -> float: ...
