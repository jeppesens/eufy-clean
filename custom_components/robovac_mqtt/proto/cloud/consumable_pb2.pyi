from google.protobuf.internal import containers as _containers
from google.protobuf.internal import enum_type_wrapper as _enum_type_wrapper
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from typing import ClassVar as _ClassVar, Iterable as _Iterable, Mapping as _Mapping, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class ConsumableRequest(_message.Message):
    __slots__ = ["reset_types"]
    class Type(int, metaclass=_enum_type_wrapper.EnumTypeWrapper):
        __slots__ = []
    DIRTY_WATERFILTER: ConsumableRequest.Type
    DIRTY_WATERTANK: ConsumableRequest.Type
    DUSTBAG: ConsumableRequest.Type
    FILTER_MESH: ConsumableRequest.Type
    MOP: ConsumableRequest.Type
    RESET_TYPES_FIELD_NUMBER: _ClassVar[int]
    ROLLING_BRUSH: ConsumableRequest.Type
    SCRAPE: ConsumableRequest.Type
    SENSOR: ConsumableRequest.Type
    SIDE_BRUSH: ConsumableRequest.Type
    reset_types: _containers.RepeatedScalarFieldContainer[ConsumableRequest.Type]
    def __init__(self, reset_types: _Optional[_Iterable[_Union[ConsumableRequest.Type, str]]] = ...) -> None: ...

class ConsumableResponse(_message.Message):
    __slots__ = ["runtime"]
    RUNTIME_FIELD_NUMBER: _ClassVar[int]
    runtime: ConsumableRuntime
    def __init__(self, runtime: _Optional[_Union[ConsumableRuntime, _Mapping]] = ...) -> None: ...

class ConsumableRuntime(_message.Message):
    __slots__ = ["cleaner", "dirty_waterfilter", "dirty_watertank", "dustbag", "filter_mesh", "fragrance", "last_time", "maintenance", "mop", "rolling_brush", "scrape", "sensor", "sewage_tank_filter", "side_brush"]
    class Duration(_message.Message):
        __slots__ = ["duration", "duration_min"]
        DURATION_FIELD_NUMBER: _ClassVar[int]
        DURATION_MIN_FIELD_NUMBER: _ClassVar[int]
        duration: int
        duration_min: int
        def __init__(self, duration: _Optional[int] = ..., duration_min: _Optional[int] = ...) -> None: ...
    class Maintenance(_message.Message):
        __slots__ = ["dirty_water_reservoir", "filter_mesh", "filter_tray", "rolling_brush", "sensor", "side_brush", "swivel_wheel"]
        DIRTY_WATER_RESERVOIR_FIELD_NUMBER: _ClassVar[int]
        FILTER_MESH_FIELD_NUMBER: _ClassVar[int]
        FILTER_TRAY_FIELD_NUMBER: _ClassVar[int]
        ROLLING_BRUSH_FIELD_NUMBER: _ClassVar[int]
        SENSOR_FIELD_NUMBER: _ClassVar[int]
        SIDE_BRUSH_FIELD_NUMBER: _ClassVar[int]
        SWIVEL_WHEEL_FIELD_NUMBER: _ClassVar[int]
        dirty_water_reservoir: ConsumableRuntime.Duration
        filter_mesh: ConsumableRuntime.Duration
        filter_tray: ConsumableRuntime.Duration
        rolling_brush: ConsumableRuntime.Duration
        sensor: ConsumableRuntime.Duration
        side_brush: ConsumableRuntime.Duration
        swivel_wheel: ConsumableRuntime.Duration
        def __init__(self, filter_mesh: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., side_brush: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., rolling_brush: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., sensor: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., swivel_wheel: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., filter_tray: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., dirty_water_reservoir: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ...) -> None: ...
    CLEANER_FIELD_NUMBER: _ClassVar[int]
    DIRTY_WATERFILTER_FIELD_NUMBER: _ClassVar[int]
    DIRTY_WATERTANK_FIELD_NUMBER: _ClassVar[int]
    DUSTBAG_FIELD_NUMBER: _ClassVar[int]
    FILTER_MESH_FIELD_NUMBER: _ClassVar[int]
    FRAGRANCE_FIELD_NUMBER: _ClassVar[int]
    LAST_TIME_FIELD_NUMBER: _ClassVar[int]
    MAINTENANCE_FIELD_NUMBER: _ClassVar[int]
    MOP_FIELD_NUMBER: _ClassVar[int]
    ROLLING_BRUSH_FIELD_NUMBER: _ClassVar[int]
    SCRAPE_FIELD_NUMBER: _ClassVar[int]
    SENSOR_FIELD_NUMBER: _ClassVar[int]
    SEWAGE_TANK_FILTER_FIELD_NUMBER: _ClassVar[int]
    SIDE_BRUSH_FIELD_NUMBER: _ClassVar[int]
    cleaner: ConsumableRuntime.Duration
    dirty_waterfilter: ConsumableRuntime.Duration
    dirty_watertank: ConsumableRuntime.Duration
    dustbag: ConsumableRuntime.Duration
    filter_mesh: ConsumableRuntime.Duration
    fragrance: ConsumableRuntime.Duration
    last_time: int
    maintenance: ConsumableRuntime.Maintenance
    mop: ConsumableRuntime.Duration
    rolling_brush: ConsumableRuntime.Duration
    scrape: ConsumableRuntime.Duration
    sensor: ConsumableRuntime.Duration
    sewage_tank_filter: ConsumableRuntime.Duration
    side_brush: ConsumableRuntime.Duration
    def __init__(self, side_brush: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., rolling_brush: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., filter_mesh: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., scrape: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., sensor: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., mop: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., dustbag: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., dirty_watertank: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., dirty_waterfilter: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., sewage_tank_filter: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., last_time: _Optional[int] = ..., cleaner: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., fragrance: _Optional[_Union[ConsumableRuntime.Duration, _Mapping]] = ..., maintenance: _Optional[_Union[ConsumableRuntime.Maintenance, _Mapping]] = ...) -> None: ...
