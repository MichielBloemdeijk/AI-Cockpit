package nl.sander.aicockpit.jarvis.audio

import android.Manifest
import android.app.Service
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.os.IBinder
import android.util.Log
import androidx.core.content.ContextCompat
import androidx.core.app.ServiceCompat
import kotlinx.coroutines.*
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import nl.sander.aicockpit.jarvis.JarvisApplication
import nl.sander.aicockpit.jarvis.assistant.JarvisVoiceInteractionService
import nl.sander.aicockpit.jarvis.data.CockpitApi
import nl.sander.aicockpit.jarvis.data.CredentialStore
import nl.sander.aicockpit.jarvis.live.LiveController
import nl.sander.aicockpit.jarvis.live.LiveEventIdentity
import nl.sander.aicockpit.jarvis.live.LiveStartupClock
import nl.sander.aicockpit.jarvis.notifications.JarvisNotifications
import nl.sander.aicockpit.jarvis.wake.WakeMicrophone
import org.json.JSONObject
import java.util.UUID

private class SpareController(
    val controller: LiveController,
    val factory: (android.content.Context, CockpitApi) -> LiveController,
)

private const val REARM_AFTER_FAILURE_MS = 4_000L

/** The only Android owner of wake recording, WebRTC capture and playback. */
class JarvisAudioService : Service() {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val transitionLock = Mutex()
    private lateinit var store: CredentialStore
    private lateinit var machine: AudioControlMachine
    private val application get() = applicationContext as JarvisApplication
    private var wakeJob: Job? = null
    private var connectionJob: Job? = null
    private var live: LiveController? = null
    /** An idle controller kept for the next wake: building WebRTC costs startup time. */
    private var spare: SpareController? = null
    private var removing = false
    private var foreground = false
    private var previousRelease: CompletableDeferred<Unit>? = null
    private val eventListener: (JSONObject) -> Unit = { event -> scope.launch {
        val call = live?.currentCall()
        if (LiveEventIdentity.matches(event, call?.sessionId, call?.generation)) {
            when (event.optString("event_type")) {
                "provider.disconnected", "session.superseded" -> idle(machine.wakePreferred)
                "provider.provider_error", "session.connection_failed" -> failLive(machine.epoch)
                "brain.tool.result" -> {
                    nl.sander.aicockpit.jarvis.live.Acceptance.hooks.admission(
                        event.optJSONObject("payload")?.optJSONObject("output") ?: JSONObject(), event)
                    live?.observeAcceptanceTransport()
                }
                "provider.assistant_transcript", "provider.assistant_response" -> live?.observeAcceptanceTransport()
            }
        }
    } }

    override fun onCreate() {
        super.onCreate()
        store = CredentialStore(this)
        machine = AudioControlMachine(!store.sleep)
        previousRelease = JarvisAudioControls.attach(this)
        application.eventStream.addListener(eventListener)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (store.credential() == null) { shutdown(); return START_NOT_STICKY }
        when (intent?.action) {
            AudioAction.STOP.wire -> {
                if (machine.permitsStop(intent.getStringExtra("activation_id"), intent.getStringExtra("session_id"),
                    intent.getIntExtra("generation", 0).takeIf { it > 0 })) pause()
                else if (live == null && wakeJob == null) stopSelf()
            }
            AudioAction.LISTEN.wire -> listen(intent.getStringExtra("activation_id") ?: UUID.randomUUID().toString(),
                intent.takeIf { it.hasExtra("wake_score") }?.getFloatExtra("wake_score", 0f),
                intent.getBooleanExtra("assistant_visible", false))
            else -> {
                if (!machine.state.liveActive && machine.state.mode !in setOf(AudioMode.WAITING, AudioMode.WAKE_STARTING))
                    idle(!store.sleep || intent?.action == AudioAction.WAKE.wire)
                else if (intent?.action == AudioAction.WAKE.wire && machine.state.liveActive) idle(true)
            }
        }
        return START_NOT_STICKY // Reboot/assistant readiness may rearm wake; never restart a Live call.
    }

