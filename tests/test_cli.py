import csv
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from app import db, main


@pytest.fixture
def connection(monkeypatch):
    conn = Mock()
    monkeypatch.setattr(db, "connect", Mock(return_value=conn))
    return conn


def test_ingest_records_rejection_and_links_alert_to_inserted_delivery(connection, monkeypatch):
    cursor = connection.cursor.return_value
    cursor.fetchall.return_value = [(1, "Z-CENTER", "Центр", 45, 15)]
    cursor.fetchone.side_effect = [(10,), (11,)]
    timestamp = datetime(2025, 1, 1, tzinfo=timezone.utc)
    events = [
        ("BAD", "Z-CENTER", 45, 9999, 12, timestamp),
        ("ONTIME", "Z-CENTER", 45, 45, 12, timestamp),
        ("LATE", "Z-CENTER", 45, 80, 12, timestamp),
    ]
    monkeypatch.setattr(main, "simulate", lambda *args, **kwargs: iter(events))

    main.cmd_ingest(3, 42)

    rejected, ontime, late, alert = cursor.execute.call_args_list[1:]
    assert "rejected_event" in rejected.args[0] and rejected.args[1][0] == "BAD"
    assert "OUTPUT INSERTED.id" in late.args[0]
    assert ontime.args[1][5:8:2] == (0, 1)
    assert late.args[1][5:8:2] == (35, 0)
    assert alert.args[1][:3] == (11, "Z-CENTER", "CRITICAL")
    connection.close.assert_called_once()


def test_ingest_requires_nonempty_directory(connection):
    connection.cursor.return_value.fetchall.return_value = []
    with pytest.raises(RuntimeError, match="справочник зон пуст"):
        main.cmd_ingest(3, 42)
    connection.close.assert_called_once()


def test_simulation_repeats_values_for_same_seed():
    zones = [(1, "Z-CENTER", "Центр", 45, 15)]
    generated = list(main.simulate(zones, count=200, seed=42))
    repeated = list(main.simulate(zones, count=200, seed=42))
    assert [item[:5] for item in generated] == [item[:5] for item in repeated]
    assert len({item[0] for item in generated}) == 200
    assert any(item[3] == 9999 for item in generated)
    assert any(item[3] > item[2] and item[3] != 9999 for item in generated)


def test_import_updates_existing_zone_and_inserts_new_zone(connection, tmp_path):
    path = tmp_path / "zones.csv"
    path.write_text(
        "Код;Наименование;НормативМин;КритОпозданиеМин\n;Без кода;;\n z-center ;Центр;45;15\n"
        "z-north;Север;;\n",
        encoding="utf-8-sig",
    )
    cursor = connection.cursor.return_value
    cursor.fetchone.side_effect = [(1,), None]

    main.cmd_import1c(path)

    lookup, update, second_lookup, insert = cursor.execute.call_args_list
    assert lookup.args[1] == ("Z-CENTER",)
    assert "UPDATE" in update.args[0] and update.args[1] == ("Центр", 45, 15, "Z-CENTER")
    assert second_lookup.args[1] == ("Z-NORTH",)
    assert "INSERT" in insert.args[0] and insert.args[1] == ("Z-NORTH", "Север", 60, 20)
    connection.close.assert_called_once()


def test_export_preserves_empty_metrics_and_quotes_zone_name(connection, tmp_path):
    connection.cursor.return_value.fetchall.return_value = [
        ("Z-CENTER", "Центр; район", 45, 3, 2, 1, 42.5, 10, 1),
        ("Z-NORTH", "Север", 60, 0, None, None, None, None, None),
    ]
    path = tmp_path / "output" / "summary.csv"
    main.cmd_export1c(path)
    with path.open(encoding="utf-8", newline="") as stream:
        first, second = csv.DictReader(stream, delimiter=";")
    assert first["Наименование"] == "Центр; район"
    assert first["Процент_SLA"] == "66.67"
    assert first["МаксОпозданиеМин"] == "10.00"
    assert second["Процент_SLA"] == second["СреднееВремяМин"] == ""
    assert second["АктивныхАлертов"] == "0"
    connection.close.assert_called_once()


