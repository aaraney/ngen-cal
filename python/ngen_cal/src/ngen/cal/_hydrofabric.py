from __future__ import annotations

import dataclasses
import enum
import pathlib
import typing

import geopandas as gpd
import pandas as pd

import hypy


def read_hydrofabric(hydrofabric: pathlib.Path) -> HydroFabric:
    # NOTE: breaking change, dropping support for gpkg hydrofabric
    # Read the catchment hydrofabric data
    match _hf_version(hydrofabric):
        case _HFVersion.HF_2_0:
            todo()
            return _read_legacy_gpkg_hydrofabric(hydrofabric)
        case _HFVersion.HF_2_1:
            todo()
            return _read_gpkg_hydrofabric_2_1(hydrofabric)
        case _HFVersion.HF_2_2:
            todo()
            return _read_gpkg_hydrofabric_2_2(hydrofabric)
        case _HFVersion.HF_4_0:
            return _read_gpkg_hydrofabric_4_0(hydrofabric)
        case _:
            raise RuntimeError("unreachable")


# TODO: dropme
def todo() -> typing.NoReturn:
    raise RuntimeError("todo")


@dataclasses.dataclass
class HydroFabric:
    nexuses: gpd.GeoDataFrame
    divides: gpd.GeoDataFrame
    flowpaths: gpd.GeoDataFrame
    crosswalk: pd.Series


class _HFVersion(enum.Enum):
    HF_2_0 = enum.auto()
    HF_2_1 = enum.auto()
    HF_2_2 = enum.auto()
    HF_4_0 = enum.auto()


def _hf_version(hydrofabric: pathlib.Path) -> _HFVersion:
    """Detect HF version using table schema. Raise KeyError if unsuccessful."""
    import sqlite3

    connection = sqlite3.connect(hydrofabric)
    query = "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'flow%';"
    try:
        cursor = connection.execute(query)
        values = cursor.fetchall()
        values = set(map(lambda v: v[0], values))
    finally:
        connection.close()
    assert len(values) >= 2, "expect at least two table names that start with 'flow'"
    # hydrofabric <= 2.1 use 'flowpaths' AND 'flowpath_attributes'
    # hydrofabric >= 2.1; < 2.2 use 'flowlines' AND 'flowpath-attributes'
    # hydrofabric >= 2.2 use 'flowpaths' AND 'flowpath-attributes'
    # hydrofabric >= 4 has 'flowpaths' AND 'flowlines'
    if {"flowlines", "flowpaths"}.issubset(values):
        return _HFVersion.HF_4_0
    elif {"flowpaths", "flowpath_attributes"} == values:
        return _HFVersion.HF_2_0
    elif {"flowlines", "flowpath-attributes"} == values:
        return _HFVersion.HF_2_1
    elif {"flowpaths", "flowpath-attributes"} == values:
        return _HFVersion.HF_2_2
    else:
        raise KeyError(f"could not determine HF version. debug information: {values!s}")


