import logging
import queue
import threading
import time

from readtome.audio_player import AudioPlayer
from readtome.config import Config
from readtome.hotkey import HotkeyManager, combos_conflict
from readtome.tray import TrayIcon
from readtome.tts_engine import TTSEngine

logger = logging.getLogger(__name__)


class ReadToMeApp:
    def __init__(self):
        self._config = Config.load()
        self._config.resolve_model_paths(Config.get_base_dir())

        self._tts = TTSEngine(self._config)
        self._player = AudioPlayer()
        self._hotkey = HotkeyManager(self._config.hotkey, self._on_text_captured)
        self._stop_hotkey = HotkeyManager(
            self._config.stop_hotkey, self._stop_speaking, capture_text=False
        )
        self._tray = TrayIcon(
            on_quit=self._quit,
            on_toggle_pause=self._toggle_pause,
            on_configure_shortcut=self._configure_shortcut,
            on_configure_stop_shortcut=self._configure_stop_shortcut,
            on_stop_speaking=lambda icon, item: self._stop_speaking(),
            on_change_voice=self._change_voice,
            on_change_speed=self._change_speed,
            on_change_pitch=self._change_pitch,
            on_change_sentence_pause=self._change_sentence_pause,
            on_change_comma_pause=self._change_comma_pause,
            on_toggle_startup=self._toggle_startup,
            on_check_update=self._check_for_updates,
            is_paused=lambda: self._paused,
            get_status=self._get_status_text,
            get_voices=Config.list_available_voices,
            get_current_voice=lambda: self._config.model_path,
            get_current_speed=lambda: self._config.speed,
            get_current_pitch=lambda: self._config.pitch,
            get_current_sentence_pause=lambda: self._config.sentence_pause_ms,
            get_current_comma_pause=lambda: self._config.comma_pause_ms,
        )

        self._paused = False
        self._speaking = False
        self._worker_thread: threading.Thread | None = None

    def run(self):
        """Main entry point."""
        model_thread = threading.Thread(target=self._load_model, daemon=True)
        model_thread.start()

        self._hotkey.register()
        # A pre-existing custom read shortcut may collide with the stop
        # shortcut default (e.g. config from an older version). Leave the
        # stop hotkey unregistered in that case — the tray "Stop Speaking"
        # item still works and a new stop shortcut can be configured.
        if combos_conflict(self._config.hotkey, self._config.stop_hotkey):
            logger.warning(
                "Stop shortcut '%s' conflicts with read shortcut '%s' — "
                "not registering it. Set a new one via Configure Stop Shortcut.",
                self._config.stop_hotkey, self._config.hotkey,
            )
        else:
            self._stop_hotkey.register()
        self._tray.run()  # Blocks main thread

    def _load_model(self, model_path: str | None = None):
        self._tray.update_tooltip("ReadToMe - Loading voice...")
        try:
            self._tts.load_model(model_path)
            if not self._tts.warmup():
                error = self._tts.warmup_error or "synthesis failed"
                logger.error("Voice loaded but cannot synthesize: %s", error)
                self._tray.update_tooltip(f"ReadToMe - Voice unusable: {error}")
                return

            self._update_ready_tooltip()
            logger.info("Model loaded, ready to use")
        except Exception as e:
            logger.error("Failed to load model: %s", e)
            self._tray.update_tooltip(f"ReadToMe - ERROR: {e}")

    def _update_ready_tooltip(self):
        voice_name = self._config.get_voice_display_name()
        read_hk = self._hotkey.current_hotkey.title()
        stop_hk = self._stop_hotkey.current_hotkey.title()
        self._tray.update_tooltip(
            f"ReadToMe - {voice_name} (Read: {read_hk} / Stop: {stop_hk})"
        )

    def _on_text_captured(self, text: str):
        """Called from hotkey thread when text is captured."""
        if self._paused:
            logger.debug("Hotkey pressed but app is paused, ignoring")
            return
        if not self._tts.is_usable:
            logger.warning("No usable voice loaded, ignoring hotkey")
            return

        # If already speaking, stop current and start new
        if self._speaking:
            logger.debug("Interrupting current speech")
            self._player.stop()
            if self._worker_thread:
                self._worker_thread.join(timeout=2.0)

        self._worker_thread = threading.Thread(
            target=self._speak_text, args=(text,), daemon=True
        )
        self._worker_thread.start()

    def _speak_text(self, text: str):
        """Runs in worker thread. Synthesizes and plays audio."""
        self._speaking = True
        self._tray.update_tooltip("ReadToMe - Speaking...")
        logger.debug("Speaking text (%d chars)", len(text))
        try:
            self._speak_streaming(text)
        except Exception as e:
            logger.error("TTS error: %s", e, exc_info=True)
        finally:
            self._speaking = False
            if self._tts.is_usable:
                self._update_ready_tooltip()

    def _speak_streaming(self, text: str):
        """Pipelined synthesis and playback.

        A producer thread synthesizes sentence chunks ahead into a bounded
        queue while this thread plays them, so the next sentence is already
        synthesized when the current one finishes — no synthesis pause at
        sentence boundaries.
        """
        self._player.reset()
        t_start = time.perf_counter()
        chunk_queue: queue.Queue = queue.Queue(maxsize=8)
        # Per-utterance cancel flag: the player's stop flag is reset by the
        # next utterance, so a lingering producer can't rely on it alone.
        cancel = threading.Event()

        def produce():
            chunk_num = 0
            try:
                for samples, sr in self._tts.synthesize_stream(text):
                    chunk_num += 1
                    if chunk_num == 1:
                        logger.debug(
                            "First chunk in %.2fs (%d samples, %.1fs audio @ %dHz)",
                            time.perf_counter() - t_start,
                            len(samples), len(samples) / sr, sr,
                        )
                    while not cancel.is_set():
                        try:
                            chunk_queue.put((samples, sr), timeout=0.2)
                            break
                        except queue.Full:
                            pass
                    if cancel.is_set():
                        logger.debug("Cancelled, synthesis ending at chunk %d", chunk_num)
                        return
            except Exception as e:
                logger.error("Synthesis error: %s", e, exc_info=True)
            finally:
                while not cancel.is_set():
                    try:
                        chunk_queue.put(None, timeout=0.2)  # end-of-stream marker
                        break
                    except queue.Full:
                        pass

        def chunks():
            while not (cancel.is_set() or self._player.is_stopped):
                try:
                    item = chunk_queue.get(timeout=0.2)
                except queue.Empty:
                    continue
                if item is None:
                    return
                yield item

        producer = threading.Thread(target=produce, daemon=True)
        producer.start()
        try:
            self._player.play_chunks(chunks())
        finally:
            cancel.set()

        producer.join(timeout=5.0)
        if producer.is_alive():
            logger.warning("Synthesis thread still running after playback ended")
        logger.debug("Streaming complete in %.2fs", time.perf_counter() - t_start)

    # ── Voice / Speed / Pitch handlers ───────────────────────────────────

    def _change_voice(self, model_path: str):
        """Switch to a different voice model. Reloads in background."""
        if model_path == self._config.model_path:
            return
        logger.info("Switching voice to: %s", model_path)
        # Stop any current speech
        if self._speaking:
            self._player.stop()
        # Reload model in background
        thread = threading.Thread(
            target=self._do_change_voice, args=(model_path,), daemon=True
        )
        thread.start()

    def _do_change_voice(self, model_path: str):
        self._load_model(model_path)
        self._config.save()

    def _change_speed(self, speed: float):
        logger.info("Speed changed to %.2f", speed)
        self._config.speed = speed
        self._config.save()

    def _change_pitch(self, pitch: float):
        logger.info("Pitch changed to %.2f", pitch)
        self._config.pitch = pitch
        self._config.save()

    def _change_sentence_pause(self, ms: int):
        logger.info("Sentence pause changed to %dms", ms)
        self._config.sentence_pause_ms = ms
        self._config.save()

    def _change_comma_pause(self, ms: int):
        logger.info("Comma pause changed to %dms", ms)
        self._config.comma_pause_ms = ms
        self._config.save()

    def _stop_speaking(self):
        """Stop current speech without affecting anything else."""
        if self._speaking:
            logger.info("Stop Speaking triggered")
            self._player.stop()
        else:
            logger.debug("Stop Speaking triggered but nothing is playing")

    # ── Other handlers ───────────────────────────────────────────────────

    def _toggle_startup(self, icon, item):
        """Toggle Start on Login."""
        enabled = Config.get_startup_enabled()
        Config.set_startup_enabled(not enabled)
        logger.info("Start on Login: %s", "enabled" if not enabled else "disabled")

    def _configure_shortcut(self, icon, item):
        """Called from tray menu. Starts hotkey capture mode."""
        logger.info("Configure Read Shortcut clicked — waiting for key combination...")
        self._tray.update_tooltip("ReadToMe - Press your new read shortcut now...")
        self._hotkey.capture_new_hotkey(self._on_hotkey_captured)

    def _configure_stop_shortcut(self, icon, item):
        """Called from tray menu. Starts capture mode for the stop shortcut."""
        logger.info("Configure Stop Shortcut clicked — waiting for key combination...")
        self._tray.update_tooltip("ReadToMe - Press your new stop shortcut now...")
        self._stop_hotkey.capture_new_hotkey(self._on_stop_hotkey_captured)

    def _reject_shortcut(self, reason: str):
        logger.warning("Invalid shortcut: %s", reason)
        self._tray.update_tooltip(f"ReadToMe - {reason}, keeping old one")
        time.sleep(2)
        self._update_ready_tooltip()

    def _on_hotkey_captured(self, new_hotkey: str | None):
        """Called from capture thread when user presses a key combo."""
        if new_hotkey is None:
            self._reject_shortcut("Invalid shortcut (needs 2+ keys)")
            return
        if combos_conflict(new_hotkey, self._stop_hotkey.current_hotkey):
            self._reject_shortcut("Shortcut conflicts with Stop shortcut")
            return

        self._hotkey.rebind(new_hotkey)
        self._config.hotkey = new_hotkey
        self._config.save()
        logger.info("Read shortcut changed to: %s (saved to config)", new_hotkey)
        self._update_ready_tooltip()

    def _on_stop_hotkey_captured(self, new_hotkey: str | None):
        """Called from capture thread when user presses a key combo."""
        if new_hotkey is None:
            self._reject_shortcut("Invalid shortcut (needs 2+ keys)")
            return
        if combos_conflict(new_hotkey, self._hotkey.current_hotkey):
            self._reject_shortcut("Shortcut conflicts with Read shortcut")
            return

        self._stop_hotkey.rebind(new_hotkey)
        self._config.stop_hotkey = new_hotkey
        self._config.save()
        logger.info("Stop shortcut changed to: %s (saved to config)", new_hotkey)
        self._update_ready_tooltip()

    def _toggle_pause(self, icon, item):
        self._paused = not self._paused
        if self._paused:
            self._player.stop()
            self._tray.update_tooltip("ReadToMe - Paused")
        else:
            self._update_ready_tooltip()

    def _get_status_text(self):
        if not self._tts.is_loaded:
            return "Loading model..."
        if self._paused:
            return "Paused"
        if self._speaking:
            return "Speaking..."
        return "Ready"

    def _check_for_updates(self, icon, item):
        """Check GitHub for a newer release. Runs in background thread."""
        thread = threading.Thread(target=self._do_check_update, daemon=True)
        thread.start()

    def _do_check_update(self):
        from readtome.updater import check_for_update
        check_for_update()

    def _quit(self, icon, item):
        self._player.stop()
        self._hotkey.unregister()
        self._stop_hotkey.unregister()
        self._tray.stop()
