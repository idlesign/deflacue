import logging
from collections import deque
from pathlib import Path
from shutil import copy, copytree
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from deflacue.deflacue import CueParser, Deflacue, sanitize_name
from deflacue.exceptions import ParserError

class TestParser:

    def test_sanitize_name_posix(self):
        assert sanitize_name("a/b") == "ab"
        assert sanitize_name("What I Have to Hide...") == "What I Have to Hide..."

    def test_sanitize_name_windows(self, monkeypatch):
        monkeypatch.setattr("deflacue.deflacue.sys.platform", "win32")

        assert sanitize_name("What I Have to Hide...") == "What I Have to Hide"
        assert sanitize_name('a<b>c:d"e/f\\g|h?i*j ') == "abcdefghij"

    def test_encoding(self, datafix_dir):

        fpath = datafix_dir / 'vys2.cue'

        with pytest.raises(ParserError):
            CueParser.from_file(fpath)

        parser = CueParser.from_file(fpath, encoding='cp1251')
        cue = parser.run()

        assert cue.meta.data == {
            'GENRE': 'Classic',
            'DATE': '2020',
            'COMMENT': 'Dumped',
            'PERFORMER': 'В. С. Высоцкий',
            'ALBUM': 'Пять песен',
        }

        assert len(cue.files) == 2
        assert str(cue.files[0]) == '01. Сторона А.flac'

        assert len(cue.tracks) == 5

        track = cue.tracks[3]
        assert str(track)
        assert track.start == 5426064
        assert track.end == 11205516
        assert track.data == {
            'ALBUM': 'Пять песен',
            'COMMENT': 'Dumped',
            'DATE': '2020',
            'GENRE': 'Classic',
            'INDEX 01': '02:03:03',
            'PERFORMER': 'В. С. Высоцкий',
            'TITLE': '04. Песня о вещей Кассандре',
            'TRACK_NUM': '4',
        }
        track = cue.tracks[4]
        assert track.start == 11205516
        assert track.end == 0
        assert track.file.path == Path('02. Сторона В.flac')


class SoxMock:

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.results: deque[int] = deque()

    def __call__(self, command: list[str], *, stdout: int, shell: bool = False) -> CompletedProcess:
        assert not shell
        assert isinstance(command, list)
        self.commands.append(command)
        return CompletedProcess(command, self.results.popleft() if self.results else 0)

@pytest.fixture
def sox_mock(monkeypatch: pytest.MonkeyPatch) -> SoxMock:
    mock = SoxMock()
    monkeypatch.setattr("deflacue.deflacue.run", mock)
    return mock

class TestDeflacue:

    def test_basic(self, datafix_dir, sox_mock, tmp_path, caplog):

        caplog.set_level(logging.DEBUG, logger='deflacue')

        dest = tmp_path / 'sub'

        deflacue = Deflacue(
            source_path=str(datafix_dir),
            dest_path=str(dest),
            encoding='cp1251',
        )
        commands = sox_mock.commands

        available = deflacue.sox_check_is_available()
        assert available
        assert commands == [["sox", "-h"]]

        deflacue.do(recursive=True)
        assert len(commands) == 6

        assert (dest / 'datafixtures' / 'В. С. Высоцкий' / '2020 - Пять песен').exists()
        caplog_text = caplog.text
        assert 'Extracting `5 - 05. История болезни.flac`' in caplog_text
        assert 'Еще Не Вечер.flac` is not found.' in caplog_text
        assert (
            "Extraction information:\n"
            "      Source file: 02. Сторона В.flac\n"
            "      Start position: 5426064 samples\n"
            "      End position: 11205516 samples\n"
            "      Length: 5779452s sample(s)"
        ) in caplog.messages
        assert "--add-comment=TRACKNUMBER=4" in commands[4]
        assert commands[4][-3:] == ["trim", "5426064s", "5779452s"]
        assert commands[5][-2:] == ["trim", "11205516s"]

    def test_literal_cue_arguments(self, tmp_path: Path, sox_mock: SoxMock) -> None:
        source = tmp_path / "Disc 1.flac"
        source.touch()
        title = "Side \"A\" & $(bonus) mix"
        (tmp_path / "album.cue").write_text(
            f"FILE \"{source.name}\" WAVE\n"
            "  TRACK 01 AUDIO\n"
            f"    TITLE \"{title}\"\n"
            "    INDEX 01 00:00:00\n",
            encoding="utf-8",
        )

        Deflacue(tmp_path, use_bundle_path=False).do()

        command, = sox_mock.commands
        target = tmp_path / "deflacue" / f"1 - {sanitize_name(title)}.flac"
        assert command[:4] == ["sox", "-V1", f"{source}", "--comment="]
        assert f"--add-comment=TITLE={title}" in command
        assert command[-3:] == [f"{target}", "trim", "0s"]

    def test_sox_unavailable(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("deflacue.deflacue.run", Mock(side_effect=FileNotFoundError("sox")))

        assert not Deflacue(tmp_path).sox_check_is_available()

    def test_delete_source(self, datafix_dir, sox_mock, tmp_path, caplog):

        caplog.set_level(logging.WARNING, logger="deflacue")

        work_dir = tmp_path / "in"
        copytree(datafix_dir, work_dir)

        deflacue = Deflacue(
            source_path=str(work_dir),
            dest_path=str(tmp_path / "out"),
            encoding="cp1251",
            delete_source=True,
        )
        deflacue.do()

        # vys1.cue references a missing audio file — its sources are kept;
        # vys2.cue was processed fine — its sources are deleted.
        assert (work_dir / "vys1.cue").exists()
        assert not (work_dir / "vys2.cue").exists()
        assert not (work_dir / "01. Сторона А.flac").exists()
        assert not (work_dir / "02. Сторона В.flac").exists()
        assert "Source files are kept" in caplog.text

    def test_delete_source_sox_failure(self, datafix_dir, sox_mock, tmp_path, caplog):

        work_dir = tmp_path / "in"
        work_dir.mkdir()

        for fname in ("vys2.cue", "01. Сторона А.flac", "02. Сторона В.flac"):
            copy(datafix_dir / fname, work_dir / fname)

        sox_mock.results.append(1)  # The first extraction fails.

        deflacue = Deflacue(
            source_path=str(work_dir),
            dest_path=str(tmp_path / "out"),
            encoding="cp1251",
            delete_source=True,
        )
        deflacue.do()

        assert (work_dir / "vys2.cue").exists()
        assert (work_dir / "01. Сторона А.flac").exists()
        assert "Source files are kept" in caplog.text

    def test_delete_source_dry_run(self, datafix_dir, sox_mock, tmp_path):

        work_dir = tmp_path / "in"
        copytree(datafix_dir, work_dir)

        deflacue = Deflacue(
            source_path=str(work_dir),
            dest_path=str(tmp_path / "out"),
            encoding="cp1251",
            delete_source=True,
        )
        deflacue.set_dry_run()
        deflacue.do()

        assert not sox_mock.commands
        assert (work_dir / "vys2.cue").exists()
        assert (work_dir / "01. Сторона А.flac").exists()

    def test_no_bundle_path(self, datafix_dir, sox_mock, tmp_path):

        dest = tmp_path / "out"
        deflacue = Deflacue(
            source_path=str(datafix_dir),
            dest_path=str(dest),
            encoding="cp1251",
            use_bundle_path=False,
        )
        deflacue.do()

        targets = [command[command.index("trim") - 1] for command in sox_mock.commands]

        assert targets
        assert all(Path(target).parent == dest for target in targets)
