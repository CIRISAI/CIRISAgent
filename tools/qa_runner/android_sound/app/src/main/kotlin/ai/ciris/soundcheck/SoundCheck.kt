package ai.ciris.soundcheck

import ai.ciris.mobile.shared.calls.media.*
import android.app.Activity
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.os.Bundle
import android.util.Log
import java.util.concurrent.ConcurrentLinkedQueue
import kotlin.math.*

/**
 * The client's own ring, microphone, codec and loudspeaker, with Android's real sound under them.
 *
 * In test mode the client replaces the microphone by a made-up tone, and with it everything the platform does. That hid
 * that calls on an iPhone had no sound at all (3.1.0 to 3.1.3). Here nothing is replaced: sound_check.py plays 440 Hz
 * into the phone's microphone and records its loudspeaker, and reads the lines this writes.
 */
class SoundCheck : Activity() {
    private fun say(s: String) { Log.i("SOUNDCHECK", s) }

    /**
     * A friend who speaks one tone, a frame every 20 ms by the clock, as a call's playout does. The client's ToneSource
     * waits 20 ms after each frame instead, so a loudspeaker fed by it runs dry for a moment every time.
     */
    private class Friend(private val hz: Double) {
        @Volatile private var speaking = false
        private var thread: Thread? = null

        fun start(onFrame: (ShortArray) -> Unit) {
            speaking = true
            thread = Thread {
                val begun = System.nanoTime()
                var n = 0L
                while (speaking) {
                    val from = n * CallAudioFormat.FRAME_SAMPLES
                    onFrame(ShortArray(CallAudioFormat.FRAME_SAMPLES) { (8000 * sin(2 * PI * hz * (from + it) / CallAudioFormat.SAMPLE_RATE)).roundToInt().toShort() })
                    n++
                    val wait = begun + n * CallAudioFormat.FRAME_MS * 1_000_000L - System.nanoTime()
                    if (wait > 0) Thread.sleep(wait / 1_000_000, (wait % 1_000_000).toInt())
                }
            }.apply { isDaemon = true; start() }
        }

        fun stop() { speaking = false; thread?.join(500) }
    }
    private class Heard { val t0 = System.nanoTime(); val at = ConcurrentLinkedQueue<Long>(); val pcm = ConcurrentLinkedQueue<ShortArray>(); fun add(f: ShortArray) { at.add(System.nanoTime() - t0); pcm.add(f) } }

    private fun strength(x: ShortArray, hz: Double): Double {  // share of the energy at hz (Goertzel), 0..1
        val w = 2 * PI * hz / CallAudioFormat.SAMPLE_RATE; val c = 2 * cos(w); var a = 0.0; var b = 0.0; var e = 0.0
        for (v in x) { val s = v + c * a - b; b = a; a = s; e += v.toDouble() * v }
        return if (e == 0.0) 0.0 else (a * a + b * b - c * a * b) / (e * x.size / 2)
    }

    private fun report(name: String, h: Heard) {
        val secs = (System.nanoTime() - h.t0) / 1e9; val at = h.at.toList(); val f = h.pcm.toList()
        val kept = f.drop(min(f.size / 3, 50)) // without the first second, or third of a short call
        val shares = kept.map { strength(it, 440.0) }.sorted() // frame by frame: a missing one does not blur its neighbours
        val rms = sqrt(kept.sumOf { p -> p.sumOf { it.toDouble() * it } } / max(1, kept.size * CallAudioFormat.FRAME_SAMPLES))
        val gap = at.zipWithNext { a, b -> b - a }.maxOrNull() ?: 0L
        say("$name | frames ${f.size} of ${(secs * 50).toInt()} | first after ${at.firstOrNull()?.div(1_000_000) ?: -1} ms | longest gap ${gap / 1_000_000} ms | rms ${rms.roundToInt()} | 440 Hz share ${"%.2f".format(shares.getOrElse(shares.size / 2) { 0.0 })}")
    }

