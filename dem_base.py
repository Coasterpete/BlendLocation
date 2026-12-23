"""Shared provider contract; no raster, network or Blender dependencies."""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from .terrain import SourceInfo, iter_terrain_chunks


@dataclass(frozen=True)
class DEMPlan:
    support_samples: int
    source: SourceInfo
    zoom: int | None = None
    extent: tuple | None = None
    tile_count: int = 0
    notices: tuple = ()


class DEMProvider(ABC):
    id = ""

    @classmethod
    def from_options(cls, options):
        return cls()

    @abstractmethod
    def plan(self, area):
        """Allocation/network-free estimate; headers may refine it in fetch."""

    @abstractmethod
    def fetch(self, area, progress=lambda done, total: None, stop=None):
        """Return meter elevations, WGS84 axes and source provenance.

        Reject missing/NoData coverage, report actual CRS/units, honor budgets
        and cancellation; never substitute another source or fabricated heights.
        """

    def stream_workspace(self, plan):
        """Estimated peak provider bytes, before opening any source data."""
        return self.plan(plan.area).support_samples * 96

    def iter_windows(self, plan, progress=lambda done, total: None, stop=None, *, metrics=None):
        """Yield (chunk, elevation grid) in plan order, including plan.halo(chunk).

        Source selection and interpolation must be invariant across windows.
        The default adapter is appropriate for bounded whole-source fixtures.
        """
        plan.enforce_streaming(self.stream_workspace(plan))
        grid = self.fetch(plan.area, stop=stop)
        yield from iter_terrain_chunks(grid, plan, progress, stop, halo=True)
