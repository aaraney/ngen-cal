from __future__ import annotations

import argparse
import collections.abc
import dataclasses
import io
import itertools
import os
import pathlib
import queue
import shutil
import threading
import types
import typing as ty
import warnings

import mealpy
import numpy as np
import pandas as pd
import typing_extensions as typing
import yaml
from ngen.config import realization

from ngen.cal import _plugin_system as plugin_system
from ngen.cal import configuration
from ngen.cal import ngen as mod_ngen

# NOTE: exception to the import rule b.c. its used so often.
from ngen.cal._logging import log

if typing.TYPE_CHECKING:
    import hypy
    import numpy.typing as npt
    from ngen.config.formulation import Formulation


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


def load_config(parsed: Args) -> dict[str, object]:
    with open(parsed.config_file) as file:
        return yaml.safe_load(file)


def load_general_config(conf: dict[str, object]) -> configuration.General:
    return configuration.General.parse_obj(conf["general"])


def load_model_config(conf: dict[str, object]) -> configuration.Model:
    return configuration.Model.parse_obj(conf)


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

    return f"{', '.join(plugins)}" if plugins else "none loaded"


def log_loaded_plugins(prefix: str, pm: plugin_system.PluginManager) -> None:
    log.info(f"{prefix} plugins: {loaded_plugins_as_str(pm)}")


def setup_model_plugins(plugins: list[typing.Callable]) -> ModelPluginDispatcher:
    from ngen.cal import _hookspec as hookspec

    plugin_manager = ModelPluginDispatcher(
        lambda: plugin_system.setup_scoped_plugin_manager(
            hookspec.ModelHooks,
            plugins,
        )
    )
    return plugin_manager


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


# TODO: need a transformation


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


@dataclasses.dataclass(frozen=True, slots=True)
class Global:
    @classmethod
    def as_str(cls) -> str:
        return "global"


@dataclasses.dataclass(frozen=True, slots=True)
class Explicit:
    @classmethod
    def as_str(cls) -> str:
        return "explicit"


@dataclasses.dataclass(frozen=True, slots=True)
class Divide:
    value: str

    def as_str(self) -> str:
        return self.value


Zone = Global | Explicit | Divide


def parse_zone(value: str) -> Zone:
    if value.strip().lower() == Global.as_str():
        return Global()
    if value.strip().lower() == Explicit.as_str():
        return Explicit()
    return Divide(value=value)


def test_target() -> None:
    target: Zone = Global()
    match target:
        case Global():
            ...
        case Divide(value=value):
            print(value)


from ngen.cal import parameter as mod_parameter


@dataclasses.dataclass(frozen=True, slots=True)
class VariableID:
    model: str
    name: str
    zone: Zone

    # FIXME: fix imports
    _id_str_delim: ty.ClassVar[str] = "::"

    def as_id_str(self) -> str:
        return f"{self.zone.as_str()}{self._id_str_delim}{self.model}{self._id_str_delim}{self.name}"

    @classmethod
    def from_id_str(cls, value: str) -> typing.Self:
        try:
            zone, model, name = value.split(cls._id_str_delim, 2)
        except ValueError:
            raise ValueError(
                f"invalid id, {value!r}. expected 2 {cls._id_str_delim!r} delimiters"
            ) from None
        return cls(name=name, model=model, zone=parse_zone(zone))

    def with_value(self, value: float) -> ModelVariableValue:
        return ModelVariableValue(
            model=self.model,
            name=self.name,
            zone=self.zone,
            value=value,
        )


@dataclasses.dataclass
class Variable:
    model: str
    parameter: mod_parameter.Parameter
    zone: Zone

    @property
    def id(self) -> VariableID:
        return VariableID(model=self.model, name=self.name, zone=self.zone)

    @property
    def name(self) -> str:
        return self.parameter.name

    @property
    def min(self) -> float:
        return self.parameter.min

    @property
    def max(self) -> float:
        return self.parameter.max

    @property
    def init(self) -> float:
        return self.parameter.init

    @property
    def scope(self) -> mod_parameter.Scope:
        return self.parameter.scope

    def with_value(self, value: float) -> ModelVariableValue:
        return ModelVariableValue(
            model=self.model,
            name=self.name,
            zone=self.zone,
            value=value,
        )


@dataclasses.dataclass(frozen=True, slots=True)
class ModelVariableValue:
    model: str
    name: str
    zone: Zone
    value: float

    @property
    def id(self) -> VariableID:
        return VariableID(
            model=self.model,
            name=self.name,
            zone=self.zone,
        )