    private fun promote(): Boolean {
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            error("Microphone permission needed"); return false
        }
        if (foreground) return true
        return try {
            ServiceCompat.startForeground(this, JarvisNotifications.CONTROL_NOTIFICATION_ID,
                JarvisNotifications.audioControls(this, machine.state), ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE)
            foreground = true
            true
        } catch (_: RuntimeException) { error("Microphone permission needed"); false }
    }

    private fun publish() {
        JarvisAudioControls.publish(machine.state)
        JarvisAudioControls.showIdle(this)
        Log.i("JarvisAudio", "mode=${machine.state.mode.name.lowercase()} activation=${machine.state.activationId}")
    }

    private fun error(message: String) {
        machine.fail(machine.epoch, message)
        publish()
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_DETACH)
        stopSelf()
    }

    private suspend fun releaseAudio() {
        previousRelease?.await(); previousRelease = null
        val previous = connectionJob
        previous?.cancel()
        live?.stopAudio()
        wakeJob?.cancelAndJoin(); wakeJob = null
        previous?.join(); connectionJob = null
        live?.let { controller ->
            controller.disconnect()
            spare?.controller?.close()
            spare = SpareController(controller, application.liveControllerFactory)
        }
        live = null
    }

    /** The kept controller if it still matches the current factory (fixtures swap it), else a new one. */
    private fun takeController(): LiveController {
        val factory = application.liveControllerFactory
        val kept = spare
        spare = null
        if (kept != null && kept.factory === factory) return kept.controller
        kept?.controller?.close()
        return factory(this, CockpitApi(store))
    }

    private fun prepareController() {
        if (spare == null) {
            val factory = application.liveControllerFactory
            spare = SpareController(factory(this, CockpitApi(store)), factory)
        }
    }

    private fun listen(activationId: String, wakeScore: Float?, assistantVisible: Boolean) {
        if (!machine.listen(activationId)) return
        LiveStartupClock.mark(activationId, "listen_started")
        val token = machine.epoch
        publish()
        if (!promote()) return
        scope.launch {
            transitionLock.withLock {
                releaseAudio()
                if (token != machine.epoch) return@withLock
                if (!assistantVisible) JarvisVoiceInteractionService.invokeListening(activationId)
                LiveStartupClock.mark(activationId, "audio_released")
                val controller = takeController()
                LiveStartupClock.mark(activationId, "controller_created")
                live = controller
                connectionJob = scope.launch {
                    try {
                        val call = controller.connect(wakeScore, activationId) { value ->
                            scope.launch {
                                if (token == machine.epoch) {
                                    controller.currentCall()?.let {
                                        machine.accepted(token, it.sessionId, it.generation)
                                        application.screenCapture.bindSession(activationId, it.sessionId, it.generation)
                                        publish()
                                    }
                                    if (value == "session.closed") idle(machine.wakePreferred)
                                    else if (value in setOf("ice:FAILED", "ice:DISCONNECTED", "peer:FAILED", "peer:DISCONNECTED", "data:CLOSED")) failLive(token)
                                }
                            }
                        }
                        if (token == machine.epoch) {
                            machine.accepted(token, call.sessionId, call.generation)
                            machine.ready(token)
                            application.screenCapture.bindSession(activationId, call.sessionId, call.generation)
                            publish()
                        }
                    } catch (failure: Throwable) {
                        if (failure is CancellationException) throw failure
                        Log.e("JarvisAudio", "Live connection failed", failure)
                        if (token == machine.epoch) failLive(token)
                    }
                }
            }
        }
    }

    private fun failLive(token: Long) {
        if (token != machine.epoch) return
        machine.fail(token, "Unable to connect"); publish()
        live?.stopAudio()
        scope.launch {
            transitionLock.withLock {
                releaseAudio()
                // The foreground microphone is kept for listening again: Android doesn't let a
                // background app start it anew.
                if (token == machine.epoch && !(machine.rearms(token) && foreground)) {
                    ServiceCompat.stopForeground(this@JarvisAudioService, ServiceCompat.STOP_FOREGROUND_DETACH)
                    stopSelf()
                    return@launch
                }
            }
            delay(REARM_AFTER_FAILURE_MS) // long enough to read what went wrong
            if (machine.rearms(token) && store.credential() != null) idle(true)
        }
    }

    internal fun pause() = idle(false)

    private fun idle(wake: Boolean) {
        store.sleep = !wake
        machine.idle(wake)
        val token = machine.epoch
        connectionJob?.cancel()
        live?.stopAudio()
        wakeJob?.cancel()
        if (!wake) machine.stopping(token)
        publish()
        if (wake && !promote()) return
        scope.launch { transitionLock.withLock {
            releaseAudio()
            if (token != machine.epoch) return@withLock
            if (!wake) {
                machine.paused(token); publish()
                ServiceCompat.stopForeground(this@JarvisAudioService, ServiceCompat.STOP_FOREGROUND_DETACH)
                stopSelf(); return@withLock
            }
            prepareController()
            wakeJob = scope.launch(Dispatchers.Default) {
                try {
                    WakeMicrophone(this@JarvisAudioService, onState = { value -> scope.launch {
                        if (token == machine.epoch) {
                            if (value == "listening") { machine.waiting(token); publish() }
                            else if (value == "unavailable") error("Microphone permission needed")
                        }
                    } }, onWake = { score, activation ->
                        ContextCompat.startForegroundService(this@JarvisAudioService,
                            JarvisAudioControls.intent(this@JarvisAudioService, AudioAction.LISTEN,
                                AudioControlState(activationId = activation)).putExtra("wake_score", score))
                        true
                    }).run()
                } catch (failure: Throwable) {
                    if (failure is CancellationException) throw failure
                    scope.launch { if (token == machine.epoch) error("Microphone unavailable") }
                }
            }
        } }
    }

    internal fun audioMetrics() = live?.audioMetrics()
    internal fun observeHealth() = live?.observeAcceptanceTransport(checkpoint = true)
    internal fun continueAudio(): Boolean = live?.observeAcceptanceContinuation() == true
    internal fun shutdown() {
        removing = true
        machine.idle(false)
        connectionJob?.cancel(); wakeJob?.cancel(); live?.stopAudio()
        stopSelf()
    }
    override fun onDestroy() {
        application.eventStream.removeListener(eventListener)
        live?.stopAudio()
        wakeJob?.cancel(); connectionJob?.cancel()
        val controller = live
        val kept = spare?.controller
        spare = null
        val released = CompletableDeferred<Unit>()
        JarvisAudioControls.detach(this, released)
        scope.launch { withContext(NonCancellable) {
            try {
                previousRelease?.await()
                wakeJob?.join(); connectionJob?.join()
                controller?.disconnect(); controller?.close()
                kept?.close()
            } finally { released.complete(Unit); scope.cancel() }
        } }
        if (removing) getSystemService(android.app.NotificationManager::class.java).cancel(JarvisNotifications.CONTROL_NOTIFICATION_ID)
        super.onDestroy()
    }
    override fun onBind(intent: Intent?): IBinder? = null
}
