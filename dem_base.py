"""Shared provider contract; no raster, network or Blender dependencies."""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from .terrain import SourceInfo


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
