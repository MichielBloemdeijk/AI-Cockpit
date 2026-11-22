package nl.sander.aicockpit.jarvis.web

import android.webkit.PermissionRequest.RESOURCE_AUDIO_CAPTURE
import android.webkit.PermissionRequest.RESOURCE_PROTECTED_MEDIA_ID
import android.webkit.PermissionRequest.RESOURCE_VIDEO_CAPTURE
import nl.sander.aicockpit.jarvis.web.WebDevicePolicy.Decision
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class WebDevicePolicyTest {
    private val origin = "https://jarvis.example"

    @Test fun cameraOnlyForTheJarvisOriginAfterAndroidAllowsIt() {
        val camera = arrayOf(RESOURCE_VIDEO_CAPTURE)
        assertEquals(Decision.AskForCamera, WebDevicePolicy.decide(origin, "$origin/", camera, cameraPermitted = false))
        val granted = WebDevicePolicy.decide(origin, "$origin/", camera, cameraPermitted = true)
        assertTrue(granted is Decision.Grant && granted.resources.contentEquals(camera))
        for (other in listOf("http://jarvis.example", "https://jarvis.example.attacker.test", "file:///android_asset/x.html"))
            assertEquals(Decision.Deny, WebDevicePolicy.decide(origin, other, camera, cameraPermitted = true))
    }

    @Test fun neverTheMicrophoneOrAnythingElse() {
        for (resources in listOf(arrayOf(RESOURCE_AUDIO_CAPTURE), arrayOf(RESOURCE_VIDEO_CAPTURE, RESOURCE_AUDIO_CAPTURE),
                arrayOf(RESOURCE_PROTECTED_MEDIA_ID), emptyArray()))
            assertEquals(Decision.Deny, WebDevicePolicy.decide(origin, origin, resources, cameraPermitted = true))
    }
}