def update_module(module: Formulation, parameter: ModelVariableValue) -> bool:
    from ngen.config.multi import MultiBMI
    from pydantic import BaseModel

    def update_model_params(m: Formulation) -> None:
        if m.params.model_params is None:
            m.params.model_params = {}  # ty: ignore[invalid-assignment]

        if isinstance(m.params.model_params, BaseModel):
            # NOTE: while correct, this may be a breaking change.
            cls = type(m.params.model_params)
            data = m.params.model_params.dict(by_alias=True, exclude_none=True)
            data[parameter.name] = parameter.value
            m.params.model_params = cls.parse_obj(data)  # ty: ignore[invalid-assignment]
        else:
            m.params.model_params[parameter.name] = parameter.value  # ty: ignore[invalid-assignment]

    if isinstance(module, MultiBMI):
        for m in module.modules:
            if m.params.model_name != parameter.model:
                continue
            update_model_params(m)
            return True
        return False

    update_model_params(module)
    return True


def _pool_base_or_path(path: pathlib.Path | WorkDirPool) -> pathlib.Path:
    if isinstance(path, WorkDirPool):
        return path.base_dir
    return path


def path_model_variables_log(dir: pathlib.Path | WorkDirPool) -> pathlib.Path:
    return _pool_base_or_path(dir) / "ngen_cal_bmi_parameter_df_state.parquet"


def path_decision_variables_log(dir: pathlib.Path | WorkDirPool) -> pathlib.Path:
    return _pool_base_or_path(dir) / "ngen_cal_parameter_df_state.parquet"


def path_objective_log(dir: pathlib.Path | WorkDirPool) -> pathlib.Path:
    return _pool_base_or_path(dir) / "objective_log.txt"


def path_best_params(dir: pathlib.Path | WorkDirPool) -> pathlib.Path:
    return _pool_base_or_path(dir) / "best_params.txt"


def update_objective_log(
    workdir: pathlib.Path | WorkDirPool, iteration: int, score: float
) -> None:
    with open(path_objective_log(workdir), "a+") as fp:
        _update_objective_log(fp, iteration, score)


def _update_objective_log(writer: io.TextIOBase, iteration: int, score: float) -> None:
    writer.write(f"{iteration}, {score}\n")


def write_best_params(workdir: pathlib.Path | WorkDirPool, score: BestScore) -> None:
    with open(path_best_params(workdir), "w+") as fp:
        _write_best_params(fp, score)


def _write_best_params(writer: io.TextIOBase, score: BestScore) -> None:
    writer.write(
        f"{score.current_iteration}\n"
        f"{score.best_iteration}\n"
        f"{score.best_iteration_score}\n"
    )


@dataclasses.dataclass(frozen=True, slots=True)
class BestScore:
    current_iteration: int
    best_iteration: int
    best_iteration_score: float

    @classmethod
    def from_score(cls, current_iteration: int, score: Score) -> typing.Self:
        return cls(
            current_iteration=current_iteration,
            best_iteration=score.iteration,
            best_iteration_score=score.score,
        )


def _read_best_params(reader: io.TextIOBase) -> BestScore:
    current_iter, best_iter, best_iter_score = reader.readlines(3)
    return BestScore(
        current_iteration=int(current_iter),
        best_iteration=int(best_iter),
        best_iteration_score=float(best_iter_score),
    )


def _read_objective_log(reader: io.TextIOWrapper) -> pd.DataFrame:
    return pd.read_csv(reader, header=None, names=["iteration", "value"])


def read_model_variables_log(path: pathlib.Path | WorkDirPool) -> pd.DataFrame:
    return pd.read_parquet(path_model_variables_log(path))


def read_decision_variables_log(path: pathlib.Path | WorkDirPool) -> pd.DataFrame:
    return pd.read_parquet(path_decision_variables_log(path))


def update_model_variables_log(
    path: pathlib.Path | WorkDirPool,
    new: pd.DataFrame,
    iteration: int,
) -> pd.DataFrame:
    path = path_model_variables_log(path)
    old = pd.read_parquet(path) if path.exists() else pd.DataFrame()
    df = _update_parameter_log(old, new, iteration)
    df.to_parquet(path)
    return df


def update_decision_variables_log(
    path: pathlib.Path | WorkDirPool,
    new: pd.DataFrame,
    iteration: int,
) -> pd.DataFrame:
    path = path_decision_variables_log(path)
    old = pd.read_parquet(path) if path.exists() else pd.DataFrame()
    df = _update_parameter_log(old, new, iteration)
    df.to_parquet(path)
    return df


