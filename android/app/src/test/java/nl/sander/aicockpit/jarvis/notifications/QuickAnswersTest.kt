package nl.sander.aicockpit.jarvis.notifications

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class QuickAnswersTest {
    private fun payload(options: List<String>, questionId: Any? = "question-1") = JSONObject()
        .put("task_id", "task-1").put("question_id", questionId ?: JSONObject.NULL).put("delivery_id", "delivery-1")
        .put("options", JSONArray(options))

    @Test
    fun aOneChoiceQuestionBecomesAtMostThreeButtons() {
        val answers = QuickAnswers.from(payload(listOf("Personal", "Work", "Both", "Neither")))!!
        assertEquals(listOf("Personal", "Work", "Both"), answers.options)
        assertEquals("notification:delivery-1", answers.idempotencyKey)
    }

    @Test
    fun otherUpdatesHaveNoButtons() {
        assertNull(QuickAnswers.from(payload(emptyList())))
        assertNull(QuickAnswers.from(payload(listOf("Only one"))))
        assertNull(QuickAnswers.from(payload(listOf("Personal", "Work"), questionId = null)))
        assertNull(QuickAnswers.from(JSONObject().put("task_id", "task-1")))
    }
}
