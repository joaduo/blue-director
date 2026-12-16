package com.bluesmart.recorder.blue

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class TakeOriginTest {
    @Test fun classifiesKnownSenders() {
        assertEquals(OriginClass.WATCH, TakeOrigin.classify("com.garmin.android.apps.connectmobile"))
        assertEquals(OriginClass.PHONE, TakeOrigin.classify("com.android.systemui"))
        assertEquals(OriginClass.PHONE, TakeOrigin.classify(TakeOrigin.APP))
        assertEquals(OriginClass.PHONE, TakeOrigin.classify(TakeOrigin.NOTIFICATION))
        assertEquals(OriginClass.AUTO, TakeOrigin.classify("com.google.android.projection.gearhead"))
        assertEquals(OriginClass.BLUETOOTH, TakeOrigin.classify("com.android.bluetooth"))
        assertEquals(OriginClass.OTHER, TakeOrigin.classify("com.spotify.music"))
        assertEquals(OriginClass.OTHER, TakeOrigin.classify(TakeOrigin.UNKNOWN))
    }

    @Test fun mediaNotificationControllerStandsForSystemUi() {
        val sender = TakeOrigin.senderPackage("com.bluesmart.recorder.dev", isMediaNotificationController = true)
        assertEquals(TakeOrigin.SYSTEM_UI, sender)
        assertTrue(TakeOrigin(sender, "play/pause", 0).fromSystemUi)
        assertEquals(OriginClass.PHONE, TakeOrigin.classify(sender))
    }

    @Test fun otherControllersKeepTheirPackage() {
        val garmin = "com.garmin.android.apps.connectmobile"
        assertEquals(garmin, TakeOrigin.senderPackage(garmin, isMediaNotificationController = false))
        assertFalse(TakeOrigin(garmin, "play/pause", 0).fromSystemUi)
    }
}
