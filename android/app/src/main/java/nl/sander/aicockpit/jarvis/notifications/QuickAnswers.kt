package nl.sander.aicockpit.jarvis.notifications

import org.json.JSONObject

/** A one-choice task question the owner can answer from the notification itself. */
data class QuickAnswers(
    val taskId: String,
    val questionId: String,
    val deliveryId: String,
    val options: List<String>,
) {
    /** One delivery answers at most once, however often a button is pressed. */
    val idempotencyKey: String get() = "notification:$deliveryId"

    companion object {
        /** Android shows at most three actions on a notification. */
        private const val MAX_ACTIONS = 3

        fun from(payload: JSONObject): QuickAnswers? {
            val options = payload.optJSONArray("options") ?: return null
            val labels = (0 until options.length()).mapNotNull { options.optString(it).takeIf(String::isNotBlank) }
                .take(MAX_ACTIONS)
            val taskId = payload.optString("task_id").takeIf { it.isNotBlank() } ?: return null
            val questionId = payload.optString("question_id").takeIf { it.isNotBlank() && it != "null" } ?: return null
            val deliveryId = payload.optString("delivery_id").takeIf { it.isNotBlank() } ?: return null
            return if (labels.size >= 2) QuickAnswers(taskId, questionId, deliveryId, labels) else null
        }
    }
}
