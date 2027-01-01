"""The forecast from IPFS: a block is what its name says, whoever hands it out.

The first half needs nothing but Python. The second builds a small forecast the way dClimate stores one and reads it
back; it needs numpy and numcodecs, as the source itself does (``pip install "ciris-agent[ipfs]"``).
"""

import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import httpx
import pytest

from ciris_adapters.weather import ipfs_forecast as ipfs
from ciris_engine.logic.utils.open_services import NotAnswered
from ciris_engine.logic.utils.places import find_towns
from tests.fixtures.open_services import OpenAnswers

GATEWAY = "https://ipfs-gateway.dclimate.net"
RAW, DAG_PB, DAG_CBOR, DAG_JSON = 0x55, 0x70, 0x71, 0x0129


def cid(block: bytes, kind: int = RAW) -> bytes:
    """The name of a block, by SHA-256."""
    return bytes([1, kind, 0x12, 32]) + hashlib.sha256(block).digest()


def cbor(value: Any) -> bytes:
    """As much of DAG-CBOR as a forecast needs."""

    def head(kind: int, number: int) -> bytes:
        for size, code in ((1, 24), (2, 25), (4, 26), (8, 27)):
            if number < 24:
                return bytes([kind << 5 | number])
            if number < 1 << 8 * size:
                return bytes([kind << 5 | code]) + number.to_bytes(size, "big")
        raise ValueError(number)

    if isinstance(value, ipfs._Link):
        return b"\xd8\x2a" + cbor(b"\0" + value.cid)
    if value is None or isinstance(value, bool):
        return {None: b"\xf6", True: b"\xf5", False: b"\xf4"}[value]
    if isinstance(value, int):
        return head(0, value) if value >= 0 else head(1, -1 - value)
    if isinstance(value, bytes):
        return head(2, len(value)) + value
    if isinstance(value, str):
        return head(3, len(value.encode())) + value.encode()
    if isinstance(value, list):
        return head(4, len(value)) + b"".join(map(cbor, value))
    return head(5, len(value)) + b"".join(cbor(k) + cbor(v) for k, v in value.items())


def test_what_is_written_is_read() -> None:
    link = ipfs._Link(cid(b"x"))
    said = {"a": [0, 23, 24, 500, 70000, -1, -500], "b": {"c": "Grüße", "d": b"\x00\x01"}, "e": [None, True, False]}
    assert ipfs._cbor(cbor(said))[0] == said
    assert ipfs._cbor(cbor([link]))[0][0].cid == link.cid
    a_float = b"\xfb" + bytes(8)  # which no part of this holds
    with pytest.raises(ValueError):
        ipfs._cbor(a_float)


def test_a_name_and_its_text() -> None:
    name = cid(b"hello")
    text = ipfs._name(name)
    assert text == "bafkreibm6jg3ux5qumhcn2b3flc3tyu6dmlb4xa7u5bf44yegnrjhc4yeq"
    assert ipfs._bytes_of(text) == name
    with pytest.raises(ValueError):
        ipfs._bytes_of("QmYwAPJzv5CZsnA625s3Xf2nemtYgPpHdWEz79ojWnPbdG")


def test_a_block_that_was_changed_on_the_way_is_not_taken() -> None:
    assert ipfs._is_what_it_says(cid(b"hello"), b"hello")
    assert not ipfs._is_what_it_says(cid(b"hello"), b"hellO")
    assert not ipfs._is_what_it_says(bytes([1, RAW, 0x99, 4]) + b"hell", b"hello"), "a hash nobody knows here"


async def test_nor_is_it_from_the_gateway(open_answers: OpenAnswers) -> None:
    open_answers.give(GATEWAY, b"something else")
    asked_for = cid(b"hello")
    with pytest.raises(NotAnswered, match="not the one asked for"):
        await ipfs._block(asked_for)


def test_a_file_that_was_cut_into_blocks() -> None:
    def field(number: int, value: bytes) -> bytes:
        return bytes([number << 3 | 2, len(value)]) + value

    parts = [cid(b"one"), cid(b"two")]
    size = bytes([3 << 3, 42])  # field 3, a number
    node = b"".join(field(2, field(1, part) + field(2, b"") + size) for part in parts) + field(1, b"\x08\x02")
    assert ipfs._links_of_file(node) == parts


