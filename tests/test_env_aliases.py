from autogatus.config import load_config


def test_enable_exec_reads_new_name():
    assert load_config({"AUTOGATUS_ENABLE_EXEC": "true"}).enable_exec is True


def test_enable_exec_falls_back_to_legacy():
    assert load_config({"AUTOGATUS_EXEC_CHECKS": "true"}).enable_exec is True


def test_new_name_wins_over_legacy():
    env = {"AUTOGATUS_ENABLE_EXEC": "false", "AUTOGATUS_EXEC_CHECKS": "true"}
    assert load_config(env).enable_exec is False