def _update_parameter_log(
    old: pd.DataFrame, new: pd.DataFrame, iteration: int
) -> pd.DataFrame:
    import warnings

    if new.empty:
        return old
    join_cols = ["model", "param", "zone"]
    df = old if not old.empty else pd.DataFrame(columns=join_cols)  # ty: ignore[invalid-argument-type]
    # NOTE: this is a str _not_ an int
    col_name = str(iteration)
    new = new.rename(columns={"value": col_name})
    # SAFETY: in the case of restart, we may be trying to insert a column
    # that already exists. if that is the case, drop the previously
    # recorded column in favor of the new one. they should be equal,
    # but we cannot guarantee that. e.g. a non-deterministic derived
    # parameter.
    if col_name in df:
        if not (df[col_name] == new[col_name]).all():
            previous_values = df[[*join_cols, col_name]].to_string(index=False)
            new_values = new[[*join_cols, col_name]].to_string(index=False)
            warnings.warn(
                f"BMI parameter values for iteration {col_name} "
                f"in already exist and differ from the newly "
                f"computed values; overwriting the previously recorded "
                f"column. This can occur on restart. e.g. a non-deterministic "
                f"derived parameters. Ensure this behavior is intended.\n"
                f"Previous values:\n"
                f"{previous_values}\n"
                f"New values:\n"
                f"{new_values}",
                stacklevel=2,
            )
        df = df.drop(columns=[col_name])
    return df.merge(new, on=join_cols, how="outer")


def create_parameters_dataframe(
    parameters: typing.Iterable[ModelVariableValue],
) -> pd.DataFrame:
    rows = []
    for parameter in parameters:
        rows.append(
            {
                "model": parameter.model,
                "param": parameter.name,
                "zone": parameter.zone.as_str(),
                "value": parameter.value,
            }
        )
    return pd.DataFrame(rows)


def update_realization(
    realization: realization.NgenRealization,
    parameters: typing.Iterable[ModelVariableValue],
) -> None:
    def global_formulation() -> Formulation:
        return realization.global_config.formulations[0]

    def catchment_formulation(id: str) -> Formulation:
        assert realization.catchments is not None, (
            "catchment specific realization not present. verify your realization is correctly configured."
        )
        return realization.catchments[id].formulations[0]

    for parameter in parameters:
        match parameter.zone:
            case Global():
                mod = global_formulation()
                if not update_module(mod, parameter):
                    raise RuntimeError(
                        f"realization update failure; failed to set parameter: {parameter.zone.as_str()} {parameter.model!r} {parameter.name!r}"
                    )

            case _:
                raise RuntimeError(
                    f"unsupported zone: {parameter.zone.as_str()!r}; only 'global' zones are currently supported"
                )


@dataclasses.dataclass
class SearchSpace:
    _decision_variables: dict[VariableID, Variable] = dataclasses.field(
        init=False, default_factory=dict
    )
    _derived_model_variables: dict[VariableID, Variable] = dataclasses.field(
        init=False, default_factory=dict
    )

    @property
    def decision_variables(self) -> typing.Mapping[VariableID, Variable]:
        return self._decision_variables

    @property
    def derived_model_variables(self) -> typing.Mapping[VariableID, Variable]:
        return self._derived_model_variables

    def initial_values(self) -> np.ndarray[np.ndarray[np.float64]]:
        # TODO: does not support algorithms with multiple starting solutions
        return np.array(
            [np.array([var.init for var in self.decision_variables.values()])]
        )

    def decode_mealpy_solution(
        self,
        solution: dict[str, float | npt.NDArray[np.float64]],
    ) -> typing.Iterable[ModelVariableValue]:
        for key, var_value in solution.items():
            var_id = VariableID.from_id_str(key)
            log.debug(f"{type(var_value)=} {var_value=}")
            assert isinstance(var_value, np.floating), (
                f"I think this should be a numpy float? {type(var_value)=} {var_value=}"
            )
            var_value = float(var_value)
            yield var_id.with_value(var_value)

    def apply_mealpy_solution(
        self, solution: dict[str, float | npt.NDArray[np.float64]]
    ) -> typing.Iterable[ModelVariableValue]:

        for zone, group_solution in itertools.groupby(
            ((VariableID.from_id_str(key), value) for key, value in solution.items()),
            key=lambda var_value: var_value[0].zone,
        ):
            zone_solutions: dict[VariableID, float] = {}
            # collect solutions by name
            for var_id, var_value in group_solution:
                # TODO: remove?
                assert isinstance(var_value, np.floating), (
                    f"I think this should be a numpy float? {type(var_value)=} {var_value=}"
                )
                var_value = float(var_value)
                zone_solutions[var_id] = var_value

            applied = apply_transforms(
                zone_solutions,
                itertools.chain(
                    self.decision_variables.values(),
                    self.derived_model_variables.values(),
                ),
                zone,
            )

            for var_id, var_value in applied.items():
                yield var_id.with_value(var_value)

    def as_mealpy_vars(self) -> list[mealpy.FloatVar]:
        return [
            mealpy.FloatVar(name=key.as_id_str(), lb=var.min, ub=var.max)
            for key, var in self.decision_variables.items()
        ]

    @classmethod
    def from_parameters(
        cls,
        parameters: typing.Mapping[str, mod_parameter.Parameters],
    ) -> typing.Self:

        def create_mapping(
            input: dict[str, mod_parameter.Parameters],
        ) -> dict[VariableID, Variable]:
            out = {}
            # TODO: impl zone feature
            zone: typing.Final = Global()
            for model, variables in input.items():
                for variable in variables:
                    var_id = VariableID(model=model, name=variable.name, zone=zone)
                    var = Variable(model=model, parameter=variable, zone=zone)
                    out[var_id] = var
            return out

        decision_variables, derived_variables = (
            mod_ngen._split_calibrated_and_derived_parameters(parameters)
        )

        this = cls()
        this._decision_variables.update(create_mapping(decision_variables))
        this._derived_model_variables.update(create_mapping(derived_variables))
        return this


