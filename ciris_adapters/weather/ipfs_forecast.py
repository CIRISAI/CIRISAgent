"""The forecast of the European weather centre, read from IPFS: no service of anybody's, only blocks named by their hash.

dClimate puts each run of ECMWF's forecast on IPFS (CC BY 4.0), as arrays cut into small pieces. What is read here for one
place is one piece of each array. Whoever hands out a block can't change it: its name is the hash of what is in it, and
that is checked. So any gateway will do, or a node of one's own (``ipfs`` in open_services.json).

The one thing that has to be asked for is the name of the newest run, which dClimate's list says.

It needs ``numpy`` and ``numcodecs`` for unpacking, which are not part of CIRIS. Without them this source is left out.
"""

import base64
import json
import logging
import math
from datetime import datetime, timedelta, timezone
from importlib.util import find_spec
from typing import Any, Dict, List, Tuple

from ciris_engine.logic.utils.open_services import NotAnswered, ask, credit_of
from ciris_engine.logic.utils.places import Place

from .sources import Forecast, Span

logger = logging.getLogger(__name__)

_RAW = "application/vnd.ipld.raw"
_BLAKE3, _SHA2_256 = 0x1E, 0x12
_DAG_PB = 0x70
_VARIABLES = {
    "temperature": "temperature_forecast",
    "rain": "precipitation_forecast",
    "east": "wind_u_forecast",
    "north": "wind_v_forecast",
}


def is_ready() -> bool:
    """Whether what it takes to unpack the arrays is installed."""
    return find_spec("numpy") is not None and find_spec("numcodecs") is not None


class _Link:
    """A name of a block, as DAG-CBOR holds it."""

    def __init__(self, cid: bytes) -> None:
        self.cid = cid


def _cbor_list(data: bytes, at: int, count: int) -> Tuple[List[Any], int]:
    items: List[Any] = []
    for _ in range(count):
        item, at = _cbor(data, at)
        items.append(item)
    return items, at


def _cbor_table(data: bytes, at: int, count: int) -> Tuple[Dict[str, Any], int]:
    table: Dict[str, Any] = {}
    for _ in range(count):
        key, at = _cbor(data, at)
        table[key], at = _cbor(data, at)
    return table, at


def _cbor(data: bytes, at: int = 0) -> Tuple[Any, int]:
    """DAG-CBOR, the little of CBOR that IPFS uses."""
    first = data[at]
    kind, value, at = first >> 5, first & 31, at + 1
    if 24 <= value <= 27 and kind != 7:
        size = 1 << (value - 24)
        value, at = int.from_bytes(data[at : at + size], "big"), at + size
    if kind == 0:
        return value, at
    if kind == 1:
        return -1 - value, at
    if kind in (2, 3):
        piece = data[at : at + value]
        return (piece if kind == 2 else piece.decode("utf-8")), at + value
    if kind == 4:
        return _cbor_list(data, at, value)
    if kind == 5:
        return _cbor_table(data, at, value)
    if kind == 6 and value == 42:
        name, at = _cbor(data, at)
        return _Link(name[1:]), at
    if kind == 7 and value in (20, 21, 22):
        return {20: False, 21: True, 22: None}[value], at
    raise ValueError("not DAG-CBOR")


def _name(cid: bytes) -> str:
    return "b" + base64.b32encode(cid).decode("ascii").lower().rstrip("=")


def _bytes_of(name: str) -> bytes:
    if not name.startswith("b"):
        raise ValueError("a name of an older kind")
    text = name[1:].upper()
    return base64.b32decode(text + "=" * (-len(text) % 8))


def _is_what_it_says(cid: bytes, block: bytes) -> bool:
    """Whether the block is the one of that name."""
    # CIDv1: version, what is in it, which hash, how long, the hash. All of them below 128 here, so a byte each.
    _version, _codec, function, length = cid[:4]
    wanted = cid[4 : 4 + length]
    if function == _BLAKE3:
        from .blake3 import blake3

        return blake3(block)[:length] == wanted
    if function == _SHA2_256:
        import hashlib

        return hashlib.sha256(block).digest()[:length] == wanted
    return False


async def _block(cid: bytes) -> bytes:
    answer = await ask("ipfs", f"/ipfs/{_name(cid)}", {"format": "raw"}, accept=_RAW, timeout=30)
    if not _is_what_it_says(cid, answer.body):
        raise NotAnswered("ipfs", "handed out a block that is not the one asked for")
    return answer.body


def _fields(node: bytes) -> List[Tuple[int, bytes]]:
    """A protobuf's fields that hold bytes, with their numbers."""
    found = []
    at = 0

    def number() -> int:
        nonlocal at
        value = shift = 0
        while True:
            byte = node[at]
            value, shift, at = value | (byte & 127) << shift, shift + 7, at + 1
            if byte < 128:
                return value

    while at < len(node):
        tag = number()
        size = number()  # the value itself, where the field holds a number
        if tag & 7 == 2:
            found.append((tag >> 3, node[at : at + size]))
            at += size
    return found


def _links_of_file(node: bytes) -> List[bytes]:
    """The names of the blocks a bigger file was cut into (DAG-PB: each link is a field 2, its name the field 1 in it)."""
    return [name for field, link in _fields(node) if field == 2 for inner, name in _fields(link) if inner == 1]


