"""
Models used for interfaces and similar things.
"""
import copy
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Any, Optional

# Internal imports.
from models.serialization import to_json

_UNCHANGEABLE = frozenset({str, int, float, bool, type(None), bytes, datetime})
"""The types whose values can be shared between copies. Compared exactly: a class derived from one may be changeable."""


@dataclass
class Data:
    """
    This is the data object transferred between all modules.
    """
    measurement: str = field(
        metadata=dict(description="The measurement name.",
                      required=True))
    fields: dict[str, Any] = field(
        metadata=dict(description="The fields.",
                      required=False),
        default_factory=dict)
    time: datetime = field(
        metadata=dict(description="The timestamp.",
                      required=False),
        default_factory=lambda: datetime.now(timezone.utc))
    tags: dict[str, Any] = field(
        metadata=dict(description="The tags.",
                      required=False),
        default_factory=dict)

    def to_json(self, **kwargs) -> str:
        """
        The data object as JSON, as `models.to_json` writes it: an image as base64 JPEG, bytes as base64, numpy numbers
        as numbers, times in ISO 8601. What a module set on the object besides its keys is left out.

        :param kwargs: The arguments of json.dumps, e.g. `indent`.
        :returns: The JSON.
        :raises TypeError: If an image can not be encoded.
        """
        return to_json({"measurement": self.measurement, "fields": self.fields, "time": self.time, "tags": self.tags},
                       **kwargs)

    def __deepcopy__(self, memo: dict) -> "Data":
        """
        What copy.deepcopy(data) returns, which is called for every link an object passes. The same copy as python makes
        by itself, but numbers, texts and the like are taken over without copying them one by one.

        :param memo: What was copied already, by the id of the original.
        :returns: The copy, including what a module set on the object besides its keys.
        """
        copied = self.__class__.__new__(self.__class__)
        memo[id(self)] = copied
        for name, value in self.__dict__.items():
            if type(value) in _UNCHANGEABLE:
                copied.__dict__[name] = value
            elif type(value) is dict and id(value) not in memo:
                values = copied.__dict__[name] = memo[id(value)] = {}
                for key, item in value.items():
                    values[key] = item if type(item) in _UNCHANGEABLE else copy.deepcopy(item, memo)
            else:
                copied.__dict__[name] = copy.deepcopy(value, memo)
        return copied


@dataclass
class Log:
    """
    This is the data object for a simplified log message.
    """
    level: str = field(
        metadata=dict(description="The level of the log (INFO, WARNING, ERROR, CRITICAL).",
                      required=True))
    message: str = field(
        metadata=dict(description="The log message.",
                      required=True))
    module: str = field(
        metadata=dict(description="The module name.",
                      required=True))
    name: str = field(
        metadata=dict(description="The file name.",
                      required=True))
    time: str = field(
        metadata=dict(description="The timestamp.",
                      required=True))


@dataclass
class InstalledPackage:
    """
    This is the data object for an installed Python distribution in this environment.

    The license fields are what the distribution's metadata says, as installed. The hub reads them before it asks
    the package index, and a hub that must not reach the internet has nothing else to go by.
    """
    name: str = field(
        metadata=dict(description="The name of the package.",
                      required=True))
    version: str = field(
        metadata=dict(description="The version of the package.",
                      required=True))
    license_expression: Optional[str] = field(
        metadata=dict(description="The license as the package declares it in SPDX, its License-Expression "
                                  "(core metadata 2.4, PEP 639).",
                      required=False),
        default=None)
    license: Optional[str] = field(
        metadata=dict(description="The beginning of the package's License field: a name, an expression or, "
                                  "for some packages, the whole license text.",
                      required=False),
        default=None)
    license_classifiers: list[str] = field(
        metadata=dict(description="The package's 'License ::' trove classifiers.",
                      required=False),
        default_factory=list)


@dataclass
class MothershipData:
    """
    This is the data object used for storing mothership data of the reporting apps.
    """
    app_id: str = field(
        metadata=dict(description="The id of the reporting app.",
                      required=True))
    status: str = field(
        metadata=dict(description="The status of the reporting app. Can be: unknown, running, or inactive.",
                      required=True))
    description: str = field(
        metadata=dict(description="The control module aka app_description of the reporting app.",
                      required=True))
    version: str = field(
        metadata=dict(description="The current version of the reporting app.",
                      required=True))
    configuration: list[Any] = field(
        metadata=dict(description="The configuration of the reporting app.",
                      required=False),
        default_factory=list)
    allowed_commands: list[str] | None = field(
        metadata=dict(description="The allowed commands accepted by the reporting app.",
                      required=False),
        default=None)
    latest_logs: list[Log] = field(
        metadata=dict(description="The latest logs of the reporting app.",
                      required=False),
        default_factory=list)
    installed_packages: list[InstalledPackage] = field(
        metadata=dict(description="The distributions installed in the reporting app's Python environment.",
                      required=False),
        default_factory=list)
    created_at: datetime = field(
        metadata=dict(description="The datetime of the creation.",
                      required=False),
        default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(
        metadata=dict(description="The datetime of the last update.",
                      required=False),
        default_factory=lambda: datetime.now(timezone.utc))
    hostname: str | None = field(
        metadata=dict(description="The hostname.",
                      required=False),
        default=None)
    os: str | None = field(
        metadata=dict(description="The operating system.",
                      required=False),
        default=None)
    cpu_count: int | None = field(
        metadata=dict(description="The CPU count.",
                      required=False),
        default=None)
    cpu_architecture: str | None = field(
        metadata=dict(description="The CPU architecture.",
                      required=False),
        default=None)
    python_version: str | None = field(
        metadata=dict(description="The Python version.",
                      required=False),
        default=None)
    disk_total_gb: float | None = field(
        metadata=dict(description="The total disk space in GB.",
                      required=False),
        default=None)
    disk_used_gb: float | None = field(
        metadata=dict(description="The used disk space in GB.",
                      required=False),
        default=None)
    disk_free_gb: float | None = field(
        metadata=dict(description="The free disk space in GB.",
                      required=False),
        default=None)
    processed_per_min_min: float | None = field(
        metadata=dict(description="The minimum data objects processed per minute across all modules.",
                      required=False),
        default=None)
    processed_per_min_max: float | None = field(
        metadata=dict(description="The maximum data objects processed per minute across all modules.",
                      required=False),
        default=None)
    processed_per_min_avg: float | None = field(
        metadata=dict(description="The average data objects processed per minute across all modules.",
                      required=False),
        default=None)
    module_count: int | None = field(
        metadata=dict(description="The number of modules the performance KPI was computed over.",
                      required=False),
        default=None)
    # The middle levels of the ISA-95 physical model hierarchy the reporting app sits in.
    # The enterprise is not among them - a mothership knows who reported to it - and the
    # control module is 'description' above. See utils.hierarchy.
    site: str | None = field(
        metadata=dict(description="The ISA-95 site of the reporting app, e.g. the plant or location.",
                      required=False),
        default=None)
    area: str | None = field(
        metadata=dict(description="The ISA-95 area of the reporting app, within the site.",
                      required=False),
        default=None)
    work_center: str | None = field(
        metadata=dict(description="The ISA-95 work center of the reporting app, e.g. a production line.",
                      required=False),
        default=None)
    work_unit: str | None = field(
        metadata=dict(description="The ISA-95 work unit of the reporting app, e.g. the machine.",
                      required=False),
        default=None)
    equipment_module: str | None = field(
        metadata=dict(description="The ISA-95 equipment module of the reporting app, "
                                  "e.g. a functional unit of the machine.",
                      required=False),
        default=None)