@dataclasses.dataclass(slots=True)
class SetParameter:
    value: float
    param: mod_parameter.Parameter


ParameterValues = dict[VariableID, float]
SetParameters = dict[VariableID, SetParameter]
UnsetParameters = dict[VariableID, mod_parameter.Parameter]


def set_params_workaround(
    set_params: SetParameters,
) -> mod_parameter.SetParameters:
    out: mod_parameter.SetParameters = {}
    for key, value in set_params.items():
        if key.name in out:
            warnings.warn(
                f"duplicate model variable names detected. {key.name}. this may cause undesirable results.",
                UserWarning,
                stacklevel=2,
            )
        # TODO: fix this
        out[key.name] = mod_parameter.SetParameter(
            value=value.value,
            param=value.param,
        )
    return out


def apply_transforms(
    values: ParameterValues,
    params: typing.Iterable[Variable],
    zone: Zone,
) -> ParameterValues:
    out: ParameterValues = {}
    filtered_params = (p for p in params if p.zone == zone)
    set_params, unset_params = parameters(values, filtered_params)
    set_params_maybe_duplicates = set_params_workaround(set_params)
    for name, param in set_params.items():
        # skip calibration only parameters
        if param.param.scope == mod_parameter.Scope.Cal:
            continue
        # QUESTION: should parameter transformations be aware of their zone?
        # FIXME: requires more surgery. at the moment, within a "zone",
        # parameters are identified by their _name_. this can lead to clashing.
        # they should be identified by their model and name. for now, allow
        # clashing but warn if its detected.
        value = param.param.apply_transform(set_params_maybe_duplicates)
        out[name] = value

    for name, param in unset_params.items():
        assert param.scope != mod_parameter.Scope.Cal, (
            f"invariant: cal scoped parameter. {name}"
        )
        value = param.apply_transform(set_params_maybe_duplicates)
        out[name] = value
    return out


def parameters(
    values: ParameterValues,
    params: typing.Iterable[Variable],
) -> tuple[SetParameters, UnsetParameters]:
    values = values.copy()
    set_params: SetParameters = {}
    unset_params: UnsetParameters = {}
    for param in params:
        value = values.pop(param.id, None)
        if param.scope == mod_parameter.Scope.Bmi:
            assert value is None, (
                f"invariant: bmi scoped parameter in param scoped context. {param.name}"
            )
            unset_params[param.id] = param.parameter
            continue

        assert value is not None, (
            f"invariant: tracked parameter not present. expected: {param.name}"
        )
        set_params[param.id] = SetParameter(value=value, param=param.parameter)

    # parameters that we don't 'calibrate' / track but are present.
    # note, their scope is 'bmi'.
    for var_id, value in values.items():
        param = mod_parameter.Parameter(
            param=var_id.name,
            min=value,
            max=value,
            init=value,
            scope=mod_parameter.Scope.Bmi,
        )
        set_params[var_id] = SetParameter(value=value, param=param)
    return set_params, unset_params


def find_workdir(parent: pathlib.Path) -> list[pathlib.Path]:
    return list(parent.glob("*_ngen_*_worker"))


def find_or_create_restart_workdir(parent: pathlib.Path) -> pathlib.Path:
    import warnings

    workdirs = find_workdir(parent)
    if len(workdirs) > 1:
        warnings.warn(
            "More than one existing workdir, cannot restart", UserWarning, stacklevel=2
        )
    elif len(workdirs) == 1:
        return workdirs[0]
    return create_workdir(parent)


