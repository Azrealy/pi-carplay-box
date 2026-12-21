"""Small offline fixtures for the wires between the desktop and the receiver."""

import os
import struct
import socket
from contextlib import closing
from functools import partial
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from evdev import ecodes as e

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "link"))
import audio
import control
import pairing
import session
import touch
import video
from display import Geometry, REQUEST

VIEW = Geometry(1280, 720, 24, 0, 0, 1280, 720)
IDR = b"\0\0\1\x67\x42\0\x28\0\0\1\x68\xf1\0\0\1\x65"


class Control(unittest.TestCase):
    def test_wall_clock_steps_do_not_shift_media_timestamps(self):
        with patch("control.time.time_ns", side_effect=[10**9, 7201 * 10**9]), \
                patch("control.time.monotonic_ns", side_effect=[0, 0, 10**9, 10**9, 10**9]):
            clock = control.media_clock()
            start = clock()
            self.assertEqual(clock() - start, 2**32)
            self.assertEqual(control.media_clock()() - start, 7200 * 2**32)

    def test_tlv_fragments(self):
        fields = [(1, bytes(255)), (3, bytes(384)), (7, b"")]
        self.assertEqual(pairing.tlv_decode(pairing.tlv_encode(fields)), dict(fields))
        with self.assertRaises(pairing.PairingError):
            pairing.tlv_decode(b"\x03\x02\x00")

    def test_encrypted_rtsp_split_and_coalesced_messages(self):
        a, b = os.urandom(32), os.urandom(32)
        incoming = control.Channel(Mock(), pairing.ControlCipher(a, b))
        payload = b"x" * 30000
        head = b"RTSP/1.0 200 OK\r\nContent-Length: 30000\r\n\r\n"
        data = pairing.ControlCipher(b, a).encrypt(head + payload + b"POST /command RTSP/1.0\r\n\r\n")
        incoming.sock.recv.side_effect = [data[:1], data[1:4096], data[4096:]]
        self.assertEqual(incoming.read()[2], payload)
        self.assertEqual(incoming.read(), ("POST /command RTSP/1.0", {}, b""))

    def test_corrupted_message_is_rejected(self):
        a, b = os.urandom(32), os.urandom(32)
        packet = bytearray(pairing.ControlCipher(b, a).encrypt(b"message"))
        packet[-1] ^= 1
        with self.assertRaises(InvalidTag):
            pairing.ControlCipher(a, b).decrypt(bytes(packet))

    def test_rtsp_limits(self):
        for data in [b"bad" * 6000, b"RTSP/1.0 200 OK\r\nContent-Length: -1\r\n\r\n"]:
            sock = Mock()
            sock.recv.return_value = data
            with self.assertRaises(ValueError):
                control.Channel(sock).read()


