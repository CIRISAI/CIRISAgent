"""A fresh install of a registered version has to be recognised, and a changed file named (CIRISAgent#1290)."""

from tools.release.registered_install import Files, as_expected, files_in

#: As the log of a 3.0.12 on Windows had it (#1473): every file reported, on a machine where nothing was wrong
EVERY_FILE = (
    "INFO - [attestation] file_integrity={'full': {'valid': False, 'total_files': 1580, 'files_checked': 1580, "
    "'files_passed': 0, 'files_failed': 1580, 'files_missing': 0}}"
)
WHOLE = EVERY_FILE.replace("'files_passed': 0", "'files_passed': 1580").replace(
    "'files_failed': 1580", "'files_failed': 0"
)


def test_the_newest_check_in_the_log_counts() -> None:
    assert files_in("INFO - [attestation] file_integrity=None") is None
    assert files_in(EVERY_FILE) == Files(1580, 0, 1580)
    assert files_in(f"{EVERY_FILE}\n{WHOLE}") == Files(1580, 1580, 0)


def test_only_a_recognised_install_and_one_named_file_will_do() -> None:
    whole, one = Files(1604, 1604, 0), Files(1604, 1603, 1)
    assert as_expected(whole, one) == []
    assert "no file check with numbers" in as_expected(None, one)[0]
    assert as_expected(Files(1604, 0, 1604), one) == ["as installed: 0 of 1604 files are as registered, 1604 are not"]
    assert as_expected(Files(0, 0, 0), one), "a check of nothing is no answer"
    assert as_expected(whole, whole) == ["with one file changed: 0 files are reported, not 1"]