    /** One call's sound: the microphone through the codec, a friend's tone through the codec to the loudspeaker. */
    private fun call(name: String, hz: Double, ms: Long, speakerFirst: Long = 0, during: (() -> Unit)? = null) {
        val enc = createOpusEncoder(); val dec = createOpusDecoder(); val enc2 = createOpusEncoder(); val dec2 = createOpusDecoder()
        val mic = AndroidMicrophoneSource(); val sink = AndroidSpeakerSink(); val tone = Friend(hz)
        val speaker = { tone.start { f -> enc2.encode(f) { p -> dec2.decode(p) { sink.play("friend", it) } } } }
        say("$name: ${hz.toInt()} Hz begins")
        if (speakerFirst > 0) { speaker(); Thread.sleep(speakerFirst) }
        val h = Heard(); mic.start { f -> enc.encode(f) { p -> dec.decode(p) { h.add(it) } } }
        if (speakerFirst <= 0) speaker()
        if (during != null) during() else Thread.sleep(ms)
        val aec = mic.echoCancelled
        report(name, h); tone.stop(); mic.stop(); sink.stop(); enc.close(); dec.close(); enc2.close(); dec2.close(); say("$name: ends, echo canceller $aec")
    }

    /** The codec is Java and Android compiles it while it runs: how long do 20 ms of sound take it at first, and then? */
    private fun coldCodec() {
        val enc = createOpusEncoder(); val dec = createOpusDecoder()
        val frame = ShortArray(CallAudioFormat.FRAME_SAMPLES) { (8000 * sin(2 * PI * 440 * it / CallAudioFormat.SAMPLE_RATE)).roundToInt().toShort() }
        val ms = (0 until 5).map { val t = System.nanoTime(); repeat(50) { enc.encode(frame) { p -> dec.decode(p) { } } }; (System.nanoTime() - t) / 50e6 }
        enc.close(); dec.close()
        say("W the codec, ms for each 20 ms of sound, second by second: " + ms.joinToString { "%.1f".format(it) })
    }

    /**
     * What a camera might show: slow light and shade, stripes, and a surface with some grain, all of it moving a little.
     * The same for every run. Enough of it that an encoder has a use for the bits it is allowed.
     */
    private fun scene(w: Int, h: Int, n: Int, fps: Int): VideoFrame {
        val y = ByteArray(w * h); val u = ByteArray(w * h / 4); val v = ByteArray(w * h / 4)
        for (r in 0 until h) for (c in 0 until w) {
            val x = c + 2 * n; val z = r + n
            val grain = ((x / 2 * 73856093) xor (r / 2 * 19349663)).let { ((it ushr 7) and 31) - 16 }
            val l = 128 + 40 * sin(0.02 * x + 0.013 * r) + 25 * sin(0.11 * c - 0.07 * z) + 18 * sin(0.31 * x) * sin(0.27 * r) + 0.6 * grain
            y[r * w + c] = l.roundToInt().coerceIn(16, 235).toByte()
        }
        for (r in 0 until h / 2) for (c in 0 until w / 2) {
            u[r * (w / 2) + c] = (128 + 30 * sin(0.03 * (c + n))).roundToInt().toByte(); v[r * (w / 2) + c] = (128 + 30 * sin(0.025 * (r + n))).roundToInt().toByte()
        }
        return VideoFrame(w, h, y, u, v, n * 1_000_000L / fps)
    }

    private fun likeness(a: ByteArray, b: ByteArray): Double { // PSNR in dB
        var e = 0.0
        for (i in a.indices) { val d = (a[i].toInt() and 0xFF) - (b[i].toInt() and 0xFF); e += d * d }
        return if (e == 0.0) 99.0 else 10 * log10(255.0 * 255.0 * a.size / e)
    }

    /**
     * A call's picture through its encoder and decoder. The pictures carry their own clock, so a slow machine measures the
     * same: how much of the allowed bits is used does not depend on it.
     */
    private fun picture(name: String, w: Int, h: Int, fps: Int, bitrate: Int, seconds: Int) {
        val enc = createVideoEncoder(w, h, fps, bitrate) ?: return say("$name | NO ENCODER")
        val dec = createVideoDecoder(enc.codecId) ?: return say("$name | NO DECODER for ${enc.codecName}")
        val sent = ConcurrentLinkedQueue<VideoFrame>(); val likes = ConcurrentLinkedQueue<Double>(); val settled = 2 * fps
        val bytes = java.util.concurrent.atomic.AtomicLong(); val first = java.util.concurrent.atomic.AtomicLong(); val chunks = java.util.concurrent.atomic.AtomicInteger()
        val all = fps * seconds; var working = 0L // the encoder's own time, without the scene and the decoder
        for (n in 0 until all) {
            val f = scene(w, h, n, fps); sent.add(f); var back = 0L; val t = System.nanoTime()
            enc.encode(f, n == 0) { c ->
                val given = System.nanoTime()
                if (chunks.getAndIncrement() == 0) first.set(c.bytes.size.toLong()) else bytes.addAndGet(c.bytes.size.toLong())
                dec.decode(c.layer, c.bytes) { got -> sent.poll()?.let { likes.add(if (it.width == got.width && it.height == got.height) likeness(it.y, got.y) else 0.0) } }
                back = System.nanoTime() - given
            }
            working += System.nanoTime() - t - back
        }
        val until = System.nanoTime() + 5_000_000_000L // an encoder of the phone's own answers later
        while (likes.size < all && System.nanoTime() < until) Thread.sleep(50)
        enc.close(); dec.close()
        val kept = likes.toList().drop(settled).sorted()
        say("$name | ${w}x$h at $fps a second, ${bitrate / 1000} kbit/s allowed | ${enc.codecName} | used ${bytes.get() * 8 / 1000 / seconds} kbit/s | first picture ${first.get()} bytes | back ${likes.size} of $all | likeness ${"%.1f".format(kept.getOrElse(kept.size / 2) { 0.0 })} dB | ${"%.1f".format(working / 1e6 / all)} ms to encode one")
    }

