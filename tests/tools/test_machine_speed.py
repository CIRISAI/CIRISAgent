"""A benchmark's result says which machine it ran on."""

from tools.dev import machine_speed


def test_it_names_the_processor_and_times_three_pieces_of_work(capsys, monkeypatch):
    monkeypatch.setattr(machine_speed, "loop", lambda: None)
    monkeypatch.setattr(machine_speed, "hashing", lambda: None)

    machine_speed.report()

    said = capsys.readouterr().out.splitlines()
    assert said[0].startswith("CPU: ")
    assert " cores, " in said[0]
    assert not said[0].endswith(", ")
    assert said[1].startswith("Speed: python loop ")
    assert "sha256 of 400 MB" in said[1]
    assert "2000 sqlite commits" in said[1]


def test_a_second_measurement_is_told_from_the_first(capsys, monkeypatch):
    """One figure from before the work cannot show that the machine gave less during it (CIRISAgent#1572)."""
    monkeypatch.setattr(machine_speed, "loop", lambda: None)
    monkeypatch.setattr(machine_speed, "hashing", lambda: None)

    machine_speed.report("at the end")

    said = capsys.readouterr().out.splitlines()
    assert said[1].startswith("Speed at the end: python loop ")
    assert not said[1].startswith("Speed: ")  # a search for the first measurement does not find the second


def test_the_benchmark_measures_again_after_its_work():
    from pathlib import Path

    import yaml

    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / ".github/workflows/memory-benchmark.yml").read_text()
    )
    steps = workflow["jobs"]["memory-benchmark"]["steps"]
    names = [step.get("name") for step in steps]
    assert names.index("System Info") < names.index("1000 Message Benchmark") < names.index("Speed at the end")
    at_the_end = steps[names.index("Speed at the end")]
    assert 'machine_speed.py "at the end"' in at_the_end["run"]
    assert "cancelled()" in at_the_end["if"]  # also after a benchmark that failed: that is the run it is for
    assert "machine_speed.py" in steps[names.index("System Info")]["run"]
