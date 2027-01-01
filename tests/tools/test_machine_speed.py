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
    assert (
        said[1].startswith("Speed: python loop ") and "sha256 of 400 MB" in said[1] and "2000 sqlite commits" in said[1]
    )