class SmallForecast:
    """Four arrays of a forecast on a coarse grid, as blocks."""

    def __init__(self) -> None:
        self.blocks: Dict[str, bytes] = {}
        self.began = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

    def put(self, block: bytes, kind: int = RAW) -> bytes:
        name = cid(block, kind)
        self.blocks[ipfs._name(name)] = block
        return name

    def document(self, value: Any) -> str:
        return ipfs._name(self.put(json.dumps(value).encode()))

    def array(self, value_at: Any, cut: bool = False) -> str:
        """``value_at(step, latitude, longitude)``; ``cut``: its pieces are files of two blocks."""
        import numpy as np
        from numcodecs import Blosc, Zstd

        steps = np.arange(0, 48, 6, dtype="<i8")
        latitudes, longitudes = np.arange(-90, 91, 10, dtype="<f8"), np.arange(-180, 180, 10, dtype="<f8")
        shape, piece, per_shard = [2, len(steps), 19, 36], [2, len(steps), 10, 10], 5
        values = np.zeros([2, len(steps), 20, 40], dtype="<f4")
        for step in range(len(steps)):
            for i, north in enumerate(latitudes):
                for j, east in enumerate(longitudes):
                    values[1, step, i, j] = value_at(step, north, east)
        names: List[Any] = []
        for i in range(0, 20, 10):
            for j in range(0, 40, 10):
                packed = Blosc(cname="zstd", shuffle=Blosc.BITSHUFFLE).encode(
                    values[:, :, i : i + 10, j : j + 10].copy()
                )
                names.append(ipfs._Link(self.file(bytes(packed), cut)))
        shards = [names[at : at + per_shard] for at in range(0, len(names), per_shard)]

        def axis(numbers: Any) -> Any:
            return ipfs._Link(self.put(bytes(Zstd().encode(np.concatenate([numbers, numbers[:1] * 0]).tobytes()))))

        since = f"days since {self.began - timedelta(days=1):%Y-%m-%d %H:%M:%S}"
        described = ipfs._Link(self.put(json.dumps({"attributes": {"units": since}}).encode()))
        table = {
            "chunks": {
                "array_shape": shape,
                "chunk_shape": piece,
                "sharding_config": {"chunks_per_shard": per_shard},
                "shard_cids": [ipfs._Link(self.put(cbor(shard), DAG_CBOR)) for shard in shards],
            },
            "metadata": {
                "forecast_reference_time/c/0": axis(np.array([0, 1], dtype="<i8")),
                "forecast_reference_time/zarr.json": described,
                "step/c/0": axis(steps),
                "latitude/c/0": axis(latitudes),
                "longitude/c/0": axis(longitudes),
            },
        }
        return ipfs._name(self.put(cbor(table), DAG_CBOR))

    def file(self, content: bytes, cut: bool) -> bytes:
        if not cut:
            return self.put(content)

        def field(number: int, value: bytes) -> bytes:
            return bytes([number << 3 | 2, len(value)]) + value

        halves = [self.put(content[: len(content) // 2]), self.put(content[len(content) // 2 :])]
        return self.put(b"".join(field(2, field(1, half)) for half in halves), DAG_PB)

    def serve(self, answers: OpenAnswers, runs: Dict[str, str]) -> None:
        def linked(*names: Any) -> Dict[str, Any]:
            return {"links": [{"title": title, "href": f"ipfs://{name}"} for title, name in names]}

        items = [
            (f"ecmwf_ifs-{variable}-default", self.document({"properties": {"dclimate:latest_dataset_cid": name}}))
            for variable, name in runs.items()
        ]
        model = self.document(linked(*items))
        root = self.document(linked(("ecmwf", self.document(linked(("Forecast (IFS)", model))))))

        def answer(request: httpx.Request) -> httpx.Response:
            name = request.url.path.rsplit("/", 1)[-1]
            if name == "stac":
                return httpx.Response(200, json={"cid": root})
            block = self.blocks.get(name)
            return httpx.Response(200, content=block) if block is not None else httpx.Response(404)

        answers.give_by(GATEWAY, answer)


async def test_a_forecast_out_of_its_blocks(open_answers: OpenAnswers) -> None:
    pytest.importorskip("numpy")
    pytest.importorskip("numcodecs")
    stored = SmallForecast()
    nairobi = find_towns("Nairobi")[0]  # 1.28 south, 36.82 east: the point at 0 and 40
    runs = {
        "temperature_forecast": stored.array(lambda step, north, east: 273.15 + 20 + step + north / 10 + east / 100),
        "precipitation_forecast": stored.array(lambda step, north, east: 0.001 * step * (step > 3)),
        "wind_u_forecast": stored.array(lambda step, north, east: -3.0, cut=True),
        "wind_v_forecast": stored.array(lambda step, north, east: 0.0),
    }
    stored.serve(open_answers, runs)
    forecast = await ipfs.from_ipfs(nairobi)
    assert forecast.made_at == stored.began
    assert "IPFS" in forecast.credit
    now = datetime.now(timezone.utc)
    assert forecast.spans[0].at <= now < forecast.spans[0].at + timedelta(hours=6)
    steps = [round((span.at - stored.began).total_seconds() / 21600) for span in forecast.spans]
    assert [round(span.temperature or 0, 1) for span in forecast.spans] == [round(20.4 + step, 1) for step in steps]
    assert {(span.wind, span.wind_from, span.hours) for span in forecast.spans} == {(3.0, 90.0, 6)}, "from the east"
    fallen = {step: span.rain for step, span in zip(steps, forecast.spans)}
    assert fallen.get(3, 4.0) == 4.0, "told as a sum since the run began"
    assert fallen.get(4, 1.0) == 1.0, "told as a sum since the run began"


def test_the_hash_of_these_blocks() -> None:
    """BLAKE3's own test vectors: https://github.com/BLAKE3-team/BLAKE3/blob/master/test_vectors/test_vectors.json"""
    pytest.importorskip("numpy")
    from ciris_adapters.weather.blake3 import blake3

    told = {
        0: "af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262",
        1: "2d3adedff11b61f14c886e35afa036736dcd87a74d27b5c1510225d0f592e213",
        1023: "10108970eeda3eb932baac1428c7a2163b0e924c9a9e25b35bba72b28f70bd11",
        1024: "42214739f095a406f3fc83deb889744ac00df831c10daa55189b5d121c855af7",
        1025: "d00278ae47eb27b34faecf67b4fe263f82d5412916c1ffd97c8cb7fb814b8444",
        5121: "628bd2cb2004694adaab7bbd778a25df25c47b9d4155a55f8fbd79f2fe154cff",
        31744: "62b6960e1a44bcc1eb1a611a8d6235b6b4b78f32e7abc4fb4c6cdcce94895c47",
    }
    for size, expected in told.items():
        assert blake3(bytes(i % 251 for i in range(size))).hex() == expected, size
