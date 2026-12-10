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
import types

import mealpy
import pandas as pd
import typing_extensions as typing
import yaml
from ngen.config import realization

from ngen.cal import _plugin_system as plugin_system
from ngen.cal import configuration

# NOTE: exception to the import rule b.c. its used so often.
from ngen.cal._logging import log

if typing.TYPE_CHECKING:
    import numpy as np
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
    log.info(loaded_plugins_as_str(plugin_manager))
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

    _id_str_delim: typing.ClassVar[str] = "::"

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


# FIXME: remove
def todo() -> typing.Never:
    raise RuntimeError("todo")


def _pool_base_or_path(workdir: pathlib.Path | WorkDirPool) -> pathlib.Path:
    if isinstance(workdir, WorkDirPool):
        return workdir.base_dir
    return workdir


def path_model_variables_log(workdir: pathlib.Path | WorkDirPool) -> pathlib.Path:
    return _pool_base_or_path(workdir) / "ngen_cal_bmi_parameter_df_state.parquet"


def path_decision_variables_log(workdir: pathlib.Path | WorkDirPool) -> pathlib.Path:
    return _pool_base_or_path(workdir) / "ngen_cal_parameter_df_state.parquet"


def path_objective_log(workdir: pathlib.Path | WorkDirPool) -> pathlib.Path:
    return _pool_base_or_path(workdir) / "objective_log.txt"


def path_best_params(workdir: pathlib.Path | WorkDirPool) -> pathlib.Path:
    return _pool_base_or_path(workdir) / "best_params.txt"


def _update_objective_log(writer: io.TextIOBase, iteration: int, score: float) -> None:
    writer.write(f"{iteration}, {score}\n")


def update_objective_log(
    workdir: pathlib.Path | WorkDirPool, iteration: int, score: float
) -> None:
    with open(path_objective_log(workdir), "a+") as fp:
        _update_objective_log(fp, iteration, score)


@dataclasses.dataclass(frozen=True, slots=True)
class BestScore:
    current_iteration: int
    best_iteration: int
    best_iteration_score: float


def _write_best_params(writer: io.TextIOBase, score: BestScore) -> None:
    writer.write(
        f"{score.current_iteration}\n"
        f"{score.best_iteration}\n"
        f"{score.best_iteration_score}\n"
    )


def write_best_params(workdir: pathlib.Path | WorkDirPool, score: BestScore) -> None:
    with open(path_best_params(workdir), "w+") as fp:
        _write_best_params(fp, score)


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


def update_decision_variables_log(path: pathlib.Path | WorkDirPool) -> pd.DataFrame:
    return pd.read_parquet(path_decision_variables_log(path))


# updated = update_parameters_log(old, new, iteration)
# updated.to_parquet(path)


def _write_parameters_log(
    path: pathlib.Path, new: pd.DataFrame, iteration: int
) -> None:
    old = pd.read_parquet(path)
    updated = update_model_variables_log(old, new, iteration)
    updated.to_parquet(path)


def write_parameters_log(pool: WorkDirPool, new: pd.DataFrame, iteration: int) -> None:
    # update_parameters_log(
    # pool.base_dir
    ...


def update_model_variables_log(
    path: pathlib.Path | WorkDirPool, new: pd.DataFrame, iteration: int
) -> pd.DataFrame:
    old = read_model_variables_log(path)
    return _update_model_variables_log(old, new, iteration)


def _update_model_variables_log(
    old: pd.DataFrame, new: pd.DataFrame, iteration: int
) -> pd.DataFrame:
    import warnings

    if new.empty:
        return old
    # TODO: add zone
    join_cols = ["model", "param"]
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
    # TODO: add support for zones
    rows = []
    for parameter in parameters:
        rows.append(
            {
                "model": parameter.model,
                "param": parameter.name,
                "value": parameter.value,
            }
        )
    return pd.DataFrame(rows)


