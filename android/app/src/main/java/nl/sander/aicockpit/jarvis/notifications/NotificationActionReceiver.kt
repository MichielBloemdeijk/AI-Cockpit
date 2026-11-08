package nl.sander.aicockpit.jarvis.notifications

import android.app.NotificationManager
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import nl.sander.aicockpit.jarvis.data.CockpitApi
import nl.sander.aicockpit.jarvis.data.CredentialStore

/** Respect dismissal of the controls, and answer task questions from their notification. */
class NotificationActionReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        when (intent?.action) {
            "dismiss_controls" -> CredentialStore(context).controlsDismissed = true
            ACTION_ANSWER -> answer(context, intent)
        }
    }

    private fun answer(context: Context, intent: Intent) {
        val taskId = intent.getStringExtra(EXTRA_TASK_ID) ?: return
        val questionId = intent.getStringExtra(EXTRA_QUESTION_ID) ?: return
        val label = intent.getStringExtra(EXTRA_LABEL) ?: return
        val key = intent.getStringExtra(EXTRA_KEY) ?: return
        val notificationId = intent.getIntExtra(EXTRA_NOTIFICATION_ID, 0)
        val pending = goAsync()
        CoroutineScope(Dispatchers.IO).launch {
            val manager = context.getSystemService(NotificationManager::class.java)
            try {
                val api = CockpitApi(CredentialStore(context))
                // The action requires unlocking, so the server may accept the answer from this phone.
                api.updateDevice("unlocked")
                api.answerQuestion(taskId, questionId, label, key)
                manager.cancel(notificationId)
            } catch (error: Exception) {
                Log.w("JarvisNotifications", "Answering from the notification failed", error)
                manager.notify(notificationId, JarvisNotifications.update(
                    context, "Jarvis needs your input", "Couldn't send \"$label\". Open the task to answer.",
                    notificationId, "/tasks/$taskId?question=$questionId"))
            } finally {
                pending.finish()
            }
        }
    }

    companion object {
        const val ACTION_ANSWER = "answer_question"
        const val EXTRA_TASK_ID = "task_id"
        const val EXTRA_QUESTION_ID = "question_id"
        const val EXTRA_LABEL = "label"
        const val EXTRA_KEY = "idempotency_key"
        const val EXTRA_NOTIFICATION_ID = "notification_id"
    }
}
