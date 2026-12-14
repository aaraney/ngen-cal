from __future__ import annotations

import typing_extensions as typing

import numpy as np
import mealpy


# TODO: review
class OriginalDDS(mealpy.Optimizer):
    """
    Dynamically Dimensioned Search (Tolson & Shoemaker, 2007)
    https://doi.org/10.1029/2005WR004723

    Single-solution greedy search. One epoch == one objective evaluation.

    epoch  : number of DDS iterations (the budget "m" the search is scaled to)
    r      : perturbation size as a fraction of each variable's range (paper default 0.2)
    n_init : uniform random samples used to pick the start point when no starting
             solution is supplied; None -> max(5, round(0.005 * epoch))
    """

    def __init__(
        self, epoch: int = 1000, r: float = 0.2, n_init: int | None = None, **kwargs
    ) -> None:
        super().__init__(**kwargs)
        self.epoch = self.validator.check_int("epoch", epoch, [2, 1_000_000])
        if not 0.0 < r <= 1.0:
            raise ValueError("r must be in (0, 1].")
        self.r = float(r)
        self.n_init = n_init
        self.pop_size = 1  # DDS tracks one solution; a pop_size kwarg is ignored
        self.set_parameters(["epoch", "r", "n_init"])
        self.sort_flag = False
        self.is_parallelizable = False  # strictly sequential

    def initialize_variables(self) -> None:
        # Called by solve() once self.problem exists
        self.sigma = self.r * (self.problem.ub - self.problem.lb)
        self._n_init = (
            self.n_init
            if self.n_init is not None
            else max(5, round(0.005 * self.epoch))
        )

    def initialization(self) -> None:
        # self.pop is already set if the caller passed starting_solutions=[x0]
        if self.pop is None:
            samples = self.generate_population(self._n_init)
            pick = min if self.problem.minmax == "min" else max
            self.pop = [pick(samples, key=lambda a: a.target.fitness)]

    def amend_solution(self, solution: np.ndarray) -> np.ndarray:
        # DDS bound handling: reflect at the violated bound; if the reflection
        # overshoots the opposite bound, snap to the violated bound.
        lb, ub = self.problem.lb, self.problem.ub
        below, above = solution < lb, solution > ub
        x = np.where(below, 2.0 * lb - solution, solution)
        x = np.where(above, 2.0 * ub - solution, x)
        x = np.where(below & (x > ub), lb, x)
        x = np.where(above & (x < lb), ub, x)
        return x

    def _not_worse(self, new, current) -> bool:
        # DDS accepts ties; mealpy's compare_target is strict
        if self.problem.minmax == "min":
            return new.fitness <= current.fitness
        return new.fitness >= current.fitness

    @typing.override
    def evolve(self, epoch: int) -> None:
        best = self.pop[0]

        # Choose the dimensions to perturb; probability decays from 1 to 0
        p = 1.0 - np.log(epoch) / np.log(self.epoch)
        # FIXME: use binomial instead
        mask = self.generator.random(self.problem.n_dims) < p
        if not mask.any():
            mask[self.generator.integers(self.problem.n_dims)] = True

        # Perturb the current best in the selected dimensions
        x_new = best.solution.copy()
        # FIXME: how did this become a python list?
        # x_new = np.array(x_new)
        x_new[mask] += self.sigma[mask] * self.generator.standard_normal(
            int(mask.sum())
        )
        x_new = self.correct_solution(
            x_new
        )  # amend_solution() + problem-level correction

        # Evaluate and greedily accept
        agent = self.generate_empty_agent(x_new)
        agent.target = self.get_target(x_new)
        if self._not_worse(agent.target, best.target):
            self.pop[0] = agent

    def track_optimize_process(self) -> None:
        # A population of one has zero diversity, so the base class divides by zero
        with np.errstate(divide="ignore", invalid="ignore"):
            super().track_optimize_process()
