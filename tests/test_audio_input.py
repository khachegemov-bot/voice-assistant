"""Звук ноутбука: тишина дописывается нулями, только если звука в буфере действительно нет
(а не когда поток записи просто стоял) — см. audio_input.fix_soundcard_silence."""
import numpy as np
import pytest

pytest.importorskip("sounddevice")                   # на GitHub Actions (Linux) их нет — там тест пропускается
pytest.importorskip("onnxruntime")
import audio_input  # noqa: E402


class FakeClock:
    def __init__(self, step: float):
        self.now, self.step = 0, step

    def perf_counter_ns(self):
        return self.now

    def sleep(self, _s):
        self.now += int(self.step * 1e9)          # «сон» длится step секунд (стоящий поток — долго)


def make_recorder(available: list[int]):
    """Устройство, у которого при i-й проверке готово available[i] кадров (дальше — последнее значение)."""
    class Recorder:
        samplerate = 48000
        channelmap = [0]
        deviceperiod = (0.01, 0.003)

        def __init__(self):
            self._idle_start_time = None
            self.checks = 0

        def _capture_available_frames(self):
            i = min(self.checks, len(available) - 1)
            self.checks += 1
            return available[i]

        def _record_chunk(self):                    # «настоящее» чтение пакета
            self._idle_start_time = None
            return "packet"

    audio_input.fix_soundcard_silence(Recorder)
    return Recorder()


@pytest.fixture
def clock(monkeypatch):
    def use(step):
        c = FakeClock(step)
        monkeypatch.setattr(audio_input, "time", c)
        return c
    return use


def test_stalled_thread_reads_buffered_sound(clock):
    clock(2.0)                                       # поток стоял 2 с, а звук всё это время копился
    rec = make_recorder([0, 480])
    assert rec._record_chunk() == "packet"           # раньше — 2 с нулей посреди речи


def test_real_silence_becomes_zeros(clock):
    c = clock(0.025)
    rec = make_recorder([0])                         # звука нет совсем
    out = rec._record_chunk()
    assert isinstance(out, np.ndarray) and not out.any()
    assert len(out) == int(48000 * 0.05)             # 2 сна по 25 мс > 4 периодов по 10 мс
    assert rec._idle_start_time == c.now             # следующая тишина считается с этого места


def test_sound_already_waiting(clock):
    clock(1.0)
    rec = make_recorder([960])
    assert rec._record_chunk() == "packet"


def test_patch_applies_once():
    class Recorder:
        def _record_chunk(self):
            return "packet"

    audio_input.fix_soundcard_silence(Recorder)
    patched = Recorder._record_chunk
    audio_input.fix_soundcard_silence(Recorder)
    assert Recorder._record_chunk is patched