def _read_gpkg_hydrofabric_4_0(hydrofabric: pathlib.Path) -> HydroFabric:
    def replace_fp_with_wb(s: pd.Series) -> pd.Series:
        """ngen.cal uses wb- as the flowpath prefix internally"""
        # ignore if this is non-string. e.g. nexus table nexus_toid is null
        if not pd.api.types.is_string_dtype(s):
            return s
        return s.str.replace("fp-", "wb-", 1)

    # Read geopackage hydrofabric
    divides: gpd.GeoDataFrame = gpd.read_file(hydrofabric, layer="divides")
    divides["flowpath_id"] = replace_fp_with_wb(divides["flowpath_id"])
    divides.rename(columns={"flowpath_toid": "toid", "flowpath_id": "id"}, inplace=True)
    divides.set_index("divide_id", inplace=True)

    nexuses: gpd.GeoDataFrame = gpd.read_file(hydrofabric, layer="nexus")
    # hydrofabric >= 4.0 use 'nexus_id'
    nexuses["nexus_toid"] = replace_fp_with_wb(nexuses["nexus_toid"])
    nexuses.rename(columns={"nexus_id": "id", "nexus_toid": "toid"}, inplace=True)
    nexuses.set_index("id", inplace=True)

    flowpaths: gpd.GeoDataFrame = gpd.read_file(hydrofabric, layer="flowpaths")
    flowpaths["flowpath_id"] = replace_fp_with_wb(flowpaths["flowpath_id"])
    flowpaths.rename(
        columns={"flowpath_id": "id", "flowpath_toid": "toid"}, inplace=True
    )
    flowpaths.set_index("id", inplace=True)

    attributes = gpd.read_file(hydrofabric, layer="flowpath-attributes")
    attributes["flowpath_id"] = replace_fp_with_wb(attributes["flowpath_id"])
    # hydrofabric >= 4.0 use 'flowpath_id'
    attributes.set_index("flowpath_id", inplace=True)
    # like:
    # lid-WCLN3,nwis-01152500,lid-WCLN3
    # want: 01152500

    hl_reference: pd.Series = attributes["hl_reference"]
    has_gage = hl_reference.str.contains("nwis-")
    split = hl_reference[has_gage].str.split(",")
    only_gages = split.apply(
        lambda r: [x[len("nwis-") :] for x in set(r) if x.startswith("nwis-")]
    )

    crosswalk: pd.Series = only_gages.explode()
    return HydroFabric(
        nexuses=nexuses,
        divides=divides,
        flowpaths=flowpaths,
        crosswalk=crosswalk,
    )


def _read_gpkg_hydrofabric_2_2(self) -> None:
    # Read geopackage hydrofabric
    self._catchment_hydro_fabric = gpd.read_file(self.hydrofabric, layer="divides")
    self._catchment_hydro_fabric.set_index("divide_id", inplace=True)

    self._nexus_hydro_fabric = gpd.read_file(self.hydrofabric, layer="nexus")
    self._nexus_hydro_fabric.set_index("id", inplace=True)

    # hydrofabric >= 2.2 use 'flowpaths'
    self._flowpath_hydro_fabric = gpd.read_file(self.hydrofabric, layer="flowpaths")
    self._flowpath_hydro_fabric.set_index("id", inplace=True)

    # hydrofabric > 2.1 use 'flowpath-attributes'
    attributes = gpd.read_file(self.hydrofabric, layer="flowpath-attributes")
    attributes.set_index("id", inplace=True)

    # hydrofabric >= 2.2 uses 'gage' instead of 'rl_gages'
    self._x_walk = attributes.loc[attributes["gage"].notna(), "gage"]


def _read_gpkg_hydrofabric_2_1(self) -> None:
    # Read geopackage hydrofabric
    self._catchment_hydro_fabric = gpd.read_file(self.hydrofabric, layer="divides")
    self._catchment_hydro_fabric.set_index("divide_id", inplace=True)

    self._nexus_hydro_fabric = gpd.read_file(self.hydrofabric, layer="nexus")
    self._nexus_hydro_fabric.set_index("id", inplace=True)

    # hydrofabric > 2.1 use 'flowlines'
    self._flowpath_hydro_fabric = gpd.read_file(self.hydrofabric, layer="flowlines")
    self._flowpath_hydro_fabric.set_index("id", inplace=True)

    # hydrofabric > 2.1 use 'flowpath-attributes'
    attributes = gpd.read_file(self.hydrofabric, layer="flowpath-attributes")
    attributes.set_index("id", inplace=True)

    self._x_walk = pd.Series(attributes[~attributes["rl_gages"].isna()]["rl_gages"])


def _read_legacy_gpkg_hydrofabric(self) -> None:
    # Read geopackage hydrofabric
    self._catchment_hydro_fabric = gpd.read_file(self.hydrofabric, layer="divides")
    self._catchment_hydro_fabric.set_index("divide_id", inplace=True)

    self._nexus_hydro_fabric = gpd.read_file(self.hydrofabric, layer="nexus")
    self._nexus_hydro_fabric.set_index("id", inplace=True)

    # hydrofabric <= 2.1 use 'flowpaths'
    self._flowpath_hydro_fabric = gpd.read_file(self.hydrofabric, layer="flowpaths")
    self._flowpath_hydro_fabric.set_index("id", inplace=True)

    # hydrofabric <= 2.1 use 'flowpath_attributes'
    attributes = gpd.read_file(self.hydrofabric, layer="flowpath_attributes")
    attributes.set_index("id", inplace=True)

    self._x_walk = pd.Series(attributes[~attributes["rl_gages"].isna()]["rl_gages"])