def test_console_report_shows_ratio_and_rejections(connection, caplog):
    cursor = connection.cursor.return_value
    cursor.fetchall.return_value = [
        ("Z-CENTER", "Центр", 45, 3, 2, 1, 43.7, 9.6, 1),
        ("Z-NORTH", "Север", 60, 0, None, None, None, None, None),
    ]
    cursor.fetchone.return_value = (4,)
    with caplog.at_level("INFO", logger=main.log.name):
        main.cmd_report()
    assert all(value in caplog.text for value in ("66.7%", "100.0%", "43.70", "9.60", "отклонено событий доставки: 4"))


def test_schema_initialization_splits_go_and_closes_connection(connection, tmp_path):
    path = tmp_path / "script.sql"
    path.write_text("SELECT 1;\nGO\n SELECT 2;\ngo\n", encoding="utf-8")
    db.run_init_script(path)
    db.connect.assert_called_once_with(database="master")
    statements = [call.args[0] for call in connection.cursor.return_value.execute.call_args_list]
    assert statements == ["SELECT 1;", "SELECT 2;"]
    connection.close.assert_called_once()


def test_schema_initialization_closes_connection_after_sql_error(connection, tmp_path):
    path = tmp_path / "script.sql"
    path.write_text("SELECT 1;", encoding="utf-8")
    connection.cursor.return_value.execute.side_effect = RuntimeError("SQL error")
    with pytest.raises(RuntimeError, match="SQL error"):
        db.run_init_script(path)
    connection.close.assert_called_once()


def test_connection_retries_then_returns_connection(monkeypatch):
    driver = Mock()
    driver.connect.side_effect = [OSError("not ready"), "connected"]
    monkeypatch.setitem(sys.modules, "pymssql", driver)
    sleep = Mock()
    monkeypatch.setattr(db.time, "sleep", sleep)
    assert db.connect("test_db", retries=2, delay=0.1) == "connected"
    assert driver.connect.call_args.kwargs["database"] == "test_db"
    sleep.assert_called_once_with(0.1)


def test_connection_reports_final_failure(monkeypatch):
    driver = Mock()
    driver.connect.side_effect = OSError("not ready")
    monkeypatch.setitem(sys.modules, "pymssql", driver)
    with pytest.raises(RuntimeError, match="после 1 попыток: not ready"):
        db.connect(retries=1)


@pytest.mark.parametrize(
    ("command", "expected", "arguments"),
    [
        (["init"], "cmd_init", ()),
        (["report"], "cmd_report", ()),
        (["ingest", "--count", "7", "--seed", "2"], "cmd_ingest", (7, 2)),
        (["import1c"], "cmd_import1c", (Path("exchange/spravochnik_zon.csv"),)),
        (["export1c"], "cmd_export1c", (Path("exchange/svodka_sla_dlya_1c.csv"),)),
    ],
)
def test_cli_dispatches_command(command, expected, arguments, monkeypatch):
    handler = Mock()
    monkeypatch.setattr(main, expected, handler)
    monkeypatch.setattr("sys.argv", ["sla", *command])
    main.main()
    handler.assert_called_once_with(*arguments)


def test_cli_run_all_orders_stages(monkeypatch):
    handlers = Mock()
    names = ["cmd_init", "cmd_import1c", "cmd_ingest", "cmd_report", "cmd_export1c"]
    for name in names:
        monkeypatch.setattr(main, name, getattr(handlers, name))
    monkeypatch.setattr("sys.argv", ["sla", "run-all", "--count", "5", "--seed", "4"])
    main.main()
    assert [call[0] for call in handlers.mock_calls] == names
    handlers.cmd_ingest.assert_called_once_with(5, 4)