def create_workdir(parent: pathlib.Path | None = None) -> pathlib.Path:
    import datetime
    import tempfile

    # a little hacky... create tmpdir really for the name only
    # remove it, then create it with normal permissions
    workdir = pathlib.Path(
        tempfile.mkdtemp(
            dir=parent,
            prefix=f"{datetime.datetime.now().strftime('%Y%m%d%H%M')}_ngen_",
            suffix="_worker",
        )
    ).resolve()
    shutil.rmtree(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    return workdir


def path_ngen_log(workdir: pathlib.Path) -> pathlib.Path:
    return workdir / "ngen.log"


class WorkDir:
    def __init__(
        self,
        pool: WorkDirPool,
        path: pathlib.Path,
        clean_on_release: bool = False,
    ) -> None:
        import weakref

        self._path = path
        # Runs pool.release(path) once: on release(), or when this object is collected.
        self._finalizer = weakref.finalize(
            self, pool._release, path, clean=clean_on_release
        )

    @property
    def path(self) -> pathlib.Path:
        if not self._finalizer.alive:
            raise RuntimeError("workdir used after release")
        return self._path

    def release(self) -> None:
        self._finalizer()

    def __enter__(self) -> typing.Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


@dataclasses.dataclass
class WorkDirPool:
    base_dir: pathlib.Path = pathlib.Path(".")

    # TODO: could improve this
    _stack: queue.LifoQueue[pathlib.Path | None] = dataclasses.field(
        default_factory=queue.LifoQueue
    )

    def __post_init__(self) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def new(
        cls,
        parent: pathlib.Path = pathlib.Path("."),
        size: int = 1,
    ) -> typing.Self:
        self = cls(base_dir=parent)
        for _ in range(size):
            self._stack.put(None)
        return self

    @classmethod
    def from_restart(
        cls,
        parent: pathlib.Path = pathlib.Path("."),
        size: int = 1,
    ) -> typing.Self:
        workdir = find_or_create_restart_workdir(parent)
        self = cls(base_dir=parent)
        self._stack.put(workdir)
        for _ in range(size - 1):
            self._stack.put(None)
        return self

    def acquire(
        self,
        timeout: float | None = None,
        clean_on_release: bool = False,
    ) -> WorkDir:
        path = self._stack.get(timeout=timeout)
        if path is None:
            path = create_workdir(self.base_dir)
        return WorkDir(self, path, clean_on_release=clean_on_release)

    def _release(self, path: pathlib.Path, clean: bool = False) -> None:
        if clean:
            for item in path.iterdir():
                if item.is_dir() and not item.is_symlink():
                    shutil.rmtree(item)
                else:
                    item.unlink()
        self._stack.put(path)


from mealpy.utils import agent as mealpy_agent


# NOTE: this works, but I would rather not mess with mixins
class TrackOptimizeStepMixin:
    def update_global_best_agent(
        self: mealpy.Optimizer,
        pop: list[mealpy_agent.Agent],
        save: bool = True,
    ) -> list | tuple:
        problem: NgenProblem = self.problem
        pool = problem._workdir_pool

        # NOTE: I _think_ this should be right in all cases?
        # NOTE: may be off by 1?
        base_iteration = self.nfe_counter - len(pop)
        for i, agent in enumerate(pop):
            iteration = base_iteration + i
            decoded_solution = problem.decode_solution(agent.solution)
            # only vars in decision space; no transforms applied
            decision_variables = create_parameters_dataframe(
                problem._search_space.decode_mealpy_solution(decoded_solution)
            )
            # model vars and decision vars in model scope; transformations applied
            model_variables = create_parameters_dataframe(
                problem._search_space.apply_mealpy_solution(decoded_solution)
            )
            # TODO: group updates
            update_objective_log(pool, iteration, agent.target.fitness)
            update_model_variables_log(pool, model_variables, iteration)
            update_decision_variables_log(pool, decision_variables, iteration)

        best_idx = self.get_index_best(pop, problem.minmax)
        best_in_pop = pop[best_idx]
        best_in_pop_interation = base_iteration + best_idx

        sorted_pop, g_best = super().update_global_best_agent(pop, save)
        g_best = typing.cast(mealpy_agent.Agent, g_best)

        if best_in_pop.is_duplicate(g_best):
            self.__g_best_nfe_count = best_in_pop_interation

        # TODO:
        write_best_params(
            pool,
            BestScore(
                # NOTE: I _think_ this is right?
                current_iteration=self.nfe_counter - 1,
                best_iteration=self.__g_best_nfe_count,
                best_iteration_score=best_in_pop.target.fitness,
            ),
        )

        return sorted_pop, g_best


@typing.final
class NgenProblem(mealpy.Problem):
    def __init__(
        self,
        search_space: SearchSpace,
        realization_path: pathlib.Path,
        realization: realization.NgenRealization,
        workdir_pool: WorkDirPool,
        plugins: ModelPluginDispatcher,
        eval_nexus: hypy.Nexus,
        cmd: str,
        objective_fn: typing.Callable[[pd.Series], float],
        minmax: typing.Literal["min", "max"] = "min",
        **kwargs,
    ) -> None:

        self._realization = realization
        # FIXME: messy
        self._realization_path = realization_path

        # FIXME: starting to get messy
        self._plugins = plugins
        self._eval_nexus = eval_nexus

        self._search_space = search_space
        bounds = self._search_space.as_mealpy_vars()

        self._cmd = cmd
        self._workdir_pool = workdir_pool
        self._objective_fn = objective_fn

        # SAFETY: concurrent.futures.ThreadPoolExecutor guarantees that tasks
        # are submitted in the order they are received.
        self._nfe = 0
        # NOTE: this isn't _strictly_ necessary b.c. GIL
        self._nfe_mu = threading.Lock()

        self._best_score: Score | None = None
        self._best_score_mu = threading.Lock()

        super().__init__(bounds=bounds, minmax=minmax, log_to=None, **kwargs)

    def starting_solutions(self) -> np.ndarray[np.ndarray[np.float64]]:
        return self._search_space.initial_values()

    @typing.override
    def obj_func_mixin_version(self, solution: np.ndarray) -> float:
        with self._nfe_mu:
            self._nfe += 1
            nfe = self._nfe

        pool: typing.Final = self._workdir_pool
        decoded_solution = self.decode_solution(solution)

        # model vars and decision vars in model scope; transformations applied
        update_config_iter = self._search_space.apply_mealpy_solution(decoded_solution)

        # update realization
        realization = self._realization.copy(deep=True)
        update_realization(realization, update_config_iter)

        with pool.acquire() as workdir:
            # write realization
            with open(workdir.path / self._realization_path.name, "w") as fp:
                fp.write(realization.json(by_alias=True, exclude_none=True))

            # run model; unblocks other `obj_func` calls in threading mode
            run_command(self._cmd, workdir.path)

            # TODO: add job meta parameter
            # get output
            sim = self._plugins.ngen_cal_model_output(self._eval_nexus)

            # score run
            score = self._objective_fn(sim)

            self._plugins.ngen_cal_model_iteration_finish(
                nfe,
                JobMeta(
                    root_dir=pool.base_dir,
                    workdir=workdir.path,
                    log_file=path_ngen_log(workdir.path),
                ),
            )
        return score

    def increment_iteration(self) -> int:
        with self._nfe_mu:
            iteration = self._nfe
            self._nfe += 1
        return iteration

    @typing.override
    def obj_func(self, solution: np.ndarray) -> float:
        iteration = self.increment_iteration()

        pool: typing.Final = self._workdir_pool
        decoded_solution = self.decode_solution(solution)

        # model vars and decision vars in model scope; transformations applied
        update_config_iter, model_variables_iter = itertools.tee(
            self._search_space.apply_mealpy_solution(decoded_solution)
        )

        # update realization
        realization = self._realization.copy(deep=True)
        update_realization(realization, update_config_iter)

        with pool.acquire() as workdir:
            # write realization
            with open(workdir.path / self._realization_path.name, "w") as fp:
                fp.write(realization.json(by_alias=True, exclude_none=True))

            # run model; unblocks other `obj_func` calls in threading mode
            run_command(self._cmd, workdir.path)

            # TODO: add job meta parameter
            # get output
            sim = self._plugins.ngen_cal_model_output(self._eval_nexus)

            # score run
            score = self._objective_fn(sim)

            self._plugins.ngen_cal_model_iteration_finish(
                iteration,
                JobMeta(
                    root_dir=pool.base_dir,
                    workdir=workdir.path,
                    log_file=path_ngen_log(workdir.path),
                ),
            )

        # only vars in decision space; no transforms applied
        decision_variables = create_parameters_dataframe(
            self._search_space.decode_mealpy_solution(decoded_solution)
        )
        # model vars and decision vars in model scope; transformations applied
        model_variables = create_parameters_dataframe(model_variables_iter)

        # NOTE: these could interleave
        update_objective_log(pool, iteration, score)
        update_model_variables_log(pool, model_variables, iteration)
        update_decision_variables_log(pool, decision_variables, iteration)

        iter_score = Score(iteration=iteration, score=score)
        best = self.global_best_score(iter_score)
        write_best_params(pool, BestScore.from_score(iteration, best))
        return score

    def global_best_score(self, score: Score) -> Score:
        with self._best_score_mu:
            g_best = self._best_score
            if g_best is None:
                self._best_score = score
                g_best = score

        return g_best.best(score, self.minmax)


import math


@dataclasses.dataclass(frozen=True, slots=True)
class Score:
    iteration: int
    score: float

    def best(self, other: Score, minmax: typing.Literal["min", "max"]) -> Score:
        if math.isnan(other.score):
            return self
        if math.isnan(self.score):
            return other
        pick = min if minmax == "min" else max
        return pick(self, other, key=lambda s: s.score)


# NOTE: obsoletes ngen.cal.meta.JobMeta
@dataclasses.dataclass(frozen=True, slots=True)
class JobMeta:
    root_dir: pathlib.Path
    workdir: pathlib.Path
    log_file: pathlib.Path


def run_command(
    cmd: str,
    workdir: pathlib.Path,
    log_file: pathlib.Path | None = None,
) -> None:
    """default log_file location used if log_file is not provided"""
    import subprocess

    if log_file is None:
        log_file = path_ngen_log(workdir)
    with open(log_file, "a+") as fp:
        # TODO: check if shell really needs to be on
        subprocess.check_call(cmd, stdout=fp, stderr=fp, shell=True, cwd=workdir)


def curry_objective_function(
    observed_hydrograph: pd.Series,
    objective: typing.Callable[[pd.Series, pd.Series], float],
    eval_range: tuple[datetime.datetime, datetime.datetime] | None = None,
) -> typing.Callable[[pd.Series], float]:
    def calculate_objective_function(simulated_hydrograph: pd.Series) -> float:
        df = pd.merge(
            simulated_hydrograph,
            observed_hydrograph,
            left_index=True,
            right_index=True,
        )
        if eval_range:
            df = df.loc[eval_range[0] : eval_range[1]]
        if df.empty:
            lines = ["Cannot compute objective function, do time indicies align?"]
            if eval_range:
                lines.append(f"eval range: [{eval_range[0]!s} : {eval_range[1]!s}]")
            lines.extend(
                (
                    f"sim interval: [{simulated_hydrograph.index.min()!s} : {simulated_hydrograph.index.max()!s}]",
                    f"obs interval: [{observed_hydrograph.index.min()!s} : {observed_hydrograph.index.max()!s}]",
                )
            )
            log.warning("\n\t".join(lines))

        # Evaluate custom objective function providing simulated, observed series
        return objective(df["obs_flow"], df["sim_flow"])
        # NOTE: consider
        # return objective(df.iloc[:, 0], df.iloc[:, 1])

    return calculate_objective_function


def build_command(model: mod_model.ModelExec) -> str:
    return f"{model.get_binary()} {model.get_args()}"


# TODO: clean up params
def setup_problem(model: configuration.Model, workdir_pool: WorkDirPool) -> NgenProblem:
    from ngen.cal.ngen import NgenUniform

    # setup_model_plugins
    # read realization
    # find_evaluation_feature
    # get_obs
    # setup_parameters
    # update_realization
    # setup_workdir

    # still lacking...
    # logging
    # restart

    inner = model.model.unwrap()
    match inner:
        case NgenUniform():
            # setup plugins
            plugins = setup_model_plugins(
                typing.cast(list[typing.Callable], inner.plugins)
            )
            register_internal_model_plugins(plugins, inner)
            plugins.log_loaded()

            # configure plugins
            plugins.ngen_cal_model_configure(inner)

            # make a copy of the config file, just in case
            shutil.copy2(
                inner.realization,
                inner.realization.with_name(inner.realization.name + "_original"),
            )

            # read realization
            realization = read_realization(inner.realization)

            evaluation_period = determine_evaluation_period(
                realization, inner.eval_params
            )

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

            # get eval period
            # inner.eval_params
            objective_function = curry_objective_function(
                obs, inner.eval_params.objective, evaluation_period
            )
            target = inner.eval_params.target

            # TODO: what to do if there are no parameters?
            # TODO: come up with a way to 'namespace' parameters
            # TODO: implement zones
            # if inner.params:
            search_space = SearchSpace.from_parameters(inner.params)

            return NgenProblem(
                search_space=search_space,
                realization_path=inner.realization,
                realization=realization,
                workdir_pool=workdir_pool,
                plugins=plugins,
                eval_nexus=eval_nexus,
                cmd=build_command(inner),
                objective_fn=objective_function,
                minmax=target,
            )
        case _:
            raise RuntimeError(f"unsupported type: {type(inner)}")


from ngen.cal import model as mod_model


def determine_evaluation_period(
    realization: mod_realization.NgenRealization,
    evaluation_options: mod_model.EvaluationOptions,
) -> tuple[datetime.datetime, datetime.datetime]:
    # NOTE: I don't think its ever validated that the eval time is a subset of
    # the sim time? this should be moved up into the config validation phase.
    # NOTE: refactor this function into a method on a different object.
    return (
        evaluation_options.evaluation_start or realization.time.start_time,
        evaluation_options.evaluation_stop or realization.time.end_time,
    )


def setup_workdir_pool(general: configuration.General) -> WorkDirPool:
    return (
        WorkDirPool.from_restart(general.workdir, general.max_workers)
        if general.restart
        else WorkDirPool.new(general.workdir, general.max_workers)
    )


def setup_optimizer(general: configuration.General) -> mealpy.Optimizer:
    from ngen.cal.strategy import Algorithm, Estimation

    match strategy := general.strategy:
        case Estimation(algorithm=Algorithm.dds):
            from ngen.cal import dds

            parameters = strategy.parameters or {}

            # TODO: extract parameter information from type signature for errors / warnings / validation
            # TODO: move all
            return dds.OriginalDDS(epoch=general.iterations, **parameters)
            # class OriginalDDS(TrackOptimizeStepMixin, dds.OriginalDDS): ...
            # return OriginalDDS(epoch=general.iterations, **parameters)
        case Estimation(algorithm=Algorithm.pso):
            from mealpy import PSO

            parameters = strategy.parameters or {}
            # TODO: extract parameter information from type signature for errors / warnings / validation
            # TODO: move all
            return PSO.CL_PSO(epoch=general.iterations, **parameters)

    raise RuntimeError("unreachable")


def setup_logging(general: configuration.General) -> None:
    from ngen.cal._logging import configure_logging

    if general.log:
        print("setting up logging")
        configure_logging(general.log_level)


def optimizer_mode(
    optimizer: mealpy.Optimizer, max_workers: int
) -> typing.Literal["thread", "single"]:
    if optimizer.is_parallelizable and max_workers > 1:
        return "thread"
    return "single"


# NOTE: why are multiple work dirs made?
def main(args: collections.abc.Iterable[str] | None = None) -> None:
    parsed = parse_args(args)
    raw_config = load_config(parsed)

    general = load_general_config(raw_config)
    validate_general_config(general)
    # setup logging as early as possible
    setup_logging(general)

    model = load_model_config(raw_config)
    validate_model_config(model)

    pre_calibration_general_setup(general)
    general_plugin_manager = initialize_plugins(
        typing.cast(
            list[typing.Callable | types.ModuleType],
            general.plugins,
        )
    )
    log_loaded_plugins("general", general_plugin_manager)
    # setup plugins
    general_plugin_manager.hook.ngen_cal_configure(config=general)

    # setup workdirs
    workdir_pool = setup_workdir_pool(general)

    # NOTE: maybe something like this?
    optimizer = setup_optimizer(general)
    # TODO: handle restart
    problem = setup_problem(model, workdir_pool)

    # TODO:

    # TODO: get n_workers?
    optimizer.solve(
        problem,
        # NOTE: decide how to handle this. does init just not apply here? e.g., optimizer.pop_size > 1
        starting_solutions=problem.starting_solutions(),
        n_workers=general.max_workers,
        mode=optimizer_mode(optimizer, general.max_workers),
        seed=general.random_seed,
    )
    # validation()


import concurrent.futures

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
        # TODO: This means exceptions in the main thread must be caught and handled in order to signal threads to exit gracefully.
        #       For this reason, it is recommended that ThreadPoolExecutor not be used for long-running tasks.
        # link: https://docs.python.org/3/library/concurrent.futures.html#concurrent.futures.ThreadPoolExecutor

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

    def log_loaded(self) -> None:
        log_loaded_plugins("model", self._plugin_manager)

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


# for now, use "strategy" as "default_param_zone"
# default_param_zone: global | independent | ...
# params:
#   model:
#     p:
#       scope: model | optimization | both
#       zone: global      # one p
#       zone: independent #   n p's
#       zone:
#         - cat-1
#         - cat-2
#     q:
#       zone:
#         - cat-1
#         - cat-3
#

# optimizer
# zone::model::p
# ex:
# global::model::p
# cat-12::model::p # independent
# explicit::model::p
#
#
# ngen

# NOTE: eventually want something like:
# default_param_zone: global | independent | ...
# dvs:
#   {name}:
#     min, max, init, zone
#     map:
#      - model: {name}
#        param: {name}
#        transform:  {fn}