def update_config(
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

    def initial_values(self) -> list[float]:
        return [var.init for var in self.decision_variables.values()]

    def decode_mealpy_solution(
        self,
        solution: dict[str, float | npt.NDArray[np.float64]],
    ) -> typing.Iterable[ModelVariableValue]:
        for key, var_value in solution.items():
            var_id = VariableID.from_id_str(key)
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


def apply_transforms(
    values: ParameterValues,
    params: typing.Iterable[Variable],
    zone: Zone,
) -> ParameterValues:
    out: ParameterValues = {}
    filtered_params = (p for p in params if p.zone == zone)
    set_params, unset_params = parameters(values, filtered_params)
    for name, param in set_params.items():
        # skip calibration only parameters
        if param.param.scope == mod_parameter.Scope.Cal:
            continue
        # TODO: fix this
        assert False, "TODO: expect to fail here"
        value = param.param.apply_transform(set_params)
        out[name] = value

    for name, param in unset_params.items():
        assert param.scope != mod_parameter.Scope.Cal, (
            f"invariant: cal scoped parameter. {name}"
        )
        # TODO: fix this
        assert False, "TODO: expect to fail here"
        value = param.apply_transform(set_params)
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


def ngen_log_path(workdir: pathlib.Path) -> pathlib.Path:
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

    _queue: queue.Queue[pathlib.Path] = dataclasses.field(default_factory=queue.Queue)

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
            workdir = create_workdir(self.base_dir)
            self._queue.put(workdir)
        return self

    @classmethod
    def from_restart(
        cls,
        parent: pathlib.Path = pathlib.Path("."),
        size: int = 1,
    ) -> typing.Self:
        workdir = find_or_create_restart_workdir(parent)
        self = cls(base_dir=parent)
        self._queue.put(workdir)
        for _ in range(size - 1):
            workdir = create_workdir(self.base_dir)
            self._queue.put(workdir)
        return self

    def acquire(
        self,
        timeout: float | None = None,
        clean_on_release: bool = False,
    ) -> WorkDir:
        path = self._queue.get(timeout=timeout)
        return WorkDir(self, path, clean_on_release=clean_on_release)

    def _release(self, path: pathlib.Path, clean: bool = False) -> None:
        if clean:
            for item in path.iterdir():
                if item.is_dir() and not item.is_symlink():
                    shutil.rmtree(item)
                else:
                    item.unlink()
        self._queue.put(path)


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
        cmd: list[str],
        objective_fn: typing.Callable[[pd.Series], float],
        optimizer: mealpy.Optimizer,
        minmax: typing.Literal["min", "max"] = "min",
        restart: bool = False,
        workers: int = 1,
        **kwargs,
    ) -> None:
        self._optimizer = optimizer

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
        self._obs = obs

        super().__init__(bounds=bounds, minmax=minmax, **kwargs)

    def starting_solutions(self) -> list[float]:
        return self._search_space.initial_values()

    @typing.override
    def obj_func(self, solution: np.ndarray) -> float:
        import itertools

        s1, s2 = itertools.tee(self._search_space.decode_mealpy_solution(solution))

        realization = self._realization.copy(deep=True)
        update_config(realization, s1)

        with self._workdir_pool.acquire() as workdir:
            with open(workdir.path / self._realization_path.name) as fp:
                fp.write(realization.json(by_alias=True, exclude_none=True))

            run_command(self._cmd, workdir.path)

            # TODO:
            sim = self._plugins.ngen_cal_model_output(self._eval_nexus)
            value = self._objective_fn(sim)

            # NOTE: consider putting this on its own thread
            new = create_parameters_dataframe(s2)
            write_parameters_log(self._workdir_pool)
            write_best_params
            update_objective_log

            # NOTE: need some way to get the iteration
            self._plugins.ngen_cal_model_iteration_finish

        return value


def run_command(
    cmd: list[str],
    workdir: pathlib.Path,
    log_file: pathlib.Path | None = None,
) -> None:
    """default log_file location used if log_file is not provided"""
    import subprocess

    if log_file is None:
        log_file = ngen_log_path(workdir)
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

    return calculate_objective_function


# TODO: clean up params
def setup_problem(
    model: configuration.Model,
    optimizer: mealpy.Optimizer,
    workdir: pathlib.Path,
    n_workers: int = 1,
) -> NgenProblem:
    from ngen.cal.ngen import NgenUniform

    # setup_model_plugins
    # read realization
    # find_evaluation_feature
    # get_obs
    # setup_parameters
    # update_realization

    # still lacking...
    # logging
    # setup_workdir
    # restart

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

            workdir_pool = (
                WorkDirPool.from_restart(model.workdir, n_workers)
                if model.restart
                else WorkDirPool.new(workdir, n_workers)
            )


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


def setup_optimizer(general: configuration.General) -> mealpy.Optimizer:
    from ngen.cal.strategy import Algorithm, Estimation

    match strategy := general.strategy:
        case Estimation(algorithm=Algorithm.dds):
            from ngen.cal import dds

            parameters = strategy.parameters or {}
            # TODO: extract parameter information from type signature for errors / warnings / validation
            # TODO: move all
            return dds.OriginalDDS(epoch=general.iterations, **parameters)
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
        configure_logging(general.log_level)


def main(args: collections.abc.Iterable[str] | None = None) -> None:
    parsed = parse_args(args)
    general, model = parse_config(parsed)

    validate_general_config(general)
    # setup logging as early as possible
    setup_logging(general)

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
    # NOTE: maybe something like this?
    optimizer = setup_optimizer(general)
    optimizer.solve(problem, starting_solutions=problem.starting_solutions())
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
