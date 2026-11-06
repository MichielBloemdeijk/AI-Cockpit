package nl.sander.aicockpit.jarvis.web

import android.app.NotificationManager
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.util.Log
import java.time.Instant
import java.util.concurrent.ConcurrentHashMap
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import nl.sander.aicockpit.jarvis.assistant.JarvisVoiceInteractionSession
import nl.sander.aicockpit.jarvis.assistant.PhoneScreenPrivacy
import nl.sander.aicockpit.jarvis.data.CockpitApi
import nl.sander.aicockpit.jarvis.data.CredentialStore
import nl.sander.aicockpit.jarvis.notifications.JarvisNotifications
import org.json.JSONObject

internal data class OpenRequest(val eventId: String, val path: String, val title: String, val expiresAt: Instant,
                                val linkOnly: Boolean = false) {
    companion object {
        // A task, an app, or an app opened on one record (a task's result).
        private val PATH = Regex("^/(?:tasks/[A-Za-z0-9_-]{1,64}|apps/[a-z][a-z0-9-]{1,47}(?:\\?collection=[a-z][a-z0-9_]{0,47}&key=[A-Za-z0-9_.%-]{1,128})?)$")

        fun from(event: JSONObject): OpenRequest? = runCatching {
            require(event.optString("event_type") == "display.open_requested")
            val payload = event.getJSONObject("payload")
            val path = payload.getString("path")
            require(PATH.matches(path))
            OpenRequest(event.getString("id"), path, payload.optString("title").take(120),
                Instant.parse(payload.getString("expires_at")), payload.optString("delivery") == "link")
        }.getOrNull()
    }
}

/** Brings Jarvis to the front on a result (an app record) when the user asks Jarvis to show it.
 * A locked phone, a request for a link, or a launch Android blocks gets the result
 * notification instead. The backend learns which, so Jarvis only reports what happened. */
class PhoneDisplay(private val context: Context) {
    private val seen = LinkedHashSet<String>()
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val api by lazy { CockpitApi(CredentialStore(context)) }

    fun onEvent(event: JSONObject) {
        val request = OpenRequest.from(event) ?: return
        synchronized(seen) {
            if (!seen.add(request.eventId)) return
            while (seen.size > 64) seen.remove(seen.first())
        }
        if (Instant.now().isAfter(request.expiresAt)) return
        scope.launch {
            val opened = !request.linkOnly && !PhoneScreenPrivacy.locked(context) && open(request)
            if (!opened) notify(request)
            runCatching { api.reportDisplay(request.eventId, if (opened) "opened" else "notified") }
                .onFailure { Log.w("JarvisPhoneDisplay", "could not report ${request.eventId}", it) }
        }
    }

    private suspend fun open(request: OpenRequest): Boolean {
        val arrived = CompletableDeferred<Unit>()
        waiting[request.eventId] = arrived
        try {
            // Its own document task per page: Back returns to the app the user was in, not to Jarvis's home screen.
            context.startActivity(Intent(context, JarvisWebViewActivity::class.java)
                .setData(Uri.parse("jarvis-page://open${request.path}"))
                .putExtra(JarvisWebViewActivity.EXTRA_PATH, request.path)
                .putExtra(JarvisWebViewActivity.EXTRA_DISPLAY_EVENT, request.eventId)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_NEW_DOCUMENT))
            // Android can block a background start without an exception; only the activity arriving proves it opened.
            if (withTimeoutOrNull(ARRIVAL_TIMEOUT_MS) { arrived.await() } == null) {
                Log.w("JarvisPhoneDisplay", "${request.path} did not open in time")
                return false
            }
            // Like tapping Hide: the sheet would cover the page, the conversation goes on.
            withContext(Dispatchers.Main) { JarvisVoiceInteractionSession.stopActive() }
            Log.i("JarvisPhoneDisplay", "opened ${request.path}")
            return true
        } catch (error: RuntimeException) {
            Log.w("JarvisPhoneDisplay", "could not open ${request.path}", error)
            return false
        } finally {
            waiting.remove(request.eventId)
        }
    }

    private fun notify(request: OpenRequest) {
        val id = JarvisNotifications.UPDATE_NOTIFICATION_ID + 50_000 + (request.eventId.hashCode() and 0xffff)
        context.getSystemService(NotificationManager::class.java).notify(id, JarvisNotifications.update(
            context, request.title.ifBlank { "Jarvis result" }, "Tap to open what you asked Jarvis to show.",
            id, request.path))
    }

    companion object {
        private const val ARRIVAL_TIMEOUT_MS = 3_000L
        private val waiting = ConcurrentHashMap<String, CompletableDeferred<Unit>>()

        fun arrived(eventId: String?) { eventId?.let { waiting[it]?.complete(Unit) } }
    }
}