    private fun route(type: Int): String {
        val am = getSystemService(AUDIO_SERVICE) as AudioManager
        val d = am.availableCommunicationDevices.firstOrNull { it.type == type } ?: return "no such device"
        return "set ${am.setCommunicationDevice(d)}, now ${am.communicationDevice?.type}"
    }

    private companion object { var begun = false }

    override fun onCreate(b: Bundle?) {
        super.onCreate(b)
        if (begun) return // the system may make the page anew, on its first display for instance
        begun = true
        Thread {
            try {
                val am = getSystemService(AUDIO_SERVICE) as AudioManager
                say("devices for a call: " + am.availableCommunicationDevices.joinToString { it.type.toString() })
                run { // the ring, as RingAlerts starts it: two tones (440 + 480 Hz) for 2 s, then 4 s of quiet
                    val ring = Class.forName("ai.ciris.mobile.shared.calls.AndroidRingSound").getDeclaredConstructor().apply { isAccessible = true }.newInstance() as ai.ciris.mobile.shared.calls.RingSound
                    say("R the ring: 480 Hz begins; ring volume ${am.getStreamVolume(AudioManager.STREAM_RING)} of ${am.getStreamMaxVolume(AudioManager.STREAM_RING)}, mode ${am.ringerMode}"); ring.start()
                    Thread.sleep(1000); say("R microphones in use while it rings: ${am.activeRecordingConfigurations.size}")
                    Thread.sleep(7000); ring.stop(); say("R the ring: ends")
                }
                Thread.sleep(1000)
                run { val h = Heard(); val mic = AndroidMicrophoneSource(); mic.start { h.add(it) }; Thread.sleep(5000); report("A microphone alone", h); mic.stop() }
                run { val sink = AndroidSpeakerSink(); val tone = Friend(880.0); say("B loudspeaker alone: 880 Hz begins"); tone.start { sink.play("friend", it) }; Thread.sleep(4000); tone.stop(); sink.stop(); say("B loudspeaker alone: ends") }
                Thread.sleep(1000)
                coldCodec()
                call("C a call, microphone first", 660.0, 6000)
                call("D a second call at once", 770.0, 5000)
                Thread.sleep(1000)
                call("E a call, loudspeaker first", 550.0, 5000, speakerFirst = 1500)
                Thread.sleep(1000)
                am.mode = AudioManager.MODE_IN_COMMUNICATION
                call("F route changes in the call", 990.0, 0) {
                    Thread.sleep(2500); say("F to the earpiece: " + route(AudioDeviceInfo.TYPE_BUILTIN_EARPIECE))
                    Thread.sleep(2500); say("F to the loudspeaker: " + route(AudioDeviceInfo.TYPE_BUILTIN_SPEAKER))
                    Thread.sleep(2500); am.clearCommunicationDevice(); say("F back to the system's choice"); Thread.sleep(2000)
                }
                am.mode = AudioManager.MODE_NORMAL
                for (n in 1..8) call("G short call $n", 700.0, 1200)
                picture("P a camera held upright", 480, 640, 15, 400_000, 8)
                picture("Q a camera held sideways", 640, 480, 15, 400_000, 8)
                picture("T a camera on a narrow line", 480, 640, 15, 80_000, 8) // what fits beside the sound on 0.5 Mbit/s: CIRISServer#1147
                say("DONE")
            } catch (e: Throwable) { say("FAILED ${e.javaClass.name}: ${e.message}"); Log.e("SOUNDCHECK", "FAILED", e) }
        }.start()
    }
}
