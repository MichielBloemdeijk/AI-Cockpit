package nl.sander.aicockpit.jarvis.web

import android.webkit.PermissionRequest

/**
 * What the Cockpit page may use from the phone (docs/jarvis-tasks/20-camera-and-photos-for-apps.md):
 * the camera, for apps' barcode scans and photos, and only for the paired Jarvis origin. The microphone
 * never: voice belongs to the native service.
 */
internal object WebDevicePolicy {
    sealed interface Decision {
        /** Grant these resources now. */
        data class Grant(val resources: Array<String>) : Decision
        /** Ask Android for the camera permission first, then grant. */
        data object AskForCamera : Decision
        data object Deny : Decision
    }

    fun decide(origin: String, requester: String, resources: Array<String>, cameraPermitted: Boolean): Decision {
        if (ResultNavigation.destination(origin, requester) != ResultNavigation.Destination.INTERNAL) return Decision.Deny
        if (resources.toSet() != setOf(PermissionRequest.RESOURCE_VIDEO_CAPTURE)) return Decision.Deny
        return if (cameraPermitted) Decision.Grant(arrayOf(PermissionRequest.RESOURCE_VIDEO_CAPTURE)) else Decision.AskForCamera
    }
}