class Media(unittest.TestCase):
    def test_partial_frame_is_discarded_before_restarting_capture(self):
        modes, stop = session.Modes(Mock()), threading.Event()
        modes.layout = VIEW
        modes.touch = Mock()
        modes.assign(session.SCREEN, session.BOX)
        requests = []
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as server:
            path = Path(tmp) / "capture.sock"
            server.bind(str(path))
            server.listen()
            server.settimeout(3)

            def produce():
                for sample in (IDR + b"old", IDR + b"new"):
                    with server.accept()[0] as conn:
                        requests.append(conn.recv(REQUEST.size, socket.MSG_WAITALL))
                        conn.sendall(struct.pack("<I", len(sample)) + sample
                                     + struct.pack("<I", 50000) + b"cut short")

            writer = threading.Thread(target=produce, daemon=True)
            writer.start()
            with patch("video.buffers", partial(video.buffers, path=path)), \
                    closing(video.pictures(modes, stop)) as stream:
                frames = [next(stream), next(stream)]
                # The replacement frame has not finished its write yet.
                modes.handle({"type": "hidSendReport"})
                modes.touch.report.assert_not_called()
                modes.touch.release.assert_called_once()
            writer.join(3)
            self.assertFalse(writer.is_alive())
        self.assertEqual(requests, [REQUEST.pack(*VIEW, mode) for mode in (1, 0)])
        self.assertEqual([frame[-3:] for _, frame in frames], [b"old", b"new"])
        self.assertTrue(all(cfg for cfg, _ in frames))

    def test_permanent_capture_failure_has_a_retry_limit(self):
        stop = threading.Event()
        with patch("video.buffers", side_effect=ConnectionError) as capture, \
                patch.object(stop, "wait", return_value=False), self.assertRaises(ConnectionError):
            next(video.pictures(Mock(layout=VIEW), stop))
        self.assertEqual([c.kwargs["rgb"] for c in capture.call_args_list], [True, False, False])

    def test_framed_encoder_output_survives_short_reads(self):
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        with tempfile.TemporaryDirectory() as tmp, server:
            path = Path(tmp) / "capture.sock"
            server.bind(str(path))
            server.listen()
            server.settimeout(2)
            data = os.urandom(300000)
            requests = []

            def produce():
                with server.accept()[0] as conn:
                    requests.append(conn.recv(REQUEST.size, socket.MSG_WAITALL))
                    conn.sendall(struct.pack("<I", len(data)) + data + b"\x01\0\0\0x" + bytes(4))

            writer = threading.Thread(target=produce, daemon=True)
            writer.start()
            with closing(video.buffers(threading.Event(), VIEW, path)) as stream:
                self.assertEqual(next(stream), data)
                self.assertEqual(next(stream), b"x")
                with self.assertRaises(ValueError):
                    next(stream)
            writer.join(2)
            self.assertFalse(writer.is_alive())
            self.assertEqual(requests, [REQUEST.pack(*VIEW, 1)])

    def test_partial_payload_cannot_starve_the_capture_timeout(self):
        stop = threading.Event()
        with patch("video.socket.socket") as make_socket, \
                patch("video.time.monotonic", return_value=0) as clock:
            sock = make_socket.return_value.__enter__.return_value

            def fragments():
                for n in range(6):
                    clock.return_value = n * 0.25
                    yield struct.pack("<I", 99) if n == 0 else b"x"
                yield b""

            sock.recv.side_effect = fragments()
            with closing(video.buffers(stop, VIEW)) as stream:
                self.assertIsNone(next(stream))
                self.assertLessEqual(clock.return_value, 1)

    def test_view_change_forgets_old_frames_and_starts_with_new_idr(self):
        modes, stop = session.Modes(Mock()), threading.Event()
        modes.layout = VIEW
        modes.assign(session.SCREEN, session.BOX)
        updated = VIEW._replace(y=40, height=640)
        start = b"\0\0\1"
        closed = []

        def capture(stop, layout, rgb):
            try:
                if layout == VIEW:
                    yield IDR + b"old"
                    modes.layout = updated
                    yield start + b"\x41stale"
                else:
                    yield start + b"\x41early"
                    yield IDR + b"new"
                    stop.set()
            finally:
                closed.append(layout)

        with patch("video.buffers", capture):
            frames = list(video.pictures(modes, stop))
        self.assertEqual(closed, [VIEW, updated])
        self.assertEqual([frame[-3:] for _, frame in frames], [b"old", b"new"])
        self.assertTrue(all(cfg for cfg, _ in frames))

    def test_repeated_video_config_preserves_transport_and_counter(self):
        key = os.urandom(32)
        cipher = ChaCha20Poly1305(key)
        frames = [(b"config", b"initial"), (b"config", b"resized")]
        with patch("video.socket.create_connection") as connect, \
                patch("video.stream", return_value=({"dataPort": 1}, key)) as setup, \
                patch("video.pictures", return_value=iter(frames)), patch("video.write_screen") as write:
            video.send_screen(Mock(ntp=lambda: 0), "url", "host", b"", {"uuid": "main"}, Mock(layout=VIEW),
                              threading.Event())
        connect.assert_called_once()
        setup.assert_called_once()
        messages = [entry.args[1] for entry in write.call_args_list]
        self.assertEqual(len(messages), 4)
        for i, (config, frame) in enumerate(frames):
            header, data = messages[2*i:2*i+2]
            self.assertEqual(header[128:], config)
            self.assertEqual(struct.unpack_from("<2f", header, 40), (1280, 720))
            self.assertEqual(cipher.decrypt(pairing.nonce64(i), data[128:], data[:128]), frame)

    def test_annex_b_to_avcc(self):
        frames = video.Frames()
        start = b"\0\0\0\x01"
        sps, pps = b"\x67\x42\0\x28", b"\x68\xf1"
        p, idr = b"\x41ok", b"\x65test"
        self.assertEqual(frames.feed(start + p), (None, None))
        frames.feed(start + sps + start + pps)
        self.assertEqual(frames.feed(start + p), (None, None))
        config, frame = frames.feed(start + b"\x09\xf0" + start[1:] + idr)
        self.assertEqual(config, b"\x01\x42\0\x28\xff\xe1\0\4" + sps + b"\x01\0\2" + pps)
        self.assertEqual(frame, b"\0\0\0\5" + idr)
        self.assertEqual(frames.feed(start + p), (None, b"\0\0\0\3" + p))
        self.assertEqual(len(frames.gop), 2)
        self.assertEqual(frames.feed(start + idr), (None, frame))
        self.assertEqual(frames.gop, [frame])
        head = video.header(len(config), 123, 1, 1920, 1080)
        self.assertEqual(len(head), 128)
        self.assertEqual(struct.unpack_from("<6f", head, 40), (1920, 1080) * 3)

    def test_camera_can_pause_video_reads(self):
        sock, modes = Mock(), Mock()
        sock.send.side_effect = [2, TimeoutError, 3]
        modes.check_screen.return_value = None
        with patch("video.time.monotonic", side_effect=[0, 1, 35, 36]):
            video.write_screen(sock, b"frame", modes, threading.Event())
        self.assertEqual(bytes(sock.send.call_args.args[0]), b"ame")
        modes.check_screen.return_value = 0
        sock.send.side_effect = TimeoutError
        with patch("video.time.monotonic", side_effect=[0, 16]), self.assertRaises(TimeoutError):
            video.write_screen(sock, b"frame", modes, threading.Event())

    def test_pcm_rtp_byte_order_and_sequence_wrap(self):
        cipher = ChaCha20Poly1305(os.urandom(32))
        for number in [0, 65536]:
            data = audio.packet(cipher, number, 42, b"\x12\x34\x56\x78")
            self.assertEqual(struct.unpack(">BBHII", data[:12]), (128, 100 if number else 228, 0, 42, 0))
            self.assertEqual(data[-8:], struct.pack("<Q", number))
            pcm = cipher.decrypt(bytes(4) + data[-8:], data[12:-8], data[4:12])
            self.assertEqual(pcm, b"\x34\x12\x78\x56")

    def test_silent_audio_source_does_not_delay_disconnect(self):
        read, write = os.pipe()
        stop = threading.Event()
        with os.fdopen(read, "rb") as source, os.fdopen(write, "wb", buffering=0) as sink:
            sink.write(audio.SILENCE + b"partial")
            chunks = audio.pcm_chunks(source, stop)
            self.assertEqual(next(chunks), audio.SILENCE)
            reader = threading.Thread(target=lambda: list(chunks), daemon=True)
            reader.start()
            stop.set()
            reader.join(1)
            self.assertFalse(reader.is_alive())

    def test_audio_reopens_after_a_partial_capture_and_releases_the_car(self):
        rtsp, stop = Mock(), threading.Event()
        modes = session.Modes(rtsp)
        sample = b"\x50\x01" * (audio.CHUNK // 2)
        first, second = Mock(), Mock()
        with patch("audio.subprocess.Popen") as start, patch.object(stop, "wait", return_value=False), \
                patch("audio.Output", side_effect=[first, second]):
            with tempfile.TemporaryFile() as one, tempfile.TemporaryFile() as two:
                for f in (one, two):
                    f.write(sample + b"partial")
                    f.seek(0)
                start.return_value.__enter__.side_effect = [Mock(stdout=one), Mock(stdout=two)]
                second.write.side_effect = lambda *_: stop.set()
                audio.send_audio(rtsp, "url", b"", modes, stop)
        rtsp.plist.assert_any_call("TEARDOWN", "url", {"streams": [{"type": 100}]})
        for output in (first, second):
            self.assertEqual(output.write.call_args.args[1], sample)
            output.sockets.close.assert_called_once()

    def test_recorder_cannot_retry_forever(self):
        stop = threading.Event()
        with patch("audio.subprocess.Popen", side_effect=OSError) as start, \
                patch.object(stop, "wait", return_value=False), self.assertRaises(OSError):
            list(audio.recordings(stop))
        self.assertEqual(start.call_count, 3)


class Handoff(unittest.TestCase):
    def setUp(self):
        self.touch = Mock()
        self.modes = session.Modes(Mock())
        self.modes.touch = self.touch

    def change(self, resource, kind):
        event = {"resources": [{"resourceID": resource, "transferType": kind}]}
        self.modes.handle({"type": "changeModes", "params": event})

    def test_camera_before_startup_defers_screen_until_return(self):
        self.change(session.SCREEN, 3)
        self.modes.start()
        self.assertTrue(self.modes.take_audio())
        self.assertFalse(self.modes.has_screen())
        self.assertFalse(self.modes.refresh.is_set())
        self.assertEqual(self.modes.permanent[session.SCREEN], session.CAR)
        self.modes.rtsp.plist.reset_mock()
        self.change(session.SCREEN, 4)
        self.assertTrue(self.modes.has_screen())
        self.assertTrue(self.modes.has_audio())
        self.assertTrue(self.modes.refresh.is_set())
        self.modes.rtsp.plist.assert_called_once()
        resources = self.modes.rtsp.plist.call_args.args[2]["params"]["resources"]
        self.assertIn(dict(resourceID=session.SCREEN, entity=session.BOX, permanentEntity=session.BOX),
                      resources)
        self.modes.refresh.clear()
        self.change(session.SCREEN, 4)
        self.assertFalse(self.modes.refresh.is_set())

    def test_car_take_cancels_deferred_request(self):
        self.change(session.SCREEN, 3)
        self.modes.handle({"type": "requestUI"})
        self.change(session.SCREEN, 1)
        self.change(session.SCREEN, 4)
        self.change(session.SCREEN, 3)
        self.change(session.SCREEN, 4)
        self.assertFalse(self.modes.has_screen())
        self.assertFalse(self.modes.refresh.is_set())
        self.change(session.SCREEN, 2)
        self.assertTrue(self.modes.has_screen())

    def test_startup_does_not_override_an_early_permanent_take(self):
        self.change(session.SCREEN, 3)
        self.change(session.SCREEN, 1)
        self.modes.start()
        self.change(session.SCREEN, 4)
        self.assertFalse(self.modes.has_screen())
        self.modes.handle({"type": "requestUI"})
        self.assertTrue(self.modes.has_screen())

    @patch("video.time.monotonic", return_value=0)
    def test_waiting_for_the_first_picture_while_the_camera_is_active(self, clock):
        self.modes.layout = VIEW
        self.change(session.SCREEN, 3)
        self.modes.start()

        def samples():
            clock.return_value = 30
            yield None
            self.change(session.SCREEN, 4)
            clock.return_value = 39
            yield None
            yield IDR + b"home"

        with patch("video.buffers", return_value=samples()):
            frames = list(video.capture(self.modes, threading.Event(), VIEW, True))
        self.assertEqual(len(frames), 1)
        self.assertTrue(frames[0][0])
        self.assertTrue(self.modes.has_screen())

    @patch("video.time.monotonic", return_value=0)
    def test_cached_replays_and_config_only_cannot_hide_a_stalled_encoder(self, clock):
        self.modes.layout = VIEW
        self.modes.assign(session.SCREEN, session.BOX)

        def samples():
            yield IDR + b"first"
            for second in (3, 6, 9, 10):
                clock.return_value = second
                if second == 10:
                    self.modes.handle({"type": "forceKeyFrame"})
                yield b"\0\0\1\x68\xf1" if second == 6 else None

        with patch("video.buffers", return_value=samples()), \
                closing(video.capture(self.modes, threading.Event(), VIEW, True)) as stream:
            first = next(stream)[1]
            for _ in range(3):
                self.assertEqual(next(stream)[1], first)
            with self.assertRaises(TimeoutError):
                next(stream)

    @patch("video.time.monotonic", return_value=0)
    def test_touch_requires_a_recent_successfully_sent_picture(self, clock):
        self.modes.layout = VIEW
        self.modes.assign(session.SCREEN, session.BOX)

        def tap():
            self.modes.handle({"type": "hidSendReport"})

        def samples():
            yield IDR + b"first"
            tap()
            self.touch.report.assert_called_once()
            clock.return_value = 3
            yield None
            tap()
            self.touch.release.assert_called_once()
            self.touch.report.assert_called_once()
            yield b"\0\0\1\x41next"
            tap()
            self.assertEqual(self.touch.report.call_count, 2)

        with patch("video.buffers", return_value=samples()), \
                closing(video.capture(self.modes, threading.Event(), VIEW, True)) as stream:
            next(stream)
            tap()  # the sender has yet to finish writing the first frame
            self.touch.report.assert_not_called()
            list(stream)

    @patch("video.time.monotonic", return_value=0)
    def test_long_camera_pause_in_a_write_gets_a_fresh_deadline_on_return(self, clock):
        self.modes.layout = VIEW
        self.modes.assign(session.SCREEN, session.BOX)
        stop = threading.Event()

        def samples():
            yield IDR + b"first"
            self.modes.handle({"type": "hidSendReport"})
            self.touch.report.assert_not_called()
            yield None
            clock.return_value = 49
            yield None
            clock.return_value = 50
            yield None

        with patch("video.buffers", return_value=samples()), \
                closing(video.capture(self.modes, stop, VIEW, True)) as stream:
            first = next(stream)
            self.change(session.SCREEN, 3)
            clock.return_value = 40
            self.change(session.SCREEN, 4)
            self.assertEqual(next(stream), first)
            self.assertEqual(next(stream)[1], first[1])
            self.modes.handle({"type": "hidSendReport"})
            self.touch.report.assert_not_called()
            with self.assertRaises(TimeoutError):
                next(stream)

    def test_camera_keeps_control_until_unborrow(self):
        self.modes.handle({"type": "requestUI"})
        self.assertTrue(self.modes.has_screen())
        self.modes.refresh.clear()
        self.change(session.SCREEN, 3)
        self.touch.release.assert_called_once()
        self.modes.handle({"type": "requestUI"})
        self.modes.handle({"type": "hidSendReport"})
        self.assertFalse(self.modes.has_screen())
        self.touch.report.assert_not_called()
        self.change(session.SCREEN, 4)
        self.assertTrue(self.modes.has_screen())
        self.assertTrue(self.modes.refresh.is_set())

    def test_idle_screen_replays_config_and_pictures_after_camera_and_request(self):
        self.modes.layout = VIEW
        self.modes.assign(session.SCREEN, session.BOX)
        stop = threading.Event()

        def samples():
            yield IDR + b"first"
            yield b"\0\0\1\x41last"
            self.change(session.SCREEN, 3)
            yield None
            self.change(session.SCREEN, 4)
            yield None
            self.modes.handle({"type": "forceKeyFrame"})
            yield None
            stop.set()

        with patch("video.buffers", return_value=samples()):
            frames = list(video.pictures(self.modes, stop))
        self.assertTrue(frames[0][0])
        self.assertIsNone(frames[1][0])
        self.assertEqual(frames, frames[:2] * 3)

    def test_invalid_handoff_entries_cannot_end_the_session(self):
        self.modes.handle({"type": "requestUI"})
        for item in [None, {}, {"resourceID": 1}, {"resourceID": [], "transferType": 1},
                     {"resourceID": 1, "transferType": True}]:
            self.modes.handle({"type": "changeModes", "params": {"resources": [item]}})
        self.modes.handle({"type": "changeModes", "params": {"resources": None}})
        self.modes.handle({"type": "changeModes", "params": []})
        self.assertTrue(self.modes.has_screen())

    def test_force_keyframe_applies_only_to_main_screen(self):
        self.modes.display = {"uuid": "main"}
        self.modes.handle({"type": "forceKeyFrame", "params": {"uuid": "cluster"}})
        self.assertFalse(self.modes.refresh.is_set())
        for params in ({}, {"uuid": "main"}):
            self.modes.handle({"type": "forceKeyFrame", "params": params})
            self.assertTrue(self.modes.refresh.is_set())
            self.modes.refresh.clear()

    def test_audio_borrow_is_independent_of_screen(self):
        self.modes.take_audio()
        self.change(session.AUDIO, 3)
        self.assertFalse(self.modes.take_audio())
        self.change(session.AUDIO, 4)
        self.assertTrue(self.modes.has_audio())
        self.assertFalse(self.modes.has_screen())
        self.modes.release_audio()
        self.assertFalse(self.modes.has_audio())

    def test_video_does_not_wait_for_audio_control_reply(self):
        self.modes.layout = VIEW
        self.modes.start()
        waiting, reply, timed_out = threading.Event(), threading.Event(), threading.Event()

        def delayed_reply(*args):
            waiting.set()
            if not reply.wait(2):
                timed_out.set()

        def samples():
            yield IDR + b"first"
            yield b"\0\0\1\x41next"

        self.modes.rtsp.plist.side_effect = delayed_reply
        audio_thread = threading.Thread(target=self.modes.take_audio, daemon=True)
        with patch("video.buffers", return_value=samples()), \
                closing(video.capture(self.modes, threading.Event(), VIEW, True)) as stream:
            next(stream)
            audio_thread.start()
            try:
                self.assertTrue(waiting.wait(1))
                self.assertTrue(next(stream)[1].endswith(b"next"))
                self.assertFalse(timed_out.is_set())
            finally:
                reply.set()
                audio_thread.join(3)
        self.assertFalse(audio_thread.is_alive())

    @patch("session.Touch")
    def test_switch_view_only_for_the_main_display(self, touch_device):
        modes = session.Modes(Mock())
        small = dict(widthPixels=800, heightPixels=480, originXPixels=40, originYPixels=20)
        display = dict(widthPixels=1280, heightPixels=720, uuid="main", maxFPS=24,
                       viewAreas=[dict(widthPixels=1280, heightPixels=720), small])

        def update(index, name="main"):
            modes.handle(dict(type="updateViewArea", params=dict(uuid=name, viewAreaIndex=index)))

        update(1)
        with closing(modes):
            modes.set_display(display)
            self.assertEqual(modes.layout, Geometry(1280, 720, 24, 40, 20, 800, 480))
            update(0, "cluster")
            update(2)
            update(1)
            touch_device.return_value.close.assert_not_called()
            update(0)
            self.assertEqual(modes.layout, VIEW)
            touch_device.return_value.close.assert_called_once()
        self.assertEqual(touch_device.return_value.close.call_count, 2)

    @patch("evdev.UInput")
    def test_touch_clamps_to_visible_area_and_releases_once(self, uinput):
        with closing(touch.Touch(Geometry(1920, 1080, 30, 150, 40, 1620, 990))) as screen:
            screen.report({"uuid": "2", "hidReport": bytes(5)})
            write = uinput.return_value.write
            write.assert_not_called()
            screen.report({"uuid": 0, "hidReport": struct.pack("<BHH", 1, 0, 4000)})
            screen.report({"uuid": 0, "hidReport": struct.pack("<BHH", 1, 300, 600)})
            screen.report({"uuid": 0, "hidReport": bytes(5)})
            write.assert_not_called()
            screen.report({"uuid": 0, "hidReport": struct.pack("<BHH", 1, 300, 600)})
            screen.report({"uuid": 0, "hidReport": struct.pack("<BHH", 1, 0, 4000)})
            write.assert_any_call(e.EV_ABS, e.ABS_X, 150)
            write.assert_any_call(e.EV_ABS, e.ABS_Y, 1029)
            screen.report({"uuid": "0", "hidReport": struct.pack("<BHH", 1, 1920, 0)})
            write.assert_any_call(e.EV_ABS, e.ABS_X, 1769)
            write.assert_any_call(e.EV_ABS, e.ABS_MT_POSITION_Y, 40)
            screen.release()
            screen.release()
            self.assertEqual(write.call_args_list.count(call(e.EV_KEY, e.BTN_TOUCH, 0)), 1)