async def _file(cid: bytes, depth: int = 0) -> bytes:
    """What is stored under a name: one block, or the blocks it was cut into, in their order."""
    block = await _block(cid)
    if cid[1] != _DAG_PB:
        return block
    names = _links_of_file(block)
    if depth > 3 or not 0 < len(names) <= 64:
        raise ValueError("a file cut in a way that is not read here")
    return b"".join([await _file(name, depth + 1) for name in names])


async def _catalogue(name: str) -> Dict[str, Any]:
    said = json.loads(await _block(_bytes_of(name)))
    if not isinstance(said, dict):
        raise ValueError("no catalogue")
    return said


def _child(catalogue: Dict[str, Any], part: str) -> str:
    for link in catalogue["links"]:
        if part in json.dumps(link) and str(link.get("href", "")).startswith("ipfs://"):
            return str(link["href"]).removeprefix("ipfs://")
    raise NotAnswered("ipfs", f"has no {part} in its list")


async def _newest_runs() -> Dict[str, str]:
    """The name of the newest run of each variable, from dClimate's list."""
    root = (await ask("ipfs", "/stac")).json_object()
    centre = await _catalogue(_child(await _catalogue(str(root["cid"])), '"ecmwf"'))
    model = await _catalogue(_child(centre, "(IFS)"))
    runs = {}
    for ours, theirs in _VARIABLES.items():
        item = await _catalogue(_child(model, f"ecmwf_ifs-{theirs}-default"))
        runs[ours] = str(item["properties"]["dclimate:latest_dataset_cid"])
    return runs


async def from_ipfs(place: Place) -> Forecast:
    if not is_ready():
        raise NotAnswered("ipfs", "needs numpy and numcodecs")
    runs = await _newest_runs()
    series: Dict[str, List[float]] = {}
    made = datetime.now(timezone.utc)
    steps: List[int] = []
    for ours, name in runs.items():
        made, steps, series[ours] = await _at_place(_bytes_of(name), place)
    now = datetime.now(timezone.utc)
    spans = []
    for i, step in enumerate(steps[:-1]):
        at = made + timedelta(hours=step)
        hours = steps[i + 1] - step
        if at + timedelta(hours=hours) <= now or not 0 < hours <= 24:
            continue
        # Rain is told as the sum since the run began, in metres; wind as its two parts.
        fallen = max(0.0, (series["rain"][i + 1] - series["rain"][i]) * 1000)
        east, north = series["east"][i], series["north"][i]
        spans.append(
            Span(
                at=at,
                hours=hours,
                temperature=series["temperature"][i] - 273.15,
                wind=math.hypot(east, north),
                wind_from=(math.degrees(math.atan2(-east, -north))) % 360,
                rain=round(fallen, 1),
                sky=_sky(fallen, series["temperature"][i] - 273.15),
            )
        )
    return Forecast(spans=spans, source="ECMWF, over IPFS", credit=credit_of("ipfs"), made_at=made)


def _sky(rain: float, celsius: float) -> str:
    """What comes down; whether it is cloudy these arrays don't say."""
    if rain < 0.2:
        return "dry"
    how = ""
    if rain < 2:
        how = "light "
    elif rain > 15:
        how = "heavy "
    return how + ("snow" if celsius < 0.5 else "rain")


async def _at_place(root: bytes, place: Place) -> Tuple[datetime, List[int], List[float]]:
    """The newest run of one variable for one place: when it began, its steps in hours, its values."""
    import numpy as np
    from numcodecs import Blosc, Zstd  # type: ignore[import-untyped, import-not-found, unused-ignore]  # not ours

    table, _ = _cbor(await _block(root))
    chunks, parts = table["chunks"], table["metadata"]
    shape, piece = chunks["array_shape"], chunks["chunk_shape"]

    async def axis(name: str, kind: str, length: int) -> Any:
        packed = await _block(parts[f"{name}/c/0"].cid)
        return np.frombuffer(Zstd().decode(packed), dtype=kind)[:length]

    runs = await axis("forecast_reference_time", "<i8", shape[0])
    steps = await axis("step", "<i8", shape[1])
    latitudes = await axis("latitude", "<f8", shape[2])
    longitudes = await axis("longitude", "<f8", shape[3])
    units = json.loads(await _block(parts["forecast_reference_time/zarr.json"].cid))["attributes"]["units"]
    count, _, since = str(units).split(" ", 2)
    began = datetime.fromisoformat(since).replace(tzinfo=timezone.utc) + timedelta(**{count: int(runs[-1])})

    where = (
        shape[0] - 1,
        0,
        int(abs(latitudes - place.latitude).argmin()),
        int(abs(longitudes - place.longitude).argmin()),
    )
    grid = [-(-size // step) for size, step in zip(shape, piece)]
    number = 0
    for index, step, size in zip(where, piece, grid):
        number = number * size + index // step
    shard, inside = divmod(number, chunks["sharding_config"]["chunks_per_shard"])
    names, _ = _cbor(await _block(chunks["shard_cids"][shard].cid))
    packed = await _file(names[inside].cid)
    values = np.frombuffer(Blosc().decode(packed), dtype="<f4").reshape(piece)
    of_place = values[where[0] % piece[0], :, where[2] % piece[2], where[3] % piece[3]]
    return began, [int(step) for step in steps], [float(value) for value in of_place]


__all__ = ["from_ipfs", "is_ready"]
