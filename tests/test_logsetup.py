import logging
import logging.config
import sys

from app.logsetup import configure_logging, prepare_stdio, uvicorn_log_config


def test_logging_works_when_pythonw_has_no_console(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    prepare_stdio()
    configure_logging(tmp_path)
    logging.config.dictConfig(uvicorn_log_config())
    logging.getLogger("starlink").info("hello from pythonw")
    text = (tmp_path / "monitor.log").read_text(encoding="utf-8")
    assert "hello from pythonw" in text
    assert sys.stderr is not None
