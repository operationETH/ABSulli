from sqlalchemy import event

from absulli.core import setup_state
from absulli.database.models import Setting
from absulli.database.session import SessionLocal, engine


def _capture_writes():
    writes = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith(("UPDATE ", "INSERT ", "DELETE ")):
            writes.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    return writes, capture


def _updated_at(key):
    with SessionLocal() as db:
        return db.query(Setting).filter(Setting.key == key).one().updated_at


def test_unchanged_setting_is_not_rewritten():
    setup_state.set_setup_setting("write_probe_single", "a")
    original = _updated_at("write_probe_single")
    writes, capture = _capture_writes()
    try:
        setup_state.set_setup_setting("write_probe_single", "a")
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert writes == []
    assert _updated_at("write_probe_single") == original

    setup_state.set_setup_setting("write_probe_single", "b")
    assert setup_state.get_setup_setting("write_probe_single") == "b"
    with SessionLocal() as db:
        assert db.query(Setting).filter(Setting.key == "write_probe_single").one().value == "b"


def test_unchanged_settings_batch_is_not_rewritten():
    setup_state.set_setup_settings({"write_probe_a": "1", "write_probe_b": "2"})
    writes, capture = _capture_writes()
    try:
        setup_state.set_setup_settings({"write_probe_a": "1", "write_probe_b": "2"})
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert writes == []

    setup_state.set_setup_settings({"write_probe_a": "1", "write_probe_b": "3", "write_probe_c": "4"})
    with SessionLocal() as db:
        values = {row.key: row.value for row in db.query(Setting).filter(Setting.key.like("write_probe_%")).all()}
    assert values["write_probe_b"] == "3"
    assert values["write_probe_c"] == "4"