def _read_legacy_geojson_hydrofabric(self) -> None:
    # Legacy geojson support
    assert self.catchments is not None, "missing geojson catchments file"
    assert self.nexus is not None, "missing geojson nexus file"
    assert self.crosswalk is not None, "missing crosswalk file"
    self._catchment_hydro_fabric = gpd.read_file(self.catchments)
    self._catchment_hydro_fabric = self._catchment_hydro_fabric.rename(
        columns=str.lower
    )
    self._catchment_hydro_fabric.set_index("id", inplace=True)
    self._nexus_hydro_fabric = gpd.read_file(self.nexus)
    self._nexus_hydro_fabric = self._nexus_hydro_fabric.rename(columns=str.lower)
    self._nexus_hydro_fabric.set_index("id", inplace=True)

    self._x_walk = pd.Series(dtype=object)
    with open(self.crosswalk) as fp:
        data = json.load(fp)
        for id, values in data.items():
            gage = values.get("Gage_no")
            if gage:
                if not isinstance(gage, str):
                    gage = gage[0]
                if gage != "":
                    self._x_walk[id] = gage


def build_gauged_hyfeatures_nexuses(hf: HydroFabric) -> list[hypy.Nexus]:
    """
    Build HY Features Nexus objects for USGS gauged locations.

    Nexus objects realize the connection between a `nexus`, an associated USGS
    gage (see hypy.nwis_location.NWISLocation), and contributing catchment
    `divides`.

    divides:
        index:
            type: str
                divide ids (e.g. 'cat-1')
        cols:
            toid: str
                nexus ids (e.g. 'nex-1')
            id: str
                flowpath ids (e.g. 'wb-1')
    nexuses:
        index:
            type: str
                nexus ids (e.g. 'nex-1')
        cols:
            geometry: shapely.geometry.Point
    crosswalk:
        index:
            type: str
                flowpath ids (e.g. 'wb-1')
        value:
            type: str
                USGS gage id
    """
    eval_nexus: list[hypy.Nexus] = []
    for wb_id, gage_id in hf.crosswalk.items():
        assert isinstance(wb_id, str), (
            f"id expected to be str subtype. is type: {type(wb_id)}"
        )
        # NOTE: assume 1 wb to 1 cat AND wb-x is in cat-x
        nexus_id = hf.divides.loc[wb_id.replace("wb", "cat"), "toid"]
        contributing_catchments = hf.divides.index[hf.divides["toid"] == nexus_id]
        nexus_geometry = hf.nexuses.at[nexus_id, "geometry"]
        location = hypy.NWISLocation(gage_id, nexus_id, nexus_geometry)
        nexus = hypy.Nexus(
            nexus_id,
            location,
            (),
            [hypy.Catchment(id, {}) for id in contributing_catchments],
        )
        eval_nexus.append(nexus)
    return eval_nexus


def find_eval_candidates(
    eval_feature: str, nexuses: list[hypy.Nexus]
) -> list[hypy.Nexus]:
    """
    eval_feature can be: `nex-`, gage id, `wb-`, or `cat-`

    If `wb-` or `cat-` only `eval_feature` included as contributing catchment.
    Consequently, if there are more than 1 contributing catchments,
    their contributions will not be included when comparing against
    observations.
    """
    candidates: list[hypy.Nexus] = []

    if eval_feature.startswith("wb-"):
        eval_feature = eval_feature.replace("wb-", "cat-")

    for n in nexuses:
        if eval_feature.startswith("nex-") and eval_feature == n.id:
            candidates.append(n)
        elif eval_feature.startswith("cat-"):
            # NOTE: only want to compare at this `wb` / `cat`, NOT all
            # `cat`s that contribute to entire nexus.
            for catchment in n.contributing_catchments:
                if eval_feature == catchment.id:
                    candidates.append(n)
                    # assume uniqueness
                    break
        else:
            assert isinstance(n._hydro_location, hypy.NWISLocation)
            if eval_feature == n._hydro_location.station_id:
                candidates.append(n)

    return candidates
